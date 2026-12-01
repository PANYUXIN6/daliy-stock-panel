"""竞价报价标准化及过去五个实际交易日的原始成交量。"""

from __future__ import annotations

import math
from datetime import date, datetime, time
from pathlib import Path

import polars as pl

from app.data_providers import custom, get_provider
from app.data_providers.capabilities import build_capability_matrix
from app.indicators.pipeline import filter_halt_days
from app.market_time import CN_TZ
from app.parquet import scan_daily_parquet
from app.services import preferences
from app.tickflow.policy import base_tier_name

_A_SHARE = r"^(?:(?:60[0135]|688)\d{3}\.SH|(?:00[0-3]|30[0-2])\d{3}\.SZ|(?:43|83|87|92)\d{4}\.BJ)$"


def realtime_route() -> tuple[str, bool]:
    source = preferences.get_realtime_data_provider()
    matrix = build_capability_matrix(
        {"realtime_data_provider": source}, tickflow_tier=base_tier_name()
    )
    realtime = next(cap for cap in matrix["capabilities"] if cap["id"] == "realtime")
    return source, realtime["usable"]


def fetch_quotes(source: str) -> list[dict]:
    if source == "tickflow":
        return get_provider(source).get_realtime(universes=["CN_Equity_A"]).to_dicts()
    return custom.get_provider(source).get_realtime()


def normalize_quotes(
    rows: list[dict], instruments: pl.DataFrame, captured: datetime
) -> pl.DataFrame:
    day = captured.date()
    earliest, until = (
        int(datetime.combine(day, t, CN_TZ).timestamp() * 1000)
        for t in (time(9, 24, 55), time(9, 30))
    )
    # 先保留时间戳原值。供应商给了坏时间时应丢弃，不能当成未提供时间戳放行。
    raw = pl.from_dicts(
        [
            {
                "symbol": r.get("symbol"),
                "name": r.get("name") or (r.get("ext") or {}).get("name"),
                "open": r.get("open"),
                "last_price": r.get("last_price"),
                "prev_close": r.get("prev_close"),
                "auction_volume": r.get("volume"),
                "auction_amount": r.get("amount"),
                "stamp": r.get("timestamp")
                if r.get("timestamp") is not None
                else r.get("quote_ts"),
            }
            for r in rows
        ],
        schema=dict.fromkeys(
            (
                "symbol",
                "name",
                "open",
                "last_price",
                "prev_close",
                "auction_volume",
                "auction_amount",
                "stamp",
            ),
            pl.String,
        ),
        strict=False,
    ).with_columns(
        pl.col("open", "last_price", "prev_close", "auction_volume", "auction_amount").cast(
            pl.Float64, strict=False
        ),
        pl.col("stamp")
        .cast(pl.Float64, strict=False)
        .cast(pl.Int64, strict=False)
        .alias("quote_ts"),
    )

    def positive(column: str):
        return pl.col(column).is_finite() & (pl.col(column) > 0)

    frame = (
        raw.with_columns(
            pl.when(positive("open")).then("open").otherwise("last_price").alias("auction_price")
        )
        .filter(
            pl.col("symbol").str.contains(_A_SHARE),
            positive("auction_price"),
            positive("prev_close"),
            positive("auction_volume"),
            pl.col("stamp").is_null()
            | pl.col("quote_ts").is_between(earliest, until, closed="left"),
        )
        .sort("quote_ts", nulls_last=False)
        .unique("symbol", keep="last")
        .with_columns(
            pl.when(positive("auction_amount"))
            .then("auction_amount")
            .otherwise(pl.col("auction_price") * pl.col("auction_volume") * 100)
            .alias("auction_amount"),
            (pl.col("auction_price") / pl.col("prev_close") - 1).alias("open_gap_pct"),
            pl.lit(day).alias("trade_date"),
            pl.lit(captured.isoformat()).alias("collected_at"),
        )
        .drop("stamp", "open", "last_price")
    )
    if {"symbol", "name"} <= set(instruments.columns):
        names = instruments.select("symbol", pl.col("name").alias("instrument_name")).unique(
            "symbol"
        )
        frame = (
            frame.join(names, on="symbol", how="left")
            .with_columns(
                pl.coalesce(pl.col("name").replace("", None), "instrument_name").alias("name")
            )
            .drop("instrument_name")
        )
    return frame.with_columns(pl.col("name").replace("", None).fill_null(pl.col("symbol")))


def daily_partition(data_dir: Path, day: date, columns: list[str]) -> pl.DataFrame:
    paths = sorted((data_dir / "kline_daily" / f"date={day}").glob("*.parquet"))
    if not paths:
        return pl.DataFrame()
    return (
        scan_daily_parquet(paths)
        .filter(pl.col("date") == day)
        .select(columns)
        .unique("symbol", keep="last")
        .collect()
    )


def prior_mean_volume(
    data_dir: Path, day: date, symbols: list[str], instruments: pl.DataFrame
) -> pl.DataFrame:
    """从近到远取满五个有效交易日。长停牌续读，上市前停止读取该标的。"""
    pending = set(symbols)
    listing = {}
    if {"symbol", "listing_date"} <= set(instruments.columns):
        listing = dict(
            instruments.select("symbol", pl.col("listing_date").cast(pl.String).str.slice(0, 10))
            .drop_nulls()
            .iter_rows()
        )
    samples: dict[str, list] = {}
    means = {}
    parts = sorted((data_dir / "kline_daily").glob("date=*"), reverse=True)
    for part in parts:
        ds = part.name[5:]
        if ds >= day.isoformat():
            continue
        pending = {s for s in pending if listing.get(s, "") <= ds}
        if not pending:
            break
        files = sorted(part.glob("*.parquet"))
        if not files:
            continue
        part_day = date.fromisoformat(ds)
        rows = (
            scan_daily_parquet(files)
            .filter(pl.col("date") == part_day, pl.col("symbol").is_in(sorted(pending)))
            .select("symbol", "open", "high", "volume", "amount")
            .unique("symbol", keep="last")
            .collect()
        )
        for symbol, volume in filter_halt_days(rows).select("symbol", "volume").iter_rows():
            values = samples.setdefault(symbol, [])
            values.append(volume)
            if len(values) == 5:
                if all(v is not None and math.isfinite(v) and v >= 0 for v in values):
                    means[symbol] = sum(values) / 5
                pending.remove(symbol)
    return pl.DataFrame(
        list(means.items()), schema={"symbol": pl.String, "vol_ma5_prev": pl.Float64}, orient="row"
    )
