"""明细查询按窗口选分区，并在第一个请求交易日完整预热指标。"""
from datetime import date, timedelta

import polars as pl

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
