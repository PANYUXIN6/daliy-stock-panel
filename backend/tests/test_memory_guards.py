"""#516 内存保护 — /health 可观测性、重任务内存准入、worker RSS 上限配置。"""
from __future__ import annotations

import json
import threading

import psutil
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import routes as routes_api
from app.services import heavy_job_limiter as hjl

pytestmark = pytest.mark.usefixtures("private_owner")


class _VM:
    def __init__(self, available: int):
        self.available = available


# ── /health 内存块 ────────────────────────────────────────────────────


def test_health_reports_memory_snapshot():
    app = FastAPI()
    app.include_router(routes_api.router)
    body = TestClient(app).get("/health").json()
    assert body["status"] == "ok"
    mem = body["memory"]
    assert mem["rss_bytes"] > 0
    assert mem["system_total_bytes"] > 0
    assert mem["system_available_bytes"] >= 0
    assert 0 <= mem["system_used_pct"] <= 100


# ── 重任务内存准入 (psutil 在 _memory_admission_ok 内函数级 import,
#    patch 真模块的 virtual_memory) ───────────────────────────────────


def test_memory_admission_blocks_and_recovers(monkeypatch):
    monkeypatch.setattr(hjl, "_HEAVY_MIN_AVAILABLE_BYTES", 1024**3)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: _VM(512 * 1024**2))
    limiter = hjl.HeavyJobLimiter(capacity=2)
    # 内存不足: 有空位也不放行, 超时返回 False
    assert limiter.acquire("normal", timeout=0.2) is False
    # 内存恢复 (轮询重查, 无需 notify): 正常获准
    monkeypatch.setattr(psutil, "virtual_memory", lambda: _VM(4 * 1024**3))
    assert limiter.acquire("normal", timeout=5.0) is True
    limiter.release("normal")


def test_memory_admission_disabled(monkeypatch):
    monkeypatch.setattr(hjl, "_HEAVY_MIN_AVAILABLE_BYTES", 0)
    limiter = hjl.HeavyJobLimiter(capacity=1)
    assert limiter.acquire("exclusive", timeout=0.1) is True
    limiter.release("exclusive")


def test_memory_gate_keeps_cancel_semantics(monkeypatch):
    monkeypatch.setattr(hjl, "_HEAVY_MIN_AVAILABLE_BYTES", 1024**3)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: _VM(0))
    limiter = hjl.HeavyJobLimiter(capacity=1)
    cancel = threading.Event()
    t = threading.Timer(0.1, cancel.set)
    t.start()
    assert limiter.acquire("normal", timeout=5.0, cancel_event=cancel) is False
    t.join()


# ── 回测 worker RSS 上限偏好兼容 ────────────────────────────────────


@pytest.fixture()
def _isolated_prefs(tmp_path, monkeypatch):
    """preferences.json 指向临时文件, 避免读写真实 data 目录。"""
    from app.services import preferences

    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield path
    preferences._invalidate_cache()


def test_backtest_rss_limit_pref_roundtrip_and_clamp(_isolated_prefs):
    from app.services import preferences

    assert preferences.get_backtest_worker_rss_limit_gib() == 6  # 缺省默认

    assert preferences.set_backtest_worker_rss_limit_gib(8) == 8
    assert preferences.get_backtest_worker_rss_limit_gib() == 8
    assert json.loads(_isolated_prefs.read_text(encoding="utf-8"))[
        "backtest_worker_rss_limit_gib"
    ] == 8

    # 越界钳制: 0 是合法值 (不限制), 负数按 0、超上限按 64 收口
    assert preferences.set_backtest_worker_rss_limit_gib(-3) == 0
    assert preferences.set_backtest_worker_rss_limit_gib(999) == 64

    # 手改 JSON 出现非法值时自愈回默认
    _isolated_prefs.write_text(
        json.dumps({"backtest_worker_rss_limit_gib": "abc"}), encoding="utf-8"
    )
    preferences._invalidate_cache()
    assert preferences.get_backtest_worker_rss_limit_gib() == 6
