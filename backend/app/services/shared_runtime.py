"""采集进程发布快照，网页进程通过单条 SSE 连接安装本机结果。"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import json
import logging
import os
import queue
import threading
import time
import uuid
import zipfile
from datetime import date
from pathlib import Path

import httpx
import polars as pl
from fastapi import APIRouter, HTTPException, Request
from sse_starlette.sse import EventSourceResponse

from app.services.events import EventBus
from app.services.fs_utils import atomic_write_text
from app.services.quote_service import QuoteSubscriber
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet

logger = logging.getLogger(__name__)
runtime_bus = EventBus()
_publish_lock = threading.Lock()
_QUOTE_FRAME_FIELDS = (
    '_enriched_cache', '_etf_enriched_cache', '_index_enriched_cache',
)
_INSTRUMENT_FRAME_FIELDS = (
    '_instruments_cache', '_index_instruments_cache', '_etf_instruments_cache',
)
_QUOTE_DATE_FIELDS = (
    '_enriched_cache_date', '_etf_enriched_cache_date', '_index_enriched_cache_date',
)


def _directory(data_dir: Path) -> Path:
    return Path(data_dir) / 'runtime'


def _write_arrow_zip(target: Path, filename: str, metadata: dict, frames: dict[str, pl.DataFrame]) -> None:
    temporary = target / f'{filename}.{os.getpid()}.{uuid.uuid4().hex}.tmp'
    try:
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_STORED) as archive:
            archive.writestr('metadata.json', json.dumps(metadata))
            for key, frame in frames.items():
                output = io.BytesIO()
                frame.write_ipc(output)
                archive.writestr(key + '.arrow', output.getvalue())
        os.replace(temporary, target / filename)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _publish_instruments_locked(repo, target: Path, *, force: bool = False) -> str:
    """仅当维表快照缺失或维表实际更新时，原子发布独立 instruments.zip。"""
    instruments_path = target / 'instruments.zip'
    version = getattr(repo, '_instruments_version', 0)
    raw_frames = tuple(getattr(repo, key, None) for key in _INSTRUMENT_FRAME_FIELDS)
    prev = getattr(repo, '_last_published_instruments', None)
    if (
        not force
        and instruments_path.exists()
        and prev is not None
        and prev[0] == str(target)
        and prev[1] == version
        and all(a is b for a, b in zip(raw_frames, prev[2], strict=True))
    ):
        return prev[3]
    token = uuid.uuid4().hex
    frames = {
        key: frame if frame is not None else pl.DataFrame()
        for key, frame in zip(_INSTRUMENT_FRAME_FIELDS, raw_frames, strict=True)
    }
    _write_arrow_zip(target, 'instruments.zip', {'version': token}, frames)
    repo._last_published_instruments = (str(target), version, raw_frames, token)
    return token


def publish_instruments(repo) -> str | None:
    """显式发布静态维表快照（instruments / index / etf）。"""
    if repo is None:
        return None
    target = _directory(repo.store.data_dir)
    target.mkdir(parents=True, exist_ok=True)
    with _publish_lock:
        return _publish_instruments_locked(repo, target, force=True)


def publish_quotes(quote_service) -> None:
    """原子保存一份精简的实时行情快照；不打包 live_agg，维表仅在变更时独立发布。"""
    repo = quote_service._repo
    if repo is None:
        return
    target = _directory(repo.store.data_dir)
    target.mkdir(parents=True, exist_ok=True)
    with _publish_lock:
        instruments_version = _publish_instruments_locked(repo, target)
        app_state = getattr(quote_service, '_app_state', None)
        capset = getattr(app_state, 'capabilities', CapabilitySet())
        metadata = {
            'status': quote_service.status(),
            'capabilities': capset.to_dict(),
            'dates': {key: str(value) if (value := getattr(repo, key, None)) else None
                      for key in _QUOTE_DATE_FIELDS},
            'instruments_version': instruments_version,
        }
        depth = getattr(app_state, 'depth_service', None)
        if depth is not None:
            with depth._lock:
                metadata['depth'] = {'cache': dict(depth._sealed_cache), 'ready': depth._sealed_ready,
                                     'date': str(depth._sealed_date) if depth._sealed_date else None,
                                     'fetched_at': depth._sealed_fetched_at}
        frames = {key: value if (value := getattr(repo, key, None)) is not None else pl.DataFrame()
                  for key in _QUOTE_FRAME_FIELDS}
        frames['indices'] = quote_service.get_index_quotes()
        _write_arrow_zip(target, 'quotes.zip', metadata, frames)


def publish_runtime_status(app_state) -> None:
    """轻量推送 capabilities 与行情状态元信息，不打包全市场 quotes.zip。"""
    qs = getattr(app_state, 'quote_service', None)
    capset = getattr(app_state, 'capabilities', CapabilitySet())
    if qs is None:
        return
    runtime_bus.publish('runtime_status', {
        'quotes': qs.status(),
        'capabilities': capset.to_dict(),
    }, '*')


def publish_data_update(data_dir: Path, datasets: list[str], *, private: bool = False) -> None:
    """保存更新通知以便重连补读；实时事件使用现有有界总线。"""
    target = _directory(data_dir)
    target.mkdir(parents=True, exist_ok=True)
    payload = {'datasets': sorted(set(datasets)), 'updated_at': time.time_ns()}
    if private:
        from app.services.user_context import current_user
        payload['owner_id'] = current_user().id
    else:
        with _publish_lock:
            atomic_write_text(target / 'data_update.json', json.dumps(payload))
    runtime_bus.publish('data_updated', payload, '*')


class QuoteMirror:
    """仅查询和广播的网页行情接口，不包含供应商或监控执行能力。"""

    def __init__(self, repo) -> None:
        self._repo = repo
        self._status = {'enabled': False, 'running': False, 'symbol_count': 0,
                        'index_symbol_count': 0, 'last_fetch_ms': None,
                        'is_trading_hours': False, 'interval_s': 30}
        self._indices = pl.DataFrame()
        self._subscribers: set[QuoteSubscriber] = set()
        self._lock = threading.Lock()
        self._symbol_count = 0
        self._interval = 30
        self._loaded_instruments_sig: tuple | None = None

    def status(self) -> dict:
        result = dict(self._status)
        stamp = result.get('last_fetch_ms')
        result['quote_age_ms'] = max(0, time.time() * 1000 - stamp) if stamp else None
        return result

    def get_index_quotes(self, symbols=None) -> pl.DataFrame:
        frame = self._indices
        return frame.filter(pl.col('symbol').is_in(symbols)) if symbols and not frame.is_empty() else frame

    def get_enriched_today(self) -> tuple[pl.DataFrame, date | None]:
        return self._repo.get_enriched_latest()

    def get_quotes_compat(self) -> pl.DataFrame:
        from app.services.quote_service import QuoteService
        return QuoteService.get_quotes_compat(self)

    def subscribe(self) -> QuoteSubscriber:
        subscriber = QuoteSubscriber()
        from app.services.user_context import current_user
        subscriber.owner_id = current_user().id
        with self._lock:
            self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def dispatch(self, event: str, payload: dict) -> None:
        with self._lock:
            subscribers = tuple(self._subscribers)
        for subscriber in subscribers:
            if (event in {'strategy_alert', 'strategy_results_updated'}
                    and payload.get('owner_id') != getattr(subscriber, 'owner_id', None)):
                continue
            if event == 'quotes_updated':
                subscriber.notify_quote()
            elif event == 'strategy_results_updated':
                subscriber.notify_strategy_results()
            elif event == 'depth_updated':
                subscriber.notify_depth()
            elif event == 'strategy_alert':
                subscriber.push_alerts(payload.get('alerts', []))
        if event == 'data_updated':
            runtime_bus.publish(event, payload, '*')

    def _load_instruments_snapshot(
        self, frames: dict[str, pl.DataFrame], metadata: dict,
    ) -> None:
        """按需安装独立 instruments.zip；缺失时兼容旧版内嵌于 quotes.zip 的维表。"""
        instruments_path = _directory(self._repo.store.data_dir) / 'instruments.zip'
        if not instruments_path.exists():
            self._loaded_instruments_sig = None
            return
        try:
            st = instruments_path.stat()
        except FileNotFoundError:
            self._loaded_instruments_sig = None
            return
        inst_sig = (metadata.get('instruments_version'), st.st_mtime_ns, st.st_size)
        missing_local = any(getattr(self._repo, k, None) is None for k in _INSTRUMENT_FRAME_FIELDS)
        if self._loaded_instruments_sig == inst_sig and not missing_local:
            for key in _INSTRUMENT_FRAME_FIELDS:
                frames.pop(key, None)
            return
        try:
            with zipfile.ZipFile(instruments_path) as archive:
                for name in archive.namelist():
                    if name.endswith('.arrow'):
                        key = name[:-6]
                        if key in _INSTRUMENT_FRAME_FIELDS:
                            frames[key] = pl.read_ipc(io.BytesIO(archive.read(name)))
            self._loaded_instruments_sig = inst_sig
        except FileNotFoundError:
            self._loaded_instruments_sig = None

    def load_snapshot(self, state) -> bool:
        path = _directory(self._repo.store.data_dir) / 'quotes.zip'
        if not path.exists():
            return False
        with zipfile.ZipFile(path) as archive:
            metadata = json.loads(archive.read('metadata.json'))
            frames = {name[:-6]: pl.read_ipc(io.BytesIO(archive.read(name)))
                      for name in archive.namelist() if name.endswith('.arrow')}
        self._indices = frames.pop('indices', pl.DataFrame())
        # 网页进程不调用 get_live_agg()；安装空表以保持 repo.enriched_ready 契约成立。
        frames['_live_agg_cache'] = pl.DataFrame()
        frames['_etf_live_agg_cache'] = pl.DataFrame()
        self._load_instruments_snapshot(frames, metadata)
        dates = {
            key: value
            for key, value in metadata['dates'].items()
            if key in _QUOTE_DATE_FIELDS
        }
        dates_changed = any(
            str(getattr(self._repo, key, None)) != str(value)
            for key, value in dates.items()
        )
        if dates_changed:
            if hasattr(self._repo, 'rebuild_views'):
                self._repo.rebuild_views()
            else:
                with self._repo._lock:
                    self._repo.store._register_views()
        self._repo.install_shared_snapshot(frames, dates)
        depth = getattr(state, 'depth_service', None)
        saved_depth = metadata.get('depth')
        if depth is not None and saved_depth:
            with depth._lock:
                depth._sealed_cache = saved_depth['cache']
                depth._sealed_ready = saved_depth['ready']
                depth._sealed_date = date.fromisoformat(saved_depth['date']) if saved_depth['date'] else None
                age = max(0, time.time() - saved_depth['fetched_at'])
                depth._sealed_fetched_ts = time.perf_counter() - age
        self._status = metadata['status']
        self._symbol_count = self._status.get('symbol_count', 0)
        self._interval = self._status.get('interval_s', 30)
        state.capabilities = CapabilitySet({Cap(key): CapabilityLimits(**value)
                                           for key, value in metadata['capabilities'].items()})
        state.indicators_ready = True
        return True


def _call_optional_invalidator(module_name: str, attr_name: str) -> None:
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name or (exc.name and module_name.startswith(exc.name + '.')):
            return
        raise
    fn = getattr(module, attr_name, None)
    if callable(fn):
        fn()


def refresh_web_data(state, datasets: list[str]) -> None:
    """刷新文件视图和相关缓存；行情热路径只安装已经计算好的最新日快照。"""
    dataset_set = set(datasets)
    if datasets and dataset_set <= {"evening_report", "evening_report_tracking", "config", "review"}:
        # 晚报与复盘/记忆卡直读原子归档；config/个人写操作不改变行情 parquet 与 DuckDB 视图。
        # 但全局 config 可能切换 sentiment_exclude_st 等统计口径，须失效总览与市场环境缓存。
        if "config" in dataset_set:
            from app.api.overview import invalidate_overview_cache
            from app.api.regime import invalidate_regime_cache

            invalidate_overview_cache()
            invalidate_regime_cache()
        return
    from app.api.data import invalidate_data_cache
    from app.api.ext_data import invalidate_dimension_intraday_cache
    from app.api.overview import invalidate_overview_cache
    from app.api.regime import invalidate_regime_cache
    from app.services.screener import ScreenerService

    repo = state.repo
    if not datasets or any(name in {'calendar', 'pipeline', 'all'} for name in datasets):
        from app.services.trading_day import calendar_status, invalidate_calendar_cache

        invalidate_calendar_cache(repo.store.data_dir)
        calendar_status(repo.store.data_dir)
        if hasattr(repo, 'invalidate_boxes_cache'):
            repo.invalidate_boxes_cache()
    if dataset_set == {'calendar'}:
        invalidate_data_cache()
        invalidate_overview_cache()
        invalidate_regime_cache()
        _call_optional_invalidator('app.services.index_wave_regime', 'invalidate_index_wave_cache')
        _call_optional_invalidator('app.services.index_quotes_fallback', 'invalidate_index_fallback_cache')
        return

    if hasattr(repo, 'rebuild_views'):
        repo.rebuild_views()
    else:
        with repo._lock:
            repo.store._register_views()
    if any(name in {'daily', 'enriched', 'pipeline', 'all'} for name in datasets):
        repo._enriched_history_cache = None
        repo._enriched_history_start = None
        repo._enriched_history_generation = None
        if hasattr(repo, 'invalidate_single_stock_cache'):
            repo.invalidate_single_stock_cache()
        ScreenerService.clear_history_cache()
    invalidate_data_cache()
    invalidate_overview_cache()
    invalidate_regime_cache()
    _call_optional_invalidator('app.services.index_wave_regime', 'invalidate_index_wave_cache')
    _call_optional_invalidator('app.services.index_quotes_fallback', 'invalidate_index_fallback_cache')
    if any(name in {'ext_data', 'minute', 'daily', 'pipeline', 'all'} for name in datasets):
        invalidate_dimension_intraday_cache()
    if any(name in {'ext_data', 'pipeline', 'all'} for name in datasets):
        from app.services.rps_rotation import invalidate_cache

        invalidate_cache()
    if (not datasets or any(name in {'instruments', 'pipeline', 'all'} for name in datasets)) and hasattr(
        state.quote_service, '_loaded_instruments_sig'
    ):
        state.quote_service._loaded_instruments_sig = None
    state.quote_service.load_snapshot(state)


async def bridge_events(app, collector_url: str) -> None:
    """每个网页进程唯一连接；断线后重读共享快照，再恢复事件广播。"""
    from app.services.internal_auth import credential
    state = app.state
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=None), trust_env=False) as client:
        while True:
            try:
                async with client.stream('GET', collector_url + '/internal/runtime/events', headers={'X-Internal-Key': credential(state.repo.store.data_dir)}) as response:
                    response.raise_for_status()
                    state.collector_connected = True
                    event = ''
                    data: list[str] = []
                    async for line in response.aiter_lines():
                        if line.startswith('event:'):
                            event = line[6:].strip()
                        elif line.startswith('data:'):
                            data.append(line[5:].strip())
                        elif not line and data:
                            payload = json.loads('\n'.join(data))
                            state.collector_last_event_at = time.time()
                            data.clear()
                            if event == 'hello':
                                await asyncio.to_thread(refresh_web_data, state, ['all'])
                                state.quote_service.dispatch('data_updated', {'datasets': ['all']})
                            elif event == 'quotes_updated':
                                await asyncio.to_thread(state.quote_service.load_snapshot, state)
                                from app.api.overview import invalidate_overview_cache
                                invalidate_overview_cache()
                                state.quote_service.dispatch(event, payload)
                            elif event == 'data_updated':
                                await asyncio.to_thread(refresh_web_data, state, payload['datasets'])
                                state.quote_service.dispatch(event, payload)
                            elif event == 'runtime_status':
                                state.quote_service._status = payload['quotes']
                                state.capabilities = CapabilitySet({
                                    Cap(key): CapabilityLimits(**value)
                                    for key, value in payload['capabilities'].items()
                                })
                            elif event == 'user_deleted':
                                from app.services.user_deletion import forget_user_caches
                                await asyncio.to_thread(
                                    forget_user_caches, state.repo.store.data_dir, payload['user_id'],
                                    state.user_runtimes,
                                )
                            else:
                                if event == 'depth_updated':
                                    await asyncio.to_thread(state.quote_service.load_snapshot, state)
                                    from app.api.overview import invalidate_overview_cache
                                    invalidate_overview_cache()
                                state.quote_service.dispatch(event, payload)
            except asyncio.CancelledError:
                raise
            except (httpx.HTTPError, OSError, ValueError, zipfile.BadZipFile):
                logger.warning('采集事件连接中断，等待重新连接')
            state.collector_connected = False
            await asyncio.sleep(3)


router = APIRouter()


@router.get('/internal/runtime/events')
async def internal_events(request: Request):
    import secrets

    from app.services.internal_auth import credential
    if not secrets.compare_digest(request.headers.get('X-Internal-Key', ''), credential(request.app.state.repo.store.data_dir)):
        raise HTTPException(status_code=403, detail='内部服务凭据无效')
    qs = request.app.state.quote_service
    subscriber = qs.subscribe()
    updates = runtime_bus.subscribe()

    async def stream():
        try:
            await asyncio.to_thread(publish_quotes, qs)
            yield {'event': 'hello', 'data': '{}'}
            next_status = 0.0
            while True:
                snapshot = subscriber.pop()
                events = []
                if time.monotonic() >= next_status:
                    events.append(('runtime_status', {
                        'quotes': qs.status(),
                        'capabilities': request.app.state.capabilities.to_dict(),
                    }))
                    next_status = time.monotonic() + 5
                for flag, event in [('quote_updated', 'quotes_updated'),
                                    ('strategy_results_updated', 'strategy_results_updated'),
                                    ('depth_updated', 'depth_updated')]:
                    if snapshot[flag]:
                        events.append((event, {}))
                if snapshot['alerts']:
                    events.append(('strategy_alert', {'alerts': snapshot['alerts']}))
                while not updates.empty():
                    with contextlib.suppress(queue.Empty):
                        update = updates.get_nowait()
                        events.append((update['type'], update['data']))
                if snapshot['depth_updated']:
                    await asyncio.to_thread(publish_quotes, qs)
                for event, payload in events:
                    yield {'event': event, 'data': json.dumps(payload, ensure_ascii=False)}
                await asyncio.sleep(0.25)
        finally:
            qs.unsubscribe(subscriber)
            runtime_bus.unsubscribe(updates)
    return EventSourceResponse(stream())
