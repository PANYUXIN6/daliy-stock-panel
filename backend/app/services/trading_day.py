"""共享交易日历：采集服务更新，所有读取和调度判断只访问本地文件。"""
from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from app.market_time import cn_now
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# (path, mtime_ns, size) → (start_date, end_date, frozenset(days), raw_dict)
_CACHE_LOCK = threading.Lock()
_CALENDAR_CACHE: dict[str, tuple[tuple[int, int], tuple[date, date, frozenset[str]] | None, dict]] = {}


def _path(data_dir: Path | None = None) -> Path:
    if data_dir is None:
        from app.config import settings
        data_dir = settings.data_dir
    return data_dir / "calendar" / "trading_days.json"


def _load_cached(data_dir: Path | None = None) -> tuple[tuple[date, date, frozenset[str]] | None, dict]:
    path = _path(data_dir)
    key = str(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        with _CACHE_LOCK:
            _CALENDAR_CACHE.pop(key, None)
        return None, {}
    sig = (st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        cached = _CALENDAR_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1], cached[2]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, {}
    parsed: tuple[date, date, frozenset[str]] | None = None
    if isinstance(raw, dict) and raw.get("start") and raw.get("end") and isinstance(raw.get("days"), list):
        parsed = (
            date.fromisoformat(raw["start"]),
            date.fromisoformat(raw["end"]),
            frozenset(raw["days"]),
        )
    elif not isinstance(raw, dict):
        raw = {}
    with _CACHE_LOCK:
        if len(_CALENDAR_CACHE) > 64:
            _CALENDAR_CACHE.clear()
        _CALENDAR_CACHE[key] = (sig, parsed, raw)
    return parsed, raw


def sync_calendar(data_dir: Path | None = None) -> dict:
    """collector 显式更新 fuyao 日历；不可用时保留已保存日历，不猜测交易日。"""
    from app.data_providers import custom as custom_sources

    if not custom_sources.is_custom_provider("fuyao"):
        return {"updated": False, "reason": "交易日历数据源未配置"}
    days = custom_sources.get_provider("fuyao").trading_days()
    if not days:
        return {"updated": False, "reason": "交易日历数据源未返回日期"}
    now = cn_now()
    payload = {
        "days": sorted(d.isoformat() for d in days),
        "start": min(days).isoformat(),
        # 日历端点提供近一年截至当日的日期；当日缺席即休市。
        "end": max(now.date(), max(days)).isoformat(),
        "updated_at": now.isoformat(),
    }
    previous = calendar_status(data_dir)
    # 供应商滚动一年窗口不能删掉已经确认的事件交易日；合并连续的自然日覆盖，
    # 长期停采形成的未知区间不据此假装连续已知。
    if (previous and min(days) <= date.fromisoformat(previous["end"]) + timedelta(days=1)
            and date.fromisoformat(previous["start"]) <= date.fromisoformat(payload["end"]) + timedelta(days=1)):
        payload["days"] = sorted(set(previous["days"]) | set(payload["days"]))
        payload["start"] = min(previous["start"], payload["start"])
        payload["end"] = max(previous["end"], payload["end"])
    path = _path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
    with _CACHE_LOCK:
        _CALENDAR_CACHE.pop(str(path), None)
    from app.services.shared_runtime import publish_data_update
    publish_data_update(path.parent.parent, ["calendar"])
    return {"updated": True, "start": payload["start"], "end": payload["end"]}


def calendar_fingerprint(data_dir: Path | None = None) -> tuple[int, int] | None:
    """返回本地交易日历文件的 (mtime_ns, size) 指纹，缺失时返回 None。"""
    try:
        st = _path(data_dir).stat()
    except FileNotFoundError:
        return None
    return (st.st_mtime_ns, st.st_size)


def invalidate_calendar_cache(data_dir: Path | None = None) -> None:
    """失效本地交易日历内存缓存；用于采集更新通知后的网页端刷新。"""
    with _CACHE_LOCK:
        if data_dir is None:
            _CALENDAR_CACHE.clear()
        else:
            _CALENDAR_CACHE.pop(str(_path(data_dir)), None)


def calendar_status(data_dir: Path | None = None) -> dict:
    _, raw = _load_cached(data_dir)
    return dict(raw)


def is_trading_day(now: datetime | None = None, *, data_dir: Path | None = None) -> bool | None:
    """True=交易日，False=日历确认休市，None=本地日历尚未覆盖。绝不联网。"""
    day = (now or cn_now()).date()
    parsed, _ = _load_cached(data_dir)
    if parsed is None:
        return None
    start_date, end_date, days_set = parsed
    if not (start_date <= day <= end_date):
        return None
    return day.isoformat() in days_set
