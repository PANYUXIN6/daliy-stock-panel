"""Sector review's narrow, strictly local read boundary. Never warms indicators."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date
from pathlib import Path

import polars as pl

from app.parquet import (
    DAILY_STORAGE_SCHEMA,
    scan_daily_parquet,
    scan_enriched_parquet,
)
from app.polars_guard import guarded_collect


class ReviewDataUnavailableError(RuntimeError):
    pass


def fingerprint(paths: list[Path], root: Path) -> str:
    entries = []
    for path in sorted(set(paths)):
        try:
            stat = path.stat()
            entries.append((str(path.relative_to(root)), stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            entries.append((str(path.relative_to(root)), None, None))
    return hashlib.sha256(json.dumps(entries).encode()).hexdigest()[:24]


def _scandir_files(
    directory: Path, *, suffix: str = ".parquet", recursive: bool = False
) -> list[Path]:
    result: list[Path] = []
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if recursive:
                            stack.append(Path(entry.path))
                    elif entry.name.endswith(suffix) and entry.is_file():
                        result.append(Path(entry.path))
        except (FileNotFoundError, NotADirectoryError):
            continue
    return sorted(result)


class SectorReviewReader:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)

    def files(self, table: str, start: date | None = None, end: date | None = None) -> list[Path]:
        table_dir = self.data_dir / table
        try:
            with os.scandir(table_dir) as entries:
                day_entries = list(entries)
        except (FileNotFoundError, NotADirectoryError):
            return []
        files: list[Path] = []
        for entry in day_entries:
            name = entry.name
            if not name.startswith("date=") or not entry.is_dir():
                continue
            try:
                day = date.fromisoformat(name[5:])
            except ValueError:
                continue
            if (start is not None and day < start) or (end is not None and day > end):
                continue
            try:
                with os.scandir(entry.path) as part_entries:
                    for part in part_entries:
                        if part.name.endswith(".parquet") and part.is_file():
                            files.append(Path(part.path))
            except (FileNotFoundError, NotADirectoryError):
                continue
        return sorted(files)

    def _ext_data_fingerprint_paths(self) -> list[Path]:
        ext_dir = self.data_dir / "ext_data"
        paths: list[Path] = []
        stack: list[Path] = []
        try:
            with os.scandir(ext_dir) as top_entries:
                for entry in top_entries:
                    if entry.is_dir(follow_symlinks=False):
                        cfg = Path(entry.path) / "config.json"
                        if cfg.is_file():
                            paths.append(cfg)
                        stack.append(Path(entry.path))
                    elif entry.name.endswith(".parquet") and entry.is_file():
                        paths.append(Path(entry.path))
        except (FileNotFoundError, NotADirectoryError):
            return []
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.name.endswith(".parquet") and entry.is_file():
                            paths.append(Path(entry.path))
            except (FileNotFoundError, NotADirectoryError):
                continue
        return paths

    def metadata_versions(self) -> dict:
        versions = {}
        for asset in ("stock", "etf"):
            marker = self.data_dir / f".matrix_generation_{asset}.json"
            try:
                payload = json.loads(marker.read_text())
            except FileNotFoundError:
                payload = None
            except (OSError, ValueError) as exc:
                if asset == "etf":
                    versions["etf"] = "unavailable"
                    continue
                raise ReviewDataUnavailableError("股票指标版本不可读，请等待数据维护完成") from exc
            if payload is not None and (
                not isinstance(payload, dict)
                or payload.get("state", "ready") != "ready"
                or not payload.get("generation")
            ):
                if asset == "etf":
                    versions["etf"] = "publishing"
                    continue
                raise ReviewDataUnavailableError("股票指标正在发布，请稍后刷新")
            versions[asset] = payload.get("generation") if payload else "legacy_file_signature"
        versions["calendar"] = fingerprint(
            [self.data_dir / "calendar/trading_days.json"], self.data_dir
        )
        # Includes config changes and additions/deletions, not only parquet mtimes.
        versions["classification"] = fingerprint(
            self._ext_data_fingerprint_paths(),
            self.data_dir,
        )
        versions["etf_basket"] = "unconfigured-v1"
        return versions

    def versions(self, start: date | None = None, end: date | None = None) -> dict:
        versions = self.metadata_versions()
        for name, tables in {
            "stock_files": ("kline_daily", "kline_daily_enriched", "instruments"),
            "index_files": ("kline_index_daily",),
            "etf_files": ("kline_etf_daily", "kline_etf_enriched", "instruments_etf"),
        }.items():
            paths = []
            for table in tables:
                paths.extend(
                    self.files(table, start, end)
                    if table.startswith("kline")
                    else _scandir_files(self.data_dir / table)
                )
            versions[name] = fingerprint(paths, self.data_dir)
        return versions

    def instruments(self) -> pl.DataFrame:
        """Keep historical instruments and their current-membership evidence separately."""
        files = _scandir_files(self.data_dir / "instruments")
        if not files:
            return pl.DataFrame(
                schema={
                    "symbol": pl.String,
                    "name": pl.String,
                    "exchange": pl.String,
                    "listing_date": pl.String,
                    "is_current": pl.Boolean,
                }
            )
        frame = guarded_collect(pl.scan_parquet(files))
        if not {"symbol", "type", "exchange"}.issubset(frame.columns):
            raise ReviewDataUnavailableError("证券维表缺少资产类型或交易所，无法确认A股样本")
        # Asset metadata is required; prefixes only distinguish A/B share classes.
        frame = frame.filter(
            (pl.col("type").str.to_lowercase() == "stock")
            & (
                (
                    (pl.col("exchange") == "SH")
                    & pl.col("symbol").str.contains(r"^(60|68)\d{4}\.SH$")
                )
                | (
                    (pl.col("exchange") == "SZ")
                    & pl.col("symbol").str.contains(r"^(00|30)\d{4}\.SZ$")
                )
                | (
                    (pl.col("exchange") == "BJ")
                    & pl.col("symbol").str.contains(r"^(4|8|92)\d{4,5}\.BJ$")
                )
            )
        )
        for field in ("name", "listing_date"):
            if field not in frame.columns:
                frame = frame.with_columns(pl.lit(None, dtype=pl.String).alias(field))
        if "is_current" not in frame.columns:
            frame = frame.with_columns(pl.lit(None, dtype=pl.Boolean).alias("is_current"))
        return frame.select(
            "symbol", "name", "exchange", pl.col("listing_date").cast(pl.String), "is_current"
        ).unique("symbol")

    def raw(self, table: str, start: date, end: date) -> pl.DataFrame:
        paths = self.files(table, start, end)
        if not paths:
            return pl.DataFrame(schema=DAILY_STORAGE_SCHEMA)
        return guarded_collect(
            scan_daily_parquet(paths, hive_partitioning=True).filter(
                pl.col("date").is_between(start, end)
            )
        )

    def prices(self, start: date, end: date, instruments: pl.DataFrame) -> pl.DataFrame:
        """Formal raw amounts and same-generation adjusted closes, with independent validity."""
        raw = self.raw("kline_daily", start, end).filter(
            pl.col("symbol").is_in(instruments["symbol"].implode())
        )
        paths = self.files("kline_daily_enriched", start, end)
        enriched = (
            guarded_collect(
                scan_enriched_parquet(paths, hive_partitioning=True)
                .filter(pl.col("date").is_between(start, end))
                .select(
                    "symbol",
                    "date",
                    pl.col("close").alias("adj_close"),
                    "raw_close",
                    pl.col("quote_ts").alias("enriched_ts"),
                )
            )
            if paths
            else pl.DataFrame(
                schema={
                    "symbol": pl.String,
                    "date": pl.Date,
                    "adj_close": pl.Float64,
                    "raw_close": pl.Float64,
                    "enriched_ts": pl.Int64,
                }
            )
        )
        if (
            raw.select(pl.struct("symbol", "date").is_duplicated().any()).item()
            or enriched.select(pl.struct("symbol", "date").is_duplicated().any()).item()
        ):
            raise ReviewDataUnavailableError("日线存在重复标的日期，需先核对数据")
        valid = (
            pl.all_horizontal(
                pl.col(c).is_finite() & (pl.col(c) > 0) for c in ("open", "high", "low", "close")
            )
            & (pl.col("high") >= pl.max_horizontal("open", "close", "low"))
            & (pl.col("low") <= pl.min_horizontal("open", "close"))
        )
        halted = ((pl.col("open") == 0) & (pl.col("high") == 0)) | (
            (pl.col("volume") == 0) & (pl.col("amount") == 0)
        )
        frame = (
            raw.join(enriched, on=["symbol", "date"], how="left")
            .with_columns(
                pl.when(pl.col("quote_ts").is_not_null())
                .then(pl.lit("non_formal_snapshot"))
                .when(halted)
                .then(pl.lit("halted"))
                .when(~valid.fill_null(False))
                .then(pl.lit("invalid_quote"))
                .otherwise(None)
                .alias("quote_reason")
            )
            .with_columns(
                pl.when(
                    pl.col("quote_reason").is_null()
                    & pl.col("enriched_ts").is_null()
                    & pl.col("adj_close").is_finite()
                    & (pl.col("adj_close") > 0)
                    & (
                        (pl.col("raw_close") - pl.col("close")).abs()
                        <= pl.col("close").abs() * 1e-8
                    )
                )
                .then(pl.col("adj_close"))
                .otherwise(None)
                .alias("price"),
                pl.when(
                    pl.col("quote_ts").is_null()
                    & ~halted.fill_null(False)
                    & pl.col("amount").is_finite()
                    & (pl.col("amount") >= 0)
                )
                .then(pl.col("amount"))
                .otherwise(None)
                .alias("amount"),
            )
            .with_columns(
                pl.when(pl.col("quote_reason").is_not_null())
                .then(pl.col("quote_reason"))
                .when(pl.col("price").is_null())
                .then(pl.lit("adjusted_price_unavailable"))
                .when(pl.col("amount").is_null())
                .then(pl.lit("invalid_amount"))
                .otherwise(None)
                .alias("reason")
            )
        )
        frame = frame.with_columns(
            (pl.col("reason").is_null() & pl.col("volume").is_finite() & (pl.col("volume") >= 0))
            .fill_null(False)
            .alias("formal_complete")
        )
        return frame.select("symbol", "date", "price", "amount", "reason", "formal_complete")

    def classification_with_date(
        self, config, field: str, cutoff: date
    ) -> tuple[pl.DataFrame, date | None]:
        """读取分类表，timeseries 模式下同步返回实际命中的快照日期。"""
        base = self.data_dir / "ext_data" / config.id
        files = (
            _scandir_files(base / "timeseries", recursive=True)
            if config.mode == "timeseries"
            else _scandir_files(base)
        )
        if not files:
            return pl.DataFrame(), None
        lf = pl.scan_parquet(files, hive_partitioning=True)
        columns = lf.collect_schema().names()
        if field not in columns:
            return pl.DataFrame(), None
        needed = {field, "symbol", "code", "股票代码", "代码"}
        for mapping in (config.symbol_map, config.code_map):
            if mapping.get("type") == "mapped":
                needed.add(mapping.get("col"))
        selected = [c for c in columns if c in needed]
        if config.mode == "timeseries":
            if "date" not in columns:
                return pl.DataFrame(), None
            lf = lf.with_columns(pl.col("date").cast(pl.Date).alias("_pit_date"))
            lf = lf.filter(pl.col("_pit_date") <= cutoff)
            lf = lf.filter(pl.col("_pit_date") == pl.col("_pit_date").max())
            frame = guarded_collect(lf.select([*selected, "_pit_date"]))
            if frame.is_empty():
                return pl.DataFrame(), None
            matched = frame["_pit_date"][0]
            matched_date = matched if isinstance(matched, date) else date.fromisoformat(str(matched)[:10])
            return frame.drop("_pit_date"), matched_date
        return guarded_collect(lf.select(selected)), None

    def classification(self, config, field: str, cutoff: date) -> pl.DataFrame:
        return self.classification_with_date(config, field, cutoff)[0]
