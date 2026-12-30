"""无主线期趋势慢爬轨（slow_climb）：20日对数线性回归斜率/R² 通道 + T0/T1/T2 分级。"""
from __future__ import annotations

import math

import polars as pl

from app.services.evening_report_rules import dip_stop_price, ensure_str_date, finite, ratio
from app.services.evening_report_tracks import headroom_tight

VERSION = "slow-climb-v2"
MAX_QUOTA = 5
MIN_AMOUNT_5D = 2.5e8
MIN_AMOUNT_20D = 3.0e8
SLOPE_MIN = 0.004
SLOPE_MAX = 0.018
R2_MIN = 0.82
MAX_DRAWDOWN_20D = 0.08
MIN_DAILY_RET_10D = -0.05
MAX_DAILY_RET_20D = 0.12

GRADE_REASONS = {
    "T0": "慢爬通道贴线缩量低吸",
    "T1": "慢爬通道行进观察",
    "T2": "慢爬通道上沿预警",
}


def _slow_climb_plan(v: dict) -> dict | None:
    close, raw_close, ma10 = v.get("close"), v.get("raw_close"), v.get("ma10")
    factor = ratio(raw_close, close)
    if not (factor and finite(ma10, positive=True)):
        return None
    support = ma10 * factor
    ma20 = v.get("ma20")
    bull = v.get("bull_bear_line")
    candidates = {
        "MA20": ma20 * factor if finite(ma20, positive=True) else None,
        "多空线下方3%": bull * 0.97 * factor if finite(bull, positive=True) else None,
    }
    stop_price, stop_basis, floor_applied = dip_stop_price(
        support, candidates, floor_ratio=0.95, floor_label="5%兜底",
    )
    return {
        "track": "S",
        "reference_prices": {"reference": support, "close": raw_close},
        "basis_close": raw_close,
        "support_price": support,
        "stop_price": stop_price,
        "stop_basis": stop_basis,
        "floor_applied": floor_applied,
        "trigger": "回踩MA10附近企稳且未破止损",
    }


def _classify_grade(
    r2: float,
    dist_ma10: float | None,
    dist_bull: float | None,
    vol_ratio_5d: float | None,
    prev_vol_ratio_5d: float | None,
    change_pct: float | None,
) -> str:
    surge = (
        finite(vol_ratio_5d) and vol_ratio_5d >= 1.5
        and finite(prev_vol_ratio_5d) and prev_vol_ratio_5d >= 1.5
        and finite(change_pct) and change_pct >= 0.04
    )
    if (finite(dist_ma10) and dist_ma10 > 0.06) or surge:
        return "T2"
    near_ma10 = finite(dist_ma10) and -0.015 <= dist_ma10 <= 0.025
    near_bull = finite(dist_bull) and -0.015 <= dist_bull <= 0.025
    if r2 >= 0.85 and (near_ma10 or near_bull) and finite(vol_ratio_5d) and vol_ratio_5d < 1.0:
        return "T0"
    return "T1"


def select_slow_climb(
    inputs,
    calendar: list[str],
    halts: dict[str, set[str]],
    route: dict,
    *,
    excluded_symbols: set[str],
    contrarian_by_sector: dict[str, float],
    stock_values_fn,
    abnormal_fn,
    financial_risks: dict[str, dict] | None = None,
) -> list[dict]:
    """向量化对数线性回归筛选趋势慢爬通道标的（T0/T1/T2，最多 5 只）。"""
    allowed_grades = list((route.get("open_tracks") or {}).get("slow_climb") or [])
    if not allowed_grades or route.get("pre_ok") is False or len(calendar) < 21:
        return []
    fin_map = financial_risks or {}
    day = calendar[-1]
    win20 = calendar[-20:]
    win10 = set(calendar[-10:])
    win5 = set(calendar[-5:])
    d10_ago = calendar[-11]

    meta_map = {
        r["symbol"]: r
        for r in inputs.metadata.iter_rows(named=True)
        if r.get("in_scope") is True
        and r.get("board") in ("main", "chinext")
        and r["symbol"] not in excluded_symbols
        and not r.get("qualification_pause")
        and day not in halts[r["symbol"]]
    }
    if not meta_map:
        return []

    halt_pairs = [(s, d) for s in meta_map for d in halts.get(s, ()) if d in win20]
    win21 = calendar[-21:]
    base = (
        ensure_str_date(inputs.prices)
        .filter(
            pl.col("symbol").is_in(list(meta_map))
            & pl.col("date").is_in(win21)
            & pl.col("formal").eq(True)
            & pl.col("close").is_finite()
            & (pl.col("close") > 0)
        )
    )
    if halt_pairs:
        h_df = pl.DataFrame(halt_pairs, schema={"symbol": pl.String, "date": pl.String}, orient="row")
        base = base.join(h_df, on=["symbol", "date"], how="anti")
    if base.is_empty():
        return []

    base = base.sort(["symbol", "date"]).with_columns(
        (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("_daily_ret")
    )
    w20 = base.filter(pl.col("date").is_in(win20)).with_columns(
        pl.int_range(pl.len()).over("symbol").cast(pl.Float64).alias("_t"),
        pl.col("close").log().alias("_y"),
        (1.0 - pl.col("close") / pl.col("close").cum_max().over("symbol")).alias("_dd"),
    )
    stats = (
        w20.group_by("symbol")
        .agg(
            pl.len().alias("_n"),
            pl.col("date").last().alias("_last_day"),
            pl.col("_t").mean().alias("_t_mean"),
            pl.col("_y").mean().alias("_y_mean"),
            ((pl.col("_t") - pl.col("_t").mean()) ** 2).sum().alias("_sxx"),
            ((pl.col("_t") - pl.col("_t").mean()) * (pl.col("_y") - pl.col("_y").mean())).sum().alias("_sxy"),
            ((pl.col("_y") - pl.col("_y").mean()) ** 2).sum().alias("_syy"),
            pl.col("_dd").max().alias("max_drawdown_20d"),
            pl.col("_daily_ret").filter(pl.col("date").is_in(win10)).min().alias("min_ret_10d"),
            pl.col("_daily_ret").max().alias("max_ret_20d"),
            pl.col("amount").filter(pl.col("date").is_in(win5)).mean().alias("amount_mean_5d"),
            pl.col("amount").mean().alias("amount_mean_20d"),
            pl.col("ma5").filter(pl.col("date") == day).first().alias("ma5_d"),
            pl.col("ma10").filter(pl.col("date") == day).first().alias("ma10_d"),
            pl.col("ma20").filter(pl.col("date") == day).first().alias("ma20_d"),
            pl.col("ma20").filter(pl.col("date") == d10_ago).first().alias("ma20_d10"),
        )
        .filter(
            (pl.col("_n") >= 18)
            & (pl.col("_last_day") == day)
            & (pl.col("_sxx") > 0)
            & (pl.col("_syy") > 0)
            & (pl.col("amount_mean_5d") >= MIN_AMOUNT_5D)
            & (pl.col("amount_mean_20d") >= MIN_AMOUNT_20D)
            & (pl.col("max_drawdown_20d") <= MAX_DRAWDOWN_20D + 1e-12)
            & (pl.col("min_ret_10d") > MIN_DAILY_RET_10D)
            & pl.col("max_ret_20d").is_finite()
            & (pl.col("max_ret_20d") < MAX_DAILY_RET_20D - 1e-12)
            & pl.col("ma5_d").is_finite()
            & pl.col("ma10_d").is_finite()
            & pl.col("ma20_d").is_finite()
            & pl.col("ma20_d10").is_finite()
            & (pl.col("ma5_d") > pl.col("ma10_d"))
            & (pl.col("ma10_d") > pl.col("ma20_d"))
            & (pl.col("ma20_d") > pl.col("ma20_d10"))
        )
        .with_columns(
            (pl.col("_sxy") / pl.col("_sxx")).alias("slope"),
            ((pl.col("_sxy") ** 2) / (pl.col("_sxx") * pl.col("_syy"))).alias("r2"),
        )
        .filter(
            (pl.col("slope") >= SLOPE_MIN - 1e-12)
            & (pl.col("slope") <= SLOPE_MAX + 1e-12)
            & (pl.col("r2") >= R2_MIN - 1e-12)
        )
    )
    if stats.is_empty():
        return []

    cand_syms = stats["symbol"].to_list()
    full_frame = (
        ensure_str_date(inputs.prices)
        .filter(pl.col("symbol").is_in(cand_syms) & pl.col("date").is_in(calendar))
    )
    groups = {k[0]: g for k, g in full_frame.partition_by("symbol", as_dict=True).items()}
    concept_map: dict[str, list[str]] = {}
    if not inputs.memberships.is_empty():
        for sym, sec in inputs.memberships.filter(
            (pl.col("source") == "concept") & pl.col("symbol").is_in(cand_syms)
        ).select("symbol", "sector_id").iter_rows():
            concept_map.setdefault(sym, []).append(sec)

    candidates = []
    for stat in stats.to_dicts():
        symbol = stat["symbol"]
        fin = fin_map.get(symbol)
        if fin and fin.get("excluded") is True:
            continue
        meta = meta_map[symbol]
        bars = groups.get(symbol)
        if bars is None or bars.is_empty():
            continue
        rows = {r["date"]: r for r in bars.iter_rows(named=True)}
        vals = stock_values_fn(rows, calendar, halts[symbol], meta)
        abnormal = abnormal_fn(symbol, meta, bars, vals)
        if abnormal and (
            abnormal.get("status") == "severe_triggered"
            or (abnormal.get("key_monitoring") or {}).get("active")
            or headroom_tight(abnormal, meta.get("board"))
        ):
            continue
        # 昨日量比用于 T2 连续两日放量判据
        prev_vols = [
            rows[d]["volume"] for d in calendar[-7:-2]
            if d in rows and d not in halts[symbol] and rows[d].get("formal") is True and finite(rows[d].get("volume"), positive=True)
        ]
        d1_vol = rows.get(calendar[-2], {}).get("volume") if calendar[-2] not in halts[symbol] else None
        prev_vol_ratio = (d1_vol / (sum(prev_vols) / len(prev_vols))) if (finite(d1_vol, positive=True) and len(prev_vols) >= 3) else None
        r2 = float(stat["r2"])
        slope = float(stat["slope"])
        mdd = float(stat["max_drawdown_20d"])
        if not (math.isfinite(r2) and math.isfinite(slope)):
            continue
        grade = _classify_grade(
            r2, vals.get("distance_ma10"), vals.get("distance_bull_bear"),
            vals.get("volume_ratio_5d"), prev_vol_ratio, vals.get("change_pct"),
        )
        if grade not in allowed_grades:
            continue
        plan = _slow_climb_plan(vals) if grade == "T0" else None
        if grade == "T0" and not plan:
            continue
        contrarians = [contrarian_by_sector[s] for s in concept_map.get(symbol, ()) if s in contrarian_by_sector]
        max_contrarian = max(contrarians) if contrarians else None
        rank_score = r2 * (1.0 + 0.2 * max_contrarian) if max_contrarian is not None else r2
        obs = {
            "track": "slow_climb",
            "board": meta.get("board"),
            "regime": meta.get("regime"),
            "rule_version": VERSION,
            "values": vals,
            "eligibility": {"value": True, "inputs": {"研究范围": True, "正常交易": True, "资格允许观察": True, "当日正式价格": True}},
            "wave": {},
            "abnormal_move": abnormal,
            **({"financial_risk": fin} if fin else {}),
            "risks": (["通道上沿防均值回归"] if grade == "T2" else []) + ([fin["risk_note"]] if (fin and fin.get("risk_note")) else []),
            "pool": {"id": "S", "reason_code": f"slow_climb_{grade.lower()}", "reason": GRADE_REASONS[grade], "no_open": False},
            "slow_climb": {
                "rule_version": VERSION,
                "grade": grade,
                "slope": round(slope, 6),
                "r2": round(r2, 6),
                "max_drawdown_20d": round(mdd, 6),
                "contrarian_bonus": round(max_contrarian, 6) if max_contrarian is not None else None,
                "rank_score": round(rank_score, 6),
            },
        }
        if plan:
            obs["next_day_plan"] = plan
        candidates.append(((-rank_score, mdd, -slope, symbol), {
            "symbol": symbol,
            "name": meta.get("name") or symbol,
            "regime": meta.get("regime"),
            "selected": True,
            "observation": obs,
        }))
    candidates.sort(key=lambda item: item[0])
    return [row for _, row in candidates[:MAX_QUOTA]]
