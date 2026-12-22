"""按账号隔离的 DeepSeek API Key 与模型配置测试。

覆盖核心契约:
- admin 账号使用内置后端 API Key; 禁止通过 personal-ai 修改个人 Key。
- 非 admin 账号绝不回退使用管理员内置 Key; 未配置时全部 AI 入口均拒绝并提示配置。
- 非 admin 账号可配置自己的 DeepSeek API Key 与官方下拉模型，账号间隔离存储。
- 响应与上游报错绝不回显明文 Key; 清除 Key 保留模型并立即恢复拦截; 删号彻底清理。
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import openai
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.services.ai_credits import CreditError


@pytest.fixture
def env(tmp_path, monkeypatch):
    from app.api import ai_credits, financials, rps, stock_analysis, strategy
    from app.api import settings as settings_api
    from app.config import settings
    from app.custom.assistant import routes as assistant_routes
    from app.services import ai_provider, shared_runtime, user_runtime
    from app.services.auth import AuthStore
    from app.services.auth_access import install_auth_middleware

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "ai_api_key", "sk-builtin-admin-secret-9999")
    monkeypatch.setattr(settings, "ai_base_url", "https://builtin.example/v1")
    monkeypatch.setattr(settings, "ai_model", "admin-builtin-model")
    monkeypatch.setattr(settings, "ai_provider", "openai_compat")
    monkeypatch.setattr(settings_api.tf_client, "current_mode", lambda: "free")
    monkeypatch.setattr(settings_api.tf_client, "current_endpoint", lambda: "")
    monkeypatch.setattr(settings_api, "tier_label", lambda: "free")
    for name in ("probe_log", "missing_caps", "extras_caps"):
        monkeypatch.setattr(settings_api, name, lambda: [])
    monkeypatch.setattr(user_runtime, "runtime_for", lambda _request: SimpleNamespace(strategy_engine=None))
    monkeypatch.setattr(shared_runtime, "publish_data_update", lambda *_args, **_kwargs: None)

    store = AuthStore(tmp_path)
    admin = store.bootstrap("admin", "admin-password-123")
    admin_token, _ = store.login("admin", "admin-password-123", "127.0.0.1", "")

    def make_guest(name: str):
        user = store.create_user(name, "temp-password-123")
        tok, _ = store.login(name, "temp-password-123", "127.0.0.1", "")
        tok, _ = store.change_password(tok, "temp-password-123", "guest-password-123")
        return user, tok

    guest_a, token_a = make_guest("alice")
    guest_b, token_b = make_guest("bob")

    app = FastAPI()
    app.state.auth_store = store
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.state.service_role = "collector"
    for router in (
        settings_api.router, ai_credits.router, strategy.router,
        stock_analysis.router, financials.router, rps.router,
    ):
        app.include_router(router)
    app.include_router(assistant_routes.build_router())

    @app.exception_handler(CreditError)
    async def credit_error(_request, exc):
        return JSONResponse({"detail": exc.detail, "code": exc.code}, status_code=exc.status)

    install_auth_middleware(app)
    with TestClient(app) as client:
        yield {
            "client": client,
            "store": store,
            "data_dir": tmp_path,
            "admin": (admin, admin_token),
            "alice": (guest_a, token_a),
            "bob": (guest_b, token_b),
            "ai_provider": ai_provider,
        }


def test_admin_uses_builtin_and_guest_does_not_fallback(env):
    client = env["client"]
    _admin, admin_token = env["admin"]
    _alice, alice_token = env["alice"]

    # admin 使用后端内置 Key 与配置
    client.cookies.set("tf_session", admin_token)
    admin_settings = client.get("/api/settings").json()
    assert admin_settings["ai_key_scope"] == "builtin"
    assert admin_settings["has_ai_key"] is True
    assert admin_settings["ai_configured"] is True
    assert admin_settings["ai_model"] == "admin-builtin-model"
    assert admin_settings["deepseek_models"] == [
        "deepseek-chat", "deepseek-reasoner", "deepseek-v4-flash", "deepseek-v4-pro",
    ]
    assert client.put("/api/settings/personal-ai", json={"api_key": "sk-x"}).status_code == 403
    assert client.delete("/api/settings/personal-ai").status_code == 403

    # 非 admin 未配置个人 Key 时绝不回退使用内置 Key
    client.cookies.set("tf_session", alice_token)
    guest_settings = client.get("/api/settings").json()
    assert guest_settings["ai_key_scope"] == "personal"
    assert guest_settings["has_ai_key"] is False
    assert guest_settings["ai_configured"] is False
    assert guest_settings["ai_base_url"] == "https://api.deepseek.com"
    assert guest_settings["ai_model"] == "deepseek-chat"
    assert "sk-builtin-admin" not in str(guest_settings)

    assistant_status = client.get("/api/custom/assistant/status").json()
    assert assistant_status["configured"] is False
    assert assistant_status["supports_tools"] is False

    credits = client.get("/api/ai/credits").json()
    assert credits["using_personal_key"] is True
    assert credits["requires_personal_key"] is True
    assert credits["key_configured"] is False
    assert credits["unlimited"] is True
    for feature, access in credits["features"].items():
        assert access["available"] is False
        if feature == "market_recap":
            assert "管理员" in access["reason"]
        else:
            assert "DeepSeek API Key" in access["reason"]


def test_market_recap_requires_admin_even_with_personal_key(env):
    client = env["client"]
    client.cookies.set("tf_session", env["alice"][1])
    assert client.put("/api/settings/personal-ai", json={"api_key": "sk-test-personal"}).status_code == 200
    guest = client.get("/api/ai/credits").json()
    assert guest["key_configured"] is True
    assert guest["features"]["assistant"]["available"] is True
    recap = guest["features"]["market_recap"]
    assert recap["available"] is False
    assert "管理员" in recap["reason"]

    client.cookies.set("tf_session", env["admin"][1])
    admin = client.get("/api/ai/credits").json()
    assert admin["features"]["market_recap"] == {"available": True, "reason": None}


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/api/custom/assistant/chat", {"messages": [{"role": "user", "content": "你好"}]}),
        ("/api/stock-analysis/analyze", {"symbol": "000001.SZ"}),
        ("/api/financials/analyze", {"symbol": "000001.SZ"}),
        ("/api/rps/rotation-analyze", {"kind": "concept"}),
        ("/api/rps/rotation-analyze", {"kind": "industry"}),
        ("/api/strategies/ai/test", {}),
    ],
)
def test_unconfigured_guest_is_blocked_on_all_ai_endpoints(env, path, payload):
    client = env["client"]
    _alice, alice_token = env["alice"]
    client.cookies.set("tf_session", alice_token)
    resp = client.post(path, json=payload)
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "AI_KEY_REQUIRED"
    assert "DeepSeek API Key" in body["detail"]


def test_personal_key_crud_isolation_and_runtime_dispatch(env, monkeypatch):
    from app.services.user_context import user_data_dir

    client = env["client"]
    _admin, admin_token = env["admin"]
    alice, alice_token = env["alice"]
    _bob, bob_token = env["bob"]
    ai_provider = env["ai_provider"]

    # 校验非法模型、空白 Key、非 ASCII 字符与内含空格的 Key
    client.cookies.set("tf_session", alice_token)
    assert client.put("/api/settings/personal-ai", json={"model": "gpt-4o"}).status_code == 400
    assert client.put("/api/settings/personal-ai", json={"api_key": "   "}).status_code == 400
    assert client.put("/api/settings/personal-ai", json={"api_key": "sk-中文-key"}).status_code == 400
    assert client.put("/api/settings/personal-ai", json={"api_key": "sk-with space"}).status_code == 400

    # alice 保存自己的 DeepSeek Key 和模型
    saved = client.put(
        "/api/settings/personal-ai",
        json={"model": "deepseek-reasoner", "api_key": "sk-alice-personal-secret-1111"},
    )
    assert saved.status_code == 200
    assert "sk-alice-personal-secret-1111" not in saved.text
    assert saved.json()["ai_model"] == "deepseek-reasoner"
    assert saved.json()["has_ai_key"] is True
    assert saved.json()["ai_configured"] is True

    # 文件保存在用户私有目录且权限 0600
    secret_file = user_data_dir(env["data_dir"], alice["id"]) / "user_data" / "ai_secrets.json"
    assert secret_file.exists()
    assert (secret_file.stat().st_mode & 0o777) == 0o600

    # 仅切换模型不传 api_key，原 Key 保留
    switched = client.put("/api/settings/personal-ai", json={"model": "deepseek-v4-pro"})
    assert switched.status_code == 200
    assert switched.json()["ai_model"] == "deepseek-v4-pro"
    assert switched.json()["has_ai_key"] is True

    # bob 仍然未配置，完全隔离
    client.cookies.set("tf_session", bob_token)
    assert client.get("/api/settings").json()["ai_configured"] is False
    assert client.post("/api/strategies/ai/test").status_code == 400

    # 拦截底层 AsyncOpenAI 创建，验证 alice 和 admin 各自命中自己的 Key / BaseURL / Model
    captured = []

    class FakeCompletions:
        async def create(self, **kwargs):
            captured[-1]["model"] = kwargs["model"]
            return SimpleNamespace(
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="OK", tool_calls=None))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2),
            )

    def fake_openai_client(api_key: str, timeout: float, *, base_url: str | None = None):
        captured.append({"api_key": api_key, "base_url": base_url or ai_provider.current_ai_base_url()})
        return SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))

    monkeypatch.setattr(ai_provider, "_openai_client", fake_openai_client)

    client.cookies.set("tf_session", alice_token)
    res_alice = client.post("/api/strategies/ai/test")
    assert res_alice.status_code == 200 and res_alice.json()["ok"] is True
    assert res_alice.json()["model"] == "deepseek-v4-pro"
    assert captured[-1] == {
        "api_key": "sk-alice-personal-secret-1111",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-v4-pro",
    }

    client.cookies.set("tf_session", admin_token)
    res_admin = client.post("/api/strategies/ai/test")
    assert res_admin.status_code == 200 and res_admin.json()["ok"] is True
    assert res_admin.json()["model"] == "admin-builtin-model"
    assert captured[-1] == {
        "api_key": "sk-builtin-admin-secret-9999",
        "base_url": "https://builtin.example/v1",
        "model": "admin-builtin-model",
    }

    # alice 清除个人 Key 后保留模型选择，但立即恢复拦截
    client.cookies.set("tf_session", alice_token)
    cleared = client.delete("/api/settings/personal-ai")
    assert cleared.status_code == 200
    assert cleared.json()["has_ai_key"] is False
    assert cleared.json()["ai_configured"] is False
    assert cleared.json()["ai_model"] == "deepseek-v4-pro"
    assert client.post("/api/strategies/ai/test").status_code == 400


def test_personal_key_redacted_in_errors_and_cleaned_on_user_deletion(env):
    from app.services.user_context import UserContext, user_scope
    from app.services.user_deletion import delete_user

    client = env["client"]
    admin, _admin_token = env["admin"]
    alice, alice_token = env["alice"]
    ai_provider = env["ai_provider"]

    client.cookies.set("tf_session", alice_token)
    secret = "sk-alice-sensitive-token-8888"
    assert client.put("/api/settings/personal-ai", json={"api_key": secret}).status_code == 200

    ctx = UserContext(alice["id"], "guest", env["data_dir"], session_token=alice_token)
    with user_scope(ctx):
        err_401 = openai.APIStatusError(
            "unauthorized",
            response=httpx.Response(401, request=httpx.Request("POST", "https://api.deepseek.com/v1/chat/completions")),
            body={"error": {"message": f"Invalid key {secret}"}},
        )
        msg_401 = ai_provider._format_openai_error(err_401)
        assert secret not in msg_401
        assert "设置 → AI 设置" in msg_401

        err_400 = openai.APIStatusError(
            "bad request",
            response=httpx.Response(400, request=httpx.Request("POST", "https://api.deepseek.com/v1/chat/completions")),
            body={"error": {"message": f"Key echo {secret}"}},
        )
        msg_400 = ai_provider._format_openai_error(err_400)
        assert secret not in msg_400
        assert "[已隐藏密钥]" in msg_400

    # 删除账号时同时移除文件与缓存
    delete_user(env["store"], alice["id"], actor_id=admin["id"])
    assert not (env["data_dir"] / "users" / alice["id"]).exists()
