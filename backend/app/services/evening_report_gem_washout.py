"""创业板首板洗盘轨（gem_washout）：轮动/分歧修复期非主线 300/301 首板次日缩量守 MA5 套利。"""
from __future__ import annotations

import re
from statistics import fmean, median

import polars as pl

from app.services.evening_report_rules import (
    dip_stop_price,
    ensure_str_date,
    finite,
    minutes_since_open,
    ratio,
)
from app.services.evening_report_tracks import headroom_tight

VERSION = "gem-washout-v2"
MAX_QUOTA = 3
GEM_RE = re.compile(r"^30[01]\d{3}\.SZ$")
_GEM_RE = GEM_RE
MIN_D1_LIQUIDITY = 3e8


def micro_purity(micro_row: dict | None) -> tuple[bool, float]:
    """当 limit_up_micro 可用时按首封时间与炸板次数评分；缺失时退回中性分 0.50。"""
    if not micro_row:
        return True, 0.50
    first_seal = str(micro_row.get("first_seal_time") or "")
    open_cnt = micro_row.get("open_board_count")
    if not first_seal or first_seal > "14:00" or open_cnt is None or open_cnt > 2:
        return False, 0.0
    mins = minutes_since_open(first_seal)
    if mins is None:
        return False, 0.0
    return True, round(max(0.0, (1.0 - mins / 240.0) - 0.15 * float(open_cnt)), 6)


_micro_purity = micro_purity


def vol_cap_and_min_cpos(d1_ratio: float) -> tuple[float, float]:
    """按 D-1 首板量能放大比返回 D 日分段量比上限与最低收盘位置。"""
    if d1_ratio < 2.2:
        return 1.60, 0.50
    if d1_ratio <= 3.5:
        return 1.15, 0.45
    return 0.90, 0.45


def check_washout_today_and_d1(
    d1_row: dict | None,
    *,
    close_qfq: float | None,
    low_qfq: float | None,
    ma5: float | None,
    chg: float | None,
    cpos: float | None,
    vol_d: float | None,
    is_limit_up: bool,
    is_limit_down: bool,
    require_d1_signal_limit_up: bool = False,
) -> tuple[float, float, float] | None:
    """盘后与 14:30 共用的 W 轨 D-1/D 基础形态校验，通过返回 (vol_prev, d1_amt, vol_ratio_d1)。"""
    if not d1_row:
        return None
    if require_d1_signal_limit_up and d1_row.get("signal_limit_up") is not True:
        return None
    if d1_row.get("consecutive_limit_ups") != 1:
        return None
    p_rh, p_rl = d1_row.get("raw_high"), d1_row.get("raw_low")
    vol_prev, d1_amt = d1_row.get("volume"), d1_row.get("amount")
    if not (
        finite(p_rh, positive=True) and finite(p_rl, positive=True) and p_rh > p_rl
        and finite(vol_prev, positive=True) and finite(d1_amt, positive=True)
    ):
        return None
    if is_limit_up or is_limit_down:
        return None
    if not (
        finite(vol_d, positive=True)
        and finite(close_qfq, positive=True)
        and finite(low_qfq, positive=True)
        and finite(ma5, positive=True)
        and finite(chg)
        and finite(cpos)
    ):
        return None
    if not (-0.075 - 1e-12 <= chg <= 0.035 + 1e-12):
        return None
    if close_qfq < ma5 - 1e-12 or low_qfq < ma5 * 0.985 - 1e-12 or cpos < 0.45 - 1e-12:
        return None
    return float(vol_prev), float(d1_amt), float(vol_d) / float(vol_prev)


def score_washout_history(
    *,
    d1_amt: float,
    amts_5: list[float],
    prior_20_amts: list[float],
    vol_ratio_d1: float,
    cpos: float,
    c_d2: float | None,
    c_d22: float | None,
    c_d62: float | None,
    micro_row: dict | None,
    close_qfq: float,
    ma5: float,
) -> dict | None:
    """盘后与 14:30 共用的 W 轨历史流动性、分段量能、低位约束与微观纯度评分。"""
    d1_liq = max([a for a in (d1_amt, fmean(amts_5) if amts_5 else None) if finite(a, positive=True)], default=0.0)
    if d1_liq < MIN_D1_LIQUIDITY:
        return None
    d1_ratio = ratio(d1_amt, median(prior_20_amts)) if len(prior_20_amts) >= 10 else None
    if not finite(d1_ratio, positive=True):
        return None
    micro_ok, purity = micro_purity(micro_row)
    if not micro_ok:
        return None
    if not (0.8 - 1e-12 <= d1_ratio <= 6.0 + 1e-12):
        return None
    vol_cap, min_cpos = vol_cap_and_min_cpos(d1_ratio)
    if vol_ratio_d1 > vol_cap + 1e-12 or cpos < min_cpos - 1e-12:
        return None
    if not (finite(c_d2, positive=True) and finite(c_d22, positive=True) and (c_d2 / c_d22 - 1.0) < 0.20):
        return None
    if finite(c_d62, positive=True) and (c_d2 / c_d62 - 1.0) >= 0.40:
        return None
    dist_ma5 = close_qfq / ma5 - 1.0
    return {
        "purity": purity,
        "d1_ratio": d1_ratio,
        "vol_ratio_d1": vol_ratio_d1,
        "vol_cap": vol_cap,
        "dist_ma5": dist_ma5,
        "abs_dist_ma5": abs(dist_ma5),
        "micro_available": micro_row is not None,
    }


def washout_plan(v: dict, prev_low: float | None, *, d_low: float | None = None) -> dict | None:
    close, raw_close, ma5 = v.get("close"), v.get("raw_close"), v.get("ma5")
    factor = ratio(raw_close, close)
    if not (factor and finite(ma5, positive=True)):
        return None
    support = ma5 * factor
    d1_low_raw = prev_low * factor if finite(prev_low, positive=True) else None
    if finite(d_low, positive=True):
        d_low_raw = float(d_low) * factor
    elif finite(v.get("raw_low"), positive=True):
        d_low_raw = float(v["raw_low"])
    elif finite(v.get("low"), positive=True):
        d_low_raw = float(v["low"]) * factor
    else:
        d_low_raw = None
    stop_price, stop_basis, floor_applied = dip_stop_price(
        support,
        {
            "MA5下方3%": support * 0.97,
            "D-1首板最低价": d1_low_raw,
            "D日最低价下方1%": d_low_raw * 0.99 if d_low_raw is not None else None,
        },
        floor_ratio=0.93,
    )
    return {
        "track": "W",
        "reference_prices": {"reference": support, "close": raw_close},
        "basis_close": raw_close,
        "support_price": support,
        "stop_price": stop_price,
        "stop_basis": stop_basis,
        "floor_applied": floor_applied,
        "trigger": "回踩MA5附近企稳且未破止损",
    }


_washout_plan = washout_plan


def select_gem_washout(
    inputs,
    calendar: list[str],
    halts: dict[str, set[str]],
    route: dict,
    *,
    excluded_symbols: set[str],
    stock_values_fn,
    abnormal_fn,
    limit_up_micro: dict[tuple[str, str], dict] | None = None,
    high_dump_symbols: set[str] | None = None,
    financial_risks: dict[str, dict] | None = None,
    groups: dict | None = None,
) -> list[dict]:
    """筛选非主线创业板 300/301 首板次日缩量守 MA5 洗盘标的（最多 3 只）。"""
    open_tracks = route.get("open_tracks") or {}
    if not open_tracks.get("gem_washout") or route.get("pre_ok") is False or len(calendar) < 23:
        return []
    day, prev_day, d2_day, d22_day = calendar[-1], calendar[-2], calendar[-3], calendar[-23]
    dump_set = high_dump_symbols or set()
    micro_map = limit_up_micro or {}
    fin_map = financial_risks or {}

    meta_map = {
        r["symbol"]: r
        for r in inputs.metadata.iter_rows(named=True)
        if r.get("in_scope") is True
        and r.get("board") == "chinext"
        and _GEM_RE.match(str(r.get("symbol") or ""))
        and r["symbol"] not in excluded_symbols
        and not r.get("qualification_pause")
    }
    if not meta_map:
        return []

    if groups is None:
        frame = (
            ensure_str_date(inputs.prices)
            .filter(pl.col("symbol").is_in(list(meta_map)) & pl.col("date").is_in(calendar))
        )
        sym_groups = {k[0]: g for k, g in frame.partition_by("symbol", as_dict=True).items()}
    else:
        sym_groups = {s: g for s in meta_map if (g := groups.get((s,))) is not None}
    d62_day = calendar[-63] if len(calendar) >= 63 else None
    candidates = []
    for symbol, meta in meta_map.items():
        fin = fin_map.get(symbol)
        if fin and fin.get("excluded") is True:
            continue
        if symbol in dump_set or day in halts[symbol] or prev_day in halts[symbol]:
            continue
        bars = sym_groups.get(symbol)
        if bars is None or bars.is_empty():
            continue
        rows = {r["date"]: r for r in bars.iter_rows(named=True)}
        today, prev = rows.get(day, {}), rows.get(prev_day, {})
        if not (today.get("formal") is True and prev.get("formal") is True):
            continue
        # 快速前置过滤避免对不符合 D-1/D 形态的标的算全套个股变量
        if not (prev.get("signal_limit_up") is True and prev.get("consecutive_limit_ups") == 1):
            continue
        close_d, low_d, ma5_d = today.get("close"), today.get("low"), today.get("ma5")
        vals = stock_values_fn(rows, calendar, halts[symbol], meta)
        cpos = vals.get("close_position")
        checked = check_washout_today_and_d1(
            prev,
            close_qfq=close_d,
            low_qfq=low_d,
            ma5=ma5_d,
            chg=vals.get("change_pct"),
            cpos=cpos,
            vol_d=today.get("volume"),
            is_limit_up=today.get("signal_limit_up") is True,
            is_limit_down=today.get("signal_limit_down") is True,
            require_d1_signal_limit_up=True,
        )
        if checked is None:
            continue
        _, d1_amt, vol_ratio_d1 = checked
        d1_amts_5 = [
            rows[d]["amount"] for d in calendar[-6:-1]
            if d in rows and d not in halts[symbol] and rows[d].get("formal") is True and finite(rows[d].get("amount"), positive=True)
        ]
        prior_20 = [
            rows[d]["amount"] for d in calendar[-22:-2]
            if d in rows and d not in halts[symbol] and rows[d].get("formal") is True and finite(rows[d].get("amount"), positive=True)
        ]
        c_d2 = rows.get(d2_day, {}).get("close") if d2_day not in halts[symbol] else None
        c_d22 = rows.get(d22_day, {}).get("close") if d22_day not in halts[symbol] else None
        c_d62 = rows.get(d62_day, {}).get("close") if (d62_day is not None and d62_day not in halts[symbol]) else None
        scored = score_washout_history(
            d1_amt=d1_amt,
            amts_5=d1_amts_5,
            prior_20_amts=prior_20,
            vol_ratio_d1=vol_ratio_d1,
            cpos=cpos,
            c_d2=c_d2,
            c_d22=c_d22,
            c_d62=c_d62,
            micro_row=micro_map.get((symbol, prev_day)),
            close_qfq=close_d,
            ma5=ma5_d,
        )
        if scored is None:
            continue
        # 前瞻异动安全校验
        abnormal = abnormal_fn(symbol, meta, bars, vals)
        if abnormal and (
            abnormal.get("status") == "severe_triggered"
            or (abnormal.get("key_monitoring") or {}).get("active")
            or headroom_tight(abnormal, "chinext")
        ):
            continue
        plan = washout_plan(vals, prev.get("low"))
        if not plan:
            continue
        candidates.append(((-scored["purity"], scored["vol_ratio_d1"], scored["abs_dist_ma5"], symbol), {
            "symbol": symbol,
            "name": meta.get("name") or symbol,
            "regime": meta.get("regime"),
            "selected": True,
            "observation": {
                "track": "gem_washout",
                "board": "chinext",
                "regime": meta.get("regime"),
                "rule_version": VERSION,
                "values": vals,
                "eligibility": {"value": True, "inputs": {"研究范围": True, "正常交易": True, "资格允许观察": True, "当日正式价格": True}},
                "wave": {},
                "abnormal_move": abnormal,
                **({"financial_risk": fin} if fin else {}),
                "risks": [fin["risk_note"]] if (fin and fin.get("risk_note")) else [],
                "pool": {"id": "W", "reason_code": "gem_washout_confirmed", "reason": "创业板首板缩量回踩MA5", "no_open": False},
                "gem_washout": {
                    "rule_version": VERSION,
                    "purity_score": scored["purity"],
                    "d1_amount_ratio": round(scored["d1_ratio"], 6),
                    "vol_ratio_d1": round(scored["vol_ratio_d1"], 6),
                    "vol_ratio_cap": scored["vol_cap"],
                    "dist_ma5": round(scored["dist_ma5"], 6),
                    "micro_available": scored["micro_available"],
                },
                "next_day_plan": plan,
            },
        }))
    candidates.sort(key=lambda item: item[0])
    return [row for _, row in candidates[:MAX_QUOTA]]
