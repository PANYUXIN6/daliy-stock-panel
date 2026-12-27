"""偏移异动共用正式日度回放；盘中量价信号独立读取。"""
from __future__ import annotations

import logging
import threading
import time
from bisect import bisect_left
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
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
    project_next_day_headroom,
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


@dataclass(frozen=True)
class AbnormalReplayInputs:
    """异动状态机回放所需的标准化输入集合（个股日线、停牌日与基准指数）。"""

    bars_by_sym: dict[str, dict[str, tuple[float | None, float | None]]]
    raw_closes_by_sym: dict[str, dict[str, float | None]]
    halts: dict[str, set[str]]
    replay_halts: dict[str, set[str]]
    indices: dict[str, dict[str, float]]
    has_stock_files: bool


def load_abnormal_replay_inputs(
    data_dir: Path | str,
    as_of: date | str,
    window_days: Sequence[str],
    symbols: Sequence[str],
    *,
    include_raw_close: bool = False,
    stock_files: Sequence[Path] | None = None,
    index_files: Sequence[Path] | None = None,
    raw_files: Sequence[Path] | None = None,
    confirmed_halts: Mapping[str, set[str]] | None = None,
) -> AbnormalReplayInputs:
    """窄列加载异动回放所需的个股日线、复权缺失标记、停牌集合与基准指数收盘。"""
    root = Path(data_dir)
    as_of_date = date.fromisoformat(as_of) if isinstance(as_of, str) else as_of
    days_list = list(window_days)
    cand_list = list(symbols)
    cand_set = set(cand_list)

    resolved_stock = (
        tuple(_paths(root, "kline_daily_enriched", days_list))
        if stock_files is None
        else tuple(stock_files)
    )
    resolved_index = (
        tuple(_paths(root, "kline_index_daily", days_list))
        if index_files is None
        else tuple(index_files)
    )
    resolved_raw = (
        tuple(_paths(root, "kline_daily", days_list))
        if raw_files is None
        else tuple(raw_files)
    )

    select_cols: list[Any] = ["symbol", pl.col("date").cast(pl.String), "close", "turnover_rate"]
    if include_raw_close:
        select_cols.append("raw_close")

    stocks_df = (
        scan_enriched_parquet(resolved_stock)
        .filter(pl.col("symbol").is_in(cand_list) & pl.col("quote_ts").is_null())
        .select(*select_cols)
        .collect()
        if resolved_stock and cand_list
        else pl.DataFrame()
    )
    factors = _factor_events(root, as_of_date, cand_list) if cand_list else None
    invalid_syms = (
        set(factors.filter(pl.col("ex_factor").is_null())["symbol"])
        if factors is not None
        else set()
    )

    halts: dict[str, set[str]] = defaultdict(set)
    if confirmed_halts is not None:
        for sym, hdays in confirmed_halts.items():
            sym_up = str(sym).upper()
            if sym_up in cand_set:
                halts[sym_up].update(hdays)
    else:
        for item in read_suspensions(root, days_list):
            sym_up = str(item["symbol"]).upper()
            if sym_up in cand_set:
                halts[sym_up].add(str(item["date"])[:10])

    if resolved_raw and cand_list:
        formal_raw = (
            scan_daily_parquet(resolved_raw)
            .filter(pl.col("symbol").is_in(cand_list) & pl.col("quote_ts").is_null())
            .select("symbol", pl.col("date").cast(pl.String), _raw_halt().fill_null(False).alias("halted"))
            .collect()
        )
        if not stocks_df.is_empty():
            stocks_df = stocks_df.join(
                formal_raw.filter(~pl.col("halted")), on=["symbol", "date"], how="semi"
            )
        for s, d in formal_raw.filter(pl.col("halted")).select("symbol", "date").iter_rows():
            halts[str(s).upper()].add(str(d)[:10])

    groups = (
        stocks_df.partition_by("symbol", as_dict=True, include_key=False)
        if not stocks_df.is_empty()
        else {}
    )
    indices: dict[str, dict[str, float]] = defaultdict(dict)
    if resolved_index:
        idx_df = (
            scan_daily_parquet(resolved_index)
            .filter(pl.col("symbol").is_in(list(BENCHMARKS.values())) & pl.col("quote_ts").is_null())
            .select("symbol", pl.col("date").cast(pl.String), "close")
            .collect()
        )
        for s, d, c in idx_df.iter_rows():
            if c is not None:
                indices[str(s)][str(d)[:10]] = float(c)

    bars_by_sym: dict[str, dict[str, tuple[float | None, float | None]]] = {}
    raw_closes_by_sym: dict[str, dict[str, float | None]] = {}
    replay_halts: dict[str, set[str]] = {}
    for sym in cand_list:
        group = groups.get((sym,))
        bars: dict[str, tuple[float | None, float | None]] = {}
        raw_closes: dict[str, float | None] = {}
        if group is not None:
            if include_raw_close:
                for d, c, tr, rc in group.iter_rows():
                    bars[d] = (None if sym in invalid_syms else c, tr)
                    rc_val = float(rc) if rc is not None and isfinite(rc) else None
                    c_val = float(c) if c is not None and isfinite(c) else None
                    raw_closes[d] = rc_val or c_val
            else:
                for d, c, tr in group.iter_rows():
                    bars[d] = (None if sym in invalid_syms else c, tr)
        sym_halts = set(halts.get(sym, ()))
        sym_halts.difference_update(bars)
        bars_by_sym[sym] = bars
        replay_halts[sym] = sym_halts
        if include_raw_close:
            raw_closes_by_sym[sym] = raw_closes

    return AbnormalReplayInputs(
        bars_by_sym=bars_by_sym,
        raw_closes_by_sym=raw_closes_by_sym,
        halts=halts,
        replay_halts=replay_halts,
        indices=indices,
        has_stock_files=bool(resolved_stock),
    )


def _daily_states(root, days, securities, stock_files, index_files, raw_files):
    # Securities contain (symbol, ISO listing date or ""). Names and membership are supplied as-of the caller's day.
    symbols = [s for s, _ in securities]
    inputs = load_abnormal_replay_inputs(
        root,
        days[-1],
        days,
        symbols,
        stock_files=stock_files,
        index_files=index_files,
        raw_files=raw_files,
    )
    results = {}
    for symbol, listing in securities:
        benchmark = BENCHMARKS[benchmark_key(symbol)]
        results[symbol] = replay(
            symbol,
            days,
            inputs.bars_by_sym.get(symbol, {}),
            inputs.indices[benchmark],
            inputs.replay_halts.get(symbol, set()),
            listing,
        )
    return results


def _metadata(root):
    path = root / "instruments/instruments.parquet"
    return {r["symbol"]: r for r in pl.read_parquet(path).iter_rows(named=True)} if path.is_file() else {}


ABNORMAL_RISK_LABELS = frozenset({
    "严重异动",
    "一般异动",
    "重点监控期间",
    "严重异动接近",
    "次日涨停触及严重异动",
    "严重异动空间受限",
})


def abnormal_risk_notes(
    move: dict | None,
    board: str | None = None,
    *,
    include_severe: bool = True,
) -> list[str]:
    """根据异动推演结果生成统一风险提示文案（供晚报主线观察、P 池生成与历史视图补数共用）。"""
    if not move:
        return []
    risks: list[str] = []
    status = move.get("status")
    if include_severe and status == "severe_triggered":
        risks.append("严重异动")
    elif status == "ordinary_triggered":
        risks.append("一般异动")
    if include_severe and (move.get("key_monitoring") or {}).get("active"):
        risks.append("重点监控期间")
    windows = move.get("windows") or {}
    if any(0.7 <= (windows.get(k) or {}).get("closeness", 0) < 1 for k in ("10d", "30d", "same_dir_10d")):
        risks.append("严重异动接近")
    headroom = move.get("next_day_headroom") or {}
    if headroom.get("status") == "known":
        half_limit = 0.10 if board == "chinext" else 0.05
        severe_hd = headroom.get("severe_headroom_pct")
        if headroom.get("d1_limit_triggers_severe"):
            risks.append("次日涨停触及严重异动")
        elif (
            isinstance(severe_hd, (int, float))
            and not isinstance(severe_hd, bool)
            and isfinite(severe_hd)
            and severe_hd < half_limit
        ):
            risks.append("严重异动空间受限")
    return risks


def sync_abnormal_risks(
    risks: Sequence[str] | None,
    move: dict | None,
    board: str | None = None,
) -> list[str]:
    """用最新异动结果替换风险列表中的异动提示，保留财务/高砸盘/MA5 等非异动提示。"""
    merged: list[str] = []
    seen: set[str] = set()
    for text in risks or ():
        if text and text not in ABNORMAL_RISK_LABELS and text not in seen:
            seen.add(text)
            merged.append(text)
    for text in abnormal_risk_notes(move, board):
        if text not in seen:
            seen.add(text)
            merged.append(text)
    return merged


def _should_replace_move(old_move: dict | None, new_move: dict) -> bool:
    move = old_move or {}
    # 缺逐日完整性标记的定稿，须有完整回放或原有缺口证据才替换展示值。
    return bool(
        not move
        or new_move.get("history_complete")
        or move.get("history_complete") is False
        or move.get("status") in ("pending_benchmark", "data_gap")
        or move.get("price_gap")
        or move.get("turnover_status") == "data_gap"
    )


def refresh_report_moves(root, day, records, *, consolidation_items: list[dict] | None = None):
    record_targets = []
    for row in records:
        obs = row.get("observation")
        if not obs:
            continue
        discard_stale_abnormal_move(obs)
        move = obs.get("abnormal_move")
        if (not move or not move.get("history_complete")) and benchmark_key(row["symbol"], row.get("name")):
            record_targets.append(row)
    p_targets = []
    for item in consolidation_items or ():
        if not isinstance(item, dict) or not item.get("symbol"):
            continue
        had_move = item.get("abnormal_move") is not None
        discard_stale_abnormal_move(item)
        if had_move and "abnormal_move" not in item:
            item["abnormal_move"] = None
            item["risks"] = sync_abnormal_risks(item.get("risks"), None, item.get("board"))
        move = item.get("abnormal_move")
        if (not move or not move.get("history_complete")) and benchmark_key(item["symbol"], item.get("name")):
            p_targets.append(item)
    if not record_targets and not p_targets:
        return
    try:
        all_days = calendar_status(root).get("days", [])
        days = [d for d in all_days if d <= day]
        if not days or days[-1] != day:
            return
        next_trade_date = next((d for d in all_days if d > day), None)
        meta = _metadata(root)
        unique_syms = sorted({r["symbol"] for r in record_targets} | {it["symbol"] for it in p_targets})
        results = daily_states(
            root,
            days,
            [(sym, str(meta.get(sym, {}).get("listing_date") or "")) for sym in unique_syms],
        )
    except (OSError, ValueError, pl.exceptions.PolarsError) as exc:
        logger.warning("晚报 %s 异动补算输入不可用: %s", day, exc)
        return
    for row in record_targets:
        pair = results.get(row["symbol"])
        if pair and pair[1] and _should_replace_move(row["observation"].get("abnormal_move"), pair[1]):
            row["observation"]["abnormal_move"] = pair[1]
    for item in p_targets:
        sym = item["symbol"]
        pair = results.get(sym)
        if pair and pair[1] and _should_replace_move(item.get("abnormal_move"), pair[1]):
            state, new_move = pair
            refreshed = dict(new_move)
            has_day_qfq = (
                new_move.get("as_of") == day
                and bool(state.bases)
                and positive(state.prev_stock)
            )
            qfq_close = state.prev_stock if has_day_qfq else None
            raw_close = item.get("raw_close") if positive(item.get("raw_close")) else None
            refreshed["next_day_headroom"] = project_next_day_headroom(
                state,
                next_trade_date,
                qfq_close,
                raw_close,
                symbol=sym,
            )
            item["abnormal_move"] = refreshed
            item["risks"] = sync_abnormal_risks(item.get("risks"), refreshed, item.get("board"))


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
