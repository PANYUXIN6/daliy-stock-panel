"""独立白盒 LLM 四步复盘微流水线、共享归档、摘要徽章、推送与管理员后台触发。

核心不变量：
- 每步调用 ai_provider.generate_ai_text 均使用全新 2-message 会话（[system, user]）；
- 上游仅传 {stage, verdict_tag(<=24), summary_80c(<=80)}，不透传推理长文；
- 归档存于 data/recap_pipeline/{YYYY-MM-DD}.json（经 date.fromisoformat 防路径穿越），
  无跨请求可变内存缓存，写盘经 path_lock + atomic_write_text 并发布 ["review"]；
- 同日并发运行经模块级 _running_dates 互斥（HTTP 409 / 后台任务静默跳过）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from app import secrets_store
from app.market_time import cn_now
from app.services import (
    ai_provider,
    recap_catalysts,
    recap_memories,
    recap_scorecard,
    recap_slices,
)
from app.services.ai_credits import credit_task_scope, get_credit_store
from app.services.fs_utils import atomic_write_text
from app.services.path_locks import path_lock
from app.services.recap_memories import (
    STAGE_IDS,
    STAGE_LABELS,
    StageId,
    strip_json_fence,
)
from app.services.shared_runtime import publish_data_update
from app.services.user_context import UserContext, user_scope

logger = logging.getLogger(__name__)

PIPELINE_VERSION = "recap-pipeline-v2"

_running_lock = threading.Lock()
_running_dates: dict[str, str] = {}


class PipelineRunningError(RuntimeError):
    """同日四步流水线已在运行，路由映射为 409 PIPELINE_ALREADY_RUNNING。"""

    def __init__(self, as_of: str) -> None:
        detail = f"{as_of} 的四步白盒复盘正在运行中，请等待当前任务完成"
        super().__init__(detail)
        self.detail = detail
        self.status = 409
        self.code = "PIPELINE_ALREADY_RUNNING"


class UpstreamStageMissingError(ValueError):
    """单步重跑缺少前置步骤，路由映射为 400 UPSTREAM_STAGE_MISSING。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status = 400
        self.code = "UPSTREAM_STAGE_MISSING"


class StageSchemaInvalidError(ValueError):
    """环节 LLM 输出重试后仍不符合 Schema 契约。"""

    def __init__(self, detail: str, *, code: str = "STAGE_SCHEMA_INVALID") -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code


def _strip_str(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


DirectionBias = Literal["bullish", "range_structural", "defensive_bearish"]
RegimePreference = Literal["multi_wave", "bypass_group", "contracting"]
StockPolarity = Literal["positive_karwei", "negative_warning"]
BranchVerdictTag = Literal["真主线扩张", "主线证伪降级轮动", "一波流套利"]


class UpstreamStageContext(BaseModel):
    stage: StageId
    verdict_tag: str = Field(min_length=1, max_length=24)
    summary_80c: str = Field(min_length=1, max_length=80)
    direction_bias: DirectionBias | None = None
    invalidation: str | None = None
    degraded_constraints: list[str] | None = None
    regime_preference: RegimePreference | None = None
    benchmark_symbols: list[str] | None = None
    branch_verdicts: list[dict[str, str]] | None = None

    @field_validator("verdict_tag", "summary_80c", mode="before")
    @classmethod
    def _clean(cls, value: Any) -> Any:
        return _strip_str(value)


UpstreamTag = UpstreamStageContext


class BranchVerdict(BaseModel):
    sector_id: str = Field(min_length=1, max_length=64)
    sector_name: str = Field(min_length=1, max_length=64)
    tag: BranchVerdictTag
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("sector_id", "sector_name", "reason", mode="before")
    @classmethod
    def _clean(cls, value: Any) -> Any:
        return _strip_str(value)


class StockWarning(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=64)
    polarity: StockPolarity
    tag: str = Field(min_length=1, max_length=24)
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("symbol", "name", "tag", "reason", mode="before")
    @classmethod
    def _clean(cls, value: Any) -> Any:
        return _strip_str(value)


class StageOutputBase(BaseModel):
    stage: StageId
    verdict_tag: str = Field(min_length=1, max_length=24)
    summary_80c: str = Field(min_length=1, max_length=80)
    key_points: list[str] = Field(default_factory=list)
    cited_memory_ids: list[str] = Field(default_factory=list)

    @field_validator("verdict_tag", "summary_80c", mode="before")
    @classmethod
    def _clean_summary(cls, value: Any) -> Any:
        return _strip_str(value)

    @field_validator("key_points", mode="before")
    @classmethod
    def _clean_points(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        return [str(item).strip() for item in value if str(item).strip()]


class IndexStyleStageOutput(StageOutputBase):
    stage: Literal["index_style"]
    direction_bias: DirectionBias
    invalidation: str | None = Field(default=None, max_length=160)


class AbnormalEcologyStageOutput(StageOutputBase):
    stage: Literal["abnormal_ecology"]
    regime_preference: RegimePreference
    benchmark_symbols: list[str] = Field(default_factory=list, max_length=5)

    @field_validator("benchmark_symbols", mode="before")
    @classmethod
    def _clean_benchmarks(cls, value: Any) -> Any:
        if value is None:
            return []
        if not isinstance(value, list):
            return value
        return [str(item).strip().upper() for item in value if str(item).strip()]


class BranchVerdictStageOutput(StageOutputBase):
    stage: Literal["branch_verdict"]
    branch_verdicts: list[BranchVerdict] = Field(default_factory=list)


class CoreExpectationStageOutput(StageOutputBase):
    stage: Literal["core_expectation"]
    stock_warnings: list[StockWarning] = Field(default_factory=list)


_STAGE_OUTPUT_MODELS: dict[StageId, type[StageOutputBase]] = {
    "index_style": IndexStyleStageOutput,
    "abnormal_ecology": AbnormalEcologyStageOutput,
    "branch_verdict": BranchVerdictStageOutput,
    "core_expectation": CoreExpectationStageOutput,
}

_STAGE_ROLES: dict[StageId, str] = {
    "index_style": (
        "你负责第 1 步【指数与风格真伪】白盒研判。请基于给定切片判定真实周期基准、"
        "深 V 属于反转节点还是斜率修正、防御权重走强属于增量进攻还是存量避险。"
        "必填 direction_bias（仅可选：bullish / range_structural / defensive_bearish）。"
        "previous_view 仅为上个交易日的待检验观点，不作行情证据；previous_scorecard 为历史客观核销记录供纠偏参考。"
        "给出本次判断可观测的失效条件。注明数据缺口，缺失周期不得视作已确认。不得将同源指标重复当作独立证据。"
    ),
    "abnormal_ecology": (
        "你负责第 2 步【投机异动生态周期】白盒研判。请基于给定切片识别市场当前奖励"
        "「进异动多波（multi_wave）」「绕异动抱团（bypass_group）」还是「生态收缩退潮（contracting）」，"
        "必填 regime_preference，并从本步切片 samples 中提取至多 5 只正在被模仿的新旧标杆股填入 benchmark_symbols。"
    ),
    "branch_verdict": (
        "你负责第 3 步【分支主线与轮动证伪】白盒研判。请结合当日/前日首封时序（seal_sequence / prev_seal_sequence）、"
        "中位健康度与巨潮公告催化（news_catalyst，fetch_unavailable 时不得断言无消息），"
        "逐一对 top_branches 全部分支定性（仅可选：真主线扩张 / 主线证伪降级轮动 / 一波流套利），"
        "按原样 sector_id 完整输出 branch_verdicts 不得遗漏。"
    ),
    "core_expectation": (
        "你负责第 4 步【核心股异动预期差检验】白盒研判。请结合上游第 3 步各分支定性（branch_verdicts）"
        "与本步切片中核心股近 5 日轨迹（recent_5d）执行同方向横向对比"
        "（无异动者是否主动卡位、前日刚绕过异动者是否加速或分歧、受限者是否只跟跌不跟涨），"
        "按本步切片 stocks 中合法 symbol 输出 stock_warnings，每条必填 polarity（positive_karwei 或 negative_warning）。"
    ),
}

_STAGE_SCHEMAS: dict[StageId, str] = {
    "index_style": (
        '{"stage":"index_style","direction_bias":"bullish|range_structural|defensive_bearish",'
        '"verdict_tag":"<=24字结论标签","summary_80c":"<=80字精炼摘要",'
        '"key_points":["客观要点1","客观要点2"],"invalidation":"<=160字，可验证的失效条件","cited_memory_ids":["M01"]}'
    ),
    "abnormal_ecology": (
        '{"stage":"abnormal_ecology","regime_preference":"multi_wave|bypass_group|contracting",'
        '"benchmark_symbols":["000001.SZ"],"verdict_tag":"<=24字结论标签","summary_80c":"<=80字精炼摘要",'
        '"key_points":["客观要点1","客观要点2"],"cited_memory_ids":["M04"]}'
    ),
    "branch_verdict": (
        '{"stage":"branch_verdict","verdict_tag":"<=24字结论标签","summary_80c":"<=80字精炼摘要",'
        '"key_points":["客观要点1"],"cited_memory_ids":["M05"],'
        '"branch_verdicts":[{"sector_id":"...","sector_name":"...","tag":"真主线扩张|主线证伪降级轮动|一波流套利","reason":"<=300字依据"}]}'
    ),
    "core_expectation": (
        '{"stage":"core_expectation","verdict_tag":"<=24字结论标签","summary_80c":"<=80字精炼摘要",'
        '"key_points":["客观要点1"],"cited_memory_ids":["M06"],'
        '"stock_warnings":[{"symbol":"000001.SZ","name":"...","polarity":"positive_karwei|negative_warning","tag":"<=24字预警标签","reason":"<=300字依据"}]}'
    ),
}


def acquire_run(as_of: str, owner: str | None = None) -> str | None:
    """尝试获取同日运行锁；成功返回持锁 token，已被占用返回 None。"""
    iso = date.fromisoformat(as_of).isoformat()
    token = owner if owner is not None else uuid.uuid4().hex
    with _running_lock:
        if iso in _running_dates:
            return None
        _running_dates[iso] = token
        return token


def release_run(as_of: str, owner: str | None = None) -> bool:
    """释放同日运行锁；提供 owner 时仅在持有者匹配时释放，防止误释他人锁。"""
    iso = date.fromisoformat(as_of).isoformat()
    with _running_lock:
        current = _running_dates.get(iso)
        if current is None:
            return False
        if owner is not None and current != owner:
            return False
        del _running_dates[iso]
        return True


def archive_path(data_dir: Path, as_of: str) -> Path:
    iso = date.fromisoformat(as_of).isoformat()
    root = Path(data_dir).resolve() / "recap_pipeline"
    target = root / f"{iso}.json"
    if target.resolve().parent != root:
        raise ValueError("非法的复盘归档路径")
    return target


def list_dates(data_dir: Path) -> list[str]:
    """倒序返回已有四步复盘归档的合法交易日期列表（纯只读）。"""
    root = Path(data_dir) / "recap_pipeline"
    if not root.is_dir():
        return []
    dates: list[str] = []
    for path in root.glob("*.json"):
        try:
            iso = date.fromisoformat(path.stem).isoformat()
        except ValueError:
            continue
        if path.stem == iso:
            dates.append(iso)
    return sorted(set(dates), reverse=True)


def _normalize_archive(raw: dict[str, Any]) -> dict[str, Any]:
    """向后兼容历史归档：补齐 skipped_memories、revision、verification_status 与 v2 枚举默认值。"""
    stages = raw.get("stages")
    if not isinstance(stages, dict):
        return raw
    for stage_id, entry in stages.items():
        if not isinstance(entry, dict):
            continue
        snaps = entry.get("injected_memories_snapshot")
        if isinstance(snaps, list):
            for snap in snaps:
                if not isinstance(snap, dict):
                    continue
                snap.setdefault("revision", 1)
                snap.setdefault("verification_status", "unassessed")
                snap.setdefault("invalidation_condition", "")
                snap.setdefault("injection_status", "full")
                if not isinstance(snap.get("missing_data"), list):
                    snap["missing_data"] = []
                snap.setdefault("runtime_constraint", None)
        skipped = entry.get("skipped_memories")
        if not isinstance(skipped, list):
            entry["skipped_memories"] = []
        else:
            for item in skipped:
                if not isinstance(item, dict):
                    continue
                item.setdefault("revision", 1)
                item.setdefault("verification_status", "unassessed")
                if not isinstance(item.get("missing_data"), list):
                    item["missing_data"] = []
                item.setdefault("reason", "")
        output = entry.get("output")
        if isinstance(output, dict):
            if stage_id == "index_style":
                output.setdefault("direction_bias", None)
            elif stage_id == "abnormal_ecology":
                output.setdefault("regime_preference", None)
                if not isinstance(output.get("benchmark_symbols"), list):
                    output["benchmark_symbols"] = []
            elif stage_id == "core_expectation":
                warnings = output.get("stock_warnings")
                if isinstance(warnings, list):
                    for sw in warnings:
                        if isinstance(sw, dict):
                            sw.setdefault("polarity", "negative_warning")
    return raw


def get_archive(data_dir: Path, as_of: str | None = None) -> dict[str, Any] | None:
    """纯只读读取指定日期或最新日期的四步复盘归档；无归档或损坏返回 None。"""
    target_date = date.fromisoformat(as_of).isoformat() if as_of else (
        list_dates(data_dir)[0] if list_dates(data_dir) else None
    )
    if not target_date:
        return None
    path = archive_path(data_dir, target_date)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        logger.warning("复盘流水线归档损坏(%s)", path, exc_info=True)
        return None
    return _normalize_archive(raw) if isinstance(raw, dict) else None


def is_archive_complete(data_dir: Path, as_of: str) -> bool:
    archive = get_archive(data_dir, as_of)
    if not archive:
        return False
    stages = archive.get("stages") or {}
    return all(
        isinstance(stages.get(stage), dict)
        and stages[stage].get("status") == "done"
        and stages[stage].get("output") is not None
        for stage in STAGE_IDS
    )


def _save_archive(data_dir: Path, as_of: str, archive: dict[str, Any]) -> None:
    base = Path(data_dir)
    path = archive_path(base, as_of)
    with path_lock(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(archive, ensure_ascii=False, indent=2))
    publish_data_update(base, ["review"])


def _compute_archive_status(stages: dict[str, Any]) -> Literal["completed", "partial", "failed"]:
    done_count = sum(
        1 for stage in STAGE_IDS
        if isinstance(stages.get(stage), dict) and stages[stage].get("status") == "done"
    )
    if done_count == len(STAGE_IDS):
        return "completed"
    if done_count > 0:
        return "partial"
    return "failed"


def _format_memory_for_llm(card: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": card["id"],
        "title": card["title"],
        "condition": card["condition"],
        "principle": card["principle"],
    }
    invalidation = str(card.get("invalidation_condition") or "").strip()
    if invalidation:
        payload["invalidation_condition"] = invalidation
    if card.get("injection_status") == "degraded":
        payload["data_status"] = "degraded"
        payload["missing_data"] = list(card.get("missing_data") or [])
        if card.get("runtime_constraint"):
            payload["runtime_constraint"] = str(card["runtime_constraint"])
    return payload


def build_stage_messages(
    stage: StageId,
    data_slice: dict[str, Any],
    upstream_tags: list[dict[str, Any]],
    injected_memories: list[dict[str, Any]],
    *,
    focus: str = "",
    retry_error: str | None = None,
) -> list[dict[str, str]]:
    """构造严格 2-message ([system, user]) 的无状态单步提示词。"""
    memories_text = (
        json.dumps(
            [_format_memory_for_llm(card) for card in injected_memories],
            ensure_ascii=False,
        )
        if injected_memories
        else "[]"
    )
    system_prompt = (
        f"{_STAGE_ROLES[stage]}\n\n"
        "反证与纪律要求：\n"
        "1. 只能依据本环节客观数据切片与上游结论标签做判断，严禁编造或脑补切片中不存在的新闻、公告、行情、缺失周期或个股数据。\n"
        "2. 仅在切片事实明确匹配下方注入的长期记忆卡时，在 cited_memory_ids 中引用该卡片 id；不匹配请留空数组 []。\n"
        "3. 若记忆卡附带 invalidation_condition（反证条件），须核对切片是否命中反证特征并在结论中说明。\n"
        '4. 遇到 data_status="degraded" 的记忆卡时，必须严格遵守其 runtime_constraint（结论限制），不得脑补 missing_data 中的缺失维度或越级下结论，并在 key_points 中明确注明数据缺口。\n'
        "5. 时间信号（如日线或 60 分钟低九）与位置条件（如距 20 日低点距离）必须分开陈述，不得将观察到时间信号直接解释为全部条件均已满足。\n"
        "6. verdict_tag 不超过 24 字，summary_80c 不超过 80 字。\n"
        "7. 只输出一个合法 JSON 对象，不要附加额外说明。\n\n"
        f"严格输出 JSON Schema 示例：\n{_STAGE_SCHEMAS[stage]}\n\n"
        f"本环节本次参与的长期记忆卡：\n{memories_text}"
    )

    user_sections = [
        f"上游环节结论标签（仅摘要）：\n{json.dumps(upstream_tags, ensure_ascii=False)}",
        f"本环节客观数据切片（{stage}）：\n{json.dumps(data_slice, ensure_ascii=False)}",
    ]
    focus_clean = ai_provider.sanitize_focus(focus)
    if focus_clean:
        user_sections.append(f"本次关注重点：{focus_clean}")
    if retry_error:
        user_sections.append(
            "上一次输出未通过 JSON/Schema 校验，请修正后仅输出合法 JSON 对象。\n"
            f"错误详情：{retry_error}"
        )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "\n\n".join(user_sections)},
    ]


def _validate_stage_output(
    stage: StageId,
    raw_text: str,
    allowed_memory_ids: set[str],
    data_slice: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cleaned = strip_json_fence(raw_text)
    if not cleaned:
        raise ValueError("AI 返回内容为空")
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("环节输出顶层必须为 JSON 对象")
    parsed.setdefault("stage", stage)
    if parsed.get("stage") != stage:
        raise ValueError(f"stage 字段必须为 {stage!r}，收到 {parsed.get('stage')!r}")
    model_cls = _STAGE_OUTPUT_MODELS[stage]
    validated = model_cls.model_validate(parsed)
    dumped = validated.model_dump()

    # 实体白名单与覆盖强校验（§5.1）
    sl = data_slice if isinstance(data_slice, dict) else {}
    if stage == "abnormal_ecology":
        valid_s2_syms = {
            str(item.get("symbol") or "").strip().upper()
            for item in (sl.get("samples") or [])
            if isinstance(item, dict) and item.get("symbol")
        }
        dedup_bm: list[str] = []
        seen_bm: set[str] = set()
        for sym in dumped.get("benchmark_symbols") or []:
            norm = str(sym).strip().upper()
            if norm not in valid_s2_syms:
                raise ValueError(f"benchmark_symbols 包含不在本步切片样本中的股票代码: {norm}")
            if norm not in seen_bm:
                seen_bm.add(norm)
                dedup_bm.append(norm)
        dumped["benchmark_symbols"] = dedup_bm

    elif stage == "branch_verdict":
        top_branches = [b for b in (sl.get("top_branches") or []) if isinstance(b, dict)]
        valid_sids = {
            str(b.get("sector_id") or "").strip()
            for b in top_branches
            if str(b.get("sector_id") or "").strip()
        }
        name_to_sids: dict[str, list[str]] = {}
        sid_to_name: dict[str, str] = {}
        for b in top_branches:
            sid = str(b.get("sector_id") or "").strip()
            sname = str(b.get("sector_name") or "").strip()
            if sid:
                sid_to_name[sid] = sname or sid
                if sname:
                    name_to_sids.setdefault(sname, []).append(sid)
        unique_name_to_sid = {k: v[0] for k, v in name_to_sids.items() if len(v) == 1}
        branch_verdicts = dumped.get("branch_verdicts") or []
        if not valid_sids:
            if branch_verdicts:
                raise ValueError("当日切片无热门分支，branch_verdicts 必须为空列表 []")
        else:
            covered_sids: set[str] = set()
            for bv in branch_verdicts:
                sid = str(bv.get("sector_id") or "").strip()
                if sid not in valid_sids:
                    if sid in unique_name_to_sid:
                        sid = unique_name_to_sid[sid]
                        bv["sector_id"] = sid
                        bv["sector_name"] = sid_to_name.get(sid, bv.get("sector_name") or sid)
                    else:
                        raise ValueError(f"branch_verdicts 包含非法 sector_id: {sid}")
                covered_sids.add(sid)
            missing = sorted(valid_sids - covered_sids)
            if missing:
                raise ValueError(f"branch_verdicts 未完整覆盖当日全部热门分支，缺失: {', '.join(missing)}")

    elif stage == "core_expectation":
        valid_syms = {
            str(st.get("symbol") or "").strip().upper()
            for st in (sl.get("stocks") or [])
            if isinstance(st, dict) and st.get("symbol")
        }
        for sw in dumped.get("stock_warnings") or []:
            sym = str(sw.get("symbol") or "").strip().upper()
            sw["symbol"] = sym
            if sym not in valid_syms:
                raise ValueError(f"stock_warnings 包含不在本步切片中的非法股票代码: {sym}")

    # 仅保留当次注入快照内合法卡片 ID，去重保序
    seen_ids: set[str] = set()
    filtered_ids: list[str] = []
    for mid in dumped.get("cited_memory_ids") or []:
        if mid in allowed_memory_ids and mid not in seen_ids:
            seen_ids.add(mid)
            filtered_ids.append(mid)
    dumped["cited_memory_ids"] = filtered_ids
    return dumped


async def _run_single_stage_llm(
    stage: StageId,
    data_slice: dict[str, Any],
    upstream_tags: list[dict[str, Any]],
    injected_memories: list[dict[str, Any]],
    *,
    focus: str = "",
) -> dict[str, Any]:
    allowed_ids = {str(card["id"]) for card in injected_memories}
    retry_error: str | None = None
    for attempt in range(2):
        messages = build_stage_messages(
            stage,
            data_slice,
            upstream_tags,
            injected_memories,
            focus=focus,
            retry_error=retry_error,
        )
        raw = await ai_provider.generate_ai_text(
            messages,
            temperature=0.2,
            max_tokens=None,
        )
        try:
            return _validate_stage_output(stage, raw, allowed_ids, data_slice)
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            retry_error = str(exc)
            logger.warning(
                "复盘环节 %s 输出校验失败 (attempt %d/2): %s",
                stage, attempt + 1, retry_error,
            )
            if attempt == 1:
                raise StageSchemaInvalidError(
                    f"环节 {stage} 输出未通过 Schema 校验: {retry_error}"
                ) from exc
    raise StageSchemaInvalidError(f"环节 {stage} 输出未通过 Schema 校验")


def _collect_upstream_tags(stages: dict[str, Any], up_to_stage: StageId) -> list[dict[str, Any]]:
    idx = STAGE_IDS.index(up_to_stage)
    tags: list[dict[str, Any]] = []
    for stage in STAGE_IDS[:idx]:
        entry = stages.get(stage)
        if not isinstance(entry, dict) or entry.get("status") != "done":
            continue
        output = entry.get("output")
        if not isinstance(output, dict):
            continue
        kwargs: dict[str, Any] = {
            "stage": stage,
            "verdict_tag": str(output["verdict_tag"]),
            "summary_80c": str(output["summary_80c"]),
        }
        if stage == "index_style":
            if output.get("direction_bias") is not None:
                kwargs["direction_bias"] = output["direction_bias"]
            if output.get("invalidation"):
                kwargs["invalidation"] = str(output["invalidation"])
            constraints = [
                str(snap["runtime_constraint"])
                for snap in (entry.get("injected_memories_snapshot") or [])
                if isinstance(snap, dict)
                and snap.get("injection_status") == "degraded"
                and snap.get("runtime_constraint")
            ]
            if constraints:
                kwargs["degraded_constraints"] = constraints
        elif stage == "abnormal_ecology":
            if output.get("regime_preference") is not None:
                kwargs["regime_preference"] = output["regime_preference"]
            bms = output.get("benchmark_symbols")
            if isinstance(bms, list) and bms:
                kwargs["benchmark_symbols"] = [str(s) for s in bms[:5]]
        elif stage == "branch_verdict":
            bvs = output.get("branch_verdicts")
            if isinstance(bvs, list):
                kwargs["branch_verdicts"] = [
                    {
                        "sector_id": str(v.get("sector_id") or ""),
                        "sector_name": str(v.get("sector_name") or ""),
                        "tag": str(v.get("tag") or ""),
                    }
                    for v in bvs
                    if isinstance(v, dict)
                ]
        ctx = UpstreamStageContext(**kwargs)
        tags.append(ctx.model_dump(exclude_none=True))
    return tags


def validate_rerun_prerequisites(
    data_dir: Path,
    as_of: str,
    stage: StageId,
    *,
    reuse_slice: bool = False,
) -> dict[str, Any]:
    """单步重跑前置校验：上游 1..k-1 必须全部成功归档，且切片可用。"""
    iso = date.fromisoformat(as_of).isoformat()
    stage_idx = STAGE_IDS.index(stage)
    archive = get_archive(data_dir, iso)
    existing_stages = (archive or {}).get("stages") or {}
    for upstream in STAGE_IDS[:stage_idx]:
        entry = existing_stages.get(upstream)
        if (
            not isinstance(entry, dict)
            or entry.get("status") != "done"
            or not isinstance(entry.get("output"), dict)
        ):
            raise UpstreamStageMissingError(
                f"重跑 {stage} 前须先完成上游环节 {upstream}"
            )
    if reuse_slice:
        prev_entry = existing_stages.get(stage)
        if not (isinstance(prev_entry, dict) and isinstance(prev_entry.get("data_slice"), dict)):
            recap_slices.check_slice_availability(data_dir, iso)
    else:
        recap_slices.check_slice_availability(data_dir, iso)
    return archive or {
        "as_of": iso,
        "status": "failed",
        "updated_at": cn_now().isoformat(timespec="seconds"),
        "evening_report_available": False,
        "degraded_without_evening_report": True,
        "stages": {},
    }


def _emit(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _safe_sync_scorecard(data_dir: Path, as_of: str) -> None:
    try:
        recap_scorecard.sync_scorecard(data_dir, as_of)
    except Exception:  # noqa: BLE001 - 核销同步失败记录日志，不阻断复盘流水线
        logger.warning("复盘核销台账同步失败(%s)", as_of, exc_info=True)


_PREFETCH_BUDGET_S = 20.0


def _safe_prefetch_announcements(
    data_dir: Path,
    as_of: str,
    *,
    budget_s: float = _PREFETCH_BUDGET_S,
) -> None:
    try:
        recap_catalysts.prefetch_recap_announcements(data_dir, as_of, budget_s=budget_s)
    except Exception:  # noqa: BLE001 - 公告预取异常记录日志，不阻断第 3 步切片装配
        logger.warning("复盘巨潮公告预取失败(%s)", as_of, exc_info=True)


async def _run_prefetch_with_budget(
    data_dir: Path,
    as_of: str,
    *,
    budget_s: float | None = None,
) -> None:
    eff_budget = _PREFETCH_BUDGET_S if budget_s is None else max(0.0, float(budget_s))
    try:
        await asyncio.wait_for(
            asyncio.to_thread(_safe_prefetch_announcements, data_dir, as_of, budget_s=eff_budget),
            timeout=eff_budget,
        )
    except TimeoutError:
        logger.warning("复盘巨潮公告预取超过总预算(%.2fs)，已超时跳过(%s)", eff_budget, as_of)


async def stream_pipeline_run(
    data_dir: Path,
    as_of: str,
    *,
    focus: str = "",
    already_acquired: bool = False,
) -> AsyncIterator[str]:
    """顺序执行 4 步全新上下文研判，流式输出 NDJSON 并逐阶段原子归档。"""
    iso = date.fromisoformat(as_of).isoformat()
    base = Path(data_dir)
    owner_token: str | None = None
    if not already_acquired:
        owner_token = acquire_run(iso)
        if owner_token is None:
            raise PipelineRunningError(iso)

    try:
        await asyncio.to_thread(recap_memories.ensure_seeded, base)
        await asyncio.to_thread(_safe_sync_scorecard, base, iso)
        avail = await asyncio.to_thread(recap_slices.check_slice_availability, base, iso)
        archive: dict[str, Any] = {
            "version": PIPELINE_VERSION,
            "as_of": iso,
            "status": "failed",
            "updated_at": cn_now().isoformat(timespec="seconds"),
            "evening_report_available": avail["evening_report_available"],
            "degraded_without_evening_report": avail["degraded_without_evening_report"],
            "stages": {},
        }

        for index, stage in enumerate(STAGE_IDS, start=1):
            yield _emit({"type": "stage_start", "stage": stage, "index": index})
            t0 = time.perf_counter()
            if stage == "branch_verdict":
                await _run_prefetch_with_budget(base, iso)
            data_slice, meta = await asyncio.to_thread(
                recap_slices.build_stage_slice, base, iso, stage,
            )
            archive["evening_report_available"] = meta["evening_report_available"]
            archive["degraded_without_evening_report"] = meta["degraded_without_evening_report"]
            injected, skipped = await asyncio.to_thread(
                recap_memories.select_stage_memories, stage, data_slice, data_dir=base,
            )
            upstream_tags = _collect_upstream_tags(archive["stages"], stage)
            yield _emit({
                "type": "stage_slice",
                "stage": stage,
                "data_slice": data_slice,
                "upstream_tags": upstream_tags,
                "injected_memories_snapshot": injected,
                "skipped_memories": skipped,
            })

            try:
                output = await _run_single_stage_llm(
                    stage, data_slice, upstream_tags, injected, focus=focus,
                )
            except StageSchemaInvalidError as exc:
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                archive["stages"][stage] = {
                    "status": "error",
                    "elapsed_ms": elapsed_ms,
                    "data_slice": data_slice,
                    "upstream_tags": upstream_tags,
                    "injected_memories_snapshot": injected,
                    "skipped_memories": skipped,
                    "output": None,
                    "stale_upstream": False,
                    "error": exc.detail,
                }
                archive["status"] = _compute_archive_status(archive["stages"])
                archive["updated_at"] = cn_now().isoformat(timespec="seconds")
                await asyncio.to_thread(_save_archive, base, iso, archive)
                yield _emit({
                    "type": "error",
                    "stage": stage,
                    "code": exc.code,
                    "message": exc.detail,
                })
                yield _emit({"type": "done", "as_of": iso, "status": archive["status"]})
                return
            except Exception as exc:  # noqa: BLE001 - 流式单步异常归档为部分/失败态并发送错误帧
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                logger.warning("复盘环节 %s 执行失败(%s): %s", stage, iso, exc, exc_info=True)
                msg = getattr(exc, "detail", None) or str(exc) or "环节执行失败，请稍后重试"
                code = getattr(exc, "code", None) or "STAGE_EXECUTION_FAILED"
                archive["stages"][stage] = {
                    "status": "error",
                    "elapsed_ms": elapsed_ms,
                    "data_slice": data_slice,
                    "upstream_tags": upstream_tags,
                    "injected_memories_snapshot": injected,
                    "skipped_memories": skipped,
                    "output": None,
                    "stale_upstream": False,
                    "error": msg,
                }
                archive["status"] = _compute_archive_status(archive["stages"])
                archive["updated_at"] = cn_now().isoformat(timespec="seconds")
                await asyncio.to_thread(_save_archive, base, iso, archive)
                yield _emit({"type": "error", "stage": stage, "code": code, "message": msg})
                yield _emit({"type": "done", "as_of": iso, "status": archive["status"]})
                return

            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            archive["stages"][stage] = {
                "status": "done",
                "elapsed_ms": elapsed_ms,
                "data_slice": data_slice,
                "upstream_tags": upstream_tags,
                "injected_memories_snapshot": injected,
                "skipped_memories": skipped,
                "output": output,
                "stale_upstream": False,
                "error": None,
            }
            archive["status"] = _compute_archive_status(archive["stages"])
            archive["updated_at"] = cn_now().isoformat(timespec="seconds")
            await asyncio.to_thread(_save_archive, base, iso, archive)
            yield _emit({
                "type": "stage_done",
                "stage": stage,
                "output": output,
                "elapsed_ms": elapsed_ms,
            })

        await asyncio.to_thread(_safe_sync_scorecard, base, iso)
        yield _emit({"type": "done", "as_of": iso, "status": archive["status"]})
    finally:
        if owner_token is not None:
            release_run(iso, owner=owner_token)


async def stream_pipeline_rerun(
    data_dir: Path,
    as_of: str,
    stage: StageId,
    *,
    focus: str = "",
    reuse_slice: bool = False,
    already_acquired: bool = False,
) -> AsyncIterator[str]:
    """单步重跑指定环节：保留下游旧结果并标记 stale_upstream=True。"""
    iso = date.fromisoformat(as_of).isoformat()
    base = Path(data_dir)
    owner_token: str | None = None
    if not already_acquired:
        owner_token = acquire_run(iso)
        if owner_token is None:
            raise PipelineRunningError(iso)

    try:
        await asyncio.to_thread(recap_memories.ensure_seeded, base)
        archive = await asyncio.to_thread(
            validate_rerun_prerequisites, base, iso, stage, reuse_slice=reuse_slice,
        )
        archive = json.loads(json.dumps(archive, ensure_ascii=False))
        stages = archive.setdefault("stages", {})
        stage_idx = STAGE_IDS.index(stage)

        yield _emit({"type": "stage_start", "stage": stage, "index": stage_idx + 1})
        t0 = time.perf_counter()
        prev_entry = stages.get(stage)
        if reuse_slice and isinstance(prev_entry, dict) and isinstance(prev_entry.get("data_slice"), dict):
            data_slice = prev_entry["data_slice"]
        else:
            await asyncio.to_thread(_safe_sync_scorecard, base, iso)
            if stage == "branch_verdict":
                await _run_prefetch_with_budget(base, iso)
            data_slice, meta = await asyncio.to_thread(
                recap_slices.build_stage_slice, base, iso, stage,
            )
            archive["evening_report_available"] = meta["evening_report_available"]
            archive["degraded_without_evening_report"] = meta["degraded_without_evening_report"]

        injected, skipped = await asyncio.to_thread(
            recap_memories.select_stage_memories, stage, data_slice, data_dir=base,
        )
        upstream_tags = _collect_upstream_tags(stages, stage)
        yield _emit({
            "type": "stage_slice",
            "stage": stage,
            "data_slice": data_slice,
            "upstream_tags": upstream_tags,
            "injected_memories_snapshot": injected,
            "skipped_memories": skipped,
        })

        try:
            output = await _run_single_stage_llm(
                stage, data_slice, upstream_tags, injected, focus=focus,
            )
        except StageSchemaInvalidError as exc:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            stages[stage] = {
                "status": "error",
                "elapsed_ms": elapsed_ms,
                "data_slice": data_slice,
                "upstream_tags": upstream_tags,
                "injected_memories_snapshot": injected,
                "skipped_memories": skipped,
                "output": None,
                "stale_upstream": False,
                "error": exc.detail,
            }
            archive["status"] = _compute_archive_status(stages)
            archive["updated_at"] = cn_now().isoformat(timespec="seconds")
            await asyncio.to_thread(_save_archive, base, iso, archive)
            yield _emit({
                "type": "error",
                "stage": stage,
                "code": exc.code,
                "message": exc.detail,
            })
            yield _emit({"type": "done", "as_of": iso, "status": archive["status"]})
            return
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            msg = getattr(exc, "detail", None) or str(exc) or "单步重跑失败，请稍后重试"
            code = getattr(exc, "code", None) or "STAGE_EXECUTION_FAILED"
            stages[stage] = {
                "status": "error",
                "elapsed_ms": elapsed_ms,
                "data_slice": data_slice,
                "upstream_tags": upstream_tags,
                "injected_memories_snapshot": injected,
                "skipped_memories": skipped,
                "output": None,
                "stale_upstream": False,
                "error": msg,
            }
            archive["status"] = _compute_archive_status(stages)
            archive["updated_at"] = cn_now().isoformat(timespec="seconds")
            await asyncio.to_thread(_save_archive, base, iso, archive)
            yield _emit({"type": "error", "stage": stage, "code": code, "message": msg})
            yield _emit({"type": "done", "as_of": iso, "status": archive["status"]})
            return

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        stages[stage] = {
            "status": "done",
            "elapsed_ms": elapsed_ms,
            "data_slice": data_slice,
            "upstream_tags": upstream_tags,
            "injected_memories_snapshot": injected,
            "skipped_memories": skipped,
            "output": output,
            "stale_upstream": False,
            "error": None,
        }
        # 重跑成功后保留下游 k+1..4 旧结果并标记 stale_upstream=True
        for downstream in STAGE_IDS[stage_idx + 1 :]:
            if isinstance(stages.get(downstream), dict):
                stages[downstream]["stale_upstream"] = True

        archive["version"] = PIPELINE_VERSION
        archive["status"] = _compute_archive_status(stages)
        archive["updated_at"] = cn_now().isoformat(timespec="seconds")
        await asyncio.to_thread(_save_archive, base, iso, archive)
        await asyncio.to_thread(_safe_sync_scorecard, base, iso)
        yield _emit({
            "type": "stage_done",
            "stage": stage,
            "output": output,
            "elapsed_ms": elapsed_ms,
        })
        yield _emit({"type": "done", "as_of": iso, "status": archive["status"]})
    finally:
        if owner_token is not None:
            release_run(iso, owner=owner_token)


BadgeTone = Literal["positive", "warning", "danger", "neutral"]


def _infer_badge_tone(tag: str, *, stage: StageId) -> BadgeTone:
    if stage == "branch_verdict":
        if tag == "真主线扩张":
            return "positive"
        if tag == "主线证伪降级轮动":
            return "danger"
        if tag == "一波流套利":
            return "warning"
    danger_kw = ("证伪", "失真", "退潮", "瓦解", "破位", "冰点", "弱", "崩塌", "跟跌", "诱多", "失血", "警示", "高危")
    warning_kw = ("轮动", "分歧", "谨慎", "观望", "待确认", "斜率", "避险", "套利", "预警", "承压", "偏弱")
    positive_kw = ("扩张", "共振", "主升", "确认", "强势", "卡位", "加速", "回暖", "宽松", "偏强", "进攻")
    if any(kw in tag for kw in danger_kw):
        return "danger"
    if any(kw in tag for kw in warning_kw):
        return "warning"
    if any(kw in tag for kw in positive_kw):
        return "positive"
    return "neutral"


def build_summary(data_dir: Path, as_of: str | None = None) -> dict[str, Any]:
    """构建晚报页只读影子摘要徽章；至少完成 index_style 返 status='ok'，否则 'not_run'。"""
    target_date = (
        date.fromisoformat(as_of).isoformat()
        if as_of
        else (list_dates(data_dir)[0] if list_dates(data_dir) else "")
    )
    archive = get_archive(data_dir, target_date) if target_date else None
    empty = {
        "status": "not_run",
        "date": target_date,
        "mindset_badge": None,
        "branch_badges": {},
        "stock_badges": {},
    }
    if not archive:
        return empty
    stages = archive.get("stages") or {}
    s1 = stages.get("index_style")
    if not isinstance(s1, dict) or s1.get("status") != "done" or not isinstance(s1.get("output"), dict):
        return empty
    s1_out = s1["output"]
    mindset_badge = {
        "tag": str(s1_out.get("verdict_tag") or ""),
        "reason": str(s1_out.get("summary_80c") or ""),
        "tone": _infer_badge_tone(str(s1_out.get("verdict_tag") or ""), stage="index_style"),
        "stage": "index_style",
        "stale_upstream": bool(s1.get("stale_upstream", False)),
    }

    branch_badges: dict[str, dict[str, Any]] = {}
    s3 = stages.get("branch_verdict")
    if isinstance(s3, dict) and s3.get("status") == "done" and isinstance(s3.get("output"), dict):
        s3_stale = bool(s3.get("stale_upstream", False))
        verdicts_list = s3["output"].get("branch_verdicts") or []
        # 优先按 sector_id 精确索引，次级按 sector_name 回退匹配
        for item in verdicts_list:
            sid = str(item.get("sector_id") or "").strip()
            if not sid:
                continue
            sname = str(item.get("sector_name") or "").strip()
            tag = str(item.get("tag") or "")
            branch_badges[sid] = {
                "tag": tag,
                "reason": str(item.get("reason") or ""),
                "tone": _infer_badge_tone(tag, stage="branch_verdict"),
                "stage": "branch_verdict",
                "stale_upstream": s3_stale,
                "sector_id": sid,
                "sector_name": sname,
            }
        for item in verdicts_list:
            sid = str(item.get("sector_id") or "").strip()
            sname = str(item.get("sector_name") or "").strip()
            if sname and sname not in branch_badges:
                tag = str(item.get("tag") or "")
                branch_badges[sname] = {
                    "tag": tag,
                    "reason": str(item.get("reason") or ""),
                    "tone": _infer_badge_tone(tag, stage="branch_verdict"),
                    "stage": "branch_verdict",
                    "stale_upstream": s3_stale,
                    "sector_id": sid,
                    "sector_name": sname,
                }

    stock_badges: dict[str, dict[str, Any]] = {}
    s4 = stages.get("core_expectation")
    if isinstance(s4, dict) and s4.get("status") == "done" and isinstance(s4.get("output"), dict):
        s4_stale = bool(s4.get("stale_upstream", False))
        for item in s4["output"].get("stock_warnings") or []:
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym:
                continue
            tag = str(item.get("tag") or "")
            polarity = str(item.get("polarity") or "negative_warning")
            tone: BadgeTone = "positive" if polarity == "positive_karwei" else "danger"
            stock_badges[sym] = {
                "tag": tag,
                "reason": str(item.get("reason") or ""),
                "tone": tone,
                "polarity": polarity,
                "stage": "core_expectation",
                "stale_upstream": s4_stale,
            }

    return {
        "status": "ok",
        "date": str(archive.get("as_of") or target_date),
        "mindset_badge": mindset_badge,
        "branch_badges": branch_badges,
        "stock_badges": stock_badges,
    }


def render_pipeline_markdown(archive: dict[str, Any]) -> str:
    """将四步白盒复盘归档渲染为外部渠道可推送的 Markdown 简报。"""
    as_of = str(archive.get("as_of") or "")
    lines = [f"# {as_of} 四步白盒复盘简报", ""]
    if archive.get("degraded_without_evening_report"):
        lines.append("> 提示：目标日无正式晚报定稿，分支与核心股环节已按盘眼/主线降级生成。")
        lines.append("")
    stages = archive.get("stages") or {}
    for idx, stage in enumerate(STAGE_IDS, start=1):
        label = STAGE_LABELS[stage]
        entry = stages.get(stage)
        if not isinstance(entry, dict) or entry.get("status") != "done" or not isinstance(entry.get("output"), dict):
            lines.append(f"## {idx}. {label}（未完成）")
            lines.append("")
            continue
        out = entry["output"]
        stale = "（上游已变更，待重跑）" if entry.get("stale_upstream") else ""
        lines.append(f"## {idx}. {label}：{out.get('verdict_tag', '')}{stale}")
        if out.get("summary_80c"):
            lines.append(f"- 摘要：{out['summary_80c']}")
        cited = out.get("cited_memory_ids") or []
        if cited:
            lines.append(f"- 命中记忆：{' '.join(f'#{cid}' for cid in cited)}")
        for pt in out.get("key_points") or []:
            lines.append(f"- {pt}")
        for bv in out.get("branch_verdicts") or []:
            lines.append(
                f"- 分支【{bv.get('sector_name', bv.get('sector_id', ''))}】"
                f"{bv.get('tag', '')}：{bv.get('reason', '')}"
            )
        for sw in out.get("stock_warnings") or []:
            lines.append(
                f"- 核心【{sw.get('name', sw.get('symbol', ''))}({sw.get('symbol', '')})】"
                f"{sw.get('tag', '')}：{sw.get('reason', '')}"
            )
        lines.append("")
    return "\n".join(lines).strip()


def push_pipeline_report(data_dir: Path, as_of: str) -> dict[str, Any] | None:
    """推送指定日期的四步复盘简报；无归档返回 None。"""
    from app.jobs.daily_pipeline import push_review_channels

    iso = date.fromisoformat(as_of).isoformat()
    archive = get_archive(data_dir, iso)
    if archive is None:
        return None
    markdown = render_pipeline_markdown(archive)
    return push_review_channels(
        markdown,
        {"as_of": iso, "subtitle": f"{iso} · 四步白盒复盘"},
        title="每日四步白盒复盘",
    )


async def run_admin_background_pipeline(
    data_dir: Path,
    trade_date: str,
    owner_id: str,
) -> dict[str, Any]:
    """管理员盘后自动触发入口（按 trade_date 幂等、静默互斥、独立计费结算、不外发推送）。"""
    iso = date.fromisoformat(trade_date).isoformat()
    base = Path(data_dir)
    if not owner_id:
        logger.info("盘后四步复盘跳过(%s): 缺少管理员 owner_id", iso)
        return {"status": "skipped", "reason": "missing_owner_id"}
    if not secrets_store.get_ai_key():
        logger.info("盘后四步复盘跳过(%s): 未配置 AI API Key", iso)
        return {"status": "skipped", "reason": "missing_ai_key"}
    if is_archive_complete(base, iso):
        logger.info("盘后四步复盘幂等跳过(%s): 当日已有完整 4 步归档", iso)
        return {"status": "skipped", "reason": "already_completed"}
    owner_token = acquire_run(iso)
    if owner_token is None:
        logger.info("盘后四步复盘并发跳过(%s): 同日任务正在运行", iso)
        return {"status": "skipped", "reason": "already_running"}

    try:
        try:
            await asyncio.to_thread(recap_slices.check_slice_availability, base, iso)
        except recap_slices.SliceDataUnavailableError as exc:
            logger.info("盘后四步复盘跳过(%s): %s", iso, exc.detail)
            return {"status": "skipped", "reason": "slice_unavailable"}

        request_id = f"recap-auto-{iso}-{uuid.uuid4().hex[:8]}"
        credit_store = get_credit_store(base)
        task = await asyncio.to_thread(
            credit_store.begin_admin_background_task,
            owner_id,
            "market_recap",
            request_id,
        )
        owner_ctx = UserContext(owner_id, "admin", base)
        outcome: Literal["success", "failed", "cancelled"] = "failed"
        final_status = "failed"
        try:
            with user_scope(owner_ctx), credit_task_scope(task):
                async for line in stream_pipeline_run(base, iso, already_acquired=True):
                    ev = json.loads(line)
                    if ev.get("type") == "done":
                        final_status = str(ev.get("status") or "failed")
            outcome = "success" if final_status == "completed" else "failed"
            return {"status": final_status, "as_of": iso, "task_id": task.id}
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            await asyncio.to_thread(task.finish, outcome)
    finally:
        release_run(iso, owner=owner_token)
