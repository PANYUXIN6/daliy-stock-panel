"""真实账号与点数台账下的 HTTP 扣费；仅替换付费模型和报告落盘。"""
from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.services.ai_credits import CreditError

ROUTES = [
    ("/api/custom/assistant/chat", {"messages": [{"role": "user", "content": "市场如何？"}]}, 3),
    ("/api/stock-analysis/analyze", {"symbol": "000001.SZ"}, 5),
    ("/api/financials/analyze", {"symbol": "000001.SZ"}, 5),
    ("/api/rps/rotation-analyze", {"kind": "concept"}, 5),
    ("/api/rps/rotation-analyze", {"kind": "industry"}, 5),
]


@pytest.fixture
def credit_client(tmp_path, monkeypatch):
    from app import secrets_store
    from app.api import ai_credits, financials, rps, stock_analysis, strategy
    from app.config import settings
    from app.custom.assistant import routes as assistant_routes
    from app.services import ai_provider, shared_runtime, user_runtime
    from app.services.ai_credits import current_credit_task
    from app.services.auth import AuthStore
    from app.services.auth_access import install_auth_middleware

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(ai_provider, "ai_configured", lambda: True)
    monkeypatch.setattr(ai_provider, "current_ai_model", lambda: "deepseek-flash")
    monkeypatch.setattr(ai_provider, "current_ai_provider", lambda: "openai_compat")
    monkeypatch.setattr(
        secrets_store, "get_ai_config",
        lambda key, default=None: "https://api.deepseek.com" if key == "ai_base_url" else default,
    )
    store = AuthStore(tmp_path)
    store.bootstrap("admin", "initial-secret")
    admin_token, _ = store.login("admin", "initial-secret", "test", "")
    store.create_user("guest", "temporary-secret")
    token, _ = store.login("guest", "temporary-secret", "test", "")
    guest_token, _ = store.change_password(token, "temporary-secret", "changed-secret")
    model = {"failure": None, "calls": 0, "features": []}

    async def events(*_args, **_kwargs):
        model["calls"] += 1
        task = current_credit_task()
        model["features"].append(task.feature if task is not None else None)
        if task is not None and model.get("metered"):
            call = task.reserve_call(1000, 256)
            task.settle_call(call.id, 2800, prompt_tokens=1000, completion_tokens=100)
        yield json.dumps({"type": "meta", "symbol": "000001.SZ", "as_of": "2026-10-20"})
        yield json.dumps({"type": "delta", "content": "模型生成的完整分析"}, ensure_ascii=False)
        if model["failure"] == "raise":
            raise RuntimeError("private-upstream-error")
        if model["failure"] == "event":
            yield json.dumps({"type": "error", "message": "模型生成失败"}, ensure_ascii=False)
        yield json.dumps({"type": "done"})

    async def connection_test(*_args, **_kwargs):
        model["calls"] += 1
        if model["failure"]:
            raise RuntimeError("connection unavailable")
        return "OK"

    monkeypatch.setattr(assistant_routes, "chat_stream", events)
    monkeypatch.setattr(stock_analysis, "analyze_stock_stream", events)
    monkeypatch.setattr(financials, "analyze_financials_stream", events)
    monkeypatch.setattr(rps, "analyze_rotation_stream", events)
    monkeypatch.setattr(ai_provider, "generate_ai_text", connection_test)
    monkeypatch.setattr(user_runtime, "runtime_for", lambda _request: SimpleNamespace(strategy_engine=None))
    monkeypatch.setattr(shared_runtime, "publish_data_update", lambda *_args, **_kwargs: None)
    for module in (stock_analysis.stock_reports, financials.ai_reports):
        monkeypatch.setattr(module, "save_report", lambda _report: {"id": "saved-report"})

    app = FastAPI()
    app.state.auth_store = store
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.state.service_role = "collector"
    for router in (
        stock_analysis.router, financials.router,
        rps.router, strategy.router, ai_credits.router,
    ):
        app.include_router(router)
    app.include_router(assistant_routes.build_router())

    @app.exception_handler(CreditError)
    async def credit_error(_request, exc):
        return JSONResponse({"detail": exc.detail, "code": exc.code}, status_code=exc.status)

    install_auth_middleware(app)
    with TestClient(app) as client:
        client.cookies.set("tf_session", guest_token)
        yield client, model, admin_token


def balance(client):
    from app.services.ai_credits import get_credit_store
    from app.services.user_context import UserContext

    store = client.app.state.auth_store
    token = client.cookies.get("tf_session")
    user = store.session(token)["user"]
    owner = UserContext(user["id"], user["role"], store.data_dir, session_token=token)
    return get_credit_store(store.data_dir).status(owner)


@pytest.mark.parametrize("path,payload,_price", ROUTES)
def test_each_generation_entry_uses_personal_key_without_point_limit(credit_client, path, payload, _price):
    client, model, _admin_token = credit_client
    for _ in range(3):
        response = client.post(path, json=payload)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store, no-cache, no-transform"
        assert response.headers["x-accel-buffering"] == "no"
        events = [json.loads(line) for line in response.text.splitlines()]
        assert events[-1]["type"] == "done"
        assert not any(event["type"] == "error" for event in events)
    status_resp = client.get("/api/ai/credits")
    assert status_resp.headers["cache-control"] == "no-store"
    status = status_resp.json()
    assert status["unlimited"] is True
    assert status["using_personal_key"] is True
    assert status["key_configured"] is True
    expected_feature = {
        "/api/custom/assistant/chat": "assistant", "/api/stock-analysis/analyze": "stock_analysis",
        "/api/financials/analyze": "financial_analysis",
        "/api/rps/rotation-analyze": f"{payload.get('kind')}_rotation",
    }[path]
    assert set(model["features"]) == {expected_feature}


@pytest.mark.parametrize("path,payload,_price", [ROUTES[0], ROUTES[1]])
def test_error_followed_by_done_settles_failed_without_leaking_reservation(credit_client, path, payload, _price):
    client, model, _admin_token = credit_client
    model["failure"] = "event"
    response = client.post(path, json=payload)
    assert any(json.loads(line)["type"] == "error" for line in response.text.splitlines())
    status = client.get("/api/ai/credits").json()
    assert status["unlimited"] is True
    model["failure"] = None
    assert client.post(path, json=payload).status_code == 200


def test_stream_exception_becomes_sanitized_error_and_refunds(credit_client):
    client, model, _admin_token = credit_client
    path, payload, price = ROUTES[1]
    model["failure"] = "raise"
    response = client.post(path, json=payload)
    events = [json.loads(line) for line in response.text.splitlines()]
    assert response.status_code == 200
    assert events[-2]["code"] == "AI_GENERATION_FAILED"
    assert events[-1]["type"] == "done"
    assert "private-upstream-error" not in response.text
    model["failure"] = None
    for _ in range(60 // price):
        assert client.post(path, json=payload).status_code == 200


def test_request_id_cannot_replay_even_after_failure_refund(credit_client):
    client, model, _admin_token = credit_client
    path, payload, _price = ROUTES[0]
    headers = {"X-AI-Request-ID": uuid.uuid4().hex}
    model["failure"] = "event"
    assert client.post(path, json=payload, headers=headers).status_code == 200
    calls_before = model["calls"]
    model["failure"] = None
    assert client.post(path, json=payload, headers=headers).status_code == 409
    assert model["calls"] == calls_before


def test_admin_is_unlimited_and_anonymous_is_rejected(credit_client):
    client, model, admin_token = credit_client
    path, payload, _price = ROUTES[0]
    client.cookies.clear()
    assert client.post(path, json=payload).status_code == 401
    assert model["calls"] == 0
    client.cookies.set("tf_session", admin_token)
    for _ in range(21):
        assert client.post(path, json=payload).status_code == 200
    assert balance(client)["unlimited"]


def test_missing_configuration_is_unavailable_in_both_status_and_generation(credit_client, monkeypatch):
    from app.services import ai_provider

    client, model, _admin_token = credit_client
    monkeypatch.setattr(ai_provider, "ai_configured", lambda: False)
    status = client.get("/api/ai/credits").json()
    assert status["key_configured"] is False
    assert status["requires_personal_key"] is True
    access = status["features"]["assistant"]
    assert not access["available"]
    assert "DeepSeek API Key" in access["reason"]
    path, payload, _price = ROUTES[0]
    response = client.post(path, json=payload)
    assert response.status_code == 400
    assert response.json()["code"] == "AI_KEY_REQUIRED"
    assert response.json()["detail"] == access["reason"]
    assert model["calls"] == 0


def test_unpriced_model_does_not_disable_generation(credit_client, monkeypatch):
    from app.services import ai_provider

    client, model, _admin_token = credit_client
    monkeypatch.setattr(ai_provider, "current_ai_model", lambda: "unpriced-model")
    status = client.get("/api/ai/credits").json()
    assert status["features"]["assistant"]["available"]
    path, payload, _price = ROUTES[0]
    assert client.post(path, json=payload).status_code == 200
    assert model["calls"] == 1


def test_connection_test_requires_key_and_does_not_debit_points(credit_client):
    client, model, _admin_token = credit_client
    response = client.post("/api/strategies/ai/test")
    assert response.status_code == 200
    assert response.json()["ok"]
    assert model["calls"] == 1


def test_credit_api_is_private_and_policy_routes_are_removed(credit_client):
    client, _model, admin_token = credit_client
    guest_token = client.cookies.get("tf_session")
    path, payload, _price = ROUTES[0]
    assert client.post(path, json=payload).status_code == 200
    guest_status = client.get("/api/ai/credits").json()
    assert guest_status["unlimited"] is True
    assert guest_status["using_personal_key"] is True
    assert client.get("/api/ai/credits/policy").status_code == 404

    client.cookies.set("tf_session", admin_token)
    assert client.get("/api/ai/credits/policy").status_code == 404
    assert client.put("/api/ai/credits/policy", json={}).status_code == 404

    client.cookies.set("tf_session", guest_token)
    store = client.app.state.auth_store
    fresh = client.get("/api/ai/credits", params={"user_id": store.session(admin_token)["user"]["id"]}).json()
    assert fresh["using_personal_key"] is True
    assert fresh["role"] == "guest"


def test_web_proxy_bills_only_collector_and_preserves_admin_restrictions(credit_client):
    from app.services.auth_access import install_auth_middleware
    from app.services.collector_proxy import proxy_middleware

    collector, model, _admin_token = credit_client
    model["metered"] = True
    forwarded = []

    async def record(request):
        forwarded.append((request.method, request.url.path))

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=collector.app), event_hooks={"request": [record]},
        ) as upstream:
            app.state.collector_client = upstream
            yield

    web = FastAPI(lifespan=lifespan)
    web.state.service_role = "web"
    web.state.auth_store = collector.app.state.auth_store
    web.state.collector_url = "http://collector"
    web.middleware("http")(proxy_middleware)

    @web.get("/api/ai/credits")
    def unexpected_local_status():
        pytest.fail("AI 额度应由实际执行的 collector 回答")

    install_auth_middleware(web)
    path, payload, _price = ROUTES[0]
    request_headers = {"X-AI-Request-ID": uuid.uuid4().hex}
    with TestClient(web) as client:
        client.cookies.set("tf_session", collector.cookies.get("tf_session"))
        assert client.post(path, json=payload, headers=request_headers).status_code == 200
        status = client.get("/api/ai/credits")
        assert status.status_code == 200
        assert status.json()["unlimited"] is True
        assert status.json()["key_configured"] is True
        assert status.json() == collector.get("/api/ai/credits").json()
        assert forwarded == [("POST", path), ("GET", "/api/ai/credits")]
        assert model["calls"] == 1
        assert collector.post(path, json=payload, headers=request_headers).status_code == 409
        assert model["calls"] == 1
        assert client.post("/api/pipeline/run", json={}).status_code == 403
        assert forwarded == [("POST", path), ("GET", "/api/ai/credits")]


def _real_guest_owner(tmp_path):
    from app.services.auth import AuthStore
    from app.services.user_context import UserContext

    auth_store = AuthStore(tmp_path)
    auth_store.bootstrap("admin", "initial-secret")
    user = auth_store.create_user("guest", "temporary-secret")
    token, _ = auth_store.login("guest", "temporary-secret", "test", "")
    token, _ = auth_store.change_password(token, "temporary-secret", "changed-secret")
    return UserContext(user["id"], "guest", tmp_path, session_token=token)


@pytest.mark.parametrize("started,expected", [(True, "cancelled"), (False, "failed")])
async def test_cancelling_generation_keeps_points_only_after_model_started(tmp_path, monkeypatch, started, expected):
    from app.services import ai_credit_stream
    from app.services.ai_credits import CreditStore

    owner = _real_guest_owner(tmp_path)
    store = CreditStore(tmp_path)
    task = store.begin_task(owner, "assistant", request_id=f"req-{started}")
    if started:
        task.reserve_call(100, 50)
    monkeypatch.setattr(ai_credit_stream, "credit_task_scope", lambda _task: nullcontext())

    async def events():
        yield json.dumps({"type": "delta", "content": "已收到的正文"})

    stream = ai_credit_stream.charged_stream(task, events())
    await anext(stream)
    await stream.aclose()
    with store._connection() as db:
        state = db.execute("SELECT state FROM credit_tasks WHERE id=?", (task.id,)).fetchone()["state"]
    assert state == expected


async def test_response_cancelled_before_first_iteration_releases_reservation(tmp_path):
    from app.services.ai_credit_stream import CreditStreamingResponse
    from app.services.ai_credits import CreditStore

    owner = _real_guest_owner(tmp_path)
    store = CreditStore(tmp_path)
    task = store.begin_task(owner, "assistant", request_id="req-early")
    entered = []

    async def events():
        entered.append(True)
        yield json.dumps({"type": "delta", "content": "不会执行"})

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            raise asyncio.CancelledError

    response = CreditStreamingResponse(events(), credit_task=task)
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"
    with pytest.raises(asyncio.CancelledError):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert not entered
    with store._connection() as db:
        state = db.execute("SELECT state FROM credit_tasks WHERE id=?", (task.id,)).fetchone()["state"]
    assert state == "failed"


async def test_charged_stream_counts_stage_done_as_valid_result(tmp_path, monkeypatch):
    from app.services import ai_credit_stream
    from app.services.ai_credits import CreditStore

    owner = _real_guest_owner(tmp_path)
    store = CreditStore(tmp_path)
    monkeypatch.setattr(ai_credit_stream, "credit_task_scope", lambda _task: nullcontext())

    ok_task = store.begin_task(owner, "market_recap", request_id="req-stage-done-ok")

    async def stage_events():
        yield json.dumps({"type": "stage_start", "stage": "index_style", "index": 1})
        yield json.dumps({"type": "stage_done", "stage": "index_style", "output": {"verdict_tag": "偏弱"}, "elapsed_ms": 12})
        yield json.dumps({"type": "done", "as_of": "2026-10-20", "status": "completed"})

    lines = [json.loads(line) async for line in ai_credit_stream.charged_stream(ok_task, stage_events())]
    assert not any(ev["type"] == "error" for ev in lines)
    assert lines[-1]["type"] == "done"
    with store._connection() as db:
        state = db.execute("SELECT state FROM credit_tasks WHERE id=?", (ok_task.id,)).fetchone()["state"]
    assert state == "success"

    empty_task = store.begin_task(owner, "market_recap", request_id="req-stage-done-empty")

    async def empty_events():
        yield json.dumps({"type": "stage_start", "stage": "index_style", "index": 1})
        yield json.dumps({"type": "done", "as_of": "2026-10-20", "status": "failed"})

    empty_lines = [json.loads(line) async for line in ai_credit_stream.charged_stream(empty_task, empty_events())]
    assert any(ev["type"] == "error" and ev["code"] == "AI_EMPTY_RESULT" for ev in empty_lines)
    with store._connection() as db:
        empty_state = db.execute("SELECT state FROM credit_tasks WHERE id=?", (empty_task.id,)).fetchone()["state"]
    assert empty_state == "failed"


def test_recap_settings_admin_gate_and_auto_run_ai_key_check(tmp_path, monkeypatch):
    from app import secrets_store
    from app.api import settings as settings_api
    from app.config import settings
    from app.services import preferences
    from app.services.auth import AuthStore
    from app.services.auth_access import install_auth_middleware

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    preferences._invalidate_cache()
    ai_key = {"value": ""}
    monkeypatch.setattr(secrets_store, "get_ai_key", lambda: ai_key["value"])
    monkeypatch.setattr(settings_api, "_realtime_allowed", lambda: False)
    monkeypatch.setattr(settings_api, "_minute_history_days", lambda: None)

    store = AuthStore(tmp_path)
    admin = store.bootstrap("admin", "initial-secret")
    admin_token, _ = store.login("admin", "initial-secret", "test", "")
    store.create_user("guest", "temporary-secret")
    token, _ = store.login("guest", "temporary-secret", "test", "")
    guest_token, _ = store.change_password(token, "temporary-secret", "changed-secret")

    app = FastAPI()
    app.state.auth_store = store
    app.include_router(settings_api.router)
    install_auth_middleware(app)

    with TestClient(app) as client:
        # 非管理员：PUT 返 403，GET /preferences 不透出管理员块
        client.cookies.set("tf_session", guest_token)
        denied = client.put("/api/settings/preferences/recap-pipeline-auto-run", json={"enabled": True})
        assert denied.status_code == 403
        guest_prefs = client.get("/api/settings/preferences")
        assert guest_prefs.status_code == 200
        assert "recap_pipeline_auto_run" not in guest_prefs.json()
        assert "review_push_channels" not in guest_prefs.json()
        channels_path = "/api/settings/preferences/review-push"
        channels = {"channels": ["feishu", "email"]}
        assert client.put(channels_path, json=channels).status_code == 403

        # 管理员：缺 AI Key 开启返 400
        client.cookies.set("tf_session", admin_token)
        saved = client.put(channels_path, json=channels)
        assert saved.json() == {"review_push_channels": channels["channels"]}
        missing_key = client.put("/api/settings/preferences/recap-pipeline-auto-run", json={"enabled": True})
        assert missing_key.status_code == 400

        # 配置 AI Key 后开启成功并记录 owner_id，且 GET /preferences 管理员块透出
        ai_key["value"] = "sk-test-key"
        enabled = client.put("/api/settings/preferences/recap-pipeline-auto-run", json={"enabled": True})
        assert enabled.status_code == 200
        assert enabled.json() == {"enabled": True, "owner_id": admin["id"]}

        admin_prefs = client.get("/api/settings/preferences")
        assert admin_prefs.status_code == 200
        assert admin_prefs.json()["review_push_channels"] == channels["channels"]
        assert admin_prefs.json()["recap_pipeline_auto_run"] == {"enabled": True, "owner_id": admin["id"]}

        # 即使 AI Key 清空也允许关闭开关
        ai_key["value"] = ""
        disabled = client.put("/api/settings/preferences/recap-pipeline-auto-run", json={"enabled": False})
        assert disabled.status_code == 200
        assert disabled.json() == {"enabled": False, "owner_id": admin["id"]}
