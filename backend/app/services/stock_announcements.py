"""按股读取共享快照。仅 collector 刷新，映射及同一标的各自共享在途请求。"""
from __future__ import annotations

import inspect
import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.data_providers import cninfo_announcements as source
from app.market_time import cn_now
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)
_guard = threading.Lock()
_flights: dict[Path, Future] = {}


def _call_with_timeout(fn: Any, *args: Any, timeout: float | None) -> Any:
    if timeout is None:
        return fn(*args)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args)
    params = sig.parameters
    if "timeout" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, timeout=timeout)
    return fn(*args)


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise source.AnnouncementTimeoutError("巨潮公告请求预算已耗尽")
    return rem


def _single_flight(
    path: Path,
    fetch: Callable[[], dict],
    *,
    timeout: float | None = None,
) -> dict:
    with _guard:
        future = _flights.get(path)
        if future is None:
            owner = True
            _flights[path] = future = Future()
        else:
            owner = False
    if not owner:
        try:
            return future.result(timeout=max(0.0, float(timeout)) if timeout is not None else None)
        except FuturesTimeoutError as exc:
            raise source.AnnouncementTimeoutError("巨潮公告共享请求等待超时") from exc
    try:
        result = fetch()
        future.set_result(result)
        return result
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _guard:
            _flights.pop(path)


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("无法读取公告快照 %s", path, exc_info=True)
        return None


def _save(path: Path, payload: dict) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return payload


def _org_id(
    root: Path,
    code: str,
    before_write: Callable[[], None],
    *,
    timeout: float | None = None,
) -> str:
    path = root / "org_map.json"
    deadline = (time.monotonic() + float(timeout)) if timeout is not None else None

    def fetch():
        cached = _read(path)
        if cached:
            age = cn_now() - datetime.fromisoformat(cached["updated_at"])
            ttl = timedelta(hours=24) if code in cached["orgs"] else timedelta(minutes=10)
            if age < ttl:
                return cached["orgs"]
        try:
            orgs = _call_with_timeout(source.fetch_org_map, timeout=_remaining(deadline))
        except source.AnnouncementSourceError:
            if not cached:
                raise
            logger.warning("巨潮证券映射更新失败，沿用上次映射", exc_info=True)
            return cached["orgs"]
        before_write()
        _save(path, {"updated_at": cn_now().isoformat(), "orgs": orgs})
        return orgs

    # 只有实际刷新共享在途结果，不能让其他证券的缓存命中压制新股缺失时的补拉。
    cached = _read(path)
    if cached and code in cached["orgs"] and cn_now() - datetime.fromisoformat(cached["updated_at"]) < timedelta(hours=24):
        return cached["orgs"][code]
    org_id = _single_flight(path, fetch, timeout=_remaining(deadline)).get(code)
    if not org_id:
        raise source.AnnouncementSourceError("巨潮证券映射中暂未找到该股票，请稍后重试")
    return org_id


def read_snapshot(data_dir: Path, symbol: str) -> dict:
    symbol = source.validate_symbol(symbol)
    path = data_dir / "announcements" / "stocks" / f"{symbol}.json"
    return _read(path) or {"symbol": symbol, "fetched_at": None, "window": None, "items": []}


def refresh(
    data_dir: Path,
    symbol: str,
    before_write: Callable[[], None],
    *,
    timeout: float | None = None,
) -> dict:
    symbol = source.validate_symbol(symbol)
    root = data_dir / "announcements"
    path = root / "stocks" / f"{symbol}.json"
    deadline = (time.monotonic() + float(timeout)) if timeout is not None else None

    def fetch():
        cached = _read(path)
        now = cn_now()
        if cached and timedelta(0) <= now - datetime.fromisoformat(cached["fetched_at"]) < timedelta(seconds=2):
            return cached
        org_id = _org_id(root, symbol[:6], before_write, timeout=_remaining(deadline))
        start, end = now.date() - timedelta(days=14), now.date() + timedelta(days=3)
        items = _call_with_timeout(
            source.fetch_items, symbol, org_id, start, end, timeout=_remaining(deadline),
        )
        before_write()
        return _save(path, {"symbol": symbol, "fetched_at": cn_now().isoformat(),
                            "window": {"start": start.isoformat(), "end": end.isoformat()}, "items": items})

    return _single_flight(path, fetch, timeout=_remaining(deadline))
