"""明细查询按窗口选分区，并在第一个请求交易日完整预热指标。"""
from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.tickflow import repository
from app.tickflow.repository import DataStore, KlineRepository

SYMBOL = "600000.SH"


def daily_row(day, close):
    return pl.DataFrame({
        "symbol": [SYMBOL], "date": [day], "open": [close], "high": [close], "low": [close],
        "close": [close], "raw_close": [close], "raw_high": [close], "raw_low": [close],
        "amount": [close * 100.0], "volume": [1.0],
    })


def test_year_chart_warms_first_day_and_only_opens_matching_partitions(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    start = date(2025, 10, 9)
    prior = sorted(start - timedelta(days=i) for i in range(1, 121)
                    if (start - timedelta(days=i)).weekday() < 5)[-61:]
    days = [date(2019, 10, 8), *prior, start, start + timedelta(days=365)]
    try:
        for i, day in enumerate(days):
            path = tmp_path / "kline_daily_enriched" / f"date={day}" / "part.parquet"
            path.parent.mkdir(parents=True)
            daily_row(day, float(i + 1)).write_parquet(path)
        scanned = []
        real_scan = repository.scan_enriched_parquet
        def record(parts, **options):
            scanned.extend(parts)
            return real_scan(parts, **options)
        monkeypatch.setattr(repository, "scan_enriched_parquet", record)
        frame = repo.get_daily(SYMBOL, start, days[-1], ["date", "ma20", "ma60"])
        first = frame.row(0, named=True)
        index = days.index(start) + 1
        assert first == {"date": start, "ma20": index - 9.5, "ma60": index - 29.5}
        assert {path.parent.name for path in scanned} == {f"date={day}" for day in days[1:]}

        # 缓存刚好从请求首日开始，存在 MA 列而首行尚未暖机。
        repo._enriched_history_cache = daily_row(start, float(index)).with_columns(
            pl.lit(None, dtype=pl.Float64).alias("ma20"), pl.lit(None, dtype=pl.Float64).alias("ma60")
        )
        repo._enriched_history_start = start
        repo._enriched_history_generation = repo.get_matrix_data_generation()
        assert repo.get_daily(SYMBOL, start, start, ["date", "ma20", "ma60"]).row(0, named=True) == first
    finally:
        repo.db.close()


def test_projected_chart_uses_precomputed_history_and_live_close(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    start, end = date(2026, 10, 9), date(2026, 10, 12)
    try:
        repo._enriched_history_cache = pl.concat([daily_row(start, 10.), daily_row(end, 11.)])
        repo._enriched_history_start = start
        repo.merge_live_enriched_asset("stock", daily_row(end, 12.))
        repo._enriched_history_generation = repo.get_matrix_data_generation()
        def unexpected_scan(*args, **kwargs):
            raise AssertionError("命中历史内存缓存后不应扫描 parquet")
        monkeypatch.setattr(repo, "_scan_daily_symbol", unexpected_scan)
        assert repo.get_daily(SYMBOL, start, end, ["close"]).to_dicts() == [{"close": 10.}, {"close": 12.}]
    finally:
        repo.db.close()


def test_persisted_history_edit_invalidates_old_projected_close(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    day = date(2026, 10, 9)
    try:
        repo.append_enriched(daily_row(day, 10.))
        repo._enriched_history_cache = daily_row(day, 10.)
        repo._enriched_history_start = day
        repo._enriched_history_generation = repo.get_matrix_data_generation()
        repo.append_enriched(daily_row(day, 12.))
        assert repo.get_daily(SYMBOL, day, day, ["close"])["close"].to_list() == [12.]
    finally:
        repo.db.close()


@pytest.mark.parametrize("asset,dirname", [
    ("stock", "kline_daily_enriched"), ("etf", "kline_etf_enriched"), ("index", "kline_index_enriched"),
])
def test_daily_range_merges_flat_and_dated_archives(tmp_path, asset, dirname):
    repo = KlineRepository(DataStore(tmp_path))
    root = tmp_path / dirname
    start = date(2026, 10, 9)
    end = start + timedelta(days=3)
    try:
        pl.concat([daily_row(start - timedelta(days=1), 8.), daily_row(start, 10.), daily_row(end, 11.)]).write_parquet(
            root / "old.parquet"
        )
        current = root / f"date={end}"
        current.mkdir()
        daily_row(end, 12.).write_parquet(current / "part.parquet")
        expected = [(start, 10.), (end, 12.)]
        assert repo.get_daily_asset(asset, SYMBOL, start, end, ["date", "close"]).rows() == expected
        if asset == "stock":
            repo.rebuild_views()
            repo.refresh_cache()
            assert repo.get_enriched_history_span() is not None
            assert repo.get_daily_asset(asset, SYMBOL, start, end, ["date", "close"]).rows() == expected
            assert repo.get_daily_batch([SYMBOL], start, end, ["symbol", "date", "close"]).rows() == [
                (SYMBOL, day, close) for day, close in expected
            ]
    finally:
        repo.db.close()


@pytest.mark.parametrize("asset,dirname", [
    ("stock", "kline_minute"), ("etf", "kline_etf_minute"), ("index", "kline_index_minute"),
])
def test_minute_selection_merges_all_layouts_and_prunes_dates(tmp_path, asset, dirname):
    repo = KlineRepository(DataStore(tmp_path))
    root = tmp_path / dirname
    start = datetime(2026, 10, 9, 9, 31)
    middle = start + timedelta(days=3)
    end = start + timedelta(days=4)

    def write(relative, rows):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(rows, schema=["symbol", "datetime", "close"], orient="row").write_parquet(path)

    try:
        old_minute = start + timedelta(minutes=1)
        write("old.parquet", [(SYMBOL, start - timedelta(days=1), 7.), (SYMBOL, start, 8.),
                              (SYMBOL, old_minute, 9.), (SYMBOL, middle, 12.), ("OTHER", start, 20.)])
        symbol_minute = start + timedelta(minutes=2)
        write(f"symbol={SYMBOL}/old.parquet", [(SYMBOL, symbol_minute, 11.)])
        write(f"date={start.date()}/chunk.parquet", [(SYMBOL, start, 10.)])
        write(f"date={end.date()}/part.parquet", [(SYMBOL, end, 13.)])
        intraday = [(start, 10.), (old_minute, 9.), (symbol_minute, 11.)]

        for df in (repo.get_minute(SYMBOL, start.date(), asset), repo.get_minute_batch([SYMBOL], start.date(), asset)):
            assert df.select("datetime", "close").rows() == intraday
        assert repo.get_minute_range([SYMBOL], start.date(), end.date(), asset).select("datetime", "close").rows() == [
            *intraday, (middle, 12.), (end, 13.),
        ]
        # 稀疏查询既跳过中间日期的分区，也不能泄漏平铺文件中同一天的数据。
        intervening = root / f"date={middle.date()}"
        intervening.mkdir()
        (intervening / "part.parquet").write_bytes(b"must not open")
        sparse = repo.get_minute_by_dates([SYMBOL], [end.date(), start.date(), start.date()], asset)
        assert sparse.select("datetime", "close").rows() == [*intraday, (end, 13.)]
    finally:
        repo.db.close()


def test_chart_combines_history_with_next_session_live_snapshot(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    friday, monday = date(2026, 10, 9), date(2026, 10, 12)
    try:
        repo._enriched_history_cache = daily_row(friday, 10.)
        repo._enriched_history_start = friday
        repo.merge_live_enriched_asset("stock", daily_row(monday, 12.))
        repo._enriched_history_generation = repo.get_matrix_data_generation()
        monkeypatch.setattr(repo, "_scan_daily_symbol", lambda *args: pytest.fail("相邻交易日缓存已覆盖请求"))
        assert repo.get_daily(SYMBOL, friday, monday, ["date", "close"]).rows() == [(friday, 10.), (monday, 12.)]
    finally:
        repo.db.close()
