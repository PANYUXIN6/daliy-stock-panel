from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from app.strategy import code_validator
from app.strategy.engine import StrategyEngine


def _code(strategy_id: str, name: str = "测试策略") -> str:
    return f'''"""测试策略"""
import polars as pl

META = {{
    "id": "{strategy_id}",
    "name": "{name}",
    "description": "测试描述",
    "tags": ["测试"],
    "params": [],
    "scoring": {{}},
}}

ENTRY_SIGNALS = []
EXIT_SIGNALS = []
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20

RULES = """
1. 测试规则一
2. 测试规则二
3. 测试规则三
"""

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return pl.lit(True)
'''


def test_validate_safety_rejects_forbidden_import():
    with pytest.raises(ValueError, match="禁止 import os"):
        code_validator.validate_safety('''import os\nMETA = {"id": "custom_bad"}\n''')


def test_assistant_upgrade_retires_generation_but_keeps_manual_signals_and_connection_test():
    from fastapi import FastAPI

    from app.api import signals, strategy

    app = FastAPI()
    app.include_router(strategy.router)
    app.include_router(signals.router)
    paths = app.openapi()["paths"]
    for suffix in ("build", "build/stream", "ai/generate", "ai/iterate", "ai/save", "ai/status",
                   "{strategy_id}/publish"):
        assert f"/api/strategies/{suffix}" not in paths
    assert "/api/custom-signals/ai/generate" not in paths
    assert "post" in paths["/api/strategies/ai/test"]
    assert "get" in paths["/api/custom-signals/options"]


@pytest.fixture(params=['admin', 'guest'])
def code_client(request, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api.auth import COOKIE_NAME
    from app.config import settings
    from app.main import create_app
    from app.services.auth import AuthStore

    monkeypatch.setattr(settings, 'static_dir', tmp_path / 'no-static')

    store = AuthStore(tmp_path)
    store.bootstrap('admin', 'initial-secret')
    role = request.param
    username = 'admin'
    password = 'initial-secret'
    if role != 'admin':
        username = role
        store.create_user(username, 'temporary-secret')
        token, _ = store.login(username, 'temporary-secret', 'test', '')
        store.change_password(token, 'temporary-secret', 'changed-secret')
        password = 'changed-secret'
    token, _ = store.login(username, password, 'test', '')

    @asynccontextmanager
    async def lifespan(app):
        app.state.auth_store = store
        yield

    app = create_app('collector')
    app.router.lifespan_context = lifespan
    with TestClient(app) as client:
        client.cookies.set(COOKIE_NAME, token)
        yield client


@pytest.mark.parametrize('source,mode', [('ai', 'create'), ('custom', 'create'), ('custom', 'update')])
def test_web_code_save_rejected_for_every_role(code_client, tmp_path, source, mode):
    target = tmp_path / 'strategies' / 'templates' / 'custom_saved.py'
    target.parent.mkdir(parents=True)
    original = _code('custom_saved', '服务器可信模板')
    target.write_text(original)
    response = code_client.post('/api/strategies/code/save', json={
        'strategy_id': 'custom_saved', 'target_source': source, 'mode': mode,
        'code': _code('custom_saved', '网页替换'),
    })
    assert response.status_code == 404
    assert target.read_text() == original
    assert not (tmp_path / 'users').exists()


@pytest.mark.parametrize('path', ['/api/strategies/code/validate', '/api/strategies/code/save'])
def test_other_web_python_entrypoints_rejected(code_client, path):
    response = code_client.post(path, json={'strategy_id': 'custom_test', 'code': _code('custom_test')})
    assert response.status_code == 404


def test_server_maintained_template_remains_loadable(tmp_path):
    import polars as pl

    directory = tmp_path / 'strategies' / 'templates'
    directory.mkdir(parents=True)
    target = directory / 'custom_trusted.py'
    target.write_text(_code('custom_trusted', '服务器可信模板'))
    engine = StrategyEngine(strategy_dirs=[directory])
    strategy = engine.get('custom_trusted')
    assert strategy.file_path == target
    assert strategy.meta['name'] == '服务器可信模板'
    assert pl.DataFrame({'close': [10.0]}).filter(strategy.filter_fn(pl.DataFrame(), {})).height == 1
