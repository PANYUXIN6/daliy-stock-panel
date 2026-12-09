"""显式数据任务的共享发布、冲突和取消边界。"""
import asyncio
from datetime import date, datetime
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest
from fastapi import HTTPException

from app.api import kline, pipeline
from app.services import financial_sync, ordinary_minute, pipeline_jobs, preferences, shared_runtime
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    store = pipeline_jobs.JobStore(store_dir=tmp_path / 'jobs')
    monkeypatch.setattr(pipeline_jobs, 'job_store', store)
    monkeypatch.setattr(pipeline, 'job_store', store)
    monkeypatch.setattr(pipeline_jobs, '_run_slot_owner', None)
    monkeypatch.setattr(pipeline_jobs, '_CANCEL_FLAGS', {})
    return store


async def terminal(store, job_id):
    async with asyncio.timeout(3):
        while store.get(job_id)['status'] in {'pending', 'running'}:
            await asyncio.sleep(.005)
    return store.get(job_id)


@pytest.mark.asyncio
async def test_full_market_minute_publishes_to_existing_reader(tmp_path, monkeypatch, jobs):
    writer = KlineRepository(DataStore(tmp_path))
    reader = KlineRepository(DataStore(tmp_path))
    capset = CapabilitySet({Cap.KLINE_MINUTE_BATCH: CapabilityLimits()})
    monkeypatch.setattr('app.tickflow.pools.get_pool', lambda name: ['600000.SH', '000001.SH'])
    day = date(2026, 10, 9)
    calls = []

    def collect(symbols, repo, capset, **kwargs):
        assert ordinary_minute.MINUTE_COLLECTION_LOCK.locked()
        assert symbols == ['600000.SH']
        frame = pl.DataFrame({'symbol': symbols, 'datetime': [datetime(2026, 10, 9, 10)], 'close': [12.]})
        return kline.kline_sync._write_minute_partition(frame, repo.store.data_dir / 'kline_minute')

    def publish(root, datasets):
        calls.append(datasets)
        shared_runtime.refresh_web_data(SimpleNamespace(repo=reader, quote_service=Mock()), datasets)

    monkeypatch.setattr(kline.kline_sync, 'sync_and_persist_minute', collect)
    monkeypatch.setattr(shared_runtime, 'publish_data_update', publish)
    try:
        assert reader.get_minute('600000.SH', day).is_empty()
        result = await kline.trigger_minute_sync(writer, capset, override_days=3)
        assert (await terminal(jobs, result['job_id']))['status'] == 'succeeded'
        assert calls == [['minute']]
        assert reader.get_minute('600000.SH', day)['close'].to_list() == [12.]
    finally:
        writer.db.close()
        reader.db.close()


@pytest.mark.asyncio
async def test_full_market_minute_rejects_other_active_job(jobs):
    jobs.create(request_key='financial:all')
    capset = CapabilitySet({Cap.KLINE_MINUTE_BATCH: CapabilityLimits()})
    with pytest.raises(HTTPException) as exc:
        await kline.trigger_minute_sync(None, capset)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["days", "source"])
async def test_minute_batch_keeps_submitted_days_and_records_stable_source(tmp_path, monkeypatch, jobs, change):
    writer = KlineRepository(DataStore(tmp_path))
    capset = CapabilitySet({Cap.KLINE_MINUTE_BATCH: CapabilityLimits()})
    settings = {"minute_sync_days": 3}
    provider = ["tickflow"]
    entered, release = Event(), Event()
    original = pipeline_jobs.run_with_capacity
    collected = []
    monkeypatch.setattr(preferences, "load", lambda: settings)
    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: provider[0])
    monkeypatch.setattr("app.tickflow.pools.get_pool", lambda name: ["600000.SH"])
    monkeypatch.setattr(shared_runtime, "publish_data_update", lambda *args: None)

    def queued(job_id, run):
        entered.set()
        assert release.wait(3)
        return original(job_id, run)

    def collect(symbols, repo, capset, **kwargs):
        collected.append(kwargs["days"])
        return 10

    monkeypatch.setattr(pipeline_jobs, "run_with_capacity", queued)
    monkeypatch.setattr(kline.kline_sync, "sync_and_persist_minute", collect)
    try:
        result = await kline.trigger_minute_sync(writer, capset)
        assert await asyncio.to_thread(entered.wait, 2)
        if change == "days":
            settings["minute_sync_days"] = 10
        else:
            provider[0] = "fuyao"
        release.set()
        job = await terminal(jobs, result["job_id"])
        assert job["status"] == "succeeded" and job["request_key"] == "minute_batch:None:False"
        assert collected == [3]
        if change == "days":
            assert job["result"]["collection_context"] == {
                "provider": "tickflow", "asset_type": "stock", "days": 3, "extend_backward": False,
            }
        else:
            assert "collection_context" not in job["result"]
    finally:
        release.set()
        await terminal(jobs, result["job_id"])
        writer.db.close()


@pytest.mark.asyncio
async def test_scheduler_only_restores_income_and_rejects_legacy_table_entry(tmp_path, monkeypatch):
    from app.services import preferences

    monkeypatch.setattr(preferences, 'get_financial_sync_times', lambda: {
        'income': '2026-10-16T04:00:00Z', 'metrics': '2026-10-16T05:00:00Z',
    })
    scheduler = financial_sync.FinancialScheduler()
    scheduler.start(tmp_path, CapabilitySet({Cap.FINANCIAL: CapabilityLimits()}))
    assert scheduler.last_sync == {'income': '2026-10-16T04:00:00Z'}
    with pytest.raises(ValueError, match='仅支持利润表'):
        scheduler._run_body('metrics')


def test_partial_financial_write_reaches_two_readers(tmp_path, monkeypatch):
    from app.services.events import EventBus

    readers = [KlineRepository(DataStore(tmp_path)) for _ in range(2)]
    events = EventBus()
    monkeypatch.setattr(shared_runtime, "runtime_bus", events)
    subscriptions = [events.subscribe() for _ in readers]
    frame = pl.DataFrame({'symbol': ['600000.SH'], 'period_end': ['2026-06-30'], 'net_income': [12.5]})
    try:
        financial_sync._write_table('income', frame, tmp_path)
        for reader, subscription in zip(readers, subscriptions, strict=True):
            event = subscription.get_nowait()
            assert event['type'] == 'data_updated'
            assert event['data']['datasets'] == ['financials']
            shared_runtime.refresh_web_data(SimpleNamespace(repo=reader, quote_service=Mock()), event['data']['datasets'])
            assert reader.db.execute('SELECT net_income FROM financials_income').fetchall() == [(12.5,)]
        assert financial_sync.get_financial_df(tmp_path, 'income')['net_income'].to_list() == [12.5]
        assert financial_sync.get_financial_df(tmp_path, 'metrics').is_empty()
    finally:
        for reader in readers:
            reader.db.close()


def test_unified_minute_view_contains_all_asset_directories(tmp_path):
    for asset, symbol in [('stock', '600000.SH'), ('etf', '510300.SH'), ('index', '000001.SH')]:
        directory = 'kline_minute' if asset == 'stock' else f'kline_{asset}_minute'
        frame = pl.DataFrame({
            'symbol': [symbol], 'datetime': [datetime(2026, 10, 9, 10)],
            'open': [12.], 'high': [12.], 'low': [12.], 'close': [12.],
            'volume': [100.], 'amount': [1200.],
        })
        kline.kline_sync._write_minute_partition(frame, tmp_path / directory)
    store = DataStore(tmp_path)
    try:
        assert set(store.db.execute('SELECT symbol, asset_type FROM kline_minute_all').fetchall()) == {
            ('600000.SH', 'stock'), ('510300.SH', 'etf'), ('000001.SH', 'index'),
        }
    finally:
        store.db.close()
