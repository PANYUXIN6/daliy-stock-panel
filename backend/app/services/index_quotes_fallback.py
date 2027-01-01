"""Shared local fallback reader for index daily quotes.

Used when live quote_service cache is empty or for historical as_of queries.
Supports:
- Progressive reverse partition scan when `symbols` is specified (stops once
  every target symbol has >= 2 finite close values, handling partial writes).
- Lightweight dir-mtime + latest-partition-fingerprint cached scan when
  `symbols is None` (e.g. Indices.tsx calling `/api/intraday/indices`).
- Legacy flat `.parquet` layout under `kline_index_daily/` alongside or
  instead of `date=YYYY-MM-DD/` partitions.
"""
from __future__ import annotations

import math
import os
import threading
from collections import OrderedDict
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from app.parquet import scan_daily_parquet
from app.polars_guard import guarded_collect
from app.services.index_const import CORE_INDEX_NAMES

_INITIAL_PARTITION_WINDOW = 8
_CACHE_MAXSIZE = 8
_CACHE_LOCK = threading.Lock()
_CACHE_GENERATION = 0
_ALL_INDICES_CACHE: OrderedDict[tuple, tuple[dict[str, Any], ...]] = OrderedDict()


def invalidate_index_fallback_cache() -> None:
    """Explicitly clear the in-memory all-indices fallback cache."""
    global _CACHE_GENERATION
    with _CACHE_LOCK:
        _CACHE_GENERATION += 1
        _ALL_INDICES_CACHE.clear()


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _resolve_data_dir(repo_or_data_dir: Any) -> Path | None:
    if isinstance(repo_or_data_dir, (str, Path)):
        return Path(repo_or_data_dir)
    store = getattr(repo_or_data_dir, "store", None)
    data_dir = getattr(store, "data_dir", None)
    return Path(data_dir) if data_dir is not None else None


def _list_layout(
    idx_dir: Path, as_of: date | None
) -> tuple[list[tuple[date, Path]], list[Path]]:
    """List valid `date=YYYY-MM-DD` partition dirs (<= as_of) and legacy flat parquet files."""
    partitions: list[tuple[date, Path]] = []
    flat_files: list[Path] = []
    try:
        with os.scandir(idx_dir) as entries:
            for entry in entries:
                name = entry.name
                if entry.is_dir() and name.startswith("date="):
                    try:
                        part_day = date.fromisoformat(name[5:])
                    except ValueError:
                        continue
                    if as_of is None or part_day <= as_of:
                        partitions.append((part_day, Path(entry.path)))
                elif entry.is_file() and name.endswith(".parquet"):
                    flat_files.append(Path(entry.path))
    except OSError:
        return [], []
    partitions.sort(key=lambda item: item[0], reverse=True)
    flat_files.sort()
    return partitions, flat_files


def _partition_parquets(part_dir: Path) -> list[Path]:
    files: list[Path] = []
    try:
        with os.scandir(part_dir) as entries:
            for entry in entries:
                if entry.is_file() and entry.name.endswith(".parquet"):
                    files.append(Path(entry.path))
    except OSError:
        return []
    files.sort()
    return files


def _scan_close_rows(
    files: list[Path],
    *,
    hive_partitioning: bool,
    symbols: list[str] | None,
    as_of: date | None,
) -> pl.DataFrame:
    if not files:
        return pl.DataFrame(schema={"symbol": pl.Utf8, "date": pl.Date, "close": pl.Float64})

    def _build_and_collect(target_files: list[Path], *, use_strict_schema: bool) -> pl.DataFrame:
        lf = (
            scan_daily_parquet(target_files, hive_partitioning=hive_partitioning)
            if use_strict_schema
            else pl.scan_parquet(target_files, hive_partitioning=hive_partitioning)
        )
        date_dtype = lf.collect_schema().get("date")
        date_expr = (
            pl.col("date").str.to_date(strict=False)
            if date_dtype in (pl.Utf8, pl.String)
            else pl.col("date").cast(pl.Date, strict=False)
        )
        lf = lf.select(
            pl.col("symbol").cast(pl.Utf8, strict=False),
            date_expr.alias("date"),
            pl.col("close").cast(pl.Float64, strict=False),
        ).filter(
            pl.col("symbol").is_not_null()
            & pl.col("date").is_not_null()
            & pl.col("close").is_not_null()
            & pl.col("close").is_finite()
        )
        if symbols is not None:
            lf = lf.filter(pl.col("symbol").is_in(symbols))
        if as_of is not None:
            lf = lf.filter(pl.col("date") <= as_of)
        return guarded_collect(lf)

    def _run(target_files: list[Path]) -> pl.DataFrame:
        try:
            return _build_and_collect(target_files, use_strict_schema=True)
        except Exception:  # noqa: BLE001
            return _build_and_collect(target_files, use_strict_schema=False)

    try:
        return _run(files)
    except Exception:  # noqa: BLE001
        if len(files) <= 1:
            return pl.DataFrame(schema={"symbol": pl.Utf8, "date": pl.Date, "close": pl.Float64})
        parts: list[pl.DataFrame] = []
        for single in files:
            try:
                sub = _run([single])
                if not sub.is_empty():
                    parts.append(sub)
            except Exception:  # noqa: BLE001
                continue
        if not parts:
            return pl.DataFrame(schema={"symbol": pl.Utf8, "date": pl.Date, "close": pl.Float64})
        return pl.concat(parts, how="vertical_relaxed")


def _ingest_frame(df: pl.DataFrame, collected: dict[str, dict[date, float]]) -> None:
    if df.is_empty():
        return
    dedup = df.unique(subset=["symbol", "date"], keep="last")
    for sym, dt, close in dedup.select("symbol", "date", "close").iter_rows():
        val = _finite(close)
        if not sym or dt is None or val is None:
            continue
        day = dt if isinstance(dt, date) else date.fromisoformat(str(dt)[:10])
        collected.setdefault(str(sym), {}).setdefault(day, val)


def _format_collected(collected: dict[str, dict[date, float]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for symbol in sorted(collected):
        by_day = collected[symbol]
        if not by_day:
            continue
        days_desc = sorted(by_day, reverse=True)
        latest_day = days_desc[0]
        last_price = by_day[latest_day]
        prev_close = by_day[days_desc[1]] if len(days_desc) >= 2 else None
        change_amount = None
        change_pct = None
        if last_price is not None and prev_close not in (None, 0):
            change_amount = last_price - prev_close
            change_pct = change_amount / prev_close * 100
        out.append({
            "symbol": symbol,
            "name": CORE_INDEX_NAMES.get(symbol),
            "date": latest_day.isoformat(),
            "last_price": last_price,
            "close": last_price,
            "prev_close": prev_close,
            "change_amount": change_amount,
            "change_pct": change_pct,
            "source": "index_daily",
        })
    return out


def _dir_fingerprint(
    idx_dir: Path,
    partitions: list[tuple[date, Path]],
    flat_files: list[Path],
    as_of: date | None,
) -> tuple | None:
    try:
        dir_mtime_ns = os.stat(idx_dir).st_mtime_ns
    except OSError:
        return None
    latest_sig: tuple = ()
    if partitions:
        latest_day, latest_path = partitions[0]
        try:
            part_mtime_ns = os.stat(latest_path).st_mtime_ns
            file_sigs = []
            with os.scandir(latest_path) as it:
                for entry in it:
                    if entry.is_file() and entry.name.endswith(".parquet"):
                        st = entry.stat()
                        file_sigs.append((entry.name, st.st_mtime_ns, st.st_size))
            file_sigs.sort()
            latest_sig = (latest_day.isoformat(), part_mtime_ns, tuple(file_sigs))
        except OSError:
            return None
    flat_sigs = []
    for fp in flat_files:
        try:
            st = fp.stat()
            flat_sigs.append((fp.name, st.st_mtime_ns, st.st_size))
        except OSError:
            return None
    return (
        str(idx_dir.resolve()),
        as_of.isoformat() if as_of is not None else None,
        dir_mtime_ns,
        len(partitions),
        partitions[-1][0].isoformat() if partitions else None,
        latest_sig,
        tuple(flat_sigs),
    )


def _read_for_symbols(
    partitions: list[tuple[date, Path]],
    flat_files: list[Path],
    target_symbols: list[str],
    as_of: date | None,
) -> list[dict[str, Any]]:
    collected: dict[str, dict[date, float]] = {}
    remaining = list(dict.fromkeys(target_symbols))
    offset = 0
    step = _INITIAL_PARTITION_WINDOW
    total_parts = len(partitions)

    while offset < total_parts and remaining:
        batch_files: list[Path] = []
        for _, part_dir in partitions[offset : offset + step]:
            batch_files.extend(_partition_parquets(part_dir))
        if batch_files:
            df = _scan_close_rows(
                batch_files, hive_partitioning=True, symbols=remaining, as_of=as_of
            )
            _ingest_frame(df, collected)
            remaining = [sym for sym in remaining if len(collected.get(sym, ())) < 2]
        offset += step
        step *= 2

    if remaining and flat_files:
        df = _scan_close_rows(
            flat_files, hive_partitioning=False, symbols=remaining, as_of=as_of
        )
        _ingest_frame(df, collected)

    return _format_collected(collected)


def _read_all_indices(
    idx_dir: Path,
    partitions: list[tuple[date, Path]],
    flat_files: list[Path],
    as_of: date | None,
) -> list[dict[str, Any]]:
    fp = _dir_fingerprint(idx_dir, partitions, flat_files, as_of)
    with _CACHE_LOCK:
        gen = _CACHE_GENERATION
        if fp is not None:
            cached = _ALL_INDICES_CACHE.get(fp)
            if cached is not None:
                _ALL_INDICES_CACHE.move_to_end(fp)
                return [dict(item) for item in cached]

    collected: dict[str, dict[date, float]] = {}
    part_files: list[Path] = []
    for _, part_dir in partitions:
        part_files.extend(_partition_parquets(part_dir))
    if part_files:
        df = _scan_close_rows(
            part_files, hive_partitioning=True, symbols=None, as_of=as_of
        )
        _ingest_frame(df, collected)
    if flat_files:
        df = _scan_close_rows(
            flat_files, hive_partitioning=False, symbols=None, as_of=as_of
        )
        _ingest_frame(df, collected)

    result = _format_collected(collected)
    if fp is not None:
        snapshot = tuple(dict(item) for item in result)
        with _CACHE_LOCK:
            if gen == _CACHE_GENERATION:
                _ALL_INDICES_CACHE[fp] = snapshot
                _ALL_INDICES_CACHE.move_to_end(fp)
                while len(_ALL_INDICES_CACHE) > _CACHE_MAXSIZE:
                    _ALL_INDICES_CACHE.popitem(last=False)
    return result


def read_fallback_index_quotes(
    repo_or_data_dir: Any,
    symbols: Sequence[str] | None = None,
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    """Read latest & previous finite closes for indices from local `kline_index_daily`."""
    data_dir = _resolve_data_dir(repo_or_data_dir)
    if data_dir is None:
        return []
    idx_dir = data_dir / "kline_index_daily"
    if not idx_dir.is_dir():
        return []
    partitions, flat_files = _list_layout(idx_dir, as_of)
    if not partitions and not flat_files:
        return []
    if symbols is not None:
        target_symbols = [s for s in symbols if s]
        if not target_symbols:
            return []
        return _read_for_symbols(partitions, flat_files, target_symbols, as_of)
    return _read_all_indices(idx_dir, partitions, flat_files, as_of)
