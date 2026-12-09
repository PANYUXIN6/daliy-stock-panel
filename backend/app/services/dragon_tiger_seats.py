"""龙虎榜游资席位滚动 60 日画像：严格消费已揭晓的次日收益，识别高砸盘一日游席位。"""
from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict, defaultdict
from datetime import date
from itertools import pairwise
from pathlib import Path
from statistics import median

import polars as pl

from app.services.evening_report_rules import finite
from app.services.fs_utils import atomic_write_parquet

logger = logging.getLogger(__name__)
VERSION = "dragon-tiger-seats-v1"
LOOKBACK_DAYS = 60
MIN_SAMPLES = 5
HIGH_DUMP_RATE = 0.65
HIGH_DUMP_OC_MEDIAN = -0.02
_PROFILES_CACHE_MAX = 64
_PROFILES_CACHE_LOCK = threading.Lock()
_PROFILES_CACHE: OrderedDict[tuple[str, str, tuple], frozenset[str]] = OrderedDict()

PROFILE_SCHEMA = {
    "seat_name": pl.String,
    "as_of": pl.String,
    "sample_count": pl.Int64,
    "next_open_premium_median": pl.Float64,
    "intraday_dump_rate": pl.Float64,
    "open_to_close_median": pl.Float64,
    "is_high_dump_seat": pl.Boolean,
}


def seat_profiles_path(data_dir: Path) -> Path:
    root = Path(data_dir).resolve() / "dragon_tiger"
    path = root / "seat_profiles.parquet"
    if path.resolve() != path:
        raise ValueError("席位画像路径不能经过符号链接")
    return path


def _load_board_json(data_dir: Path, day: str) -> dict | None:
    path = Path(data_dir) / "dragon_tiger" / f"date={day}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _extract_hot_money_net_buys(payload: dict) -> list[tuple[str, str, float]]:
    """提取 (seat_name, symbol, net_buy_value) 净买入记录。"""
    hot = payload.get("hot_money")
    items = hot.get("hot_money_items") if isinstance(hot, dict) else None
    if not isinstance(items, list):
        return []
    out: list[tuple[str, str, float]] = []
    for seat in items:
        if not isinstance(seat, dict):
            continue
        seat_name = str(seat.get("name") or "").strip()
        if not seat_name:
            continue
        for row in seat.get("rows") or []:
            if not isinstance(row, dict):
                continue
            sym = row.get("thscode") or row.get("symbol")
            if not isinstance(sym, str) or not sym:
                continue
            net = row.get("hot_money_item_net_value")
            if net is None:
                net = row.get("net_value")
            if finite(net, positive=True):
                out.append((seat_name, sym.upper(), float(net)))
    return out


def build_seat_profiles(
    data_dir: Path,
    as_of: str,
    calendar: list[str],
    *,
    lookback_days: int = LOOKBACK_DAYS,
) -> pl.DataFrame:
    """按截止日 <= as_of 滚动 60 个交易日统计席位次日溢价与高开低走砸盘率（严禁未来函数）。"""
    from app.services.evening_report_inputs import load_evaluation_inputs

    days = [d for d in sorted(set(calendar)) if d <= as_of]
    if len(days) < 2:
        return pl.DataFrame(schema=PROFILE_SCHEMA)
    window = days[-lookback_days:]
    next_map = dict(pairwise(days))
    events: list[tuple[str, str, str, str]] = []
    symbols: set[str] = set()
    needed_days: set[str] = set()
    for t in window:
        t1 = next_map.get(t)
        # 严格因果：次一交易日 t+1 必须 <= as_of（收益已揭晓）
        if not t1 or t1 > as_of:
            continue
        payload = _load_board_json(data_dir, t)
        if not payload:
            continue
        for seat_name, sym, _net in _extract_hot_money_net_buys(payload):
            events.append((seat_name, sym, t, t1))
            symbols.add(sym)
            needed_days.add(t)
            needed_days.add(t1)
    if not events:
        return pl.DataFrame(schema=PROFILE_SCHEMA)

    try:
        mkt = load_evaluation_inputs(data_dir, date.fromisoformat(as_of), symbols=symbols, days=needed_days)
    except Exception:  # noqa: BLE001 - 历史评价输入缺失时降级为空画像
        return pl.DataFrame(schema=PROFILE_SCHEMA)
    prices = {
        (r["symbol"], str(r["date"])): r
        for r in mkt.prices.iter_rows(named=True)
        if r.get("formal") is True
    }
    halts = {(r["symbol"], str(r["date"])) for r in mkt.provenance.get("suspensions", [])}

    by_seat: dict[str, list[tuple[float, float, bool]]] = defaultdict(list)
    for seat_name, sym, t, t1 in events:
        if (sym, t) in halts or (sym, t1) in halts:
            continue
        b0, b1 = prices.get((sym, t)), prices.get((sym, t1))
        if not b0 or not b1:
            continue
        c0, o1, c1 = b0.get("close"), b1.get("open"), b1.get("close")
        if not (finite(c0, positive=True) and finite(o1, positive=True) and finite(c1, positive=True)):
            continue
        open_prem = o1 / c0 - 1.0
        oc_ret = c1 / o1 - 1.0
        dumped = c1 < o1 * 0.96
        by_seat[seat_name].append((open_prem, oc_ret, dumped))

    rows = []
    for seat_name, obs in sorted(by_seat.items()):
        n = len(obs)
        prem_med = round(median(x[0] for x in obs), 6)
        oc_med = round(median(x[1] for x in obs), 6)
        dump_rate = round(sum(1 for x in obs if x[2]) / n, 6)
        is_high_dump = bool(n >= MIN_SAMPLES and dump_rate >= HIGH_DUMP_RATE - 1e-12 and oc_med <= HIGH_DUMP_OC_MEDIAN + 1e-12)
        rows.append({
            "seat_name": seat_name,
            "as_of": as_of,
            "sample_count": n,
            "next_open_premium_median": prem_med,
            "intraday_dump_rate": dump_rate,
            "open_to_close_median": oc_med,
            "is_high_dump_seat": is_high_dump,
        })
    return pl.DataFrame(rows, schema=PROFILE_SCHEMA) if rows else pl.DataFrame(schema=PROFILE_SCHEMA)


def update_seat_profiles(data_dir: Path, as_of: str) -> pl.DataFrame:
    from app.services.trading_day import calendar_status

    root = Path(data_dir)
    days = calendar_status(root).get("days", [])
    profiles = build_seat_profiles(root, as_of, days)
    out_path = seat_profiles_path(root)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(profiles, out_path)
    resolved = str(root.resolve())
    with _PROFILES_CACHE_LOCK:
        for key in [k for k in _PROFILES_CACHE if k[0] == resolved]:
            _PROFILES_CACHE.pop(key, None)
    return profiles


def _seat_cache_fingerprint(root: Path, cutoff: str) -> tuple:
    stored = seat_profiles_path(root)
    stored_sig = None
    if stored.is_file():
        try:
            st = stored.stat()
            stored_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            stored_sig = None
    dt_dir = root / "dragon_tiger"
    dir_mtime = None
    latest_json = 0
    json_count = 0
    if dt_dir.is_dir():
        try:
            dir_mtime = dt_dir.stat().st_mtime_ns
            for entry in dt_dir.iterdir():
                name = entry.name
                if name.startswith("date=") and name.endswith(".json") and name[5:15] <= cutoff:
                    json_count += 1
                    try:
                        mt = entry.stat().st_mtime_ns
                        if mt > latest_json:
                            latest_json = mt
                    except OSError:
                        continue
        except OSError:
            dir_mtime = None
    return (stored_sig, dir_mtime, json_count, latest_json)


def _resolve_dump_seats(root: Path, cutoff: str, calendar: list[str] | None) -> frozenset[str]:
    resolved = str(root.resolve())
    fp = _seat_cache_fingerprint(root, cutoff)
    cache_key = (resolved, cutoff, fp)
    with _PROFILES_CACHE_LOCK:
        cached = _PROFILES_CACHE.get(cache_key)
        if cached is not None:
            _PROFILES_CACHE.move_to_end(cache_key)
            return cached
    profiles: pl.DataFrame | None = None
    stored_path = seat_profiles_path(root)
    if stored_path.is_file():
        try:
            df = pl.read_parquet(stored_path)
            if not df.is_empty() and "as_of" in df.columns and df["as_of"][0] == cutoff:
                profiles = df
        except (OSError, pl.exceptions.PolarsError):
            profiles = None
    if profiles is None:
        if calendar is None:
            from app.services.trading_day import calendar_status
            calendar = calendar_status(root).get("days", [])
        profiles = build_seat_profiles(root, cutoff, calendar)
    dump_seats = (
        frozenset(profiles.filter(pl.col("is_high_dump_seat").eq(True))["seat_name"].to_list())
        if not profiles.is_empty()
        else frozenset()
    )
    with _PROFILES_CACHE_LOCK:
        _PROFILES_CACHE[cache_key] = dump_seats
        _PROFILES_CACHE.move_to_end(cache_key)
        while len(_PROFILES_CACHE) > _PROFILES_CACHE_MAX:
            _PROFILES_CACHE.popitem(last=False)
    return dump_seats


def _flag_payload_symbols(payload: dict, dump_seats: frozenset[str], top_k_seats: int) -> tuple[set[str], dict[str, list[str]]]:
    if not dump_seats:
        return set(), {}
    by_symbol: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for seat_name, sym, net in _extract_hot_money_net_buys(payload):
        by_symbol[sym].append((net, seat_name))
    flagged: dict[str, list[str]] = {}
    for sym, entries in by_symbol.items():
        entries.sort(key=lambda item: (-item[0], item[1]))
        top_seats = [name for _, name in entries[:top_k_seats]]
        hit = [name for name in top_seats if name in dump_seats]
        if hit:
            flagged[sym] = hit
    return set(flagged), flagged


def high_dump_symbols_for_days(
    data_dir: Path | None,
    target_days: list[str],
    *,
    as_of: str,
    calendar: list[str] | None = None,
    top_k_seats: int = 2,
) -> dict[str, tuple[set[str], dict[str, list[str]]]]:
    """按同一 as_of 批量返回多个 target_day 的高砸盘席位命中结果，避免重复构建 60 日画像。"""
    if data_dir is None or not target_days:
        return {}
    root = Path(data_dir)
    payloads: dict[str, dict] = {}
    for day in target_days:
        if day:
            payload = _load_board_json(root, day)
            if payload:
                payloads[day] = payload
    results: dict[str, tuple[set[str], dict[str, list[str]]]] = {day: (set(), {}) for day in target_days if day}
    if not payloads:
        return results
    dump_seats = _resolve_dump_seats(root, as_of, calendar)
    if not dump_seats:
        return results
    for day, payload in payloads.items():
        results[day] = _flag_payload_symbols(payload, dump_seats, top_k_seats)
    return results


def high_dump_symbols_for_day(
    data_dir: Path | None,
    target_day: str,
    *,
    as_of: str | None = None,
    calendar: list[str] | None = None,
    top_k_seats: int = 2,
) -> tuple[set[str], dict[str, list[str]]]:
    """返回 target_day 龙虎榜买方前 K 净买席位命中高砸盘一日游席位的标的集合与席位明细（严格因果）。"""
    if data_dir is None or not target_day:
        return set(), {}
    root = Path(data_dir)
    payload = _load_board_json(root, target_day)
    if not payload:
        return set(), {}
    dump_seats = _resolve_dump_seats(root, as_of or target_day, calendar)
    return _flag_payload_symbols(payload, dump_seats, top_k_seats)
