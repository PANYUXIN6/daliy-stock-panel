"""历史范围查询在冷启动、后台预热和已缓存状态下的契约。"""
from datetime import date
from threading import Event

import polars as pl
import pytest

from app.tickflow.repository import DataStore, KlineRepository

DAY = date(2026, 1, 5)
STOCK = "600000.SH"


@pytest.fixture
def repo(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    try:
        repo.append_enriched(pl.DataFrame({
            "symbol": [STOCK, "600001.SH"], "date": [DAY, DAY],
            "open": [10., 11.], "high": [10., 11.], "low": [10., 11.], "close": [10., 11.],
            "volume": [1000., 2000.], "amount": [10000., 22000.],
            "raw_close": [10., 11.], "raw_high": [10., 11.], "raw_low": [10., 11.],
        }))
        repo.rebuild_views()
        yield repo
    finally:
        repo.db.close()


def test_range_during_background_warmup_returns_without_rebuilding(repo, monkeypatch):
    resume = Event()
    warmup = repo._warmup_enriched

    def wait_then_warm():
        if resume.wait(5):
            warmup()

    monkeypatch.setattr(repo, "_warmup_enriched", wait_then_warm)
    repo.refresh_cache(background=True)
    try:
        assert repo.get_enriched_range(DAY, DAY) is None
    finally:
        resume.set()
        repo._warmup_thread.join(5)
    assert repo.get_enriched_history_span() == (DAY, DAY)
    assert repo.get_enriched_range(DAY, DAY)["close"].to_list() == [10., 11.]


def test_cold_range_projects_requested_columns_and_preserves_empty_schema(repo):
    full = repo.get_enriched_range(DAY, DAY)
    assert full["symbol"].to_list() == [STOCK, "600001.SH"]
    selected = repo.get_enriched_range(DAY, DAY, [STOCK], ["close", "absent"])
    assert selected.to_dicts() == [{"symbol": STOCK, "date": DAY, "close": 10.}]
    empty = repo.get_enriched_range(DAY, DAY, ["missing"], ["close"])
    assert empty.is_empty() and empty.schema == full.schema


def test_range_filter_only_processes_projected_columns(repo, monkeypatch):
    # 大缓存的内存约束：只请求收盘价时，不让行过滤复制整张指标宽表。
    repo.get_enriched_range(DAY, DAY)
    original = pl.DataFrame.filter

    def bounded_filter(frame, *args, **kwargs):
        assert frame.width <= 3
        return original(frame, *args, **kwargs)

    monkeypatch.setattr(pl.DataFrame, "filter", bounded_filter)
    result = repo.get_enriched_range(DAY, DAY, [STOCK], ["close"])
    assert result["close"].to_list() == [10.]
