"""自定义分钟数据源路由回归测试。

覆盖频率和资产类型透传、自定义源异常与分钟数据的落盘。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from threading import Lock
from unittest.mock import MagicMock

import httpx
import polars as pl
import pytest

from app.data_providers.custom.config import CustomSourceConfig, DatasetConfig
from app.data_providers.custom.provider import GenericHTTPProvider
from app.services import kline_sync
from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository

# ---------- 辅助 ----------

def _mock_minute_df(symbol: str = "600519.SH") -> pl.DataFrame:
    """构造非空分钟 K df, 用于 mock provider.get_minute 返回值。"""
    return pl.DataFrame({
        "symbol": [symbol],
        "datetime": [datetime(2026, 1, 15, 9, 35, 0)],
        "open": [100.0],
        "high": [101.0],
        "low": [99.5],
        "close": [100.5],
        "volume": [1000.0],
        "amount": [100500.0],
    })


def _setup_custom_provider(monkeypatch, provider: object, has_dataset: bool = True) -> None:
    """统一 mock 自定义分钟源路由前置: preferences + provider_has_dataset + get_provider。

    - preferences.get_minute_data_provider → "mock_src"
    - custom.provider_has_dataset → has_dataset
    - custom.get_provider → provider
    """
    monkeypatch.setattr(
        kline_sync.preferences,
        "get_minute_data_provider",
        lambda: "mock_src",
    )
    monkeypatch.setattr(
        "app.data_providers.custom.provider_has_dataset",
        lambda name, ds: has_dataset,
    )
    monkeypatch.setattr(
        "app.data_providers.custom.get_provider",
        lambda name: provider,
    )


@pytest.mark.parametrize("asset,symbol", [("stock", "600519.SH"), ("etf", "510300.SH"), ("index", "000001.SH")])
def test_sync_minute_batch_uses_selected_provider_for_asset(monkeypatch, asset, symbol):
    provider = MagicMock()
    def minute_rows(symbols, *, asset_type, freq, **kwargs):
        assert (symbols, asset_type, freq) == ([symbol], asset, "1m")
        return _mock_minute_df(symbol)
    provider.get_minute.side_effect = minute_rows
    _setup_custom_provider(monkeypatch, provider)
    tickflow = MagicMock(side_effect=AssertionError("自定义源已有分钟数据"))
    monkeypatch.setattr(kline_sync, "get_client", tickflow)

    result = kline_sync.sync_minute_batch([symbol], asset_type=asset)
    assert result.equals(_mock_minute_df(symbol))
    tickflow.assert_not_called()

def test_custom_and_native_provider_failures_return_empty_bars(monkeypatch):
    mock_provider = MagicMock()
    mock_provider.get_minute.side_effect = httpx.TimeoutException("timeout")
    _setup_custom_provider(monkeypatch, mock_provider, has_dataset=True)

    mock_tf = MagicMock()
    mock_tf.klines.batch.side_effect = httpx.TimeoutException("timeout")
    monkeypatch.setattr(kline_sync, "get_client", lambda: mock_tf)

    df_batch = kline_sync.sync_minute_batch(
        ["600519.SH"],
        start_time=datetime(2026, 1, 15, 9, 25, 0),
        end_time=datetime(2026, 1, 15, 15, 5, 0),
        asset_type="stock",
    )
    assert isinstance(df_batch, pl.DataFrame)
    assert df_batch.is_empty()


def test_missing_dataset_uses_only_available_monitor_permissions(monkeypatch):
    provider = MagicMock()
    _setup_custom_provider(monkeypatch, provider, has_dataset=False)
    sdk = MagicMock()
    sdk.klines.get.return_value = {"timestamp": [1768440900000], "close": [102.0]}
    monkeypatch.setattr(kline_sync, "get_client", lambda: sdk)
    capset = CapabilitySet()
    symbols = ["600519.SH"]
    assert kline_sync.fetch_intraday_monitor_batch(symbols, capset).is_empty()
    sdk.klines.get.assert_not_called()
    capset.grant(Cap.KLINE_MINUTE_BY_SYMBOL)
    result = kline_sync.fetch_intraday_monitor_batch(symbols, capset)
    assert result.select("symbol", "close").rows() == [("600519.SH", 102.0)]
    provider.get_minute.assert_not_called()


def test_on_chunk_done_wrapped_to_3_args(monkeypatch):
    """on_chunk_done 包装: provider 内部以 2 参 (cur, total) 调用 →
    上层 3 参 (cur, total, seg_label) spy 收到 seg_label='custom'。

    设计文档 §2: 保证自定义源路径进度展示不降级 (与 TickFlow 路径 3 参回调对齐)。
    """
    upper_cb = MagicMock(name="upper_3arg_cb")

    def provider_get_minute_side_effect(symbols, *, start_time, end_time,
                                        asset_type, freq, on_chunk_done):
        # 模拟 provider 实现内部以 2 参调用 on_chunk_done

        if on_chunk_done is not None:
            on_chunk_done(1, 3)
        return _mock_minute_df()

    mock_provider = MagicMock()
    mock_provider.get_minute.side_effect = provider_get_minute_side_effect
    _setup_custom_provider(monkeypatch, mock_provider, has_dataset=True)

    df = kline_sync.sync_minute_batch(
        ["600519.SH"], asset_type="stock", on_chunk_done=upper_cb,
    )
    assert df.equals(_mock_minute_df())
    upper_cb.assert_called_once_with(1, 3, "custom")


def test_sync_minute_batch_custom_calls_on_segment(monkeypatch):
    """Issue 1: sync_minute_batch 自定义源成功 + 传了 on_segment →
    调 on_segment(df), 返回空 df (数据已落盘)。
    """
    expected_df = _mock_minute_df()
    mock_provider = MagicMock()
    mock_provider.get_minute.return_value = expected_df
    _setup_custom_provider(monkeypatch, mock_provider, has_dataset=True)

    get_client_spy = MagicMock(name="get_client_spy")
    monkeypatch.setattr(kline_sync, "get_client", get_client_spy)

    on_segment_spy = MagicMock(name="on_segment_spy")
    df = kline_sync.sync_minute_batch(
        ["600519.SH"],
        start_time=datetime(2026, 1, 15, 9, 25, 0),
        end_time=datetime(2026, 1, 15, 15, 5, 0),
        on_segment=on_segment_spy,
        asset_type="stock",
    )

    on_segment_spy.assert_called_once_with(expected_df)
    assert isinstance(df, pl.DataFrame)
    assert df.is_empty()
    get_client_spy.assert_not_called()


def test_sync_minute_batch_custom_empty_df_skips_on_segment(monkeypatch):
    """供应商成功返回空数据时，无需切换数据源或写入空分段。"""
    mock_provider = MagicMock()
    mock_provider.get_minute.return_value = pl.DataFrame()
    _setup_custom_provider(monkeypatch, mock_provider, has_dataset=True)
    tickflow = MagicMock(side_effect=AssertionError("供应商已成功响应"))
    monkeypatch.setattr(kline_sync, "get_client", tickflow)

    on_segment_spy = MagicMock(name="on_segment_spy")
    df = kline_sync.sync_minute_batch(
        ["600519.SH"],
        start_time=datetime(2026, 1, 15, 9, 25, 0),
        end_time=datetime(2026, 1, 15, 15, 5, 0),
        on_segment=on_segment_spy,
        asset_type="stock",
    )

    on_segment_spy.assert_not_called()
    tickflow.assert_not_called()
    assert isinstance(df, pl.DataFrame)
    assert df.is_empty()


def test_sync_and_persist_minute_custom_persists(monkeypatch, tmp_path):
    from app.market_time import CN_TZ

    day = date(2026, 1, 15)
    monkeypatch.setattr(kline_sync, "cn_now", lambda: datetime(2026, 1, 15, 15, 5, tzinfo=CN_TZ))
    repo = KlineRepository(DataStore(tmp_path))
    provider = MagicMock()
    provider.get_minute.return_value = _mock_minute_df()
    _setup_custom_provider(monkeypatch, provider)
    try:
        assert kline_sync.sync_and_persist_minute(["600519.SH"], repo, CapabilitySet()) == 1
        saved = repo.get_minute("600519.SH", day)
        assert saved.select("datetime", "close").rows() == [(datetime(2026, 1, 15, 9, 35), 100.5)]
    finally:
        repo.db.close()

def test_sync_and_persist_minute_holds_repository_write_lock(monkeypatch, tmp_path):
    expected_df = _mock_minute_df()
    mock_provider = MagicMock()
    mock_provider.get_minute.return_value = expected_df
    _setup_custom_provider(monkeypatch, mock_provider, has_dataset=True)

    monkeypatch.setattr(kline_sync, "_cleanup_null_datetime_minute", lambda repo: None)
    monkeypatch.setattr(kline_sync, "_migrate_symbol_to_date_partition", lambda repo: None)
    monkeypatch.setattr(kline_sync, "_latest_minute_datetime", lambda repo: None)
    monkeypatch.setattr(kline_sync, "resolve_limit", lambda *a, **kw: MagicMock(batch=100, rpm=30))
    monkeypatch.setattr(kline_sync.preferences, "get_minute_sync_segment_days", lambda: 20)

    write_lock = Lock()

    def assert_locked(df, minute_dir, on_persist=None):
        assert not write_lock.acquire(blocking=False)
        return df.height

    monkeypatch.setattr(kline_sync, "_write_minute_partition", assert_locked)

    mock_repo = MagicMock()
    mock_repo.store.data_dir = tmp_path
    mock_repo.db.execute = MagicMock()
    mock_repo._write_lock = write_lock

    written = kline_sync.sync_and_persist_minute(
        ["600519.SH"], mock_repo, MagicMock(),
    )

    assert written == expected_df.height


def test_removed_provider_falls_back_only_with_native_permission(monkeypatch, tmp_path):
    from app.services.ordinary_minute import minute_allowed

    _setup_custom_provider(monkeypatch, None)
    # 配置重载可能在能力检查和查找实例之间移除该源。
    monkeypatch.setattr("app.data_providers.custom.get_provider", MagicMock(side_effect=ValueError("removed")))
    capset = CapabilitySet()
    repo = KlineRepository(DataStore(tmp_path))
    try:
        assert not minute_allowed(capset)
        assert kline_sync.sync_and_persist_minute(["600519.SH"], repo, capset) == 0
        capset.grant(Cap.KLINE_MINUTE_BATCH)
        assert kline_sync.intraday_monitor_support(capset)["source"] == "minute_batch"
    finally:
        repo.db.close()

def _make_minute_config(**extra) -> CustomSourceConfig:
    """构造带 minute dataset 的最小 CustomSourceConfig, extra 传给 DatasetConfig。"""
    field_map = {f: f for f in (
        "symbol", "datetime", "open", "high", "low", "close", "volume", "amount"
    )}
    return CustomSourceConfig(
        name="test_src",
        display_name="Test Source",
        datasets={"minute": DatasetConfig(
            url="http://example.com/minute", field_map=field_map, **extra,
        )},
    )


@pytest.mark.parametrize("method,options,expected", [
    ("GET", {"asset_type_param": "asset", "freq_param": "period"}, {"asset": "etf", "period": "1m"}),
    ("POST", {"asset_type_param": "asset", "freq_param": "period"}, {"asset": "etf", "period": "1m"}),
    ("GET", {}, {}),
])
def test_generic_http_minute_sends_configured_fields(monkeypatch, method, options, expected):
    import json

    requests = []
    def capture(client, request, **kwargs):
        requests.append(request)
        return httpx.Response(200, json=[], request=request)
    monkeypatch.setattr(httpx.Client, "send", capture)
    provider = GenericHTTPProvider(_make_minute_config(method=method, **options))
    try:
        provider.get_minute(["510300.SH"], None, None, asset_type="etf", freq="1m")
    finally:
        provider.close()
    request, = requests
    assert request.method == method
    if method == "GET":
        assert dict(request.url.params) == {"symbols": "510300.SH", **expected}
    else:
        assert json.loads(request.content) == {"symbols": ["510300.SH"], **expected}

def test_explicit_index_minute_collection_uses_index_directory(tmp_path, monkeypatch):
    from app.market_time import CN_TZ
    from app.services import ordinary_minute

    repo = KlineRepository(DataStore(tmp_path))
    monkeypatch.setattr(repo, 'resolve_asset_type', lambda symbol: 'index')
    monkeypatch.setattr(ordinary_minute, 'cn_now', lambda: datetime(2026, 1, 15, 10, tzinfo=CN_TZ))
    monkeypatch.setattr(ordinary_minute.trading_day, 'calendar_status', lambda root: {'days': ['2026-01-15']})
    collect = MagicMock(return_value=_mock_minute_df('000001.SH'))
    monkeypatch.setattr(kline_sync, 'sync_minute_batch', collect)
    try:
        result = ordinary_minute.sync_symbol_minutes(repo, CapabilitySet(), '000001.SH', 1)
        assert result['rows'] == 1
        assert collect.call_args.kwargs['asset_type'] == 'index'
        assert repo.get_minute('000001.SH', date(2026, 1, 15), asset_type='index').height == 1
        assert repo.get_minute('000001.SH', date(2026, 1, 15), asset_type='stock').is_empty()
    finally:
        repo.db.close()


def _mock_minute_rows(symbol: str, n: int) -> pl.DataFrame:
    """n 根分钟K (同日递增分钟), 用于构造'部分完整'的本地分区数据。"""
    return pl.DataFrame({
        "symbol": [symbol] * n,
        "datetime": [datetime(2026, 1, 15, 9, 31, 0) + timedelta(minutes=i) for i in range(n)],
        "open": [100.0] * n, "high": [101.0] * n, "low": [99.5] * n, "close": [100.5] * n,
        "volume": [1000.0] * n, "amount": [100500.0] * n,
    })


def test_minute_refresh_is_healthy_requires_recent_round(monkeypatch):
    """is_healthy 三条件: 偏好开 + 线程活 + 最近一轮距现在 ≤ max(2×间隔, 30s)。"""
    import time as time_mod

    from app.services import minute_refresh as mr

    svc = mr.MinuteRefreshService(MagicMock())  # is_healthy 不触达 repo

    monkeypatch.setattr(mr.preferences, "get_minute_refresh_enabled", lambda: True)
    monkeypatch.setattr(mr.preferences, "get_minute_refresh_interval", lambda: 6)
    # 线程未启动 → False
    assert svc.is_healthy() is False

    svc._thread = MagicMock()
    svc._thread.is_alive.return_value = True
    # 无轮次记录 → False
    assert svc.is_healthy() is False

    # 最近一轮在 10s 前 (≤ max(12, 30)) → True
    svc._state.last_round_at = time_mod.time() - 10
    assert svc.is_healthy() is True

    # 最近一轮在 120s 前 (> 30) → False (连续失败不更新 last_round_at, 自动超时)
    svc._state.last_round_at = time_mod.time() - 120
    assert svc.is_healthy() is False

    # 偏好关闭 → False
    monkeypatch.setattr(mr.preferences, "get_minute_refresh_enabled", lambda: False)
    svc._state.last_round_at = time_mod.time() - 10
    assert svc.is_healthy() is False


# ---------- 测试: 分时批量传输压缩 (网络设置开关) ----------


def test_minute_batch_compress_preference_default_and_toggle(monkeypatch):
    """偏好默认开启; 关闭后 getter 立即反映 (逐请求读取, 无缓存)。"""
    from app.services import preferences as prefs

    monkeypatch.setattr(prefs, "load", lambda: {})
    assert prefs.get_minute_batch_compress() is True
    monkeypatch.setattr(prefs, "load", lambda: {"minute_batch_compress": False})
    assert prefs.get_minute_batch_compress() is False


def _compress_mock_env(monkeypatch, *, compress_on, accept="gzip, deflate"):
    from app.services import preferences as prefs

    monkeypatch.setattr(prefs, "get_minute_batch_compress", lambda: compress_on)

    mock_repo = MagicMock()
    mock_repo.get_etf_symbol_set.return_value = set()
    mock_repo.get_minute_batch.return_value = _mock_minute_rows("600519.SH", 100)

    mock_capset = MagicMock()
    mock_capset.has.return_value = True
    mock_capset.limits.return_value = None

    mock_request = MagicMock()
    mock_request.app.state.repo = mock_repo
    mock_request.app.state.capabilities = mock_capset
    mock_request.headers = {"accept-encoding": accept} if accept else {}
    return mock_request


def test_get_minute_batch_gzip_response_when_enabled(monkeypatch):
    """开关开 + 客户端接受 gzip + 响应超阈值 → 返回 gzip Response, 解压后 JSON 完整。"""
    import gzip as gzip_mod

    from fastapi import Response

    from app.api import kline as kline_api

    mock_request = _compress_mock_env(monkeypatch, compress_on=True)
    result = kline_api.get_minute_batch(
        mock_request, {"symbols": ["600519.SH"], "date": "2026-01-15"}
    )
    assert isinstance(result, Response)
    assert result.headers["content-encoding"] == "gzip"
    import json as json_mod
    payload = json_mod.loads(gzip_mod.decompress(result.body))
    assert payload["full_minute_local"] is True
    assert len(payload["data"]["600519.SH"]) > 0


def test_get_minute_batch_plain_when_disabled(monkeypatch):
    """开关关 → 恒返回普通 dict, 不做压缩。"""
    from app.api import kline as kline_api

    mock_request = _compress_mock_env(monkeypatch, compress_on=False)
    result = kline_api.get_minute_batch(
        mock_request, {"symbols": ["600519.SH"], "date": "2026-01-15"}
    )
    assert isinstance(result, dict) and "600519.SH" in result["data"]


def test_get_minute_batch_plain_without_accept_encoding(monkeypatch):
    """开关开但客户端未声明 gzip (如裸 curl) → 尊重协商, 原样返回。"""
    from app.api import kline as kline_api

    mock_request = _compress_mock_env(monkeypatch, compress_on=True, accept=None)
    result = kline_api.get_minute_batch(
        mock_request, {"symbols": ["600519.SH"], "date": "2026-01-15"}
    )
    assert isinstance(result, dict)


# ---------- 测试: 日K批量传输压缩 (与分时独立开关) ----------


def _daily_mock_env(monkeypatch, *, compress_on, accept="gzip, deflate"):
    """构造 get_daily_batch 压缩路径的最小 mock。"""
    from app.services import preferences as prefs

    monkeypatch.setattr(prefs, "get_daily_batch_compress", lambda: compress_on)

    # 20 根日K (date 列), 足以过 1KB 阈值
    n = 20
    daily_df = pl.DataFrame({
        "symbol": ["600519.SH"] * n,
        "date": [date(2026, 1, 1) + timedelta(days=i) for i in range(n)],
        "open": [100.0] * n, "high": [101.0] * n,
        "low": [99.0] * n, "close": [100.5] * n, "volume": [1000.0] * n,
    })
    mock_repo = MagicMock()
    mock_repo.resolve_asset_type.return_value = "stock"
    mock_repo.get_daily_batch.return_value = daily_df

    mock_request = MagicMock()
    mock_request.app.state.repo = mock_repo
    mock_request.headers = {"accept-encoding": accept} if accept else {}
    return mock_request


def test_daily_batch_gzip_when_enabled(monkeypatch):
    """日K压缩开 + 接受 gzip → 压缩 Response, 解压 JSON 完整。"""
    import gzip as gzip_mod
    import json as json_mod

    from fastapi import Response

    from app.api import kline as kline_api

    monkeypatch.setattr(kline_sync.preferences, "get_minute_batch_compress", lambda: False)
    req = _daily_mock_env(monkeypatch, compress_on=True)
    result = kline_api.get_daily_batch(req, {"symbols": ["600519.SH"], "days": 20})
    assert isinstance(result, Response)
    assert result.headers["content-encoding"] == "gzip"
    payload = json_mod.loads(gzip_mod.decompress(result.body))
    assert len(payload["data"]["600519.SH"]) == 20


def test_daily_batch_plain_when_disabled(monkeypatch):
    from app.api import kline as kline_api

    req = _daily_mock_env(monkeypatch, compress_on=False)
    result = kline_api.get_daily_batch(req, {"symbols": ["600519.SH"], "days": 20})
    assert isinstance(result, dict) and "600519.SH" in result["data"]


def test_preferences_parallel_saves_do_not_lose_each_other(tmp_path, monkeypatch):
    """回归: 并行 save 不同键不得互相覆盖 (压缩总开关并行 PUT 两键的竞态)。

    save 是 read-modify-write, 无锁时两线程同时基于旧快照写盘,
    后写者会把先写者的更新覆盖掉。
    """
    import threading

    from app.services import preferences as prefs

    monkeypatch.setattr(prefs, "_path", lambda: tmp_path / "preferences.json")
    prefs._invalidate_cache()
    prefs.save({"minute_batch_compress": True})

    barrier = threading.Barrier(2)

    def write_key(key: str) -> None:
        barrier.wait()  # 尽量同时进入 save
        prefs.save({key: False})

    t1 = threading.Thread(target=write_key, args=("minute_batch_compress",))
    t2 = threading.Thread(target=write_key, args=("daily_batch_compress",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    final = prefs.load()
    assert final["minute_batch_compress"] is False
    assert final["daily_batch_compress"] is False
