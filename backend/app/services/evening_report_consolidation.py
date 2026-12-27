"""晚报强势整理观察池（P 池）纯识别引擎。

大阳线启动后，股价缩量横盘、收盘守住多空线即可进入观察；守住五日线排在前面。
本模块仅做纯形态识别、状态机推进、排序与结果汇总，不读写数据库、不请求数据源。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from statistics import fmean

import polars as pl

from app.services.evening_report_niche import LIQUIDITY, liquidity_check
from app.services.evening_report_rules import compare, ensure_str_date, finite

RULE_VERSION = "consolidation-v1"
MIN_SESSIONS = 3
FIRST_SIGNAL_MAX_SESSIONS = 5
MAX_SESSIONS = 8
ANCHOR_RETURN_THRESHOLDS: dict[str, float] = {"main": 0.07, "chinext": 0.10}
MAX_RANGE_PCT = 0.06
MAX_SHRINK_VOLUME_RATIO = 0.80
MIN_BREAKOUT_VOLUME_RATIO = 1.20

_GRADE_RANK = {"strong": 0, "normal": 1}
_HELD_MA5_RANK = {True: 0, False: 1}


def _check_bar_fields(
    row: Mapping | None,
    day: str,
    halted_days: set[str] | frozenset[str],
    *,
    require_bull_bear: bool = False,
    require_raw_close: bool = False,
) -> str | None:
    """校验单日正式行情完整性；通过返回 None，缺失或停牌返回具体原因码。"""
    if day in halted_days:
        return "halted"
    if not row or row.get("formal") is not True:
        return "missing_formal_bar"
    for field in ("open", "high", "low", "close", "volume"):
        if not finite(row.get(field), positive=True):
            return "invalid_ohlcv"
    if require_raw_close and not finite(row.get("raw_close"), positive=True):
        return "invalid_raw_close"
    if require_bull_bear and not finite(row.get("bull_bear_line"), positive=True):
        return "missing_bull_bear_line"
    return None


def _liquidity_at_day(
    rows: Mapping[str, Mapping],
    calendar: list[str],
    day_idx: int,
    halted_days: set[str] | frozenset[str],
    board: str,
) -> dict:
    """复用 liquidity_check，仅取截至推进日 day_idx 的当日额与近 5 日有效成交额。"""
    window = calendar[max(0, day_idx - 4) : day_idx + 1]
    amounts_5: list[float] = []
    amount_day: float | None = None
    target_day = calendar[day_idx]
    for d in window:
        if d in halted_days:
            continue
        bar = rows.get(d)
        if not bar or bar.get("formal") is not True:
            continue
        amt = bar.get("amount")
        if finite(amt, positive=True):
            val = float(amt)
            amounts_5.append(val)
            if d == target_day:
                amount_day = val
    values = {
        "amount_day": amount_day,
        "amount_mean_5d": fmean(amounts_5) if amounts_5 else None,
        "amount_max_5d": max(amounts_5) if amounts_5 else None,
    }
    return liquidity_check(values, board)


def _make_outcome(
    anchor_date: str,
    sessions_since_anchor: int,
    status: str,
    reason: str,
    *,
    missing_data: bool = False,
    affected_anchor: bool = False,
    unverified_anchor_missing: bool = False,
    detail_date: str | None = None,
    first_signal_date: str | None = None,
) -> dict:
    return {
        "anchor_date": anchor_date,
        "sessions_since_anchor": sessions_since_anchor,
        "status": status,
        "reason": reason,
        "missing_data": missing_data,
        "affected_anchor": affected_anchor,
        "unverified_anchor_missing": unverified_anchor_missing,
        "detail_date": detail_date,
        "first_signal_date": first_signal_date,
    }


def _build_item(
    *,
    symbol: str,
    name: str,
    board: str,
    anchor_date: str,
    first_signal_date: str,
    sessions_since_anchor: int,
    trade_date: str,
    state: str,
    grade: str | None,
    held_ma5: bool | None,
    anchor_return: float,
    anchor_open: float,
    anchor_close: float,
    close_d: float,
    raw_close_d: float,
    prev_close_d: float,
    ma5_d: float | None,
    bull_bear_d: float,
    prior_upper_close: float,
    range_pct: float,
    volume_vs_anchor: float,
    breakout_volume_ratio: float | None,
) -> dict:
    dist_upper = (
        float(close_d / prior_upper_close - 1.0)
        if finite(prior_upper_close, positive=True)
        else None
    )
    change_pct = (
        float(close_d / prev_close_d - 1.0)
        if finite(prev_close_d, positive=True)
        else None
    )
    return {
        "symbol": symbol,
        "name": name,
        "board": board,
        "anchor_date": anchor_date,
        "first_signal_date": first_signal_date,
        "sessions_since_anchor": sessions_since_anchor,
        "is_new": first_signal_date == trade_date,
        "state": state,
        "grade": grade,
        "held_ma5": held_ma5,
        "anchor_return": float(anchor_return),
        "close": float(close_d),
        "raw_close": float(raw_close_d),
        "change_pct": change_pct,
        "ma5": float(ma5_d) if finite(ma5_d, positive=True) else None,
        "bull_bear_line": float(bull_bear_d),
        "prior_upper_close": float(prior_upper_close),
        "distance_to_upper_close": dist_upper,
        "range_pct": float(range_pct),
        "volume_vs_anchor": float(volume_vs_anchor),
        "breakout_volume_ratio": (
            float(breakout_volume_ratio) if breakout_volume_ratio is not None else None
        ),
        "anchor_body_mid": float((anchor_open + anchor_close) / 2.0),
        "primary_branch": None,
        "selected_pool": None,
        "financial_risk": None,
        "abnormal_move": None,
        "risks": [],
    }


def _evaluate_anchor(
    symbol: str,
    name: str,
    board: str,
    rows: Mapping[str, Mapping],
    calendar: list[str],
    a_idx: int,
    d_idx: int,
    halted_days: set[str] | frozenset[str],
) -> tuple[dict | None, dict]:
    """对单个启动日 A 按市场日历顺序推进至报告日 D。"""
    anchor_date = calendar[a_idx]
    trade_date = calendar[d_idx]
    k_total = d_idx - a_idx
    prev_day = calendar[a_idx - 1]
    threshold = ANCHOR_RETURN_THRESHOLDS[board]
    a_err = _check_bar_fields(rows.get(anchor_date), anchor_date, halted_days)
    if a_err is not None:
        return None, _make_outcome(
            anchor_date, k_total, "skipped", f"anchor_{a_err}",
            missing_data=True,
            affected_anchor=False,
            unverified_anchor_missing=(a_err != "halted"),
            detail_date=anchor_date,
        )
    prev_err = _check_bar_fields(rows.get(prev_day), prev_day, halted_days)
    if prev_err is not None:
        a_row = rows[anchor_date]
        a_chg = a_row.get("change_pct")
        affected = bool(
            compare(float(a_row["close"]), float(a_row["open"]), "gt") is True
            and finite(a_chg)
            and compare(float(a_chg), threshold, "ge") is True
        )
        return None, _make_outcome(
            anchor_date, k_total, "skipped", f"anchor_prev_{prev_err}",
            missing_data=True,
            affected_anchor=affected,
            unverified_anchor_missing=False,
            detail_date=prev_day,
        )

    prev_bar = rows[prev_day]
    a_bar = rows[anchor_date]
    prev_close_a = float(prev_bar["close"])
    open_a = float(a_bar["open"])
    close_a = float(a_bar["close"])
    vol_a = float(a_bar["volume"])
    anchor_return = close_a / prev_close_a - 1.0
    if compare(close_a, open_a, "gt") is not True or compare(anchor_return, threshold, "ge") is not True:
        return None, _make_outcome(anchor_date, k_total, "rejected", "not_anchor_candle", detail_date=anchor_date)

    closes_so_far: list[float] = [close_a]
    vols_by_idx: dict[int, float] = {a_idx: vol_a}
    first_signal_idx: int | None = None
    ma5_broken = False
    ma5_missing_seen = False

    for t in range(a_idx + 1, d_idx + 1):
        day_t = calendar[t]
        k = t - a_idx
        row_t = rows.get(day_t)
        err = _check_bar_fields(
            row_t, day_t, halted_days,
            require_bull_bear=True, require_raw_close=(t == d_idx),
        )
        if err is not None:
            return None, _make_outcome(
                anchor_date, k_total, "skipped", f"window_{err}",
                missing_data=True, affected_anchor=True, detail_date=day_t,
                first_signal_date=calendar[first_signal_idx] if first_signal_idx is not None else None,
            )

        c_t = float(row_t["close"])
        v_t = float(row_t["volume"])
        bbl_t = float(row_t["bull_bear_line"])
        vols_by_idx[t] = v_t

        # 支撑优先于一切：任一日收盘低于当日多空线即失效且不可复活。
        if compare(c_t, bbl_t, "ge") is not True:
            return None, _make_outcome(
                anchor_date, k_total, "exited", "broke_bull_bear",
                detail_date=day_t,
                first_signal_date=calendar[first_signal_idx] if first_signal_idx is not None else None,
            )

        ma5_t = row_t.get("ma5")
        if finite(ma5_t, positive=True):
            if compare(c_t, float(ma5_t), "lt") is True:
                ma5_broken = True
        else:
            ma5_missing_seen = True

        if first_signal_idx is None:
            closes_so_far.append(c_t)
            if MIN_SESSIONS <= k <= FIRST_SIGNAL_MAX_SESSIONS:
                range_pct = max(closes_so_far) / min(closes_so_far) - 1.0
                vol_vs_anchor = v_t / vol_a
                liq = _liquidity_at_day(rows, calendar, t, halted_days, board)
                if (
                    compare(range_pct, MAX_RANGE_PCT, "le") is True
                    and compare(vol_vs_anchor, MAX_SHRINK_VOLUME_RATIO, "le") is True
                    and liq["passed"] is True
                ):
                    first_signal_idx = t
            if k >= FIRST_SIGNAL_MAX_SESSIONS and first_signal_idx is None:
                return None, _make_outcome(
                    anchor_date, k_total, "rejected", "no_first_signal", detail_date=day_t,
                )
            continue

        # 已找到首次信号 F，t ∈ [F+1, D]：先查放量突破，再维护横盘区间。
        prior_upper = max(closes_so_far)
        prior_lower = min(closes_so_far)
        prev3_vols = [vols_by_idx.get(t - 3), vols_by_idx.get(t - 2), vols_by_idx.get(t - 1)]
        if any(not finite(v, positive=True) for v in prev3_vols):
            return None, _make_outcome(
                anchor_date, k_total, "skipped", "window_invalid_prev3_volume",
                missing_data=True, affected_anchor=True, detail_date=day_t,
                first_signal_date=calendar[first_signal_idx],
            )
        mean_prev3 = fmean(float(v) for v in prev3_vols)  # type: ignore[arg-type]
        breakout_vol_ratio = v_t / mean_prev3
        if (
            compare(c_t, prior_upper, "gt") is True
            and compare(breakout_vol_ratio, MIN_BREAKOUT_VOLUME_RATIO, "ge") is True
        ):
            first_date = calendar[first_signal_idx]
            if t < d_idx:
                return None, _make_outcome(
                    anchor_date, k_total, "exited", "prior_breakout_completed",
                    detail_date=day_t, first_signal_date=first_date,
                )
            held_ma5: bool | None = False if ma5_broken else (None if ma5_missing_seen else True)
            item = _build_item(
                symbol=symbol, name=name, board=board,
                anchor_date=anchor_date, first_signal_date=first_date,
                sessions_since_anchor=k_total, trade_date=trade_date,
                state="breakout", grade=None, held_ma5=held_ma5,
                anchor_return=anchor_return, anchor_open=open_a, anchor_close=close_a,
                close_d=c_t, raw_close_d=float(row_t["raw_close"]),
                prev_close_d=closes_so_far[-1], ma5_d=ma5_t, bull_bear_d=bbl_t,
                prior_upper_close=prior_upper, range_pct=prior_upper / prior_lower - 1.0,
                volume_vs_anchor=v_t / vol_a, breakout_volume_ratio=breakout_vol_ratio,
            )
            return item, _make_outcome(
                anchor_date, k_total, "breakout", "ok",
                detail_date=day_t, first_signal_date=first_date,
            )

        closes_so_far.append(c_t)
        new_range_pct = max(closes_so_far) / min(closes_so_far) - 1.0
        if compare(new_range_pct, MAX_RANGE_PCT, "le") is not True:
            reason = "range_expanded_up" if c_t > prior_upper else "range_broken_down"
            return None, _make_outcome(
                anchor_date, k_total, "exited", reason,
                detail_date=day_t, first_signal_date=calendar[first_signal_idx],
            )

    if first_signal_idx is None:
        return None, _make_outcome(anchor_date, k_total, "rejected", "no_first_signal", detail_date=trade_date)

    row_d = rows[trade_date]
    c_d = float(row_d["close"])
    v_d = float(row_d["volume"])
    bbl_d = float(row_d["bull_bear_line"])
    ma5_d = row_d.get("ma5")
    grade: str | None
    if finite(ma5_d, positive=True):
        grade = "strong" if compare(c_d, float(ma5_d), "ge") is True else "normal"
    else:
        grade = None
    held_ma5 = False if ma5_broken else (None if ma5_missing_seen else True)
    first_date = calendar[first_signal_idx]
    item = _build_item(
        symbol=symbol, name=name, board=board,
        anchor_date=anchor_date, first_signal_date=first_date,
        sessions_since_anchor=k_total, trade_date=trade_date,
        state="watch", grade=grade, held_ma5=held_ma5,
        anchor_return=anchor_return, anchor_open=open_a, anchor_close=close_a,
        close_d=c_d, raw_close_d=float(row_d["raw_close"]),
        prev_close_d=closes_so_far[-2], ma5_d=ma5_d, bull_bear_d=bbl_d,
        prior_upper_close=max(closes_so_far[:-1]),
        range_pct=max(closes_so_far) / min(closes_so_far) - 1.0,
        volume_vs_anchor=v_d / vol_a, breakout_volume_ratio=None,
    )
    return item, _make_outcome(
        anchor_date, k_total, "watch", "ok",
        detail_date=trade_date, first_signal_date=first_date,
    )


def _select_winning_candidate(candidates: list[dict]) -> dict | None:
    """同股多启动日裁决：优先 breakout，同状态取启动日最近（anchor_date 最大）。"""
    if not candidates:
        return None
    return max(candidates, key=lambda it: (1 if it["state"] == "breakout" else 0, it["anchor_date"]))


def evaluate_symbol_consolidation(
    symbol: str,
    rows: Mapping[str, Mapping],
    calendar: list[str],
    halted_days: set[str] | frozenset[str] | None = None,
    *,
    board: str | None,
    trade_date: str | None = None,
    name: str | None = None,
) -> dict:
    """对单只股票在 [D-8, D-3] 内全部候选启动日独立重放状态机，返回胜出项与诊断日志。"""
    halted = {str(d) for d in (halted_days or ())}
    cal = [str(d) for d in calendar]
    if trade_date is not None:
        target = str(trade_date)
        cal = [d for d in cal if d <= target]
    empty_res = {
        "item": None,
        "candidates": [],
        "outcomes": [],
        "has_missing_skip": False,
        "has_affected_missing_skip": False,
        "has_unverified_anchor_missing": False,
        "skipped_reasons": [],
    }
    if not cal or (trade_date is not None and cal[-1] != str(trade_date)):
        return empty_res
    if board not in ANCHOR_RETURN_THRESHOLDS:
        return empty_res

    d_idx = len(cal) - 1
    if d_idx < MIN_SESSIONS + 1:
        return empty_res

    start_idx = max(1, d_idx - MAX_SESSIONS)
    end_idx = d_idx - MIN_SESSIONS
    stock_name = name or symbol
    candidates: list[dict] = []
    outcomes: list[dict] = []
    for a_idx in range(start_idx, end_idx + 1):
        item, outcome = _evaluate_anchor(
            symbol, stock_name, board, rows, cal, a_idx, d_idx, halted,
        )
        outcomes.append(outcome)
        if item is not None:
            candidates.append(item)

    winner = _select_winning_candidate(candidates)
    skipped = [o for o in outcomes if o["missing_data"]]
    affected_skipped = [o for o in skipped if o["affected_anchor"]]
    unverified_skipped = [o for o in skipped if o["unverified_anchor_missing"]]
    return {
        "item": winner,
        "candidates": candidates,
        "outcomes": outcomes,
        "has_missing_skip": bool(skipped),
        "has_affected_missing_skip": bool(affected_skipped),
        "has_unverified_anchor_missing": bool(unverified_skipped),
        "skipped_reasons": skipped,
    }


def _consolidation_sort_key(item: dict) -> tuple:
    state = item.get("state")
    symbol = str(item.get("symbol") or "")
    if state == "breakout":
        bvr = item.get("breakout_volume_ratio")
        bvr_key = (0, -float(bvr)) if finite(bvr) else (1, 0.0)
        return (0, bvr_key, symbol)
    if state == "watch":
        grade_rank = _GRADE_RANK.get(item.get("grade"), 2)
        held = item.get("held_ma5")
        held_rank = _HELD_MA5_RANK.get(held, 2) if isinstance(held, bool) else 2
        rp = item.get("range_pct")
        rp_key = (0, float(rp)) if finite(rp) else (1, 0.0)
        vva = item.get("volume_vs_anchor")
        vva_key = (0, float(vva)) if finite(vva) else (1, 0.0)
        return (1, grade_rank, held_rank, rp_key, vva_key, symbol)
    return (2, symbol)


def sort_consolidation_items(items: list[dict]) -> list[dict]:
    """统一排序：突破在前（量比降序/代码升序），观察在后（强度/守MA5/宽度升序/量比升序/代码升序）。"""
    return sorted(items, key=_consolidation_sort_key)


def build_consolidation_summary(
    items: list[dict],
    *,
    skipped_missing_count: int = 0,
    unverified_anchor_missing_count: int = 0,
) -> dict:
    """根据最终观察项计算标准统计摘要。"""
    total = len(items)
    watch_count = sum(1 for it in items if it.get("state") == "watch")
    breakout_count = sum(1 for it in items if it.get("state") == "breakout")
    new_count = sum(1 for it in items if it.get("is_new") is True)
    overlap_count = sum(1 for it in items if it.get("selected_pool") is not None)
    return {
        "total_count": total,
        "watch_count": watch_count,
        "breakout_count": breakout_count,
        "new_count": new_count,
        "overlap_count": overlap_count,
        "standalone_count": total - overlap_count,
        "skipped_missing_count": int(skipped_missing_count),
        "unverified_anchor_missing_count": int(unverified_anchor_missing_count),
    }


def _merge_risks(*groups: list[str] | None) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        if not group:
            continue
        for text in group:
            if text and text not in seen:
                seen.add(text)
                merged.append(text)
    return merged


def finalize_consolidation_watch(
    watch: dict,
    *,
    selected_pool_map: Mapping[str, str] | None = None,
    primary_branch_map: Mapping[str, dict] | None = None,
    financial_risks: Mapping[str, dict] | None = None,
    abnormal_moves: Mapping[str, dict] | None = None,
    extra_risks: Mapping[str, list[str]] | None = None,
    exclude_confirmed_financial_risk: bool = True,
) -> dict:
    """关联五池、主线分支、点时财务排雷与异动信息，过滤已确认财务硬风险并重算统计与排序。"""
    pool_map = selected_pool_map or {}
    branch_map = primary_branch_map or {}
    fin_map = financial_risks or {}
    move_map = abnormal_moves or {}
    risk_map = extra_risks or {}

    out_items: list[dict] = []
    for raw_item in watch.get("items") or []:
        sym = raw_item["symbol"]
        item = {**raw_item, "risks": list(raw_item.get("risks") or [])}
        fin = fin_map.get(sym, item.get("financial_risk"))
        if fin is not None:
            item["financial_risk"] = fin
        if exclude_confirmed_financial_risk and (fin or {}).get("excluded") is True:
            continue
        if sym in pool_map:
            item["selected_pool"] = pool_map[sym]
        if sym in branch_map:
            item["primary_branch"] = branch_map[sym]
        if sym in move_map:
            item["abnormal_move"] = move_map[sym]
        fin_notes = [fin["risk_note"]] if fin and fin.get("risk_note") else None
        item["risks"] = _merge_risks(item["risks"], fin_notes, risk_map.get(sym))
        out_items.append(item)

    sorted_items = sort_consolidation_items(out_items)
    prev_summary = watch.get("summary") or {}
    skipped = int(prev_summary.get("skipped_missing_count") or 0)
    unverified = int(prev_summary.get("unverified_anchor_missing_count") or 0)
    return {
        "rule_version": watch.get("rule_version") or RULE_VERSION,
        "summary": build_consolidation_summary(
            sorted_items,
            skipped_missing_count=skipped,
            unverified_anchor_missing_count=unverified,
        ),
        "items": sorted_items,
    }


def _prescreen_anchor_symbols(
    prices: pl.DataFrame,
    meta_map: Mapping[str, dict],
    cal_window: list[str],
    anchor_days: set[str],
    halts: Mapping[str, set[str]],
) -> set[str]:
    """向量化预筛在 [D-8, D-3] 存在启动阳线候选的股票，只对少量候选推进逐日状态机。"""
    if prices.is_empty() or not meta_map or not anchor_days:
        return set()
    required_cols = {"symbol", "date", "open", "close", "formal"}
    if not required_cols <= set(prices.columns):
        return set(meta_map)

    day_index_df = pl.DataFrame(
        {"date": cal_window, "_day_idx": list(range(len(cal_window)))},
        schema={"date": pl.String, "_day_idx": pl.Int32},
    )
    board_df = pl.DataFrame(
        [(sym, ANCHOR_RETURN_THRESHOLDS[m["board"]]) for sym, m in meta_map.items()],
        schema={"symbol": pl.String, "_thresh": pl.Float64},
        orient="row",
    )
    cols = ["symbol", "date", "open", "close", "formal"]
    has_chg = "change_pct" in prices.columns
    if has_chg:
        cols.append("change_pct")

    sub = (
        ensure_str_date(prices.select(cols))
        .filter(pl.col("symbol").is_in(list(meta_map)) & pl.col("date").is_in(cal_window))
        .unique(subset=["symbol", "date"], keep="last", maintain_order=True)
        .with_columns(
            pl.col("open").cast(pl.Float64, strict=False),
            pl.col("close").cast(pl.Float64, strict=False),
            pl.col("formal").cast(pl.Boolean, strict=False),
            *([pl.col("change_pct").cast(pl.Float64, strict=False)] if has_chg else []),
        )
        .join(day_index_df, on="date", how="inner")
        .join(board_df, on="symbol", how="inner")
    )
    if sub.is_empty():
        return set()

    window_set = set(cal_window)
    halt_pairs = [(s, d) for s in meta_map for d in halts.get(s, ()) if d in window_set]
    if halt_pairs:
        h_df = pl.DataFrame(halt_pairs, schema={"symbol": pl.String, "date": pl.String}, orient="row").with_columns(
            pl.lit(True).alias("_halted")
        )
        sub = sub.join(h_df, on=["symbol", "date"], how="left")
    else:
        sub = sub.with_columns(pl.lit(False).alias("_halted"))

    sub = sub.sort(["symbol", "_day_idx"]).with_columns(
        pl.col("_halted").fill_null(False),
        pl.col("_day_idx").shift(1).over("symbol").alias("_prev_idx"),
        pl.col("close").shift(1).over("symbol").alias("_prev_close"),
        pl.col("formal").shift(1).over("symbol").alias("_prev_formal"),
        pl.col("_halted").fill_null(False).shift(1).over("symbol").alias("_prev_halted"),
    )
    candle_ok = (
        pl.col("date").is_in(list(anchor_days))
        & pl.col("formal").eq(True)
        & ~pl.col("_halted")
        & pl.col("open").is_finite()
        & pl.col("close").is_finite()
        & (pl.col("open") > 0)
        & (pl.col("close") > pl.col("open") + 1e-12)
    )
    prev_ok = (
        ((pl.col("_day_idx") - pl.col("_prev_idx")) == 1).fill_null(False)
        & pl.col("_prev_formal").eq(True).fill_null(False)
        & ~pl.col("_prev_halted").fill_null(True)
        & pl.col("_prev_close").is_finite().fill_null(False)
        & (pl.col("_prev_close") > 0).fill_null(False)
    )
    direct_anchor = (
        candle_ok
        & prev_ok
        & ((pl.col("close") / pl.col("_prev_close") - 1.0) >= pl.col("_thresh") - 1e-12)
    )
    cond = direct_anchor
    if has_chg:
        missing_prev_anchor = (
            candle_ok
            & ~prev_ok
            & pl.col("change_pct").is_finite().fill_null(False)
            & (pl.col("change_pct") >= pl.col("_thresh") - 1e-12)
        )
        cond = direct_anchor | missing_prev_anchor
    return set(sub.filter(cond)["symbol"].unique().to_list())


_ANCHOR_REQUIRED_COLS = ("formal", "open", "high", "low", "close", "volume")


def _count_unverified_anchor_missing(
    prices: pl.DataFrame,
    meta_map: Mapping[str, dict],
    anchor_days: set[str],
    halts: Mapping[str, set[str]],
) -> int:
    """向量化统计基础池中在 anchor_days 存在非停牌且缺有效正式 OHLCV 日期的去重股票数。"""
    if not meta_map or not anchor_days:
        return 0
    total_anchor_days = len(anchor_days)
    expected_by_sym = {
        sym: total_anchor_days - len(anchor_days.intersection(halts.get(sym, ())))
        for sym in meta_map
    }
    if prices.is_empty() or not ({"symbol", "date", *_ANCHOR_REQUIRED_COLS} <= set(prices.columns)):
        return sum(1 for exp in expected_by_sym.values() if exp > 0)

    anchor_list = sorted(anchor_days)
    sub = (
        ensure_str_date(prices.select(["symbol", "date", *_ANCHOR_REQUIRED_COLS]))
        .filter(pl.col("symbol").is_in(list(meta_map)) & pl.col("date").is_in(anchor_list))
        .unique(subset=["symbol", "date"], keep="last", maintain_order=True)
    )
    if sub.is_empty():
        return sum(1 for exp in expected_by_sym.values() if exp > 0)

    halt_pairs = [(sym, d) for sym in meta_map for d in anchor_days.intersection(halts.get(sym, ()))]
    if halt_pairs:
        h_df = pl.DataFrame(halt_pairs, schema={"symbol": pl.String, "date": pl.String}, orient="row")
        sub = sub.join(h_df, on=["symbol", "date"], how="anti")

    valid_expr = pl.col("formal").cast(pl.Boolean, strict=False).eq(True).fill_null(False)
    for field in ("open", "high", "low", "close", "volume"):
        col = pl.col(field).cast(pl.Float64, strict=False)
        valid_expr = valid_expr & col.is_finite().fill_null(False) & (col > 0).fill_null(False)

    valid_df = sub.filter(valid_expr).group_by("symbol").len(name="_valid_days")
    valid_counts = dict(valid_df.iter_rows())
    return sum(
        1 for sym, exp in expected_by_sym.items() if exp > 0 and valid_counts.get(sym, 0) < exp
    )


def _eligible_meta_map(
    metadata: pl.DataFrame | list[dict],
    trade_date: str,
    halts: Mapping[str, set[str]],
) -> dict[str, dict]:
    rows = metadata.iter_rows(named=True) if isinstance(metadata, pl.DataFrame) else metadata
    result: dict[str, dict] = {}
    for meta in rows:
        sym = meta.get("symbol")
        if not sym:
            continue
        if meta.get("in_scope") is not True:
            continue
        if meta.get("board") not in LIQUIDITY:
            continue
        if trade_date in halts.get(sym, ()):
            continue
        if meta.get("trading_normal") is not True:
            continue
        if meta.get("qualification_pause") is True:
            continue
        result[str(sym)] = dict(meta)
    return result


def select_consolidation_watch(
    prices: pl.DataFrame,
    metadata: pl.DataFrame | list[dict],
    calendar: list[str],
    halts: Mapping[str, set[str] | frozenset[str]] | None = None,
    *,
    trade_date: str | None = None,
    groups: Mapping[tuple[str], pl.DataFrame] | None = None,
    selected_pool_map: Mapping[str, str] | None = None,
    primary_branch_map: Mapping[str, dict] | None = None,
    financial_risks: Mapping[str, dict] | None = None,
    abnormal_moves: Mapping[str, dict] | None = None,
    extra_risks: Mapping[str, list[str]] | None = None,
    exclude_confirmed_financial_risk: bool = True,
    cancel_check: Callable[[], None] | None = None,
) -> dict:
    """批量识别晚报强势整理观察池（P 池），返回标准结构（rule_version / summary / items）。"""
    check = cancel_check or (lambda: None)
    check()
    cal = [str(d) for d in calendar]
    if trade_date is not None:
        target = str(trade_date)
        cal = [d for d in cal if d <= target]
    if not cal or (trade_date is not None and cal[-1] != str(trade_date)):
        return {
            "rule_version": RULE_VERSION,
            "summary": build_consolidation_summary([], skipped_missing_count=0),
            "items": [],
        }

    target_day = cal[-1]
    d_idx = len(cal) - 1
    if d_idx < MIN_SESSIONS + 1:
        return {
            "rule_version": RULE_VERSION,
            "summary": build_consolidation_summary([], skipped_missing_count=0),
            "items": [],
        }

    norm_halts: dict[str, set[str]] = {
        str(sym): {str(d) for d in days} for sym, days in (halts or {}).items()
    }
    meta_map = _eligible_meta_map(metadata, target_day, norm_halts)
    if not meta_map:
        return {
            "rule_version": RULE_VERSION,
            "summary": build_consolidation_summary([], skipped_missing_count=0),
            "items": [],
        }

    win_start = max(0, d_idx - (MAX_SESSIONS + 1))
    cal_window = cal[win_start : d_idx + 1]
    anchor_days = set(cal[max(1, d_idx - MAX_SESSIONS) : d_idx - MIN_SESSIONS + 1])
    unverified_anchor_missing_count = _count_unverified_anchor_missing(
        prices, meta_map, anchor_days, norm_halts
    )
    if prices.is_empty():
        return {
            "rule_version": RULE_VERSION,
            "summary": build_consolidation_summary(
                [],
                skipped_missing_count=0,
                unverified_anchor_missing_count=unverified_anchor_missing_count,
            ),
            "items": [],
        }

    candidate_symbols = sorted(
        _prescreen_anchor_symbols(prices, meta_map, cal_window, anchor_days, norm_halts)
    )
    if not candidate_symbols:
        return {
            "rule_version": RULE_VERSION,
            "summary": build_consolidation_summary(
                [],
                skipped_missing_count=0,
                unverified_anchor_missing_count=unverified_anchor_missing_count,
            ),
            "items": [],
        }

    check()
    cand_groups: Mapping[tuple[str], pl.DataFrame]
    if groups is not None:
        cand_groups = groups
    else:
        sub_prices = ensure_str_date(prices).filter(
            pl.col("symbol").is_in(candidate_symbols) & pl.col("date").is_in(cal_window)
        )
        cand_groups = sub_prices.partition_by("symbol", as_dict=True)

    window_set = set(cal_window)
    items: list[dict] = []
    skipped_missing_count = 0
    for sym in candidate_symbols:
        check()
        meta = meta_map[sym]
        bars = cand_groups.get((sym,))
        rows: dict[str, dict] = {}
        if bars is not None and not bars.is_empty():
            for r in bars.iter_rows(named=True):
                d_str = str(r["date"])
                if d_str in window_set:
                    rows[d_str] = r
        res = evaluate_symbol_consolidation(
            sym,
            rows,
            cal_window,
            norm_halts.get(sym),
            board=meta.get("board"),
            trade_date=target_day,
            name=meta.get("name") or sym,
        )
        if res["item"] is not None:
            items.append(res["item"])
        elif res["has_affected_missing_skip"]:
            skipped_missing_count += 1

    sorted_items = sort_consolidation_items(items)
    watch = {
        "rule_version": RULE_VERSION,
        "summary": build_consolidation_summary(
            sorted_items,
            skipped_missing_count=skipped_missing_count,
            unverified_anchor_missing_count=unverified_anchor_missing_count,
        ),
        "items": sorted_items,
    }
    if any(
        arg is not None
        for arg in (selected_pool_map, primary_branch_map, financial_risks, abnormal_moves, extra_risks)
    ):
        return finalize_consolidation_watch(
            watch,
            selected_pool_map=selected_pool_map,
            primary_branch_map=primary_branch_map,
            financial_risks=financial_risks,
            abnormal_moves=abnormal_moves,
            extra_risks=extra_risks,
            exclude_confirmed_financial_risk=exclude_confirmed_financial_risk,
        )
    return watch
