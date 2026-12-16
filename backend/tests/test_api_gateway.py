"""Tier A 开放契约路径规则测试 — 验证 required_scope 白名单与排除边界。"""
from __future__ import annotations

from app.services import api_gateway


def test_required_scope_mapping():
    f = api_gateway.required_scope
    assert f("GET", "/api/kline/daily") == "read:market"
    assert f("GET", "/api/kline/daily/latest") == "read:market"
    assert f("GET", "/api/kline/minute") == "read:market"
    assert f("GET", "/api/kline/minute-range") == "read:market"
    # 详情补采不是行情读取；任务状态也不能被 minute 的前缀规则纳入开放契约。
    assert f("POST", "/api/kline/minute/fetch") is None
    assert f("GET", "/api/kline/minute/fetch/job1") is None
    assert f("POST", "/api/kline/daily-batch") is None          # 管理面
    assert f("GET", "/api/ext-data/ext_fuyao_hot/rows") == "read:ext"
    assert f("GET", "/api/ext-data/ext_fuyao_hot/api-key") is None  # Key 状态不外露
    assert f("GET", "/api/ext-data/ext_fuyao_hot/config/export") is None
    assert f("GET", "/api/ext-data/ext_fuyao_hot/series") is None
    assert f("GET", "/api/strategies/composite_test/bundle") is None
    assert f("POST", "/api/ext-data/ext_fuyao_hot/ingest") == "write:ext"  # 程序化写入
    assert f("POST", "/api/ext-data/ext_fuyao_hot/upload") is None   # 文件上传仍属管理面
    assert f("POST", "/api/ext-data/ext_fuyao_hot/pull/test") is None
    assert f("POST", "/api/ext-data") is None                       # 建表不开放
    assert f("PUT", "/api/ext-data/x/ingest") is None               # 仅 POST
    assert f("GET", "/api/events") is None
    assert f("POST", "/api/events/ticket") is None
    assert f("GET", "/api/screener/scoring-columns") == "read:analysis"
    assert f("POST", "/api/backtest/run") is None
    assert f("POST", "/api/backtest/strategy/run") is None
    assert f("GET", "/api/paper/overview") == "paper:trade"
    assert f("POST", "/api/paper/orders") == "paper:trade"
    assert f("GET", "/api/settings/api-tokens") is None
    assert f("GET", "/api/monitor-rules") is None
    # 前缀混淆不误伤: /api/paperback 不得命中 /api/paper
    assert f("GET", "/api/paperback") is None
