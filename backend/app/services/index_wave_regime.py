"""正式指数日线和仅用于事后归因的人工区间。"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections import OrderedDict
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.indicators.index_elliott_wave import index_elliott_wave
from app.market_time import cn_now
from app.parquet import scan_daily_parquet
from app.polars_guard import guarded_collect
from app.services.trading_day import calendar_status
from app.tickflow.sector_review_reader import SectorReviewReader

BENCHMARKS = ("000001.SH", "399006.SZ")

_TIMELINE_LOCK = threading.Lock()
_TIMELINE_GENERATION = 0
_TIMELINE_CACHE: OrderedDict[tuple, dict[str, list[dict]]] = OrderedDict()
_TIMELINE_CACHE_MAX = 4


def invalidate_index_wave_cache() -> None:
    """Explicitly clear cached official index wave timelines."""
    global _TIMELINE_GENERATION
    with _TIMELINE_LOCK:
        _TIMELINE_GENERATION += 1
        _TIMELINE_CACHE.clear()


def closed_through() -> date:
    now = cn_now()
    return now.date() - timedelta(days=now.hour < 15)


def _path(root):
    path = Path(root).resolve() / "evening_report" / "index_wave_adjustments.sqlite3"
    if path.resolve() != path:
        raise ValueError("指数微调文件路径不能经过符号链接")
    return path


class EmptyWaveIntervalError(ValueError):
    """目标区间内没有可显示人工归因的正式指数日线。"""


def save_adjustment(root, symbol, start, end, regime, wave, pattern, *, previous_range=None):
    if regime is not None and not any(start <= bar["date"] <= end for bar in _official_timeline(root)[symbol]):
        raise EmptyWaveIntervalError("所选区间缺少该指数的正式日 K，请调整起止日")
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS adjustments(symbol,start,end,regime,wave,pattern, PRIMARY KEY(symbol,start,end))"
        )
        db.execute("BEGIN IMMEDIATE")
        moving = previous_range is not None and previous_range != (start, end)
        overlap_sql = "SELECT 1 FROM adjustments WHERE symbol=? AND start<=? AND end>=?"
        params = (symbol, end, start)
        if moving:
            if regime is None:
                raise ValueError("撤销微调须使用原区间")
            old = db.execute("DELETE FROM adjustments WHERE symbol=? AND start=? AND end=?", (symbol, *previous_range))
            if not old.rowcount:
                raise ValueError("原微调区间已变更，请刷新")
        else:
            overlap_sql += " AND (start!=? OR end!=?)"
            params += (start, end)
        if db.execute(overlap_sql, params).fetchone():
            raise ValueError("微调区间与已有区间重叠")
        if regime is None:
            deleted = db.execute(
                "DELETE FROM adjustments WHERE symbol=? AND start=? AND end=?", (symbol, start, end)
            )
            if not deleted.rowcount:
                raise ValueError("该区间没有可撤销的微调")
        else:
            db.execute(
                "INSERT OR REPLACE INTO adjustments VALUES(?,?,?,?,?,?)",
                (symbol, start, end, regime, wave, pattern),
            )


def _compute_timeline(paths: list[Path], days: tuple[str, ...]) -> dict[str, list[dict]]:
    source = scan_daily_parquet(paths, hive_partitioning=True)
    result = {symbol: [] for symbol in BENCHMARKS}
    quotes = source.filter(
        pl.col("quote_ts").is_null()
        & pl.col("symbol").is_in(BENCHMARKS)
        & pl.all_horizontal(
            pl.col(c).is_finite() & (pl.col(c) > 0) for c in ("open", "high", "low", "close")
        )
        & (pl.col("low") <= pl.min_horizontal("open", "close"))
        & (pl.col("high") >= pl.max_horizontal("open", "close"))
    )
    frame = guarded_collect(quotes.select("symbol", "date", "open", "high", "low", "close"))
    positions = {day: i for i, day in enumerate(days)}
    for symbol in BENCHMARKS:
        bars = (
            frame.filter(pl.col("symbol") == symbol)
            .unique("date", keep="last", maintain_order=True)
            .sort("date")
        )
        bars = bars.with_columns(
            pl.col("date")
            .cast(pl.String)
            .replace_strict(positions, default=None, return_dtype=pl.Int64)
            .alias("pos")
        ).drop_nulls("pos")
        for segment in bars.with_columns(
            (pl.col("pos") - pl.int_range(pl.len())).alias("segment")
        ).partition_by("segment"):
            begin = str(segment["date"][0])
            result[symbol].extend({**row, "segment": begin} for row in index_elliott_wave(segment))
    return result


def _lightweight_index_sig(root: Path, first_day: str, last_day: str) -> tuple | None:
    """Lightweight dir mtime + partition count + latest partition check (< 1 ms, no 710-file stat)."""
    idx_dir = root / "kline_index_daily"
    try:
        dir_mtime_ns = os.stat(idx_dir).st_mtime_ns
    except OSError:
        return None

    count = 0
    earliest: str | None = None
    latest: str | None = None
    latest_path: str | None = None
    try:
        with os.scandir(idx_dir) as entries:
            for entry in entries:
                name = entry.name
                if not (entry.is_dir() and name.startswith("date=")):
                    continue
                ds = name[5:]
                if len(ds) != 10 or ds < first_day or ds > last_day:
                    continue
                try:
                    date.fromisoformat(ds)
                except ValueError:
                    continue
                count += 1
                if earliest is None or ds < earliest:
                    earliest = ds
                if latest is None or ds > latest:
                    latest = ds
                    latest_path = entry.path
    except OSError:
        return None

    if count == 0 or latest_path is None:
        return (dir_mtime_ns, 0, None, None, ())

    try:
        part_mtime_ns = os.stat(latest_path).st_mtime_ns
        latest_files: list[tuple[str, int, int]] = []
        with os.scandir(latest_path) as it:
            for f in it:
                if f.is_file() and f.name.endswith(".parquet"):
                    st = f.stat()
                    latest_files.append((f.name, st.st_mtime_ns, st.st_size))
        latest_files.sort()
    except OSError:
        return None

    return (dir_mtime_ns, count, earliest, latest, part_mtime_ns, tuple(latest_files))


def _official_timeline(root):
    resolved_root = Path(root).resolve()
    through = closed_through().isoformat()
    days = tuple(d for d in calendar_status(root).get("days", []) if d <= through)
    result = {symbol: [] for symbol in BENCHMARKS}
    if not days:
        return result

    light_sig = _lightweight_index_sig(resolved_root, days[0], days[-1])
    if light_sig is None or light_sig[1] == 0:
        return result

    cache_key = (str(resolved_root), days, light_sig)
    with _TIMELINE_LOCK:
        gen = _TIMELINE_GENERATION
        cached = _TIMELINE_CACHE.get(cache_key)
        if cached is not None:
            _TIMELINE_CACHE.move_to_end(cache_key)
            return cached

    paths = SectorReviewReader(resolved_root).files(
        "kline_index_daily", date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    )
    if not paths:
        return result
    computed = _compute_timeline(paths, days)
    with _TIMELINE_LOCK:
        if gen == _TIMELINE_GENERATION:
            _TIMELINE_CACHE[cache_key] = computed
            _TIMELINE_CACHE.move_to_end(cache_key)
            while len(_TIMELINE_CACHE) > _TIMELINE_CACHE_MAX:
                _TIMELINE_CACHE.popitem(last=False)
    return computed


def index_history(root, start: str, end: str) -> dict:
    timeline = _official_timeline(root)
    result = {}
    path = _path(root)
    overrides = []
    if path.is_file():
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            overrides = db.execute(
                "SELECT symbol,start,end,regime,wave,pattern FROM adjustments WHERE start<=? AND end>=?",
                (end, start),
            ).fetchall()
    for symbol, bars in timeline.items():
        result[symbol] = [row.copy() for row in bars if start <= row["date"] <= end]
        for row in result[symbol]:
            for code, a, b, regime, wave, pattern in overrides:
                if symbol == code and a <= row["date"] <= b:
                    row["retrospective"] = {
                        "regime": regime,
                        "wave": wave,
                        "pattern": pattern,
                        "manual": True,
                        "start": a,
                        "end": b,
                    }
    return result
