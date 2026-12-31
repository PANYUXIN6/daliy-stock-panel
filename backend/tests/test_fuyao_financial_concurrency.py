"""扶摇并行采集的发包限速、数据一致性和取消边界。"""
from __future__ import annotations

import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from itertools import pairwise
from threading import BoundedSemaphore, Event, Lock, get_ident

import httpx
import pytest

from app.data_providers import base
from app.plugins.fuyao import client as fc
from app.plugins.fuyao import provider as fp
from app.services import financial_sync, preferences
from app.services.pipeline_jobs import JobCancelledError
from app.tickflow.capabilities import CapabilitySet

_SYMBOLS = ["600000.SH", "600001.SH", "600002.SH", "600003.SH"]
_INCOME = {
    "period_end_ms": 1782748800000,
    "report_date_ms": 1786723200000,
    "fiscal_year": 2026,
    "fiscal_period": "Q2",
    "basic_eps": 2.5,
    "net_profit": -12.5,
}


@pytest.fixture(autouse=True)
def fast_financial_gate(monkeypatch):
    monkeypatch.setattr(fc, "_FINANCIAL_REQUEST_INTERVAL_S", 0)
    monkeypatch.setattr(fc, "_next_financial_request_at", 0.0)
    monkeypatch.setattr(fc, "_next_request_at", 0.0)
    monkeypatch.setattr(fc, "_next_realtime_request_at", 0.0)


def _http_client(handler):
    client = fc.FuyaoClient(api_key="test-key")
    client._http.close()
    client._http = httpx.Client(base_url=fc.BASE_URL, transport=httpx.MockTransport(handler))
    return client


def _provider(monkeypatch, client):
    provider = fp.FuyaoProvider()
    provider._client = client
    monkeypatch.setattr(fp, "_HIST_INTERVAL_S", 0)
    return provider


def _install_financial_provider(monkeypatch, provider):
    from app.data_providers import custom

    monkeypatch.setattr(financial_sync, "_financial_is_custom", lambda: True)
    monkeypatch.setattr(preferences, "get_financial_provider", lambda: "fuyao")
    monkeypatch.setattr(custom, "get_provider", lambda name: provider)


def test_request_spacing_is_shared_across_concurrent_clients(monkeypatch):
    # 同账号多个客户端必须共用节流；慢响应可以重叠，发包不得集中突发。
    interval = .04
    monkeypatch.setattr(fc, "_REQUEST_INTERVAL_S", interval, raising=False)
    lock = Lock()
    starts = []
    active = peak = 0

    def respond(request):
        nonlocal active, peak
        with lock:
            starts.append(time.monotonic())
            active += 1
            peak = max(peak, active)
        time.sleep(.10)
        with lock:
            active -= 1
        return httpx.Response(200, json={"code": 0, "data": {"value": 1}})

    clients = [_http_client(respond), _http_client(respond)]
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(
                lambda i: clients[i % 2]._get("/test", {}), range(6),
            ))
    finally:
        for client in clients:
            client.close()

    assert results == [{"value": 1}] * 6
    assert peak == 2
    starts.sort()
    # 调度时间存在小幅抖动，保留宽容；缺少共享gate的集中发包仍会失败。
    assert all(b - a >= interval * .75 for a, b in pairwise(starts))


def test_financial_spacing_is_shared_without_slowing_other_endpoint_policy(monkeypatch):
    interval = .04
    monkeypatch.setattr(fc, "_REQUEST_INTERVAL_S", 0)
    monkeypatch.setattr(fc, "_FINANCIAL_REQUEST_INTERVAL_S", interval)
    lock, starts = Lock(), []

    def respond(request):
        if request.url.path.startswith("/api/a-share/financials/"):
            with lock:
                starts.append(time.monotonic())
        return httpx.Response(200, json={"code": 0, "data": {"item": []}})

    clients = [_http_client(respond), _http_client(respond)]
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(lambda i: clients[i % 2].financial_statements("income", _SYMBOLS[i]), range(4)))
        # 财务刚推进完 _next_financial_request_at，普通端点仍按 _REQUEST_INTERVAL_S=0 立即放行。
        monkeypatch.setattr(fc, "_FINANCIAL_REQUEST_INTERVAL_S", .25)
        clients[0].financial_statements("income", _SYMBOLS[0])
        other_start = time.monotonic()
        clients[1]._get("/api/a-share/prices/historical", {})
        other_elapsed = time.monotonic() - other_start
    finally:
        for client in clients:
            client.close()
    assert all(b - a >= interval * .75 for a, b in pairwise(sorted(starts)))
    assert other_elapsed < .10


@pytest.mark.parametrize("status,code", [(429, 0), (200, 4001), (200, "4001")])
def test_rate_limit_is_distinguishable_and_does_not_retry(monkeypatch, status, code):
    monkeypatch.setattr(fc, "_REQUEST_INTERVAL_S", 0, raising=False)
    requests = []

    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(status, json={"code": code, "message": "rate limited"})

    client = _http_client(respond)
    try:
        with pytest.raises(fc.FuyaoError) as caught:
            client.financial_statements("income", _SYMBOLS[0])
    finally:
        client.close()

    assert len(requests) == 1
    assert isinstance(caught.value, base.ProviderRateLimitError)


def test_income_overlaps_two_requests_and_preserves_normalized_results(monkeypatch):
    lock = Lock()
    second_finished = Event()
    completed = []
    callbacks = []
    active = peak = 0

    class Client:
        def financial_statements(self, table, symbol, limit, *, cancel_event=None):
            nonlocal active, peak
            assert table == "income" and limit == 20
            with lock:
                active += 1
                peak = max(peak, active)
            if symbol == _SYMBOLS[0]:
                assert second_finished.wait(1), "第二个请求没有并行执行"
            with lock:
                completed.append(symbol)
                active -= 1
            if symbol == _SYMBOLS[1]:
                second_finished.set()
            return [dict(_INCOME, thscode=symbol)]

    provider = _provider(monkeypatch, Client())
    main_thread = get_ident()
    result = provider.get_financials(
        "income", _SYMBOLS, latest_only=False,
        on_chunk_done=lambda done, total: callbacks.append((done, total, get_ident())),
    )

    assert peak == 2
    assert completed.index(_SYMBOLS[1]) < completed.index(_SYMBOLS[0])
    assert result.sort("symbol").select(
        "symbol", "period_end", "announce_date", "net_income", "basic_eps",
    ).rows() == [(symbol, "2026-06-30", "2026-08-15", -12.5, 2.5) for symbol in _SYMBOLS]
    assert callbacks[-1][:2] == (len(_SYMBOLS), len(_SYMBOLS))
    assert all(thread == main_thread for _, _, thread in callbacks)
    assert [done for done, _, _ in callbacks] == sorted(done for done, _, _ in callbacks)


def test_cancel_stops_pending_symbols_and_preserves_previous_table(monkeypatch, tmp_path):
    second_started = Event()
    release = Event()
    calls = []
    finished = []

    class Client:
        def financial_statements(self, table, symbol, limit, *, cancel_event=None):
            calls.append(symbol)
            if symbol == _SYMBOLS[0]:
                assert second_started.wait(1), "第二个请求没有并行执行"
            elif symbol == _SYMBOLS[1]:
                second_started.set()
                assert release.wait(1), "取消后仍在途的请求未能收尾"
            finished.append(symbol)
            return [dict(_INCOME, thscode=symbol)]

    provider = _provider(monkeypatch, Client())
    _install_financial_provider(monkeypatch, provider)

    def progress(done, total):
        if done == 1:
            release.set()
            raise JobCancelledError("test")

    try:
        with pytest.raises(JobCancelledError):
            financial_sync._fetch_table(
                "income", _SYMBOLS, CapabilitySet(), latest_only=False, on_progress=progress,
            )
    finally:
        release.set()

    assert set(calls) == set(_SYMBOLS[:2])
    assert set(finished) == set(calls)


def test_worker_rate_limit_stops_pending_symbols(monkeypatch):
    monkeypatch.setattr(fc, "_REQUEST_INTERVAL_S", .002, raising=False)
    limited = Event()
    calls = []

    def respond(request):
        symbol = request.url.params.get("thscode")
        calls.append((request.url.path, symbol))
        if symbol == _SYMBOLS[0]:
            # 让第二个在途请求的限流先被协调线程发现，第一份结果随后收尾。
            limited.wait(1)
            time.sleep(.02)
        if symbol == _SYMBOLS[1]:
            limited.set()
            return httpx.Response(200, json={"code": 4001, "message": "rate limited"})
        return httpx.Response(200, json={"code": 0, "data": {"item": [dict(_INCOME)]}})

    client = _http_client(respond)
    provider = _provider(monkeypatch, client)
    _install_financial_provider(monkeypatch, provider)
    try:
        with pytest.raises(fc.FuyaoError) as caught:
            financial_sync._fetch_table("income", _SYMBOLS, CapabilitySet(), latest_only=False)
    finally:
        client.close()

    assert isinstance(caught.value, base.ProviderRateLimitError)
    assert len(calls) == 2
    assert {symbol for _, symbol in calls} == set(_SYMBOLS[:2])
    assert all(path.endswith("income-statements") for path, _ in calls)


@pytest.mark.parametrize("stop", ["cancel", "rate_limit"])
def test_stop_during_request_gate_prevents_new_http(monkeypatch, stop):
    waiting = Event()
    stopped = Event()
    lock = Lock()
    slots = 0
    wire = []

    def wait_slot(cancel_event=None):
        nonlocal slots
        with lock:
            slots += 1
            index = slots
        if index == 2:
            waiting.set()
            # 确定第二个工作线程仍处于发包门控，等协调线程的取消信号后才返回。
            event = cancel_event if cancel_event is not None else stopped
            assert event.wait(1), "取消未传递给尚未发包的请求"

    def respond(request):
        wire.append((request.url.params["thscode"], stopped.is_set()))
        assert waiting.wait(1), "第二个请求未进入发包门控"
        if stop == "rate_limit":
            stopped.set()
            return httpx.Response(200, json={"code": 4001, "message": "rate limited"})
        return httpx.Response(200, json={"code": 0, "data": {"item": [dict(_INCOME)]}})

    def progress(done, total):
        if stop == "cancel" and done == 1:
            stopped.set()
            raise JobCancelledError("test")

    monkeypatch.setattr(fc, "_wait_financial_request_slot", wait_slot)
    client = _http_client(respond)
    _install_financial_provider(monkeypatch, _provider(monkeypatch, client))
    expected_error = JobCancelledError if stop == "cancel" else fc.FuyaoRateLimitError
    try:
        with pytest.raises(expected_error):
            financial_sync._fetch_table(
                "income", _SYMBOLS, CapabilitySet(), latest_only=False, on_progress=progress,
            )
    finally:
        client.close()

    assert waiting.is_set() and stopped.is_set()
    assert len(wire) == 1
    assert wire[0][0] in _SYMBOLS and wire[0][1] is False


def test_slow_requests_release_still_enforces_spacing_without_burst(monkeypatch):
    """慢请求同时释放后，排队中的后续普通请求仍严守最小发包间隔，不得同毫秒突发。"""
    interval = 0.05
    monkeypatch.setattr(fc, "_REQUEST_INTERVAL_S", interval)
    monkeypatch.setattr(fc, "_next_request_at", 0.0)
    lock = Lock()
    starts: list[float] = []
    two_in_flight = Event()
    release_slow = Event()
    slow_count = 0

    def respond(request):
        nonlocal slow_count
        with lock:
            starts.append(time.monotonic())
            idx = len(starts)
            if idx <= 2:
                slow_count += 1
                if slow_count == 2:
                    two_in_flight.set()
        if idx <= 2:
            assert release_slow.wait(2)
        return httpx.Response(200, json={"code": 0, "data": {"ok": idx}})

    client = _http_client(respond)
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            futs = [executor.submit(client._get, "/api/a-share/prices/historical", {"i": i}) for i in range(4)]
            assert two_in_flight.wait(2)
            # 等待远超 2*interval，使旧实现里槽外等待的 3/4 号请求早已睡完并挤在信号量门口
            time.sleep(interval * 2.5)
            release_slow.set()
            results = [f.result(2) for f in futs]
    finally:
        client.close()

    assert len(results) == 4
    starts.sort()
    # 3 号与 4 号在慢请求同时释放后启动，间隔仍不得击穿 interval
    assert starts[3] - starts[2] >= interval * 0.75
    assert all(b - a >= interval * 0.75 for a, b in pairwise(starts))


def test_realtime_throttle_isolated_from_batch_and_cancel_reclaims_hole(monkeypatch):
    """实时快照使用独立节流预约，不受普通路径取消空洞阻塞；同组取消也不留额外空洞。"""
    interval = 0.25
    monkeypatch.setattr(fc, "_REQUEST_INTERVAL_S", interval)
    monkeypatch.setattr(fc, "_next_request_at", 0.0)
    monkeypatch.setattr(fc, "_next_realtime_request_at", 0.0)

    def respond(request):
        return httpx.Response(200, json={"code": 0, "data": {"item": [], "timestamp": 1}})

    client = _http_client(respond)
    try:
        # 1. 普通请求先发一包，将 _next_request_at 推进 +interval
        t0 = time.monotonic()
        client._get("/api/a-share/prices/historical", {})
        # 2. 第二个普通请求进入短间隔等待后立即取消，应回收其预约避免把 _next_request_at 推到 +2*interval
        cancel = Event()

        def trigger_cancel():
            time.sleep(0.03)
            cancel.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            pool.submit(trigger_cancel)
            with pytest.raises(CancelledError):
                client._get("/api/a-share/prices/historical", {}, cancel_event=cancel)
            # 3. 实时快照路径完全隔离，无需等待普通路径的 interval，应几乎立即完成
            rt_start = time.monotonic()
            client._get("/api/a-share/prices/snapshot", {"limit": 10})
            rt_elapsed = time.monotonic() - rt_start
            assert rt_elapsed < interval * 0.5

        # 4. 回收取消空洞后，第三个普通请求只需等到 t0 + interval（而非 t0 + 2*interval）
        client._get("/api/a-share/prices/historical", {})
        total_elapsed = time.monotonic() - t0
        assert total_elapsed >= interval * 0.75
        assert total_elapsed < interval * 1.6
    finally:
        client.close()


def test_financial_spacing_survives_prior_request_gate_and_oversleep(monkeypatch):
    """全局短间隔前置阻塞或单次定时过睡，均不得压缩相邻财务请求的发包间隔。"""
    interval = 0.04
    monkeypatch.setattr(fc, "_REQUEST_INTERVAL_S", 0)
    monkeypatch.setattr(fc, "_FINANCIAL_REQUEST_INTERVAL_S", interval)
    lock = Lock()
    starts: list[float] = []

    def respond(request):
        with lock:
            starts.append(time.monotonic())
        return httpx.Response(200, json={"code": 0, "data": {"item": []}})

    clients = [_http_client(respond), _http_client(respond)]
    try:
        # 1. 前置普通请求留下的未来 _next_request_at 不得让多笔财务请求在其到期后同毫秒齐发
        monkeypatch.setattr(fc, "_next_request_at", time.monotonic() + interval * 2)
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(lambda i: clients[i % 2].financial_statements("income", _SYMBOLS[i]), range(3)))
        assert all(b - a >= interval * 0.75 for a, b in pairwise(sorted(starts)))

        # 2. 确定性注入首次等待过睡 +interval，后续财务请求仍须在过睡请求实际放行后隔满 interval
        starts.clear()
        monkeypatch.setattr(fc, "_next_request_at", 0.0)
        monkeypatch.setattr(fc, "_next_financial_request_at", 0.0)
        real_sleep = time.sleep
        overslept = False
        sleep_lock = Lock()

        def oversleep_once(delay):
            nonlocal overslept
            extra = 0.0
            with sleep_lock:
                if not overslept:
                    overslept = True
                    extra = interval
            real_sleep(delay + extra)

        monkeypatch.setattr(fc.time, "sleep", oversleep_once)
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(lambda i: clients[i % 2].financial_statements("income", _SYMBOLS[i]), range(3)))
        assert overslept is True
        assert all(b - a >= interval * 0.75 for a, b in pairwise(sorted(starts)))
    finally:
        for client in clients:
            client.close()


def test_slow_financial_requests_release_still_enforces_spacing_without_burst(monkeypatch):
    """两笔慢财务响应同时释放后，排队中的后续财务请求仍须遵守财务发包间隔，不得突发。"""
    interval = 0.05
    monkeypatch.setattr(fc, "_REQUEST_INTERVAL_S", 0)
    monkeypatch.setattr(fc, "_FINANCIAL_REQUEST_INTERVAL_S", interval)
    lock = Lock()
    starts: list[float] = []
    two_in_flight = Event()
    release_slow = Event()

    def respond(request):
        with lock:
            starts.append(time.monotonic())
            idx = len(starts)
            if idx == 2:
                two_in_flight.set()
        if idx <= 2:
            assert release_slow.wait(2)
        return httpx.Response(200, json={"code": 0, "data": {"item": []}})

    client = _http_client(respond)
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            futs = [executor.submit(client.financial_statements, "income", _SYMBOLS[i]) for i in range(4)]
            assert two_in_flight.wait(2)
            time.sleep(interval * 2.5)
            release_slow.set()
            results = [f.result(2) for f in futs]
    finally:
        client.close()

    assert len(results) == 4
    starts.sort()
    assert starts[3] - starts[2] >= interval * 0.75
    assert all(b - a >= interval * 0.75 for a, b in pairwise(starts))


def test_financial_slot_wait_cancels_promptly_while_slots_held(monkeypatch):
    """两笔慢财务请求占满 _FINANCIAL_SLOTS 时，第 3 笔排队请求在取消后应立即退出且不发包、不漏槽。"""
    lock = Lock()
    http_calls: list[str] = []
    two_in_flight = Event()
    release_slow = Event()
    third_waiting_for_slot = Event()

    class _ObservableSemaphore(BoundedSemaphore):
        def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
            acquired = super().acquire(blocking=blocking, timeout=timeout)
            if timeout is not None and not acquired:
                third_waiting_for_slot.set()
            return acquired

    sem = _ObservableSemaphore(2)
    monkeypatch.setattr(fc, "_FINANCIAL_SLOTS", sem)
    monkeypatch.setattr(fc, "_REQUEST_INTERVAL_S", 0)
    monkeypatch.setattr(fc, "_FINANCIAL_REQUEST_INTERVAL_S", 0)

    def respond(request):
        symbol = request.url.params["thscode"]
        with lock:
            http_calls.append(symbol)
            if len(http_calls) == 2:
                two_in_flight.set()
        assert release_slow.wait(3)
        return httpx.Response(200, json={"code": 0, "data": {"item": []}})

    cancel_event = Event()
    client = _http_client(respond)
    try:
        with ThreadPoolExecutor(max_workers=3) as executor:
            fut1 = executor.submit(client.financial_statements, "income", _SYMBOLS[0])
            fut2 = executor.submit(client.financial_statements, "income", _SYMBOLS[1])
            assert two_in_flight.wait(2), "两笔慢财务请求未能占满 _FINANCIAL_SLOTS"

            fut3 = executor.submit(
                client.financial_statements, "income", _SYMBOLS[2], cancel_event=cancel_event,
            )
            assert third_waiting_for_slot.wait(2), "第 3 笔请求未进入槽位等待"

            # 释放慢请求之前先取消第 3 笔请求，必须迅速退出而非死等槽位
            t_cancel = time.monotonic()
            cancel_event.set()
            with pytest.raises(CancelledError):
                fut3.result(timeout=1.0)
            elapsed = time.monotonic() - t_cancel

            assert elapsed < 0.5
            assert not release_slow.is_set()
            assert not fut1.done() and not fut2.done()

            release_slow.set()
            assert fut1.result(timeout=2.0) == []
            assert fut2.result(timeout=2.0) == []
    finally:
        release_slow.set()
        client.close()

    assert len(http_calls) == 2
    assert set(http_calls) == set(_SYMBOLS[:2])
    # 两个信号量许可均须完整归还，无泄漏、无多释放
    assert sem.acquire(blocking=False)
    assert sem.acquire(blocking=False)
    assert not sem.acquire(blocking=False)
    sem.release()
    sem.release()


def test_acquire_slot_pre_cancelled_and_post_acquire_race_never_leak_permits():
    """进入前已取消或拿到槽位瞬间取消时，均须抛 CancelledError 且不获取/不泄漏任何许可。"""
    # 1. 进入前已取消：即使槽位可用也绝不调用 acquire，即使槽位已满也不等待不漏槽
    acquire_calls = 0

    class _SpySemaphore(BoundedSemaphore):
        def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
            nonlocal acquire_calls
            acquire_calls += 1
            return super().acquire(blocking=blocking, timeout=timeout)

    already_cancelled = Event()
    already_cancelled.set()
    spy_sem = _SpySemaphore(1)
    with pytest.raises(CancelledError), fc._acquire_slot(spy_sem, already_cancelled):
        pytest.fail("已取消不应进入临界区")
    assert acquire_calls == 0

    # 槽位已耗尽时进入前已取消同样立即失败且不破坏已有占用
    assert spy_sem.acquire(blocking=False)
    try:
        with pytest.raises(CancelledError), fc._acquire_slot(spy_sem, already_cancelled):
            pytest.fail("已取消不应进入临界区")
        assert acquire_calls == 1
    finally:
        spy_sem.release()
    assert spy_sem.acquire(blocking=False)
    spy_sem.release()

    # 2. 拿到槽位瞬间取消竞态：finally 必须归还刚拿到的许可
    race_cancel = Event()

    class _RaceSemaphore(BoundedSemaphore):
        def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
            acquired = super().acquire(blocking=blocking, timeout=timeout)
            if acquired:
                race_cancel.set()
            return acquired

    race_sem = _RaceSemaphore(1)
    with pytest.raises(CancelledError), fc._acquire_slot(race_sem, race_cancel):
        pytest.fail("拿到槽位瞬间已取消不应进入临界区")
    assert race_sem.acquire(blocking=False)
    assert not race_sem.acquire(blocking=False)
    race_sem.release()
