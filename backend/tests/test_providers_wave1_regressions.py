"""Wave 1 providers 组高危修复与性能优化回归测试。"""
from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api import analysis as analysis_api
from app.api import ext_data as ext_api
from app.api import financials as financials_api
from app.data_providers.custom import loader as custom_loader
from app.data_providers.custom.config import config_from_dict
from app.market_time import CN_TZ
from app.plugins.fuyao import client as fc
from app.plugins.fuyao import provider as fp
from app.services import (
    depth_service,
    ext_data,
    financial_demand,
    financial_sync,
    index_sync,
    kline_sync,
    minute_adjust,
    minute_refresh,
    preferences,
    quote_service,
    shared_runtime,
)
from app.services.snapshot_cache import SnapshotCache
from app.tickflow.capabilities import CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository


def test_index_commit_warms_history_and_only_overwrites_target_dates(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    sym = "000001.SH"
    start = date(2026, 1, 2)
    days = [start + timedelta(days=i) for i in range(66)]
    hist_df = pl.DataFrame({
        "symbol": [sym] * 65,
        "date": days[:65],
        "open": [3000.0 + i for i in range(65)],
        "high": [3010.0 + i for i in range(65)],
        "low": [2990.0 + i for i in range(65)],
        "close": [3000.0 + i for i in range(65)],
        "volume": [1000.0] * 65,
        "amount": [3_000_000.0] * 65,
    })
    repo.append_index_daily(hist_df)
    old_part = tmp_path / "kline_index_enriched" / f"date={days[0].isoformat()}" / "part.parquet"
    old_part.parent.mkdir(parents=True, exist_ok=True)
    hist_df.head(1).write_parquet(old_part)
    old_bytes = old_part.read_bytes()

    captured_enriched: list[pl.DataFrame] = []
    real_compute = index_sync.compute_enriched

    def spy_compute(df, *args, **kwargs):
        res = real_compute(df, *args, **kwargs)
        captured_enriched.append(res)
        return res

    monkeypatch.setattr(index_sync, "compute_enriched", spy_compute)
    inc = pl.DataFrame({
        "symbol": [sym],
        "date": [days[65]],
        "open": [3065.0],
        "high": [3075.0],
        "low": [3055.0],
        "close": [3065.0],
        "volume": [1000.0],
        "amount": [3_065_000.0],
    })
    try:
        written = index_sync._commit_index_daily_batch(inc, repo)
        assert written == 1
        assert len(captured_enriched) == 1
        assert captured_enriched[0].height == 66
        day66 = captured_enriched[0].filter(pl.col("date") == days[65])
        assert day66["ma20"][0] is not None
        assert day66["ma60"][0] is not None
        # 60 日均线应为 close[6..65] 的均值 = 3000 + (6+65)/2 = 3035.5
        assert abs(float(day66["ma60"][0]) - 3035.5) < 1e-6
        out = pl.read_parquet(
            tmp_path / "kline_index_enriched" / f"date={days[65].isoformat()}" / "part.parquet"
        )
        assert out.height == 1
        # 不应重写非目标历史分区
        assert old_part.read_bytes() == old_bytes
    finally:
        repo.db.close()


def test_ext_write_casts_before_merge_and_normalizes_bse_and_sh_etf(tmp_path, monkeypatch):
    inst_dir = tmp_path / "instruments"
    inst_dir.mkdir(parents=True)
    pl.DataFrame({"code": ["000001"], "symbol": ["000001.SZ"]}).write_parquet(
        inst_dir / "instruments.parquet"
    )
    normalized = ext_data.normalize_symbol(
        pl.Series("symbol", ["830799", "920001", "430047", "510300", "588000", "600519", "000001", "159915"])
    ).to_list()
    assert normalized == [
        "830799.BJ", "920001.BJ", "430047.BJ",
        "510300.SH", "588000.SH", "600519.SH",
        "000001.SZ", "159915.SZ",
    ]

    cfg = ext_data.ExtConfig(
        id="ext_test_merge",
        label="测试合并",
        mode="snapshot",
        fields=[
            ext_data.ExtField(name="symbol", dtype="string", label="代码"),
            ext_data.ExtField(name="score", dtype="float", label="评分"),
            ext_data.ExtField(name="tags", dtype="string", label="标签"),
        ],
    )
    first = pl.DataFrame({"symbol": ["600519.SH"], "score": [12.5], "tags": ["白酒"]})
    ext_data.write_ext_parquet(first, cfg, tmp_path)
    # 新批次 score 为纯整数 Int64 且 tags 为 List → 先 cast 再 diagonal_relaxed 合并，不得覆盖丢失 600519.SH
    second = pl.DataFrame({"symbol": ["000001.SZ"], "score": [10], "tags": [["银行", "金融"]]})
    ext_data.write_ext_parquet(second, cfg, tmp_path)
    saved = pl.read_parquet(tmp_path / "ext_data" / cfg.id / "part.parquet").sort("symbol")
    assert saved["symbol"].to_list() == ["000001.SZ", "600519.SH"]
    assert saved["score"].dtype == pl.Float64
    assert saved.filter(pl.col("symbol") == "000001.SZ")["tags"][0] == "银行;金融"

    calls = 0
    real_lookup = ext_data.build_code_lookup

    def counted_lookup(data_dir):
        nonlocal calls
        calls += 1
        return real_lookup(data_dir)

    monkeypatch.setattr(ext_data, "build_code_lookup", counted_lookup)
    ext_data.rows_to_parquet(
        [{"code": "000001", "score": 8.0, "tags": "银行"}],
        cfg,
        tmp_path,
    )
    assert calls == 1


@pytest.mark.parametrize("raw_basis", [True, False])
def test_dimension_intraday_ex_dividend_day_no_false_crash(tmp_path, raw_basis):
    data_dir = tmp_path / "data"
    cfg = ext_data.ExtConfig(id="ext_gn", label="概念", mode="snapshot", fields=[])
    cfg_dir = data_dir / "ext_data" / "ext_gn"
    cfg_dir.mkdir(parents=True)
    pl.DataFrame({"symbol": ["000001.SZ"], "所属概念": ["AI"]}).write_parquet(cfg_dir / "part.parquet")
    # 昨日原始收盘 20.0；今日 10 送 10（ex_factor=2.0），除权参考价 10.0，今日分钟收盘 10.5（真实 +5%）
    daily_part = data_dir / "kline_daily" / "date=2026-08-27" / "part.parquet"
    daily_part.parent.mkdir(parents=True)
    pl.DataFrame({"symbol": ["000001.SZ"], "close": [20.0]}).write_parquet(daily_part)
    adj_part = data_dir / "adj_factor" / "all.parquet"
    adj_part.parent.mkdir(parents=True)
    pl.DataFrame(
        {"symbol": ["000001.SZ"], "trade_date": [date(2026, 8, 28)], "ex_factor": [2.0]},
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(adj_part)
    minute_part = data_dir / "kline_minute" / "date=2026-08-28" / "part.parquet"
    minute_part.parent.mkdir(parents=True)
    pl.DataFrame(
        {"symbol": ["000001.SZ"], "datetime": [datetime(2026, 8, 28, 9, 31)], "close": [10.5]},
        schema_overrides={"datetime": pl.Datetime("us")},
    ).write_parquet(minute_part)
    if raw_basis:
        minute_adjust.mark_minute_basis_raw(data_dir)
    payload = ext_api._dimension_intraday_compute(cfg, data_dir, "所属概念", "AI", "2026-08-28")
    assert payload["status"] == "ok"
    assert payload["points"][0]["sector"] == 0.05
    assert isinstance(ext_api._DIMENSION_INTRADAY_CACHE, SnapshotCache)


def test_ext_refresh_views_rejects_invalid_ident(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    bad_dir = tmp_path / "ext_data" / "evil"
    bad_dir.mkdir(parents=True)
    (bad_dir / "config.json").write_text(json.dumps({"id": "bad; DROP VIEW kline_daily", "mode": "snapshot"}))
    pl.DataFrame({"symbol": ["000001.SZ"]}).write_parquet(bad_dir / "part.parquet")
    executed: list[str] = []
    real_execute = repo.store.db.execute

    def spy_execute(sql, *args, **kwargs):
        executed.append(sql)
        return real_execute(sql, *args, **kwargs)

    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                repo=SimpleNamespace(
                    store=SimpleNamespace(data_dir=tmp_path, db=SimpleNamespace(execute=spy_execute)),
                    _lock=threading.Lock(),
                    clear_cache=lambda: None,
                    refresh_cache=lambda: None,
                ),
                quote_service=SimpleNamespace(_repo=None),
            )
        )
    )
    try:
        ext_api._refresh_views(req)
        assert not any("DROP VIEW" in sql for sql in executed)
    finally:
        repo.db.close()


def test_financial_prepare_tables_commits_once_per_table_and_cleans_nan(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "get_financial_provider", lambda: "fuyao")
    monkeypatch.setattr(financial_demand, "supported_tables", lambda caps: ["income"])
    monkeypatch.setattr(shared_runtime, "publish_data_update", Mock())

    def fake_fetch(table, symbols, *args, **kwargs):
        sym = symbols[0]
        return pl.DataFrame([{
            "symbol": sym, "source": "fuyao", "period_end": "2026-06-30",
            "net_income": 100.0, "revenue": 1000.0,
        }])

    monkeypatch.setattr(financial_sync, "_fetch_table", fake_fetch)
    write_spy = Mock(wraps=financial_sync._write_table)
    monkeypatch.setattr(financial_sync, "_write_table", write_spy)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    financial_demand.register(repo, CapabilitySet())
    try:
        syms = [f"60000{i}.SH" for i in range(5)]
        frame = pl.DataFrame({"symbol": syms, "date": [date(2026, 9, 1)] * 5})
        financial_demand.prepare_tables(tmp_path, frame, ["income"])
        assert write_spy.call_count == 1
        saved = pl.read_parquet(tmp_path / "financials" / "income" / "part.parquet")
        assert set(saved["symbol"].to_list()) == set(syms)
    finally:
        financial_demand.unregister(tmp_path)

    cleaned = financials_api._clean_rows([{"a": float("nan"), "b": float("inf"), "c": 1.5}])
    assert cleaned == [{"a": None, "b": None, "c": 1.5}]


def test_analysis_path_traversal_and_custom_loader_security_and_serialization(tmp_path):
    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.include_router(analysis_api.router)
    secret = tmp_path / "preferences.json"
    secret.write_text('{"keep": true}', encoding="utf-8")
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=app.state.repo)))
    with pytest.raises(HTTPException) as exc_info:
        analysis_api.delete_menu(req, "../preferences")
    assert exc_info.value.status_code == 400
    assert secret.exists()
    with TestClient(app) as client:
        assert client.delete("/api/analysis-menus/..%2Fpreferences").status_code in (400, 404)
        assert secret.exists()
        assert client.post(
            "/api/analysis-menus/中文菜单",
            json={"label": "测试", "data_source": "ext_gn"},
        ).status_code == 400
        # 末尾换行符 (%0A) 不得绕过白名单正则触发 500
        assert client.post(
            "/api/analysis-menus/valid_menu%0A",
            json={"label": "测试", "data_source": "ext_gn"},
        ).status_code == 400
        assert client.delete("/api/analysis-menus/valid_menu%0A").status_code == 400

    assert custom_loader.plugin_manifest("../services") is None
    assert custom_loader.plugin_manifest("fuyao\n") is None
    with pytest.raises(ValueError):
        custom_loader.plugin_dir_of("../services")
    with pytest.raises(ValueError):
        custom_loader.plugin_dir_of("fuyao\n")
    with pytest.raises(ValueError):
        custom_loader.save_config("my_src\n", {"name": "my_src", "datasets": {}})
    with pytest.raises(ValueError):
        custom_loader.delete_config("my_src\n")

    cfg = config_from_dict({
        "name": "my_src",
        "display_name": "My Source",
        "datasets": {
            "full_minute": {
                "url": "http://example.test/min",
                "method": "POST",
                "params": {"token_mode": "v2"},
                "body": {"adjust": "none"},
                "asset_type_param": "asset",
                "freq_param": "freq",
                "field_map": {"symbol": "symbol", "datetime": "dt", "open": "o", "high": "h", "low": "l", "close": "c", "volume": "v"},
            },
        },
    })
    dumped = custom_loader._config_to_dict(cfg)
    assert dumped["datasets"]["full_minute"]["params"] == {"token_mode": "v2"}
    assert dumped["datasets"]["full_minute"]["body"] == {"adjust": "none"}
    assert dumped["datasets"]["full_minute"]["asset_type_param"] == "asset"
    assert dumped["datasets"]["full_minute"]["freq_param"] == "freq"
    sanitized = custom_loader._sanitize_dataset("full_minute", dumped["datasets"]["full_minute"])
    assert sanitized["params"] == {"token_mode": "v2"}
    assert sanitized["body"] == {"adjust": "none"}
    assert sanitized["asset_type_param"] == "asset"
    assert sanitized["freq_param"] == "freq"


def test_fuyao_client_and_provider_fixes(tmp_path, monkeypatch):
    # 1. snapshot_page returns 3-tuple and has no mutable last_server_ts
    client = fc.FuyaoClient(api_key="k")
    assert not hasattr(client, "last_server_ts")
    client.close()

    # 2. download_dump with presigned_url does not re-query dump_download_url
    url_calls = 0

    def fake_url(self, kind):
        nonlocal url_calls
        url_calls += 1
        return {"presigned_url": "https://cdn.example/releases/20260901/dump.parquet"}

    class _StreamResp:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_bytes(self, _n): yield b"PAR1data"

    monkeypatch.setattr(fc.FuyaoClient, "dump_download_url", fake_url)
    monkeypatch.setattr(fc.httpx, "stream", lambda *a, **k: _StreamResp())
    c = fc.FuyaoClient(api_key="k")
    try:
        dest = tmp_path / "dump.parquet"
        c.download_dump("daily-k", dest, presigned_url="https://cdn.example/releases/20260901/dump.parquet")
        assert url_calls == 0
        assert dest.read_bytes() == b"PAR1data"
    finally:
        c.close()

    # 3. _historical_bars propagates FuyaoRateLimitError
    provider = fp.FuyaoProvider()
    provider._client = SimpleNamespace(
        historical_kline=Mock(side_effect=fc.FuyaoRateLimitError("HTTP 429")),
    )
    with pytest.raises(fc.FuyaoRateLimitError):
        provider._historical_bars("000001.SZ", date(2026, 8, 1), date(2026, 8, 10))

    # 4. get_adj_factors triggers _fetch_closes when min(closes) == first_ex
    ex_day = date(2026, 8, 20)
    prev_day = date(2026, 8, 19)
    events = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "ex_date": [ex_day],
        "dividend": [1.0],
        "bonus": [0.0],
        "allot": [0.0],
        "allot_price": [0.0],
    })
    monkeypatch.setattr(provider, "_load_adj_events", lambda *a, **k: events)
    monkeypatch.setattr(provider, "_closes_from_dumps", lambda _b: {"000001.SZ": {ex_day: 9.0}})
    fetch_closes = Mock(return_value={prev_day: 10.0, ex_day: 9.0})
    monkeypatch.setattr(provider, "_fetch_closes", fetch_closes)
    adj = provider.get_adj_factors(["000001.SZ"], None, None)
    fetch_closes.assert_called_once()
    assert adj.height == 1
    assert abs(float(adj["ex_factor"][0]) - (10.0 / 9.0)) < 1e-6


def test_fuyao_stale_big_dump_auto_refreshes_new_release(tmp_path, monkeypatch):
    monkeypatch.setattr(fp, "_cache_dir", lambda: tmp_path)
    old_day = date(2026, 7, 1)
    new_day = date(2026, 8, 20)
    ten_start = date(2026, 8, 15)
    ten_end = date(2026, 8, 25)
    old_path = tmp_path / "daily_k__20260701.parquet"
    new_path = tmp_path / "daily_k__20260820.parquet"

    def _mk_dump(days: list[date], path: Path) -> pl.DataFrame:
        rows = [
            {
                "thscode": f"6000{i:02d}.SH",
                "date_ms": fp._ms_of_date(d),
                "open_price": 10.0, "high_price": 11.0, "low_price": 9.0, "close_price": 10.5,
                "volume": 10000.0, "turnover": 105000.0, "adjusted": "none",
            }
            for i in range(12)
            for d in days
        ]
        df = pl.DataFrame(rows)
        df.write_parquet(path)
        return df

    _mk_dump([old_day], old_path)
    ten_df = _mk_dump([ten_start, new_day, ten_end], tmp_path / "daily_k_10d__20260825.parquet")

    provider = fp.FuyaoProvider()
    refreshed_calls = []

    def fake_ensure_dump(kind, prefix):
        assert kind == fp._DAILY10_DUMP_KIND
        return ten_df

    def fake_ensure_path(kind, prefix, *, force_refresh=False):
        refreshed_calls.append((kind, force_refresh))
        _mk_dump([old_day, new_day], new_path)
        return new_path

    monkeypatch.setattr(provider, "_ensure_dump", fake_ensure_dump)
    monkeypatch.setattr(provider, "_ensure_dump_path", fake_ensure_path)
    api_fallback = Mock(side_effect=AssertionError("should refresh dump instead of slow API"))
    monkeypatch.setattr(provider, "_historical_batch_rows", api_fallback)

    syms = [f"6000{i:02d}.SH" for i in range(12)]
    frames = list(provider.iter_daily(syms, datetime(2026, 7, 1), datetime(2026, 8, 25)))
    assert refreshed_calls == [(fp._DAILY_DUMP_KIND, True)]
    assert frames and sum(f.height for f in frames) > 0
    api_fallback.assert_not_called()


def test_quote_final_zero_confirmed_preserves_metadata_and_quote_extra_sparse_schema(monkeypatch):
    now = datetime(2026, 10, 9, 15, 5, tzinfo=CN_TZ)
    boundary = int(now.replace(hour=15, minute=0).timestamp() * 1000)
    monkeypatch.setattr(quote_service, "cn_today", lambda: now.date())
    monkeypatch.setattr(quote_service, "_persist_last_fetch", Mock())

    qs = quote_service.QuoteService()
    qs._symbol_count = 5000
    qs._fetched_at = 123456789
    broadcast = Mock()
    monkeypatch.setattr(qs, "_broadcast_quote_updated", broadcast)

    stale = [{
        "symbol": "600000.SH", "last_price": 10.0, "prev_close": 10.0,
        "open": 10.0, "high": 10.0, "low": 10.0, "volume": 100.0, "amount": 1000.0,
        "timestamp": boundary - 120_000,
    }]
    qs._process_full_market_records(stale, t0=0.0, now_ts=1.0, final_boundary_ms=boundary)
    assert qs._symbol_count == 5000
    assert qs._fetched_at == 123456789
    broadcast.assert_not_called()

    # infer_schema_length=None: 前 105 行为 None、第 106 行为 float 不抛推断异常
    sparse = [{"symbol": f"600{i:03d}.SH", "turnover_rate": None} for i in range(105)]
    sparse.append({"symbol": "600999.SH", "turnover_rate": 0.05})
    extra = quote_service.QuoteService._build_quote_extra(sparse)
    assert extra.filter(pl.col("symbol") == "600999.SH")["turnover_rate"][0] == pytest.approx(5.0)


def test_minute_status_footer_lag_reverse_split_depth_float_and_kline_tz(tmp_path, monkeypatch):
    # 1. MinuteRefreshService.status() initializes enabled=False when preferences raises
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), _write_lock=threading.Lock())
    svc = minute_refresh.MinuteRefreshService(repo)
    monkeypatch.setattr(preferences, "get_minute_refresh_enabled", Mock(side_effect=OSError("disk")))
    st = svc.status()
    assert st["enabled"] is False

    # 2. _today_coverage_lag_minutes uses Parquet footer stats without pl.read_parquet
    now = datetime(2026, 10, 9, 10, 5, tzinfo=CN_TZ)
    monkeypatch.setattr(minute_refresh, "cn_now", lambda: now)
    monkeypatch.setattr(minute_refresh, "cn_today", lambda: now.date())
    part = tmp_path / "kline_minute" / "date=2026-10-09" / "part.parquet"
    part.parent.mkdir(parents=True)
    pl.DataFrame(
        {"symbol": ["000001.SZ"], "datetime": [datetime(2026, 10, 9, 10, 3)], "close": [10.0]},
        schema_overrides={"datetime": pl.Datetime("us")},
    ).write_parquet(part)
    read_spy = Mock(side_effect=AssertionError("should use Parquet footer stats"))
    with monkeypatch.context() as m:
        m.setattr(minute_refresh.pl, "read_parquet", read_spy)
        lag = svc._today_coverage_lag_minutes()
    assert lag == pytest.approx(2.0)
    read_spy.assert_not_called()

    # 3. minute_adjust reverse-split (_ratio > 1.0) is NOT short-circuited
    adj_dir = tmp_path / "adj_factor"
    adj_dir.mkdir(parents=True)
    pl.DataFrame(
        {"symbol": ["000001.SZ"], "trade_date": [date(2026, 10, 9)], "ex_factor": [0.5]},
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(adj_dir / "all.parquet")
    bars = pl.DataFrame(
        {"symbol": ["000001.SZ"], "datetime": [datetime(2026, 10, 8, 10, 0)], "close": [10.0], "amount": [1000.0]},
        schema_overrides={"datetime": pl.Datetime("us")},
    )
    adjusted = minute_adjust.apply_minute_adjustment(bars, tmp_path, "stock")
    assert adjusted["close"][0] == pytest.approx(20.0)
    assert adjusted["amount"][0] == pytest.approx(2000.0)

    # 4. depth_service float volume persistence & neutral capability copy
    ds = depth_service.DepthService()
    ds.set_repo(repo)
    assert "Pro+" not in ds.run_once()["msg"]
    ds._sealed_cache = {
        "000001.SZ": {
            "sealed_up": True, "sealed_down": None,
            "ask1_vol": 0.0, "bid1_vol": 1256.4,
            "status": "limit_up", "fetched_ts": 1700000000.0,
        }
    }
    ds._persist(date(2026, 10, 9))
    saved_depth = pl.read_parquet(tmp_path / "depth5" / "date=2026-10-09" / "part.parquet")
    assert saved_depth["bid1_vol"][0] == 1256
    assert saved_depth["bid1_vol"].dtype == pl.Int64

    # 5. kline_sync._datetime_to_ms interprets naive datetime as Beijing wallclock
    naive_bj = datetime(2026, 10, 9, 9, 30, 0)
    aware_bj = datetime(2026, 10, 9, 9, 30, 0, tzinfo=CN_TZ)
    assert kline_sync._datetime_to_ms(naive_bj) == kline_sync._datetime_to_ms(aware_bj)
