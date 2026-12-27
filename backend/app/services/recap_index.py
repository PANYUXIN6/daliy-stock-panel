"""第一步复盘与离线回看共用的收盘事实。交易日窗口在观察日截断，缺口不跨越。"""

from __future__ import annotations

import logging
import math
from datetime import date
from pathlib import Path
from statistics import mean

import polars as pl

from app.indicators.box_oscillation import compute_box_oscillation
from app.indicators.index_elliott_wave import index_elliott_wave
from app.parquet import scan_daily_parquet, scan_enriched_parquet
from app.polars_guard import guarded_collect
from app.services import regime_builder
from app.services.index_const import CORE_INDEX_NAMES
from app.tickflow.sector_review_reader import SectorReviewReader

logger = logging.getLogger(__name__)
PRIMARY = ("000001.SH", "399006.SZ")
OHLC = ("open", "high", "low", "close")
HALTED = ((pl.col("open") == 0) & (pl.col("high") == 0)) | (
    (pl.col("volume") == 0) & (pl.col("amount") == 0)
)


def ratio(value, base):
    if value is None or not base or not math.isfinite(value) or not math.isfinite(base):
        return None
    return round(value / base - 1, 6)


def daily_history(root: Path, days: list[str], *, indices: bool) -> dict:
    """取正式指数 K 或按股汇总的沪深成交额，两个交易所必须同时存在。"""
    table = "kline_index_daily" if indices else "kline_daily"
    start, end = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    files = SectorReviewReader(root).files(table, start, end)
    if not files:
        return {}
    try:
        frame = scan_daily_parquet(files, hive_partitioning=True).filter(
            pl.col("date").is_between(start, end)
        )
        if indices:
            frame = frame.filter(
                pl.col("symbol").is_in(list(CORE_INDEX_NAMES)) & pl.col("quote_ts").is_null()
            ).select("symbol", "date", *OHLC)
        else:
            frame = frame.filter(pl.col("symbol").str.slice(-3).is_in([".SH", ".SZ"])).select(
                "symbol", "date", "amount", "quote_ts", HALTED.fill_null(False).alias("halted")
            )
        frame = frame.unique(["symbol", "date"], keep="last", maintain_order=True)
        if indices:
            bars = guarded_collect(
                frame.filter(
                    pl.all_horizontal(pl.col(c).is_finite() & (pl.col(c) > 0) for c in OHLC)
                    & (pl.col("low") <= pl.min_horizontal("open", "close"))
                    & (pl.col("high") >= pl.max_horizontal("open", "close"))
                )
            )
            return {(r["symbol"], str(r["date"])): r for r in bars.iter_rows(named=True)}
        amounts = guarded_collect(
            frame.filter(~pl.col("halted"))
            .group_by("date")
            .agg(
                pl.col("amount").sum(),
                (
                    pl.col("quote_ts").is_null()
                    & pl.col("amount").is_finite()
                    & (pl.col("amount") >= 0)
                )
                .fill_null(False)
                .all()
                .alias("valid"),
                pl.col("symbol")
                .str.slice(-2)
                .filter(pl.col("amount") > 0)
                .n_unique()
                .alias("exchanges"),
            )
            .filter(pl.col("valid") & (pl.col("exchanges") == 2))
        )
        return {str(row["date"]): row["amount"] for row in amounts.iter_rows(named=True)}
    except (OSError, pl.exceptions.PolarsError):
        logger.warning("复盘读取 %s 失败", table, exc_info=True)
        return {}


def amount_facts(days: list[str], amounts: dict, bars: dict) -> dict:
    day = days[-1]
    today = amounts.get(day)
    prev = amounts.get(days[-2]) if len(days) > 1 else None
    means, percentiles = {}, {}
    for n in (5, 10, 20, 60, 120):
        window = [amounts.get(d) for d in days[-n:]]
        full = len(window) == n and None not in window
        if n != 120:
            means[str(n)] = round(mean(window), 2) if full else None
        if n >= 20:
            percentiles[str(n)] = round(sum(v <= today for v in window) / n, 6) if full else None
    ytd = [d for d in days if d[:4] == day[:4]]
    lowest = None
    if len(ytd) < len(days) and all(d in amounts for d in ytd):
        low_day = min(ytd, key=amounts.__getitem__)
        lowest = {"date": low_day, "amount": amounts[low_day]}
    streak = 0
    for d, p in zip(reversed(days[1:]), reversed(days[:-1]), strict=True):
        if d not in amounts or p not in amounts:
            streak = None
            break
        if amounts[d] >= amounts[p]:
            break
        streak += 1
    grouped = {"up": [], "down": []}
    pairs = list(zip(days[-20:], days[-21:-1], strict=True)) if len(days) >= 21 else []
    for d, p in pairs:
        if d not in amounts or ("000001.SH", d) not in bars or ("000001.SH", p) not in bars:
            grouped = {}
            break
        diff = bars["000001.SH", d]["close"] - bars["000001.SH", p]["close"]
        if diff:
            grouped["up" if diff > 0 else "down"].append(amounts[d])
    return {
        "scope": "沪深股票含ST，不含北交所，不含ETF",
        "today": today,
        "prev": prev,
        "delta": round(today - prev, 2) if today and prev else None,
        "delta_pct": ratio(today, prev),
        "mean": means,
        "percentile": percentiles,
        "ytd_low": lowest,
        "ytd_missing_days": sum(d not in amounts for d in ytd),
        "year_start_covered": len(ytd) < len(days),
        "shrinking_days": streak if prev and today else None,
        "mean_by_sh_direction_20d": {
            k: round(mean(v), 2) if v else None for k, v in grouped.items()
        },
        "last20": [[d, amounts.get(d)] for d in days[-20:]],
    }


def regime_rows(root: Path, days: list[str]) -> dict:
    history = regime_builder.load_regime_history(root)
    if history.is_empty() or "date" not in history.columns:
        return {}
    history = history.filter(pl.col("date").cast(pl.String).is_in(days))
    return {
        str(r["date"]): r for r in history.iter_rows(named=True) if r.get("is_complete_day") is True
    }


def breadth_row(row: dict) -> dict:
    result = {
        k: row.get(k)
        for k in (
            "up_count",
            "down_count",
            "change_valid_count",
            "median_pct",
            "above_ma20_pct",
            "above_ma60_pct",
            "limit_up",
            "limit_down",
            "nuclear_button_count",
            "prev_lu_big_loss_rate",
        )
    }
    for key in ("up_pct", "down_pct", "strong_down_pct", "strong_up_pct"):
        v = row.get(key)
        result[key] = round(v / 100, 6) if v is not None and math.isfinite(v) else None
    return {
        k: (round(v, 6) if isinstance(v, float) else v)
        if v is not None and math.isfinite(v)
        else None
        for k, v in result.items()
    }


def breadth_facts(days: list[str], regimes: dict) -> dict:
    current = regimes.get(days[-1], {})
    scope = ("method_version", "exclude_st")
    samples = {}
    for d in days[-21:]:
        row = regimes.get(d)
        if row and all(current.get(k) is not None and row.get(k) == current[k] for k in scope):
            samples[d] = breadth_row(row)
    prior = {}
    for n in (5, 20):
        rows = [samples.get(d, {}) for d in days[-n - 1 : -1]]
        prior[str(n)] = {}
        for k in ("down_pct", "strong_down_pct", "median_pct", "limit_down", "above_ma20_pct"):
            values = [r.get(k) for r in rows]
            prior[str(n)][k] = (
                round(mean(values), 6) if len(values) == n and None not in values else None
            )
    return {
        **{k: current.get(k) for k in scope},
        "prior_mean": prior,
        "last10": [{"date": d, "values": samples.get(d)} for d in days[-10:]],
    }


def nine(closes: list[float]) -> dict | None:
    """C[t] 与 C[t-4] 比较。第九根只触发一次，继续同向不重复发信号。"""
    if len(closes) < 13:
        return None
    deltas = [a - b for a, b in zip(closes[4:], closes[:-4], strict=True)]
    direction = "low" if deltas[-1] < 0 else "high" if deltas[-1] > 0 else "flat"
    count = 0
    for diff in reversed(deltas):
        if diff * deltas[-1] <= 0:
            break
        count += 1
    return {
        "direction": direction,
        "count": count,
        "trigger": direction if count == 9 and len(deltas) > 9 else None,
        "left_censored": count == len(deltas),
    }


def close_position(row):
    width = row["high"] - row["low"]
    return round((row["close"] - row["low"]) / width, 6) if width else None


def _structure(rows: list[dict], amounts: dict, regimes: dict) -> dict:
    frame = pl.DataFrame(rows)
    waves = index_elliott_wave(frame)
    pivots = [
        {"date": w["date"], "price": w["pivot"], "confirmed_at": w["confirmed_at"]}
        for w in waves
        if w["pivot"] is not None
    ]
    boxes = [box for box in compute_box_oscillation(frame) if box["confirmed_date"]]
    box = boxes[-1] if boxes else None
    out = {
        "pivots": pivots[-4:],
        "box": {k: box[k] for k in ("confirmed_date", "lower", "upper", "breakout")}
        if box
        else None,
        "pullback": None,
        "low_tests": [],
    }
    dates = [str(r["date"]) for r in rows]
    if len(pivots) < 2 or pivots[-1]["price"] <= pivots[-2]["price"]:
        return out
    start, top = pivots[-2:]
    i, j = dates.index(start["date"]), dates.index(top["date"])
    after = rows[j + 1 :]
    if not after:
        return out
    high = top["price"]
    size = high - start["price"]
    low = min(r["low"] for r in after)
    out["pullback"] = {
        "rise_days": j - i,
        "adjustment_days": len(after),
        "rise_points": round(size, 4),
        "midpoint": round(high - 0.5 * size, 4),
        "low": low,
        "retracement": round((high - low) / size, 6),
        "close_retracement": round((high - rows[-1]["close"]) / size, 6),
    }
    # 前低和今日分别列事实，是否属于二次探底由价格距离和两次反馈判断。
    if len(after) >= 2:
        previous = min(after[:-1], key=lambda r: r["low"])
        current = regimes.get(dates[-1], {})
        for row in (previous, rows[-1]):
            d = str(row["date"])
            obs = regimes.get(d, {})
            comparable = all(
                current.get(k) is not None and current[k] == obs.get(k)
                for k in ("method_version", "exclude_st")
            )
            out["low_tests"].append(
                {
                    "date": d,
                    "low": row["low"],
                    "close": row["close"],
                    "close_position": close_position(row),
                    "amount": amounts.get(d),
                    "breadth": breadth_row(obs) if comparable else None,
                }
            )
    return out


def index_facts(code: str, days: list[str], bars: dict, amounts: dict, regimes: dict) -> dict:
    rows = []
    for d in reversed(days[-250:]):
        if (code, d) not in bars:
            break
        rows.append(bars[code, d])
    rows.reverse()
    if not rows:
        return {"status": "missing"}
    closes = [r["close"] for r in rows]
    ma = {}
    slopes = {}
    below = {}
    for n in (5, 10, 20, 30, 55, 60):
        ma[str(n)] = round(mean(closes[-n:]), 4) if len(rows) >= n else None
        slopes[str(n)] = round((closes[-1] - closes[-1 - n]) / n, 4) if len(rows) > n else None
        if n in (5, 20):
            streak = 0
            for end in range(len(rows), n - 1, -1):
                if closes[end - 1] >= mean(closes[end - n : end]):
                    break
                streak += 1
            below[str(n)] = streak if len(rows) >= n else None
    levels = {}
    for n in (20, 60, 120):
        if len(rows) >= n:
            high = max(r["high"] for r in rows[-n:])
            low = min(r["low"] for r in rows[-n:])
            levels[str(n)] = {
                "high": high,
                "low": low,
                "from_high": ratio(closes[-1], high),
                "from_low": ratio(closes[-1], low),
            }
    daily = []
    for i in range(max(0, len(rows) - (20 if code in PRIMARY else 2)), len(rows)):
        row = rows[i]
        o, h, lo, c = (row[k] for k in OHLC)
        p = closes[i - 1] if i else None
        daily.append(
            [
                str(row["date"]),
                o,
                h,
                lo,
                c,
                ratio(c, p),
                close_position(row),
                round((h - lo) / p, 6) if p else None,
                round(h - max(o, c), 4),
                round(min(o, c) - lo, 4),
            ]
        )
    return {
        "name": CORE_INDEX_NAMES[code],
        "continuous_days": len(rows),
        "daily": daily,
        "ma": ma,
        "ma_delta_points": slopes,
        "below_ma_days": below,
        "levels": levels,
        "daily_nine": nine(closes),
        "recovery_of_prev_drop": round((closes[-1] - closes[-2]) / (closes[-3] - closes[-2]), 6)
        if len(rows) >= 3 and closes[-3] > closes[-2]
        else None,
        "structure": _structure(rows, amounts, regimes)
        if code in PRIMARY and len(rows) >= 15
        else None,
    }


def top_concepts(mainline: pl.DataFrame, days: list[str]) -> dict:
    """只用主线历史的当日排名，独立保留昨日标杆样本。"""
    top = {}
    if not {"date", "member", "rank"} <= set(mainline.columns):
        return top
    subset = mainline.filter(
        pl.col("date").cast(pl.String).is_in(days) & pl.col("rank").is_between(1, 5)
    )
    for row in subset.sort("rank").iter_rows(named=True):
        top.setdefault(str(row["date"]), {})[row["member"]] = {
            k: row.get(k) for k in ("rank", "limit_up_count", "ge2_count", "leader_symbol")
        }
    return top


def attack_facts(root, days, branches, prior_branches, members_by_day, top):
    """只用冻结成分；上日强势概念和标杆独立选取，避免按当日赢家回选。"""

    def summary(b):
        return {
            k: b.get(k)
            for k in ("name", "rank", "is_persistent", "mid_health", "rotation_degraded")
        }

    result = {
        "branches": [summary(b) for b in branches],
        "prior_branches": [summary(b) for b in prior_branches],
        "prior_leaders": None,
        "top5_by_day": {d: top.get(d) for d in days[-2:]},
        "capacity_scope": "前5日均成交额至少20亿元的股票，需连续5日有效",
        "capacity": None,
    }
    if len(days) < 2:
        return result
    dates = days[-6:]
    files = SectorReviewReader(root).files(
        "kline_daily_enriched", date.fromisoformat(dates[0]), date.fromisoformat(days[-1])
    )
    if not files:
        return result
    try:
        df = guarded_collect(
            scan_enriched_parquet(files, hive_partitioning=True)
            .filter(pl.col("date").cast(pl.String).is_in(dates) & pl.col("quote_ts").is_null())
            .select(
                "symbol",
                "date",
                "close",
                "amount",
                "consecutive_limit_ups",
                "consecutive_limit_downs",
                HALTED.fill_null(False).alias("halted"),
            )
            .unique(["symbol", "date"], keep="last", maintain_order=True)
            .filter(
                ~pl.col("halted")
                & (pl.col("close") > 0)
                & pl.col("close").is_finite()
                & pl.col("amount").is_finite()
                & (pl.col("amount") > 0)
            )
        )
    except (OSError, pl.exceptions.PolarsError):
        logger.warning("复盘分支反馈缺失", exc_info=True)
        return result
    today, prev = dates[-1], dates[-2]
    latest = df.filter(pl.col("date").cast(pl.String) == today)
    previous = df.filter(pl.col("date").cast(pl.String) == prev)
    paired = latest.join(previous.select("symbol", "close", "amount"), on="symbol", suffix="_prev")
    rows = {
        r["symbol"]: r
        for r in paired.with_columns(
            (pl.col("close") / pl.col("close_prev") - 1).alias("change")
        ).iter_rows(named=True)
    }

    def feedback(symbols):
        matched = [rows[s] for s in sorted(symbols) if s in rows]
        n = len(matched)
        if not n:
            return None
        return {
            "sample": len(symbols),
            "valid": n,
            "up_ratio": round(sum(x["change"] > 0 for x in matched) / n, 6),
            "mean_change": round(mean(x["change"] for x in matched), 6),
            "limit_up": sum((x["consecutive_limit_ups"] or 0) > 0 for x in matched)
            if all(x["consecutive_limit_ups"] is not None for x in matched)
            else None,
            "limit_down": sum((x["consecutive_limit_downs"] or 0) > 0 for x in matched)
            if all(x["consecutive_limit_downs"] is not None for x in matched)
            else None,
            "amount_delta_pct": ratio(
                sum(x["amount"] for x in matched), sum(x["amount_prev"] for x in matched)
            ),
        }

    for key, group, d in (("branches", branches, today), ("prior_branches", prior_branches, prev)):
        members = members_by_day.get(d, {})
        for dest, b in zip(result[key], group, strict=True):
            dest["today_feedback"] = feedback(
                members.get(b.get("id")) or members.get(b.get("name")) or set()
            )
    leaders = {r["leader_symbol"] for r in top.get(prev, {}).values() if r["leader_symbol"]}
    result["prior_leaders"] = feedback(leaders)
    if len(dates) >= 6:
        pool = (
            df.filter(pl.col("date").cast(pl.String).is_in(dates[-6:-1]))
            .group_by("symbol")
            .agg(pl.len(), pl.col("amount").mean())
            .filter((pl.col("len") == 5) & (pl.col("amount") >= 2e9))
        )
        result["capacity"] = feedback(set(pool["symbol"]))
    return result
