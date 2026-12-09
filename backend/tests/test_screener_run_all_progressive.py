"""run_all 渐进式返回的端点行为 — 快策略先返回、慢策略后台落缓存、搭车与旧路径兼容。"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api import screener as screener_api
from app.config import settings
from app.services import strategy_cache, strategy_run_queue

AS_OF = "2026-09-04"


pytestmark = pytest.mark.usefixtures("private_owner")

@dataclass
class _FakeResult:
    total: int = 1
    rows: list = field(default_factory=lambda: [{"symbol": "000001.SZ", "close": 1.0}])
    as_of: str = AS_OF


class _FakeEngine:
    def __init__(self, delays: dict[str, float]):
        self._delays = delays
        self.executed: list[str] = []

    def has(self, sid: str) -> bool:
        return sid in self._delays

    def get(self, sid: str):
        return SimpleNamespace(meta={})

    def run_all(self, context, params_map=None, overrides_map=None, *, strategy_ids=None, parallel=True):
        out = {}
        for sid in strategy_ids or []:
            self.executed.append(sid)
            time.sleep(self._delays[sid])
            out[sid] = _FakeResult()
        return out


class _FakeService:
    def __init__(self, repo, asset_type="stock"):
        pass

    def latest_date(self):
        return date.fromisoformat(AS_OF)

    def build_strategy_context(self, *args, **kwargs):
        return SimpleNamespace()


def _request(tmp_path, engine):
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    state = SimpleNamespace(repo=repo, strategy_engine=engine, monitor_engine=None)
    state.user_runtimes = SimpleNamespace(get=lambda owner: state)
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _wait_cache_results(tmp_path, want_ids, timeout=8.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        results = (strategy_cache.read_cache(tmp_path) or {}).get("results") or {}
        timings = strategy_run_queue.load_run_timings(tmp_path)
        if all(i in results and i in timings for i in want_ids):
            return results
        time.sleep(0.05)
    return (strategy_cache.read_cache(tmp_path) or {}).get("results") or {}


@pytest.fixture()
def fast_first_return(monkeypatch):
    # The deadline measures execution, not first-import initialization of dependencies.
    from app.services import financial_demand  # noqa: F401
    from app.strategy import dependencies  # noqa: F401
    monkeypatch.setattr(settings, "strategy_run_all_first_return_s", 0.4)


def _client(tmp_path, engine):
    state = _request(tmp_path, engine).app.state
    app = FastAPI()
    app.state.repo = state.repo
    app.state.user_runtimes = state.user_runtimes
    app.include_router(screener_api.router)
    return TestClient(app)


def test_background_submission_returns_202_while_resources_unavailable(monkeypatch, tmp_path):
    from app.services import heavy_job_limiter

    monkeypatch.setattr(heavy_job_limiter, '_memory_admission_ok', lambda: False)
    monkeypatch.setattr(settings, 'strategy_run_all_first_return_s', 0)
    monkeypatch.setattr(screener_api, 'ScreenerService', _FakeService)
    manager = strategy_run_queue.StrategyRunManager()
    monkeypatch.setattr(strategy_run_queue, 'MANAGER', manager)
    engine = _FakeEngine({'slow': 0})
    body = {'as_of': AS_OF, 'strategy_ids': ['slow'], 'summary_only': True, 'background': True}
    with _client(tmp_path, engine) as client:
        response = client.post('/api/screener/run_all', json=body)
        payload = response.json()
        try:
            assert response.status_code == 202
            assert payload['pending'] == ['slow'] and not payload['complete']
            assert response.headers['location'] == f"/api/screener/run-status/{payload['run_id']}"
            assert client.get(response.headers['location']).json()['done'] is False
            # More retries than the owner quota still reuse the accepted task.
            for _ in range(5):
                repeated = client.post('/api/screener/run_all', json=body)
                assert repeated.status_code == 202
                assert repeated.json()['run_id'] == payload['run_id']
            assert not engine.executed
        finally:
            client.delete(response.headers['location'])
        deadline = time.monotonic() + 5
        while not manager.status(payload['run_id'])['done'] and time.monotonic() < deadline:
            time.sleep(.01)
        assert manager.status(payload['run_id'])['phase'] == 'cancelled'


def test_background_submission_returns_before_calculation_and_reports_later_result(monkeypatch, tmp_path, fast_first_return):
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(settings, 'strategy_run_all_first_return_s', 900)
    monkeypatch.setattr(screener_api, 'ScreenerService', _FakeService)
    manager = strategy_run_queue.StrategyRunManager()
    monkeypatch.setattr(strategy_run_queue, 'MANAGER', manager)

    class Engine(_FakeEngine):
        def run_all(self, *args, **kwargs):
            entered.set()
            assert release.wait(5)
            return super().run_all(*args, **kwargs)

    with _client(tmp_path, Engine({'slow': 0})) as client:
        try:
            response = client.post('/api/screener/run_all', json={
                'as_of': AS_OF, 'strategy_ids': ['slow'], 'summary_only': True, 'background': True,
            })
            assert response.status_code == 202
            assert response.json()['results'] == {}
            assert response.json()['pending'] == ['slow']
            assert entered.wait(5)
            status = client.get(response.headers['location']).json()
            assert status['phase'] == 'running' and not status['done']
        finally:
            release.set()
        assert set(_wait_cache_results(tmp_path, ['slow'])) == {'slow'}
        status = client.get(response.headers['location']).json()
        assert status['done'] and status['results']['slow']['total'] == 1


def test_background_submission_keeps_immediate_compute_failure_in_task_status(monkeypatch, tmp_path):
    manager = strategy_run_queue.StrategyRunManager()
    monkeypatch.setattr(strategy_run_queue, 'MANAGER', manager)
    monkeypatch.setattr(screener_api, 'ScreenerService', _FakeService)
    def fail(handle):
        raise ValueError('历史数据准备失败')
    handle = manager.get_or_submit(('failed',), ['bad'], fail)
    with pytest.raises(ValueError, match='历史数据准备失败'):
        handle.future.result(5)
    monkeypatch.setattr(manager, 'get_or_submit', lambda *args: handle)
    with _client(tmp_path, _FakeEngine({'bad': 0})) as client:
        response = client.post('/api/screener/run_all', json={
            'as_of': AS_OF, 'strategy_ids': ['bad'], 'summary_only': True, 'background': True,
        })
        assert response.status_code == 202
        assert response.json()['error'] == '历史数据准备失败'
        assert not response.json()['complete']
        status = client.get(response.headers['location']).json()
        assert status['done'] and status['error'] == '历史数据准备失败'


def test_run_all_returns_fast_first_then_background_fills_cache(
    monkeypatch, tmp_path, fast_first_return
):
    engine = _FakeEngine({"fast_a": 0.02, "fast_b": 0.02, "slow_c": 0.8})
    monkeypatch.setattr(screener_api, "ScreenerService", _FakeService)

    resp = screener_api.run_all(
        _request(tmp_path, engine),
        {
            "as_of": AS_OF,
            "strategy_ids": ["fast_a", "fast_b", "slow_c"],
            "asset_type": "stock",
            "timeframe": "1d",
            "summary_only": True,
        },
    )
    # 首返: 快策略已完成 (带 total, 无 rows), 慢策略 pending
    assert set(resp["results"]) == {"fast_a", "fast_b"}
    assert resp["results"]["fast_a"]["total"] == 1
    assert "rows" not in resp["results"]["fast_a"]
    assert resp["pending"] == ["slow_c"]
    assert resp["complete"] is False
    assert isinstance(resp["started_at"], int)

    # 后台继续: 慢策略最终也落进缓存, 且带 computed_at
    results = _wait_cache_results(tmp_path, ["fast_a", "fast_b", "slow_c"])
    assert set(results) == {"fast_a", "fast_b", "slow_c"}
    assert all(r.get("computed_at") for r in results.values())

    # 耗时已记录 → 下次按耗时升序 (快策略先算)
    timings = strategy_run_queue.load_run_timings(tmp_path)
    assert set(timings) == {"fast_a", "fast_b", "slow_c"}
    assert timings["slow_c"] > timings["fast_a"]


def test_run_all_second_run_orders_by_recorded_timings(
    monkeypatch, tmp_path, fast_first_return
):
    monkeypatch.setattr(screener_api, "ScreenerService", _FakeService)
    engine = _FakeEngine({"slow_a": 0.5, "fast_b": 0.01})
    body = {
        "as_of": AS_OF,
        "strategy_ids": ["slow_a", "fast_b"],
        "asset_type": "stock",
        "timeframe": "1d",
        "summary_only": True,
    }
    req = _request(tmp_path, engine)

    def _wait_executed(count, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if len(engine.executed) >= count:
                return
            time.sleep(0.05)
        raise AssertionError(f"执行未到 {count} 个: {engine.executed}")

    # 第一轮: 无耗时记录 → 按传入顺序 slow_a 先算
    screener_api.run_all(req, body)
    _wait_executed(2)
    assert engine.executed == ["slow_a", "fast_b"]

    # 第二轮: 有耗时记录 → fast_b (快) 升序在前, 且首返带上 fast_b。
    # 若第一轮 handle 还在收尾 (终写缓存/记录耗时), 请求会搭车旧 handle;
    # 重试直到真正触发新一轮执行。
    resp2 = None
    for _ in range(40):
        engine.executed.clear()
        resp2 = screener_api.run_all(req, body)
        if engine.executed:
            break
        time.sleep(0.05)
    assert resp2 is not None and engine.executed, "第二轮未触发新执行"
    assert engine.executed[0] == "fast_b"
    assert set(resp2["results"]) == {"fast_b"}
    _wait_executed(2)
    assert engine.executed == ["fast_b", "slow_a"]


def test_run_all_same_key_piggybacks_running_execution(
    monkeypatch, tmp_path, fast_first_return
):
    engine = _FakeEngine({"fast_a": 0.02, "slow_c": 1.2})
    monkeypatch.setattr(screener_api, "ScreenerService", _FakeService)
    body = {
        "as_of": AS_OF,
        "strategy_ids": ["fast_a", "slow_c"],
        "asset_type": "stock",
        "timeframe": "1d",
        "summary_only": True,
    }
    req = _request(tmp_path, engine)
    resp1 = screener_api.run_all(req, body)
    # 第一笔仍在后台跑 slow_c 时, 相同请求搭车: 同一起点, 不重复执行
    resp2 = screener_api.run_all(_request(tmp_path, engine), body)
    assert resp2["started_at"] == resp1["started_at"]
    assert engine.executed.count("fast_a") == 1

    _wait_cache_results(tmp_path, ["fast_a", "slow_c"])
    assert engine.executed.count("slow_c") == 1
    assert engine.executed.count("fast_a") == 1


def test_late_strategy_failure_is_available_via_status_without_success_cache(monkeypatch, tmp_path, fast_first_return):
    release = threading.Event()
    manager = strategy_run_queue.StrategyRunManager()
    monkeypatch.setattr(strategy_run_queue, 'MANAGER', manager)
    monkeypatch.setattr(screener_api, 'ScreenerService', _FakeService)
    class Engine(_FakeEngine):
        def run_all(self, context, params_map=None, overrides_map=None, *, strategy_ids=None, parallel=True):
            if strategy_ids == ['bad']:
                assert release.wait(5)
                raise ValueError('利润表获取失败')
            return super().run_all(context, params_map, overrides_map, strategy_ids=strategy_ids, parallel=parallel)
    engine = Engine({'good': .01, 'bad': .01})
    try:
        response = screener_api.run_all(_request(tmp_path, engine), {
            'as_of': AS_OF, 'strategy_ids': ['good', 'bad'], 'summary_only': True,
        })
        assert response['pending'] == ['bad']
        assert response['errors'] == {}
        assert screener_api.get_run_status(response['run_id'])['pending'] == ['bad']
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while not screener_api.get_run_status(response['run_id'])['done'] and time.monotonic() < deadline:
        time.sleep(.01)
    status = screener_api.get_run_status(response['run_id'])
    assert status['done'] and status['pending'] == []
    assert status['errors'] == {'bad': '利润表获取失败'}
    assert set(status['results']) == {'good'}
    assert set(strategy_cache.read_summary(tmp_path)['results']) == {'good'}


def test_result_persistence_failure_is_not_reported_as_success(monkeypatch, tmp_path, fast_first_return):
    manager = strategy_run_queue.StrategyRunManager()
    monkeypatch.setattr(strategy_run_queue, 'MANAGER', manager)
    monkeypatch.setattr(screener_api, 'ScreenerService', _FakeService)
    def failed_write(*args):
        raise OSError('fixture disk full')
    monkeypatch.setattr(strategy_cache, 'write_cache', failed_write)
    response = screener_api.run_all(_request(tmp_path, _FakeEngine({'a': .01})), {
        'as_of': AS_OF, 'strategy_ids': ['a'], 'summary_only': True,
    })
    status = screener_api.get_run_status(response['run_id'])
    assert status['done'] and status['results'] == {}
    assert status['errors'] == {'a': '策略结果保存失败，请重试'}


def test_status_route_hides_other_users_and_missing_tasks(monkeypatch, tmp_path):
    from app.services.user_context import UserContext, user_scope
    manager = strategy_run_queue.StrategyRunManager()
    monkeypatch.setattr(strategy_run_queue, 'MANAGER', manager)
    handle = manager.get_or_submit(('private',), ['a'], lambda h: h.complete('a', {'total': 1}))
    handle.future.result(5)
    with user_scope(UserContext('b' * 32, 'admin', tmp_path)):
        for run_id in (handle.run_id, 'missing'):
            for endpoint in (screener_api.get_run_status, screener_api.cancel_run):
                with pytest.raises(HTTPException) as error:
                    endpoint(run_id)
                assert error.value.status_code == 404


def test_cancel_during_strategy_compute_does_not_publish_late_result(monkeypatch, tmp_path, fast_first_return):
    entered, release = threading.Event(), threading.Event()
    manager = strategy_run_queue.StrategyRunManager()
    monkeypatch.setattr(strategy_run_queue, 'MANAGER', manager)
    monkeypatch.setattr(screener_api, 'ScreenerService', _FakeService)
    class Engine(_FakeEngine):
        def run_all(self, *args, **kwargs):
            entered.set()
            assert release.wait(5)
            return super().run_all(*args, **kwargs)
    try:
        response = screener_api.run_all(_request(tmp_path, Engine({'slow': 0})), {
            'as_of': AS_OF, 'strategy_ids': ['slow'], 'summary_only': True,
        })
        assert entered.wait(5)
        assert screener_api.cancel_run(response['run_id'])['phase'] == 'cancelling'
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while not screener_api.get_run_status(response['run_id'])['done'] and time.monotonic() < deadline:
        time.sleep(.01)
    status = screener_api.get_run_status(response['run_id'])
    assert status['phase'] == 'cancelled' and not status['results']
    assert not (strategy_cache.read_cache(tmp_path) or {}).get('results')


def test_run_all_job_level_error_without_results_is_500(
    monkeypatch, tmp_path, fast_first_return
):
    """job 级失败 (如 context 构建崩溃) 且无任何结果 → 500, 语义不变。

    策略级失败 (engine.run_all 对单个 sid 抛错) 已改为逐策略隔离, 见
    test_run_all_isolates_single_strategy_failure。
    """

    class _BoomCtxService(_FakeService):
        def build_strategy_context(self, *args, **kwargs):
            raise ValueError("缺少列: volume")

    monkeypatch.setattr(screener_api, "ScreenerService", _BoomCtxService)
    with pytest.raises(HTTPException) as excinfo:
        screener_api.run_all(
            _request(tmp_path, _FakeEngine({"bad_a": 0.01})),
            {
                "as_of": AS_OF,
                "strategy_ids": ["bad_a"],
                "asset_type": "stock",
                "timeframe": "1d",
                "summary_only": True,
            },
        )
    assert excinfo.value.status_code == 500
    assert "volume" in excinfo.value.detail


def test_run_all_minute_timeframe_stays_blocking(monkeypatch, tmp_path, fast_first_return):
    engine = _FakeEngine({"m1": 0.01})
    monkeypatch.setattr(screener_api, "ScreenerService", _FakeService)
    resp = screener_api.run_all(
        _request(tmp_path, engine),
        {
            "as_of": AS_OF,
            "strategy_ids": ["m1"],
            "asset_type": "stock",
            "timeframe": "1m",
            "summary_only": True,
        },
    )
    # 分钟周期: 整段阻塞、旧响应形状 (无 pending), 且不写日线缓存
    assert set(resp["results"]) == {"m1"}
    assert "pending" not in resp
    assert not ((strategy_cache.read_cache(tmp_path) or {}).get("results") or {})


def test_run_all_full_detail_stays_blocking(monkeypatch, tmp_path, fast_first_return):
    engine = _FakeEngine({"d1": 0.01})
    monkeypatch.setattr(screener_api, "ScreenerService", _FakeService)
    resp = screener_api.run_all(
        _request(tmp_path, engine),
        {
            "as_of": AS_OF,
            "strategy_ids": ["d1"],
            "asset_type": "stock",
            "timeframe": "1d",
        },
    )
    # 非 summary 请求: 保持整段阻塞并返回明细
    assert resp["results"]["d1"]["rows"][0]["symbol"] == "000001.SZ"
    assert "pending" not in resp


def test_run_all_progressive_builds_matrix_once_and_shares_it(
    monkeypatch, tmp_path, fast_first_return
):
    """渐进式逐策略执行前, 并集矩阵只建一次并放进 context.market 复用。

    旧行为: 每个策略单独 run_all, context.market 不回写 → 每个矩阵策略都
    重建全市场矩阵 (小服务器上单次数秒到十余秒)。
    """

    @dataclass
    class _Context:
        market: object = None

    class _MatrixEngine(_FakeEngine):
        def __init__(self, delays):
            super().__init__(delays)
            self.matrix_builds = 0
            self.seen_markets: list[object] = []

        def build_shared_matrix(self, context, selected, params_map=None, overrides_map=None):
            self.matrix_builds += 1
            return {"fields": len(selected)}

        def run_all(self, context, params_map=None, overrides_map=None, *, strategy_ids=None, parallel=True):
            self.seen_markets.append(context.market)
            return super().run_all(
                context, params_map=params_map, overrides_map=overrides_map,
                strategy_ids=strategy_ids, parallel=parallel,
            )

    class _CtxService(_FakeService):
        def build_strategy_context(self, *args, **kwargs):
            return _Context()

    engine = _MatrixEngine({"s1": 0.01, "s2": 0.01, "s3": 0.01})
    monkeypatch.setattr(screener_api, "ScreenerService", _CtxService)

    resp = screener_api.run_all(
        _request(tmp_path, engine),
        {
            "as_of": AS_OF,
            "strategy_ids": ["s1", "s2", "s3"],
            "asset_type": "stock",
            "timeframe": "1d",
            "summary_only": True,
        },
    )
    results = _wait_cache_results(tmp_path, ["s1", "s2", "s3"])
    assert set(results) == {"s1", "s2", "s3"}
    assert resp["complete"] is True or resp["pending"] == []

    # 矩阵只构建一次; 每个策略拿到的都是同一个 market 对象
    assert engine.matrix_builds == 1
    assert engine.seen_markets and all(m == {"fields": 3} for m in engine.seen_markets)
    assert len(engine.seen_markets) == 3


def test_run_all_isolates_single_strategy_failure(
    monkeypatch, tmp_path, fast_first_return
):
    """单个策略执行崩溃只跳过它自己: 其余策略照常算完落缓存, 整批不失败。"""

    class _FlakyEngine(_FakeEngine):
        def run_all(self, context, params_map=None, overrides_map=None, *, strategy_ids=None, parallel=True):
            for sid in strategy_ids or []:
                if sid == "broken":
                    raise ValueError("boom: schema mismatch")
            return super().run_all(
                context, params_map=params_map, overrides_map=overrides_map,
                strategy_ids=strategy_ids, parallel=parallel,
            )

    engine = _FlakyEngine({"ok_a": 0.01, "broken": 0.01, "ok_b": 0.5})
    monkeypatch.setattr(screener_api, "ScreenerService", _FakeService)

    resp = screener_api.run_all(
        _request(tmp_path, engine),
        {
            "as_of": AS_OF,
            "strategy_ids": ["ok_a", "broken", "ok_b"],
            "asset_type": "stock",
            "timeframe": "1d",
            "summary_only": True,
        },
    )
    # 后台继续: 好策略都落缓存; broken 不在结果也不在 pending, 而是进 errors
    results = _wait_cache_results(tmp_path, ["ok_a", "ok_b"])
    assert set(results) == {"ok_a", "ok_b"}
    assert "broken" not in results
    assert "boom: schema mismatch" in (resp["errors"] or {}).get("broken", "")
