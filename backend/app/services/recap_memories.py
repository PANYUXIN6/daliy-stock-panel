"""全局长期复盘记忆库（data/recap_memories.json）与复盘思路蒸馏。

职责边界：
- 全局共享只读、管理员独占写入（权限门控由路由层与中间件负责）；
- 读接口（list_memories / get_enabled_memories_for_stage / freeze_stage_snapshot）严格只读，
  文件不存在时直接在内存返回 6 张默认种子卡且绝不写盘；
- 首次写操作持久化种子卡并置 seeded=True，删光全部卡片后保留 seeded=True, cards=[] 防止复活；
- 所有写盘经 path_lock + atomic_write_text 原子执行，落盘后发布 ["review"] 数据更新事件。
"""
from __future__ import annotations

import json
import logging
import math
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app.config import settings
from app.market_time import cn_now
from app.services import ai_provider
from app.services.fs_utils import atomic_write_text
from app.services.path_locks import path_lock
from app.services.shared_runtime import publish_data_update

logger = logging.getLogger(__name__)

StageId = Literal[
    "index_style",
    "abnormal_ecology",
    "branch_verdict",
    "core_expectation",
]

VerificationStatus = Literal[
    "unassessed",
    "pending",
    "verified",
    "deprecated",
]

InjectionStatus = Literal["full", "degraded"]

DataFactId = Literal[
    "sh_daily_2d",
    "sh_daily_nine",
    "sh_position_20d",
    "sh_structure_ready",
    "sh_low_tests_comparable",
    "sh_intraday_5d",
    "intraday_session_amount",
    "cyb_daily_2d",
    "market_amount_20d",
    "market_amount_60d",
    "market_amount_ytd",
    "breadth_2d",
    "breadth_loss_metrics",
    "attack_mainline_2d",
    "previous_view",
    "evening_report",
    "ecology_samples_ready",
    "branch_mid_health_ready",
    "branch_seal_order_ready",
    "branch_catalysts_ready",
    "core_expectation_metrics_ready",
    "core_5d_trajectory_ready",
]

STAGE_IDS: tuple[StageId, ...] = (
    "index_style",
    "abnormal_ecology",
    "branch_verdict",
    "core_expectation",
)

STAGE_LABELS: dict[StageId, str] = {
    "index_style": "指数与风格真伪",
    "abnormal_ecology": "投机异动生态周期",
    "branch_verdict": "分支主线与轮动证伪",
    "core_expectation": "核心股异动预期差检验",
}

SUBSTANTIVE_LOGIC_FIELDS: tuple[str, ...] = (
    "stage",
    "condition",
    "principle",
    "invalidation_condition",
    "data_requirements",
)

MAX_SOURCE_TEXT_LENGTH = 12_000
_SEED_UPDATED_AT = "2026-01-01T00:00:00+08:00"
_FENCE_FULL_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
_FENCE_SEARCH_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n?```", re.DOTALL | re.IGNORECASE)


class RecapSchemaInvalidError(ValueError):
    """LLM 蒸馏或结构化输出重试后仍不符合 Schema 契约。"""

    def __init__(self, detail: str, *, code: str = "AI_SCHEMA_INVALID") -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code


class MemoryStorageReadError(RuntimeError):
    """写前严格读取长期记忆库失败，中止写入以防空列表覆盖原数据。"""

    def __init__(self, detail: str, *, code: str = "MEMORY_STORAGE_UNAVAILABLE") -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status = 503


class MemoryValidationError(ValueError):
    """记忆卡业务规则或跨环节数据依赖校验失败。"""

    def __init__(self, detail: str, *, code: str = "MEMORY_VALIDATION_ERROR") -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status = 400


@dataclass(frozen=True)
class DataFactSpec:
    id: DataFactId
    label: str
    stages: tuple[StageId, ...]
    check: Callable[[dict[str, Any]], bool]
    constraint: str | Callable[[dict[str, Any]], str]


def _get_dict(obj: Any, *keys: str) -> dict[str, Any]:
    cur = obj
    for key in keys:
        if not isinstance(cur, dict):
            return {}
        cur = cur.get(key)
    return cur if isinstance(cur, dict) else {}


def _is_finite_num(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_sh_daily_2d(data_slice: dict[str, Any]) -> bool:
    sh = _get_dict(data_slice, "indices", "000001.SH")
    days = sh.get("continuous_days")
    daily = sh.get("daily")
    if not (_is_int(days) and days >= 2 and isinstance(daily, list) and len(daily) >= 2):
        return False
    for row in daily[-2:]:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            return False
        if not all(_is_finite_num(row[idx]) for idx in (2, 3, 4)):
            return False
    return True


def _check_sh_daily_nine(data_slice: dict[str, Any]) -> bool:
    sh = _get_dict(data_slice, "indices", "000001.SH")
    days = sh.get("continuous_days")
    return _is_int(days) and days >= 14 and isinstance(sh.get("daily_nine"), dict)


def _check_sh_position_20d(data_slice: dict[str, Any]) -> bool:
    sh = _get_dict(data_slice, "indices", "000001.SH")
    days = sh.get("continuous_days")
    if not (_is_int(days) and days >= 20):
        return False
    level20 = _get_dict(sh, "levels", "20")
    ma20 = _get_dict(sh, "ma").get("20")
    return (
        _is_finite_num(level20.get("low"))
        and ("high" not in level20 or _is_finite_num(level20.get("high")))
        and _is_finite_num(ma20)
    )


def _check_sh_structure_ready(data_slice: dict[str, Any]) -> bool:
    return isinstance(_get_dict(data_slice, "indices", "000001.SH").get("structure"), dict)


def _sh_low_tests_state(
    data_slice: dict[str, Any],
) -> Literal["ready", "not_applicable", "missing_structure", "missing_metrics"]:
    structure = _get_dict(data_slice, "indices", "000001.SH").get("structure")
    if not isinstance(structure, dict):
        return "missing_structure"
    low_tests = structure.get("low_tests")
    if not isinstance(low_tests, list) or len(low_tests) != 2:
        return "not_applicable"
    first, second = low_tests[0], low_tests[1]
    if not (isinstance(first, dict) and isinstance(second, dict)):
        return "missing_structure"
    if not (_is_finite_num(first.get("low")) and _is_finite_num(second.get("low"))):
        return "missing_structure"
    first_low = float(first["low"])
    second_low = float(second["low"])
    if first_low <= 0 or second_low <= 0:
        return "missing_structure"
    if abs(second_low / first_low - 1.0) > 0.01 + 1e-9:
        return "not_applicable"
    for entry in (first, second):
        breadth = entry.get("breadth")
        if not (
            _is_finite_num(entry.get("close_position"))
            and _is_finite_num(entry.get("amount"))
            and isinstance(breadth, dict)
            and _is_finite_num(breadth.get("down_pct"))
        ):
            return "missing_metrics"
    return "ready"


def _check_sh_low_tests_comparable(data_slice: dict[str, Any]) -> bool:
    return _sh_low_tests_state(data_slice) in ("ready", "not_applicable")


def _constraint_sh_low_tests_comparable(data_slice: dict[str, Any]) -> str:
    if _sh_low_tests_state(data_slice) == "missing_structure":
        return "缺少上证连续日线波段结构输入，无法判断是否形成回撤或二次探底形态，亦禁止确认承接改善"
    return "二次探底形态已成立，但实际两次探底日的量能/收盘位置/同口径广度对比数据不全，允许分析回撤结构，禁止确认承接改善"


def _check_sh_intraday_5d(data_slice: dict[str, Any]) -> bool:
    return _get_dict(data_slice, "intraday", "indices", "000001.SH").get("triggers") is not None


def _sh_intraday_gap_summary(data_slice: dict[str, Any]) -> str:
    gaps = _get_dict(data_slice, "intraday", "indices", "000001.SH").get("gaps")
    if isinstance(gaps, dict) and gaps:
        return "；".join(f"{day} {reason}" for day, reason in sorted(gaps.items()))
    return ""


def _constraint_sh_intraday_5d(data_slice: dict[str, Any]) -> str:
    gap_text = _sh_intraday_gap_summary(data_slice)
    detail = f"缺口：{gap_text}" if gap_text else "有效完整交易日不足 5 日"
    return f"上证 60 分钟线缺失（{detail}），禁止判断小时线低九或双周期共振，输出须注明小时线缺失"


def _check_intraday_session_amount(data_slice: dict[str, Any]) -> bool:
    chg = _get_dict(data_slice, "intraday", "change_pct")
    return _is_finite_num(chg.get("am")) and _is_finite_num(chg.get("pm"))


def _check_cyb_daily_2d(data_slice: dict[str, Any]) -> bool:
    cyb = _get_dict(data_slice, "indices", "399006.SZ")
    days = cyb.get("continuous_days")
    daily = cyb.get("daily")
    if not (_is_int(days) and days >= 2 and isinstance(daily, list) and daily):
        return False
    last = daily[-1]
    return isinstance(last, (list, tuple)) and len(last) >= 6 and _is_finite_num(last[5])


def _check_market_amount_20d(data_slice: dict[str, Any]) -> bool:
    amt = _get_dict(data_slice, "market_amount")
    return _is_finite_num(amt.get("today")) and _is_finite_num(_get_dict(amt, "mean").get("20"))


def _check_market_amount_60d(data_slice: dict[str, Any]) -> bool:
    amt = _get_dict(data_slice, "market_amount")
    return (
        _is_finite_num(amt.get("today"))
        and _is_finite_num(amt.get("prev"))
        and _is_finite_num(_get_dict(amt, "percentile").get("60"))
    )


def _check_market_amount_ytd(data_slice: dict[str, Any]) -> bool:
    ytd = _get_dict(data_slice, "market_amount").get("ytd_low")
    return isinstance(ytd, dict) and bool(ytd.get("date")) and _is_finite_num(ytd.get("amount"))


def _check_breadth_2d(data_slice: dict[str, Any]) -> bool:
    last10 = _get_dict(data_slice, "breadth_history").get("last10")
    if not isinstance(last10, list) or len(last10) < 2:
        return False
    for entry in last10[-2:]:
        if not isinstance(entry, dict):
            return False
        vals = entry.get("values")
        if not isinstance(vals, dict) or not _is_finite_num(vals.get("down_pct")):
            return False
    return True


def _check_breadth_loss_metrics(data_slice: dict[str, Any]) -> bool:
    last10 = _get_dict(data_slice, "breadth_history").get("last10")
    if not isinstance(last10, list) or not last10:
        return False
    today = last10[-1]
    vals = today.get("values") if isinstance(today, dict) else None
    if not isinstance(vals, dict):
        return False
    return all(
        _is_finite_num(vals.get(key))
        for key in ("strong_down_pct", "limit_down", "prev_lu_big_loss_rate")
    )


def _check_attack_mainline_2d(data_slice: dict[str, Any]) -> bool:
    attack = _get_dict(data_slice, "attack")
    top5_by_day = attack.get("top5_by_day")
    if not isinstance(top5_by_day, dict) or len(top5_by_day) < 2:
        return False
    days = sorted(top5_by_day.keys())[-2:]
    as_of = data_slice.get("as_of")
    if isinstance(as_of, str) and as_of and days[-1] != as_of:
        return False
    prev_top = top5_by_day.get(days[0])
    today_top = top5_by_day.get(days[1])
    if not (isinstance(prev_top, dict) and prev_top and isinstance(today_top, dict) and today_top):
        return False
    for concept in prev_top.keys() & today_top.keys():
        prev_row = prev_top.get(concept)
        today_row = today_top.get(concept)
        if not (isinstance(prev_row, dict) and isinstance(today_row, dict)):
            return False
        if not (
            _is_finite_num(prev_row.get("limit_up_count"))
            and _is_finite_num(today_row.get("limit_up_count"))
        ):
            return False
    leaders = attack.get("prior_leaders")
    if not isinstance(leaders, dict):
        return False
    sample = leaders.get("sample")
    valid = leaders.get("valid")
    if not (_is_int(sample) and _is_int(valid) and sample > 0 and valid == sample):
        return False
    return "mean_change" not in leaders or _is_finite_num(leaders.get("mean_change"))


def _check_previous_view(data_slice: dict[str, Any]) -> bool:
    prev = data_slice.get("previous_view")
    return isinstance(prev, dict) and bool(prev)


def _check_evening_report(data_slice: dict[str, Any]) -> bool:
    return data_slice.get("evening_report_available") is True


def _check_ecology_samples_ready(data_slice: dict[str, Any]) -> bool:
    samples = data_slice.get("samples")
    return isinstance(samples, list) and len(samples) > 0


def _check_branch_mid_health_ready(data_slice: dict[str, Any]) -> bool:
    branches = data_slice.get("top_branches")
    return (
        isinstance(branches, list)
        and len(branches) > 0
        and all(isinstance(b, dict) and isinstance(b.get("mid_health"), dict) for b in branches)
    )


def _check_branch_seal_order_ready(data_slice: dict[str, Any]) -> bool:
    branches = data_slice.get("top_branches")
    return (
        isinstance(branches, list)
        and len(branches) > 0
        and all(isinstance(b, dict) and b.get("seal_sequence") is not None for b in branches)
    )


def _check_branch_catalysts_ready(data_slice: dict[str, Any]) -> bool:
    top_branches = data_slice.get("top_branches")
    if not isinstance(top_branches, list) or not top_branches:
        return False
    nc = data_slice.get("news_catalyst")
    if not isinstance(nc, dict):
        return False
    branches_map = nc.get("branches")
    if not isinstance(branches_map, dict):
        return False
    for br in top_branches[:5]:
        if not isinstance(br, dict):
            return False
        sid = str(br.get("sector_id") or "")
        entry = branches_map.get(sid)
        if not isinstance(entry, dict):
            return False
        if entry.get("status") == "fetch_unavailable":
            return False
        covered = entry.get("covered_leaders")
        total = entry.get("total_leaders")
        if not (_is_int(covered) and _is_int(total) and covered == total):
            return False
    return True


def _check_core_expectation_metrics_ready(data_slice: dict[str, Any]) -> bool:
    if (
        data_slice.get("evening_report_available") is False
        or data_slice.get("degraded_without_evening_report") is True
    ):
        return False
    stocks = data_slice.get("stocks")
    if not isinstance(stocks, list) or not stocks:
        return False
    return any(
        isinstance(s, dict)
        and isinstance(s.get("remaining_abnormal_headroom"), dict)
        and _is_finite_num(s.get("beta_pos"))
        and _is_finite_num(s.get("beta_neg"))
        for s in stocks
    )


def _check_core_5d_trajectory_ready(data_slice: dict[str, Any]) -> bool:
    stocks = data_slice.get("stocks")
    if not isinstance(stocks, list) or not stocks:
        return False
    for stock in stocks:
        if not isinstance(stock, dict):
            return False
        recent = stock.get("recent_5d")
        if not isinstance(recent, list) or len(recent) < 5:
            return False
        valid_dates: set[str] = set()
        for row in recent:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                return False
            ds = row[0]
            if not isinstance(ds, str) or len(ds) != 10:
                return False
            valid_dates.add(ds)
        if len(valid_dates) < 5:
            return False
    return True


_INDEX_ONLY: tuple[StageId, ...] = ("index_style",)

DATA_FACT_REGISTRY: dict[DataFactId, DataFactSpec] = {
    "sh_daily_2d": DataFactSpec(
        "sh_daily_2d", "上证近两日正式日线", _INDEX_ONLY, _check_sh_daily_2d,
        "缺少上证今昨正式日线，无法判断止跌与低点变化",
    ),
    "sh_daily_nine": DataFactSpec(
        "sh_daily_nine", "上证日线低九序列", _INDEX_ONLY, _check_sh_daily_nine,
        "上证连续日线不足 14 日，日线低九不可用，禁止判断日线时间窗口或双周期共振，输出须注明日线序列缺失",
    ),
    "sh_position_20d": DataFactSpec(
        "sh_position_20d", "上证20日区间与MA20", _INDEX_ONLY, _check_sh_position_20d,
        "缺少上证 20 日连续日线，禁止确认处于 20 日低点支撑区域或站上 MA20",
    ),
    "sh_structure_ready": DataFactSpec(
        "sh_structure_ready", "上证波段结构输入", _INDEX_ONLY, _check_sh_structure_ready,
        "缺少上证连续日线波段结构输入，无法分析反弹后回撤结构",
    ),
    "sh_low_tests_comparable": DataFactSpec(
        "sh_low_tests_comparable", "二次探底对比数据", _INDEX_ONLY, _check_sh_low_tests_comparable,
        _constraint_sh_low_tests_comparable,
    ),
    "sh_intraday_5d": DataFactSpec(
        "sh_intraday_5d", "上证近5日60分钟线", _INDEX_ONLY, _check_sh_intraday_5d,
        _constraint_sh_intraday_5d,
    ),
    "intraday_session_amount": DataFactSpec(
        "intraday_session_amount", "上下午分时段指数成交额", _INDEX_ONLY, _check_intraday_session_amount,
        "缺少上下午分时段指数成交额对比，不拆分日内缩量节奏",
    ),
    "cyb_daily_2d": DataFactSpec(
        "cyb_daily_2d", "创业板近两日正式日线", _INDEX_ONLY, _check_cyb_daily_2d,
        "缺少创业板日线表现，禁止确认市场共振启动",
    ),
    "market_amount_20d": DataFactSpec(
        "market_amount_20d", "沪深20日成交额均值", _INDEX_ONLY, _check_market_amount_20d,
        "缺少沪深 20 日均额，禁止确认放量突破均额（行情升级受限）",
    ),
    "market_amount_60d": DataFactSpec(
        "market_amount_60d", "沪深60日成交额分位", _INDEX_ONLY, _check_market_amount_60d,
        "缺少沪深 60 日成交额分位，禁止确认近期极致缩量",
    ),
    "market_amount_ytd": DataFactSpec(
        "market_amount_ytd", "年初至今成交额全覆盖", _INDEX_ONLY, _check_market_amount_ytd,
        "年初至今成交额覆盖不全，仅可评价 60 日分位，禁止宣称年内地量",
    ),
    "breadth_2d": DataFactSpec(
        "breadth_2d", "今昨同口径市场广度", _INDEX_ONLY, _check_breadth_2d,
        "缺少同口径今昨两日市场广度，禁止确认下跌面收窄或广度共振",
    ),
    "breadth_loss_metrics": DataFactSpec(
        "breadth_loss_metrics", "极端亏钱效应反证指标", _INDEX_ONLY, _check_breadth_loss_metrics,
        "缺少极端亏钱效应反证指标，输出须注明强跌/跌停/昨涨停大亏率缺失",
    ),
    "attack_mainline_2d": DataFactSpec(
        "attack_mainline_2d", "连续两日主线扩散与昨日标杆反馈", _INDEX_ONLY, _check_attack_mainline_2d,
        "缺少完整主线扩散或昨日标杆全样本反馈，禁止确认行情升级",
    ),
    "previous_view": DataFactSpec(
        "previous_view", "上一交易日复盘观点", _INDEX_ONLY, _check_previous_view,
        "缺少上一交易日第一步观点，跳过前日观点回检",
    ),
    "evening_report": DataFactSpec(
        "evening_report", "当日正式晚报定稿", STAGE_IDS, _check_evening_report,
        "当日无正式晚报定稿，当前基于降级切片判断",
    ),
    "ecology_samples_ready": DataFactSpec(
        "ecology_samples_ready", "异动与绕异动样本反馈", ("abnormal_ecology",), _check_ecology_samples_ready,
        "缺少近期进异动/绕异动样本反馈，禁止确认市场生态体制切换或新标杆成型",
    ),
    "branch_mid_health_ready": DataFactSpec(
        "branch_mid_health_ready", "分支中位股健康度指标", ("branch_verdict",), _check_branch_mid_health_ready,
        "缺少分支中位股健康度指标，禁止以中位崩塌为依据证伪主线",
    ),
    "branch_seal_order_ready": DataFactSpec(
        "branch_seal_order_ready", "分支盘中首封先后序", ("branch_verdict",), _check_branch_seal_order_ready,
        "缺少当日分支盘中首封时序数据，禁止判断先封领涨与后排跟风先后顺序",
    ),
    "branch_catalysts_ready": DataFactSpec(
        "branch_catalysts_ready", "分支领涨股公告催化快照", ("branch_verdict",), _check_branch_catalysts_ready,
        "分支领涨股近 5 日公告催化覆盖不全，不得断言分支无公告催化或凭空假设利好/利空消息",
    ),
    "core_expectation_metrics_ready": DataFactSpec(
        "core_expectation_metrics_ready", "核心股异动空间与顺逆风指标", ("core_expectation",),
        _check_core_expectation_metrics_ready,
        "缺少核心股异动剩余空间与顺逆风 Beta 指标，禁止进行三核异动不对称约束交叉证伪",
    ),
    "core_5d_trajectory_ready": DataFactSpec(
        "core_5d_trajectory_ready", "核心股近5日量价轨迹", ("core_expectation",),
        _check_core_5d_trajectory_ready,
        "缺少核心股近 5 日量价轨迹序列，禁止仅凭单日截面推断连续趋势或分歧演化",
    ),
}


def _strip_required_str(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


def _strip_optional_note(value: Any) -> Any:
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else value


def _dedupe_facts(values: list[DataFactId]) -> list[DataFactId]:
    return list(dict.fromkeys(values))


class CardDataRequirements(BaseModel):
    all_of: list[DataFactId] = Field(default_factory=list)
    any_of: list[DataFactId] = Field(default_factory=list)
    optional: list[DataFactId] = Field(default_factory=list)

    @field_validator("all_of", "any_of", "optional", mode="after")
    @classmethod
    def _dedupe(cls, value: list[DataFactId]) -> list[DataFactId]:
        return _dedupe_facts(value)

    def is_empty(self) -> bool:
        return not (self.all_of or self.any_of or self.optional)


def _validate_stage_requirements(
    stage: StageId,
    reqs: CardDataRequirements | None,
) -> None:
    if reqs is None:
        return
    for fact_id in (*reqs.all_of, *reqs.any_of, *reqs.optional):
        spec = DATA_FACT_REGISTRY.get(fact_id)
        if spec is None:
            raise MemoryValidationError(
                f"未知的数据依赖项: {fact_id}",
                code="INVALID_DATA_REQUIREMENTS",
            )
        if stage not in spec.stages:
            raise MemoryValidationError(
                f"该记忆卡依赖的「{spec.label}」不适用于「{STAGE_LABELS[stage]}」环节",
                code="INVALID_DATA_REQUIREMENTS",
            )


class MemoryDraftCard(BaseModel):
    stage: StageId
    title: str = Field(min_length=1, max_length=60)
    condition: str = Field(min_length=1, max_length=300)
    principle: str = Field(min_length=1, max_length=500)
    invalidation_condition: str = Field(default="", max_length=300)
    source_note: str = Field(default="", max_length=120)

    @field_validator("title", "condition", "principle", mode="before")
    @classmethod
    def _clean_text(cls, value: Any) -> Any:
        return _strip_required_str(value)

    @field_validator("invalidation_condition", "source_note", mode="before")
    @classmethod
    def _clean_note(cls, value: Any) -> Any:
        return _strip_optional_note(value)


class MemoryCardCreate(MemoryDraftCard):
    verification_status: VerificationStatus = "pending"
    enabled: bool = False
    data_requirements: CardDataRequirements | None = None

    @model_validator(mode="after")
    def _validate_business_rules(self) -> MemoryCardCreate:
        _validate_stage_requirements(self.stage, self.data_requirements)
        if self.verification_status == "deprecated" and self.enabled:
            raise MemoryValidationError(
                "已弃用的记忆卡禁止启用",
                code="DEPRECATED_CARD_CANNOT_ENABLE",
            )
        return self


class MemoryCardUpdate(BaseModel):
    stage: StageId | None = None
    title: str | None = Field(default=None, min_length=1, max_length=60)
    condition: str | None = Field(default=None, min_length=1, max_length=300)
    principle: str | None = Field(default=None, min_length=1, max_length=500)
    invalidation_condition: str | None = Field(default=None, max_length=300)
    verification_status: VerificationStatus | None = None
    enabled: bool | None = None
    source_note: str | None = Field(default=None, max_length=120)
    data_requirements: CardDataRequirements | None = None

    @field_validator("title", "condition", "principle", mode="before")
    @classmethod
    def _clean_text(cls, value: Any) -> Any:
        if value is None:
            return None
        return _strip_required_str(value)

    @field_validator("invalidation_condition", "source_note", mode="before")
    @classmethod
    def _clean_note(cls, value: Any) -> Any:
        if value is None:
            return None
        return value.strip() if isinstance(value, str) else value


class MemoryCard(MemoryDraftCard):
    id: str = Field(min_length=1, max_length=32)
    verification_status: VerificationStatus = "unassessed"
    revision: int = Field(default=1, ge=1)
    enabled: bool = True
    data_requirements: CardDataRequirements | None = None
    updated_at: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _validate_business_rules(self) -> MemoryCard:
        _validate_stage_requirements(self.stage, self.data_requirements)
        if self.verification_status == "deprecated" and self.enabled:
            raise MemoryValidationError(
                "已弃用的记忆卡禁止启用",
                code="DEPRECATED_CARD_CANNOT_ENABLE",
            )
        return self


_INITIAL_SEED_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "M01",
        "stage": "index_style",
        "title": "护盘失真与止跌 K 次日确认",
        "condition": "上证站上 5 日线但创业板持续弱于 5 日线，或下跌通道出现单日深 V 反抽时",
        "principle": "上证失真看创业板与 5 日线；单边下跌中深 V 默认仅修正斜率，次日缩量走弱即证伪。",
        "invalidation_condition": "创业板同步站稳 5 日线且次日放量收阳反包、市场下跌面明显收窄时，护盘失真或斜率修正判断失效。",
        "verification_status": "unassessed",
        "revision": 1,
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "data_requirements": {
            "all_of": ["sh_daily_2d", "cyb_daily_2d"],
            "any_of": [],
            "optional": ["breadth_2d"],
        },
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M02",
        "stage": "index_style",
        "title": "红利平推的存量失血镜像",
        "condition": "银行、煤炭、公用事业、石油石化、交通运输等防御权重走高，伴随缩量或大容量成长趋势池走弱时",
        "principle": "防御权重走高若伴随缩量及大容量成长趋势池负反馈，定性为被动避险对冲而非风险偏好回暖。",
        "invalidation_condition": "两市放量突破 20 日均额且大容量成长趋势池同步走强、赚钱效应扩散时，存量避险失血定性失效。",
        "verification_status": "unassessed",
        "revision": 1,
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "data_requirements": {
            "all_of": ["sh_daily_2d"],
            "any_of": [],
            "optional": ["market_amount_20d", "breadth_2d"],
        },
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M03",
        "stage": "index_style",
        "title": "推仓三要素缺一不重仓",
        "condition": "评估市场周期基准、进攻节奏与仓位上限时",
        "principle": "仅在节点 × 主线 × 核心共振时推仓；无节点无主线期只围绕高地位独立核心局部交易。",
        "invalidation_condition": "节点信号、连续主线扩散与核心领涨反馈三要素同时成立且无极端亏钱反证时，控仓限制解除。",
        "verification_status": "unassessed",
        "revision": 1,
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "data_requirements": {
            "all_of": ["sh_daily_2d"],
            "any_of": [],
            "optional": ["attack_mainline_2d", "breadth_2d", "evening_report"],
        },
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M04",
        "stage": "abnormal_ecology",
        "title": "异动标杆试错与模仿切换",
        "condition": "对比近窗口进异动组反馈与绕异动标杆表现、研判投机风格时",
        "principle": "观察进异动组死亡率与首只绕异动赚钱标杆；抱团风格成型后会弱化板块后排效应，核心间呈半独立运行。",
        "invalidation_condition": "监管尺度逆转或原标杆股连续大面跌停导致模仿效应中止时，原异动生态体制判断失效。",
        "verification_status": "unassessed",
        "revision": 1,
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "data_requirements": {
            "all_of": ["ecology_samples_ready"],
            "any_of": [],
            "optional": ["evening_report"],
        },
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M05",
        "stage": "branch_verdict",
        "title": "中位股亏钱效应证伪主线",
        "condition": "按主线观察的热门分支出现中位股高大面率、明显负反馈或中位崩塌降级时",
        "principle": "按主线观察的新题材若出现中位股巨大亏钱效应，立即降级为轮动一波流做法，砍中后排只留最高地位核心。",
        "invalidation_condition": "分支中位股次日反包修复、晋级率回升且无批量核按钮跌停时，主线证伪降级结论失效。",
        "verification_status": "unassessed",
        "revision": 1,
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "data_requirements": {
            "all_of": ["branch_mid_health_ready"],
            "any_of": [],
            "optional": ["branch_seal_order_ready", "branch_catalysts_ready", "evening_report"],
        },
        "updated_at": _SEED_UPDATED_AT,
    },
    {
        "id": "M06",
        "stage": "core_expectation",
        "title": "三核异动不对称约束交叉证伪",
        "condition": "同方向核心股横向比较剩余异动空间、前日绕异动次日表现与顺逆风强弱时",
        "principle": "同方向核心股中，无异动者不卡位反走弱 + 绕过异动者不加速反分歧 + 受异动者跟跌不跟涨，即判定板块进攻合力瓦解。",
        "invalidation_condition": "无异动核心主动放量卡位封板、绕异动标杆次日延续加速且受限核心抗跌企稳时，合力瓦解判断失效。",
        "verification_status": "unassessed",
        "revision": 1,
        "enabled": True,
        "source_note": "内置初始记忆卡",
        "data_requirements": {
            "all_of": ["core_expectation_metrics_ready"],
            "any_of": [],
            "optional": ["core_5d_trajectory_ready", "evening_report"],
        },
        "updated_at": _SEED_UPDATED_AT,
    },
)

_SEED_BY_ID: dict[str, dict[str, Any]] = {spec["id"]: spec for spec in _INITIAL_SEED_SPECS}


def _base_dir(data_dir: Path | None = None) -> Path:
    return Path(data_dir) if data_dir is not None else Path(settings.data_dir)


def memories_path(data_dir: Path | None = None) -> Path:
    return _base_dir(data_dir) / "recap_memories.json"


def default_seed_cards() -> list[MemoryCard]:
    return [MemoryCard.model_validate(spec) for spec in _INITIAL_SEED_SPECS]


def _backfill_builtin_cards(cards: list[MemoryCard]) -> tuple[list[MemoryCard], bool]:
    """对 revision==1 且 data_requirements is None 的内置 M01-M06 原位幂等补齐反证与依赖，不升 revision 且保留原 enabled。"""
    changed = False
    out: list[MemoryCard] = []
    for card in cards:
        seed = _SEED_BY_ID.get(card.id)
        if seed is not None and card.revision == 1 and card.data_requirements is None:
            seed_reqs = seed.get("data_requirements")
            reqs_obj = CardDataRequirements.model_validate(seed_reqs) if seed_reqs is not None else None
            invalidation = card.invalidation_condition.strip() or str(seed.get("invalidation_condition") or "")
            out.append(
                card.model_copy(
                    update={
                        "invalidation_condition": invalidation,
                        "data_requirements": reqs_obj,
                    }
                )
            )
            changed = True
        else:
            out.append(card)
    return out, changed


def _now_iso() -> str:
    return cn_now().isoformat(timespec="seconds")


def _new_card_id(existing_ids: set[str]) -> str:
    while True:
        candidate = f"M_{uuid.uuid4().hex[:8]}"
        if candidate not in existing_ids:
            return candidate


def _read_state_readonly(path: Path) -> tuple[bool, list[MemoryCard]]:
    """纯只读读取记忆库；文件不存在时直接返回内存默认种子卡且绝不写盘。"""
    if not path.exists():
        return True, default_seed_cards()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        logger.warning("recap_memories.json 损坏，按空记忆库降级读取: %s", path, exc_info=True)
        return True, []
    if not isinstance(raw, dict):
        logger.warning("recap_memories.json 顶层非对象，按空记忆库降级读取: %s", path)
        return True, []
    seeded = bool(raw.get("seeded", True))
    raw_cards = raw.get("cards")
    if not seeded and not raw_cards:
        return False, default_seed_cards()
    if not isinstance(raw_cards, list):
        logger.warning("recap_memories.json cards 字段无效，按空列表降级读取: %s", path)
        return seeded, []
    cards: list[MemoryCard] = []
    for item in raw_cards:
        try:
            cards.append(MemoryCard.model_validate(item))
        except ValidationError:
            logger.warning("跳过格式无效的记忆卡记录: %r", item)
    cards, _ = _backfill_builtin_cards(cards)
    return seeded, cards


def _read_state_strict(path: Path) -> tuple[bool, list[MemoryCard], bool]:
    """写前严格读取记忆库：仅 FileNotFoundError 按种子卡初始化，任何读取/解析/结构异常均中止写入。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True, default_seed_cards(), False
    except (OSError, UnicodeError) as exc:
        logger.warning("写前读取 recap_memories.json 失败，已中止写入: %s", path, exc_info=True)
        raise MemoryStorageReadError(
            f"无法读取长期记忆库文件，已中止写入以保护原有数据: {exc}"
        ) from exc

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("写前解析 recap_memories.json 失败，已中止写入: %s", path, exc_info=True)
        raise MemoryStorageReadError(
            f"长期记忆库文件 JSON 损坏，已中止写入以保护原有数据: {exc}"
        ) from exc

    if not isinstance(raw, dict):
        raise MemoryStorageReadError("长期记忆库文件顶层结构无效，已中止写入以保护原有数据")

    seeded = bool(raw.get("seeded", True))
    raw_cards = raw.get("cards")
    if not seeded and (raw_cards is None or raw_cards == []):
        return False, default_seed_cards(), True
    if not isinstance(raw_cards, list):
        raise MemoryStorageReadError("长期记忆库文件 cards 字段结构无效，已中止写入以保护原有数据")

    cards: list[MemoryCard] = []
    for idx, item in enumerate(raw_cards):
        try:
            cards.append(MemoryCard.model_validate(item))
        except ValidationError as exc:
            raise MemoryStorageReadError(
                f"长期记忆库文件第 {idx + 1} 条记录格式无效，已中止写入以保护原有数据"
            ) from exc
    return seeded, cards, True


def _write_cards_locked(path: Path, cards: Sequence[MemoryCard]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "seeded": True,
        "cards": [card.model_dump() for card in cards],
    }
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def list_memories(
    data_dir: Path | None = None,
    *,
    stage: StageId | None = None,
) -> dict[str, Any]:
    """纯只读列出记忆卡；可选按 stage 过滤。文件不存在时内存返回 6 张种子卡不写盘。"""
    seeded, cards = _read_state_readonly(memories_path(data_dir))
    if stage is not None:
        cards = [card for card in cards if card.stage == stage]
    return {
        "seeded": seeded,
        "cards": [card.model_dump() for card in cards],
    }


def get_enabled_memories_for_stage(
    stage: StageId,
    data_dir: Path | None = None,
) -> list[MemoryCard]:
    """纯只读返回指定环节当前已启用的记忆卡列表。"""
    _, cards = _read_state_readonly(memories_path(data_dir))
    return [card for card in cards if card.stage == stage and card.enabled]


def freeze_stage_snapshot(
    stage: StageId,
    data_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """冻结指定环节当前已启用记忆卡的不可变字典快照（用于写入当日流水线归档）。"""
    return [
        card.model_dump()
        for card in get_enabled_memories_for_stage(stage, data_dir=data_dir)
    ]


_PROGRESSIVE_CONFIRMATION_FACTS: frozenset[DataFactId] = frozenset({
    "sh_daily_2d",
    "sh_position_20d",
    "cyb_daily_2d",
    "breadth_2d",
    "market_amount_20d",
    "attack_mainline_2d",
})


def _resolve_fact_constraint(fact_id: DataFactId, data_slice: dict[str, Any]) -> str:
    spec = DATA_FACT_REGISTRY[fact_id]
    return spec.constraint(data_slice) if callable(spec.constraint) else spec.constraint


def _label_with_gap(fact_id: DataFactId, data_slice: dict[str, Any]) -> str:
    label = DATA_FACT_REGISTRY[fact_id].label
    if fact_id == "sh_intraday_5d":
        gap_text = _sh_intraday_gap_summary(data_slice)
        if gap_text:
            return f"{label}（{gap_text}）"
    return label


def evaluate_card_data_requirements(
    card: MemoryCard,
    data_slice: dict[str, Any],
) -> dict[str, Any]:
    """纯函数检查记忆卡数据依赖：返回 full / degraded / skipped 及中文缺失项与结论限制。"""
    reqs = card.data_requirements
    if reqs is None or reqs.is_empty():
        return {"status": "full", "missing_data": [], "runtime_constraint": None, "reason": ""}

    ready: dict[DataFactId, bool] = {}
    for fid in (*reqs.all_of, *reqs.any_of, *reqs.optional):
        if fid not in ready:
            ready[fid] = DATA_FACT_REGISTRY[fid].check(data_slice)

    missing_all = [fid for fid in reqs.all_of if not ready[fid]]
    missing_any = [fid for fid in reqs.any_of if not ready[fid]]
    any_failed = bool(reqs.any_of) and len(missing_any) == len(reqs.any_of)
    if missing_all or any_failed:
        blocking = _dedupe_facts([*missing_all, *(missing_any if any_failed else [])])
        parts: list[str] = []
        if missing_all:
            parts.append("缺少必备数据：" + "、".join(_label_with_gap(f, data_slice) for f in missing_all))
        if any_failed:
            parts.append("多周期/多通道必备数据全部缺失：" + "、".join(_label_with_gap(f, data_slice) for f in missing_any))
        return {
            "status": "skipped",
            "missing_data": [DATA_FACT_REGISTRY[f].label for f in blocking],
            "runtime_constraint": None,
            "reason": "；".join(parts),
        }

    missing_optional = [fid for fid in reqs.optional if not ready[fid]]
    degraded_facts = _dedupe_facts([*missing_any, *missing_optional])
    if not degraded_facts:
        return {"status": "full", "missing_data": [], "runtime_constraint": None, "reason": ""}

    constraints = [_resolve_fact_constraint(fid, data_slice) for fid in degraded_facts]
    declared = set((*reqs.all_of, *reqs.any_of, *reqs.optional))
    if declared >= _PROGRESSIVE_CONFIRMATION_FACTS:
        missing_set = set(degraded_facts)
        if "cyb_daily_2d" in missing_set or "breadth_2d" in missing_set:
            constraints.append("【结论上限】缺少创业板或同口径广度验证，最高允许止跌观察（低点变化、收盘位置），禁止确认启动或行情升级")
        elif "sh_position_20d" in missing_set:
            constraints.append("【结论上限】缺少上证 20 日位置基准，最高允许短期反弹/指数共振观察，禁止确认启动或行情升级")
        elif "market_amount_20d" in missing_set or "attack_mainline_2d" in missing_set:
            constraints.append("【结论上限】最高允许启动确认（须满足前五日曾接近 20 日低点且当日收涨等原始行情前提），禁止确认行情升级")

    return {
        "status": "degraded",
        "missing_data": [DATA_FACT_REGISTRY[f].label for f in degraded_facts],
        "runtime_constraint": "；".join(constraints),
        "reason": "",
    }


def select_stage_memories(
    stage: StageId,
    data_slice: dict[str, Any],
    enabled_cards: Sequence[MemoryCard] | None = None,
    *,
    data_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按当日客观数据切片筛选某环节已启用记忆卡，返回 (injected_snapshot, skipped_memories)。"""
    cards = (
        [c for c in enabled_cards if c.stage == stage and c.enabled]
        if enabled_cards is not None
        else get_enabled_memories_for_stage(stage, data_dir=data_dir)
    )
    injected: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for card in cards:
        verdict = evaluate_card_data_requirements(card, data_slice)
        if verdict["status"] == "skipped":
            logger.info(
                "复盘记忆卡因数据不足跳过: stage=%s id=%s revision=%d missing=%s",
                stage, card.id, card.revision, verdict["missing_data"],
            )
            skipped.append({
                "id": card.id,
                "revision": card.revision,
                "verification_status": card.verification_status,
                "title": card.title,
                "missing_data": verdict["missing_data"],
                "reason": verdict["reason"],
            })
            continue
        if verdict["status"] == "degraded":
            logger.info(
                "复盘记忆卡降级参与: stage=%s id=%s revision=%d missing=%s",
                stage, card.id, card.revision, verdict["missing_data"],
            )
        snap = card.model_dump()
        snap["injection_status"] = verdict["status"]
        snap["missing_data"] = verdict["missing_data"]
        snap["runtime_constraint"] = verdict["runtime_constraint"]
        injected.append(snap)
    return injected, skipped


def ensure_seeded(data_dir: Path | None = None) -> bool:
    """在 collector 首次写盘或流水线运行时将 6 张初始种子卡原子落盘，并原位幂等补齐旧版 M01-M06 依赖与反证。"""
    base = _base_dir(data_dir)
    path = memories_path(base)
    wrote = False
    with path_lock(path):
        seeded, cards, existed = _read_state_strict(path)
        cards, backfilled = _backfill_builtin_cards(cards)
        if not existed or not seeded or backfilled:
            _write_cards_locked(path, cards)
            wrote = True
    if wrote:
        publish_data_update(base, ["review"])
    return wrote


def _reqs_signature(
    reqs: CardDataRequirements | dict[str, Any] | None,
) -> tuple[frozenset[str], frozenset[str], frozenset[str]] | None:
    if reqs is None:
        return None
    obj = reqs if isinstance(reqs, CardDataRequirements) else CardDataRequirements.model_validate(reqs)
    if obj.is_empty():
        return None
    return (frozenset(obj.all_of), frozenset(obj.any_of), frozenset(obj.optional))


def create_memory(
    payload: MemoryCardCreate | dict[str, Any],
    data_dir: Path | None = None,
) -> MemoryCard:
    """新增一张记忆卡（ID 为 M_<8位hex>），首次写盘同步持久化种子卡。"""
    data = (
        payload
        if isinstance(payload, MemoryCardCreate)
        else MemoryCardCreate.model_validate(payload)
    )
    base = _base_dir(data_dir)
    path = memories_path(base)
    with path_lock(path):
        _, cards, _ = _read_state_strict(path)
        existing_ids = {card.id for card in cards}
        created = MemoryCard(
            id=_new_card_id(existing_ids),
            revision=1,
            updated_at=_now_iso(),
            **data.model_dump(),
        )
        cards.append(created)
        _write_cards_locked(path, cards)
    publish_data_update(base, ["review"])
    return created


def update_memory(
    card_id: str,
    payload: MemoryCardUpdate | dict[str, Any],
    data_dir: Path | None = None,
) -> MemoryCard | None:
    """按 card_id 局部更新记忆卡；不存在返回 None 且不写盘。"""
    patch = (
        payload
        if isinstance(payload, MemoryCardUpdate)
        else MemoryCardUpdate.model_validate(payload)
    )
    raw_updates = patch.model_dump(exclude_unset=True)
    updates: dict[str, Any] = {
        key: value
        for key, value in raw_updates.items()
        if key == "data_requirements" or value is not None
    }
    base = _base_dir(data_dir)
    path = memories_path(base)
    updated_card: MemoryCard | None = None
    with path_lock(path):
        _, cards, _ = _read_state_strict(path)
        for idx, card in enumerate(cards):
            if card.id == card_id:
                merged = card.model_dump()
                merged.update(updates)
                new_reqs = (
                    patch.data_requirements
                    if "data_requirements" in updates
                    else card.data_requirements
                )
                substantive_changed = (
                    merged["stage"] != card.stage
                    or merged["condition"] != card.condition
                    or merged["principle"] != card.principle
                    or merged["invalidation_condition"] != card.invalidation_condition
                    or _reqs_signature(new_reqs) != _reqs_signature(card.data_requirements)
                )
                requested_status = updates.get("verification_status")
                requested_enabled = updates.get("enabled")
                effective_status: VerificationStatus = (
                    requested_status if requested_status is not None else card.verification_status
                )
                effective_enabled: bool = (
                    requested_enabled if requested_enabled is not None else card.enabled
                )
                if card.verification_status == "verified" and substantive_changed:
                    if requested_status == "deprecated":
                        effective_status = "deprecated"
                    else:
                        effective_status = "pending"
                        effective_enabled = False
                if effective_status == "deprecated":
                    if requested_enabled is True:
                        raise MemoryValidationError(
                            "已弃用的记忆卡禁止启用",
                            code="DEPRECATED_CARD_CANNOT_ENABLE",
                        )
                    effective_enabled = False
                merged["verification_status"] = effective_status
                merged["enabled"] = effective_enabled
                merged["revision"] = card.revision + 1 if substantive_changed else card.revision
                merged["updated_at"] = _now_iso()
                _validate_stage_requirements(merged["stage"], new_reqs)
                updated_card = MemoryCard.model_validate(merged)
                cards[idx] = updated_card
                _write_cards_locked(path, cards)
                break
    if updated_card is not None:
        publish_data_update(base, ["review"])
    return updated_card


def delete_memory(
    card_id: str,
    data_dir: Path | None = None,
) -> bool:
    """按 card_id 删除记忆卡；删光后保留 seeded=True, cards=[] 防止复活。"""
    base = _base_dir(data_dir)
    path = memories_path(base)
    removed = False
    with path_lock(path):
        _, cards, _ = _read_state_strict(path)
        remaining = [card for card in cards if card.id != card_id]
        if len(remaining) != len(cards):
            _write_cards_locked(path, remaining)
            removed = True
    if removed:
        publish_data_update(base, ["review"])
    return removed


def batch_create_memories(
    items: Sequence[MemoryCardCreate | dict[str, Any]],
    data_dir: Path | None = None,
) -> list[MemoryCard]:
    """原子批量新增记忆卡（全量先校验，一次落盘与事件发布）。"""
    validated = [
        item
        if isinstance(item, MemoryCardCreate)
        else MemoryCardCreate.model_validate(item)
        for item in items
    ]
    if not validated:
        return []
    base = _base_dir(data_dir)
    path = memories_path(base)
    now = _now_iso()
    created_cards: list[MemoryCard] = []
    with path_lock(path):
        _, cards, _ = _read_state_strict(path)
        existing_ids = {card.id for card in cards}
        for item in validated:
            card_id = _new_card_id(existing_ids)
            existing_ids.add(card_id)
            card = MemoryCard(id=card_id, revision=1, updated_at=now, **item.model_dump())
            cards.append(card)
            created_cards.append(card)
        _write_cards_locked(path, cards)
    publish_data_update(base, ["review"])
    return created_cards


_DISTILL_SYSTEM_PROMPT = """你是 A 股盘后复盘方法论提炼助手。你的任务是从用户提供的复盘文本或偏差笔记中，提炼 1 到 6 条结构化、可复用的长期记忆卡草稿。

你只能将每条记忆卡归类到以下 4 个环节（stage）之一：
- index_style：指数与风格真伪（大盘/创业板强弱、护盘失真、深 V 确认、红利/权重与成长风格、推仓共振）
- abnormal_ecology：投机异动生态周期（进异动与绕异动反馈、监管宽严、标杆股与抱团模仿）
- branch_verdict：分支主线与轮动证伪（题材持续性、中位股亏钱效应、真主线扩张 vs 轮动一波流）
- core_expectation：核心股异动预期差检验（同方向核心横向对比、卡位/分歧/只跟跌不跟涨）

严格约束：
1. 只输出一个合法 JSON 对象，不要附加解释文字；格式为：
   {"drafts": [{"stage": "index_style|abnormal_ecology|branch_verdict|core_expectation", "title": "...", "condition": "...", "principle": "...", "invalidation_condition": "...", "source_note": "..."}]}
2. 字段长度上限（严格遵守）：
   - title：1~60 字，精炼结论标题
   - condition：1~300 字，清晰的适用场景或观察触发前提
   - principle：1~500 字，可执行的复盘思路与判断准则
   - invalidation_condition：0~300 字，可观测的反证或失效条件（否定该判断的盘面特征；原文未提及可留空字符串 ""）
   - source_note：0~120 字，简短来源备注（如无特别来源可沿用用户备注或留空）
3. 严禁编造原文未体现的数据、新闻或个股事实；去重合并同义观点，至少输出 1 条有效草稿。"""


def strip_json_fence(raw_text: str) -> str:
    """剥离 LLM 输出首尾可选的 Markdown JSON 代码块围栏。"""
    text = (raw_text or "").strip()
    if not text:
        return ""
    full = _FENCE_FULL_RE.match(text)
    if full:
        return full.group(1).strip()
    if not text.startswith(("{", "[")):
        embedded = _FENCE_SEARCH_RE.search(text)
        if embedded:
            return embedded.group(1).strip()
    return text


def _parse_distill_drafts(
    raw_text: str,
    default_source_note: str,
) -> list[MemoryDraftCard]:
    cleaned = strip_json_fence(raw_text)
    if not cleaned:
        raise ValueError("AI 返回内容为空")
    parsed = json.loads(cleaned)
    if isinstance(parsed, dict) and isinstance(parsed.get("drafts"), list):
        raw_items = parsed["drafts"]
    elif isinstance(parsed, list):
        raw_items = parsed
    else:
        raise ValueError("JSON 顶层必须是包含 drafts 列表的对象或草稿数组")
    if not raw_items:
        raise ValueError("drafts 不能为空列表")
    drafts: list[MemoryDraftCard] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("drafts 元素必须为 JSON 对象")
        normalized = dict(item)
        raw_note = normalized.get("source_note")
        if default_source_note and (raw_note is None or not str(raw_note).strip()):
            normalized["source_note"] = default_source_note
        drafts.append(MemoryDraftCard.model_validate(normalized))
    return drafts


def _build_distill_messages(
    source_text: str,
    default_source_note: str,
    retry_error: str | None = None,
) -> list[dict[str, str]]:
    user_parts = []
    if default_source_note:
        user_parts.append(f"来源备注：{default_source_note}")
    user_parts.append(f"待提炼复盘文本：\n{source_text}")
    if retry_error:
        user_parts.append(
            "上一次输出未通过 JSON/Schema 校验，请修正后重新仅输出合法 JSON 对象。\n"
            f"错误详情：{retry_error}"
        )
    return [
        {"role": "system", "content": _DISTILL_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


async def distill_memories(
    source_text: str,
    source_note: str | None = None,
) -> list[MemoryDraftCard]:
    """从外部复盘文本蒸馏候选记忆卡草稿（不写盘，失败附带错误重试 1 次）。"""
    text = (source_text or "").strip()
    if not text:
        raise ValueError("复盘文本不能为空")
    if len(text) > MAX_SOURCE_TEXT_LENGTH:
        raise ValueError(f"复盘文本长度不能超过 {MAX_SOURCE_TEXT_LENGTH} 字")
    note = (source_note or "").strip()
    if len(note) > 120:
        raise ValueError("来源备注不能超过 120 字")

    retry_error: str | None = None
    for attempt in range(2):
        messages = _build_distill_messages(text, note, retry_error=retry_error)
        raw = await ai_provider.generate_ai_text(
            messages,
            temperature=0.2,
            max_tokens=None,
        )
        try:
            return _parse_distill_drafts(raw, note)
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            retry_error = str(exc)
            logger.warning(
                "distill_memories 输出校验失败 (attempt %d/2): %s",
                attempt + 1,
                retry_error,
            )
            if attempt == 1:
                raise RecapSchemaInvalidError(
                    f"AI 蒸馏输出未通过 Schema 校验: {retry_error}"
                ) from exc
    raise RecapSchemaInvalidError("AI 蒸馏输出未通过 Schema 校验")
