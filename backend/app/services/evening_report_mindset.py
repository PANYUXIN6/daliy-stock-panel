"""L2 心法决策网关：基于纯事实 MarketEyeSnapshot 派生开仓闸门、仓位上限与开放轨道。"""
from __future__ import annotations

import math

ACTIVE_A = ("dragon", "relay", "chinext_elastic", "second_wave", "dragon_turnover")
CORE_B = ("dragon", "core_cap")
OPEN_B = (*CORE_B, "relay", "chinext_elastic", "catch_up")
ALL_SLOW_GRADES = ("P1", "P2", "P3")

ROUTES = {
    "no_open": ((), (), "周期禁止开仓"),
    "trend_divergence": ((), ("core_cap",), "连板弱但趋势强，开放慢爬轨与容量中军低吸"),
    "defensive_converge": ((), CORE_B, "收敛防御"),
    "ignite_repair": (("dragon", "relay", "second_wave"), OPEN_B, "启动修复"),
    "active_rotation": (ACTIVE_A, OPEN_B, "活跃轮动"),
    "conservative": (("dragon", "relay", "second_wave", "dragon_turnover"), OPEN_B, "环境待核验，仅开放标准进攻"),
}
_BASE_POSITION_CAP = {
    "no_open": 0.0,
    "defensive_converge": 0.3,
    "conservative": 0.4,
    "trend_divergence": 0.5,
    "ignite_repair": 0.6,
    "active_rotation": 1.0,
}


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _compute_pre_ok(sentiment: dict, slot: str, auction: dict | None) -> tuple[bool | None, list[str]]:
    reasons: list[str] = []
    valid = _num(sentiment.get("prev_lu_valid"))
    red = _num(sentiment.get("prev_lu_red_rate"))
    big_loss = _num(sentiment.get("prev_lu_big_loss_rate"))
    nuclear = _num(sentiment.get("nuclear_button_count"))
    if valid is not None and valid >= 10:
        if nuclear is not None and nuclear >= 4 and (nuclear / valid) >= 0.10:
            reasons.append("核按钮扩散触发熔断")
        if red is not None and big_loss is not None and red < 0.35 and big_loss >= 0.25:
            reasons.append("昨涨停低红盘且高大面触发熔断")
    if slot == "0925" and isinstance(auction, dict):
        sh_gap = _num(auction.get("sh_gap"))
        cyb_gap = _num(auction.get("cyb_gap"))
        prem = _num(auction.get("prev_lu_auction_premium"))
        if (
            sh_gap is not None and cyb_gap is not None and prem is not None
            and sh_gap <= -0.015 and cyb_gap <= -0.015 and prem <= -0.010
        ):
            reasons.append("09:25 双指数深幅低开且昨涨停负溢价熔断")
    if reasons:
        return False, reasons
    if valid is None or valid < 10 or red is None or big_loss is None:
        return None, []
    return True, []


def evaluate_mindset(snapshot: dict) -> dict:
    """纯函数心法网关：只消费客观盘眼事实，输出 cycle_tier / pre_ok / position_cap / open_tracks。"""
    slot = snapshot.get("slot") or "close"
    sentiment = snapshot.get("sentiment") or {}
    breadth = snapshot.get("breadth") or {}
    index_waves = snapshot.get("index_waves") or {}
    phase = sentiment.get("phase") or "unknown"
    state = breadth.get("state") or "unavailable"
    sentiment_state = sentiment.get("sentiment_state")
    limit_up = _num(sentiment.get("limit_up"))
    limit_down = _num(sentiment.get("limit_down"))
    loss_trend = sentiment.get("loss_effect_trend") or "unknown"
    pre_ok, pre_reasons = _compute_pre_ok(sentiment, slot, snapshot.get("auction"))

    strong_state = state in ("strong", "lean_strong", "range")
    down_limit_breach = limit_down is not None and limit_down >= 20
    if (
        phase == "ice"
        or (phase == "ebb" and not strong_state)
        or sentiment_state == "cold"
        or pre_ok is False
        or down_limit_breach
    ):
        tier = "no_open"
    elif (phase == "ebb" and strong_state) or (phase == "unclassified" and strong_state and limit_up is not None and limit_up < 35):
        tier = "trend_divergence"
    elif phase == "climax" or sentiment_state == "hot_fragile" or (phase == "unclassified" and state in ("lean_weak", "weak")):
        tier = "defensive_converge"
    elif phase in ("ignite", "repair"):
        tier = "ignite_repair"
    elif phase == "rally" or (phase == "unclassified" and strong_state):
        tier = "active_rotation"
    else:
        tier = "conservative"

    attack, dip, reason = ROUTES[tier]
    if pre_ok is False and pre_reasons:
        reason = "；".join(pre_reasons)
    elif down_limit_breach and tier == "no_open":
        reason = "全市场跌停家数过多，周期禁止开仓"

    gem_open = tier in ("ignite_repair", "active_rotation") or (
        tier == "defensive_converge" and loss_trend != "expanding"
    )
    slow_grades = (
        list(ALL_SLOW_GRADES) if tier in ("trend_divergence", "ignite_repair", "active_rotation")
        else ["P1"] if tier in ("defensive_converge", "conservative")
        else []
    )
    open_tracks = {
        "mainline_A": list(attack),
        "mainline_B": list(dip),
        "gem_washout": gem_open,
        "slow_climb": slow_grades,
    }

    cap = 0.0 if (tier == "no_open" or pre_ok is False) else _BASE_POSITION_CAP[tier]
    deductions: list[str] = []
    wave_items = [w for w in index_waves.values() if isinstance(w, dict) and w.get("regime")]
    if tier == "active_rotation" and cap > 0 and wave_items and any(w.get("regime") != "上升" for w in wave_items):
        cap = 0.8
        deductions.append("指数非双上升浪基线降至0.8")
    if cap > 0 and any(w.get("regime") == "下杀" or w.get("pattern") in ("锯齿", "破位") for w in wave_items):
        cap -= 0.2
        deductions.append("基准指数下杀浪-0.2")
    if cap > 0 and loss_trend == "expanding":
        cap -= 0.2
        deductions.append("亏钱效应扩散-0.2")
    cap = round(max(0.0, cap), 2)

    return {
        "tier": tier,
        "cycle_tier": tier,
        "phase": phase,
        "state": state,
        "sentiment_state": sentiment_state,
        "pre_ok": pre_ok,
        "pre_ok_reasons": pre_reasons,
        "position_cap": cap,
        "position_cap_deductions": deductions,
        "loss_effect_trend": loss_trend,
        "open_tracks": open_tracks,
        "pools": {"A": list(attack), "B": list(dip), "C": True},
        "a_min_grade": "A1" if tier == "conservative" else "A2",
        "no_open": tier == "no_open",
        "reason": reason,
    }


def mindset_from_market(market: dict | None, *, index_waves: dict | None = None) -> dict:
    """兼容从现行 market 字典构造盘眼输入并调用 evaluate_mindset。"""
    market = market or {}
    sentiment_obj = market.get("sentiment") or {}
    classification = sentiment_obj.get("classification") or market.get("classification") or {}
    evidence = classification.get("evidence") or {}
    prem = evidence.get("previous_limit_up_premium") or {}
    snapshot = {
        "slot": "close",
        "breadth": {"state": market.get("state") or "unavailable"},
        "sentiment": {
            "phase": market.get("phase") or classification.get("phase") or "unknown",
            "sentiment_state": classification.get("sentiment_state"),
            "limit_up": evidence.get("limit_up", market.get("limit_up")),
            "limit_down": evidence.get("limit_down", market.get("limit_down")),
            "prev_lu_valid": prem.get("valid", market.get("previous_limit_up_valid")),
            "prev_lu_red_rate": evidence.get("prev_lu_red_rate", market.get("prev_lu_red_rate")),
            "prev_lu_big_loss_rate": evidence.get("prev_lu_big_loss_rate", market.get("prev_lu_big_loss_rate")),
            "nuclear_button_count": evidence.get("nuclear_button_count", market.get("nuclear_button_count")),
            "loss_effect_trend": evidence.get("loss_effect_trend", market.get("loss_effect_trend") or "unknown"),
        },
        "index_waves": index_waves or market.get("index_waves") or {},
    }
    return evaluate_mindset(snapshot)
