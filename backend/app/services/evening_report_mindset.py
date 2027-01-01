"""L2 心法决策网关：基于纯事实 MarketEyeSnapshot 派生开仓闸门、仓位上限与开放轨道。"""
from __future__ import annotations

import math

ACTIVE_A = ("dragon", "relay", "chinext_elastic", "second_wave", "dragon_turnover")
CORE_B = ("dragon", "core_cap")
OPEN_B = (*CORE_B, "relay", "chinext_elastic", "catch_up")
ALL_SLOW_GRADES = ("T0", "T1", "T2")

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


def _compute_pre_ok(
    sentiment: dict,
    breadth: dict,
    slot: str,
    auction: dict | None,
) -> tuple[bool | None, list[str]]:
    reasons: list[str] = []
    phase = sentiment.get("phase") or "unknown"
    state = breadth.get("state") or "unavailable"
    strong_state = state in ("strong", "lean_strong", "range")
    sentiment_state = sentiment.get("sentiment_state")
    if phase == "ice" or (phase == "ebb" and not strong_state) or sentiment_state == "cold":
        reasons.append("周期禁止开仓")

    active_non_st = _num(breadth.get("active_non_st"))
    down_limit_thresh = max(20, round((active_non_st if active_non_st and active_non_st > 0 else 4500.0) * 0.005))
    limit_down = _num(sentiment.get("limit_down"))
    if limit_down is not None and limit_down >= down_limit_thresh:
        reasons.append("全市场跌停家数过多，周期禁止开仓")

    valid = _num(sentiment.get("prev_lu_valid"))
    red = _num(sentiment.get("prev_lu_red_rate"))
    big_loss = _num(sentiment.get("prev_lu_big_loss_rate"))
    if (
        valid is not None and valid >= 10
        and red is not None and big_loss is not None
        and red < 0.30 and big_loss >= 0.30
    ):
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


def _compute_index_distortion(
    slot: str,
    index_context: dict | None,
    style_spread: dict | None,
) -> bool | None:
    if slot != "close":
        return None
    if not isinstance(index_context, dict) or not isinstance(style_spread, dict):
        return None
    sh_above_ma5 = index_context.get("sh_above_ma5")
    cyb_days = index_context.get("cyb_above_ma5_days_10d")
    pools = style_spread.get("pools")
    large_cap = pools.get("large_cap_20b") if isinstance(pools, dict) else None
    large_ret = _num(large_cap.get("return_5d")) if isinstance(large_cap, dict) else None
    if (
        not isinstance(sh_above_ma5, bool)
        or isinstance(cyb_days, bool)
        or not isinstance(cyb_days, (int, float))
        or not math.isfinite(cyb_days)
        or large_ret is None
    ):
        return None
    return bool(sh_above_ma5 and cyb_days <= 2 and large_ret < 0)


def evaluate_mindset(
    snapshot: dict,
    *,
    style_spread: dict | None = None,
    index_context: dict | None = None,
    limit_up_median_20d: float | None = None,
) -> dict:
    """纯函数心法网关：只消费客观盘眼事实，输出 cycle_tier / pre_ok / position_cap / open_tracks。"""
    slot = snapshot.get("slot") or "close"
    sentiment = snapshot.get("sentiment") or {}
    breadth = snapshot.get("breadth") or {}
    index_waves = snapshot.get("index_waves") or {}
    eff_style_spread = style_spread if style_spread is not None else snapshot.get("style_spread")
    eff_index_context = index_context if index_context is not None else snapshot.get("index_context")
    eff_lu_med = (
        _num(limit_up_median_20d)
        if limit_up_median_20d is not None
        else _num(sentiment.get("limit_up_median_20d"))
    )
    lu_threshold = eff_lu_med if eff_lu_med is not None else 35.0
    phase = sentiment.get("phase") or "unknown"
    state = breadth.get("state") or "unavailable"
    sentiment_state = sentiment.get("sentiment_state")
    limit_up = _num(sentiment.get("limit_up"))
    loss_trend = sentiment.get("loss_effect_trend") or "unknown"
    pre_ok, pre_reasons = _compute_pre_ok(sentiment, breadth, slot, snapshot.get("auction"))

    strong_state = state in ("strong", "lean_strong", "range")
    if pre_ok is False:
        tier = "no_open"
    elif (phase == "ebb" and strong_state) or (
        phase == "unclassified" and strong_state and limit_up is not None and limit_up < lu_threshold
    ):
        tier = "trend_divergence"
    elif phase == "climax" or sentiment_state == "hot_fragile" or (phase == "unclassified" and state in ("lean_weak", "weak")):
        tier = "defensive_converge"
    elif phase in ("ignite", "repair"):
        tier = "ignite_repair"
    elif phase == "rally" or (phase == "unclassified" and strong_state):
        tier = "active_rotation"
    else:
        tier = "conservative"

    raw_rebound = eff_index_context.get("rebound_status") if isinstance(eff_index_context, dict) else None
    rebound_status = (
        raw_rebound
        if slot == "close" and raw_rebound in ("rebound_pending", "confirmed", "falsified")
        else None
    )
    if rebound_status in ("rebound_pending", "falsified") and tier in ("active_rotation", "ignite_repair"):
        tier = "conservative"

    attack, dip, reason = ROUTES[tier]
    if pre_ok is False and pre_reasons:
        reason = "；".join(pre_reasons)

    a_min_grade = "A1" if tier == "conservative" else "A2"
    valid = _num(sentiment.get("prev_lu_valid"))
    nuclear = _num(sentiment.get("nuclear_button_count"))
    nuclear_ratio = (
        (nuclear / valid)
        if (valid is not None and valid >= 10 and nuclear is not None and nuclear > 0)
        else 0.0
    )
    if tier != "no_open" and nuclear_ratio >= 0.10 - 1e-12:
        a_min_grade = "A1"
        attack = tuple(n for n in attack if n != "relay")

    gem_open = tier in ("ignite_repair", "active_rotation") or (
        tier == "defensive_converge" and loss_trend != "expanding"
    )
    slow_grades = (
        list(ALL_SLOW_GRADES) if tier in ("trend_divergence", "ignite_repair", "active_rotation")
        else ["T0"] if tier in ("defensive_converge", "conservative")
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
    index_distortion = _compute_index_distortion(slot, eff_index_context, eff_style_spread)
    wave_items = [w for w in index_waves.values() if isinstance(w, dict) and w.get("regime")]
    if tier == "active_rotation" and cap > 0 and wave_items and any(w.get("regime") != "上升" for w in wave_items):
        cap = 0.8
        deductions.append("指数非双上升浪基线降至0.8")

    has_down_wave = any(w.get("regime") == "下杀" or w.get("pattern") == "破位" for w in wave_items)
    sh_above_ma5 = eff_index_context.get("sh_above_ma5") if isinstance(eff_index_context, dict) else None
    cyb_above_ma5 = eff_index_context.get("cyb_above_ma5") if isinstance(eff_index_context, dict) else None
    reversal_confirmed = (
        rebound_status == "confirmed"
        or (
            sh_above_ma5 is True
            and cyb_above_ma5 is True
            and state in ("strong", "lean_strong")
            and loss_trend != "expanding"
        )
    )
    reversal_wave_lag_exempt = bool(
        cap > 0 and tier == "ignite_repair" and has_down_wave and reversal_confirmed
    )
    if cap > 0 and has_down_wave and not reversal_wave_lag_exempt:
        cap -= 0.2
        deductions.append("基准指数下杀浪-0.2")
    if cap > 0 and loss_trend == "expanding":
        cap -= 0.2
        deductions.append("亏钱效应扩散-0.2")
    if index_distortion is True and tier in ("active_rotation", "ignite_repair") and cap > 0:
        cap -= 0.2
        deductions.append("上证护盘失真-0.2")

    high_low_switch_tolerate = False
    if cap > 0 and nuclear_ratio > 0.05 + 1e-12:
        raw_penalty = min(0.40, max(0.0, (nuclear_ratio - 0.05) / 0.15 * 0.40))
        nuclear_ge3_ratio = _num(sentiment.get("nuclear_ge3_ratio"))
        low_board_touched = _num(sentiment.get("low_board_touched_count"))
        low_board_seal = _num(sentiment.get("low_board_seal_rate"))
        if (
            nuclear_ge3_ratio is not None and nuclear_ge3_ratio >= 0.65 - 1e-12
            and low_board_touched is not None and low_board_touched >= 5
            and low_board_seal is not None and low_board_seal >= 0.70 - 1e-12
        ):
            high_low_switch_tolerate = True
            nuclear_penalty = 0.5 * raw_penalty
            deductions.append(f"核按钮连续扣仓(高低切减半)-{nuclear_penalty:.2f}")
        else:
            nuclear_penalty = raw_penalty
            deductions.append(f"核按钮连续扣仓-{nuclear_penalty:.2f}")
        cap -= nuclear_penalty

    pre_dust_cap = max(0.0, cap)
    if tier != "no_open" and pre_dust_cap < 0.15 - 1e-12:
        cap = 0.0
        tier = "no_open"
        attack, dip = (), ()
        open_tracks = {
            "mainline_A": [],
            "mainline_B": [],
            "gem_washout": False,
            "slow_climb": [],
        }
        reason = "扣减后可用仓位低于 15% 防碎仓不开仓"
        deductions.append("低于15%防碎仓截断至0")
    else:
        cap = round(pre_dust_cap, 4)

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
        "a_min_grade": a_min_grade,
        "no_open": tier == "no_open",
        "reason": reason,
        "rebound_status": rebound_status,
        "flags": {
            "index_distortion": index_distortion,
            "high_low_switch_tolerate": high_low_switch_tolerate,
            "reversal_wave_lag_exempt": reversal_wave_lag_exempt,
        },
    }


def mindset_from_market(
    market: dict | None,
    *,
    index_waves: dict | None = None,
    style_spread: dict | None = None,
    index_context: dict | None = None,
    limit_up_median_20d: float | None = None,
) -> dict:
    """兼容从现行 market 字典构造盘眼输入并调用 evaluate_mindset。"""
    market = market or {}
    sentiment_obj = market.get("sentiment") or {}
    classification = sentiment_obj.get("classification") or market.get("classification") or {}
    evidence = classification.get("evidence") or {}
    coverage = sentiment_obj.get("coverage") or {}
    prem = evidence.get("previous_limit_up_premium") or {}
    lu_med = (
        limit_up_median_20d
        if limit_up_median_20d is not None
        else evidence.get("limit_up_median_20d", market.get("limit_up_median_20d"))
    )
    active_non_st = market.get("active_non_st")
    if active_non_st is None:
        active_non_st = market.get("change_valid_count")
    if active_non_st is None:
        active_non_st = coverage.get("valid_change_count")
    snapshot = {
        "slot": "close",
        "breadth": {
            "state": market.get("state") or "unavailable",
            "active_non_st": active_non_st,
        },
        "sentiment": {
            "phase": market.get("phase") or classification.get("phase") or "unknown",
            "sentiment_state": classification.get("sentiment_state"),
            "limit_up": evidence.get("limit_up", market.get("limit_up")),
            "limit_up_median_20d": lu_med,
            "limit_down": evidence.get("limit_down", market.get("limit_down")),
            "prev_lu_valid": prem.get("valid", market.get("previous_limit_up_valid")),
            "prev_lu_red_rate": evidence.get("prev_lu_red_rate", market.get("prev_lu_red_rate")),
            "prev_lu_big_loss_rate": evidence.get("prev_lu_big_loss_rate", market.get("prev_lu_big_loss_rate")),
            "nuclear_button_count": evidence.get("nuclear_button_count", market.get("nuclear_button_count")),
            "nuclear_ge3_ratio": evidence.get("nuclear_ge3_ratio", market.get("nuclear_ge3_ratio")),
            "low_board_seal_rate": evidence.get("low_board_seal_rate", market.get("low_board_seal_rate")),
            "low_board_touched_count": evidence.get("low_board_touched_count", market.get("low_board_touched_count")),
            "loss_effect_trend": evidence.get("loss_effect_trend", market.get("loss_effect_trend") or "unknown"),
        },
        "index_waves": index_waves or market.get("index_waves") or {},
        "style_spread": style_spread if style_spread is not None else market.get("style_spread"),
        "index_context": index_context if index_context is not None else market.get("index_context"),
    }
    return evaluate_mindset(snapshot)
