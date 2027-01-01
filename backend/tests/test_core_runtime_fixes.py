"""Core runtime, storage, pipeline, settings, auth, and performance regression tests."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import polars as pl
import pytest
from fastapi import FastAPI

from app.enriched_generation import EnrichedPublication, get_enriched_generation
from app.tickflow.repository import DataStore, KlineRepository, _partition_files_in_range

# ── 1. KlineRepository & EnrichedPublication ─────────────────────────────


def test_cold_start_name_map_does_not_raise_attribute_error(tmp_path: Path):
    repo = KlineRepository(DataStore(tmp_path))
    try:
        repo.install_shared_snapshot({"_enriched_cache": pl.DataFrame()}, {})
        assert repo.get_name_map() == {}
        assert repo.get_name_map(["000001.SZ"]) == {}
    finally:
        repo.db.close()


def test_enriched_history_and_daily_batch_validate_generation_bounds_and_schema(tmp_path: Path):
    repo = KlineRepository(DataStore(tmp_path))
    d1, d2, d3 = date(2026, 8, 10), date(2026, 8, 11), date(2026, 8, 12)
    try:
        def _row(day: date, close: float) -> pl.DataFrame:
            return pl.DataFrame({
                "symbol": ["000001.SZ"], "date": [day],
                "open": [close], "high": [close], "low": [close], "close": [close],
                "raw_close": [close], "raw_high": [close], "raw_low": [close],
                "volume": [100.0], "amount": [close * 100.0],
            })

        repo.append_enriched(pl.concat([_row(d1, 10.0), _row(d2, 11.0), _row(d3, 12.0)]))
        gen_before = repo.get_matrix_data_generation("stock")
        # 缓存仅覆盖 [d1, d2]，请求 [d1, d3] 必须校验 hist_max >= end 并回退磁盘读到 d3
        hist = pl.concat([
            _row(d1, 10.0).with_columns(pl.lit(None).alias("quote_ts")),
            _row(d2, 11.0).with_columns(pl.lit(None).alias("quote_ts")),
        ])
        repo._enriched_history_cache = hist
        repo._enriched_history_start = d1
        repo._enriched_history_generation = gen_before

        batch_span = repo.get_daily_batch(["000001.SZ"], d1, d3, ["symbol", "date", "close"])
        assert batch_span["date"].to_list() == [d1, d2, d3]

        # 历史与实时帧存在列类型差异 (Null vs Int64) 时 diagonal_relaxed 正常合并
        live_row = _row(d2, 11.5).with_columns(pl.lit(1700000000000, dtype=pl.Int64).alias("quote_ts"))
        repo.install_shared_snapshot({"_enriched_cache": live_row}, {"_enriched_cache_date": d2.isoformat()})
        merged = repo.get_daily_batch(["000001.SZ"], d1, d2, ["symbol", "date", "close"])
        assert merged["close"].to_list() == [10.0, 11.5]

        # 磁盘换代后, get_enriched_history 与 get_daily_batch 均拒绝过期内存历史
        repo.append_enriched(_row(d1, 9.9))
        assert repo.get_matrix_data_generation("stock") != gen_before
        assert repo.get_enriched_history(d2, 1) is None
        fresh_batch = repo.get_daily_batch(["000001.SZ"], d1, d1, ["symbol", "date", "close"])
        assert fresh_batch["close"].to_list() == [9.9]
    finally:
        repo.db.close()


def test_rebuild_views_covers_all_datastore_views_and_drops_empty_dirs(tmp_path: Path):
    repo = KlineRepository(DataStore(tmp_path))
    try:
        depth_file = tmp_path / "depth5" / "date=2026-08-14" / "part.parquet"
        depth_file.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({"symbol": ["000001.SZ"], "sealed": [1]}).write_parquet(depth_file)
        fin_file = tmp_path / "financials" / "metrics" / "part.parquet"
        pl.DataFrame({"symbol": ["000001.SZ"], "pe": [10.0]}).write_parquet(fin_file)
        repo.rebuild_views()
        assert repo.execute_one("SELECT count(*) FROM depth5") == (1,)
        assert repo.execute_one("SELECT count(*) FROM financials_metrics") == (1,)

        # 清空目录后 rebuild_views 显式 DROP VIEW IF EXISTS，不残留失效视图
        depth_file.unlink()
        fin_file.unlink()
        repo.rebuild_views()
        views = {
            row[0]
            for row in repo.execute_all(
                "SELECT table_name FROM information_schema.tables WHERE table_type = 'VIEW'"
            )
        }
        assert "depth5" not in views
        assert "financials_metrics" not in views
    finally:
        repo.db.close()


def test_partition_files_single_day_avoids_full_glob(tmp_path: Path, monkeypatch):
    root = tmp_path / "kline_minute"
    day = date(2026, 8, 14)
    part = root / f"date={day}" / "part.parquet"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"p")
    orig_glob = Path.glob

    def guarded_glob(self: Path, pattern: str):
        if self == root and pattern == "*":
            raise AssertionError("single-day hot path must not glob('*') root")
        return orig_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", guarded_glob)
    assert _partition_files_in_range(root, day, day) == [part]


def test_enriched_publication_commit_releases_lease_under_lock_and_keeps_idempotency(tmp_path: Path):
    pub1 = EnrichedPublication(tmp_path, "stock")
    out = tmp_path / "kline_daily_enriched" / "date=2026-08-14" / "part.parquet"
    pub1.write_parquet(pl.DataFrame({"symbol": ["000001.SZ"], "date": [date(2026, 8, 14)]}), out)
    gen1 = pub1.commit()
    assert gen1 is not None
    assert pub1._lease is None
    # Issue #417 幂等守卫保留: 复用同一发布对象空提交不报 ownership lost
    assert pub1.commit() is None

    # 紧随其后的第二写入方立即获取租约不会误报 active
    pub2 = EnrichedPublication(tmp_path, "stock")
    pub2.write_parquet(pl.DataFrame({"symbol": ["000001.SZ"], "date": [date(2026, 8, 14)]}), out)
    gen2 = pub2.commit()
    assert gen2 is not None and gen2 != gen1
    assert get_enriched_generation(tmp_path, "stock") == gen2


# ── 2. Main / CORS / OpenAPI / Dual-process Snapshot / Data Clear ────────


def test_application_lifespan_shutdown_cancels_background_recap_tasks(tmp_path: Path, monkeypatch):
    """collector lifespan 退出时应在 scheduler.shutdown 之后取消并回收在途四步复盘后台任务。"""
    from app import main as main_mod
    from app import watchdog as watchdog_mod
    from app.config import settings
    from app.jobs import daily_pipeline
    from app.services import (
        depth_service,
        evening_report_jobs,
        ext_presets,
        ext_pull,
        minute_refresh,
        ordinary_minute,
        quote_service,
        shared_runtime,
        trading_day,
        wecom_bot_service,
    )
    from app.tickflow.capabilities import CapabilitySet
    from app.tickflow.repository import KlineRepository

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(KlineRepository, "refresh_cache", lambda self, background=False: None)
    monkeypatch.setattr(main_mod, "detect_capabilities", lambda: CapabilitySet())
    monkeypatch.setattr(quote_service.QuoteService, "boot_check", lambda self: None)
    monkeypatch.setattr(quote_service.QuoteService, "stop", lambda self: None)
    monkeypatch.setattr(depth_service.DepthService, "boot_check", lambda self: None)
    monkeypatch.setattr(depth_service.DepthService, "start_polling", lambda self: None)
    monkeypatch.setattr(depth_service.DepthService, "stop_polling", lambda self: None)
    monkeypatch.setattr(minute_refresh.MinuteRefreshService, "start", lambda self: None)
    monkeypatch.setattr(minute_refresh.MinuteRefreshService, "stop", lambda self: None)
    monkeypatch.setattr(wecom_bot_service.WecomBotService, "boot_check", lambda self: None)
    monkeypatch.setattr(wecom_bot_service.WecomBotService, "stop", lambda self: None)
    monkeypatch.setattr(ordinary_minute.OrdinaryMinuteService, "start", lambda self: None)
    monkeypatch.setattr(ordinary_minute.OrdinaryMinuteService, "stop", lambda self: None)
    monkeypatch.setattr(trading_day, "sync_calendar", lambda _d: {"updated": False})
    monkeypatch.setattr(daily_pipeline, "run_scheduled_instruments_sync", lambda _r: None)
    monkeypatch.setattr(shared_runtime, "publish_quotes", lambda _qs: None)
    monkeypatch.setattr(main_mod, "start_backend_extensions", lambda *_a, **_kw: None)
    monkeypatch.setattr(ext_pull.pull_scheduler, "start", lambda _d: None)
    monkeypatch.setattr(ext_pull.pull_scheduler, "refresh", lambda _d: None)
    monkeypatch.setattr(ext_pull.pull_scheduler, "stop", lambda: None)

    async def _noop_presets(_d):
        return None

    async def _noop_wd_stop():
        return None

    monkeypatch.setattr(ext_presets, "ensure_builtin_presets", _noop_presets)
    monkeypatch.setattr(
        watchdog_mod, "start_watchdog", lambda _s, _r: SimpleNamespace(stop=_noop_wd_stop),
    )

    events: list[str] = []

    class _StubScheduler:
        def shutdown(self, wait: bool = False) -> None:
            events.append(f"scheduler_shutdown:{wait}")

    monkeypatch.setattr(daily_pipeline, "start_scheduler", lambda _r: _StubScheduler())

    async def _run():
        app = main_mod.create_app("collector")
        blocker = asyncio.Event()
        cancelled_observed = False

        async def _recap_worker():
            nonlocal cancelled_observed
            try:
                await blocker.wait()
            except asyncio.CancelledError:
                cancelled_observed = True
                events.append("recap_cancelled")
                raise

        async with main_mod._application_lifespan(app):
            task = asyncio.create_task(_recap_worker(), name="recap-lifespan-test")
            evening_report_jobs._BACKGROUND_RECAP_TASKS.add(task)
            task.add_done_callback(evening_report_jobs._BACKGROUND_RECAP_TASKS.discard)
            await asyncio.sleep(0)

        assert cancelled_observed is True
        assert task.cancelled()
        assert not evening_report_jobs._BACKGROUND_RECAP_TASKS
        assert events == ["scheduler_shutdown:False", "recap_cancelled"]
        assert daily_pipeline._get_app_state() is None

    asyncio.run(_run())


def test_cors_is_outermost_and_options_not_forwarded(tmp_path: Path):
    from app.main import create_app
    from app.services.auth import AuthStore
    from app.services.collector_proxy import collector_owns

    assert collector_owns("OPTIONS", "/api/strategies") is False
    assert collector_owns("OPTIONS", "/api/pipeline/run") is False

    app = create_app("web")
    app.state.auth_store = AuthStore(tmp_path)
    app.state.auth_store.bootstrap("admin", "initial-password")
    # 绕过 lifespan 直接发 ASGI 请求验证中间件层次
    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://panel",
        ) as client:
            preflight = await client.options(
                "/api/strategies",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "POST",
                },
            )
            assert preflight.status_code == 200
            assert preflight.headers.get("access-control-allow-origin") == "*"
            unauth = await client.get(
                "/api/strategies",
                headers={"Origin": "http://localhost:5173"},
            )
            assert unauth.status_code == 401
            assert unauth.headers.get("access-control-allow-origin") == "*"

    asyncio.run(check())


def test_collector_proxy_decouples_config_writes_and_finalize_avoids_double_publish(tmp_path: Path, monkeypatch):
    from app.api import pipeline as pipeline_api
    from app.services import shared_runtime
    from app.services.collector_proxy import proxy_middleware
    from app.services.user_context import UserContext, user_scope

    app = FastAPI()
    app.state.service_role = "collector"
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.state.quote_service = SimpleNamespace(status=lambda: {"running": False})
    app.state.capabilities = SimpleNamespace(to_dict=lambda: {})
    app.middleware("http")(proxy_middleware)

    @app.post("/api/watchlist/items")
    def add_watch():
        return {"ok": True}

    @app.put("/api/settings/preferences/demo")
    def save_pref():
        return {"ok": True}

    published_quotes = []
    published_updates = []
    published_status = []
    monkeypatch.setattr(shared_runtime, "publish_quotes", lambda qs: published_quotes.append(qs))
    monkeypatch.setattr(
        shared_runtime,
        "publish_data_update",
        lambda root, ds, private=False: published_updates.append((ds, private)),
    )
    monkeypatch.setattr(shared_runtime, "publish_runtime_status", lambda st: published_status.append(True))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://collector") as client:
            with user_scope(UserContext("a" * 32, "admin", tmp_path)):
                assert (await client.post("/api/watchlist/items")).status_code == 200
                assert (await client.put("/api/settings/preferences/demo")).status_code == 200

    asyncio.run(exercise())
    assert published_quotes == []
    assert published_updates == [(["config"], True), (["config"], False)]
    assert published_status == [True]

    # refresh_web_data(['config']) 不触发 DuckDB 视图重建或 quotes.zip 重载
    state = SimpleNamespace(
        repo=SimpleNamespace(rebuild_views=lambda: pytest.fail("config 不应重建视图")),
        quote_service=SimpleNamespace(load_snapshot=lambda *_: pytest.fail("config 不应重载快照")),
    )
    shared_runtime.refresh_web_data(state, ["config"])

    # finalize_market_data 调 refresh_cache(notify=False)，避免 quotes.zip 双写与双广播
    repo = KlineRepository(DataStore(tmp_path))
    try:
        cb_calls = []
        repo._on_refresh_done = lambda: cb_calls.append(True)
        published_quotes.clear()
        published_updates.clear()
        pipeline_api.finalize_market_data(repo, SimpleNamespace(_repo=repo))
        assert cb_calls == []
        assert len(published_quotes) == 1
        assert len(published_updates) == 1
    finally:
        repo.db.close()


def test_clear_data_slot_exclusion_dirs_publish_order_and_cache_epoch(tmp_path: Path, monkeypatch):
    from app.api import data as data_api
    from app.services import pipeline_jobs, shared_runtime
    from app.services.pipeline_jobs import JobBusyError

    # 1. 执行槽互斥: 有任务占槽时 clear_data 拒绝执行
    pipeline_jobs._run_slot_owner = None
    assert pipeline_jobs.try_acquire_run_slot("active-job") is True
    try:
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))))
        with pytest.raises(JobBusyError):
            data_api.clear_data(req)
    finally:
        pipeline_jobs.release_run_slot("active-job")

    # 2. 清理 kline_index_minute 与 depth5，并在 rebuild_views/invalidate 后发布空快照和 ['all']
    order: list[str] = []
    idx_min = tmp_path / "kline_index_minute" / "date=2026-08-14" / "part.parquet"
    depth_file = tmp_path / "depth5" / "date=2026-08-14" / "part.parquet"
    for p in (idx_min, depth_file):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")

    class _Repo:
        store = SimpleNamespace(data_dir=tmp_path)
        def clear_cache(self): order.append("clear_cache")
        def refresh_cache(self, *, notify=True): order.append(f"refresh_cache:{notify}")
        def rebuild_views(self): order.append("rebuild_views")

    monkeypatch.setattr(pipeline_jobs.job_store, "clear", lambda: None)
    monkeypatch.setattr("app.services.alert_store.clear", lambda _d: None)
    monkeypatch.setattr("app.services.screener.ScreenerService.clear_history_cache", lambda: None)
    monkeypatch.setattr("app.api.overview.invalidate_overview_cache", lambda: None)
    orig_inv = data_api.invalidate_data_cache
    monkeypatch.setattr(data_api, "invalidate_data_cache", lambda tbl=None, **kw: (order.append("invalidate"), orig_inv(tbl, **kw)))
    monkeypatch.setattr(shared_runtime, "publish_quotes", lambda _qs: order.append("publish_quotes"))
    monkeypatch.setattr(shared_runtime, "publish_data_update", lambda _d, ds: order.append(f"publish:{ds}"))

    qs = SimpleNamespace(clear_pending_alerts=lambda: None)
    res = data_api.clear_data(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=_Repo(), quote_service=qs))))
    assert res == {"deleted_files": 2}
    assert not idx_min.exists() and not depth_file.exists()
    assert order == [
        "clear_cache", "refresh_cache:False", "rebuild_views", "invalidate",
        "publish_quotes", "publish:['all']",
    ]

    # 3. 缓存失效单调 epoch: 并发慢 fetch 期间发生 invalidate 不得回填旧值
    orig_inv(None)
    calls = {"n": 0}
    def slow_fetch():
        calls["n"] += 1
        if calls["n"] == 1:
            orig_inv("daily")
            return {"rows": 1}
        return {"rows": 2}

    assert data_api._get_table_stats("daily", slow_fetch) == {"rows": 1}
    # 旧值未写入缓存，二次读取重新触发 fetch 得到新值
    assert data_api._get_table_stats("daily", slow_fetch) == {"rows": 2}
    assert calls["n"] == 2


# ── 3. JobStore / Postmarket / DailyPipeline / Integrity ─────────────────


def test_job_store_max_jobs_eviction_protects_today_and_outcome_cancelled(tmp_path: Path, monkeypatch):
    from app.services import postmarket
    from app.services.pipeline_jobs import JobStore

    default_store = JobStore(store_dir=tmp_path / "default", recover=False)
    assert default_store._max_jobs == 200

    # 按 created_at_ns 淘汰且保护当日记录（固定北京时间当日，避免 UTC runner 跨 16:00Z 漂移）
    monkeypatch.setattr("app.market_time.cn_today", lambda: date(2026, 8, 14))
    store = JobStore(max_jobs=3, store_dir=tmp_path / "evict", recover=False)
    old_a = tmp_path / "evict" / "old_a.json"
    old_b = tmp_path / "evict" / "old_b.json"
    today_c = tmp_path / "evict" / "today_c.json"
    yesterday_iso = "2026-08-12T08:00:00Z"
    today_iso = "2026-08-14T08:00:00Z"
    old_a.write_text(json.dumps({"id": "old_a", "created_at_ns": 100, "started_at": yesterday_iso, "status": "succeeded"}))
    old_b.write_text(json.dumps({"id": "old_b", "created_at_ns": 200, "started_at": yesterday_iso, "status": "succeeded"}))
    today_c.write_text(json.dumps({"id": "today_c", "created_at_ns": 50, "started_at": today_iso, "status": "succeeded"}))
    # 故意把 old_a mtime 改得比 old_b 更新，验证淘汰按 created_at_ns 而非 mtime 且保护当日 today_c
    store.create(timeout_s=60)
    assert not old_a.exists()
    assert old_b.exists()
    assert today_c.exists()

    # postmarket 识别显式 outcome="cancelled"（不依赖中文文案）
    store2 = JobStore(store_dir=tmp_path / "pm", recover=False)
    jid, _ = store2.create(timeout_s=60, request_key="postmarket:2026-08-14")
    store2.terminate(jid, "cancelled by admin", cancelled=True)
    assert store2.get(jid)["outcome"] == "cancelled"
    monkeypatch.setattr("app.services.pipeline_jobs.job_store", store2)
    monkeypatch.setattr("app.services.postmarket.cn_now", lambda: datetime(2026, 8, 14, 16, 30))
    monkeypatch.setattr("app.services.preferences.get_pipeline_schedule", lambda: {"hour": 16, "minute": 0})
    monkeypatch.setattr("app.services.trading_day.is_trading_day", lambda *a, **kw: True)
    async def _none_evening(_repo): return None
    monkeypatch.setattr("app.services.evening_report_jobs.run_scheduled", _none_evening)
    called = []
    monkeypatch.setattr("app.services.job_runner.trigger_pipeline_job", lambda *a, **kw: called.append(True))
    res = asyncio.run(postmarket.run_scheduled(SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))))
    assert res is None and called == []


def test_integrity_quote_ts_null_fast_path_and_repair_known_index_dependency(tmp_path: Path, monkeypatch):
    from app.jobs.daily_pipeline import _prune_partial_enriched_partitions
    from app.services import daily_health, data_integrity, integrity_check

    # 1. 全 NULL quote_ts 分区直接由 row-group 统计短路, 不触发 Polars 列扫描
    part = tmp_path / "kline_daily" / "date=2026-08-14"
    part.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ"],
        "date": [date(2026, 8, 14), date(2026, 8, 14)],
        "quote_ts": pl.Series([None, None], dtype=pl.Int64),
    }).write_parquet(part / "part.parquet")
    monkeypatch.setattr(data_integrity.pl, "scan_parquet", lambda *_a, **_kw: pytest.fail("all-null row-group must not scan column"))
    assert data_integrity._quote_ts_max_ms(part) is None

    # 2. _prune_partial_enriched_partitions 限制最近 max_dates 窗口
    daily_dir = tmp_path / "d"
    enr_dir = tmp_path / "e"
    for i in range(12):
        day = (date(2026, 8, 1) + timedelta(days=i)).isoformat()
        (daily_dir / f"date={day}").mkdir(parents=True)
        (enr_dir / f"date={day}").mkdir(parents=True)
        pl.DataFrame({"symbol": ["A", "B"], "open": [1.0, 1.0], "high": [1.0, 1.0], "volume": [10.0, 10.0], "amount": [10.0, 10.0]}).write_parquet(daily_dir / f"date={day}" / "part.parquet")
        # 只有最早的 2026-08-01 缺失 B, 超出最近 10 天窗口不被扫描删除
        syms = ["A"] if i == 0 else ["A", "B"]
        pl.DataFrame({"symbol": syms}).write_parquet(enr_dir / f"date={day}" / "part.parquet")
    assert _prune_partial_enriched_partitions(daily_dir, enr_dir, max_dates=10) == []
    assert (enr_dir / "date=2026-08-01").exists()

    # 3. repair_known_data 在显式或隐式含 stock 时自动补齐 index 依赖防死锁
    checked_assets = []
    monkeypatch.setattr(data_integrity, "active_daily_tables", lambda: ("kline_daily",))
    monkeypatch.setattr(daily_health, "snapshot", lambda _r: {"entries": [{"asset_type": "index", "day": "2026-08-14"}]})
    monkeypatch.setattr(integrity_check, "run_check", lambda _r, asset_types, **_kw: (checked_assets.extend(asset_types), {"id": "r1", "repairable_count": 0})[1])
    monkeypatch.setattr(daily_health, "assert_usable", lambda _r, _a: None)
    integrity_check.repair_known_data(SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)), None)
    assert checked_assets == ["index"]


# ── 4. FS / Policy / Settings / Auth / Limiter / UserRuntime ─────────────


def test_atomic_write_policy_secrets_preferences_and_trading_day(tmp_path: Path, monkeypatch):
    from app import secrets_store
    from app.config import settings as app_settings
    from app.services import fs_utils, preferences, trading_day
    from app.tickflow import policy

    # atomic_write_text 异常时清理残留临时文件
    target = tmp_path / "a.json"
    monkeypatch.setattr(fs_utils.os, "replace", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        fs_utils.atomic_write_text(target, "{}")
    assert list(tmp_path.glob("*.tmp")) == []
    monkeypatch.undo()

    # policy._persist 使用原子写且损坏文件优雅降级
    monkeypatch.setattr(app_settings, "data_dir", tmp_path)
    policy._persist(policy.CapabilitySet(), "Pro")
    assert policy.tier_label() == "Pro"
    (tmp_path / policy._CAPSET_CACHE_FILE).write_text("{corrupt", encoding="utf-8")
    assert policy.tier_label() == "Unknown"

    # secrets_store & preferences.save 并发写入不丢键
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(secrets_store.save, {f"k{i}": f"v{i}"}) for i in range(8)]
        for f in futs:
            f.result()
    loaded = secrets_store.load()
    assert all(loaded.get(f"k{i}") == f"v{i}" for i in range(8))

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(preferences.save, {f"p{i}": i}) for i in range(6)]
        for f in futs:
            f.result()
    prefs = preferences.load()
    assert all(prefs.get(f"p{i}") == i for i in range(6))

    # trading_day.is_trading_day 命中 (path, mtime_ns, size) 缓存不重复读盘
    cal_path = tmp_path / "calendar" / "trading_days.json"
    cal_path.parent.mkdir(parents=True)
    cal_path.write_text(json.dumps({"start": "2026-08-10", "end": "2026-08-15", "days": ["2026-08-14"]}))
    assert trading_day.is_trading_day(datetime(2026, 8, 14, 16, 0), data_dir=tmp_path) is True
    monkeypatch.setattr(Path, "read_text", lambda *_a, **_kw: pytest.fail("cached calendar should not re-read disk"))
    assert trading_day.is_trading_day(datetime(2026, 8, 14, 17, 0), data_dir=tmp_path) is True
    assert trading_day.is_trading_day(datetime(2026, 8, 13, 17, 0), data_dir=tmp_path) is False


def test_settings_schedule_route_fallback_and_secret_migration(tmp_path: Path, monkeypatch):
    from app import secrets_store
    from app.api import settings as settings_api
    from app.config import settings as app_settings
    from app.data_providers import custom as custom_sources
    from app.services import preferences

    monkeypatch.setattr(app_settings, "data_dir", tmp_path)
    preferences._invalidate_cache()

    # 1. update_instruments_schedule 在无 scheduler 时仍返回 sched dict
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(scheduler=None)))
    sched = settings_api.update_instruments_schedule(settings_api.PipelineScheduleIn(hour=8, minute=45), req)
    assert sched == {"hour": 8, "minute": 45}

    # 2. delete_data_source 在 load_all() 前检查原始路由并覆盖全部 8 个路由键
    raw_routes = {
        "daily_data_provider": "my_src",
        "adj_factor_provider": "my_src",
        "minute_data_provider": "my_src",
        "full_minute_data_provider": "my_src",
        "depth5_data_provider": "my_src",
        "realtime_data_provider": "my_src",
        "financial_data_provider": "my_src",
        "fund_nav_provider": "my_src",
    }
    preferences.save(raw_routes)
    monkeypatch.setattr(custom_sources, "delete_config", lambda _n: None)
    monkeypatch.setattr(custom_sources, "load_all", lambda: None)
    monkeypatch.setattr(settings_api, "_refresh_data_source_runtime", lambda _r: None)
    monkeypatch.setattr(settings_api, "list_data_sources", lambda: {"ok": True})
    settings_api.delete_data_source("my_src", req)
    after = preferences.load()
    for key in (
        "daily_data_provider", "adj_factor_provider", "minute_data_provider",
        "full_minute_data_provider", "depth5_data_provider", "realtime_data_provider",
        "financial_data_provider",
    ):
        assert after[key] == "tickflow"
    assert after["fund_nav_provider"] == "fuyao"

    # 3. feishu_webhook_secret 与 wecom_bot_secret 迁入 secrets_store (兼容旧 preferences 并脱敏返回)
    preferences.save({"feishu_webhook_secret": "legacy-feishu-1234", "wecom_bot_secret": "legacy-wecom-5678"})
    assert preferences.get_feishu_webhook_secret() == "legacy-feishu-1234"
    assert preferences.get_wecom_bot_secret() == "legacy-wecom-5678"

    res_feishu = settings_api.update_feishu_webhook(
        settings_api.FeishuWebhookPrefsIn(
            url="https://open.feishu.cn/open-apis/bot/v2/hook/test-123",
            secret="real-feishu-secret-9999",
        )
    )
    assert res_feishu["feishu_webhook_secret"] == secrets_store.mask("real-feishu-secret-9999")
    assert res_feishu["feishu_webhook_secret_set"] is True
    assert secrets_store.get_feishu_webhook_secret() == "real-feishu-secret-9999"
    # 旧明文已从 preferences.json 清除
    raw_pref_disk = json.loads((tmp_path / "user_data" / "preferences.json").read_text(encoding="utf-8"))
    assert "feishu_webhook_secret" not in raw_pref_disk
    # 前端回传脱敏值时保留原密钥不被覆盖
    res_feishu_keep = settings_api.update_feishu_webhook(
        settings_api.FeishuWebhookPrefsIn(
            url="https://open.feishu.cn/open-apis/bot/v2/hook/test-456",
            secret=res_feishu["feishu_webhook_secret"],
        )
    )
    assert secrets_store.get_feishu_webhook_secret() == "real-feishu-secret-9999"
    assert res_feishu_keep["feishu_webhook_secret_set"] is True

    res_bot = settings_api.update_wecom_bot(
        settings_api.WecomBotPrefsIn(bot_id="bot1", secret="real-wecom-secret-8888", enabled=True),
        req,
    )
    assert res_bot["wecom_bot_secret"] == secrets_store.mask("real-wecom-secret-8888")
    assert res_bot["wecom_bot_secret_set"] is True
    assert secrets_store.get_wecom_bot_secret() == "real-wecom-secret-8888"


def test_auth_wal_mode_pbkdf2_outside_write_lock_limiter_and_bg_cache(tmp_path: Path, monkeypatch):
    from app.services import auth as auth_mod
    from app.services import heavy_job_limiter as hjl
    from app.services.auth import AuthStore
    from app.services.user_runtime import UserRuntimeRegistry, invalidate_background_active_cache
    from app.strategy import monitor_rules

    # 1. auth.sqlite3 启用 WAL 模式 & login/change_password 的 PBKDF2 不在写事务内执行
    store = AuthStore(tmp_path)
    with sqlite3.connect(store.path) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"

    store.bootstrap("admin", "InitialPass123!")
    orig_verify = auth_mod._verify
    write_locks_observed: list[bool] = []

    def spy_verify(password: str, stored: str) -> bool:
        # 若此时 auth.sqlite3 持有 BEGIN IMMEDIATE 写锁，同库另开写事务会立刻 OperationalError
        probe = sqlite3.connect(store.path, timeout=0.01)
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
            write_locks_observed.append(False)
        except sqlite3.OperationalError:
            write_locks_observed.append(True)
        finally:
            probe.close()
        return orig_verify(password, stored)

    monkeypatch.setattr(auth_mod, "_verify", spy_verify)
    token, _ = store.login("admin", "InitialPass123!", "127.0.0.1", "pytest")
    new_token, _ = store.change_password(token, "InitialPass123!", "NewPass456!")
    assert new_token
    assert write_locks_observed and all(locked is False for locked in write_locks_observed)

    # 2. HeavyJobLimiter 内存采样在锁外且按 _MEMORY_POLL_S 独立节流
    mem_calls = 0
    limiter = hjl.HeavyJobLimiter(cancel_poll_interval=0.01)
    monkeypatch.setattr(hjl, "_MEMORY_POLL_S", 2.0)

    def fake_mem_ok() -> bool:
        nonlocal mem_calls
        mem_calls += 1
        # 若采样在 _condition 锁内，尝试在另一线程获取 _condition 会被阻塞
        acquired_other = []
        def _probe() -> None:
            ok = limiter._condition.acquire(timeout=0.05)
            acquired_other.append(ok)
            if ok:
                limiter._condition.release()
        t = threading.Thread(target=_probe)
        t.start()
        t.join()
        assert acquired_other == [True]
        return False

    monkeypatch.setattr(hjl, "_memory_admission_ok", fake_mem_ok)
    cancel = threading.Event()
    threading.Timer(0.08, cancel.set).start()
    assert limiter.acquire(timeout=1.0, cancel_event=cancel) is False
    # 80ms 内以 10ms 轮询 cancel_event，但内存采样受 2.0s 节流仅调用 1 次
    assert mem_calls == 1

    # 3. UserRuntimeRegistry.background_active 命中轻量缓存，失效后重新加载
    list_calls = 0
    users = [{"id": "a" * 32, "role": "admin"}]
    def list_users():
        nonlocal list_calls
        list_calls += 1
        return users
    monkeypatch.setattr(auth_mod, "get_store", lambda _r: SimpleNamespace(list_active_users=list_users))
    monkeypatch.setattr(monitor_rules, "load_all", lambda _r: [])
    reg = UserRuntimeRegistry(SimpleNamespace(repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))))
    assert reg.background_active() == []
    assert reg.background_active() == []
    assert list_calls == 1
    invalidate_background_active_cache()
    assert reg.background_active() == []
    assert list_calls == 2


def test_daily_pipeline_orphan_enriched_and_optional_etf_laggard_isolation(tmp_path: Path, monkeypatch):
    """孤儿旧 enriched 分区使 daily_days <= prev_enriched_days 时仍补算当日;
    诊断性 laggard 与可选 ETF 失败不阻断核心指数视图刷新及盘后环境/主线/晚报就绪。"""
    from app.jobs import daily_pipeline
    from app.services import preferences, trading_day
    from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet

    day = date(2026, 8, 14)
    old_orphan = date(2025, 1, 2)
    repo = KlineRepository(DataStore(tmp_path))
    try:
        # 制造 2 个历史孤儿 enriched 分区，使 daily_days (1) < prev_enriched_days (2)
        for orphan in (old_orphan, old_orphan + timedelta(days=1)):
            p = tmp_path / "kline_daily_enriched" / f"date={orphan}" / "part.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pl.DataFrame({"symbol": ["000001.SZ"], "date": [orphan], "close": [10.0]}).write_parquet(p)

        monkeypatch.setattr(daily_pipeline, "cn_today", lambda: day)
        monkeypatch.setattr(daily_pipeline, "cn_now", lambda: datetime(2026, 8, 14, 16, 15))
        monkeypatch.setattr(trading_day, "is_trading_day", lambda *a, **kw: True)
        monkeypatch.setattr(preferences, "get_pipeline_pull_a_share", lambda: True)
        monkeypatch.setattr(preferences, "get_pipeline_pull_index", lambda: True)
        monkeypatch.setattr(preferences, "get_pipeline_pull_etf", lambda: True)
        monkeypatch.setattr(preferences, "get_minute_sync_enabled", lambda: False)
        monkeypatch.setattr(preferences, "get_adj_factor_provider", lambda: "tickflow")
        monkeypatch.setattr("app.services.integrity_check.repair_known_data", lambda *a, **kw: None)
        monkeypatch.setattr("app.services.data_integrity.scan_recent_integrity", lambda *a, **kw: [])
        monkeypatch.setattr("app.services.postmarket.stock_universe", lambda _r, _d: ["000001.SZ"])
        monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *a, **kw: 1)
        monkeypatch.setattr(daily_pipeline, "_refresh_instruments_view", lambda _r: None)
        monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda _r, _v: None)
        monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda _c, _r: ["000001.SZ"])
        monkeypatch.setattr(daily_pipeline, "_prune_partial_enriched_partitions", lambda *a, **kw: [])
        monkeypatch.setattr(daily_pipeline, "_prune_stale_price_partitions", lambda *a, **kw: [])
        monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda _d: 10)
        monkeypatch.setattr(daily_pipeline, "_sync_recap_boards", lambda *a, **kw: {})
        monkeypatch.setattr("app.services.review_publication.publish_review_if_ready", lambda *a, **kw: None)
        monkeypatch.setattr("app.services.user_runtime.settle_user_accounts", lambda *a, **kw: {})

        def fake_sync_daily(*_a, **_kw):
            return pl.DataFrame({
                "symbol": ["000001.SZ"], "date": [day], "open": [10.0], "high": [10.5],
                "low": [9.8], "close": [10.2], "volume": [100.0], "amount": [1020.0],
            })

        monkeypatch.setattr(daily_pipeline.kline_sync, "sync_daily_batch", fake_sync_daily)
        monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "tickflow")
        monkeypatch.setattr(daily_pipeline.kline_sync, "sync_adj_factor", lambda *a, **kw: (0, []))
        monkeypatch.setattr(repo, "symbols_lagging", Mock(side_effect=RuntimeError("laggard boom")))

        pipeline_calls: list[dict] = []
        def fake_run_pipeline(**kw):
            pipeline_calls.append(kw)
            p = tmp_path / "kline_daily_enriched" / f"date={day}" / "part.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pl.DataFrame({"symbol": ["000001.SZ"], "date": [day], "close": [10.2]}).write_parquet(p)
            return 1

        monkeypatch.setattr(daily_pipeline, "run_pipeline", fake_run_pipeline)

        events: list[str] = []
        monkeypatch.setattr(daily_pipeline.index_sync, "daily_source_available", lambda _c: True)
        monkeypatch.setattr(daily_pipeline.index_sync, "sync_index_instruments", lambda *a, **kw: 4)
        monkeypatch.setattr(daily_pipeline.index_sync, "sync_and_persist_index_daily", lambda *a, **kw: 4)
        monkeypatch.setattr(daily_pipeline.index_sync, "sync_abnormal_benchmarks", lambda *a, **kw: 0)
        monkeypatch.setattr(daily_pipeline.index_sync, "sync_etf_instruments", Mock(side_effect=RuntimeError("etf boom")))
        monkeypatch.setattr(repo, "refresh_index_views", lambda: events.append("index_views"))
        monkeypatch.setattr(repo, "refresh_cache", lambda *a, **kw: events.append("refresh_cache"))
        async def _fake_cls(*_a, **_kw): return None
        monkeypatch.setattr("app.services.ext_presets.sync_classifications", _fake_cls)
        monkeypatch.setattr("app.services.rps_rotation.invalidate_cache", lambda: None)
        monkeypatch.setattr(
            "app.services.regime_builder.compute_regime_incremental",
            lambda *a, **kw: (events.append("regime"), pl.DataFrame({"date": [day], "state": ["warm"], "phase": ["rising"], "score": [60.0]}))[1],
        )
        monkeypatch.setattr(
            "app.services.market_mainline.compute_mainline_incremental",
            lambda *a, **kw: (events.append(f"mainline:{kw.get('kind')}"), pl.DataFrame())[1],
        )

        caps = CapabilitySet({
            Cap.KLINE_DAILY_BATCH: CapabilityLimits(),
            Cap.ADJ_FACTOR: CapabilityLimits(),
        })
        # with_analysis=True 下: 可选 ETF 失败在末尾报告 PipelineStageError，但此前已完成增量指标、指数视图刷新、环境与主线计算
        with pytest.raises(daily_pipeline.PipelineStageError, match="etf sync: etf boom"):
            daily_pipeline.run_now(repo, caps, with_analysis=True)
        # 1. 孤儿分区下未跳过当日增量指标计算
        assert len(pipeline_calls) == 1 and pipeline_calls[0].get("new_dates_only") is True
        # 2. 指数完成后立即刷视图, 且可选 ETF 与 laggard 失败未阻断核心环境与主线
        assert "index_views" in events
        assert "regime" in events
        assert "mainline:concept" in events
        assert "mainline:industry" in events
    finally:
        repo.db.close()
