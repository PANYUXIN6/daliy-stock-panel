"""指数收盘后只读分钟汇总。先核全交易时刻，再按午休分开切成四根小时线。"""

from __future__ import annotations

import logging
import math
from datetime import date
from pathlib import Path

import polars as pl

from app.polars_guard import guarded_collect
from app.services.index_const import CORE_INDEX_SYMBOLS
from app.services.recap_index import daily_history, nine, ratio
from app.tickflow.sector_review_reader import SectorReviewReader

logger = logging.getLogger(__name__)
# 结束标签可带 09:30 开盘集合竞价。起点标签没有 11:30 和 15:00。
_END = (*range(571, 691), *range(781, 901))
_START = (*range(570, 690), *range(780, 900))
CLOSE_TOLERANCE = 0.01 + 1e-9
GAP_INCOMPLETE_MINUTES = "分钟不完整"
GAP_MISSING_DAILY = "缺正式日线"
GAP_CLOSE_MISMATCH = "日线与分钟收盘不符"
GAP_INVALID_OHLCV = "分钟OHLCV字段缺失或无效"
REQUIRED_MINUTE_OHLCV_COLS = ("open", "high", "low", "close", "volume")


def session(rows: list[tuple]) -> dict | None:
    if not rows:
        return None
    if any(
        t is None
        or t.tzinfo is not None
        or t.second
        or t.microsecond
        or c is None
        or isinstance(c, bool)
        or not math.isfinite(c)
        or c <= 0
        for t, c, _ in rows
    ):
        return None
    if len({t.date() for t, _, _ in rows}) != 1:
        return None
    times = tuple(t.hour * 60 + t.minute for t, _, _ in rows)
    if times not in (_END, (570, *_END), _START):
        return None
    cut = len(rows) - 120

    def total(part):
        if all(
            a is not None and not isinstance(a, bool) and math.isfinite(a) and a >= 0
            for _, _, a in part
        ):
            return round(sum(a for _, _, a in part), 2) or None
        return None

    return {
        "closes": [rows[i - 1][1] for i in (cut - 60, cut, cut + 60, cut + 120)],
        "am": total(rows[:cut]),
        "pm": total(rows[cut:]),
    }


def verify_session_against_daily(
    sess: dict | None,
    daily_bar: dict | None,
) -> tuple[dict | None, str | None]:
    """按单一权威口径对照单日分钟 session 与正式指数日线收盘。"""
    daily_close = daily_bar.get("close") if isinstance(daily_bar, dict) else None
    if (
        daily_close is None
        or isinstance(daily_close, bool)
        or not math.isfinite(daily_close)
        or daily_close <= 0
    ):
        return None, GAP_MISSING_DAILY
    if sess is None:
        return None, GAP_INCOMPLETE_MINUTES
    if abs(sess["closes"][-1] - daily_close) > CLOSE_TOLERANCE:
        return None, GAP_CLOSE_MISMATCH
    return sess, None


def _valid_num(value, *, positive: bool) -> bool:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if not math.isfinite(value):
        return False
    return value > 0 if positive else value >= 0


def verify_minute_day_frame(
    df: pl.DataFrame,
    symbol: str,
    day: str,
    daily_bar: dict | None,
    *,
    require_ohlcv: bool = True,
) -> tuple[dict | None, str | None]:
    """对内存中的单个 (symbol, day) 分钟帧执行与磁盘核验一致的单日验收。

    写前验收默认启用 require_ohlcv=True：除 240/241 北京墙钟时刻与日线收盘对齐外，
    同时校验必填 OHLCV（open/high/low/close 为正有限数，volume >= 0 有限数；
    amount 可缺省或为空，非空时须 >= 0 有限数），防止缺列或空 volume 覆盖旧分区。
    """
    _, daily_reason = verify_session_against_daily(None, daily_bar)
    if daily_reason == GAP_MISSING_DAILY:
        return None, GAP_MISSING_DAILY
    if (
        df.is_empty()
        or not {"symbol", "datetime"}.issubset(df.columns)
        or not isinstance(df.schema.get("datetime"), pl.Datetime)
    ):
        return None, GAP_INCOMPLETE_MINUTES
    if "close" not in df.columns:
        return None, GAP_INVALID_OHLCV if require_ohlcv else GAP_INCOMPLETE_MINUTES
    target = date.fromisoformat(day)
    has_amount = "amount" in df.columns
    select_cols = ["datetime", "close"]
    if has_amount:
        select_cols.append("amount")
    if require_ohlcv:
        for col in ("open", "high", "low", "volume"):
            if col in df.columns:
                select_cols.append(col)
    sub = (
        df.filter(
            (pl.col("symbol") == symbol)
            & pl.col("datetime").is_not_null()
            & (pl.col("datetime").dt.date() == target)
        )
        .select(select_cols)
        .sort("datetime")
    )
    if sub.is_empty():
        return None, GAP_INCOMPLETE_MINUTES
    rows = [
        (r["datetime"], r["close"], r.get("amount") if has_amount else None)
        for r in sub.iter_rows(named=True)
    ]
    sess, reason = verify_session_against_daily(session(rows), daily_bar)
    if sess is None or reason is not None:
        return None, reason
    if require_ohlcv:
        if not set(REQUIRED_MINUTE_OHLCV_COLS).issubset(df.columns):
            return None, GAP_INVALID_OHLCV
        for row in sub.iter_rows(named=True):
            if not (
                _valid_num(row["open"], positive=True)
                and _valid_num(row["high"], positive=True)
                and _valid_num(row["low"], positive=True)
                and _valid_num(row["close"], positive=True)
                and _valid_num(row["volume"], positive=False)
            ):
                return None, GAP_INVALID_OHLCV
            if has_amount and row["amount"] is not None and not _valid_num(row["amount"], positive=False):
                return None, GAP_INVALID_OHLCV
    return sess, None


def minute_history(root: Path, days: list[str]) -> dict:
    if not days:
        return {}
    files = SectorReviewReader(root).files(
        "kline_index_minute", date.fromisoformat(min(days)), date.fromisoformat(max(days))
    )
    if not files:
        return {}
    grouped: dict[tuple[str, str], list[tuple]] = {}
    for path in files:
        try:
            lf = pl.scan_parquet(path, hive_partitioning=False)
            schema = lf.collect_schema()
            names = schema.names()
            if not {"symbol", "datetime", "close"}.issubset(names):
                continue
            if not isinstance(schema["datetime"], pl.Datetime):
                continue
            amount_expr = (
                pl.col("amount").cast(pl.Float64, strict=False).alias("amount")
                if "amount" in names
                else pl.lit(None, dtype=pl.Float64).alias("amount")
            )
            part = guarded_collect(
                lf.filter(
                    pl.col("symbol").cast(pl.String).is_in(CORE_INDEX_SYMBOLS)
                    & pl.col("datetime").is_not_null()
                    & pl.col("datetime").dt.date().cast(pl.String).is_in(days)
                ).select(
                    pl.col("symbol").cast(pl.String).alias("symbol"),
                    pl.col("datetime"),
                    pl.col("close").cast(pl.Float64, strict=False).alias("close"),
                    amount_expr,
                )
            )
        except (OSError, pl.exceptions.PolarsError):
            logger.warning("指数分钟分区不可用: %s", path, exc_info=True)
            continue
        for code, t, close, amount in part.iter_rows():
            grouped.setdefault((code, str(t.date())), []).append((t, close, amount))
    out: dict[tuple[str, str], dict] = {}
    for key, rows in grouped.items():
        if any(t is None or t.tzinfo is not None for t, _, _ in rows):
            continue
        rows.sort(key=lambda r: r[0])
        value = session(rows)
        if value is not None:
            out[key] = value
    return out


def inspect_sessions(
    days: list[str],
    history: dict,
    bars: dict,
    *,
    symbols: tuple[str, ...] = CORE_INDEX_SYMBOLS,
) -> tuple[dict[tuple[str, str], dict], dict[str, dict[str, str]]]:
    """核对一组 (symbol, day) 分钟 session 与正式日线，返回 (valid, gaps_by_symbol)。"""
    valid: dict[tuple[str, str], dict] = {}
    gaps_by_symbol: dict[str, dict[str, str]] = {}
    for code in symbols:
        gaps: dict[str, str] = {}
        for d in days:
            key = (code, d)
            checked, reason = verify_session_against_daily(history.get(key), bars.get(key))
            if checked is not None and reason is None:
                valid[key] = checked
            else:
                gaps[d] = reason or GAP_INCOMPLETE_MINUTES
        gaps_by_symbol[code] = gaps
    return valid, gaps_by_symbol


def inspect_core_index_minutes(
    data_dir: Path,
    days: list[str],
    bars: dict | None = None,
    *,
    symbols: tuple[str, ...] = CORE_INDEX_SYMBOLS,
) -> dict:
    """共享只读核验入口：按单一权威口径核验核心指数分钟与正式日线。"""
    window = sorted(set(days))
    if not window:
        return {
            "days": [],
            "symbols": list(symbols),
            "bars": {},
            "history": {},
            "valid": {},
            "gaps": {code: {} for code in symbols},
            "missing_pairs": [],
        }
    formal_bars = daily_history(data_dir, window, indices=True) if bars is None else bars
    history = minute_history(data_dir, window)
    valid, gaps_by_symbol = inspect_sessions(window, history, formal_bars, symbols=symbols)
    missing_pairs = [
        {"symbol": code, "date": d, "reason": gaps_by_symbol[code][d]}
        for d in window
        for code in symbols
        if d in gaps_by_symbol[code]
    ]
    return {
        "days": window,
        "symbols": list(symbols),
        "bars": formal_bars,
        "history": history,
        "valid": valid,
        "gaps": gaps_by_symbol,
        "missing_pairs": missing_pairs,
    }


def minute_facts(days: list[str], history: dict, bars: dict) -> dict:
    """日线和小时线收盘须可对照，防止错误标签或跨源错位形成假信号。"""
    window = days[-6:]
    valid, gaps_by_symbol = inspect_sessions(window, history, bars)
    result = {}
    for code in CORE_INDEX_SYMBOLS:
        gaps = gaps_by_symbol[code]
        values = []
        for d in reversed(window):
            if (code, d) not in valid:
                break
            values.append(valid[code, d])
        closes = [c for v in reversed(values) for c in v["closes"]]
        signals = []
        if len(values) >= 5:
            for i, t in enumerate(("10:30", "11:30", "14:00", "15:00")):
                state = nine(closes[: len(closes) - 3 + i])
                if state["trigger"]:
                    signals.append([t, state["trigger"]])
        result[code] = {
            "gaps": gaps,
            "continuous_sessions": len(values),
            "hourly_nine": nine(closes),
            "triggers": signals if len(values) >= 5 else None,
            "closes": values[0]["closes"] if values else None,
        }
    # 与日线股票汇总分开标注，半日环比只比较同一对指数。
    totals = {}
    for d in days[-2:]:
        totals[d] = {}
        for slot in ("am", "pm"):
            pair = [valid.get((code, d), {}).get(slot) for code in ("000001.SH", "399001.SZ")]
            totals[d][slot] = round(sum(pair), 2) if None not in pair else None
    changes = (
        {slot: ratio(totals[days[-1]][slot], totals[days[-2]][slot]) for slot in ("am", "pm")}
        if len(days) >= 2
        else {}
    )
    return {
        "hour_ends": ["10:30", "11:30", "14:00", "15:00"],
        "indices": result,
        "amount_scope": "上证与深成指数分钟成交额之和，仅比较同段",
        "amount_by_session": totals,
        "change_pct": changes,
    }
