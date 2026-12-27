"""Process-local exclusive reentrant limiter for memory-heavy jobs."""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager


def _minimum_available_bytes() -> int:
    try:
        return max(0, int(os.environ.get("TICK_HEAVY_MIN_AVAILABLE_BYTES", str(1024**3))))
    except ValueError:
        return 1024**3


_HEAVY_MIN_AVAILABLE_BYTES = _minimum_available_bytes()
_MEMORY_POLL_S = 5.0


def _memory_admission_ok() -> bool:
    if _HEAVY_MIN_AVAILABLE_BYTES == 0:
        return True
    from app.services.memory_budget import memory_budget
    return memory_budget().available_bytes >= _HEAVY_MIN_AVAILABLE_BYTES


class HeavyJobLimitTimeoutError(TimeoutError):
    """Raised when the heavy-job slot cannot be acquired before its deadline."""


class HeavyJobCancelledError(RuntimeError):
    """Raised when slot acquisition is cancelled while waiting."""


class HeavyJobLimiter:
    """FIFO single-slot exclusive limiter with same-thread reentrant ``slot()``."""

    def __init__(self, *, cancel_poll_interval: float = 0.05) -> None:
        if cancel_poll_interval <= 0:
            raise ValueError("cancel_poll_interval must be positive")
        self._cancel_poll_interval = cancel_poll_interval
        self._busy = False
        self._condition = threading.Condition()
        self._waiters: deque[object] = deque()
        self._local = threading.local()

    @property
    def in_use(self) -> int:
        with self._condition:
            return 1 if self._busy else 0

    @property
    def available(self) -> int:
        with self._condition:
            return 0 if self._busy else 1

    def acquire(
        self,
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Wait for the exclusive slot and return ``False`` on cancellation or timeout."""
        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be non-negative")

        deadline = None if timeout is None else time.monotonic() + timeout
        next_mem_check = 0.0
        with self._condition:
            ticket = object()
            self._waiters.append(ticket)
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        return False
                    can_check_mem = (
                        self._waiters[0] is ticket
                        and not self._busy
                        and time.monotonic() >= next_mem_check
                    )
                    if can_check_mem:
                        # 内存采样移出条件锁，避免持锁解析 /proc 文件阻塞其它线程；
                        # 按 _MEMORY_POLL_S 独立节流，防止 cancel_event 高频轮询触发高频采样。
                        self._condition.release()
                        try:
                            mem_ok = _memory_admission_ok()
                        finally:
                            self._condition.acquire()
                        if cancel_event is not None and cancel_event.is_set():
                            return False
                        if mem_ok:
                            if self._waiters[0] is ticket and not self._busy:
                                self._busy = True
                                return True
                            continue
                        next_mem_check = time.monotonic() + _MEMORY_POLL_S

                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        return False
                    wait_for = remaining
                    if cancel_event is not None:
                        wait_for = self._cancel_poll_interval
                        if remaining is not None:
                            wait_for = min(wait_for, remaining)
                    if self._waiters[0] is ticket and not self._busy:
                        mem_wait = max(0.0, next_mem_check - time.monotonic())
                        wait_for = mem_wait if wait_for is None else min(wait_for, mem_wait)
                    elif wait_for is None or wait_for > _MEMORY_POLL_S:
                        wait_for = _MEMORY_POLL_S
                    self._condition.wait(wait_for)
            finally:
                self._waiters.remove(ticket)
                self._condition.notify_all()

    def release(self) -> None:
        """Release the exclusive slot previously acquired."""
        with self._condition:
            if not self._busy:
                raise RuntimeError("cannot release unacquired heavy-job slot")
            self._busy = False
            self._condition.notify_all()

    @contextmanager
    def slot(
        self,
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[HeavyJobLimiter]:
        """Reserve the exclusive slot in the executing thread, reusing an outer reservation."""
        if getattr(self._local, "held", False):
            if cancel_event is not None and cancel_event.is_set():
                raise HeavyJobCancelledError("heavy job was cancelled")
            yield self
            return
        acquired = self.acquire(timeout=timeout, cancel_event=cancel_event)
        if not acquired:
            if cancel_event is not None and cancel_event.is_set():
                raise HeavyJobCancelledError("heavy job was cancelled while waiting")
            raise HeavyJobLimitTimeoutError("timed out waiting for heavy job capacity")
        try:
            self._local.held = True
            yield self
        finally:
            self._local.held = False
            self.release()


shared_heavy_job_limiter = HeavyJobLimiter()
