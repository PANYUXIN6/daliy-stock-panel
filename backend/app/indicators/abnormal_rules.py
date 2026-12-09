"""沪深普通 A 股异动。日度状态仅由收盘记录推进，实时估计在副本上求值。"""

from __future__ import annotations

import re
from bisect import bisect_left
from copy import copy
from dataclasses import dataclass
from datetime import date
from math import isfinite

from app.price_limits import (
    GROWTH_BOARD_LIMIT,
    MAIN_BOARD_LIMIT,
    is_no_limit_day,
    is_risk_warning_name,
    limit_price,
    parse_listing_date,
    price_limit_pct,
)

VERSION = "abnormal-rule-v1"
LOOKBACK = 90
BENCHMARKS = {"SH": "000002.SH", "SZ": "399107.SZ", "GEM": "399102.SZ"}
PATTERNS = {"SH": r"^60[0-9]{4}\.SH$", "SZ": r"^00[0-9]{4}\.SZ$", "GEM": r"^30[0-9]{4}\.SZ$"}


def benchmark_key(symbol, name=None):
    if not is_risk_warning_name(name):
        return next(
            (key for key, pattern in PATTERNS.items() if re.fullmatch(pattern, symbol)), None
        )
    return None


def positive(value):
    return value is not None and isfinite(value) and value > 0


@dataclass
class DailyState:
    benchmark: str
    prev_stock: float | None = None
    prev_index: float | None = None
    # 期初股价和指数点位。最多保留 30 个有价格限制的连续交易日。
    bases: tuple = ()
    turnovers: tuple = ()
    ordinary_age: int = 0
    severe_age: int = 0
    session: int = 0
    events: tuple = ()
    last_severe: str | None = None
    last_severe_direction: str | None = None
    monitoring_age: int = 0
    monitoring_start: str | None = None
    last_price_gap: str | None = None


def _is_positive_severe_window(key: str, window: dict | None) -> bool:
    if not window or float(window.get("closeness") or 0.0) < 1.0:
        return False
    if key == "same_dir_10d":
        return int(window.get("up") or 0) >= int(window.get("threshold") or 1)
    return float(window.get("value") or 0.0) > 0.0


def positive_severe_reasons(result: dict | None) -> list[str]:
    """返回当日正向(上涨方向)触发严重异动的窗口列表。"""
    if not result:
        return []
    windows = result.get("windows") or {}
    return [
        key for key in ("same_dir_10d", "10d", "30d")
        if _is_positive_severe_window(key, windows.get(key))
    ]


def is_positive_key_monitoring(result: dict | None) -> bool:
    """判断当前是否处于正向(上涨方向)严重异动触发的 10 日重点监控期内。"""
    if not result:
        return False
    km = result.get("key_monitoring")
    if not (km and km.get("active")):
        return False
    direction = result.get("key_monitoring_direction") or km.get("direction")
    if direction is not None:
        return direction == "up"
    triggered_on = km.get("triggered_on")
    if triggered_on:
        for ev in reversed(result.get("recent_events") or ()):
            if ev.get("level") == "severe" and ev.get("date") == triggered_on:
                ev_dir = ev.get("direction")
                if ev_dir is not None:
                    return ev_dir == "up"
                break
    return True


def _price(bases, close, index, limit, up, down):
    best = None
    for span in range(1, min(len(bases), limit) + 1):
        stock_base, index_base = bases[-span]
        value = round(close / stock_base - index / index_base, 12)
        threshold = up if value >= 0 else down
        proximity = abs(value) / threshold
        if best is None or proximity > best["closeness"]:
            best = dict(value=value, threshold=threshold, closeness=proximity, span=span)
        if proximity >= 1:
            break
    return best


def _turnover(history, limit):
    best = None
    status = "not_applicable"
    for span in range(1, min(3, limit, len(history) - 5) + 1):
        window, prior = history[-span:], history[-span - 5 : -span]
        if None in window or None in prior or sum(prior) <= 0:
            status = "data_gap"
            continue
        total = sum(window)
        ratio = total * 5 / (span * sum(prior))
        proximity = min(ratio / 30, total / 20)
        if best is None or proximity > best["closeness"]:
            best = dict(
                value=ratio, threshold=30, ratio=ratio, total=total, closeness=proximity, span=span
            )
        if proximity >= 1:
            break
    return best, (
        "available"
        if best and best["closeness"] >= 1
        else status
        if status == "data_gap"
        else "available"
        if best
        else status
    )


def advance(
    state, day, close, index, turnover, *, halted=False, unrestricted=False, estimate=False
):
    """Apply one market session. Only formal callers retain the resulting state."""
    if estimate:
        state = copy(state)
    state.session += 1
    state.events = tuple(e for e in state.events if e["session"] > state.session - 10)
    windows = {}
    turn_status = "not_applicable"
    monitoring = None
    monitoring_direction = None
    price_gap = None
    status = "normal"
    prev_stock, prev_index = state.prev_stock, state.prev_index
    state.prev_index = index if positive(index) else None
    if halted or unrestricted:
        state.bases = ()
        state.ordinary_age = state.severe_age = 0
        state.last_price_gap = None
        if unrestricted:
            state.prev_stock = close if positive(close) else None
    else:
        state.prev_stock = close if positive(close) else None
        state.ordinary_age += 1
        state.severe_age += 1
        tr = turnover if turnover is not None and isfinite(turnover) and turnover >= 0 else None
        state.turnovers = (*state.turnovers[-7:], tr)
        if state.benchmark != BENCHMARKS["GEM"]:
            turn, turn_status = _turnover(state.turnovers, state.ordinary_age)
            if turn:
                windows["turnover_3d"] = turn
        if state.last_severe:
            state.monitoring_age += 1
            if state.monitoring_age == 1:
                state.monitoring_start = day
            if state.monitoring_age <= 10:
                monitoring = dict(
                    active=True,
                    triggered_on=state.last_severe,
                    monitoring_start=state.monitoring_start,
                    day_count=state.monitoring_age,
                    total_days=10,
                )
                monitoring_direction = state.last_severe_direction
        if not positive(index) or not positive(prev_index):
            state.last_price_gap = "pending_benchmark"
            state.bases = ()
        elif not positive(close) or not positive(prev_stock):
            state.last_price_gap = "data_gap"
            state.bases = ()
        else:
            state.bases = (*state.bases[-29:], (prev_stock, prev_index))
            if len(state.bases) == 30:
                state.last_price_gap = None

        gem = state.benchmark == BENCHMARKS["GEM"]
        ordinary = 0.30 if gem else 0.20
        for key, limit, up, down in (
            ("3d", min(3, state.ordinary_age), ordinary, ordinary),
            ("10d", min(10, state.severe_age), 1.0, 0.50),
            ("30d", min(30, state.severe_age), 2.0, 0.70),
        ):
            if state.last_price_gap and len(state.bases) < limit:
                price_gap = state.last_price_gap
            else:
                windows[key] = _price(state.bases, close, index, limit, up, down)
        reasons = [
            reason
            for key, reason in (("3d", "price_deviation"), ("turnover_3d", "turnover"))
            if key in windows and windows[key]["closeness"] >= 1
        ]
        direction = None
        if reasons:
            if "price_deviation" in reasons:
                direction = "up" if windows["3d"]["value"] > 0 else "down"
            event = dict(
                date=day,
                session=state.session,
                level="ordinary",
                reasons=reasons,
                direction=direction,
                spans={
                    r: windows[k]["span"]
                    for r, k in (("price_deviation", "3d"), ("turnover", "turnover_3d"))
                    if r in reasons
                },
            )
            state.events += (event,)
            state.ordinary_age = 0
        if "10d" in windows:
            directions = [
                e["direction"]
                for e in state.events
                if e["level"] == "ordinary" and e["session"] > state.session - state.severe_age
            ]
            up, down = directions.count("up"), directions.count("down")
            threshold = 3 if gem else 4
            windows["same_dir_10d"] = dict(
                value=up if up >= down else -down,
                threshold=threshold,
                closeness=max(up, down) / threshold,
                up=up,
                down=down,
            )
        severe = [
            key for key in ("same_dir_10d", "10d", "30d") if key in windows and windows[key]["closeness"] >= 1
        ]
        if severe:
            severe_direction = (
                "up" if any(_is_positive_severe_window(key, windows.get(key)) for key in severe) else "down"
            )
            state.events += (
                dict(
                    date=day,
                    session=state.session,
                    level="severe",
                    reasons=severe,
                    direction=severe_direction,
                ),
            )
            state.severe_age = state.monitoring_age = 0
            state.last_severe = day
            state.last_severe_direction = severe_direction
            state.monitoring_start = None
        if severe or reasons:
            status = (
                "intraday_triggered"
                if estimate
                else "severe_triggered"
                if severe
                else "ordinary_triggered"
            )
        elif price_gap:
            status = price_gap
        elif turn_status == "data_gap":
            status = "data_gap"
        else:
            highest = max(w["closeness"] for w in windows.values())
            status = "edge" if highest >= 0.7 else "watch" if highest >= 0.5 else "normal"
    return dict(
        status=status,
        rule_version=VERSION,
        benchmark=state.benchmark,
        windows=windows,
        price_gap=price_gap,
        turnover_status=turn_status,
        key_monitoring=monitoring,
        key_monitoring_direction=monitoring_direction,
        as_of=day,
        is_intraday_estimate=estimate,
        max_closeness=max((w["closeness"] for w in windows.values()), default=0.0),
        recent_events=[
            {k: v for k, v in e.items() if k != "session"}
            for e in state.events
            if not estimate or e["date"] != day
        ],
    )


def replay(symbol, calendar, bars, indices, halted, listing=None):
    """The first session supplies the previous close for the bounded replay."""
    state = DailyState(BENCHMARKS[benchmark_key(symbol)])
    listing = parse_listing_date(listing)
    first = bisect_left(calendar, listing.isoformat()) if listing else 0
    start = max(0, len(calendar) - LOOKBACK - 1, first)
    result = None
    # 日历被截短时，全是有效行也不能证明该证券的完整回看区间已覆盖。
    history_complete = len(calendar) >= LOOKBACK + 1 or bool(
        calendar and listing and listing.isoformat() >= calendar[0]
    )
    for i in range(start, len(calendar)):
        day = calendar[i]
        price, turnover = bars.get(day, (None, None))
        index = indices.get(day)
        if i == start:
            state.prev_stock = price
            state.prev_index = index
            if i < len(calendar) - 1:
                continue
        free = bool(
            listing
            and is_no_limit_day(symbol, listing, date.fromisoformat(day), day_rank=i - first + 1)
        )
        result = advance(
            state, day, price, index, turnover, halted=day in halted, unrestricted=free
        )
        if result["price_gap"] or result["turnover_status"] == "data_gap":
            history_complete = False
    if result is not None:
        result["history_complete"] = history_complete
    return state, result


def project_headroom(
    state: DailyState,
    target_day: str | None,
    qfq_base: float | None,
    raw_base: float | None,
    limit_up_price: float | None = None,
    *,
    symbol: str | None = None,
    est_index: float | None = None,
    current_qfq: float | None = None,
    mode: str = "next_day",
    is_risk_warning: bool = False,
) -> dict:
    """无副作用反解目标交易日的一般异动(3d)与严重异动(10d/30d/同向)安全涨幅及原始触发价。

    mode="next_day": 基于截至 T 日收盘的 state 推演 T+1 日安全涨幅上限。
    mode="today":    基于截至 T-1 日收盘的 state + 当日基准指数点位推演当日上限及距现价剩余空间。
    """
    gem = state.benchmark == BENCHMARKS["GEM"]
    if limit_up_price is None and positive(raw_base):
        if symbol and target_day:
            pct = price_limit_pct(symbol, date.fromisoformat(target_day), is_risk_warning=is_risk_warning)
        else:
            pct = GROWTH_BOARD_LIMIT if gem else MAIN_BOARD_LIMIT
        limit_up_price = limit_price(raw_base, pct, up=True)
    index_target = est_index if est_index is not None else state.prev_index
    unknown = {
        "status": "unknown",
        "mode": mode,
        "d1_limit_triggers_severe": None,
        "limit_triggers_severe": None,
        "limit_triggers_ordinary": None,
        "severe_headroom_pct": None,
        "severe_cap_pct": None,
        "severe_trigger_price": None,
        "ordinary_cap_pct": None,
        "ordinary_trigger_price": None,
        "ordinary_binding_span": None,
        "remaining_severe_from_last_pct": None,
        "remaining_ordinary_from_last_pct": None,
        "binding_window": None,
        "severe_reasons": [],
        "est_limit_up_price": limit_up_price if positive(limit_up_price) else None,
        "prior_same_dir_up": None,
        "same_dir_threshold": 3 if gem else 4,
    }
    if not all(
        positive(v) for v in (state.prev_stock, state.prev_index, index_target, qfq_base, raw_base, limit_up_price)
    ):
        return unknown
    raw_scale = raw_base / qfq_base
    est_limit_qfq = limit_up_price * (qfq_base / raw_base)
    projected = advance(state, target_day or "", est_limit_qfq, index_target, turnover=None, estimate=True)
    windows = projected["windows"]
    next_bases = (*state.bases[-29:], (state.prev_stock, state.prev_index))
    next_session = state.session + 1
    next_ordinary_age = state.ordinary_age + 1
    next_severe_age = state.severe_age + 1
    same_dir_threshold = 3 if gem else 4
    prior_up = sum(
        1
        for e in state.events
        if e["level"] == "ordinary"
        and e["session"] > next_session - 10
        and e["session"] > next_session - next_severe_age
        and e["direction"] == "up"
    )
    need_3d = prior_up == same_dir_threshold - 1
    if "10d" not in windows or "30d" not in windows or (need_3d and "3d" not in windows):
        return unknown

    # 1. 一般异动红线 (3d 正向价格偏离)
    ordinary_up = 0.30 if gem else 0.20
    ordinary_cap_pct: float | None = None
    ordinary_trigger_price: float | None = None
    ordinary_binding_span: int | None = None
    limit_triggers_ordinary: bool | None = None
    remaining_ord_pct: float | None = None
    if "3d" in windows:
        ord_candidates: list[tuple[float, int]] = []
        for span in range(1, min(3, next_ordinary_age, len(next_bases)) + 1):
            sb, ib = next_bases[-span]
            ord_candidates.append((sb * (index_target / ib + ordinary_up), span))
        if ord_candidates:
            best_ord_qfq, ordinary_binding_span = min(ord_candidates, key=lambda pair: pair[0])
            ordinary_cap_pct = round(best_ord_qfq / qfq_base - 1.0, 12)
            ordinary_trigger_price = round(best_ord_qfq * raw_scale, 2)
            limit_triggers_ordinary = bool(windows["3d"]["value"] > 0 and windows["3d"]["closeness"] >= 1)
            if positive(current_qfq):
                remaining_ord_pct = round(best_ord_qfq / current_qfq - 1.0, 12)

    # 2. 严重异动红线 (10d / 30d / 同向一般异动连环升级，仅统计正向多头触发)
    severe_reasons = positive_severe_reasons(projected)
    candidates: list[tuple[float, str]] = []
    for key, span_limit, up_dev in (
        ("10d", min(10, next_severe_age, len(next_bases)), 1.0),
        ("30d", min(30, next_severe_age, len(next_bases)), 2.0),
    ):
        for span in range(1, span_limit + 1):
            sb, ib = next_bases[-span]
            candidates.append((sb * (index_target / ib + up_dev), key))
    if prior_up >= same_dir_threshold:
        candidates.append((0.0, "same_dir_10d"))
    elif need_3d:
        for span in range(1, min(3, next_ordinary_age, len(next_bases)) + 1):
            sb, ib = next_bases[-span]
            candidates.append((sb * (index_target / ib + ordinary_up), "same_dir_10d"))
    if not candidates:
        return unknown
    best_qfq, binding = min(candidates, key=lambda pair: pair[0])
    severe_cap_pct = round(best_qfq / qfq_base - 1.0, 12)
    severe_trigger_price = round(best_qfq * raw_scale, 2) if best_qfq > 0 else 0.0
    remaining_sev_pct = round(best_qfq / current_qfq - 1.0, 12) if positive(current_qfq) else None
    triggers_severe = bool(severe_reasons)
    return {
        "status": "known",
        "mode": mode,
        "d1_limit_triggers_severe": triggers_severe,
        "limit_triggers_severe": triggers_severe,
        "limit_triggers_ordinary": limit_triggers_ordinary,
        "severe_headroom_pct": severe_cap_pct,
        "severe_cap_pct": severe_cap_pct,
        "severe_trigger_price": severe_trigger_price,
        "ordinary_cap_pct": ordinary_cap_pct,
        "ordinary_trigger_price": ordinary_trigger_price,
        "ordinary_binding_span": ordinary_binding_span,
        "remaining_severe_from_last_pct": remaining_sev_pct,
        "remaining_ordinary_from_last_pct": remaining_ord_pct,
        "binding_window": binding,
        "severe_reasons": severe_reasons,
        "est_limit_up_price": limit_up_price,
        "prior_same_dir_up": prior_up,
        "same_dir_threshold": same_dir_threshold,
    }


def project_next_day_headroom(
    state: DailyState,
    next_day: str | None,
    qfq_close: float | None,
    raw_close: float | None,
    limit_up_price: float | None = None,
    *,
    symbol: str | None = None,
    est_index: float | None = None,
    is_risk_warning: bool = False,
) -> dict:
    """无副作用推演次日(D+1)涨停是否触发严重异动，并反解精确安全涨幅空间。"""
    return project_headroom(
        state,
        next_day,
        qfq_close,
        raw_close,
        limit_up_price,
        symbol=symbol,
        est_index=est_index,
        mode="next_day",
        is_risk_warning=is_risk_warning,
    )


def replay_recent(symbol, calendar, bars, indices, halted, listing=None, *, trace_days: int = 1):
    """回放状态机并保留末尾 trace_days 个交易日的 (day, prev_state, state, result) 快照。"""
    state = DailyState(BENCHMARKS[benchmark_key(symbol)])
    listing = parse_listing_date(listing)
    first = bisect_left(calendar, listing.isoformat()) if listing else 0
    start = max(0, len(calendar) - LOOKBACK - 1, first)
    history_complete = len(calendar) >= LOOKBACK + 1 or bool(
        calendar and listing and listing.isoformat() >= calendar[0]
    )
    trace_start = max(start, len(calendar) - max(1, trace_days))
    traces: list[tuple[str, DailyState, DailyState, dict]] = []
    result = None
    for i in range(start, len(calendar)):
        day = calendar[i]
        price, turnover = bars.get(day, (None, None))
        index = indices.get(day)
        if i == start:
            state.prev_stock = price
            state.prev_index = index
            if i < len(calendar) - 1:
                continue
        prev_snapshot = copy(state) if i >= trace_start else None
        free = bool(
            listing
            and is_no_limit_day(symbol, listing, date.fromisoformat(day), day_rank=i - first + 1)
        )
        result = advance(
            state, day, price, index, turnover, halted=day in halted, unrestricted=free
        )
        if result["price_gap"] or result["turnover_status"] == "data_gap":
            history_complete = False
        if prev_snapshot is not None:
            result_copy = dict(result, history_complete=history_complete)
            traces.append((day, prev_snapshot, copy(state), result_copy))
    if result is not None:
        result["history_complete"] = history_complete
    return state, result, traces


def classify_abnormal_badges(
    result: dict | None,
    *,
    today_headroom: dict | None = None,
    next_day_headroom: dict | None = None,
    is_limit_up: bool = False,
    close_pct: float | None = None,
    high_pct: float | None = None,
) -> list[dict]:
    """严格仅用截至当日 T 的数据判定个股异动博弈行为徽章。"""
    if not result:
        return []
    windows = result.get("windows") or {}
    triggered_severe = bool(positive_severe_reasons(result))
    triggered_ordinary = any(
        key in windows and windows[key].get("closeness", 0.0) >= 1.0
        for key in ("3d", "turnover_3d")
    )
    in_monitoring = is_positive_key_monitoring(result)
    today_known = bool(today_headroom and today_headroom.get("status") == "known")
    today_sev_tight = today_known and today_headroom.get("limit_triggers_severe") is True
    today_ord_tight = today_known and today_headroom.get("limit_triggers_ordinary") is True

    badges: list[dict] = []
    if is_limit_up and ((today_sev_tight and triggered_severe) or in_monitoring):
        badges.append({"code": "breakthrough", "label": "无惧异动破局", "tone": "danger"})
    elif (not is_limit_up) and triggered_severe:
        badges.append({"code": "tripped_severe", "label": "踩线触发", "tone": "warning"})

    dodged_severe = False
    if today_sev_tight and not triggered_severe:
        binding = today_headroom.get("binding_window")
        sev_cap = today_headroom.get("severe_cap_pct")
        sev_closeness_vals = [
            windows[k]["closeness"]
            for k in ("10d", "30d")
            if k in windows and windows[k].get("value", 0.0) > 0
        ]
        if binding == "same_dir_10d" and "3d" in windows and windows["3d"].get("value", 0.0) > 0:
            sev_closeness_vals.append(windows["3d"]["closeness"])
        sev_closeness = max(sev_closeness_vals, default=0.0)
        intraday_pressed = (
            high_pct is not None
            and close_pct is not None
            and sev_cap is not None
            and high_pct > sev_cap > close_pct
        )
        if 0.88 <= sev_closeness < 1.0 or intraday_pressed:
            dodged_severe = True
            if binding == "same_dir_10d":
                badges.append({"code": "dodge_same_dir", "label": "绕同向", "tone": "accent"})
            else:
                badges.append({"code": "dodge_severe", "label": "绕严异", "tone": "accent"})

    if not dodged_severe and today_ord_tight and not triggered_ordinary:
        ord_cap = today_headroom.get("ordinary_cap_pct")
        w3 = windows.get("3d")
        c3 = w3["closeness"] if w3 and w3.get("value", 0.0) > 0 else 0.0
        intraday_ord_pressed = (
            high_pct is not None
            and close_pct is not None
            and ord_cap is not None
            and high_pct > ord_cap > close_pct
            and c3 > 0
        )
        if 0.90 <= c3 < 1.0 or intraday_ord_pressed:
            badges.append({"code": "dodge_ordinary", "label": "绕一般异动", "tone": "info"})

    if (
        not result.get("is_intraday_estimate")
        and next_day_headroom
        and next_day_headroom.get("status") == "known"
        and next_day_headroom.get("d1_limit_triggers_severe") is True
    ):
        badges.append({
            "code": "next_day_warning",
            "label": "明日触线预警",
            "tone": "warning",
            "cap_pct": next_day_headroom.get("severe_cap_pct"),
            "trigger_price": next_day_headroom.get("severe_trigger_price"),
            "binding_window": next_day_headroom.get("binding_window"),
        })

    return badges
