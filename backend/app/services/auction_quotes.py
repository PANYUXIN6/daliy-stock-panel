"""竞价报价标准化及过去五个实际交易日的原始成交量。"""

from __future__ import annotations

import logging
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

logger = logging.getLogger(__name__)
AUCTION_INDEX_SYMBOLS = ("000001.SH", "399006.SZ")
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


def fetch_index_quotes(
    source: str, symbols: tuple[str, ...] | list[str] = AUCTION_INDEX_SYMBOLS
) -> list[dict] | None:
    """按生效数据源补拉指数竞价快照；源不支持或失败时返回 None/空列表，不阻断主流程。"""
    wanted = [str(s) for s in symbols if s]
    if not wanted:
        return []
    if source == "tickflow":
        try:
            frame = get_provider(source).get_realtime(symbols=wanted)
            return frame.to_dicts() if isinstance(frame, pl.DataFrame) else list(frame or [])
        except Exception as exc:  # noqa: BLE001 - 指数快照失败不阻断竞价板落盘
            logger.warning("竞价指数快照获取失败 source=%s: %s", source, exc)
            return None
    if not custom.is_custom_provider(source):
        return None
    try:
        provider = custom.get_provider(source)
        fetch_indices = getattr(provider, "get_realtime_indices", None)
        if not callable(fetch_indices):
            return []
        rows = fetch_indices(wanted)
        return None if rows is None else list(rows)
    except Exception as exc:  # noqa: BLE001 - 自定义源指数补拉失败降级，不阻断竞价板落盘
        logger.warning("自定义源竞价指数快照失败 source=%s: %s", source, exc)
        return None


def extract_index_gaps(
    rows: list[dict] | None,
    captured: datetime,
    *,
    symbols: tuple[str, ...] = AUCTION_INDEX_SYMBOLS,
) -> dict[str, float] | None:
    """从指数实时/竞价快照提取当日 09:25 窗口内的开盘涨跌幅（小数制）。"""
    if not rows:
        return None
    day = captured.date()
    earliest, until = (
        int(datetime.combine(day, t, CN_TZ).timestamp() * 1000)
        for t in (time(9, 24, 55), time(9, 30))
    )
    target = set(symbols)
    gaps: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = row.get("symbol")
        if sym not in target:
            continue
        stamp = row.get("timestamp") if row.get("timestamp") is not None else row.get("quote_ts")
        if stamp is not None:
            try:
                ts = int(float(stamp))
            except (TypeError, ValueError):
                continue
            if not (earliest <= ts < until):
                continue
        open_px = row.get("open")
        last_px = row.get("last_price")
        prev_close = row.get("prev_close")
        px = (
            float(open_px)
            if isinstance(open_px, (int, float)) and not isinstance(open_px, bool) and math.isfinite(open_px) and open_px > 0
            else float(last_px)
            if isinstance(last_px, (int, float)) and not isinstance(last_px, bool) and math.isfinite(last_px) and last_px > 0
            else None
        )
        pc = (
            float(prev_close)
            if isinstance(prev_close, (int, float)) and not isinstance(prev_close, bool) and math.isfinite(prev_close) and prev_close > 0
            else None
        )
        if px is not None and pc is not None:
            gaps[sym] = px / pc - 1.0
            continue
        ext = row.get("ext") if isinstance(row.get("ext"), dict) else {}
        chg = row.get("change_pct") if row.get("change_pct") is not None else ext.get("change_pct")
        if isinstance(chg, (int, float)) and not isinstance(chg, bool) and math.isfinite(chg):
            gaps[sym] = float(chg)
    return gaps or None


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
