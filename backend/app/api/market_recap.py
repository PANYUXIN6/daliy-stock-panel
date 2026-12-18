"""AI 大盘复盘 API — 流式复盘 + 报告持久化 + 龙虎榜 + 盘前风向标。

路由前缀: /api/market-recap

端点:
  POST /analyze                AI 流式大盘复盘(NDJSON)
  GET  /reports                历史复盘列表
  POST /reports                保存一条复盘报告
  DELETE /reports/{report_id}  删除一条复盘报告
  GET  /dragon-tiger           龙虎榜三榜 (fuyao 专有, 历史按日缓存)
  GET  /auction-benchmark      盘前风向标 (fuyao 专有, 含当日/次日真实收益)
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date as date_cls

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.services import (
    auction_benchmark,
    dragon_tiger,
    market_recap_reports,
    preferences,
    recap_memories,
    recap_pipeline,
    recap_prompt,
    recap_slices,
)
from app.services.ai_credit_stream import (
    CreditStreamingResponse,
    finish_credit_task,
    prepare_credit_task,
)
from app.services.ai_credits import CreditError, credit_task_scope
from app.services.auth import AuthError, get_store, require_current_session
from app.services.market_recap import recap_market_stream
from app.services.recap_memories import (
    MAX_SOURCE_TEXT_LENGTH,
    MemoryCardCreate,
    MemoryCardUpdate,
    MemoryStorageReadError,
    RecapSchemaInvalidError,
    StageId,
)
from app.services.user_context import current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/market-recap", tags=["market-recap"])


class AnalyzeRequest(BaseModel):
    """AI 大盘复盘请求。"""
    as_of: str | None = None  # 可选:复盘日期(YYYY-MM-DD),缺省取最新有数据日
    focus: str = ""           # 可选:用户追加的复盘关注点


class RecapPromptRequest(BaseModel):
    prompt: str


@router.get("/prompt")
def get_recap_prompt():
    recap_prompt.require_access()
    return recap_prompt.configuration()


@router.put("/prompt")
def update_recap_prompt(req: RecapPromptRequest):
    recap_prompt.require_access()
    try:
        recap_prompt.save(req.prompt)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return recap_prompt.configuration()


@router.get("/publication")
def publication(request: Request, date: date_cls | None = None):
    from app.services.review_publication import get_publication
    return get_publication(request.app.state.repo.store.data_dir, date)


@router.get("/dragon-tiger")
def get_dragon_tiger(
    request: Request,
    date: str | None = Query(default=None, description="复盘目标日 YYYY-MM-DD, 缺省取最近已发布交易日"),
):
    """龙虎榜三榜 (全部/机构/游资)。fuyao 专有, 未配置时 state=source_unavailable。

    只读目标日缓存；尚未采集时返回 state=no_data。
    """
    target = None
    if date:
        try:
            target = date_cls.fromisoformat(date)
        except ValueError as exc:
            raise HTTPException(400, f"date 格式应为 YYYY-MM-DD, 收到: {date}") from exc
    return dragon_tiger.get_dragon_tiger(
        request.app.state.repo.store.data_dir, target
    )


@router.get("/auction-benchmark")
def get_auction_benchmark(
    request: Request,
    date: str | None = Query(default=None, description="复盘目标日 YYYY-MM-DD, 缺省取最近交易日"),
):
    """盘前风向标 (同花顺竞价筛选名单 + 当日/次日真实收益)。

    fuyao 专有, 未配置时 state=source_unavailable; 目标日未采集时返回 state=no_data。
    """
    target = None
    if date:
        try:
            target = date_cls.fromisoformat(date)
        except ValueError as exc:
            raise HTTPException(400, f"date 格式应为 YYYY-MM-DD, 收到: {date}") from exc
    return auction_benchmark.get_auction_benchmark(
        request.app.state.repo.store.data_dir, target
    )


@router.post("/analyze")
async def analyze_market(request: Request, req: AnalyzeRequest):
    """AI 大盘复盘 — NDJSON 流式返回。

    装配市场总览(指数/涨跌/连板/封板/板块/情绪雷达)→ 复盘提示词 →
    流式调用 LLM → 逐 chunk 以 NDJSON 推给前端(每行一个 JSON)。

    协议:
      {"type":"meta","as_of","emotion_score","emotion_label","summary"}
      {"type":"delta","content":"..."}
      {"type":"error","message":"..."}
      {"type":"done"}
    """
    from datetime import date as date_cls

    repo = request.app.state.repo
    quote_service = getattr(request.app.state, "quote_service", None)
    depth_service = getattr(request.app.state, "depth_service", None)

    as_of = None
    if req.as_of:
        try:
            as_of = date_cls.fromisoformat(req.as_of)
        except ValueError as exc:
            raise HTTPException(400, f"as_of 格式应为 YYYY-MM-DD,收到: {req.as_of}") from exc

    from app.services.ai_credit_stream import CreditStreamingResponse, prepare_credit_task
    from app.services.analysis_archive import archive_analysis

    credit_task = await prepare_credit_task(request, "market_recap")

    def archive(report):
        saved = market_recap_reports.save_report(report)
        if preferences.get_review_push_mode() == "auto":
            from app.jobs.daily_pipeline import _maybe_push_review
            _maybe_push_review(report["content"], report)
        return saved

    return CreditStreamingResponse(
        archive_analysis(
            recap_market_stream(repo, quote_service, depth_service, as_of, req.focus),
            archive, repo.store.data_dir, "review", {"focus": req.focus},
        ),
        credit_task=credit_task,
    )


# ================================================================
# 报告 CRUD(历史复盘持久化)
# ================================================================

class SaveReportRequest(BaseModel):
    """保存一条 AI 大盘复盘报告。"""
    as_of: str
    focus: str = ""
    content: str
    summary: str = ""
    emotion_score: int | None = None
    emotion_label: str = ""
    push: bool = False  # 是否显式外发推送(manual 模式下需显式传 true)


@router.get("/reports")
def list_reports(request: Request):
    """获取全部历史复盘(按时间降序,后端已裁剪到上限)。"""
    return {"reports": market_recap_reports.list_reports()}


@router.post("/reports")
def save_report(request: Request, req: SaveReportRequest):
    """保存一条复盘报告。req.push=True 或 review_push_mode=auto 时才推送到外部渠道。"""
    report = market_recap_reports.save_report({
        "as_of": req.as_of,
        "focus": req.focus,
        "content": req.content,
        "summary": req.summary,
        "emotion_score": req.emotion_score,
        "emotion_label": req.emotion_label,
    })
    # 推送门控: manual 模式需显式 push=True; auto 模式保持归档即推。
    # 内部 try/except 静默降级, 不影响归档返回值。
    if req.push or preferences.get_review_push_mode() == "auto":
        from app.jobs.daily_pipeline import _maybe_push_review
        _maybe_push_review(req.content, {
            "as_of": req.as_of,
            "emotion_label": req.emotion_label,
        })
    return {"ok": True, "report": report}


@router.delete("/reports/{report_id}")
def delete_report(request: Request, report_id: str):
    """删除一条复盘报告。"""
    ok = market_recap_reports.delete_report(report_id)
    return {"ok": ok}


# ================================================================
# 四步白盒复盘流水线与全局长期记忆库
# ================================================================

def _require_admin() -> None:
    owner = current_user(required=False)
    if owner is None:
        raise AuthError("未登录或会话已过期", 401, "SESSION_INVALID")
    actor = (
        require_current_session()
        if owner.session_token
        else get_store(owner.data_dir).get_user(owner.id)
    )
    if not actor or not actor["is_active"]:
        raise AuthError("未登录或账号不可用", 401, "SESSION_INVALID")
    if actor["role"] != "admin":
        raise AuthError("此操作仅限管理员", 403, "ADMIN_REQUIRED")


def _parse_iso_date(raw: str, *, field_name: str = "date") -> str:
    try:
        return date_cls.fromisoformat(raw).isoformat()
    except ValueError as exc:
        raise HTTPException(400, f"{field_name} 格式应为 YYYY-MM-DD，收到: {raw}") from exc


def _error_json(status_code: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "code": code}, status_code=status_code)


class _ReleasingCreditStreamingResponse(CreditStreamingResponse):
    """确保谁获取谁释放：无论首帧前断连或正常结束，仅单次释放自身持有的同日并发锁。"""

    def __init__(self, events, *, credit_task, release_as_of: str, release_owner: str):
        super().__init__(events, credit_task=credit_task)
        self._release_as_of = release_as_of
        self._release_owner = release_owner
        self._released = False

    def _release_once(self) -> None:
        if not self._released:
            self._released = True
            recap_pipeline.release_run(self._release_as_of, owner=self._release_owner)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release_once()


class PipelineRunRequest(BaseModel):
    as_of: str | None = None
    focus: str = ""


class PipelineRerunRequest(BaseModel):
    as_of: str
    stage: StageId
    focus: str = ""
    reuse_slice: bool = False


class PipelinePushRequest(BaseModel):
    date: str


class BatchMemoriesRequest(BaseModel):
    cards: list[MemoryCardCreate]


class DistillMemoriesRequest(BaseModel):
    source_text: str = Field(min_length=1, max_length=MAX_SOURCE_TEXT_LENGTH)
    source_note: str | None = Field(default=None, max_length=120)


@router.post("/pipeline/run")
async def run_recap_pipeline(request: Request, req: PipelineRunRequest):
    """触发四步白盒复盘（仅管理员；全部前置校验在 prepare_credit_task 前执行）。"""
    _require_admin()
    data_dir = request.app.state.repo.store.data_dir
    as_of = (
        _parse_iso_date(req.as_of, field_name="as_of")
        if req.as_of
        else recap_slices.resolve_default_as_of(data_dir)
    )
    try:
        recap_slices.check_slice_availability(data_dir, as_of)
    except recap_slices.SliceDataUnavailableError as exc:
        return _error_json(400, exc.code, exc.detail)

    owner_token = recap_pipeline.acquire_run(as_of)
    if owner_token is None:
        err = recap_pipeline.PipelineRunningError(as_of)
        return _error_json(err.status, err.code, err.detail)

    try:
        credit_task = await prepare_credit_task(request, "market_recap")
    except BaseException:
        recap_pipeline.release_run(as_of, owner=owner_token)
        raise

    return _ReleasingCreditStreamingResponse(
        recap_pipeline.stream_pipeline_run(
            data_dir, as_of, focus=req.focus, already_acquired=True,
        ),
        credit_task=credit_task,
        release_as_of=as_of,
        release_owner=owner_token,
    )


@router.post("/pipeline/rerun")
async def rerun_recap_pipeline_stage(request: Request, req: PipelineRerunRequest):
    """单步重跑指定环节（仅管理员；前置校验在 prepare_credit_task 前执行）。"""
    _require_admin()
    data_dir = request.app.state.repo.store.data_dir
    as_of = _parse_iso_date(req.as_of, field_name="as_of")
    try:
        recap_pipeline.validate_rerun_prerequisites(
            data_dir, as_of, req.stage, reuse_slice=req.reuse_slice,
        )
    except recap_pipeline.UpstreamStageMissingError as exc:
        return _error_json(exc.status, exc.code, exc.detail)
    except recap_slices.SliceDataUnavailableError as exc:
        return _error_json(400, exc.code, exc.detail)

    owner_token = recap_pipeline.acquire_run(as_of)
    if owner_token is None:
        err = recap_pipeline.PipelineRunningError(as_of)
        return _error_json(err.status, err.code, err.detail)

    try:
        credit_task = await prepare_credit_task(request, "market_recap")
    except BaseException:
        recap_pipeline.release_run(as_of, owner=owner_token)
        raise

    return _ReleasingCreditStreamingResponse(
        recap_pipeline.stream_pipeline_rerun(
            data_dir,
            as_of,
            req.stage,
            focus=req.focus,
            reuse_slice=req.reuse_slice,
            already_acquired=True,
        ),
        credit_task=credit_task,
        release_as_of=as_of,
        release_owner=owner_token,
    )


@router.get("/pipeline/archive")
def get_recap_pipeline_archive(
    request: Request,
    date: str | None = Query(default=None, description="目标交易日 YYYY-MM-DD，缺省取最新归档日"),
):
    """只读读取指定日期或最新日期的四步复盘归档（全部已登录用户可见）。"""
    data_dir = request.app.state.repo.store.data_dir
    target = _parse_iso_date(date, field_name="date") if date else None
    archive = recap_pipeline.get_archive(data_dir, target)
    if archive is None:
        resolved_date = target or recap_slices.resolve_default_as_of(data_dir)
        return {"status": "not_run", "date": resolved_date}
    return {"status": "ok", "archive": archive}


@router.get("/pipeline/dates")
def get_recap_pipeline_dates(request: Request):
    """只读返回已有四步复盘归档的日期列表（倒序）与最新可用交易日。"""
    data_dir = request.app.state.repo.store.data_dir
    return {
        "dates": recap_pipeline.list_dates(data_dir),
        "default_date": recap_slices.resolve_default_as_of(data_dir),
    }


@router.get("/pipeline/summary")
def get_recap_pipeline_summary(
    request: Request,
    date: str | None = Query(default=None, description="目标交易日 YYYY-MM-DD，缺省取最新归档日"),
):
    """只读返回晚报页影子裁决摘要徽章（全部已登录用户可见）。"""
    data_dir = request.app.state.repo.store.data_dir
    target = _parse_iso_date(date, field_name="date") if date else None
    return recap_pipeline.build_summary(data_dir, target)


@router.post("/pipeline/push")
def push_recap_pipeline(request: Request, req: PipelinePushRequest):
    """推送指定日期的四步复盘简报到已配置的外部渠道（仅管理员）。"""
    _require_admin()
    data_dir = request.app.state.repo.store.data_dir
    iso = _parse_iso_date(req.date, field_name="date")
    result = recap_pipeline.push_pipeline_report(data_dir, iso)
    if result is None:
        raise HTTPException(404, f"{iso} 尚无四步复盘归档")
    return result


@router.get("/memories")
def list_recap_memories(
    request: Request,
    stage: StageId | None = None,
):
    """只读列出全局长期记忆卡（文件缺失时内存返回 6 张默认种子卡且绝不写盘）。"""
    data_dir = request.app.state.repo.store.data_dir
    return recap_memories.list_memories(data_dir, stage=stage)


@router.post("/memories", status_code=201)
def create_recap_memory(request: Request, req: MemoryCardCreate):
    """新增单张长期记忆卡（仅管理员）。"""
    _require_admin()
    data_dir = request.app.state.repo.store.data_dir
    try:
        return recap_memories.create_memory(req, data_dir=data_dir).model_dump()
    except MemoryStorageReadError as exc:
        return _error_json(exc.status, exc.code, exc.detail)


@router.post("/memories/batch", status_code=201)
def batch_create_recap_memories(request: Request, req: BatchMemoriesRequest):
    """批量写入已确认的蒸馏草稿卡（仅管理员）。"""
    _require_admin()
    data_dir = request.app.state.repo.store.data_dir
    try:
        created = recap_memories.batch_create_memories(req.cards, data_dir=data_dir)
    except MemoryStorageReadError as exc:
        return _error_json(exc.status, exc.code, exc.detail)
    return {"cards": [card.model_dump() for card in created]}


@router.post("/memories/distill")
async def distill_recap_memories(request: Request, req: DistillMemoriesRequest):
    """从外部复盘文本蒸馏候选草稿卡（仅管理员，非流式 JSON，计入 AI 用量台账）。"""
    _require_admin()
    if not req.source_text.strip():
        raise HTTPException(400, "复盘文本不能为空")

    credit_task = await prepare_credit_task(request, "market_recap")
    outcome = "failed"
    try:
        with credit_task_scope(credit_task):
            drafts = await recap_memories.distill_memories(
                req.source_text,
                source_note=req.source_note,
            )
        outcome = "success"
        return {"drafts": [card.model_dump() for card in drafts]}
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except RecapSchemaInvalidError as exc:
        return _error_json(502, exc.code, exc.detail)
    except (CreditError, AuthError):
        raise
    except Exception as exc:  # noqa: BLE001 - 非流式 AI 异常映射为 502
        logger.warning("复盘记忆卡蒸馏失败: %s", exc, exc_info=True)
        return _error_json(502, "AI_GENERATION_FAILED", str(exc) or "复盘蒸馏失败，请稍后重试")
    finally:
        await finish_credit_task(credit_task, outcome)


@router.put("/memories/{card_id}")
def update_recap_memory(request: Request, card_id: str, req: MemoryCardUpdate):
    """局部更新指定长期记忆卡（仅管理员）。"""
    _require_admin()
    data_dir = request.app.state.repo.store.data_dir
    try:
        updated = recap_memories.update_memory(card_id, req, data_dir=data_dir)
    except MemoryStorageReadError as exc:
        return _error_json(exc.status, exc.code, exc.detail)
    if updated is None:
        raise HTTPException(404, f"记忆卡不存在: {card_id}")
    return updated.model_dump()


@router.delete("/memories/{card_id}")
def delete_recap_memory(request: Request, card_id: str):
    """删除指定长期记忆卡（仅管理员；删光后不自动复活种子卡）。"""
    _require_admin()
    data_dir = request.app.state.repo.store.data_dir
    try:
        deleted = recap_memories.delete_memory(card_id, data_dir=data_dir)
    except MemoryStorageReadError as exc:
        return _error_json(exc.status, exc.code, exc.detail)
    if not deleted:
        raise HTTPException(404, f"记忆卡不存在: {card_id}")
    return {"deleted": card_id}
