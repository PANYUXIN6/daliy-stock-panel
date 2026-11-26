"""设置接口返回实际生效的行情轮询间隔。"""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.settings import router
from app.config import settings
from app.services import preferences
from app.services.quote_service import QuoteService


def test_update_quote_interval_without_service_returns_defaults():
    app = FastAPI()
    app.include_router(router)
    result = TestClient(app).put("/api/settings/preferences/quote-interval", json={"interval": 6})
    assert result.status_code == 200
    assert result.json() == {"interval": 30.0, "min_interval": 30.0, "max_interval": 60.0}


def test_quote_interval_defaults_clamps_and_persists(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    app = FastAPI()
    app.include_router(router)
    app.state.quote_service = QuoteService()
    client = TestClient(app)
    url = "/api/settings/preferences/quote-interval"
    defaults = {"interval": 30.0, "min_interval": 30.0, "max_interval": 60.0}
    assert client.get(url).json() == defaults
    for requested, effective in [(1, 30), (45, 45), (120, 60)]:
        assert client.put(url, json={"interval": requested}).json() == {**defaults, "interval": effective}
        assert client.get(url).json()["interval"] == preferences.get_realtime_quote_interval() == effective
