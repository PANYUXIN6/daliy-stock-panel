"""指数/ETF走所选日线源，保留各自存储与盘后覆盖证据。"""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import indices, pipeline
from app.data_providers import custom
from app.services import index_sync, kline_sync
from app.services.daily_coverage import DailyCoverage
from app.tickflow.capabilities import CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository

DAY = date(2026, 10, 21)


def bars(symbol):
    return pl.DataFrame({
        "symbol": [symbol], "date": [DAY], "open": [10.], "high": [11.],
        "low": [9.], "close": [10.5], "volume": [1000.], "amount": [10500.],
    })


@pytest.fixture
def route(monkeypatch):
    calls = []

    class Provider:
        def get_daily(self, symbols, *, asset_type, **kwargs):
            calls.append((asset_type, symbols))
            return bars(symbols[0])

    provider = Provider()
    monkeypatch.setattr(index_sync.preferences, "get_daily_data_provider", lambda: "custom_test")
    monkeypatch.setattr(custom, "provider_has_dataset", lambda name, dataset: name == "custom_test" and dataset == "daily")
    monkeypatch.setattr(custom, "get_provider", lambda name: provider)
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *_a, **_k: pytest.fail("不得跨源回退"))
    return calls, provider


@pytest.mark.parametrize("asset,symbol", [("index", "000001.SH"), ("etf", "588200.SH")])
def test_custom_source_without_tickflow_permission_preserves_asset_storage(tmp_path, route, asset, symbol):
    calls, _ = route
    store = DataStore(tmp_path)
    repo = KlineRepository(store)
    try:
        func = getattr(index_sync, f"sync_and_persist_{asset}_daily")
        coverage = DailyCoverage(DAY)
        kwargs = {"coverage": coverage} if asset == "index" else {}
        written = func(repo, CapabilitySet({}), symbols_override=[symbol],
                       start_date=datetime(2026, 10, 21), end_date=datetime(2026, 10, 21), **kwargs)
        assert written == 1 and calls == [(asset, [symbol])]
        rows = pl.read_parquet(tmp_path / f"kline_{asset}_daily/date={DAY}/part.parquet")
        assert rows["symbol"].to_list() == [symbol]
        assert rows["close"].to_list() == [10.5]
        assert not list((tmp_path / "kline_daily").glob("**/*.parquet"))
        assert (tmp_path / f"kline_{asset}_enriched/date={DAY}/part.parquet").exists()
        if asset == "index":
            assert coverage.active == {symbol}
    finally:
        store.db.close()


def test_custom_index_prefetch_remains_read_only_and_tracks_coverage(route):
    prepared = index_sync.prepare_index_daily(
        CapabilitySet({}), ["000001.SH"], datetime(2026, 10, 21), datetime(2026, 10, 21),
        coverage_day=DAY,
    )
    assert len(prepared.frames) == 1
    assert prepared.coverage.active == {"000001.SH"}


@pytest.mark.parametrize("behavior", ["unsupported", "empty", "wrong_symbol", "failed"])
def test_unavailable_or_invalid_custom_source_fails_without_tickflow_or_writes(tmp_path, route, monkeypatch, behavior):
    _, provider = route
    if behavior == "unsupported":
        monkeypatch.setattr(custom, "provider_has_dataset", lambda *_: False)
    elif behavior == "failed":
        def fail(*_args, **_kwargs):
            raise RuntimeError("source unavailable")
        monkeypatch.setattr(provider, "get_daily", fail)
    else:
        monkeypatch.setattr(provider, "get_daily", lambda *_a, **_k:
                            pl.DataFrame() if behavior == "empty" else bars("600000.SH"))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), append_index_daily=lambda _: pytest.fail("非法数据不得入库"))
    with pytest.raises((RuntimeError, ValueError)):
        index_sync.sync_and_persist_index_daily(repo, CapabilitySet({}), symbols_override=["000001.SH"])


def test_explicit_index_sync_api_accepts_available_custom_source(route, monkeypatch):
    jobs = []

    async def submit(repo, quotes, run, **kwargs):
        jobs.append(kwargs)
        return {"job_id": "test", "reused": False}

    monkeypatch.setattr(pipeline, "_submit_job", submit)
    app = FastAPI()
    app.state.repo = object()
    app.state.capabilities = CapabilitySet({})
    app.include_router(indices.router)
    response = TestClient(app).post("/api/index/sync_daily")
    assert response.status_code == 200
    assert jobs[0]["request_key"] == "index_daily:365"
    assert jobs[0]["datasets"] == ["daily"]


@pytest.mark.parametrize("asset,symbol", [("index", "000001.SH"), ("etf", "588200.SH")])
def test_partial_stream_failure_never_publishes_a_half_batch(tmp_path, route, monkeypatch, asset, symbol):
    _, provider = route
    def stream(*_args, **_kwargs):
        yield bars(symbol)
        raise RuntimeError("later chunk failed")
    monkeypatch.setattr(provider, "iter_daily", stream, raising=False)
    store = DataStore(tmp_path)
    repo = KlineRepository(store)
    try:
        func = getattr(index_sync, f"sync_and_persist_{asset}_daily")
        with pytest.raises(RuntimeError, match="later chunk failed"):
            func(repo, CapabilitySet({}), symbols_override=[symbol])
        assert not list(tmp_path.glob(f"kline_{asset}_*/**/*.parquet"))
        assert not list(tmp_path.glob(".asset-daily-*"))
    finally:
        store.db.close()


def test_missing_optional_benchmarks_do_not_change_core_requests_or_other_ranges(tmp_path, route, monkeypatch, caplog):
    from app.jobs.daily_pipeline import _index_window_start
    from app.services.index_const import CORE_INDEX_SYMBOLS

    _, provider = route
    calls = []
    previous = DAY - timedelta(days=1)
    stale = DAY - timedelta(days=12)
    missing, failing, active = "000002.SH", "399107.SZ", "399102.SZ"

    def fetch(symbols, *, start_time, end_time, **_):
        calls.append((set(symbols), start_time.date()))
        if missing in symbols:
            return pl.DataFrame()  # 自定义源可静默跳过包含不支持指数的整批。
        if failing in symbols:
            raise RuntimeError("基准不可用")
        return pl.concat([bars(s) for s in symbols])

    monkeypatch.setattr(provider, "get_daily", fetch)
    store = DataStore(tmp_path)
    repo = KlineRepository(store)
    try:
        repo.append_index_daily(pl.concat([bars(s) for s in CORE_INDEX_SYMBOLS]).with_columns(pl.lit(previous).alias("date")))
        repo.append_index_daily(bars(active).with_columns(pl.lit(stale).alias("date")))
        start = _index_window_start(tmp_path, DAY, None, None)
        assert start == previous
        end = datetime.combine(DAY, datetime.min.time())
        caps = CapabilitySet({})
        prepared = index_sync.prepare_index_daily(caps, list(CORE_INDEX_SYMBOLS),
                                                  datetime.combine(start, datetime.min.time()), end, coverage_day=DAY)
        assert prepared.coverage.require(list(CORE_INDEX_SYMBOLS))["active"] == 4
        assert index_sync.commit_prepared_index_daily(prepared, repo) == 4
        assert index_sync.sync_abnormal_benchmarks(repo, caps, end_date=end) == 1
        assert calls == [(set(CORE_INDEX_SYMBOLS), previous), ({missing}, DAY - timedelta(days=150)),
                         ({failing}, DAY - timedelta(days=150)), ({active}, stale)]
        assert missing in caplog.text and failing in caplog.text
        assert _index_window_start(tmp_path, DAY, None, None) == DAY
        assert set(pl.read_parquet(tmp_path / f"kline_index_daily/date={DAY}/part.parquet")["symbol"]) == {*CORE_INDEX_SYMBOLS, active}
    finally:
        store.db.close()


def test_returning_benchmark_resumes_old_history_and_new_benchmark_keeps_first_window(tmp_path, route, monkeypatch):
    from app.services.index_const import ABNORMAL_BENCHMARK_NAMES

    _, provider = route
    returning, new, missing = ABNORMAL_BENCHMARK_NAMES
    old = DAY - timedelta(days=230)
    first_window = DAY - timedelta(days=150)
    requests = []

    def fetch(symbols, *, start_time, **_):
        symbol, = symbols
        start = start_time.date()
        requests.append((symbol, start))
        if symbol == missing:
            return pl.DataFrame()
        return pl.concat([bars(symbol).with_columns(pl.lit(start).alias("date")), bars(symbol)])

    monkeypatch.setattr(provider, "get_daily", fetch)
    store = DataStore(tmp_path)
    repo = KlineRepository(store)
    try:
        repo.append_index_daily(bars(returning).with_columns(pl.lit(old).alias("date")))
        end = datetime.combine(DAY, datetime.min.time())
        assert index_sync.sync_abnormal_benchmarks(repo, CapabilitySet({}), end_date=end) == 4
        assert requests == [(returning, first_window), (returning, old), (new, first_window), (missing, first_window)]
        saved = pl.read_parquet(tmp_path / f"kline_index_daily/date={DAY}/part.parquet")
        assert set(saved["symbol"]) == {returning, new}

        requests.clear()
        index_sync.sync_abnormal_benchmarks(repo, CapabilitySet({}), end_date=end, override_start=old)
        assert requests == [(symbol, old) for symbol in ABNORMAL_BENCHMARK_NAMES]
    finally:
        store.db.close()
