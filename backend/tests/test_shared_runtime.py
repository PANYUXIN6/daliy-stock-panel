from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest

from app.services.ai_capacity import limited_ai
from app.services.pipeline_jobs import JobBusyError, JobStore
from app.services.shared_runtime import QuoteMirror, publish_quotes
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository

pytestmark = pytest.mark.usefixtures("private_owner")


def test_evening_record_event_preserves_market_snapshot_and_caches():
    from threading import RLock

    from app.services.shared_runtime import refresh_web_data

    snapshot = pl.DataFrame({'symbol': ['000001.SZ'], 'close': [12.5]})
    repo = SimpleNamespace(_lock=RLock(), _enriched_history_cache=snapshot,
                           store=SimpleNamespace(_register_views=lambda: pytest.fail('记录事件不应重载行情视图')))
    state = SimpleNamespace(repo=repo, quote_service=SimpleNamespace(
        load_snapshot=lambda *_: pytest.fail('记录事件不应重新安装行情快照')))
    refresh_web_data(state, ['evening_report_tracking'])
    refresh_web_data(state, ['evening_report', 'evening_report_tracking'])
    assert repo._enriched_history_cache is snapshot


def test_two_web_readers_install_same_persisted_quote_without_recomputation(tmp_path, monkeypatch):
    writer = KlineRepository(DataStore(tmp_path))
    day = date(2026, 10, 9)
    writer.install_shared_snapshot({
        '_enriched_cache': pl.DataFrame({'symbol': ['000001.SZ'], 'close': [12.5], 'date': [day]}),
        '_live_agg_cache': pl.DataFrame({'symbol': ['000001.SZ'], '_prev_consec_up': [2]}),
        '_index_instruments_cache': pl.DataFrame({'symbol': ['000001.SH'], 'name': ['上证指数']}),
        '_etf_instruments_cache': pl.DataFrame({'symbol': ['510300.SH'], 'name': ['沪深300ETF']}),
        '_instruments_cache': pl.DataFrame({'symbol': ['000001.SZ'], 'name': ['平安银行']}),
    }, {'_enriched_cache_date': day.isoformat()})
    source = SimpleNamespace(
        _repo=writer,
        _app_state=SimpleNamespace(capabilities=CapabilitySet({Cap.INTRADAY: CapabilityLimits()})),
        status=lambda: {'symbol_count': 1, 'interval_s': 30, 'last_fetch_ms': 123},
        get_index_quotes=lambda: pl.DataFrame({'symbol': ['000001.SH'], 'last_price': [3000.0]}),
    )
    publish_quotes(source)
    for _ in range(2):
        reader = KlineRepository(DataStore(tmp_path))
        reader._index_symbol_set_cache = {'obsolete'}
        reader._etf_symbol_set_cache = {'obsolete'}
        reader._name_map_cache = {'obsolete': 'old'}
        monkeypatch.setattr(reader, '_refresh_enriched', lambda: pytest.fail('历史重算'))
        state = SimpleNamespace()
        mirror = QuoteMirror(reader)
        assert mirror.load_snapshot(state)
        frame, received_day = mirror.get_enriched_today()
        assert received_day == day
        assert frame['close'].to_list() == [12.5]
        assert mirror.get_index_quotes()['last_price'].to_list() == [3000.0]
        assert '000001.SH' in reader.get_index_symbol_set()
        assert 'obsolete' not in reader.get_index_symbol_set()
        assert reader.get_etf_symbol_set() == {'510300.SH'}
        assert reader.get_name_map()['000001.SZ'] == '平安银行'
        assert state.capabilities.has(Cap.INTRADAY)
        assert reader.enriched_ready is True
        assert reader._live_agg_cache is not None and reader._live_agg_cache.is_empty()
        reader.db.close()
    writer.db.close()


def test_slim_quotes_zip_drops_live_agg_and_splits_instruments_snapshot(tmp_path, monkeypatch):
    import json
    import zipfile

    from app.services.shared_runtime import _directory, publish_instruments

    writer = KlineRepository(DataStore(tmp_path))
    day = date(2026, 10, 9)
    writer.install_shared_snapshot({
        '_enriched_cache': pl.DataFrame({'symbol': ['000001.SZ'], 'close': [12.5], 'date': [day]}),
        '_live_agg_cache': pl.DataFrame({'symbol': ['000001.SZ'], '_prev_consec_up': [2]}),
        '_etf_live_agg_cache': pl.DataFrame({'symbol': ['510300.SH'], '_prev_consec_up': [1]}),
        '_instruments_cache': pl.DataFrame({'symbol': ['000001.SZ'], 'name': ['平安银行']}),
        '_index_instruments_cache': pl.DataFrame({'symbol': ['000001.SH'], 'name': ['上证指数']}),
        '_etf_instruments_cache': pl.DataFrame({'symbol': ['510300.SH'], 'name': ['沪深300ETF']}),
    }, {'_enriched_cache_date': day.isoformat(), '_live_agg_cache_date': day.isoformat()})
    source = SimpleNamespace(
        _repo=writer,
        _app_state=SimpleNamespace(capabilities=CapabilitySet()),
        status=lambda: {'symbol_count': 1, 'interval_s': 30, 'last_fetch_ms': 123},
        get_index_quotes=lambda: pl.DataFrame({'symbol': ['000001.SH'], 'last_price': [3000.0]}),
    )
    publish_quotes(source)
    runtime_dir = _directory(tmp_path)
    quotes_zip = runtime_dir / 'quotes.zip'
    inst_zip = runtime_dir / 'instruments.zip'
    assert quotes_zip.exists() and inst_zip.exists()

    with zipfile.ZipFile(quotes_zip) as zf:
        names = set(zf.namelist())
        meta = json.loads(zf.read('metadata.json'))
    assert '_live_agg_cache.arrow' not in names
    assert '_etf_live_agg_cache.arrow' not in names
    assert '_instruments_cache.arrow' not in names
    assert '_index_instruments_cache.arrow' not in names
    assert '_etf_instruments_cache.arrow' not in names
    assert '_live_agg_cache_date' not in meta['dates']
    assert '_etf_live_agg_cache_date' not in meta['dates']

    # 维表未变更时，再次 publish_quotes 不重写 instruments.zip
    stat_before = inst_zip.stat()
    publish_quotes(source)
    stat_after = inst_zip.stat()
    assert (stat_before.st_ino, stat_before.st_mtime_ns) == (stat_after.st_ino, stat_after.st_mtime_ns)

    # 网页端首次加载读取 instruments.zip；稳态重拉跳过 instruments.zip
    reader = KlineRepository(DataStore(tmp_path))
    state = SimpleNamespace()
    mirror = QuoteMirror(reader)
    assert mirror.load_snapshot(state)
    assert reader.enriched_ready is True
    assert reader._live_agg_cache is not None and reader._live_agg_cache.is_empty()
    assert reader.get_name_map()['000001.SZ'] == '平安银行'

    opened: list[str] = []
    real_zip = zipfile.ZipFile

    def tracking_zip(file, *args, **kwargs):
        opened.append(str(file))
        return real_zip(file, *args, **kwargs)

    monkeypatch.setattr(zipfile, 'ZipFile', tracking_zip)
    assert mirror.load_snapshot(state)
    assert all(not p.endswith('instruments.zip') for p in opened)

    # 维表实际更新后重新发布 instruments.zip，网页端感知并重载
    writer.install_shared_snapshot({
        '_instruments_cache': pl.DataFrame({'symbol': ['000001.SZ', '600000.SH'], 'name': ['平安银行', '浦发银行']}),
    }, {})
    monkeypatch.setattr(zipfile, 'ZipFile', real_zip)
    publish_quotes(source)
    assert mirror.load_snapshot(state)
    assert reader.get_name_map()['600000.SH'] == '浦发银行'

    # 显式 publish_instruments 也能独立生效
    assert publish_instruments(writer) is not None
    reader.db.close()
    writer.db.close()


def test_load_snapshot_backward_compat_legacy_quotes_and_missing_instruments_zip(tmp_path):
    import io
    import json
    import zipfile

    from app.services.shared_runtime import _directory

    runtime_dir = _directory(tmp_path)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    day = date(2026, 10, 9)

    def _arrow(df: pl.DataFrame) -> bytes:
        buf = io.BytesIO()
        df.write_ipc(buf)
        return buf.getvalue()

    # 场景 1: 旧格式 quotes.zip 内嵌 instruments，且无独立 instruments.zip
    with zipfile.ZipFile(runtime_dir / 'quotes.zip', 'w') as zf:
        zf.writestr('metadata.json', json.dumps({
            'status': {'symbol_count': 1, 'interval_s': 30, 'last_fetch_ms': 10},
            'capabilities': {},
            'dates': {'_enriched_cache_date': day.isoformat()},
        }))
        zf.writestr('_enriched_cache.arrow', _arrow(pl.DataFrame({'symbol': ['000001.SZ'], 'close': [10.0], 'date': [day]})))
        zf.writestr('_instruments_cache.arrow', _arrow(pl.DataFrame({'symbol': ['000001.SZ'], 'name': ['旧快照平安']})))
    reader1 = KlineRepository(DataStore(tmp_path))
    state1 = SimpleNamespace()
    assert QuoteMirror(reader1).load_snapshot(state1)
    assert reader1.enriched_ready is True
    assert reader1.get_name_map()['000001.SZ'] == '旧快照平安'
    reader1.db.close()

    # 场景 2: 精简 quotes.zip 但缺少 instruments.zip，回退读取磁盘 parquet
    (tmp_path / 'instruments').mkdir(parents=True, exist_ok=True)
    pl.DataFrame({'symbol': ['600519.SH'], 'name': ['贵州茅台']}).write_parquet(
        tmp_path / 'instruments' / 'instruments.parquet'
    )
    with zipfile.ZipFile(runtime_dir / 'quotes.zip', 'w') as zf:
        zf.writestr('metadata.json', json.dumps({
            'status': {'symbol_count': 1, 'interval_s': 30, 'last_fetch_ms': 20},
            'capabilities': {},
            'dates': {'_enriched_cache_date': day.isoformat()},
            'instruments_version': 'missing-v1',
        }))
        zf.writestr('_enriched_cache.arrow', _arrow(pl.DataFrame({'symbol': ['600519.SH'], 'close': [1500.0], 'date': [day]})))
    reader2 = KlineRepository(DataStore(tmp_path))
    state2 = SimpleNamespace()
    assert QuoteMirror(reader2).load_snapshot(state2)
    assert reader2.enriched_ready is True
    assert reader2.get_name_map()['600519.SH'] == '贵州茅台'
    reader2.db.close()


def test_refresh_web_data_config_calendar_and_depth_updated_invalidations(tmp_path, monkeypatch):
    import json

    from app.api import overview, regime
    from app.services import shared_runtime, trading_day

    overview_calls = 0
    regime_calls = 0

    def hit_overview():
        nonlocal overview_calls
        overview_calls += 1

    def hit_regime():
        nonlocal regime_calls
        regime_calls += 1

    monkeypatch.setattr(overview, 'invalidate_overview_cache', hit_overview)
    monkeypatch.setattr(regime, 'invalidate_regime_cache', hit_regime)

    # config 变更应失效总览与市场环境缓存（如 sentiment_exclude_st），但不触发 DuckDB 视图重建
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        rebuild_views=lambda: pytest.fail('config 变更不应重建 DuckDB 视图'),
    )
    state = SimpleNamespace(
        repo=repo,
        quote_service=SimpleNamespace(load_snapshot=lambda *_: pytest.fail('config 变更不应重载 quotes.zip')),
    )
    shared_runtime.refresh_web_data(state, ['config'])
    assert overview_calls == 1 and regime_calls == 1

    # calendar 变更应刷新 trading_day 缓存并失效箱体缓存
    cal_path = tmp_path / 'calendar' / 'trading_days.json'
    cal_path.parent.mkdir(parents=True, exist_ok=True)
    cal_path.write_text(json.dumps({'start': '2026-10-01', 'end': '2026-10-09', 'days': ['2026-10-09']}), encoding='utf-8')
    assert trading_day.calendar_status(tmp_path)['days'] == ['2026-10-09']
    cal_path.write_text(json.dumps({'start': '2026-10-01', 'end': '2026-10-12', 'days': ['2026-10-09', '2026-10-12']}), encoding='utf-8')
    boxes_cleared = False

    def clear_boxes():
        nonlocal boxes_cleared
        boxes_cleared = True

    repo_cal = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        invalidate_boxes_cache=clear_boxes,
        rebuild_views=lambda: pytest.fail('纯 calendar 变更不应重建 DuckDB 视图'),
    )
    state_cal = SimpleNamespace(
        repo=repo_cal,
        quote_service=SimpleNamespace(load_snapshot=lambda *_: pytest.fail('纯 calendar 变更不应重载 quotes.zip')),
    )
    shared_runtime.refresh_web_data(state_cal, ['calendar'])
    assert boxes_cleared is True
    assert trading_day.calendar_status(tmp_path)['days'] == ['2026-10-09', '2026-10-12']
    assert overview_calls == 2 and regime_calls == 2

    # bridge_events 收到 depth_updated 时应先 load_snapshot 再失效 overview 缓存
    events_order: list[str] = []

    class _FakeResponse:
        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield 'event: depth_updated'
            yield 'data: {}'
            yield ''
            raise asyncio.CancelledError()

    class _FakeStreamCtx:
        async def __aenter__(self):
            return _FakeResponse()

        async def __aexit__(self, *args):
            return False

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return _FakeStreamCtx()

    monkeypatch.setattr(shared_runtime.httpx, 'AsyncClient', _FakeClient)
    monkeypatch.setattr('app.services.internal_auth.credential', lambda _d: 'secret')
    monkeypatch.setattr(overview, 'invalidate_overview_cache', lambda: events_order.append('invalidate_overview'))

    app = SimpleNamespace(
        state=SimpleNamespace(
            repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
            quote_service=SimpleNamespace(
                load_snapshot=lambda _s: events_order.append('load_snapshot') or True,
                dispatch=lambda ev, _p: events_order.append(f'dispatch:{ev}'),
            ),
            collector_connected=False,
            collector_last_event_at=None,
        ),
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(shared_runtime.bridge_events(app, 'http://collector'))
    assert events_order == ['load_snapshot', 'invalidate_overview', 'dispatch:depth_updated']


def test_web_job_store_reopen_never_recovers_collectors_running_job(tmp_path):
    owner = JobStore(store_dir=tmp_path)
    job_id, _ = owner.create(timeout_s=30, request_key='minute:000001.SZ')
    owner.start(job_id)
    reader = JobStore(store_dir=tmp_path, recover=False)
    assert reader.get(job_id)['status'] == 'running'
    owner.progress(job_id, 'minute', 50, '正在保存')
    assert owner.get(job_id)['progress'] == 50
    with pytest.raises(JobBusyError):
        owner.create(request_key='financial:metrics')
    assert owner.create(request_key='minute:000001.SZ') == (job_id, False)
    owner.succeed(job_id, {'rows': 1})
    assert reader.get(job_id)['status'] == 'succeeded'


def test_ai_stream_close_and_cancel_release_capacity(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, 'ai_max_concurrent', 1)

    @limited_ai
    async def stream():
        yield 'first'
        await asyncio.Event().wait()

    @limited_ai
    async def once():
        return 'done'

    async def exercise():
        generator = stream()
        assert await anext(generator) == 'first'
        pending = asyncio.create_task(once())
        await asyncio.sleep(0.06)
        assert not pending.done()
        await generator.aclose()
        assert await asyncio.wait_for(pending, 1) == 'done'
        generator = stream()
        await anext(generator)
        blocked = asyncio.create_task(anext(generator))
        await asyncio.sleep(0)
        blocked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocked
        assert await asyncio.wait_for(once(), 1) == 'done'

    asyncio.run(exercise())
