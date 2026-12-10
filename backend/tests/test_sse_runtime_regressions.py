"""Regression tests for SSE bridge, JobStore flush/cancel ordering, UserRuntimeRegistry cache, and daily batch."""
from __future__ import annotations

import json
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import intraday as intraday_api
from app.services import auth as auth_mod
from app.services import pipeline_jobs
from app.services.auth_access import install_auth_middleware
from app.services.pipeline_jobs import JobStore, is_cancelled
from app.services.quote_service import QuoteService
from app.services.shared_runtime import runtime_bus
from app.services.user_context import UserContext, user_scope
from app.services.user_runtime import UserRuntimeRegistry, invalidate_background_active_cache
from app.tickflow.repository import DataStore, KlineRepository, _last_available_rows

# ── 1. [P0 #1] /api/intraday/stream SSE bridge & QuoteSubscriber cleanup ──


def test_intraday_stream_three_consecutive_connections_and_zero_subscriber_leak(
    tmp_path: Path, monkeypatch,
):
    store = auth_mod.get_store(tmp_path)
    admin = store.bootstrap("admin", "InitialPass123!")
    monkeypatch.setattr(intraday_api, "_SSE_SESSION_CHECK_INTERVAL_S", 0.05)

    qs = QuoteService()
    app = FastAPI()
    app.state.auth_store = store
    app.state.quote_service = qs
    app.include_router(intraday_api.router)
    install_auth_middleware(app)

    bridge = intraday_api._runtime_bridge
    with bridge._lock:
        baseline_clients = len(bridge._clients)

    with TestClient(app) as client:
        for attempt in range(3):
            token, _ = store.login("admin", "InitialPass123!", "127.0.0.1", "pytest")
            client.cookies.set("tf_session", token)

            def _push_and_close(idx: int = attempt, tok: str = token) -> None:
                try:
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        if qs._snapshot_subscribers():
                            break
                        time.sleep(0.01)
                    qs._symbol_count = 100 + idx
                    for sub in qs._snapshot_subscribers():
                        sub.notify_quote()
                    runtime_bus.publish(
                        "data_updated",
                        {"datasets": ["config"], "owner_id": admin["id"], "seq": idx},
                        "*",
                    )
                    time.sleep(0.08)
                finally:
                    store.revoke_session(tok)

            pusher = threading.Thread(target=_push_and_close, daemon=True)
            pusher.start()
            resp = client.get("/api/intraday/stream")
            pusher.join(timeout=2.0)

            assert resp.status_code == 200
            seen_events: list[tuple[str, dict]] = []
            current_event: str | None = None
            for raw_line in resp.text.splitlines():
                line = raw_line.strip()
                if line.startswith("event:"):
                    current_event = line.split(":", 1)[1].strip()
                elif line.startswith("data:") and current_event:
                    seen_events.append((current_event, json.loads(line.split(":", 1)[1].strip())))
                    current_event = None

            event_map = dict(seen_events)
            assert "quotes_updated" in event_map
            assert event_map["quotes_updated"]["symbol_count"] == 100 + attempt
            assert "data_updated" in event_map
            assert event_map["data_updated"]["seq"] == attempt

            # 断开连接后订阅者与桥接客户端均归零
            assert len(qs._subscribers) == 0
            with bridge._lock:
                assert len(bridge._clients) == baseline_clients


def test_intraday_stream_unsubscribes_when_bridge_register_fails(tmp_path: Path, monkeypatch):
    store = auth_mod.get_store(tmp_path)
    store.bootstrap("admin", "InitialPass123!")
    token, _ = store.login("admin", "InitialPass123!", "127.0.0.1", "pytest")

    qs = QuoteService()
    app = FastAPI()
    app.state.auth_store = store
    app.state.quote_service = qs
    app.include_router(intraday_api.router)
    install_auth_middleware(app)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("bridge register boom")

    monkeypatch.setattr(intraday_api._runtime_bridge, "register", _boom)

    with TestClient(app) as client:
        client.cookies.set("tf_session", token)
        with pytest.raises(RuntimeError, match="bridge register boom"):
            client.get("/api/intraday/stream")

    assert len(qs._subscribers) == 0


# ── 2. [P1 #5] JobStore out-of-order flush & create() cancel race ────────


def test_job_store_out_of_order_flush_does_not_overwrite_terminal_state(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(pipeline_jobs, "_CANCEL_FLAGS", {})
    store = JobStore(store_dir=tmp_path / "jobs", recover=False)
    job_id, is_new = store.create(timeout_s=60)
    assert is_new

    orig_write_file = store._write_file
    running_paused = threading.Event()
    allow_running_flush = threading.Event()

    def _delayed_write(job: dict, *, seq: int | None = None) -> None:
        if job.get("status") == "running":
            running_paused.set()
            assert allow_running_flush.wait(timeout=3.0)
        orig_write_file(job, seq=seq)

    monkeypatch.setattr(store, "_write_file", _delayed_write)

    t_start = threading.Thread(target=store.start, args=(job_id,))
    t_start.start()
    assert running_paused.wait(timeout=2.0)

    # 另一线程先落盘终态 failed/cancelled
    store.terminate(job_id, "用户手动取消", cancelled=True)
    disk_after_fail = json.loads((tmp_path / "jobs" / f"{job_id}.json").read_text(encoding="utf-8"))
    assert disk_after_fail["status"] == "failed"
    assert disk_after_fail["outcome"] == "cancelled"

    # 放行较早的 running 快照写盘，必须因 seq 过期被跳过，不得覆写终态
    allow_running_flush.set()
    t_start.join(timeout=2.0)

    disk_final = json.loads((tmp_path / "jobs" / f"{job_id}.json").read_text(encoding="utf-8"))
    assert disk_final["status"] == "failed"
    assert disk_final["outcome"] == "cancelled"
    assert store.get(job_id)["status"] == "failed"


def test_job_store_create_registers_cancel_flag_before_exposing_active_id(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(pipeline_jobs, "_CANCEL_FLAGS", {})
    store = JobStore(store_dir=tmp_path / "jobs", recover=False)

    entered_delete = threading.Event()
    resume_create = threading.Event()
    orig_delete_oldest = store._delete_oldest

    def _paused_delete_oldest() -> None:
        entered_delete.set()
        assert resume_create.wait(timeout=3.0)
        orig_delete_oldest()

    monkeypatch.setattr(store, "_delete_oldest", _paused_delete_oldest)

    created: list[tuple[str, bool]] = []
    t_create = threading.Thread(target=lambda: created.append(store.create(timeout_s=60)))
    t_create.start()
    assert entered_delete.wait(timeout=2.0)

    # create() 尚未落盘返回，但 _active_id 已可见；此时并发 terminate 必须命中已注册的 cancel flag
    active = store.active_id()
    assert active is not None
    store.terminate(active, "用户手动取消", cancelled=True)
    assert is_cancelled(active) is True

    resume_create.set()
    t_create.join(timeout=2.0)

    assert created == [(active, True)]
    assert is_cancelled(active) is True
    disk = json.loads((tmp_path / "jobs" / f"{active}.json").read_text(encoding="utf-8"))
    assert disk["status"] == "failed"
    assert disk["outcome"] == "cancelled"


# ── 3. [P2 #7] UserRuntimeRegistry stat paths & write-path invalidations ──


def test_background_active_sig_detects_real_monitor_rules_and_paper_paths(tmp_path: Path, monkeypatch):
    from app.services import preferences
    from app.strategy import monitor_rules, paper

    uid_a, uid_b = "a" * 32, "b" * 32
    # 预建 users 目录与个人根目录，避免根 users/ mtime 变动掩盖子路径签名失效
    for uid in (uid_a, uid_b):
        (tmp_path / "users" / uid / "user_data" / "monitor_rules").mkdir(parents=True)
        (tmp_path / "users" / uid / "paper" / "accounts").mkdir(parents=True)

    list_calls = 0
    users = [{"id": uid_a, "role": "admin"}, {"id": uid_b, "role": "user"}]

    def _list_users():
        nonlocal list_calls
        list_calls += 1
        return users

    monkeypatch.setattr(auth_mod, "get_store", lambda _root: SimpleNamespace(list_active_users=_list_users))
    monkeypatch.setattr(preferences, "get_strategy_monitor_enabled", lambda: False)

    registry = UserRuntimeRegistry(SimpleNamespace(repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))))
    monkeypatch.setattr(registry, "get", lambda user: SimpleNamespace(user=user))

    assert registry.background_active() == []
    assert registry.background_active() == []
    assert list_calls == 1

    # 1. 不手动调 invalidate：直接写入真实 monitor_rules 目录，签名必须变化并重扫
    with user_scope(UserContext(uid_a, "admin", tmp_path)):
        rule = monitor_rules.normalize({
            "id": "r_price_1", "name": "价格监控", "type": "price", "scope": "symbols",
            "symbols": ["000001.SZ"], "conditions": [{"field": "close", "op": ">", "value": 10.0}],
            "enabled": True,
        })
        monitor_rules.save_one(tmp_path, rule)
    assert [r.user.id for r in registry.background_active()] == [uid_a]
    assert list_calls == 2

    # 2. 不手动调 invalidate：直接写入真实 paper/accounts/{id}/account.json，签名必须变化并重扫
    with user_scope(UserContext(uid_b, "user", tmp_path)):
        paper.create_account(tmp_path, 100_000.0, account_id="acc1")
    assert [r.user.id for r in registry.background_active()] == [uid_a, uid_b]
    assert list_calls == 3


def test_write_paths_invalidate_background_active_cache(tmp_path: Path, monkeypatch):
    import asyncio

    from app.api import lots as lots_api
    from app.api import monitor_rules as mr_api
    from app.api import paper as paper_api
    from app.services import collector_proxy, evening_report_monitor
    from app.services import user_runtime as ur_mod

    def _epoch() -> int:
        with ur_mod._BG_ACTIVE_EPOCH_LOCK:
            return ur_mod._BG_ACTIVE_EPOCH

    # 1. collector_proxy 对 /api/lots 写请求触发失效
    collector_app = FastAPI()
    collector_app.state.service_role = "collector"
    collector_app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    collector_app.middleware("http")(collector_proxy.proxy_middleware)

    @collector_app.post("/api/lots")
    def _dummy_lot():
        return {"ok": True}

    before = _epoch()

    async def _post_lot():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=collector_app), base_url="http://collector") as c:
            return await c.post("/api/lots")

    resp = asyncio.run(_post_lot())
    assert resp.status_code == 200
    assert _epoch() > before

    # 2. monitor_rules._sync_engine, lots._reload_engine, paper._invalidate_background_active
    invalidated = []
    fake_registry = SimpleNamespace(
        get=lambda _u: SimpleNamespace(monitor_engine=SimpleNamespace(set_rules=lambda _r: None)),
        invalidate_background_active=lambda: invalidated.append("registry"),
    )
    fake_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
        user_runtimes=fake_registry,
    )))
    owner = UserContext("a" * 32, "admin", tmp_path)
    with user_scope(owner):
        e0 = _epoch()
        mr_api._sync_engine(fake_req)
        assert _epoch() > e0

        e1 = _epoch()
        lots_api._reload_engine(fake_req)
        assert _epoch() > e1

        e2 = _epoch()
        paper_api._invalidate_background_active(fake_req)
        assert _epoch() > e2
    assert len(invalidated) >= 3

    # 3. evening_report_monitor._sync_user & _suspend_user_attack 触发失效
    monkeypatch.setattr(evening_report_monitor, "_registry", fake_registry)
    report = {
        "trade_date": "2026-08-14",
        "next_trade_date": "2026-08-17",
        "version": 1,
        "records": [{
            "symbol": "000001.SZ",
            "selected": True,
            "observation": {
                "pool": {"id": "A"},
                "next_day_plan": {"support_price": 10.0, "stop_price": 9.5},
            },
        }],
    }
    wanted = evening_report_monitor.desired_rules(report)
    with user_scope(owner):
        e3 = _epoch()
        assert evening_report_monitor._sync_user(tmp_path, owner, wanted) is True
        assert _epoch() > e3

        e4 = _epoch()
        assert evening_report_monitor._suspend_user_attack(tmp_path, owner, "2026-08-17", "熔断暂停") is True
        assert _epoch() > e4
    invalidate_background_active_cache()


# ── 4. [P2 #9] KlineRepository.get_daily_batch & KDJ live_agg non-null ──


def _daily_row(symbol: str, day: date, close: float) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [symbol], "date": [day],
        "open": [close], "high": [close], "low": [close], "close": [close],
        "raw_close": [close], "raw_high": [close], "raw_low": [close],
        "volume": [100.0], "amount": [close * 100.0],
    })


def test_get_daily_batch_hits_memory_cache_on_weekend_without_disk_scan(tmp_path: Path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    thu, fri, sun = date(2026, 8, 13), date(2026, 8, 14), date(2026, 8, 16)
    try:
        hist = pl.concat([_daily_row("000001.SZ", thu, 10.0), _daily_row("000001.SZ", fri, 11.0)])
        repo.append_enriched(hist)
        repo._enriched_history_cache = hist
        repo._enriched_history_start = thu
        repo._enriched_history_generation = repo.get_matrix_data_generation("stock")

        monkeypatch.setattr(
            repo,
            "_scan_daily_batch",
            lambda *_a, **_kw: pytest.fail("weekend query with no newer partition must hit memory cache"),
        )
        out = repo.get_daily_batch(["000001.SZ"], thu, sun, ["symbol", "date", "close"])
        assert out["date"].to_list() == [thu, fri]
        assert out["close"].to_list() == [10.0, 11.0]
    finally:
        repo.db.close()


def test_get_daily_batch_fallback_merges_live_snapshot(tmp_path: Path):
    repo = KlineRepository(DataStore(tmp_path))
    d1, d2, d3 = date(2026, 8, 10), date(2026, 8, 11), date(2026, 8, 12)
    try:
        repo.append_enriched(pl.concat([_daily_row("000001.SZ", d1, 10.0), _daily_row("000001.SZ", d2, 11.0)]))
        # 故意令内存历史缓存起点晚于 start，强制触发 _scan_daily_batch 磁盘回退路径
        repo._enriched_history_cache = _daily_row("000001.SZ", d2, 11.0)
        repo._enriched_history_start = d2
        repo._enriched_history_generation = repo.get_matrix_data_generation("stock")

        # 注入 d3 盘中实时快照（未写盘）
        live_d3 = _daily_row("000001.SZ", d3, 12.5)
        repo.install_shared_snapshot({"_enriched_cache": live_d3}, {"_enriched_cache_date": d3.isoformat()})

        out = repo.get_daily_batch(["000001.SZ"], d1, d3, ["symbol", "date", "close"])
        assert out["date"].to_list() == [d1, d2, d3]
        assert out["close"].to_list() == [10.0, 11.0, 12.5]

        # 实时快照覆盖磁盘上已有同日 d2 记录时，回退路径也必须采用实时值
        live_d2 = _daily_row("000001.SZ", d2, 11.8)
        repo.install_shared_snapshot({"_enriched_cache": live_d2}, {"_enriched_cache_date": d2.isoformat()})
        out_override = repo.get_daily_batch(["000001.SZ"], d1, d2, ["symbol", "date", "close"])
        assert out_override["date"].to_list() == [d1, d2]
        assert out_override["close"].to_list() == [10.0, 11.8]
    finally:
        repo.db.close()


def test_last_available_rows_preserves_last_non_null_kdj_state():
    d0 = date(2026, 8, 10)
    df = pl.DataFrame({
        "symbol": ["000001.SZ"] * 3,
        "date": [d0, d0 + timedelta(days=1), d0 + timedelta(days=2)],
        "close": [10.0, 10.0, 10.0],
        "kdj_k": [52.5, None, None],
        "kdj_d": [48.0, None, None],
    })
    res = _last_available_rows(df, d0 + timedelta(days=2), non_null_cols=("kdj_k", "kdj_d"))
    row = res.to_dicts()[0]
    assert row["date"] == d0 + timedelta(days=2)
    assert row["kdj_k"] == 52.5
    assert row["kdj_d"] == 48.0
