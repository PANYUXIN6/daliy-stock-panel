"""创业板首板洗盘轨（gem_washout）：轮动/分歧修复期非主线 300/301 首板次日缩量守 MA5 套利。"""
from __future__ import annotations

import re
from statistics import fmean, median

import polars as pl

from app.services.evening_report_rules import finite, ratio
from app.services.evening_report_tracks import headroom_tight

VERSION = "gem-washout-v1"
MAX_QUOTA = 3
_GEM_RE = re.compile(r"^30[01]\d{3}\.SZ$")


def _minutes_since_open(hhmm: str) -> int | None:
    try:
        hh, mm = (int(part) for part in hhmm[:5].split(":"))
    except (ValueError, TypeError):
        return None
    total = hh * 60 + mm
    if 9 * 60 + 30 <= total <= 11 * 60 + 30:
        return total - (9 * 60 + 30)
    if 13 * 60 <= total <= 15 * 60:
        return 120 + (total - 13 * 60)
    return None


def _micro_purity(micro_row: dict | None) -> tuple[bool, float]:
    """当 limit_up_micro 可用时按首封时间与炸板次数评分；缺失时退回中性分 0.50。"""
    if not micro_row:
        return True, 0.50
    first_seal = str(micro_row.get("first_seal_time") or "")
    open_cnt = micro_row.get("open_board_count")
    if not first_seal or first_seal > "14:00" or open_cnt is None or open_cnt > 2:
        return False, 0.0
    mins = _minutes_since_open(first_seal)
    if mins is None:
        return False, 0.0
    return True, round(max(0.0, (1.0 - mins / 240.0) - 0.15 * float(open_cnt)), 6)


def _washout_plan(v: dict, prev_low: float | None) -> dict | None:
    close, raw_close, ma5 = v.get("close"), v.get("raw_close"), v.get("ma5")
    factor = ratio(raw_close, close)
    if not (factor and finite(ma5, positive=True)):
        return None
    support = ma5 * factor
    floor = support * 0.93
    d1_low_raw = prev_low * factor if finite(prev_low, positive=True) else None
    stop = max(d1_low_raw, floor) if d1_low_raw is not None else floor
    basis = "7%兜底" if (d1_low_raw is None or d1_low_raw < floor) else "D-1首板最低价"
    return {
        "track": "W",
        "reference_prices": {"reference": support, "close": raw_close},
        "basis_close": raw_close,
        "support_price": support,
        "stop_price": stop,
        "stop_basis": basis,
        "floor_applied": basis == "7%兜底",
        "trigger": "回踩MA5附近企稳且未破止损",
    }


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

    frame = (
        inputs.prices.with_columns(pl.col("date").cast(pl.String))
        .filter(pl.col("symbol").is_in(list(meta_map)) & pl.col("date").is_in(calendar))
    )
    groups = {k[0]: g for k, g in frame.partition_by("symbol", as_dict=True).items()}
    candidates = []
    for symbol, meta in meta_map.items():
        fin = fin_map.get(symbol)
        if fin and fin.get("excluded") is True:
            continue
        if symbol in dump_set or day in halts[symbol] or prev_day in halts[symbol]:
            continue
        bars = groups.get(symbol)
        if bars is None or bars.is_empty():
            continue
        rows = {r["date"]: r for r in bars.iter_rows(named=True)}
        today, prev = rows.get(day, {}), rows.get(prev_day, {})
        if not (today.get("formal") is True and prev.get("formal") is True):
            continue
        # D-1 首板且非一字板
        if not (prev.get("signal_limit_up") is True and prev.get("consecutive_limit_ups") == 1):
            continue
        p_rh, p_rl = prev.get("raw_high"), prev.get("raw_low")
        if not (finite(p_rh, positive=True) and finite(p_rl, positive=True) and p_rh > p_rl):
            continue
        # D-1 量能放大比 d1_ratio = amount(D-1) / median(amount[D-21..D-2])，用于分段量能约束与无微观兜底
        d1_amt = prev.get("amount")
        d1_amts_5 = [
            rows[d]["amount"] for d in calendar[-6:-1]
            if d in rows and d not in halts[symbol] and rows[d].get("formal") is True and finite(rows[d].get("amount"), positive=True)
        ]
        d1_liq = max([a for a in (d1_amt, fmean(d1_amts_5) if d1_amts_5 else None) if finite(a, positive=True)], default=0.0)
        if d1_liq < 3e8:
            continue
        prior_20 = [
            rows[d]["amount"] for d in calendar[-22:-2]
            if d in rows and d not in halts[symbol] and rows[d].get("formal") is True and finite(rows[d].get("amount"), positive=True)
        ]
        d1_ratio = ratio(d1_amt, median(prior_20)) if len(prior_20) >= 10 else None
        if not finite(d1_ratio, positive=True):
            continue
        micro_row = micro_map.get((symbol, prev_day))
        micro_ok, purity = _micro_purity(micro_row)
        if not micro_ok:
            continue
        if micro_row is None and not (0.8 - 1e-12 <= d1_ratio <= 6.0 + 1e-12):
            continue
        # D 日未涨跌停、按 D-1 放量倍数分段校验次日量比与承接位置
        if today.get("signal_limit_up") is True or today.get("signal_limit_down") is True:
            continue
        vol_d, vol_prev = today.get("volume"), prev.get("volume")
        if not (finite(vol_d, positive=True) and finite(vol_prev, positive=True)):
            continue
        vol_ratio_d1 = vol_d / vol_prev
        if d1_ratio < 2.2:
            vol_cap, min_cpos = 1.60, 0.50
        elif d1_ratio <= 3.5:
            vol_cap, min_cpos = 1.15, 0.45
        else:
            vol_cap, min_cpos = 0.90, 0.45
        if vol_ratio_d1 > vol_cap + 1e-12:
            continue
        close_d, low_d, ma5_d = today.get("close"), today.get("low"), today.get("ma5")
        if not (finite(close_d, positive=True) and finite(low_d, positive=True) and finite(ma5_d, positive=True)):
            continue
        if close_d < ma5_d - 1e-12 or low_d < ma5_d * 0.985 - 1e-12:
            continue
        vals = stock_values_fn(rows, calendar, halts[symbol], meta)
        chg = vals.get("change_pct")
        cpos = vals.get("close_position")
        if not (finite(chg) and -0.075 - 1e-12 <= chg <= 0.035 + 1e-12):
            continue
        if not (finite(cpos) and cpos >= min_cpos - 1e-12):
            continue
        # 低位约束：截至 D-2 的 20 日累计涨幅 < 20%，且前 60 日累计涨幅 < 40%（避免高点接近度误杀平底+20%突破）
        c_d2 = rows.get(d2_day, {}).get("close") if d2_day not in halts[symbol] else None
        c_d22 = rows.get(d22_day, {}).get("close") if d22_day not in halts[symbol] else None
        if not (finite(c_d2, positive=True) and finite(c_d22, positive=True) and (c_d2 / c_d22 - 1.0) < 0.20):
            continue
        if len(calendar) >= 63:
            d62_day = calendar[-63]
            c_d62 = rows.get(d62_day, {}).get("close") if d62_day not in halts[symbol] else None
            if finite(c_d62, positive=True) and (c_d2 / c_d62 - 1.0) >= 0.40:
                continue
        # 前瞻异动安全校验
        abnormal = abnormal_fn(symbol, meta, bars, vals)
        if abnormal and (
            abnormal.get("status") == "severe_triggered"
            or (abnormal.get("key_monitoring") or {}).get("active")
            or headroom_tight(abnormal, "chinext")
        ):
            continue
        plan = _washout_plan(vals, prev.get("low"))
        if not plan:
            continue
        dist_ma5 = abs(close_d / ma5_d - 1.0)
        candidates.append(((-purity, vol_ratio_d1, dist_ma5, symbol), {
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
                    "purity_score": purity,
                    "d1_amount_ratio": round(d1_ratio, 6),
                    "vol_ratio_d1": round(vol_ratio_d1, 6),
                    "vol_ratio_cap": vol_cap,
                    "dist_ma5": round(close_d / ma5_d - 1.0, 6),
                    "micro_available": micro_row is not None,
                },
                "next_day_plan": plan,
            },
        }))
    candidates.sort(key=lambda item: item[0])
    return [row for _, row in candidates[:MAX_QUOTA]]
