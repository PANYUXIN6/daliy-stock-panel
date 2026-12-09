"""近 N 日监管尺度(偏紧/常规/偏松)与战法模式 T+1 赚钱效应评估。

零未来函数：历史任意交易日 as_of 回看时，仅使用截至 as_of（含）的正式行情、
停复牌证据与本地已存公告快照，不触发任何网络采集。
"""
from __future__ import annotations

import logging
import math
import os
import threading
from collections import OrderedDict, defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from app.indicators.abnormal_rules import (
    BENCHMARKS,
    LOOKBACK,
    benchmark_key,
    classify_abnormal_badges,
    positive_severe_reasons,
    project_headroom,
    replay_recent,
)
from app.parquet import scan_daily_parquet, scan_enriched_parquet
from app.services import stock_announcements
from app.services.evening_report_inputs import _factor_events, _raw_halt
from app.services.postmarket import read_suspensions
from app.services.trading_day import calendar_status
from app.tickflow.sector_review_reader import fingerprint

logger = logging.getLogger(__name__)

WINDOW_DAYS = 10
_SCAN_WARMUP_DAYS = 15
HIGH_BOARD_HALT_MIN_BOARDS = 3
HIGH_BOARD_HALT_MIN_10D_GAIN = 0.45
BIG_LOSS_THRESHOLD = -0.07

_REGULATORY_HALT_KEYWORDS = ("停牌核查", "波动停牌", "异常波动停牌", "严重异常波动")
_MATTER_HALT_KEYWORDS = ("重大资产重组", "发行股份购买资产", "筹划控制权", "吸收合并", "要约收购")

_stance_lock = threading.Lock()
_stance_cache: OrderedDict[tuple, dict[str, Any]] = OrderedDict()

STANCE_LABELS = {"tight": "偏紧", "neutral": "常规", "loose": "偏松"}
SIGNAL_LABELS = {
    "ebbing_confirmed": "退潮确认",
    "ebbing_warning": "退潮预警",
    "space_breakthrough": "空间破局",
    "rule_arbitrage": "规则套利",
    "normal": "常态观察",
}


def _finite(v: Any) -> float | None:
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    return None


def _inspect_halt_announcement(data_dir: Path | None, symbol: str, halt_day: str, as_of: str) -> dict[str, Any]:
    """只读检查本地巨潮公告快照，区分停牌核查与重大事项停牌（零网络请求、零未来函数）。"""
    if data_dir is None:
        return {"tag": None, "title": None, "is_matter_halt": False}
    try:
        snap = stock_announcements.read_snapshot(data_dir, symbol)
    except Exception:  # noqa: BLE001
        return {"tag": None, "title": None, "is_matter_halt": False}
    items = snap.get("items") or []
    if not items:
        return {"tag": None, "title": None, "is_matter_halt": False}
    try:
        halt_dt = date.fromisoformat(halt_day)
        as_of_dt = date.fromisoformat(as_of)
    except ValueError:
        return {"tag": None, "title": None, "is_matter_halt": False}
    start_dt = halt_dt - timedelta(days=4)
    end_dt = min(as_of_dt, halt_dt + timedelta(days=3))

    matched_matter: str | None = None
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "")
        pub_raw = str(item.get("published_at") or item.get("date") or "")[:10]
        if len(pub_raw) == 10:
            try:
                pub_dt = date.fromisoformat(pub_raw)
                if not (start_dt <= pub_dt <= end_dt):
                    continue
            except ValueError:
                pass
        if any(kw in title for kw in _REGULATORY_HALT_KEYWORDS):
            return {"tag": "停牌核查", "title": title, "is_matter_halt": False}
        if matched_matter is None and any(kw in title for kw in _MATTER_HALT_KEYWORDS):
            matched_matter = title
    if matched_matter is not None:
        return {"tag": "重组/事项停牌", "title": matched_matter, "is_matter_halt": True}
    return {"tag": None, "title": None, "is_matter_halt": False}


def _summarize_cohort(samples: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [s for s in samples if s.get("close_pct") is not None and not s.get("halted")]
    open_vals = [s["open_pct"] for s in valid if s.get("open_pct") is not None]
    close_vals = [s["close_pct"] for s in valid]
    big_losses = [s for s in valid if s["close_pct"] <= BIG_LOSS_THRESHOLD or s.get("is_limit_down")]
    limit_downs = [s for s in valid if s.get("is_limit_down")]
    promos = [s for s in valid if s.get("is_limit_up")]
    return {
        "pool_count": len(samples),
        "valid_count": len(valid),
        "avg_open_pct": round(sum(open_vals) / len(open_vals), 6) if open_vals else None,
        "avg_close_pct": round(sum(close_vals) / len(close_vals), 6) if close_vals else None,
        "big_loss_rate": round(len(big_losses) / len(valid), 6) if valid else None,
        "limit_down_count": len(limit_downs),
        "promo_count": len(promos),
        "samples": samples,
    }


def evaluate_regulatory_stance(
    *,
    as_of: str,
    window_days: list[str],
    halt_checks: list[dict[str, Any]],
    severe_events: list[dict[str, Any]],
    pattern_samples: dict[str, list[dict[str, Any]]],
    recent_5d_dodge_limit_downs: list[dict[str, Any]],
    max_boards_today: int,
    peak_boards_3d: int,
) -> dict[str, Any]:
    """根据三组客观证据确定性输出监管尺度(tight/neutral/loose)与情绪信号。"""
    reg_halts = [h for h in halt_checks if not h.get("is_matter_halt")]
    untriggered_halts = [h for h in reg_halts if h.get("kind") == "untriggered_halt"]
    immediate_halts = [h for h in reg_halts if h.get("kind") == "immediate_severe_halt"]

    with_t1 = [e for e in severe_events if e.get("t1_date") is not None]
    not_halted_t1 = [e for e in with_t1 if not e.get("t1_halted")]
    halted_t1 = [e for e in with_t1 if e.get("t1_halted")]
    t1_closes = [e["t1_close_pct"] for e in not_halted_t1 if e.get("t1_close_pct") is not None]
    t1_promos = [e for e in not_halted_t1 if e.get("t1_limit_up")]
    t1_positives = [
        e for e in not_halted_t1
        if e.get("t1_limit_up") or (e.get("t1_close_pct") is not None and e["t1_close_pct"] > 0)
    ]
    t1_limit_downs = [e for e in not_halted_t1 if e.get("t1_limit_down")]

    severe_tolerance = {
        "total_events": len(severe_events),
        "with_t1_count": len(with_t1),
        "not_halted_count": len(not_halted_t1),
        "halted_count": len(halted_t1),
        "t1_avg_close_pct": round(sum(t1_closes) / len(t1_closes), 6) if t1_closes else None,
        "t1_promo_count": len(t1_promos),
        "t1_positive_count": len(t1_positives),
        "t1_limit_down_count": len(t1_limit_downs),
        "samples": severe_events,
    }

    pattern_premiums = {
        "high_board_relay": _summarize_cohort(pattern_samples.get("high_board_relay", [])),
        "dodge_abnormal": _summarize_cohort(pattern_samples.get("dodge_abnormal", [])),
        "breakthrough": _summarize_cohort(pattern_samples.get("breakthrough", [])),
    }

    # 1. 监管尺度判定（严 → 松优先级；小样本不强行贴标签）
    insufficient_sample = (
        len(reg_halts) == 0
        and len(severe_events) == 0
        and len(recent_5d_dodge_limit_downs) == 0
    )
    stance_reasons: list[str] = []
    if insufficient_sample:
        stance = "neutral"
        stance_reasons.append("近期无高标触线样本（常态观察）")
    elif untriggered_halts or immediate_halts or len(recent_5d_dodge_limit_downs) >= 2:
        stance = "tight"
        for h in untriggered_halts[:3]:
            dev = h.get("pre_halt_10d_dev")
            dev_txt = f"10d偏离{dev * 100:.1f}%" if dev is not None else f"{h.get('pre_halt_boards') or 0}板"
            stance_reasons.append(f"{h['halt_date'][5:]} {h['name'] or h['symbol']} 未触严异({dev_txt})停牌")
        for h in immediate_halts[:2]:
            stance_reasons.append(f"{h['halt_date'][5:]} {h['name'] or h['symbol']} 触严异次日停牌")
        if len(recent_5d_dodge_limit_downs) >= 2:
            names = "/".join((x.get("name") or x["symbol"]) for x in recent_5d_dodge_limit_downs[:3])
            stance_reasons.append(f"近5日绕异动高标次日跌停 {len(recent_5d_dodge_limit_downs)} 例（{names}）")
    elif len(t1_positives) >= 2:
        stance = "loose"
        names = "/".join((x.get("name") or x["symbol"]) for x in t1_positives[:3])
        stance_reasons.append(f"触发严异不停牌且 T+1 收涨/晋级 {len(t1_positives)} 例（{names}）")
    else:
        stance = "neutral"
        if with_t1:
            avg_txt = (
                f"{severe_tolerance['t1_avg_close_pct'] * 100:+.1f}%"
                if severe_tolerance["t1_avg_close_pct"] is not None
                else "—"
            )
            stance_reasons.append(f"按章博弈：近{len(window_days)}日触严异 {len(severe_events)} 例（T+1均值 {avg_txt}），未触线标的正常交易")
        else:
            stance_reasons.append("按章博弈：近窗口无超额特停")

    # 2. 情绪信号判定
    relay = pattern_premiums["high_board_relay"]
    dodge = pattern_premiums["dodge_abnormal"]
    brk = pattern_premiums["breakthrough"]

    relay_avg = relay["avg_close_pct"]
    dodge_avg = dodge["avg_close_pct"]
    combined_ld = relay["limit_down_count"] + dodge["limit_down_count"]

    signal_code = "normal"
    signal_summary = "近期情绪处于常态轮动观察期"
    if (
        peak_boards_3d >= 4
        and (peak_boards_3d - max_boards_today) >= 2
        and (
            relay["limit_down_count"] >= 2
            or (relay["big_loss_rate"] is not None and relay["big_loss_rate"] >= 0.40 and relay["valid_count"] >= 2)
        )
    ):
        signal_code = "ebbing_confirmed"
        signal_summary = f"最高板由近3日峰值 {peak_boards_3d} 板回落至 {max_boards_today} 板，高标接力批量亏钱，流动性枯竭·退潮确认"
    elif (
        stance == "tight"
        and combined_ld >= 1
        and ((dodge_avg is not None and dodge_avg < 0) or (relay_avg is not None and relay_avg < 0))
    ):
        signal_code = "ebbing_warning"
        signal_summary = "监管偏紧叠加高标/绕异动池溢价转负并现跌停，模仿效应证伪·畏高收拢"
    elif brk["promo_count"] >= 1 or any(e.get("t1_date") == as_of and e.get("t1_limit_up") for e in severe_events):
        signal_code = "space_breakthrough"
        signal_summary = "破局硬顶池次日继续连板晋级，资金无惧异动打开高度空间"
    elif dodge["valid_count"] >= 1 and dodge_avg is not None and dodge_avg > 0.02:
        signal_code = "rule_arbitrage"
        signal_summary = f"绕异动池 T+1 均值 {dodge_avg * 100:+.1f}%，资金积极模仿控幅规则套利"
    elif insufficient_sample:
        signal_code = "normal"
        signal_summary = "近期无高标触线样本（常态观察）"

    return {
        "as_of": as_of,
        "window_days": len(window_days),
        "window_start": window_days[0] if window_days else None,
        "window_end": window_days[-1] if window_days else None,
        "stance": stance,
        "stance_label": STANCE_LABELS[stance],
        "insufficient_sample": insufficient_sample,
        "stance_summary": "；".join(stance_reasons),
        "stance_reasons": stance_reasons,
        "emotion_signal": {
            "code": signal_code,
            "label": SIGNAL_LABELS[signal_code],
            "summary": signal_summary,
            "max_boards_today": max_boards_today,
            "peak_boards_3d": peak_boards_3d,
        },
        "halt_checks": halt_checks,
        "severe_tolerance": severe_tolerance,
        "pattern_premiums": pattern_premiums,
        "recent_5d_dodge_limit_downs": recent_5d_dodge_limit_downs,
    }


def _dated_paths(root: Path, table: str, days: list[str]) -> list[Path]:
    return [p for d in days for p in sorted((root / table / f"date={d}").glob("*.parquet"))]


def _resolve_calendar(root: Path, as_of_s: str) -> list[str]:
    cal = [d for d in calendar_status(root).get("days", []) if d <= as_of_s]
    if cal and cal[-1] == as_of_s:
        return cal
    enriched_root = root / "kline_daily_enriched"
    if not enriched_root.is_dir():
        return cal
    part_days = sorted(
        entry.name[5:]
        for entry in enriched_root.iterdir()
        if entry.is_dir() and entry.name.startswith("date=") and entry.name[5:] <= as_of_s
    )
    return sorted(set(cal) | set(part_days))


def _load_meta(root: Path) -> dict[str, dict[str, Any]]:
    path = root / "instruments" / "instruments.parquet"
    if not path.is_file():
        return {}
    try:
        return {str(r["symbol"]).upper(): r for r in pl.read_parquet(path).iter_rows(named=True) if r.get("symbol")}
    except (OSError, pl.exceptions.PolarsError):
        return {}


def _is_pure_symbol(sym: str, name: str | None, info: dict[str, Any]) -> bool:
    if info.get("is_st") is True:
        return False
    if info.get("type", "stock") not in (None, "stock"):
        return False
    if info.get("security_type") not in (None, "a_share"):
        return False
    return benchmark_key(sym, name or info.get("name")) is not None


def _scan_window_bars(
    root: Path,
    scan_days: list[str],
    meta: dict[str, dict[str, Any]],
    live_as_of_frame: pl.DataFrame | None = None,
    as_of_s: str | None = None,
    history_days: list[str] | None = None,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, int], dict[str, int], dict[str, str]]:
    """窄扫近 W+1 日 enriched 分区（含前序预热日向量化补算涨跌幅与 10 日动量）。"""
    load_days = history_days if history_days is not None else scan_days
    scan_days_set = set(scan_days)
    files = _dated_paths(root, "kline_daily_enriched", load_days)
    day_bars: dict[tuple[str, str], dict[str, Any]] = {}
    sym_names: dict[str, str] = {}
    prior_closes: dict[str, tuple[float | None, float | None]] = {}

    if files:
        lf = scan_enriched_parquet(files)
        disk_df = lf.select(
            pl.col("symbol").cast(pl.String).str.to_uppercase().alias("symbol"),
            pl.col("date").cast(pl.String).str.slice(0, 10).alias("date"),
            "open", "high", "low", "close", "raw_close", "raw_high", "raw_low",
            "turnover_rate", "volume", "consecutive_limit_ups", "consecutive_limit_downs",
            "quote_ts",
        ).collect()
        if not disk_df.is_empty():
            disk_df = (
                disk_df.with_columns(pl.col("quote_ts").is_null().alias("_is_formal"))
                .sort(
                    ["symbol", "date", "_is_formal", "quote_ts"],
                    descending=[False, False, True, True],
                    nulls_last=True,
                )
                .unique(subset=["symbol", "date"], keep="first")
                .drop("_is_formal")
                .sort(["symbol", "date"])
            )
            if live_as_of_frame is not None and not live_as_of_frame.is_empty() and as_of_s:
                prior_df = (
                    disk_df.filter((pl.col("date") < as_of_s) & (pl.col("close") > 0))
                    .group_by("symbol")
                    .agg(
                        pl.col("close").last().alias("_c1"),
                        pl.col("close").shift(9).last().alias("_c10"),
                    )
                )
                for sym, c1, c10 in prior_df.iter_rows():
                    prior_closes[str(sym)] = (_finite(c1), _finite(c10))

            prev_c1 = pl.col("close").shift(1).over("symbol")
            prev_c10 = pl.col("close").shift(10).over("symbol")
            disk_window = (
                disk_df.with_columns(
                    pl.when(prev_c1 > 0)
                    .then(pl.col("close") / prev_c1 - 1.0)
                    .otherwise(None)
                    .alias("change_pct"),
                    pl.when(prev_c10 > 0)
                    .then(pl.col("close") / prev_c10 - 1.0)
                    .otherwise(None)
                    .alias("momentum_10d"),
                    (pl.col("consecutive_limit_ups").fill_null(0) >= 1).alias("signal_limit_up"),
                    (pl.col("consecutive_limit_downs").fill_null(0) >= 1).alias("signal_limit_down"),
                )
                .filter(pl.col("date").is_in(scan_days))
            )
            _ingest_window_frame(disk_window, meta, day_bars, sym_names, scan_days_set)

    # 若盘中实时快照覆盖 as_of 且分区内尚无正式行，叠加内存快照用于当日 T+1 溢价评估
    if live_as_of_frame is not None and not live_as_of_frame.is_empty() and as_of_s:
        live_cols = (
            "symbol", "date", "name", "open", "high", "low", "close",
            "raw_close", "raw_high", "raw_low", "change_pct", "turnover_rate",
            "volume", "momentum_10d", "signal_limit_up", "signal_limit_down",
            "consecutive_limit_ups", "consecutive_limit_downs", "quote_ts",
        )
        lcols = [c for c in live_cols if c in live_as_of_frame.columns]
        if {"symbol", "close"}.issubset(lcols):
            ldf = live_as_of_frame.select(lcols)
            if "date" not in ldf.columns:
                ldf = ldf.with_columns(pl.lit(as_of_s).alias("date"))
            else:
                ldf = ldf.with_columns(pl.col("date").cast(pl.String).str.slice(0, 10))
            _ingest_window_frame(ldf, meta, day_bars, sym_names, scan_days_set, prior_closes=prior_closes)

    day_counts: dict[str, int] = defaultdict(int)
    day_max_boards: dict[str, int] = defaultdict(int)
    for (_, d_str), bar in day_bars.items():
        day_counts[d_str] += 1
        if bar["signal_limit_up"] and bar["boards"] > day_max_boards[d_str]:
            day_max_boards[d_str] = bar["boards"]
    return day_bars, dict(day_counts), dict(day_max_boards), sym_names


def _ingest_window_frame(
    frame: pl.DataFrame,
    meta: dict[str, dict[str, Any]],
    day_bars: dict[tuple[str, str], dict[str, Any]],
    sym_names: dict[str, str],
    scan_days_set: set[str],
    *,
    prior_closes: dict[str, tuple[float | None, float | None]] | None = None,
) -> None:
    for row in frame.iter_rows(named=True):
        sym = str(row["symbol"]).upper()
        d_str = str(row["date"])[:10]
        if d_str not in scan_days_set:
            continue
        info = meta.get(sym, {})
        name = row.get("name") or info.get("name")
        if not _is_pure_symbol(sym, name, info):
            continue
        if name:
            sym_names[sym] = str(name)
        existing = day_bars.get((sym, d_str))
        is_formal = row.get("quote_ts") is None
        if existing is not None and existing["formal"]:
            if existing["name"] is None and name:
                existing["name"] = str(name)
            continue
        boards = int(row.get("consecutive_limit_ups") or 0)
        lu_raw = row.get("signal_limit_up")
        is_lu = bool(lu_raw) if lu_raw is not None else (boards >= 1)
        if is_lu and boards < 1:
            boards = 1
        ld_raw = row.get("signal_limit_down")
        is_ld = bool(ld_raw) if ld_raw is not None else (int(row.get("consecutive_limit_downs") or 0) >= 1)
        close_val = _finite(row.get("close"))
        chg = _finite(row.get("change_pct"))
        mom10 = _finite(row.get("momentum_10d"))
        if prior_closes is not None and close_val is not None:
            c1, c10 = prior_closes.get(sym, (None, None))
            if chg is None and c1 and c1 > 0:
                chg = close_val / c1 - 1.0
            if mom10 is None and c10 and c10 > 0:
                mom10 = close_val / c10 - 1.0
        day_bars[(sym, d_str)] = {
            "symbol": sym,
            "date": d_str,
            "name": str(name) if name else None,
            "open": _finite(row.get("open")),
            "high": _finite(row.get("high")),
            "low": _finite(row.get("low")),
            "close": close_val,
            "raw_close": _finite(row.get("raw_close")) or close_val,
            "raw_high": _finite(row.get("raw_high")) or _finite(row.get("high")),
            "change_pct": chg,
            "turnover_rate": _finite(row.get("turnover_rate")),
            "volume": _finite(row.get("volume")),
            "momentum_10d": mom10,
            "signal_limit_up": is_lu,
            "signal_limit_down": is_ld,
            "boards": boards,
            "formal": is_formal,
        }


def _select_replay_candidates(
    day_bars: dict[tuple[str, str], dict[str, Any]],
    suspensions: dict[str, set[str]],
    meta: dict[str, dict[str, Any]],
) -> set[str]:
    """筛选窗口内可能触发异动、高标停牌或参与战法池的候选标的。"""
    candidates: set[str] = set()
    by_sym_closes: dict[str, list[float]] = defaultdict(list)
    for (sym, _), bar in day_bars.items():
        if (
            bar["signal_limit_up"]
            or bar["boards"] >= 2
            or (bar["change_pct"] is not None and bar["change_pct"] >= 0.05)
            or (bar["momentum_10d"] is not None and bar["momentum_10d"] >= 0.30)
        ):
            candidates.add(sym)
        if bar["close"] and bar["close"] > 0:
            by_sym_closes[sym].append(bar["close"])
    for sym, closes in by_sym_closes.items():
        if sym not in candidates and len(closes) >= 2:
            lo, hi = min(closes), max(closes)
            if lo > 0 and (hi / lo - 1.0) >= 0.25:
                candidates.add(sym)
    for sym in suspensions:
        info = meta.get(sym, {})
        if _is_pure_symbol(sym, info.get("name"), info):
            candidates.add(sym)
    return candidates


def _build_regulatory_stance(
    root: Path,
    as_of: date,
    *,
    window: int = WINDOW_DAYS,
    live_as_of_frame: pl.DataFrame | None = None,
) -> dict[str, Any]:
    as_of_s = as_of.isoformat()
    calendar = _resolve_calendar(root, as_of_s)
    if not calendar:
        return evaluate_regulatory_stance(
            as_of=as_of_s, window_days=[], halt_checks=[], severe_events=[],
            pattern_samples={}, recent_5d_dodge_limit_downs=[],
            max_boards_today=0, peak_boards_3d=0,
        )

    replay_days = calendar[-(LOOKBACK + 1):]
    window_days = calendar[-window:]
    scan_days = calendar[-(window + 1):]
    history_days = calendar[-(len(scan_days) + _SCAN_WARMUP_DAYS):]
    window_set = set(window_days)
    meta = _load_meta(root)

    # 停复牌证据
    confirmed_halts: dict[str, set[str]] = defaultdict(set)
    for item in read_suspensions(root, replay_days):
        confirmed_halts[str(item["symbol"]).upper()].add(str(item["date"])[:10])

    day_bars, day_counts, day_max_boards, sym_names = _scan_window_bars(
        root,
        scan_days,
        meta,
        live_as_of_frame=live_as_of_frame,
        as_of_s=as_of_s,
        history_days=history_days,
    )
    candidates = _select_replay_candidates(day_bars, confirmed_halts, meta)
    if not candidates:
        peak_3d = max((day_max_boards.get(d, 0) for d in window_days[-4:]), default=0)
        return evaluate_regulatory_stance(
            as_of=as_of_s, window_days=window_days, halt_checks=[], severe_events=[],
            pattern_samples={}, recent_5d_dodge_limit_downs=[],
            max_boards_today=day_max_boards.get(as_of_s, 0), peak_boards_3d=peak_3d,
        )

    # 仅为候选标的回放 LOOKBACK+1 日状态机（窄列读取）
    cand_list = sorted(candidates)
    stock_files = _dated_paths(root, "kline_daily_enriched", replay_days)
    index_files = _dated_paths(root, "kline_index_daily", replay_days)
    raw_files = _dated_paths(root, "kline_daily", replay_days)

    stocks_df = (
        scan_enriched_parquet(stock_files)
        .filter(pl.col("symbol").is_in(cand_list) & pl.col("quote_ts").is_null())
        .select("symbol", pl.col("date").cast(pl.String), "close", "turnover_rate")
        .collect()
        if stock_files
        else pl.DataFrame()
    )
    factors = _factor_events(root, as_of, cand_list)
    invalid_syms = set(factors.filter(pl.col("ex_factor").is_null())["symbol"]) if factors is not None else set()

    halts: dict[str, set[str]] = defaultdict(set)
    for sym, hdays in confirmed_halts.items():
        if sym in candidates:
            halts[sym].update(hdays)
    if raw_files:
        formal_raw = (
            scan_daily_parquet(raw_files)
            .filter(pl.col("symbol").is_in(cand_list) & pl.col("quote_ts").is_null())
            .select("symbol", pl.col("date").cast(pl.String), _raw_halt().fill_null(False).alias("halted"))
            .collect()
        )
        if not stocks_df.is_empty():
            stocks_df = stocks_df.join(formal_raw.filter(~pl.col("halted")), on=["symbol", "date"], how="semi")
        for s, d in formal_raw.filter(pl.col("halted")).select("symbol", "date").iter_rows():
            halts[str(s).upper()].add(str(d)[:10])

    groups = stocks_df.partition_by("symbol", as_dict=True, include_key=False) if not stocks_df.is_empty() else {}
    indices: dict[str, dict[str, float]] = defaultdict(dict)
    if index_files:
        idx_df = (
            scan_daily_parquet(index_files)
            .filter(pl.col("symbol").is_in(list(BENCHMARKS.values())) & pl.col("quote_ts").is_null())
            .select("symbol", pl.col("date").cast(pl.String), "close")
            .collect()
        )
        for s, d, c in idx_df.iter_rows():
            indices[str(s)][str(d)[:10]] = float(c)

    # 逐候选股提取近 W+1 日状态轨迹
    traces_by_sym: dict[str, dict[str, tuple[Any, Any, dict]]] = {}
    for sym in cand_list:
        group = groups.get((sym,))
        bars = (
            {d: (None if sym in invalid_syms else c, tr) for d, c, tr in group.iter_rows()}
            if group is not None
            else {}
        )
        sym_halts = set(halts.get(sym, ()))
        sym_halts.difference_update(bars)
        bkey = benchmark_key(sym, sym_names.get(sym) or meta.get(sym, {}).get("name"))
        if not bkey:
            continue
        bench = BENCHMARKS[bkey]
        listing = str(meta.get(sym, {}).get("listing_date") or "")
        _, _, traces = replay_recent(
            sym, replay_days, bars, indices[bench], sym_halts, listing, trace_days=len(scan_days)
        )
        traces_by_sym[sym] = {d: (prev_st, cur_st, res) for d, prev_st, cur_st, res in traces}

    return _extract_and_evaluate(
        root=root,
        as_of_s=as_of_s,
        scan_days=scan_days,
        window_days=window_days,
        window_set=window_set,
        day_bars=day_bars,
        day_counts=day_counts,
        day_max_boards=day_max_boards,
        sym_names=sym_names,
        meta=meta,
        halts=halts,
        indices=indices,
        traces_by_sym=traces_by_sym,
    )


def _bar_open_pct(cur_bar: dict[str, Any] | None, prev_bar: dict[str, Any] | None) -> float | None:
    if not cur_bar or not prev_bar:
        return None
    op, prev_c = cur_bar.get("open"), prev_bar.get("close")
    if op and prev_c and prev_c > 0:
        return round(op / prev_c - 1.0, 6)
    return None


def _extract_and_evaluate(
    *,
    root: Path,
    as_of_s: str,
    scan_days: list[str],
    window_days: list[str],
    window_set: set[str],
    day_bars: dict[tuple[str, str], dict[str, Any]],
    day_counts: dict[str, int],
    day_max_boards: dict[str, int],
    sym_names: dict[str, str],
    meta: dict[str, dict[str, Any]],
    halts: dict[str, set[str]],
    indices: dict[str, dict[str, float]],
    traces_by_sym: dict[str, dict[str, tuple[Any, Any, dict]]],
) -> dict[str, Any]:
    halt_checks: list[dict[str, Any]] = []
    severe_events: list[dict[str, Any]] = []
    pattern_samples: dict[str, list[dict[str, Any]]] = {
        "high_board_relay": [],
        "dodge_abnormal": [],
        "breakthrough": [],
    }
    recent_5d_dodge_limit_downs: list[dict[str, Any]] = []
    recent_5d_set = set(window_days[-5:])
    seen_halts: set[tuple[str, str]] = set()

    def _is_halted_on(sym: str, d_str: str) -> bool:
        if d_str in halts.get(sym, ()):
            return True
        if (sym, d_str) not in day_bars and day_counts.get(d_str, 0) >= 50:
            return True
        bar = day_bars.get((sym, d_str))
        return bool(bar and bar.get("volume") == 0 and bar.get("change_pct") == 0)

    def _badges_for_day(sym: str, d_str: str, prev_d: str | None) -> tuple[list[dict], dict | None]:
        trace = traces_by_sym.get(sym, {}).get(d_str)
        if not trace:
            return [], None
        prev_st, _cur_st, res = trace
        bar = day_bars.get((sym, d_str))
        prev_bar = day_bars.get((sym, prev_d)) if prev_d else None
        idx_val = indices.get(prev_st.benchmark, {}).get(d_str)
        qfq_base = prev_st.prev_stock
        raw_base = (prev_bar.get("raw_close") if prev_bar else None) or qfq_base
        today_hr = project_headroom(
            prev_st, d_str, qfq_base, raw_base, symbol=sym, est_index=idx_val, mode="today"
        )
        high_pct = None
        if bar and bar.get("high") and qfq_base and qfq_base > 0:
            high_pct = bar["high"] / qfq_base - 1.0
        badges = classify_abnormal_badges(
            res,
            today_headroom=today_hr,
            is_limit_up=bool(bar and bar.get("signal_limit_up")),
            close_pct=bar.get("change_pct") if bar else None,
            high_pct=high_pct,
        )
        return badges, res

    for sym, sym_traces in traces_by_sym.items():
        name = sym_names.get(sym) or meta.get(sym, {}).get("name")
        for idx in range(1, len(scan_days)):
            prev_d = scan_days[idx - 1]
            cur_d = scan_days[idx]
            if cur_d not in window_set:
                continue
            prev_bar = day_bars.get((sym, prev_d))
            cur_bar = day_bars.get((sym, cur_d))
            prev_trace = sym_traces.get(prev_d)
            cur_trace = sym_traces.get(cur_d)

            # 1) 高标停牌核查检测
            if prev_bar and _is_halted_on(sym, cur_d) and not _is_halted_on(sym, prev_d):
                prev_res = prev_trace[2] if prev_trace else None
                w10 = (prev_res.get("windows") or {}).get("10d") if prev_res else None
                gain_10d = prev_bar.get("momentum_10d")
                dev_10d = w10.get("value") if w10 else None
                is_high_board = (
                    prev_bar["boards"] >= HIGH_BOARD_HALT_MIN_BOARDS
                    or (gain_10d is not None and gain_10d >= HIGH_BOARD_HALT_MIN_10D_GAIN)
                    or (dev_10d is not None and dev_10d >= HIGH_BOARD_HALT_MIN_10D_GAIN)
                )
                if is_high_board and (sym, cur_d) not in seen_halts:
                    seen_halts.add((sym, cur_d))
                    prev_triggered_severe = bool(prev_res and positive_severe_reasons(prev_res))
                    ann = _inspect_halt_announcement(root, sym, cur_d, as_of_s)
                    still_halted = all(
                        _is_halted_on(sym, later_d) for later_d in scan_days[idx:]
                    )
                    halt_checks.append({
                        "symbol": sym,
                        "name": name,
                        "halt_date": cur_d,
                        "pre_halt_date": prev_d,
                        "kind": "immediate_severe_halt" if prev_triggered_severe else "untriggered_halt",
                        "pre_halt_boards": prev_bar["boards"],
                        "pre_halt_10d_dev": round(dev_10d, 6) if dev_10d is not None else None,
                        "pre_halt_closeness": round(prev_res["max_closeness"], 4) if prev_res else None,
                        "announcement_tag": ann["tag"],
                        "announcement_title": ann["title"],
                        "is_matter_halt": ann["is_matter_halt"],
                        "is_active_halt": still_halted,
                    })

            # 2) 严重异动触发及 T+1 容忍度统计
            if cur_trace:
                cur_res = cur_trace[2]
                pos_severe_reasons = positive_severe_reasons(cur_res)
                if pos_severe_reasons:
                    t1_d = scan_days[idx + 1] if idx + 1 < len(scan_days) else None
                    t1_bar = day_bars.get((sym, t1_d)) if t1_d else None
                    t1_halted = _is_halted_on(sym, t1_d) if t1_d else False
                    severe_events.append({
                        "symbol": sym,
                        "name": name,
                        "trigger_date": cur_d,
                        "reasons": pos_severe_reasons,
                        "trigger_boards": cur_bar["boards"] if cur_bar else 0,
                        "t1_date": t1_d,
                        "t1_halted": t1_halted,
                        "t1_open_pct": _bar_open_pct(t1_bar, cur_bar) if not t1_halted else None,
                        "t1_close_pct": t1_bar.get("change_pct") if t1_bar and not t1_halted else None,
                        "t1_limit_up": bool(t1_bar and t1_bar.get("signal_limit_up") and not t1_halted),
                        "t1_limit_down": bool(t1_bar and t1_bar.get("signal_limit_down") and not t1_halted),
                    })

            # 3) 昨日(prev_d)战法模式 → 今日(cur_d) T+1 赚钱效应
            if prev_bar and (cur_d == as_of_s or cur_d in recent_5d_set):
                prev_prev_d = scan_days[idx - 2] if idx >= 2 else None
                prev_badges, _ = _badges_for_day(sym, prev_d, prev_prev_d)
                badge_codes = {b["code"] for b in prev_badges}
                is_dodge = bool(badge_codes & {"dodge_severe", "dodge_same_dir", "dodge_ordinary"})
                is_brk = "breakthrough" in badge_codes
                is_relay = bool(prev_bar["signal_limit_up"] and prev_bar["boards"] >= 3)
                cur_halted = _is_halted_on(sym, cur_d)
                sample = {
                    "symbol": sym,
                    "name": name,
                    "prev_date": prev_d,
                    "date": cur_d,
                    "prev_boards": prev_bar["boards"],
                    "halted": cur_halted,
                    "open_pct": _bar_open_pct(cur_bar, prev_bar) if not cur_halted else None,
                    "close_pct": cur_bar.get("change_pct") if cur_bar and not cur_halted else None,
                    "is_limit_up": bool(cur_bar and cur_bar.get("signal_limit_up") and not cur_halted),
                    "is_limit_down": bool(cur_bar and cur_bar.get("signal_limit_down") and not cur_halted),
                }
                if cur_d == as_of_s:
                    if is_relay:
                        pattern_samples["high_board_relay"].append(sample)
                    if is_dodge:
                        pattern_samples["dodge_abnormal"].append(sample)
                    if is_brk:
                        pattern_samples["breakthrough"].append(sample)
                if cur_d in recent_5d_set and is_dodge and sample["is_limit_down"]:
                    recent_5d_dodge_limit_downs.append(sample)

    halt_checks.sort(key=lambda h: (h["halt_date"], h["symbol"]), reverse=True)
    severe_events.sort(key=lambda e: (e["trigger_date"], e["symbol"]), reverse=True)
    recent_5d_dodge_limit_downs.sort(key=lambda x: (x["date"], x["symbol"]), reverse=True)
    for key in pattern_samples:
        pattern_samples[key].sort(key=lambda x: (-(x.get("prev_boards") or 0), x["symbol"]))

    peak_3d = max((day_max_boards.get(d, 0) for d in window_days[-4:]), default=0)
    return evaluate_regulatory_stance(
        as_of=as_of_s,
        window_days=window_days,
        halt_checks=halt_checks,
        severe_events=severe_events,
        pattern_samples=pattern_samples,
        recent_5d_dodge_limit_downs=recent_5d_dodge_limit_downs,
        max_boards_today=day_max_boards.get(as_of_s, 0),
        peak_boards_3d=peak_3d,
    )


def _dir_mtime(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _announcements_signature(ann_dir: Path) -> tuple:
    """用 scandir 轻量生成公告目录指纹，避免 Path.glob + 排序 + 重复路径拼接开销。"""
    dir_mt = _dir_mtime(ann_dir)
    if not dir_mt:
        return (0, 0, 0, 0)
    count = 0
    max_mtime = 0
    total_size = 0
    try:
        with os.scandir(ann_dir) as it:
            for entry in it:
                if entry.name.endswith(".json"):
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    count += 1
                    total_size += st.st_size
                    if st.st_mtime_ns > max_mtime:
                        max_mtime = st.st_mtime_ns
    except OSError:
        return (dir_mt, 0, 0, 0)
    return (dir_mt, count, max_mtime, total_size)


def get_regulatory_stance(
    repo: Any,
    as_of: date | None = None,
    *,
    window: int = WINDOW_DAYS,
) -> dict[str, Any]:
    """带指纹缓存读取指定交易日的监管尺度与战法模式赚钱效应。"""
    from app.services.screener import ScreenerService

    svc = ScreenerService(repo)
    target = as_of or svc.latest_date()
    if target is None:
        return evaluate_regulatory_stance(
            as_of="", window_days=[], halt_checks=[], severe_events=[],
            pattern_samples={}, recent_5d_dodge_limit_downs=[],
            max_boards_today=0, peak_boards_3d=0,
        )

    root = Path(repo.store.data_dir)
    target_s = target.isoformat()
    calendar = _resolve_calendar(root, target_s)
    recent_days = calendar[-3:]
    live_frame: pl.DataFrame | None = None
    live_sig: Any = None
    try:
        latest_df, latest_day = repo.get_enriched_latest()
        if latest_day == target and not latest_df.is_empty():
            live_frame = latest_df
            if "quote_ts" in latest_df.columns:
                live_sig = latest_df["quote_ts"].max()
    except Exception:  # noqa: BLE001
        live_frame = None

    ann_dir = root / "announcements" / "stocks"
    dir_mtimes = (
        _dir_mtime(root / "kline_daily_enriched"),
        _dir_mtime(root / "kline_index_daily"),
        _dir_mtime(root / "kline_daily"),
        _dir_mtime(root / "trading_status"),
    )
    stamps = [
        *_dated_paths(root, "kline_daily_enriched", recent_days),
        *_dated_paths(root, "kline_index_daily", recent_days),
        *_dated_paths(root, "kline_daily", recent_days),
        root / "adj_factor" / "all.parquet",
        root / "instruments" / "instruments.parquet",
        root / "calendar" / "trading_days.json",
        *(root / "trading_status" / f"{d}.json" for d in recent_days),
    ]
    cache_key = (
        str(root),
        target_s,
        window,
        live_sig,
        dir_mtimes,
        _announcements_signature(ann_dir),
        fingerprint(stamps, root),
    )
    with _stance_lock:
        cached = _stance_cache.get(cache_key)
        if cached is not None:
            _stance_cache.move_to_end(cache_key)
            return cached

    result = _build_regulatory_stance(root, target, window=window, live_as_of_frame=live_frame)
    with _stance_lock:
        _stance_cache[cache_key] = result
        if len(_stance_cache) > 16:
            _stance_cache.popitem(last=False)
    return result
