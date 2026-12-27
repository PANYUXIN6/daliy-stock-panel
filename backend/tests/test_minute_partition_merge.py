"""分钟分区合并回归 (issue #305): 单股补齐只合并触及 symbol, 未触及行原样保留。

旧实现把整个已存分区与新增行 concat 后全量 unique+sort: 单股补齐为合并 1 只
股票的几行数据, 需读出全市场单日分区做全量去重重写, 写放大导致全局写锁被
长时间持有, 看门狗误判进程僵死。新实现只对触及 symbol 子集去重, 未触及行
原样保留, 最终仍整体排序, 保持「按 symbol,datetime 全局有序」的文件不变量。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import polars as pl

from app.services.kline_sync import _write_minute_partition, replace_minute_partition_pairs


def _bars(spec: dict[str, list[tuple[str, float]]]) -> pl.DataFrame:
    rows = [
        {"symbol": sym, "datetime": datetime.fromisoformat(dt), "close": px}
        for sym, bars in spec.items()
        for dt, px in bars
    ]
    return pl.DataFrame(rows)


def _read(out) -> pl.DataFrame:
    return pl.read_parquet(out).sort("symbol", "datetime")


def test_fresh_write_creates_sorted_partition(tmp_path):
    minute_dir = tmp_path / "kline_minute"
    df = _bars({
        "000001.SZ": [("2026-01-05 09:31:00", 10.0), ("2026-01-05 09:32:00", 10.1)],
        "600000.SH": [("2026-01-05 09:31:00", 8.0)],
    })
    written = _write_minute_partition(df, minute_dir)

    assert written == 3
    out = minute_dir / "date=2026-01-05" / "part.parquet"
    assert out.exists()
    stored = _read(out)
    assert stored.height == 3
    assert stored["symbol"].to_list() == ["000001.SZ", "000001.SZ", "600000.SH"]


def test_merge_preserves_untouched_symbols_and_keeps_last_for_touched(tmp_path):
    minute_dir = tmp_path / "kline_minute"
    first = _bars({
        "000001.SZ": [("2026-01-05 09:31:00", 10.0), ("2026-01-05 09:32:00", 10.1)],
        "600000.SH": [("2026-01-05 09:31:00", 8.0), ("2026-01-05 09:32:00", 8.1)],
        "300750.SZ": [("2026-01-05 09:31:00", 20.0)],
    })
    _write_minute_partition(first, minute_dir)
    out = minute_dir / "date=2026-01-05" / "part.parquet"

    # 单股补齐: 仅 000001.SZ, 含同 (symbol, datetime) 修正行与一根新增 K
    second = _bars({
        "000001.SZ": [("2026-01-05 09:32:00", 10.9), ("2026-01-05 09:33:00", 10.2)],
    })
    written = _write_minute_partition(second, minute_dir)

    stored = _read(out)
    # 未触及 symbol 原样保留
    assert stored.filter(pl.col("symbol") == "600000.SH")["close"].to_list() == [8.0, 8.1]
    assert stored.filter(pl.col("symbol") == "300750.SZ")["close"].to_list() == [20.0]
    # 触及 symbol: 同键取后到者, 新键保留, 无重复
    a = stored.filter(pl.col("symbol") == "000001.SZ")
    assert a["close"].to_list() == [10.0, 10.9, 10.2]
    assert stored.height == 6
    assert written == 6
    assert stored.select(["symbol", "datetime"]).unique().height == stored.height
    # 全局有序不变量
    assert stored.equals(stored.sort("symbol", "datetime"))


def test_multi_date_input_writes_one_partition_per_day(tmp_path):
    minute_dir = tmp_path / "kline_minute"
    df = _bars({
        "000001.SZ": [("2026-01-05 09:31:00", 10.0), ("2026-01-06 09:31:00", 10.5)],
    })
    written = _write_minute_partition(df, minute_dir)

    assert written == 2
    assert (minute_dir / "date=2026-01-05" / "part.parquet").exists()
    assert (minute_dir / "date=2026-01-06" / "part.parquet").exists()
    assert _read(minute_dir / "date=2026-01-06" / "part.parquet").height == 1


def test_existing_null_datetime_rows_are_dropped_on_merge(tmp_path):
    minute_dir = tmp_path / "kline_minute"
    _write_minute_partition(
        _bars({"000001.SZ": [("2026-01-05 09:31:00", 10.0)]}), minute_dir
    )
    out = minute_dir / "date=2026-01-05" / "part.parquet"
    # 模拟历史脏数据: 追加一行 datetime 为 null 的记录
    dirty = pl.concat([
        pl.read_parquet(out),
        pl.DataFrame({"symbol": ["600000.SH"], "datetime": [None], "close": [9.9]}),
    ], how="diagonal")
    dirty.write_parquet(out)

    _write_minute_partition(
        _bars({"000001.SZ": [("2026-01-05 09:32:00", 10.1)]}), minute_dir
    )

    stored = _read(out)
    assert stored["datetime"].null_count() == 0
    assert stored.height == 2


def test_replace_minute_partition_pairs_replaces_239_start_with_241_end_without_merging(tmp_path):
    """239 根起点旧数据 + 241 根终点新数据必须整组替换，绝不合并变 242 根，且保留同分区其余标的。"""
    minute_dir = tmp_path / "kline_index_minute"
    base = datetime(2026, 12, 24)
    # 旧数据: 000001.SH 缺 14:59 的 239 根起点标签 + 同分区 399001.SZ 与 000002.SH
    old_start_slots = [*range(570, 690), *range(780, 899)]  # 239 bars (missing 14:59)
    assert len(old_start_slots) == 239
    old_rows = [
        {"symbol": "000001.SH", "datetime": base + timedelta(minutes=m), "close": 3500.0}
        for m in old_start_slots
    ] + [
        {"symbol": "399001.SZ", "datetime": base + timedelta(minutes=m), "close": 11000.0}
        for m in (571, 690, 900)
    ] + [
        {"symbol": "000002.SH", "datetime": base + timedelta(minutes=571), "close": 3700.0},
    ]
    _write_minute_partition(pl.DataFrame(old_rows), minute_dir)

    # 新数据: 000001.SH 合法 241 根终点标签 (含 09:30, 09:31..11:30, 13:01..15:00)
    new_end_slots = [570, *range(571, 691), *range(781, 901)]
    assert len(new_end_slots) == 241
    new_df = pl.DataFrame([
        {"symbol": "000001.SH", "datetime": base + timedelta(minutes=m), "close": 3510.0}
        for m in new_end_slots
    ])

    replaced = replace_minute_partition_pairs(new_df, minute_dir, [("000001.SH", "2026-12-24")])
    assert replaced == 1

    stored = _read(minute_dir / "date=2026-12-24" / "part.parquet")
    sh = stored.filter(pl.col("symbol") == "000001.SH")
    # 严格为 241 根，不含旧的 13:00 起点标签（如果走 merge 会多出 13:00 变成 242 根）
    assert sh.height == 241
    assert sh["close"].unique().to_list() == [3510.0]
    assert datetime(2026, 12, 24, 13, 0) not in sh["datetime"].to_list()
    assert datetime(2026, 12, 24, 15, 0) in sh["datetime"].to_list()
    # 同分区其余标的完好保留
    assert stored.filter(pl.col("symbol") == "399001.SZ").height == 3
    assert stored.filter(pl.col("symbol") == "000002.SH")["close"].to_list() == [3700.0]
    assert stored.equals(stored.sort("symbol", "datetime"))


def test_replace_minute_partition_pairs_never_wipes_symbol_when_new_rows_empty(tmp_path):
    minute_dir = tmp_path / "kline_index_minute"
    _write_minute_partition(_bars({"000001.SH": [("2026-12-24 09:31:00", 3500.0)]}), minute_dir)
    other_df = _bars({"399001.SZ": [("2026-12-24 09:31:00", 11000.0)]})
    replaced = replace_minute_partition_pairs(other_df, minute_dir, [("000001.SH", "2026-12-24")])
    assert replaced == 0
    stored = _read(minute_dir / "date=2026-12-24" / "part.parquet")
    assert stored.filter(pl.col("symbol") == "000001.SH").height == 1
