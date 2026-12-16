"""进程内有界事件总线测试 — 供 collector → web 运行时桥接。"""
from __future__ import annotations

import queue

import pytest

from app.services.events import EventBus


def test_bus_pubsub_and_scope_tag():
    b = EventBus()
    q = b.subscribe()
    b.publish("alert", {"rule_id": "r1"}, scope="read:analysis")
    ev = q.get_nowait()
    assert ev["type"] == "alert" and ev["scope"] == "read:analysis"
    assert ev["data"] == {"rule_id": "r1"}
    b.unsubscribe(q)
    b.publish("alert", {"x": 1}, scope="read:analysis")
    with pytest.raises(queue.Empty):
        q.get_nowait()


def test_bus_slow_consumer_drops_oldest():
    b = EventBus()
    q = b.subscribe()
    for i in range(250):  # 超过 _QUEUE_MAX=200, 前 50 个被挤掉
        b.publish("tick", {"i": i}, scope="*")
    first = q.get_nowait()["data"]["i"]
    assert first == 50
    assert q.get_nowait()["data"]["i"] == 51


def test_bus_event_ids_distinct_within_one_millisecond(monkeypatch: pytest.MonkeyPatch):
    from app.services import events as events_mod

    b = EventBus()
    q = b.subscribe()
    monkeypatch.setattr(events_mod.time, "time", lambda: 1700000000.123)
    for i in range(3):
        b.publish("alert", {"i": i}, scope="read:analysis")
    # 时钟回拨: id 也不倒退
    monkeypatch.setattr(events_mod.time, "time", lambda: 1699999999.0)
    b.publish("alert", {"i": 3}, scope="read:analysis")

    ids = [q.get_nowait()["id"] for _ in range(4)]
    assert ids == [1700000000123, 1700000000124, 1700000000125, 1700000000126]
