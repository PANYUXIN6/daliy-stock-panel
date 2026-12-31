"""四步白盒复盘、长期记忆库、市场快照与榜单 API。"""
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
    recap_memories,
    recap_pipeline,
    recap_scorecard,
    recap_slices,
)
from app.services.ai_credit_stream import (
    CreditStreamingResponse,
    finish_credit_task,
    prepare_credit_task,
)
from app.services.ai_credits import CreditError, credit_task_scope
from app.services.auth import AuthError, get_store, require_current_session
from app.services.recap_memories import (
    MAX_SOURCE_TEXT_LENGTH,
    MemoryCardCreate,
    MemoryCardUpdate,
    MemoryStorageReadError,
    MemoryValidationError,
    RecapSchemaInvalidError,
    StageId,
)
from app.services.user_context import current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/market-recap", tags=["market-recap"])


_PUBLICATION_FIELDS = ("as_of", "published", "published_at", "overview")


def _project_publication(payload: dict) -> dict:
    return {field: payload.get(field) for field in _PUBLICATION_FIELDS}


@router.get("/publication")
def publication(request: Request, date: date_cls | None = None):
    from app.services.review_publication import get_publication
    return _project_publication(get_publication(request.app.state.repo.store.data_dir, date))


@router.get("/init")
def get_recap_init(
    request: Request,
    date: str | None = Query(
        default=None,
        description="复盘目标日 YYYY-MM-DD；缺省按 resolve_default_as_of 确定",
    ),
):
    """复盘页只读初始化聚合：单次返回日期列表、默认日、发布摘要、归档核销与龙虎榜。"""
    from app.services.review_publication import get_publication

    data_dir = request.app.state.repo.store.data_dir
    target_iso = _parse_iso_date(date, field_name="date") if date else None
    default_date = recap_slices.resolve_default_as_of(data_dir)
    resolved_date = target_iso or default_date
    resolved_day = date_cls.fromisoformat(resolved_date)

    dates = recap_pipeline.list_dates(data_dir)
    pub = _project_publication(get_publication(data_dir, resolved_day))

    archive = recap_pipeline.get_archive(data_dir, resolved_date)
    if archive is None:
        archive_payload: dict = {"status": "not_run", "date": resolved_date}
    else:
        archive_date = str(archive.get("as_of") or resolved_date)
        day_scorecard = (
            recap_scorecard.get_day_scorecard(data_dir, archive_date)
            if archive_date
            else None
        )
        archive_payload = {"status": "ok", "archive": archive, "scorecard": day_scorecard}

    dt_payload = dragon_tiger.get_dragon_tiger(data_dir, resolved_day)

    return {
        "dates": dates,
        "default_date": default_date,
        "resolved_date": resolved_date,
        "publication": pub,
        "archive": archive_payload,
        "dragon_tiger": dt_payload,
    }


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
    """只读读取指定日期或最新日期的四步复盘归档（全部已登录用户可见，附带当日核销记录）。"""
    data_dir = request.app.state.repo.store.data_dir
    target = _parse_iso_date(date, field_name="date") if date else None
    archive = recap_pipeline.get_archive(data_dir, target)
    if archive is None:
        resolved_date = target or recap_slices.resolve_default_as_of(data_dir)
        return {"status": "not_run", "date": resolved_date}
    archive_date = str(archive.get("as_of") or target or "")
    day_scorecard = recap_scorecard.get_day_scorecard(data_dir, archive_date) if archive_date else None
    return {"status": "ok", "archive": archive, "scorecard": day_scorecard}


@router.get("/pipeline/scorecard")
def get_recap_pipeline_scorecard(
    request: Request,
    date: str | None = Query(default=None, description="复盘目标日 YYYY-MM-DD，缺省返回完整核销台账"),
):
    """只读读取四步复盘零 LLM 客观核销台账（全部已登录用户可见）。"""
    data_dir = request.app.state.repo.store.data_dir
    if date:
        iso = _parse_iso_date(date, field_name="date")
        return {
            "status": "ok",
            "date": iso,
            "scorecard": recap_scorecard.get_day_scorecard(data_dir, iso),
        }
    return recap_scorecard.load_scorecard(data_dir) or {
        "version": recap_scorecard.SCORECARD_VERSION,
        "updated_at": None,
        "days": {},
        "memory_stats": {},
    }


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
    """只读列出全局长期记忆卡（文件缺失时内存返回 6 张默认种子卡且绝不写盘，附当前 revision 客观胜率）。"""
    data_dir = request.app.state.repo.store.data_dir
    result = recap_memories.list_memories(data_dir, stage=stage)
    stats_map = recap_scorecard.get_memory_stats(data_dir)
    for card in result["cards"]:
        key = f"{card['id']}@r{card.get('revision', 1)}"
        card["memory_stats"] = stats_map.get(key)
    return result


@router.post("/memories", status_code=201)
def create_recap_memory(request: Request, req: MemoryCardCreate):
    """新增单张长期记忆卡（仅管理员）。"""
    _require_admin()
    data_dir = request.app.state.repo.store.data_dir
    try:
        return recap_memories.create_memory(req, data_dir=data_dir).model_dump()
    except (MemoryStorageReadError, MemoryValidationError) as exc:
        return _error_json(exc.status, exc.code, exc.detail)


@router.post("/memories/batch", status_code=201)
def batch_create_recap_memories(request: Request, req: BatchMemoriesRequest):
    """批量写入已确认的蒸馏草稿卡（仅管理员）。"""
    _require_admin()
    data_dir = request.app.state.repo.store.data_dir
    try:
        created = recap_memories.batch_create_memories(req.cards, data_dir=data_dir)
    except (MemoryStorageReadError, MemoryValidationError) as exc:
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
    except (MemoryStorageReadError, MemoryValidationError) as exc:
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
