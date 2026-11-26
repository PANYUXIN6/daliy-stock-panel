"""get_daily 复用 enriched 历史缓存的等价性测试。

个股对话框打开时 /api/kline/daily 每个行情 tick 调用一次; 旧路径每次
150 天扫描 + 全套指标重算, 新路径优先从预计算历史缓存裁剪。
本测试证明: 同一份数据下两条路径输出逐列一致, 且缓存命中时不触发扫描。
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from app.services.regime_builder import run_regime_batch
from app.tickflow.repository import DataStore, KlineRepository

SYM = "600001.SH"


def _raw_frame(days: int = 80) -> pl.DataFrame:
    """构造 ~57 个交易日的 14 列形态数据 (复权价与原始价一致, 无除权)。"""
    base = date(2026, 4, 1)
    rows = []
    price = 10.0
    d = base
    while len(rows) < days:
        if d.weekday() < 5:
            open_ = price * (1 + ((len(rows) % 7) - 3) * 0.004)
            close = price * (1 + ((len(rows) % 5) - 2) * 0.006)
            high = max(open_, close) * 1.01
            low = min(open_, close) * 0.99
            price = close
            rows.append({
                "symbol": SYM, "date": d,
                "open": round(open_, 4), "high": round(high, 4),
                "low": round(low, 4), "close": round(close, 4),
                "volume": 10000.0 + (len(rows) % 10) * 500.0,
                "amount": 1.0e7,
                "raw_close": round(close, 4), "raw_high": round(high, 4),
                "raw_low": round(low, 4),
            })
        d += timedelta(days=1)
    return pl.DataFrame(rows).sort(["symbol", "date"])


@pytest.fixture
def daily_repo(tmp_path):
    raw = _raw_frame()
    repo = KlineRepository(DataStore(tmp_path))
    try:
        repo.append_enriched(raw)
        repo.rebuild_views()
        yield repo, raw
    finally:
        repo.db.close()


def test_get_daily_cache_path_matches_scan_path(daily_repo, monkeypatch):
    repo, raw = daily_repo
    dates = raw["date"].to_list()
    start, end = dates[30], dates[-1]
    cold = repo.get_daily(SYM, start, end)
    repo.refresh_cache()

    def unexpected_scan(*args, **kwargs):
        pytest.fail("命中已预热的历史窗口时不应再扫描日线分区")

    monkeypatch.setattr(repo, "_scan_daily_symbol", unexpected_scan)
    warm = repo.get_daily(SYM, start, end)
    common = sorted(set(cold.columns) & set(warm.columns))
    assert {"open", "close", "ma5", "ma20", "ma60", "rsi_14"} <= set(common)
    assert cold.height == len(dates[30:])
    assert_frame_equal(cold.sort("date").select(common), warm.sort("date").select(common),
                       check_exact=False, rel_tol=1e-9)


def test_yearly_chart_and_market_regime_have_warmed_averages_on_first_day(tmp_path):
    day = pl.col("date").dt
    raw = _raw_frame(350).filter(~(day.month().is_in([5, 10]) & (day.day() <= 7))).with_columns(
        pl.lit(0, dtype=pl.UInt32).alias("consecutive_limit_ups"))
    for (session,), bars in raw.partition_by("date", as_dict=True).items():
        directory = tmp_path / "kline_daily_enriched" / f"date={session}"
        directory.mkdir(parents=True)
        bars.write_parquet(directory / "part.parquet")
    repo = KlineRepository(DataStore(tmp_path))
    repo.refresh_cache()
    end = raw["date"].max()
    start = end - timedelta(days=365)
    chart = repo.get_daily(SYM, start, end).sort("date")
    first = chart.row(0, named=True)
    assert first["date"] == raw.filter(pl.col("date") >= start)["date"].min()
    closes = raw.filter(pl.col("date") <= first["date"])["close"]
    assert first["ma20"] == pytest.approx(closes.tail(20).mean())
    assert first["ma60"] == pytest.approx(closes.tail(60).mean())
    regime = run_regime_batch(repo, first["date"], first["date"]).row(0, named=True)
    assert regime["ma20_valid_count"] == regime["ma60_valid_count"] == 1
