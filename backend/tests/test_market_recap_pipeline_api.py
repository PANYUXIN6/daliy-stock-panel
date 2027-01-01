"""四步白盒复盘与全局记忆库 HTTP API 契约、权限与计费前置校验测试。"""
from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api import market_recap
from app.jobs import daily_pipeline
from app.services import ai_credit_stream, ai_provider, recap_memories, recap_pipeline, recap_slices
from app.services.ai_credits import CreditError, CreditStore
from app.services.auth import AuthStore
from app.services.auth_access import install_auth_middleware
from app.services.evening_report_store import atomic_json
from app.services.recap_memories import STAGE_IDS


def _stage_json(stage: str, *, suffix: str = "") -> str:
    payload: dict = {
        "stage": stage,
        "verdict_tag": f"{stage[:6]}结论{suffix}"[:24],
        "summary_80c": f"{stage} 摘要{suffix}"[:80],
        "key_points": ["要点 1"],
        "cited_memory_ids": ["M01", "M04", "M05", "M06"],
    }
    if stage == "index_style":
        payload["direction_bias"] = "bullish"
    elif stage == "abnormal_ecology":
        payload["regime_preference"] = "multi_wave"
        payload["benchmark_symbols"] = ["000001.SZ"]
    elif stage == "branch_verdict":
        payload["branch_verdicts"] = [
            {"sector_id": "S1", "sector_name": "算力", "tag": "真主线扩张", "reason": "强势扩张"}
        ]
    elif stage == "core_expectation":
        payload["stock_warnings"] = [
            {"symbol": "000001.SZ", "name": "算力龙", "polarity": "positive_karwei", "tag": "卡位强势", "reason": "主动走强"}
        ]
    return json.dumps(payload, ensure_ascii=False)


def _api_mock_slice(day: str, stage: str) -> dict:
    if stage == "index_style":
        return {
            "as_of": day,
            "stage": stage,
            "market_amount": {"today": None, "prev": None, "percentile": {"60": None}},
            "indices": {
                "000001.SH": {
                    "continuous_days": 5,
                    "daily": [["2026-10-19", 3000.0, 3010.0, 2990.0, 3005.0, 0.002], [day, 3005.0, 3020.0, 3000.0, 3015.0, 0.003]],
                },
                "399006.SZ": {
                    "continuous_days": 5,
                    "daily": [["2026-10-19", 2000.0, 2010.0, 1990.0, 2005.0, 0.002], [day, 2005.0, 2020.0, 2000.0, 2015.0, 0.005]],
                },
            },
        }
    if stage == "abnormal_ecology":
        return {"as_of": day, "stage": stage, "samples": [{"symbol": "000001.SZ", "name": "算力龙"}]}
    if stage == "branch_verdict":
        return {
            "as_of": day,
            "stage": stage,
            "top_branches": [{"sector_id": "S1", "sector_name": "算力", "mid_health": {"mid_big_loss_rate": 0.1}, "seal_sequence": []}],
        }
    return {
        "as_of": day,
        "stage": stage,
        "evening_report_available": True,
        "stocks": [{"symbol": "000001.SZ", "name": "算力龙", "remaining_abnormal_headroom": {"status": "known"}, "beta_pos": 1.2, "beta_neg": 0.8}],
    }


def _count_credit_tasks(tmp_path) -> int:
    store = CreditStore(tmp_path)
    with store._connection() as db:
        return db.execute("SELECT COUNT(*) FROM credit_tasks").fetchone()[0]


@pytest.fixture
def pipeline_api_client(tmp_path, monkeypatch):
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_provider, "ai_configured", lambda: True)
    monkeypatch.setattr(ai_provider, "current_ai_model", lambda: "deepseek-flash")
    monkeypatch.setattr(ai_provider, "current_ai_provider", lambda: "openai_compat")

    store = AuthStore(tmp_path)
    store.bootstrap("admin", "initial-secret")
    admin_token, _ = store.login("admin", "initial-secret", "test", "")
    store.create_user("guest", "temporary-secret")
    tok, _ = store.login("guest", "temporary-secret", "test", "")
    guest_token, _ = store.change_password(tok, "temporary-secret", "changed-secret")

    app = FastAPI()
    app.state.auth_store = store
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.state.service_role = "collector"
    app.include_router(market_recap.router)

    @app.exception_handler(CreditError)
    async def credit_error(_request, exc):
        return JSONResponse({"detail": exc.detail, "code": exc.code}, status_code=exc.status)

    install_auth_middleware(app)
    with TestClient(app) as client:
        yield client, tmp_path, admin_token, guest_token


def test_non_admin_forbidden_on_all_writes_and_allowed_on_reads(pipeline_api_client):
    client, tmp_path, _admin_token, guest_token = pipeline_api_client
    client.cookies.set("tf_session", guest_token)

    # 只读 GET 允许普通登录用户访问；GET /memories 严格只读不写盘
    mem_resp = client.get("/api/market-recap/memories")
    assert mem_resp.status_code == 200
    assert len(mem_resp.json()["cards"]) == 6
    assert not recap_memories.memories_path(tmp_path).exists()

    dates_empty = client.get("/api/market-recap/pipeline/dates").json()
    assert dates_empty["dates"] == []
    assert isinstance(dates_empty["default_date"], str) and len(dates_empty["default_date"]) == 10
    assert client.get("/api/market-recap/pipeline/archive", params={"date": "2026-10-20"}).json() == {
        "status": "not_run",
        "date": "2026-10-20",
    }
    assert client.get("/api/market-recap/pipeline/summary", params={"date": "2026-10-20"}).json()["status"] == "not_run"

    # 全部写/LLM/推送接口普通用户均返 403，且不创建任何 CreditTask
    write_calls = [
        ("POST", "/api/market-recap/pipeline/run", {"as_of": "2026-10-20"}),
        ("POST", "/api/market-recap/pipeline/rerun", {"as_of": "2026-10-20", "stage": "index_style"}),
        ("POST", "/api/market-recap/pipeline/push", {"date": "2026-10-20"}),
        ("POST", "/api/market-recap/memories", {"stage": "index_style", "title": "t", "condition": "c", "principle": "p"}),
        ("PUT", "/api/market-recap/memories/M01", {"title": "new"}),
        ("DELETE", "/api/market-recap/memories/M01", None),
        ("POST", "/api/market-recap/memories/batch", {"cards": []}),
        ("POST", "/api/market-recap/memories/distill", {"source_text": "外部复盘文本"}),
    ]
    for method, path, body in write_calls:
        resp = client.request(method, path, json=body)
        assert resp.status_code == 403, f"{method} {path} expected 403, got {resp.status_code}"
    assert _count_credit_tasks(tmp_path) == 0


def test_prechecks_fail_before_creating_orphan_credit_tasks(pipeline_api_client, monkeypatch):
    client, tmp_path, admin_token, _guest_token = pipeline_api_client
    client.cookies.set("tf_session", admin_token)

    # 1. 无切片数据 -> 400 SLICE_DATA_UNAVAILABLE，0 孤立计费单
    resp1 = client.post("/api/market-recap/pipeline/run", json={"as_of": "2026-10-20"})
    assert resp1.status_code == 400
    assert resp1.json()["code"] == "SLICE_DATA_UNAVAILABLE"
    assert _count_credit_tasks(tmp_path) == 0

    # 2. 单步重跑缺前置 -> 400 UPSTREAM_STAGE_MISSING，0 孤立计费单
    resp2 = client.post(
        "/api/market-recap/pipeline/rerun",
        json={"as_of": "2026-10-20", "stage": "branch_verdict"},
    )
    assert resp2.status_code == 400
    assert resp2.json()["code"] == "UPSTREAM_STAGE_MISSING"
    assert _count_credit_tasks(tmp_path) == 0

    # 3. 同日并发冲突 -> 409 PIPELINE_ALREADY_RUNNING，0 孤立计费单
    monkeypatch.setattr(
        recap_slices,
        "check_slice_availability",
        lambda _dir, _day: {"evening_report_available": True, "degraded_without_evening_report": False},
    )
    lock_token = recap_pipeline.acquire_run("2026-10-20")
    assert lock_token is not None
    try:
        resp3 = client.post("/api/market-recap/pipeline/run", json={"as_of": "2026-10-20"})
        assert resp3.status_code == 409
        assert resp3.json()["code"] == "PIPELINE_ALREADY_RUNNING"
        assert _count_credit_tasks(tmp_path) == 0
    finally:
        recap_pipeline.release_run("2026-10-20", owner=lock_token)


def test_admin_pipeline_run_rerun_push_and_guest_shared_read(pipeline_api_client, monkeypatch):
    client, tmp_path, admin_token, guest_token = pipeline_api_client
    monkeypatch.setattr(
        recap_slices,
        "check_slice_availability",
        lambda _dir, _day: {"evening_report_available": True, "degraded_without_evening_report": False},
    )
    monkeypatch.setattr(
        recap_slices,
        "build_stage_slice",
        lambda _dir, day, stage: (
            _api_mock_slice(day, stage),
            {"evening_report_available": True, "degraded_without_evening_report": False},
        ),
    )

    counter = {"i": 0}

    async def fake_generate(_msgs, **_kw):
        stage = STAGE_IDS[counter["i"] % 4]
        counter["i"] += 1
        return _stage_json(stage)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_generate)

    client.cookies.set("tf_session", admin_token)
    run_resp = client.post("/api/market-recap/pipeline/run", json={"as_of": "2026-10-20"})
    assert run_resp.status_code == 200
    events = [json.loads(line) for line in run_resp.text.splitlines() if line.strip()]
    assert [e["stage"] for e in events if e["type"] == "stage_done"] == list(STAGE_IDS)
    assert events[-1]["type"] == "done"
    assert _count_credit_tasks(tmp_path) == 1

    # 校验 CreditTask 已按 stage_done 结算为 success
    with CreditStore(tmp_path)._connection() as db:
        state = db.execute("SELECT state FROM credit_tasks").fetchone()["state"]
    assert state == "success"

    # 单步重跑第 2 步
    async def rerun_gen(_msgs, **_kw):
        return _stage_json("abnormal_ecology", suffix="2")

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", rerun_gen)
    rerun_resp = client.post(
        "/api/market-recap/pipeline/rerun",
        json={"as_of": "2026-10-20", "stage": "abnormal_ecology", "reuse_slice": True},
    )
    assert rerun_resp.status_code == 200
    rerun_events = [json.loads(line) for line in rerun_resp.text.splitlines() if line.strip()]
    assert any(e["type"] == "stage_done" and e["stage"] == "abnormal_ecology" for e in rerun_events)

    # 普通用户可只读读取共享归档与影子摘要
    client.cookies.set("tf_session", guest_token)
    dates_after = client.get("/api/market-recap/pipeline/dates").json()
    assert dates_after["dates"] == ["2026-10-20"]
    assert isinstance(dates_after["default_date"], str) and len(dates_after["default_date"]) == 10
    arch = client.get("/api/market-recap/pipeline/archive", params={"date": "2026-10-20"}).json()
    assert arch["status"] == "ok"
    assert arch["archive"]["stages"]["branch_verdict"]["stale_upstream"] is True
    summary = client.get("/api/market-recap/pipeline/summary", params={"date": "2026-10-20"}).json()
    assert summary["status"] == "ok"
    assert summary["branch_badges"]["S1"]["stale_upstream"] is True

    # 管理员推送简报（无归档返 404，有归档返 push_review_channels 结果）
    client.cookies.set("tf_session", admin_token)
    assert client.post("/api/market-recap/pipeline/push", json={"date": "2026-10-21"}).status_code == 404
    monkeypatch.setattr(
        daily_pipeline,
        "push_review_channels",
        lambda *_a, **_kw: {"pushed": True, "channels": [{"channel": "feishu", "status": "sent"}]},
    )
    push_resp = client.post("/api/market-recap/pipeline/push", json={"date": "2026-10-20"})
    assert push_resp.status_code == 200
    assert push_resp.json() == {"pushed": True, "channels": [{"channel": "feishu", "status": "sent"}]}


def test_admin_memories_crud_batch_and_distill_routes(pipeline_api_client, monkeypatch):
    client, tmp_path, admin_token, _guest_token = pipeline_api_client
    client.cookies.set("tf_session", admin_token)

    # CRUD (create defaults to pending + enabled=False + revision=1)
    created = client.post(
        "/api/market-recap/memories",
        json={"stage": "index_style", "title": "新卡", "condition": "条件", "principle": "准则"},
    )
    assert created.status_code == 201
    created_body = created.json()
    card_id = created_body["id"]
    assert created_body["enabled"] is False
    assert created_body["verification_status"] == "pending"
    assert created_body["revision"] == 1
    assert created_body["invalidation_condition"] == ""

    updated = client.put(f"/api/market-recap/memories/{card_id}", json={"enabled": True})
    assert updated.status_code == 200
    assert updated.json()["enabled"] is True
    assert updated.json()["revision"] == 1
    assert client.put("/api/market-recap/memories/M_missing", json={"title": "x"}).status_code == 404

    deleted = client.delete(f"/api/market-recap/memories/{card_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": card_id}
    assert client.delete("/api/market-recap/memories/M_missing").status_code == 404

    # Batch create defaults to pending + enabled=False + revision=1
    batch = client.post(
        "/api/market-recap/memories/batch",
        json={"cards": [{"stage": "branch_verdict", "title": "批卡", "condition": "c", "principle": "p"}]},
    )
    assert batch.status_code == 201
    assert len(batch.json()["cards"]) == 1
    assert batch.json()["cards"][0]["enabled"] is False
    assert batch.json()["cards"][0]["verification_status"] == "pending"
    assert batch.json()["cards"][0]["revision"] == 1

    # Distill 成功（200，提取 invalidation_condition）
    async def good_distill(_msgs, **_kw):
        return json.dumps(
            {
                "drafts": [
                    {
                        "stage": "core_expectation",
                        "title": "蒸馏卡",
                        "condition": "c",
                        "principle": "p",
                        "invalidation_condition": "放量反包失效",
                        "source_note": "",
                    }
                ]
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(recap_memories.ai_provider, "generate_ai_text", good_distill)
    ok_resp = client.post(
        "/api/market-recap/memories/distill",
        json={"source_text": "今天核心股走弱", "source_note": "复盘摘录"},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["drafts"][0]["source_note"] == "复盘摘录"
    assert ok_resp.json()["drafts"][0]["invalidation_condition"] == "放量反包失效"

    # Distill 重试仍非法 -> 502 AI_SCHEMA_INVALID，且任务结算为 failed
    async def bad_distill(_msgs, **_kw):
        return "not-json"

    monkeypatch.setattr(recap_memories.ai_provider, "generate_ai_text", bad_distill)
    bad_resp = client.post(
        "/api/market-recap/memories/distill",
        json={"source_text": "测试非法输出"},
    )
    assert bad_resp.status_code == 502
    assert bad_resp.json()["code"] == "AI_SCHEMA_INVALID"

    with CreditStore(tmp_path)._connection() as db:
        states = [row["state"] for row in db.execute("SELECT state FROM credit_tasks ORDER BY created_at")]
    assert states == ["success", "failed"]


def test_archive_without_date_returns_default_as_of_when_not_run(pipeline_api_client):
    client, tmp_path, _admin_token, guest_token = pipeline_api_client
    atomic_json(
        tmp_path / "calendar" / "trading_days.json",
        {"days": ["2026-10-16", "2026-10-19", "2026-10-20"], "start": "2026-10-16", "end": "2026-10-20"},
    )
    client.cookies.set("tf_session", guest_token)
    resp = client.get("/api/market-recap/pipeline/archive")
    assert resp.status_code == 200
    assert resp.json() == {"status": "not_run", "date": "2026-10-20"}


def test_memory_write_routes_return_503_without_overwriting_unreadable_file(pipeline_api_client):
    client, tmp_path, admin_token, _guest_token = pipeline_api_client
    assert recap_memories.ensure_seeded(tmp_path) is True
    path = recap_memories.memories_path(tmp_path)
    original_bytes = path.read_bytes()

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 用户不受 chmod 0o000 读权限限制")

    client.cookies.set("tf_session", admin_token)
    os.chmod(path, 0o000)
    try:
        r_create = client.post(
            "/api/market-recap/memories",
            json={"stage": "index_style", "title": "新卡", "condition": "c", "principle": "p"},
        )
        r_batch = client.post(
            "/api/market-recap/memories/batch",
            json={"cards": [{"stage": "branch_verdict", "title": "批卡", "condition": "c", "principle": "p"}]},
        )
        r_put = client.put("/api/market-recap/memories/M01", json={"title": "改名"})
        r_del = client.delete("/api/market-recap/memories/M01")
    finally:
        os.chmod(path, 0o644)

    for resp in (r_create, r_batch, r_put, r_del):
        assert resp.status_code == 503
        assert resp.json()["code"] == "MEMORY_STORAGE_UNAVAILABLE"
    assert path.read_bytes() == original_bytes
    assert len(recap_memories.list_memories(tmp_path)["cards"]) == 6


async def test_asgi_abc_lock_handoff_prevents_concurrent_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_provider, "ai_configured", lambda: True)
    monkeypatch.setattr(ai_provider, "current_ai_model", lambda: "deepseek-flash")
    monkeypatch.setattr(ai_provider, "current_ai_provider", lambda: "openai_compat")
    monkeypatch.setattr(
        recap_slices,
        "check_slice_availability",
        lambda _dir, _day: {"evening_report_available": True, "degraded_without_evening_report": False},
    )
    monkeypatch.setattr(
        recap_slices,
        "build_stage_slice",
        lambda _dir, day, stage: (
            _api_mock_slice(day, stage),
            {"evening_report_available": True, "degraded_without_evening_report": False},
        ),
    )

    store = AuthStore(tmp_path)
    store.bootstrap("admin", "initial-secret")
    admin_token, _ = store.login("admin", "initial-secret", "test", "")

    app = FastAPI()
    app.state.auth_store = store
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.state.service_role = "collector"
    app.include_router(market_recap.router)
    install_auth_middleware(app)

    as_of = "2026-10-20"
    b_entered_llm = asyncio.Event()
    release_b = asyncio.Event()
    a_paused_in_outer_finally = asyncio.Event()
    release_a_outer = asyncio.Event()
    active_phase = {"mode": "A", "idx": 0}
    captured_owners: list[str] = []

    orig_acquire = recap_pipeline.acquire_run

    def spy_acquire(day: str, owner: str | None = None):
        tok = orig_acquire(day, owner=owner)
        if tok is not None:
            captured_owners.append(tok)
        return tok

    monkeypatch.setattr(recap_pipeline, "acquire_run", spy_acquire)

    orig_finish = ai_credit_stream.finish_credit_task
    finish_calls = {"n": 0}

    async def gated_finish(task, outcome: str) -> None:
        await orig_finish(task, outcome)
        finish_calls["n"] += 1
        # A 的内层生成器已经执行完毕（第 2 次 finish_credit_task 位于 CreditStreamingResponse.__call__ finally），
        # 在 _ReleasingCreditStreamingResponse.__call__ 外层释放锁之前暂停 A
        if active_phase["mode"] == "A" and outcome == "cancelled":
            a_paused_in_outer_finally.set()
            await release_a_outer.wait()

    monkeypatch.setattr(ai_credit_stream, "finish_credit_task", gated_finish)

    async def fake_generate(_msgs, **_kw):
        stage = STAGE_IDS[active_phase["idx"] % 4]
        active_phase["idx"] += 1
        if active_phase["mode"] == "B" and stage == "index_style":
            b_entered_llm.set()
            await release_b.wait()
        return _stage_json(stage)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_generate)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        cookies={"tf_session": admin_token},
    ) as client:
        # 1) 启动 A；当 A 生成器结束但外层 ASGI 响应尚未退出 finally 时，锁仍由 A 持有，B 必须返回 409
        task_a = asyncio.create_task(client.post("/api/market-recap/pipeline/run", json={"as_of": as_of}))
        await asyncio.wait_for(a_paused_in_outer_finally.wait(), timeout=5.0)
        resp_b_early = await client.post("/api/market-recap/pipeline/run", json={"as_of": as_of})
        assert resp_b_early.status_code == 409
        assert resp_b_early.json()["code"] == "PIPELINE_ALREADY_RUNNING"

        # 2) 模拟极端交接：即使 A 持有的锁先释放让 B 拿到锁，随后 A 的外层 finally 执行，也绝不误释放 B 的锁
        owner_a = captured_owners[0]
        assert recap_pipeline.release_run(as_of, owner=owner_a) is True
        active_phase["mode"] = "B"
        active_phase["idx"] = 0
        task_b = asyncio.create_task(client.post("/api/market-recap/pipeline/run", json={"as_of": as_of}))
        await asyncio.wait_for(b_entered_llm.wait(), timeout=5.0)

        # 放行 A 的外层 finally（调用 _release_once -> release_run(as_of, owner=owner_a)）
        release_a_outer.set()
        resp_a = await asyncio.wait_for(task_a, timeout=5.0)
        assert resp_a.status_code == 200

        # 此时 B 仍在运行，锁必须仍归 B 持有 -> C 返回 409 PIPELINE_ALREADY_RUNNING
        resp_c_conflict = await client.post("/api/market-recap/pipeline/run", json={"as_of": as_of})
        assert resp_c_conflict.status_code == 409
        assert resp_c_conflict.json()["code"] == "PIPELINE_ALREADY_RUNNING"

        # 3) 放行 B 完成后，C 才能成功进入并返回 200
        release_b.set()
        resp_b = await asyncio.wait_for(task_b, timeout=5.0)
        assert resp_b.status_code == 200

        active_phase["mode"] = "C"
        active_phase["idx"] = 0
        resp_c_ok = await client.post("/api/market-recap/pipeline/run", json={"as_of": as_of})
        assert resp_c_ok.status_code == 200


def test_pipeline_dates_exposes_latest_available_trade_date_on_weekend(pipeline_api_client, monkeypatch):
    """P2-7 回归：26 日有归档、27 日有收盘行情无归档、周六 28 日首次进入时返回 default_date=27 日且不破坏 archive 契约。"""
    from datetime import date

    from app.services import market_eye
    from app.services.evening_report_rules import SELECTION_POLICY_VERSION
    from app.services.evening_report_store import EveningReportStore

    client, tmp_path, _admin_token, guest_token = pipeline_api_client
    monkeypatch.setattr(recap_slices, "cn_today", lambda: date(2026, 11, 28))
    atomic_json(
        tmp_path / "calendar" / "trading_days.json",
        {"days": ["2026-11-25", "2026-11-26", "2026-11-27"], "start": "2026-11-25", "end": "2026-11-27"},
    )
    # 26 日已有四步复盘归档与晚报
    atomic_json(
        recap_pipeline.archive_path(tmp_path, "2026-11-26"),
        {"as_of": "2026-11-26", "status": "completed", "stages": {}},
    )
    EveningReportStore(tmp_path).save(
        "2026-11-26",
        {"trade_date": "2026-11-26", "selection_policy_version": SELECTION_POLICY_VERSION, "branches": [], "records": [], "selected": [], "audit": {}},
        {"stock_generation": "g1", "cutoff": "16:00"},
    )
    # 27 日收盘行情（盘眼收盘快照）可用，尚未运行四步复盘归档
    market_eye.save_snapshot(tmp_path, {"version": "market-eye-v2", "trade_date": "2026-11-27", "slot": "close"})

    client.cookies.set("tf_session", guest_token)
    dates_resp = client.get("/api/market-recap/pipeline/dates")
    assert dates_resp.status_code == 200
    assert dates_resp.json() == {"dates": ["2026-11-26"], "default_date": "2026-11-27"}

    # 既有契约保持不变：无参 /pipeline/archive 仍取最新归档日 2026-11-26
    arch_resp = client.get("/api/market-recap/pipeline/archive")
    assert arch_resp.status_code == 200
    assert arch_resp.json()["status"] == "ok"
    assert arch_resp.json()["archive"]["as_of"] == "2026-11-26"


def test_pipeline_dates_picks_mainline_only_trade_date_and_ignores_bad_eye_files(pipeline_api_client, monkeypatch):
    """P2-7 边界回归：26 日有晚报与归档、27 日仅有概念 mainline_history（无盘眼/晚报）、周六 28 日仍返 default_date=27 日。"""
    from datetime import date

    import polars as pl

    from app.services.evening_report_rules import SELECTION_POLICY_VERSION
    from app.services.evening_report_store import EveningReportStore
    from app.services.market_mainline import mainline_path

    client, tmp_path, _admin_token, guest_token = pipeline_api_client
    monkeypatch.setattr(recap_slices, "cn_today", lambda: date(2026, 11, 28))
    atomic_json(
        tmp_path / "calendar" / "trading_days.json",
        {"days": ["2026-11-25", "2026-11-26", "2026-11-27"], "start": "2026-11-25", "end": "2026-11-27"},
    )
    atomic_json(
        recap_pipeline.archive_path(tmp_path, "2026-11-26"),
        {"as_of": "2026-11-26", "status": "completed", "stages": {}},
    )
    EveningReportStore(tmp_path).save(
        "2026-11-26",
        {"trade_date": "2026-11-26", "selection_policy_version": SELECTION_POLICY_VERSION, "branches": [], "records": [], "selected": [], "audit": {}},
        {"stock_generation": "g1", "cutoff": "16:00"},
    )
    ml_p = mainline_path(tmp_path)
    ml_p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame([
        {"date": date(2026, 11, 27), "kind": "concept", "member": "AI算力", "rank": 1, "score": 90.0},
    ]).write_parquet(ml_p)
    eye_dir = tmp_path / "market_eye" / "slot=close"
    eye_dir.mkdir(parents=True, exist_ok=True)
    (eye_dir / "date=2026-11-99.json").write_text('{"trade_date":"2026-11-99"}', encoding="utf-8")
    (eye_dir / "date=2026-11-30.json").write_text('{"trade_date":"2026-11-30"}', encoding="utf-8")

    client.cookies.set("tf_session", guest_token)
    dates_resp = client.get("/api/market-recap/pipeline/dates")
    assert dates_resp.status_code == 200
    assert dates_resp.json() == {"dates": ["2026-11-26"], "default_date": "2026-11-27"}



def test_memory_lifecycle_validation_and_pipeline_skipped_http_contracts(pipeline_api_client, monkeypatch):
    client, _tmp_path, admin_token, _guest_token = pipeline_api_client
    client.cookies.set("tf_session", admin_token)

    # POST 校验：deprecated+enabled=True 与跨环节 data_requirements 均被拒绝（422）
    bad_dep = client.post(
        "/api/market-recap/memories",
        json={"stage": "index_style", "title": "t", "condition": "c", "principle": "p", "verification_status": "deprecated", "enabled": True},
    )
    assert bad_dep.status_code == 422
    bad_req = client.post(
        "/api/market-recap/memories",
        json={"stage": "branch_verdict", "title": "t", "condition": "c", "principle": "p", "data_requirements": {"all_of": ["sh_daily_2d"]}},
    )
    assert bad_req.status_code == 422

    # 创建带 data_requirements 的 index_style 卡并验证状态与版本流转
    created = client.post(
        "/api/market-recap/memories",
        json={
            "stage": "index_style",
            "title": "需缩量数据",
            "condition": "条件",
            "principle": "思路",
            "data_requirements": {"all_of": ["market_amount_60d"]},
        },
    )
    assert created.status_code == 201
    cid = created.json()["id"]

    # 切换 stage 时原有 data_requirements 不兼容 -> 400 INVALID_DATA_REQUIREMENTS（中文文案不暴露内部键）
    bad_stage = client.put(f"/api/market-recap/memories/{cid}", json={"stage": "branch_verdict"})
    assert bad_stage.status_code == 400
    bad_stage_body = bad_stage.json()
    assert bad_stage_body["code"] == "INVALID_DATA_REQUIREMENTS"
    assert "沪深60日成交额分位" in bad_stage_body["detail"]
    assert "分支主线与轮动证伪" in bad_stage_body["detail"]
    assert "market_amount_60d" not in bad_stage_body["detail"]
    assert "branch_verdict" not in bad_stage_body["detail"]

    # verified 卡实质修改 -> 200, revision=2, verification_status="pending", enabled=False
    client.put(f"/api/market-recap/memories/{cid}", json={"verification_status": "verified", "enabled": True})
    reverted = client.put(f"/api/market-recap/memories/{cid}", json={"principle": "修改后思路"})
    assert reverted.status_code == 200
    assert reverted.json()["revision"] == 2
    assert reverted.json()["verification_status"] == "pending"
    assert reverted.json()["enabled"] is False

    # deprecated 自动停用且拒绝再次启用 -> 400 DEPRECATED_CARD_CANNOT_ENABLE
    dep = client.put(f"/api/market-recap/memories/{cid}", json={"verification_status": "deprecated"})
    assert dep.status_code == 200 and dep.json()["enabled"] is False
    reenable = client.put(f"/api/market-recap/memories/{cid}", json={"enabled": True})
    assert reenable.status_code == 400 and reenable.json()["code"] == "DEPRECATED_CARD_CANNOT_ENABLE"

    # 恢复启用后跑流水线，切片缺 market_amount_60d -> stage_slice 与 archive 返回 skipped_memories
    client.put(f"/api/market-recap/memories/{cid}", json={"verification_status": "pending", "enabled": True})
    monkeypatch.setattr(
        recap_slices,
        "check_slice_availability",
        lambda _dir, _day: {"evening_report_available": True, "degraded_without_evening_report": False},
    )
    monkeypatch.setattr(
        recap_slices,
        "build_stage_slice",
        lambda _dir, day, stage: (
            _api_mock_slice(day, stage),
            {"evening_report_available": True, "degraded_without_evening_report": False},
        ),
    )
    idx = {"n": 0}

    async def fake_gen(_msgs, **_kw):
        s = STAGE_IDS[idx["n"] % 4]
        idx["n"] += 1
        return _stage_json(s)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", fake_gen)
    run_resp = client.post("/api/market-recap/pipeline/run", json={"as_of": "2026-10-20"})
    assert run_resp.status_code == 200
    evts = [json.loads(line) for line in run_resp.text.splitlines() if line.strip()]
    s1_evt = next(e for e in evts if e["type"] == "stage_slice" and e["stage"] == "index_style")
    assert [s["id"] for s in s1_evt["skipped_memories"]] == [cid]
    assert s1_evt["skipped_memories"][0]["revision"] == 2

    arch = client.get("/api/market-recap/pipeline/archive", params={"date": "2026-10-20"}).json()
    assert [s["id"] for s in arch["archive"]["stages"]["index_style"]["skipped_memories"]] == [cid]



def test_reordering_data_requirements_preserves_verified_status_and_revision(pipeline_api_client):
    client, _tmp_path, admin_token, _guest_token = pipeline_api_client
    client.cookies.set("tf_session", admin_token)

    created = client.post(
        "/api/market-recap/memories",
        json={
            "stage": "index_style",
            "title": "多维条件排序测试卡",
            "condition": "条件",
            "principle": "思路",
            "data_requirements": {
                "all_of": ["sh_position_20d", "breadth_2d"],
                "any_of": ["sh_daily_nine", "sh_intraday_5d"],
                "optional": ["market_amount_ytd", "previous_view"],
            },
        },
    )
    assert created.status_code == 201
    cid = created.json()["id"]

    verified = client.put(
        f"/api/market-recap/memories/{cid}",
        json={"verification_status": "verified", "enabled": True},
    )
    assert verified.status_code == 200
    assert verified.json()["revision"] == 1
    assert verified.json()["verification_status"] == "verified"
    assert verified.json()["enabled"] is True

    # 仅重排 all_of / any_of / optional 顺序：语义未变，不递增 revision、不回落 pending、不自动停用，且持久化新顺序
    reordered_reqs = {
        "all_of": ["breadth_2d", "sh_position_20d"],
        "any_of": ["sh_intraday_5d", "sh_daily_nine"],
        "optional": ["previous_view", "market_amount_ytd"],
    }
    res = client.put(
        f"/api/market-recap/memories/{cid}",
        json={"data_requirements": reordered_reqs},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["revision"] == 1
    assert body["verification_status"] == "verified"
    assert body["enabled"] is True
    assert body["data_requirements"] == reordered_reqs

    # 再次 GET 确认新顺序已持久化
    listed = client.get("/api/market-recap/memories", params={"stage": "index_style"}).json()["cards"]
    stored = next(c for c in listed if c["id"] == cid)
    assert stored["data_requirements"] == reordered_reqs
    assert stored["revision"] == 1 and stored["verification_status"] == "verified" and stored["enabled"] is True

    # 跨桶移动（previous_view 从 optional 移到 all_of）属于实质逻辑变更 -> revision=2、回落 pending、自动停用
    moved = client.put(
        f"/api/market-recap/memories/{cid}",
        json={
            "data_requirements": {
                "all_of": ["breadth_2d", "sh_position_20d", "previous_view"],
                "any_of": ["sh_intraday_5d", "sh_daily_nine"],
                "optional": ["market_amount_ytd"],
            }
        },
    )
    assert moved.status_code == 200
    assert moved.json()["revision"] == 2
    assert moved.json()["verification_status"] == "pending"
    assert moved.json()["enabled"] is False

    # None 与空 CardDataRequirements() 语义等价，不触发改版回落
    empty_card = client.post(
        "/api/market-recap/memories",
        json={"stage": "index_style", "title": "无依赖卡", "condition": "c", "principle": "p"},
    ).json()
    client.put(f"/api/market-recap/memories/{empty_card['id']}", json={"verification_status": "verified", "enabled": True})
    noop_empty = client.put(
        f"/api/market-recap/memories/{empty_card['id']}",
        json={"data_requirements": {"all_of": [], "any_of": [], "optional": []}},
    )
    assert noop_empty.status_code == 200
    assert noop_empty.json()["revision"] == 1
    assert noop_empty.json()["verification_status"] == "verified"
    assert noop_empty.json()["enabled"] is True


def test_memories_attach_current_revision_stats_and_archive_exposes_scorecard(pipeline_api_client):
    from app.services import recap_scorecard

    client, tmp_path, admin_token, guest_token = pipeline_api_client
    atomic_json(
        recap_pipeline.archive_path(tmp_path, "2026-10-20"),
        {
            "version": recap_pipeline.PIPELINE_VERSION,
            "as_of": "2026-10-20",
            "status": "completed",
            "updated_at": "2026-10-20T16:10:00+08:00",
            "evening_report_available": True,
            "degraded_without_evening_report": False,
            "stages": {},
        },
    )
    day_verdict = {
        "d1_due_date": "2026-10-21",
        "d3_due_date": "2026-10-23",
        "cited_memories": {"index_style": [{"card_id": "M01", "revision": 1}]},
        "stages": {
            "index_style": {"verdict": "bullish", "verdict_tag": "偏多", "d1": "hit", "d3": "hit"},
            "abnormal_ecology": None,
            "branch_verdict": [],
            "core_expectation": [],
        },
    }
    atomic_json(
        recap_scorecard.scorecard_path(tmp_path),
        {
            "version": recap_scorecard.SCORECARD_VERSION,
            "updated_at": "2026-10-23T16:15:00+08:00",
            "days": {"2026-10-20": day_verdict},
            "memory_stats": {
                "M01@r1": {
                    "card_id": "M01",
                    "revision": 1,
                    "evaluated_days": 12,
                    "decided_days": 10,
                    "hits": 7,
                    "misses": 3,
                    "neutrals": 2,
                    "hit_rate": 0.7,
                },
                "M01@r2": {
                    "card_id": "M01",
                    "revision": 2,
                    "evaluated_days": 1,
                    "decided_days": 1,
                    "hits": 0,
                    "misses": 1,
                    "neutrals": 0,
                    "hit_rate": 0.0,
                },
            },
        },
    )

    client.cookies.set("tf_session", guest_token)
    mems = client.get("/api/market-recap/memories").json()["cards"]
    m01 = next(c for c in mems if c["id"] == "M01")
    m02 = next(c for c in mems if c["id"] == "M02")
    assert m01["memory_stats"]["revision"] == 1
    assert m01["memory_stats"]["hit_rate"] == 0.7
    assert m01["memory_stats"]["decided_days"] == 10
    assert m02["memory_stats"] is None

    arch_resp = client.get("/api/market-recap/pipeline/archive", params={"date": "2026-10-20"}).json()
    assert arch_resp["status"] == "ok"
    assert arch_resp["scorecard"] == day_verdict

    sc_day = client.get("/api/market-recap/pipeline/scorecard", params={"date": "2026-10-20"}).json()
    assert sc_day == {"status": "ok", "date": "2026-10-20", "scorecard": day_verdict}

    sc_full = client.get("/api/market-recap/pipeline/scorecard").json()
    assert sc_full["version"] == recap_scorecard.SCORECARD_VERSION
    assert "M01@r1" in sc_full["memory_stats"]

    # 改版 M01 至 revision=2 后，GET /memories 仅附带 revision=2 的统计
    client.cookies.set("tf_session", admin_token)
    client.put("/api/market-recap/memories/M01", json={"principle": "改版后原则"})
    mems_v2 = client.get("/api/market-recap/memories").json()["cards"]
    m01_v2 = next(c for c in mems_v2 if c["id"] == "M01")
    assert m01_v2["revision"] == 2
    assert m01_v2["memory_stats"]["revision"] == 2
    assert m01_v2["memory_stats"]["hit_rate"] == 0.0


def test_publication_strips_strategy_inputs_and_init_uses_resolve_default_as_of(
    pipeline_api_client, monkeypatch
):
    from datetime import date as date_cls

    from app.services import review_publication

    client, tmp_path, _admin_token, guest_token = pipeline_api_client
    resolved_day = "2026-10-18"
    other_day = "2026-10-19"
    monkeypatch.setattr(recap_slices, "resolve_default_as_of", lambda _d: resolved_day)

    # Write published snapshots containing bulky strategy_inputs
    for day_str in (resolved_day, other_day):
        atomic_json(
            tmp_path / "market_recap" / f"date={day_str}.json",
            {
                "as_of": day_str,
                "published": True,
                "published_at": f"{day_str}T16:05:00+08:00",
                "overview": {"as_of": day_str, "emotion": {"score": 66, "label": "偏暖"}},
                "strategy_inputs": {"stock": [["kline_daily/part.parquet", 123, 456]]},
            },
        )

    # Write archive and dragon_tiger cache for resolved_day
    atomic_json(
        tmp_path / "recap_pipeline" / f"{resolved_day}.json",
        {
            "version": recap_pipeline.PIPELINE_VERSION,
            "as_of": resolved_day,
            "status": "completed",
            "updated_at": f"{resolved_day}T17:00:00+08:00",
            "evening_report_available": True,
            "degraded_without_evening_report": False,
            "stages": {},
        },
    )
    atomic_json(
        tmp_path / "dragon_tiger" / f"date={resolved_day}.json",
        {"state": "ok", "requested_date": resolved_day, "trade_date": resolved_day},
    )

    # 1. Service-level get_publication() is NOT mutated (still carries strategy_inputs)
    raw_pub = review_publication.get_publication(tmp_path, date_cls.fromisoformat(resolved_day))
    assert "strategy_inputs" in raw_pub

    # 2. HTTP /publication projects strictly {as_of, published, published_at, overview}
    client.cookies.set("tf_session", guest_token)
    pub_resp = client.get("/api/market-recap/publication", params={"date": resolved_day})
    assert pub_resp.status_code == 200
    pub_body = pub_resp.json()
    assert set(pub_body) == {"as_of", "published", "published_at", "overview"}
    assert "strategy_inputs" not in pub_body
    assert pub_body["as_of"] == resolved_day

    # 3. HTTP /init without date resolves via resolve_default_as_of (never parameterless cn_today)
    seen_days: list = []
    real_get_pub = review_publication.get_publication

    def _spy_get_pub(data_dir, day=None):
        assert day is not None, "init must never call parameterless get_publication()"
        seen_days.append(day)
        return real_get_pub(data_dir, day)

    monkeypatch.setattr(review_publication, "get_publication", _spy_get_pub)

    init_resp = client.get("/api/market-recap/init")
    assert init_resp.status_code == 200
    init_body = init_resp.json()
    assert seen_days == [date_cls.fromisoformat(resolved_day)]
    assert init_body["default_date"] == resolved_day
    assert init_body["resolved_date"] == resolved_day
    assert init_body["dates"] == [resolved_day]
    assert set(init_body["publication"]) == {"as_of", "published", "published_at", "overview"}
    assert "strategy_inputs" not in init_body["publication"]
    assert init_body["archive"]["status"] == "ok"
    assert init_body["archive"]["archive"]["as_of"] == resolved_day
    assert init_body["dragon_tiger"]["state"] == "ok"
    assert init_body["dragon_tiger"]["requested_date"] == resolved_day

    # 4. HTTP /init with explicit date honors date while keeping default_date == resolve_default_as_of
    explicit_resp = client.get("/api/market-recap/init", params={"date": other_day})
    assert explicit_resp.status_code == 200
    explicit_body = explicit_resp.json()
    assert explicit_body["default_date"] == resolved_day
    assert explicit_body["resolved_date"] == other_day
    assert explicit_body["publication"]["as_of"] == other_day
    assert "strategy_inputs" not in explicit_body["publication"]
    assert explicit_body["archive"] == {"status": "not_run", "date": other_day}
    assert explicit_body["dragon_tiger"] == {"state": "no_data", "requested_date": other_day}

    # 5. Invalid date format returns 400
    assert client.get("/api/market-recap/init", params={"date": "bad-date"}).status_code == 400
