from __future__ import annotations

import threading
import time

import pytest

from app.services.heavy_job_limiter import (
    HeavyJobCancelledError,
    HeavyJobLimiter,
    HeavyJobLimitTimeoutError,
    shared_heavy_job_limiter,
)


def test_exclusive_slot_and_timeout() -> None:
    limiter = HeavyJobLimiter()

    assert limiter.available == 1
    assert limiter.acquire(timeout=0)
    assert limiter.in_use == 1
    assert limiter.available == 0
    assert not limiter.acquire(timeout=0.01)
    limiter.release()
    assert limiter.in_use == 0
    assert limiter.available == 1


def test_waiting_acquire_can_be_cancelled() -> None:
    limiter = HeavyJobLimiter(cancel_poll_interval=0.01)
    cancel_event = threading.Event()
    assert limiter.acquire(timeout=0)

    result: list[bool] = []
    waiter = threading.Thread(
        target=lambda: result.append(
            limiter.acquire(timeout=1, cancel_event=cancel_event)
        )
    )
    waiter.start()
    time.sleep(0.03)
    cancel_event.set()
    waiter.join(timeout=1)

    assert not waiter.is_alive()
    assert result == [False]
    assert limiter.in_use == 1
    limiter.release()


def test_context_manager_releases_after_body_error() -> None:
    limiter = HeavyJobLimiter()

    with pytest.raises(ValueError, match="body failed"), limiter.slot(timeout=0):
        raise ValueError("body failed")

    assert limiter.in_use == 0
    assert limiter.acquire(timeout=0)
    limiter.release()


def test_context_manager_distinguishes_timeout_and_cancellation() -> None:
    limiter = HeavyJobLimiter()
    assert limiter.acquire(timeout=0)

    with pytest.raises(HeavyJobLimitTimeoutError), limiter.slot(timeout=0.01):
        pytest.fail("unreachable")

    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(HeavyJobCancelledError), limiter.slot(cancel_event=cancelled):
        pytest.fail("unreachable")

    limiter.release()


def test_invalid_release_raises_without_corrupting_state() -> None:
    limiter = HeavyJobLimiter()

    with pytest.raises(RuntimeError):
        limiter.release()
    assert limiter.available == 1
    assert limiter.in_use == 0


def test_module_singleton_starts_available() -> None:
    assert isinstance(shared_heavy_job_limiter, HeavyJobLimiter)
    assert shared_heavy_job_limiter.available in (0, 1)


def test_nested_slot_reuses_same_thread_reservation() -> None:
    limiter = HeavyJobLimiter()
    with limiter.slot(timeout=0):
        with limiter.slot(timeout=0):
            assert limiter.in_use == 1
        assert limiter.in_use == 1
    assert limiter.in_use == 0


def test_waiting_job_is_served_fifo_without_overtaking() -> None:
    limiter = HeavyJobLimiter()
    assert limiter.acquire(timeout=0)
    entered = threading.Event()
    finish = threading.Event()

    def waiter_job():
        with limiter.slot(timeout=2):
            entered.set()
            assert finish.wait(2)

    waiter = threading.Thread(target=waiter_job)
    waiter.start()
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with limiter._condition:
                if limiter._waiters:
                    break
            time.sleep(0.005)
        else:
            pytest.fail("waiter job did not queue")
        assert not limiter.acquire(timeout=0)
        limiter.release()
        assert entered.wait(1)
    finally:
        finish.set()
        waiter.join(2)
    assert not waiter.is_alive()
    assert limiter.in_use == 0
