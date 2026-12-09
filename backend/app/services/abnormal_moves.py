"""偏移异动共用正式日度回放；盘中量价信号独立读取。"""
from __future__ import annotations

import logging
import threading
import time
from bisect import bisect_left
from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import Future
from datetime import date
from math import isfinite
from pathlib import Path
from typing import Any

import polars as pl

from app.enriched_generation import enriched_publication_incomplete
from app.indicators.abnormal_rules import (
    BENCHMARKS,
    LOOKBACK,
    VERSION,
    advance,
    benchmark_key,
    positive,
    project_headroom,
    replay,
)
from app.indicators.pipeline import current_benchmark_returns
from app.market_time import cn_today
from app.parquet import scan_daily_parquet, scan_enriched_parquet
from app.price_limits import is_no_limit_day, parse_listing_date
from app.services.evening_report_inputs import _factor_events, _raw_halt
from app.services.evening_report_store import discard_stale_abnormal_move
from app.services.postmarket import read_suspensions
from app.services.trading_day import calendar_status
from app.tickflow.sector_review_reader import fingerprint

RULES_META = [
    {"board": board, "st": False, "thresholds": {"3d": {"up": pct, "down": pct},
     "10d": {"up": 1., "down": .5}, "30d": {"up": 2., "down": .7}},
     "note": note} for board, pct, note in (
         ("主板", .2, "十日同向4次；换手率30倍且累计20%"),
         ("创业板", .3, "十日同向3次"))
]


def _paths(root, table, days):
    return tuple(p for day in days for p in sorted((root / table / f"date={day}").glob("*.parquet")))


_cache_lock = threading.Lock()
_state_cache = OrderedDict()
logger = logging.getLogger(__name__)


def daily_states(root, calendar, securities, *, background=False):
    """Key includes the actual dated files, including corrections that keep the latest date."""
    days = tuple(calendar[-(LOOKBACK+1):])
    if enriched_publication_incomplete(root):
        return None if background else {}
    if not days or not securities:
        return {}
    stock, index, raw = (_paths(root, table, days) for table in
                         ("kline_daily_enriched", "kline_index_daily", "kline_daily"))
    if not stock:
        return {}
    # Live writes also advance the global stock generation. Reuse a closed generation
    # when all of its dated inputs are byte-for-byte the same files.
    stamps = [*stock, *index, *raw, root / "adj_factor/all.parquet",
              *(root / "trading_status" / f"{d}.json" for d in days)]
    universe = tuple(sorted(securities))
    key = (root, days, universe, fingerprint(stamps, root))
    with _cache_lock:
        future = _state_cache.get(key)
        new = future is None
        if new:
            future = _state_cache[key] = Future()
            if len(_state_cache) > 4:
                _state_cache.popitem(last=False)
        else:
            _state_cache.move_to_end(key)

    def build():
        try:
            states = _daily_states(root, days, universe, stock, index, raw)
            future.set_result(states)
        except Exception as exc:  # noqa: BLE001 — forward the worker failure to every waiting caller
            with _cache_lock:
                _state_cache.pop(key, None)
            future.set_exception(exc)
            if background:
                logger.warning("异动历史状态预热失败", exc_info=True)

    if new and background:
        threading.Thread(target=build, name="abnormal-history", daemon=True).start()
    elif new:
        build()
    if background and not future.done():
        return None
    return future.result()


def _daily_states(root, days, securities, stock_files, index_files, raw_files):
    # Securities contain (symbol, ISO listing date or ""). Names and membership are supplied as-of the caller's day.
    symbols = [s for s, _ in securities]
    stocks = (scan_enriched_parquet(stock_files).filter(pl.col("symbol").is_in(symbols) & pl.col("quote_ts").is_null())
              .select("symbol", pl.col("date").cast(pl.String), "close", "turnover_rate").collect())
    factors = _factor_events(root, date.fromisoformat(days[-1]), symbols)
    invalid = set(factors.filter(pl.col("ex_factor").is_null())["symbol"]) if factors is not None else set()
    halts = defaultdict(set)
    for item in read_suspensions(root, list(days)):
        halts[item["symbol"]].add(item["date"])
    if raw_files:
        formal = (scan_daily_parquet(raw_files).filter(pl.col("symbol").is_in(symbols) & pl.col("quote_ts").is_null())
                  .select("symbol", pl.col("date").cast(pl.String), _raw_halt().fill_null(False).alias("halted")).collect())
        stocks = stocks.join(formal.filter(~pl.col("halted")), on=["symbol", "date"], how="semi")
        for s, d in formal.filter(pl.col("halted")).select("symbol", "date").iter_rows():
            halts[s].add(d)
    groups = stocks.partition_by("symbol", as_dict=True, include_key=False)
    indices = defaultdict(dict)
    if index_files:
        frame = (scan_daily_parquet(index_files).filter(pl.col("symbol").is_in(list(BENCHMARKS.values()))
                                                        & pl.col("quote_ts").is_null())
                 .select("symbol", pl.col("date").cast(pl.String), "close").collect())
        for s, d, c in frame.iter_rows():
            indices[s][d] = c
    results = {}
    for symbol, listing in securities:
        group = groups.get((symbol,))
        bars = {day: (None if symbol in invalid else close, turnover)
                for day, close, turnover in group.iter_rows()} if group is not None else {}
        halts[symbol].difference_update(bars)
        benchmark = BENCHMARKS[benchmark_key(symbol)]
        results[symbol] = replay(symbol, days, bars, indices[benchmark], halts[symbol], listing)
    return results


def _metadata(root):
    path = root / "instruments/instruments.parquet"
    return {r["symbol"]: r for r in pl.read_parquet(path).iter_rows(named=True)} if path.is_file() else {}


def refresh_report_moves(root, day, records):
    targets = []
    for row in records:
        obs = row.get("observation")
        if not obs:
            continue
        discard_stale_abnormal_move(obs)
        move = obs.get("abnormal_move")
        if (not move or not move.get("history_complete")) and benchmark_key(row["symbol"], row.get("name")):
            targets.append(row)
    if not targets:
        return
    try:
        days = [d for d in calendar_status(root).get("days", []) if d <= day]
        if not days or days[-1] != day:
            return
        meta = _metadata(root)
        results = daily_states(root, days, [(r["symbol"], str(meta.get(r["symbol"], {}).get("listing_date") or ""))
                                           for r in targets])
    except (OSError, ValueError, pl.exceptions.PolarsError) as exc:
        logger.warning("晚报 %s 异动补算输入不可用: %s", day, exc)
        return
    for row in targets:
        pair = results.get(row["symbol"])
        if pair and pair[1]:
            move = row["observation"].get("abnormal_move") or {}
            # 缺逐日完整性标记的定稿，须有完整回放或原有缺口证据才替换展示值。
            if (not move or pair[1]["history_complete"] or move.get("history_complete") is False
                    or move["status"] in ("pending_benchmark", "data_gap")
                    or move.get("price_gap") or move.get("turnover_status") == "data_gap"):
                row["observation"]["abnormal_move"] = pair[1]


def build_overview(repo, quote_service=None, *, min_closeness=.5, limit=200, background=False,
                   snapshot: tuple[pl.DataFrame, date | None] | None = None,
                   benchmark_returns: dict[str, float] | None = None,
                   include_headroom: bool = True):
    latest, cache_day = repo.get_enriched_latest() if snapshot is None else snapshot
    root = Path(repo.store.data_dir)
    today = cn_today()
    calendar = [d for d in calendar_status(root).get("days", []) if cache_day and d <= cache_day.isoformat()]
    meta = _metadata(root)
    rows = []
    headroom_ctx: dict[str, tuple[Any, bool, float | None, float | None, float | None, float | None]] = {}
    bases = {}
    fields = ("symbol", "name", "close", "raw_close", "change_pct", "quote_ts", "turnover_rate")
    for row in latest.select(c for c in fields if c in latest.columns).iter_rows(named=True):
        symbol = row["symbol"]
        info = meta.get(symbol, {})
        name = row.get("name") or info.get("name")
        if (benchmark_key(symbol, name) and not info.get("is_st") and info.get("type", "stock") == "stock"
                and info.get("security_type") in (None, "a_share") and info.get("is_current") is not False):
            bases[symbol] = (row, name, str(info.get("listing_date") or ""))
    if benchmark_returns is None:
        quotes = quote_service.get_index_quotes() if quote_service and bases else None
        benchmark_returns = current_benchmark_returns(quotes, today)
    projecting = False
    if calendar and cache_day.isoformat() == calendar[-1]:
        for live in (False, True):
            subset = [(s, listing) for s, (r, _, listing) in bases.items()
                      if (r.get("quote_ts") is not None) == live]
            sessions = calendar[:-1] if live else calendar
            if live and cache_day != today:
                continue
            states = daily_states(root, sessions, subset, background=background)
            if states is None:
                return None
            for s, (state, result) in states.items():
                row, name, listing = bases[s]
                est_stock = None
                est_index = None
                if live:
                    projecting = True
                    rt, index_rt = row.get("change_pct"), benchmark_returns.get(state.benchmark)
                    est_stock = state.prev_stock * (1 + rt) if state.prev_stock and rt is not None else None
                    est_index = state.prev_index * (1 + index_rt) if state.prev_index and index_rt is not None else None
                    listed = parse_listing_date(listing)
                    free = is_no_limit_day(s, listed, today, day_rank=len(calendar) - bisect_left(calendar, listing)) if listed else False
                    result = advance(state, calendar[-1], est_stock, est_index, row.get("turnover_rate"), unrestricted=free, estimate=True)
                if result:
                    rows.append(dict(**result, symbol=s, name=name, board="创业板" if s.startswith("30") else "主板",
                                     st=False, close=row.get("close"), rt_pct=row.get("change_pct")))
                    if include_headroom:
                        headroom_ctx[s] = (
                            state, live,
                            est_stock if live else row.get("close"),
                            row.get("raw_close"),
                            row.get("change_pct"),
                            est_index,
                        )
    counts = Counter(r["status"] for r in rows)
    counts["triggered"] = counts["ordinary_triggered"] + counts["severe_triggered"]
    visible = [r for r in rows if r["max_closeness"] >= min_closeness or r["key_monitoring"]
               or r["status"] in ("pending_benchmark", "data_gap")]
    visible.sort(key=lambda r: (-r["max_closeness"], r["symbol"]))
    top_rows = visible[:limit]
    if include_headroom:
        target_day_s = calendar[-1] if calendar else None
        for item in top_rows:
            if item.get("price_gap") or item.get("status") in ("pending_benchmark", "data_gap"):
                continue
            ctx = headroom_ctx.get(item["symbol"])
            if not ctx:
                continue
            state, is_live, qfq_val, raw_val, chg, est_idx = ctx
            if not positive(raw_val):
                continue
            if is_live:
                if (
                    not positive(est_idx)
                    or not positive(qfq_val)
                    or chg is None
                    or not isfinite(chg)
                    or (1.0 + chg) <= 0
                ):
                    continue
                prev_raw = raw_val / (1.0 + chg)
                hr = project_headroom(
                    state, target_day_s, state.prev_stock, prev_raw,
                    symbol=item["symbol"], est_index=est_idx, current_qfq=qfq_val, mode="today",
                )
            else:
                qfq_base = qfq_val if positive(qfq_val) else state.prev_stock
                if not positive(qfq_base):
                    continue
                hr = project_headroom(
                    state, None, qfq_base, raw_val,
                    symbol=item["symbol"], mode="next_day",
                )
            if hr.get("status") == "known":
                item["headroom"] = {
                    "mode": hr.get("mode"),
                    "severe_cap_pct": hr.get("severe_cap_pct"),
                    "severe_trigger_price": hr.get("severe_trigger_price"),
                    "ordinary_cap_pct": hr.get("ordinary_cap_pct"),
                    "ordinary_trigger_price": hr.get("ordinary_trigger_price"),
                    "remaining_severe_from_last_pct": hr.get("remaining_severe_from_last_pct"),
                    "remaining_ordinary_from_last_pct": hr.get("remaining_ordinary_from_last_pct"),
                    "binding_window": hr.get("binding_window"),
                    "limit_triggers_severe": hr.get("limit_triggers_severe"),
                    "limit_triggers_ordinary": hr.get("limit_triggers_ordinary"),
                    "same_dir_up": hr.get("prior_same_dir_up"),
                    "same_dir_threshold": hr.get("same_dir_threshold"),
                }
    return dict(asof=time.time(), cache_date=cache_day.isoformat() if cache_day else None,
                includes_today=cache_day == today and not projecting, is_intraday_estimate=projecting,
                rule_version=VERSION, rules=RULES_META, counts=counts, rows=top_rows)


# ================================================================
# 盘中异动 (量价信号聚合, 异动监控「盘中」tab)
#
# 数据源: enriched 最新快照的当日消息号列 (零新增采集):
# 涨停/跌停/跌停翘板/炸板/放量(量比≥2)/创60日新高/新低。
# 行序 = 信号优先级 (涨停 > 炸板 > 翘板 > 跌停 > 新高 > 新低 > 放量),
# 同级按 |今日涨跌| 降序; counts 供前端筛选 chips 展示各类型数量。
# ================================================================

_INTRADAY_SIGNALS: tuple[tuple[str, str], ...] = (
    ("signal_limit_up", "limit_up"),
    ("signal_broken_limit_up", "broken"),
    ("signal_limit_down_recovery", "recovery"),
    ("signal_limit_down", "limit_down"),
    ("signal_n_day_high", "new_high"),
    ("signal_n_day_low", "new_low"),
    ("signal_volume_surge", "volume_surge"),
)
_INTRADAY_PRIORITY = {key: i for i, (_, key) in enumerate(_INTRADAY_SIGNALS)}
_INTRADAY_COLS = ("symbol", "name", "close", "change_pct", "amplitude",
                  "vol_ratio_5d", "turnover_rate", "consecutive_limit_ups")


def build_intraday(repo: Any, limit: int = 500, as_of: date | None = None) -> dict[str, Any]:
    """返回所选日异动信号；实时入口优先读盘中快照。"""
    if as_of is None:
        df, cache_date = repo.get_enriched_latest()
    else:
        from app.services.screener import ScreenerService
        df = ScreenerService(repo)._load_enriched_for_date(as_of)
        cache_date = as_of if not df.is_empty() else None
    empty = {"cache_date": cache_date.isoformat() if cache_date else None,
             "counts": {}, "rows": []}
    if df.is_empty() or "symbol" not in df.columns:
        return empty
    present = [(c, k) for c, k in _INTRADAY_SIGNALS if c in df.columns]
    if not present:
        return empty

    hits = df.filter(pl.any_horizontal([pl.col(c).fill_null(False) for c, _ in present]))
    if hits.is_empty():
        return empty
    counts = {k: int(hits[c].fill_null(False).sum()) for c, k in present}

    sig_cols = {k: hits[c].fill_null(False).to_list() for c, k in present}
    base_cols = [c for c in _INTRADAY_COLS if c in hits.columns]
    base = hits.select(base_cols).to_dicts()
    rows: list[dict[str, Any]] = []
    for i, r in enumerate(base):
        signals = [k for k, flags in sig_cols.items() if flags[i]]
        rows.append({
            **{c: r.get(c) for c in base_cols},
            "signals": signals,
            "_prio": min((_INTRADAY_PRIORITY[s] for s in signals), default=99),
        })
    rows.sort(key=lambda r: (r["_prio"], -abs(r.get("change_pct") or 0.0)))
    for r in rows:
        r.pop("_prio", None)
    return {"cache_date": cache_date.isoformat() if cache_date else None,
            "counts": counts, "rows": rows[:limit]}
