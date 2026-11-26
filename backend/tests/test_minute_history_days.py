"""分钟源历史深度能力 (minute_history_days) 契约测试。

provider 可选类属性 minute_history_days 声明 1 分钟历史深度(交易日):
- 未声明 / 走 tickflow → None (深历史)
preferences GET 带出该字段, 前端分时档位据此收窄 (浅源默认 5日, 深源默认 20日)。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import settings
from app.data_providers import custom
from app.services import preferences


@pytest.mark.parametrize("source,provider,expected", [
    ("custom", SimpleNamespace(minute_history_days=5), 5),
    ("custom", SimpleNamespace(), None),
    ("tickflow", None, None),
])
def test_preferences_exposes_selected_sources_history_depth(monkeypatch, source, provider, expected):
    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: source)
    monkeypatch.setattr(custom, "provider_has_dataset", lambda name, dataset: provider is not None)
    monkeypatch.setattr(custom, "get_provider", lambda name: provider)
    app = FastAPI()
    app.include_router(settings.router)
    response = TestClient(app).get("/api/settings/preferences")
    assert response.status_code == 200
    payload = response.json()
    assert payload["minute_data_provider"] == source
    assert payload["minute_history_days"] == expected
