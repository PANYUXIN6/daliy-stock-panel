"""深交所 ETF 日度全量份额。两项采集任务通过既有共享写入槽更新相同分区。"""
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path

import polars as pl

from app.data_providers.csi300_reference import Csi300ReferenceSource
from app.services.fs_utils import atomic_write_parquet


def partition_path(data_dir: Path, day: str) -> Path:
    return data_dir / "market_reference" / "szse_etf_shares" / f"{day}.parquet"


def report_windows(days: list[str]) -> Iterator[tuple[date, date]]:
    """常规定时窗口为最近 22 个交易日加前一日；长历史分批限制单表大小。"""
    if not days:
        return
    start = end = date.fromisoformat(days[0])
    count = 1
    for day in days[1:]:
        current = date.fromisoformat(day)
        if count >= 23 or (current - start).days > 90:
            yield start, end
            start, count = current, 0
        end = current
        count += 1
    yield start, end


def import_report(data_dir: Path, source: Csi300ReferenceSource, start: date, end: date,
                  check: Callable[[], None]) -> None:
    frame = source.szse_share_report(start, end)
    for (day,), daily in frame.partition_by("date", as_dict=True).items():
        check()
        path = partition_path(data_dir, day.isoformat())
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            # 发布过程中可能只返回部分行。保留此前的其余代码，同键以新公告为准。
            daily = pl.concat([pl.read_parquet(path), daily]).unique(subset="symbol", keep="last")
        atomic_write_parquet(daily.sort("symbol"), path)


def read_shares(data_dir: Path, day: str, symbols: tuple[str, ...]) -> list[dict]:
    path = partition_path(data_dir, day)
    if not path.exists():
        return []
    return (pl.read_parquet(path, columns=["date", "symbol", "shares"])
            .filter(pl.col("symbol").is_in(symbols))
            .with_columns(pl.col("date").cast(pl.String)).to_dicts())
