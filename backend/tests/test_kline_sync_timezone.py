"""分钟采集使用北京交易时段，供应商接收的毫秒时间戳与服务器本地时区无关。"""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.services import kline_sync
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet


def _capture_minute_window(monkeypatch, tmp_path, local_dt: datetime | None, **kwargs) -> dict:
    """桩掉 sync_and_persist_minute 的外部依赖, 只截获传给取数层的时间窗口。

    local_dt 模拟 kline_minute 里的极值 (落盘口径为北京墙钟 naive)。
    """
    captured: dict = {}

    def _fake_sync_minute_batch(symbols, **call_kwargs):
        captured.update(call_kwargs)
        return pl.DataFrame()

    monkeypatch.setattr(kline_sync.preferences, "get_minute_data_provider", lambda: "tickflow")
    monkeypatch.setattr(kline_sync.preferences, "get_minute_sync_segment_days", lambda: 20)
    monkeypatch.setattr(kline_sync, "_cleanup_null_datetime_minute", lambda repo: None)
    monkeypatch.setattr(kline_sync, "_migrate_symbol_to_date_partition", lambda repo: None)
    monkeypatch.setattr(kline_sync, "resolve_limit", lambda *a, **kw: SimpleNamespace(batch=100, rpm=30))
    monkeypatch.setattr(kline_sync, "sync_minute_batch", _fake_sync_minute_batch)

    repo = MagicMock()
    repo.store.data_dir = tmp_path
    repo.execute_one = lambda sql: (local_dt,)
    kline_sync.sync_and_persist_minute(
        ["600000.SH"],
        repo,
        CapabilitySet({Cap.KLINE_MINUTE_BATCH: CapabilityLimits()}),
        **kwargs,
    )
    return captured


def test_sync_and_persist_minute_incremental_window_is_beijing_wall_clock(monkeypatch, tmp_path):
    """增量分钟同步回补最新数据日, 起止点均按北京墙钟解释。

    终点用服务器本地墙钟时, _datetime_to_ms 会把两端按同一本地时区换算 →
    UTC 容器上起点(北京 14:30)反而晚于终点, 一个请求都发不出去, 分钟 K 永远
    停在首次拉取的位置。
    """
    local_latest = datetime(2026, 8, 14, 14, 30)  # 本地最新分钟 K: 北京墙钟 naive

    captured = _capture_minute_window(monkeypatch, tmp_path, local_latest)
    start, end = captured["start_time"], captured["end_time"]

    assert start.utcoffset() == timedelta(hours=8)
    assert end.utcoffset() == timedelta(hours=8)
    assert start < end
    assert datetime.fromtimestamp(
        kline_sync._datetime_to_ms(start) / 1000, tz=CN_TZ
    ) == datetime(2026, 8, 14, tzinfo=CN_TZ)


def test_initial_minute_sync_keeps_calendar_day_lookback(monkeypatch, tmp_path):
    now = datetime(2026, 10, 20, 23, tzinfo=CN_TZ)
    monkeypatch.setattr(kline_sync, "cn_now", lambda: now)

    captured = _capture_minute_window(monkeypatch, tmp_path, None, days=3)

    assert captured["start_time"] == now.replace(hour=0) - timedelta(days=3)
    assert captured["end_time"] == now


def test_forced_minute_sync_keeps_full_lookback(monkeypatch, tmp_path):
    now = datetime(2026, 10, 20, 23, tzinfo=CN_TZ)
    monkeypatch.setattr(kline_sync, "cn_now", lambda: now)

    captured = _capture_minute_window(
        monkeypatch, tmp_path, datetime(2026, 10, 20, 14, 59),
        days=3, force_full_days=True,
    )

    assert captured["start_time"] == now.replace(hour=0) - timedelta(days=int(3 * 7 / 5) + 5)
    assert captured["end_time"] == now


def test_initial_minute_extension_keeps_trading_day_estimate(monkeypatch, tmp_path):
    now = datetime(2026, 10, 20, 23, tzinfo=CN_TZ)
    monkeypatch.setattr(kline_sync, "cn_now", lambda: now)

    captured = _capture_minute_window(
        monkeypatch, tmp_path, None, days=5, extend_backward=True,
    )

    assert captured["start_time"] == now.replace(hour=0) - timedelta(days=7)
    assert captured["end_time"] == now


def test_sync_and_persist_minute_extend_backward_window_is_beijing_wall_clock(monkeypatch, tmp_path):
    """向前扩展: 终点取自本地最早分钟 K 的北京墙钟, 同样不能被服务器时区重解释。"""
    local_earliest = datetime(2026, 8, 14, 9, 30)

    captured = _capture_minute_window(
        monkeypatch, tmp_path, local_earliest, days=5, extend_backward=True,
    )
    start, end = captured["start_time"], captured["end_time"]

    assert start.utcoffset() == timedelta(hours=8)
    assert end.utcoffset() == timedelta(hours=8)
    assert end.replace(hour=0, minute=0) - start == timedelta(days=7)  # 5 交易日 x 7/5
    assert datetime.fromtimestamp(
        kline_sync._datetime_to_ms(end) / 1000, tz=CN_TZ
    ) == local_earliest.replace(tzinfo=CN_TZ)


@pytest.fixture
def sdk_windows(monkeypatch):
    """在 UTC 主机环境观察发给 SDK 的实际窗口。"""
    windows: list[tuple[datetime, datetime]] = []

    class _FakeKlines:
        @staticmethod
        def batch(symbols, period, start_time=None, end_time=None, **kwargs):
            windows.append((
                datetime.fromtimestamp(start_time / 1000, tz=CN_TZ),
                datetime.fromtimestamp(end_time / 1000, tz=CN_TZ),
            ))
            return []

    class _FakeClient:
        klines = _FakeKlines

    monkeypatch.setattr(kline_sync.preferences, "get_minute_data_provider", lambda: "tickflow")
    monkeypatch.setattr(kline_sync, "get_client", lambda: _FakeClient())
    try:
        with monkeypatch.context() as clock:
            clock.setenv("TZ", "UTC")
            time.tzset()
            yield windows
    finally:
        time.tzset()


def test_sync_minute_batch_naive_window_is_beijing_wall_clock(sdk_windows):
    """naive 窗口按北京墙钟解释 (分钟 K 的落盘与接口口径), 不随服务器本地时区漂移。"""

    kline_sync.sync_minute_batch(
        ["600000.SH"],
        start_time=datetime(2026, 8, 14, 9, 25),
        end_time=datetime(2026, 8, 14, 15, 5),
    )

    assert sdk_windows == [(
        datetime(2026, 8, 14, 9, 25, tzinfo=CN_TZ),
        datetime(2026, 8, 14, 15, 5, tzinfo=CN_TZ),
    )]


def test_explicit_minute_collection_window_is_beijing_wall_clock(monkeypatch, tmp_path, sdk_windows):
    """显式采集沿本地日历构造北京时间窗口，服务器时区不改变供应商请求。"""
    from app.services import ordinary_minute
    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore(tmp_path))
    monkeypatch.setattr(repo, 'resolve_asset_type', lambda symbol: 'stock')
    monkeypatch.setattr(ordinary_minute, 'cn_now', lambda: datetime(2026, 8, 14, 15, tzinfo=CN_TZ))
    monkeypatch.setattr(ordinary_minute.trading_day, 'calendar_status', lambda root: {'days': ['2026-08-14']})
    try:
        ordinary_minute.sync_symbol_minutes(repo, CapabilitySet({Cap.KLINE_MINUTE_BATCH: CapabilityLimits()}), '600000.SH', 1)
    finally:
        repo.db.close()
    assert sdk_windows == [(datetime(2026, 8, 14, 9, 30, tzinfo=CN_TZ), datetime(2026, 8, 14, 15, tzinfo=CN_TZ))]
