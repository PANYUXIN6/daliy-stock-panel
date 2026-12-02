from __future__ import annotations

import asyncio
import sys
import types

import pytest

from app.custom.assistant import tools

pytestmark = pytest.mark.usefixtures("authenticated_actor")


def _stub_module(monkeypatch, fullname: str, **attrs) -> types.ModuleType:
    """往 sys.modules 塞 stub 模块 (monkeypatch 在测试后自动恢复)。"""
    mod = types.ModuleType(fullname)
    for k, v in attrs.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, fullname, mod)
    parts = fullname.split(".")
    for i in range(1, len(parts)):
        parent = ".".join(parts[:i])
        if parent not in sys.modules:
            pkg = types.ModuleType(parent)
            pkg.__path__ = []
            monkeypatch.setitem(sys.modules, parent, pkg)
    return mod


def test_execute_list_data_capabilities(monkeypatch):
    _stub_module(
        monkeypatch,
        "app.data_providers.capabilities",
        CAPABILITY_REGISTRY=[
            {"id": "daily", "label": "日K", "desc": "d", "tf_tier": 0},
        ],
    )
    result = asyncio.run(tools.execute_assistant_tool("list_data_capabilities", {}, tools.ToolContext()))
    assert result["ok"] is True
    assert result["result"]["capabilities"][0]["id"] == "daily"


class _FakeEngine:
    def __init__(self):
        self.reloads = 0

    def has(self, sid):
        return False

    def reload(self):
        self.reloads += 1

    def list_strategies(self, include_research=False):
        return [{"id": "builtin_1", "name": "内置", "description": "", "tags": [],
                 "asset_types": ["stock"], "timeframes": ["1d"], "execution_backend": "polars_expr",
                 "source": "builtin", "params": []}]


def test_execute_list_strategies():
    engine = _FakeEngine()
    result = asyncio.run(tools.execute_assistant_tool("list_strategies", {}, tools.ToolContext(engine=engine)))
    assert result["ok"] is True
    assert result["result"]["strategies"][0]["id"] == "builtin_1"


def test_execute_unknown_tool():
    result = asyncio.run(tools.execute_assistant_tool("no_such_tool", {}, tools.ToolContext()))
    assert result["ok"] is False
    assert "未知工具" in result["error"]
