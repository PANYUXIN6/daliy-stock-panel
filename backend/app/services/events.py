"""进程内有界事件总线 — 供 collector → web 内部运行时桥接复用。"""
from __future__ import annotations

import contextlib
import queue
import threading
import time
from typing import Any

_QUEUE_MAX = 200


def _serialize(event_type: str, payload: dict[str, Any], scope: str) -> dict[str, Any]:
    return {
        "type": event_type,
        "scope": scope,
        "data": payload,
        "ts": time.time(),
    }


class EventBus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []
        self._last_id = 0

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=_QUEUE_MAX)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock, contextlib.suppress(ValueError):
            self._subscribers.remove(q)

    def publish(self, event_type: str, payload: dict[str, Any], scope: str) -> None:
        """广播事件; scope = 订阅方票据需持有的最小 scope。"""
        event = _serialize(event_type, payload, scope)
        with self._lock:
            # SSE id 取毫秒时间戳但严格递增: 同一毫秒发布的多条 (如 append_many 一批告警)
            # 各得不同 id, 时钟回拨也不倒退, 客户端按 lastEventId 去重不会误丢事件。
            self._last_id = max(int(event["ts"] * 1000), self._last_id + 1)
            event["id"] = self._last_id
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(event)
            except queue.Full:
                # 慢消费者: 丢最旧, 保最新 (监控类事件新比全重要)
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except (queue.Empty, queue.Full):
                    pass
