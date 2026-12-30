"""四步白盒复盘的客观数据切片只读装配器。

按 4 个环节（index_style / abnormal_ecology / branch_verdict / core_expectation）
只读提取当日客观数据切片，零网络调用、零未来函数、不写盘；目标日缺少 v4 晚报时
按 §3.1 约定对环节 3–4 降级读取盘眼快照与主线历史，三者皆缺抛 SliceDataUnavailableError。
"""
from __future__ import annotations

import logging
import math
import re
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from app.market_time import cn_today
from app.parquet import scan_daily_parquet, scan_enriched_parquet, scan_parquet_compat
from app.polars_guard import guarded_collect
from app.services import (
    limit_up_micro,
    market_eye,
    recap_catalysts,
    recap_index,
    recap_minutes,
    recap_scorecard,
    regulatory_stance,
)
from app.services.evening_report_store import EveningReportStore
from app.services.ext_data import ExtConfigStore
from app.services.market_mainline import load_mainline_history, load_risk_warning_symbols
from app.services.market_overview_builder import _dimension_field, _read_ext_rows, _symbol_keys
from app.services.postmarket import read_suspensions
from app.services.recap_memories import StageId
from app.services.trading_day import calendar_status
from app.tickflow.sector_review_reader import SectorReviewReader

logger = logging.getLogger(__name__)

DEFENSIVE_INDUSTRIES: tuple[str, ...] = (
    "银行",
    "煤炭",
    "公用事业",
    "石油石化",
    "交通运输",
)
_HY_SEMI_SPLIT = re.compile(r"[;；]+")


class SliceDataUnavailableError(ValueError):
    """目标日缺少晚报、盘眼快照与主线数据时抛出，由路由映射为 400 SLICE_DATA_UNAVAILABLE。"""

    def __init__(self, detail: str, *, code: str = "SLICE_DATA_UNAVAILABLE") -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _round_opt(value: float | None, digits: int = 6) -> float | None:
    return round(value, digits) if value is not None else None


def _resolve_calendar(data_dir: Path, as_of: str, *, require_confirmed_day: bool = False) -> list[str]:
    days = [
        str(d)[:10]
        for d in (calendar_status(data_dir).get("days") or [])
        if str(d)[:10] <= as_of
    ]
    if require_confirmed_day and (not days or days[-1] != as_of):
        return [as_of]
    if days:
        if days[-1] != as_of:
            days = sorted({*days, as_of})
        return days
    found: set[str] = set()
    for table in ("kline_daily", "kline_daily_enriched", "kline_index_daily"):
        root = Path(data_dir) / table
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            if entry.is_dir() and entry.name.startswith("date="):
                ds = entry.name[5:15]
                if len(ds) == 10 and ds <= as_of:
                    found.add(ds)
    found.add(as_of)
    return sorted(found)


def _parse_valid_iso_date(raw: Any, *, max_day: str) -> str | None:
    """校验合法 YYYY-MM-DD 日期且不晚于 max_day。"""
    if isinstance(raw, date):
        iso = raw.isoformat()[:10]
    elif isinstance(raw, str):
        text = raw.strip()
        if len(text) != 10:
            return None
        try:
            iso = date.fromisoformat(text).isoformat()
        except ValueError:
            return None
    else:
        return None
    return iso if iso <= max_day else None


def resolve_default_as_of(data_dir: Path) -> str:
    """缺省 as_of：与 _load_sources 三源对齐（晚报/收盘盘眼/概念主线取最大合法日），否则取交易日历收盘日。"""
    root = Path(data_dir)
    today_s = cn_today().isoformat()
    candidates: list[str] = []

    latest_evening = EveningReportStore(root).latest_published_date(before_or_on=today_s)
    valid_evening = _parse_valid_iso_date(latest_evening, max_day=today_s)
    if valid_evening:
        candidates.append(valid_evening)

    eye_dir = root / "market_eye" / "slot=close"
    if eye_dir.is_dir():
        eye_dates = sorted(
            {
                iso
                for p in eye_dir.glob("date=*.json")
                if p.is_file()
                and p.stem.startswith("date=")
                and (iso := _parse_valid_iso_date(p.stem[5:], max_day=today_s)) is not None
            },
            reverse=True,
        )
        for day_s in eye_dates:
            snap = market_eye.load_snapshot(root, day_s, slot="close")
            if isinstance(snap, dict) and bool(snap):
                candidates.append(day_s)
                break

    mainline_df = load_mainline_history(root, kind="concept")
    if not mainline_df.is_empty() and "date" in mainline_df.columns:
        ml_dates = [
            iso
            for val in mainline_df["date"].unique().to_list()
            if (iso := _parse_valid_iso_date(val, max_day=today_s)) is not None
        ]
        if ml_dates:
            candidates.append(max(ml_dates))

    if candidates:
        return max(candidates)

    cal_days = [
        iso
        for d in (calendar_status(root).get("days") or [])
        if (iso := _parse_valid_iso_date(d, max_day=today_s)) is not None
    ]
    if cal_days:
        return max(cal_days)
    return today_s


def _normalize_symbol(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    sym = raw.strip().upper()
    return sym if sym else None


def _load_ext_industry_l1_map(data_dir: Path) -> dict[str, set[str]]:
    """读取 ext_hy_ths，按 ';'/ '-' 拆分取一级行业前缀映射 {symbol_or_code -> {l1_industry}}。"""
    root = Path(data_dir)
    mapping: dict[str, set[str]] = {}

    def _ingest(keys: list[str], raw_val: Any) -> None:
        if raw_val is None:
            return
        text = str(raw_val).strip()
        if not text:
            return
        l1_set: set[str] = set()
        for part in _HY_SEMI_SPLIT.split(text):
            seg = part.strip()
            if not seg:
                continue
            l1 = seg.split("-", 1)[0].strip()
            if l1 in DEFENSIVE_INDUSTRIES:
                l1_set.add(l1)
        if not l1_set:
            return
        for key in keys:
            norm = _normalize_symbol(key)
            if norm:
                mapping.setdefault(norm, set()).update(l1_set)

    store = ExtConfigStore(root)
    hy_configs = [c for c in store.load_all() if c.id == "ext_hy_ths"]
    for cfg in hy_configs:
        field = _dimension_field(cfg, "industry")
        if not field:
            continue
        for row in _read_ext_rows(root, cfg, field):
            _ingest(_symbol_keys(row, cfg), row.get(field))
    if mapping:
        return mapping

    # 回退：直接读取 data/ext_data/ext_hy_ths/*.parquet（兼容未登记 configs.json 的测试目录）
    hy_dir = root / "ext_data" / "ext_hy_ths"
    files = sorted(hy_dir.rglob("*.parquet")) if hy_dir.is_dir() else []
    if not files:
        return mapping
    try:
        df = pl.read_parquet(files)
    except (OSError, pl.exceptions.PolarsError):
        return mapping
    if df.is_empty():
        return mapping
    sym_col = next((c for c in ("symbol", "code", "股票代码", "代码") if c in df.columns), None)
    ind_col = next((c for c in df.columns if "行业" in c or "industry" in c.lower()), None)
    if not sym_col or not ind_col:
        return mapping
    for row in df.select([sym_col, ind_col]).to_dicts():
        sym = _normalize_symbol(row.get(sym_col))
        if sym:
            keys = [sym, sym.split(".", 1)[0]]
            _ingest(keys, row.get(ind_col))
    return mapping


def _compute_defensive_sectors(
    data_dir: Path,
    day: str,
    prev_day: str | None,
) -> list[dict[str, Any]]:
    """计算 5 个防御一级行业当日等权平均涨跌幅与总成交额较 D-1 变化（正式日线、剔除 ST）。"""
    l1_map = _load_ext_industry_l1_map(data_dir)
    if not l1_map:
        return []
    cur_d = date.fromisoformat(day)
    start_d = date.fromisoformat(prev_day) if prev_day else cur_d
    reader = SectorReviewReader(data_dir)
    daily_files = reader.files("kline_daily", start_d, cur_d)
    if not daily_files:
        return []
    try:
        daily = guarded_collect(
            scan_daily_parquet(daily_files, hive_partitioning=True)
            .filter(
                pl.col("date").is_between(start_d, cur_d)
                & pl.col("quote_ts").is_null()
                & ~recap_index.HALTED.fill_null(False)
                & pl.col("close").is_finite()
                & (pl.col("close") > 0)
            )
            .select("symbol", "date", "close", "amount")
        ).unique(["symbol", "date"], keep="last")
    except (OSError, pl.exceptions.PolarsError):
        return []
    if daily.is_empty():
        return []

    st_syms = load_risk_warning_symbols(data_dir)
    # 使用前复权 enriched 收盘价计算 D/D-1 涨跌幅（兼容除权），缺失时回退 formal daily close
    enr_chg: dict[str, float] = {}
    enr_files = reader.files("kline_daily_enriched", start_d, cur_d)
    if enr_files and prev_day:
        try:
            enr = guarded_collect(
                scan_enriched_parquet(enr_files, hive_partitioning=True)
                .filter(
                    pl.col("date").is_between(start_d, cur_d)
                    & pl.col("quote_ts").is_null()
                    & pl.col("close").is_finite()
                    & (pl.col("close") > 0)
                )
                .select("symbol", "date", "close")
            ).unique(["symbol", "date"], keep="last")
            enr_prev: dict[str, float] = {}
            enr_cur: dict[str, float] = {}
            for r in enr.to_dicts():
                sym = str(r["symbol"]).upper()
                ds = str(r["date"])[:10]
                c = _finite(r.get("close"))
                if c is None or c <= 0:
                    continue
                if ds == day:
                    enr_cur[sym] = c
                elif ds == prev_day:
                    enr_prev[sym] = c
            for sym, c_cur in enr_cur.items():
                c_prev = enr_prev.get(sym)
                if c_prev and c_prev > 0:
                    enr_chg[sym] = c_cur / c_prev - 1.0
        except (OSError, pl.exceptions.PolarsError):
            pass

    today_rows: dict[str, tuple[float, float]] = {}
    prev_rows: dict[str, tuple[float, float]] = {}
    for row in daily.to_dicts():
        sym = str(row["symbol"]).upper()
        if sym in st_syms:
            continue
        ds = str(row["date"])[:10]
        close = _finite(row.get("close"))
        amount = _finite(row.get("amount")) or 0.0
        if close is None or close <= 0:
            continue
        if ds == day:
            today_rows[sym] = (close, amount)
        elif prev_day and ds == prev_day:
            prev_rows[sym] = (close, amount)

    buckets: dict[str, dict[str, Any]] = {
        name: {"changes": [], "amount_today": 0.0, "amount_prev": 0.0, "count": 0}
        for name in DEFENSIVE_INDUSTRIES
    }
    for sym, (close, amount) in today_rows.items():
        inds = l1_map.get(sym) or l1_map.get(sym.split(".", 1)[0])
        if not inds:
            continue
        chg = enr_chg.get(sym)
        if chg is None and sym in prev_rows and prev_rows[sym][0] > 0:
            chg = close / prev_rows[sym][0] - 1.0
        for ind in inds:
            b = buckets[ind]
            b["count"] += 1
            b["amount_today"] += amount
            if chg is not None:
                b["changes"].append(chg)
    for sym, (_close, amount) in prev_rows.items():
        inds = l1_map.get(sym) or l1_map.get(sym.split(".", 1)[0])
        if not inds:
            continue
        for ind in inds:
            buckets[ind]["amount_prev"] += amount

    out: list[dict[str, Any]] = []
    for ind in DEFENSIVE_INDUSTRIES:
        b = buckets[ind]
        if b["count"] == 0:
            continue
        avg_chg = sum(b["changes"]) / len(b["changes"]) if b["changes"] else None
        amt_today = b["amount_today"]
        amt_prev = b["amount_prev"]
        amt_delta = (amt_today - amt_prev) if amt_prev > 0 else None
        amt_delta_pct = (amt_today / amt_prev - 1.0) if amt_prev > 0 else None
        out.append({
            "industry": ind,
            "stock_count": b["count"],
            "avg_change_pct": _round_opt(avg_chg, 6),
            "amount_today": round(amt_today, 2),
            "amount_prev": round(amt_prev, 2) if amt_prev > 0 else None,
            "amount_delta": round(amt_delta, 2) if amt_delta is not None else None,
            "amount_delta_pct": _round_opt(amt_delta_pct, 6),
        })
    return out


def _derive_index_distortion(
    index_ctx: dict[str, Any],
    style_spread: dict[str, Any] | None,
    evening_report: dict[str, Any] | None,
) -> bool | None:
    if evening_report:
        flags = ((evening_report.get("mindset_decision") or {}).get("flags") or {})
        if "index_distortion" in flags:
            return flags["index_distortion"]
    sh_above = index_ctx.get("sh_above_ma5")
    cyb_days = index_ctx.get("cyb_above_ma5_days_10d")
    large_ret = (
        ((style_spread or {}).get("pools") or {}).get("large_cap_20b") or {}
    ).get("return_5d")
    if sh_above is None or cyb_days is None or _finite(large_ret) is None:
        return None
    return bool(sh_above is True and int(cyb_days) <= 2 and float(large_ret) < 0.0)


def _previous_view(data_dir: Path, day: str | None) -> dict | None:
    from app.services.recap_pipeline import get_archive

    if not day:
        return None
    archive = get_archive(data_dir, day) or {}
    stages = archive.get("stages")
    entry = stages.get("index_style") if isinstance(stages, dict) else None
    if not isinstance(entry, dict) or entry.get("status") != "done":
        return None
    output = entry.get("output")
    if not isinstance(output, dict):
        return None
    return {
        "date": day,
        "verdict_tag": output.get("verdict_tag"),
        "summary": output.get("summary_80c"),
        "invalidation": output.get("invalidation"),
    }


def _build_index_style_slice(
    data_dir: Path,
    as_of: str,
    calendar: list[str],
    evening_report: dict[str, Any] | None,
    market_eye_snap: dict[str, Any] | None,
    mainline: pl.DataFrame,
) -> dict[str, Any]:
    prev_day = calendar[-2] if len(calendar) >= 2 else None
    days = calendar[-260:]
    total_amounts = recap_index.daily_history(data_dir, days, indices=False)
    bars = recap_index.daily_history(data_dir, days, indices=True)
    regimes = recap_index.regime_rows(data_dir, days)
    market = (evening_report or {}).get("market") or {}
    snap = market_eye_snap or {}
    current = regimes.get(as_of) or market
    breadth = dict(snap.get("breadth") or {})
    breadth.pop("total_amount", None)
    breadth.setdefault("state", current.get("state"))
    for key in ("up_pct", "above_ma20_pct"):
        if current.get(key) is not None or key not in breadth:
            breadth[key] = current.get(key)
    breadth["up_pct"] = recap_index.breadth_row(breadth)["up_pct"]
    breadth["above_ma20_pct"] = _finite(breadth["above_ma20_pct"])

    def concepts(day):
        if not day or "date" not in mainline.columns:
            return pl.DataFrame()
        return mainline.filter(pl.col("date").cast(pl.String).str.slice(0, 10) == day)

    branches = (evening_report or {}).get("branches") or _fallback_top5_branches(snap, concepts(as_of))
    previous = _fallback_top5_branches(None, concepts(prev_day))
    top = recap_index.top_concepts(mainline, days[-2:])
    members = {
        d: _load_concept_memberships(data_dir, d, allow_current_fallback=False)[0]
        for d in days[-2:]
    }

    index_ctx: dict[str, Any] = dict((market_eye_snap or {}).get("index_context") or {})
    # 旧归档的深 V 确认可能使用不同范围的成交额，不跨口径回填。
    index_ctx.pop("rebound_status", None)
    compute_fn = getattr(market_eye, "compute_index_context", None)
    if callable(compute_fn):
        try:
            computed = compute_fn(data_dir, calendar, as_of, total_amounts) or {}
            for key, value in computed.items():
                if value is not None or key not in index_ctx:
                    index_ctx[key] = value
        except Exception:  # noqa: BLE001 - 指数上下文局部降级，不阻断切片
            logger.warning("compute_index_context 失败(%s)", as_of, exc_info=True)

    style_spread = (
        (market_eye_snap or {}).get("style_spread")
        or ((evening_report or {}).get("market") or {}).get("style_spread")
        or {}
    )
    index_distortion = _derive_index_distortion(index_ctx, style_spread, evening_report)
    rebound_status = index_ctx.get("rebound_status")

    defensive = _compute_defensive_sectors(data_dir, as_of, prev_day)
    sentiment = snap.get("sentiment") or market_eye.build_close_snapshot(as_of, market=current)["sentiment"]
    index_waves = (
        (market_eye_snap or {}).get("index_waves")
        or ((evening_report or {}).get("market") or {}).get("index_waves")
        or {}
    )

    return {
        "as_of": as_of,
        "evening_report_available": evening_report is not None,
        "index_context": {
            "sh_above_ma5": index_ctx.get("sh_above_ma5"),
            "sh_above_ma5_days_10d": index_ctx.get("sh_above_ma5_days_10d"),
            "cyb_above_ma5_days_10d": index_ctx.get("cyb_above_ma5_days_10d"),
            "sh_close_position": index_ctx.get("sh_close_position"),
            "cyb_close_position": index_ctx.get("cyb_close_position"),
            "index_distortion": index_distortion,
            "rebound_status": rebound_status,
        },
        "index_waves": index_waves,
        "version": "index-style-v2",
        "units": "金额元，指数点，比例小数(0.01=1%)。广度按环境样本，成交额按沪深股票。分位为窗口内不高于当日的比例。缺失表示未知。",
        "daily_columns": ["date", "open", "high", "low", "close", "change", "close_position",
                          "amplitude", "upper_shadow_points", "lower_shadow_points"],
        "market_amount": recap_index.amount_facts(days, total_amounts, bars),
        "indices": {code: recap_index.index_facts(code, days, bars, total_amounts, regimes)
                    for code in recap_index.CORE_INDEX_NAMES},
        "breadth_history": recap_index.breadth_facts(days, regimes),
        "intraday": recap_minutes.minute_facts(days, recap_minutes.minute_history(data_dir, days[-6:]), bars),
        "previous_view": _previous_view(data_dir, prev_day),
        "attack": recap_index.attack_facts(data_dir, days, branches[:5], previous, members, top),
        "breadth": breadth,
        "sentiment": sentiment,
        "style_spread": style_spread,
        "defensive_sectors": defensive,
    }


def _is_enriched_bar_halted(bar: dict[str, Any] | None) -> bool:
    if not bar:
        return True
    close_val = _finite(bar.get("close"))
    if close_val is None or close_val <= 0:
        return True
    op = _finite(bar.get("open"))
    hi = _finite(bar.get("high"))
    vol = _finite(bar.get("volume"))
    amt = _finite(bar.get("amount"))
    if op == 0.0 and hi == 0.0:
        return True
    return bool(vol == 0.0 and (amt is None or amt == 0.0))


def _build_abnormal_ecology_slice(
    data_dir: Path,
    as_of: str,
    calendar: list[str],
    evening_report: dict[str, Any] | None,
) -> dict[str, Any]:
    as_of_date = date.fromisoformat(as_of)
    stance_payload = regulatory_stance.get_regulatory_stance_for_dir(
        data_dir,
        as_of_date,
        window=25,
        live_as_of_frame=None,
    )
    ecology = stance_payload.get("abnormal_ecology") or {}
    severe_list = (stance_payload.get("severe_tolerance") or {}).get("samples") or []
    if "dodge_events" in stance_payload:
        dodge_list = stance_payload.get("dodge_events") or []
    else:
        dodge_list = (
            ((stance_payload.get("pattern_premiums") or {}).get("dodge_abnormal") or {}).get("samples")
            or []
        )

    candidates: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for item in severe_list:
        sym = str(item.get("symbol") or "").upper()
        ev_date = str(item.get("trigger_date") or "")[:10]
        if not sym or not ev_date:
            continue
        key = (sym, ev_date, "severe")
        if key in seen_keys:
            continue
        seen_keys.add(key)
        t1_halted = bool(item.get("t1_halted"))
        candidates.append({
            "symbol": sym,
            "name": str(item.get("name") or sym),
            "event_date": ev_date,
            "kind": "severe",
            "boards_hint": max(
                int(item.get("trigger_boards") or 0),
                int(item.get("max_consecutive_limit_ups") or 0),
            ),
            "amount_hint": _finite(item.get("amount")),
            "t1_halted": t1_halted,
            "t1_pct": None if t1_halted else _finite(item.get("t1_close_pct")),
            "t1_limit_down": (
                None
                if (t1_halted or not item.get("t1_date"))
                else bool(item.get("t1_limit_down"))
            ),
        })
    for item in dodge_list:
        sym = str(item.get("symbol") or "").upper()
        ev_date = str(item.get("event_date") or item.get("prev_date") or item.get("date") or "")[:10]
        if not sym or not ev_date:
            continue
        key = (sym, ev_date, "dodge_abnormal")
        if key in seen_keys:
            continue
        seen_keys.add(key)
        t1_halted = bool(item.get("t1_halted") or item.get("halted"))
        t1_raw = item.get("t1_close_pct") if "t1_close_pct" in item else item.get("close_pct")
        t1_ld_raw = (
            item.get("t1_limit_down")
            if "t1_limit_down" in item
            else item.get("is_limit_down")
        )
        has_t1_day = bool(item.get("t1_date")) if "event_date" in item else True
        candidates.append({
            "symbol": sym,
            "name": str(item.get("name") or sym),
            "event_date": ev_date,
            "kind": "dodge_abnormal",
            "boards_hint": max(
                int(item.get("max_consecutive_limit_ups") or 0),
                int(item.get("event_boards") or 0),
                int(item.get("prev_boards") or 0),
            ),
            "amount_hint": _finite(item.get("amount")),
            "t1_halted": t1_halted,
            "t1_pct": None if t1_halted else _finite(t1_raw),
            "t1_limit_down": (
                None if (t1_halted or not has_t1_day or t1_ld_raw is None) else bool(t1_ld_raw)
            ),
        })

    # 只读取候选标的在窗口内的正式日线，严格按交易日历偏移计算 max_consecutive_limit_ups / amount / t1 / t3 / t5
    bars_by_sym: dict[str, dict[str, dict[str, Any]]] = {}
    halted_by_sym: dict[str, set[str]] = {}
    loaded_days: set[str] = set()
    recent_10 = set(calendar[-10:])
    if candidates:
        cand_syms = sorted({c["symbol"] for c in candidates})
        min_ev = min(c["event_date"] for c in candidates)
        start_d = date.fromisoformat(min(min_ev, calendar[-10] if len(calendar) >= 10 else min_ev))
        start_s = start_d.isoformat()
        for item in read_suspensions(data_dir, [d for d in calendar if d >= start_s]):
            sym_h = str(item.get("symbol") or "").upper()
            d_h = str(item.get("date") or "")[:10]
            if sym_h and d_h:
                halted_by_sym.setdefault(sym_h, set()).add(d_h)
        enr_files = SectorReviewReader(data_dir).files("kline_daily_enriched", start_d, as_of_date)
        if enr_files:
            loaded_days = {
                p.parent.name[5:15]
                for p in enr_files
                if p.parent.name.startswith("date=") and len(p.parent.name) >= 15
            }
            try:
                df = guarded_collect(
                    scan_enriched_parquet(enr_files, hive_partitioning=True)
                    .filter(
                        pl.col("date").is_between(start_d, as_of_date)
                        & pl.col("quote_ts").is_null()
                        & pl.col("symbol").is_in(cand_syms)
                    )
                    .select(
                        "symbol", "date", "open", "high", "close", "volume", "amount",
                        "consecutive_limit_ups", "consecutive_limit_downs",
                    )
                ).unique(["symbol", "date"], keep="last")
                for r in df.to_dicts():
                    s = str(r["symbol"]).upper()
                    ds = str(r["date"])[:10]
                    bars_by_sym.setdefault(s, {})[ds] = r
            except (OSError, pl.exceptions.PolarsError):
                logger.warning("读取异动样本表现日线失败", exc_info=True)

    cal_idx = {d: i for i, d in enumerate(calendar)}
    enriched_samples: list[dict[str, Any]] = []
    for cand in candidates:
        sym = cand["symbol"]
        ev_d = cand["event_date"]
        sym_bars = bars_by_sym.get(sym, {})
        sym_halts = halted_by_sym.get(sym, set())
        max_consec = max(
            [cand["boards_hint"]]
            + [
                int(b.get("consecutive_limit_ups") or 0)
                for d, b in sym_bars.items()
                if d in recent_10
            ]
        )
        ev_bar = sym_bars.get(ev_d) or {}
        amount = _finite(ev_bar.get("amount"))
        if amount is None:
            amount = cand["amount_hint"] or 0.0
        ev_close = _finite(ev_bar.get("close"))

        t1_pct: float | None = None
        t3_pct: float | None = None
        t5_ld: bool | None = None
        ev_idx = cal_idx.get(ev_d)
        if ev_idx is not None:
            t1_day = calendar[ev_idx + 1] if ev_idx + 1 < len(calendar) else None
            t3_day = calendar[ev_idx + 3] if ev_idx + 3 < len(calendar) else None
            t5_days = calendar[ev_idx + 1 : ev_idx + 6]

            if t1_day is not None and not cand["t1_halted"] and t1_day not in sym_halts:
                t1_bar = sym_bars.get(t1_day)
                if t1_bar is not None:
                    if not _is_enriched_bar_halted(t1_bar):
                        if cand["t1_pct"] is not None:
                            t1_pct = cand["t1_pct"]
                        elif ev_close and ev_close > 0:
                            c1 = _finite(t1_bar.get("close"))
                            if c1 is not None and c1 > 0:
                                t1_pct = c1 / ev_close - 1.0
                elif t1_day not in loaded_days:
                    t1_pct = cand["t1_pct"]

            if t3_day is not None and t3_day not in sym_halts and ev_close and ev_close > 0:
                t3_bar = sym_bars.get(t3_day)
                if t3_bar is not None and not _is_enriched_bar_halted(t3_bar):
                    c3 = _finite(t3_bar.get("close"))
                    if c3 is not None and c3 > 0:
                        t3_pct = c3 / ev_close - 1.0

            valid_t5_bars = [
                sym_bars[d]
                for d in t5_days
                if d not in sym_halts
                and d in sym_bars
                and not _is_enriched_bar_halted(sym_bars[d])
            ]
            if valid_t5_bars:
                t5_ld = any(
                    bool(b.get("signal_limit_down")) or int(b.get("consecutive_limit_downs") or 0) >= 1
                    for b in valid_t5_bars
                )
            elif t5_days and not any(d in loaded_days for d in t5_days) and not cand["t1_halted"]:
                t5_ld = cand["t1_limit_down"]

        enriched_samples.append({
            "symbol": sym,
            "name": cand["name"],
            "event_date": ev_d,
            "kind": cand["kind"],
            "max_consecutive_limit_ups": max_consec,
            "amount": round(amount, 2),
            "t1_pct": _round_opt(t1_pct, 6),
            "t3_pct": _round_opt(t3_pct, 6),
            "t5_limit_down": t5_ld,
        })

    enriched_samples.sort(
        key=lambda x: (-x["max_consecutive_limit_ups"], -x["amount"], x["symbol"]),
    )
    top_samples = [
        {
            "symbol": row["symbol"],
            "name": row["name"],
            "event_date": row["event_date"],
            "kind": row["kind"],
            "t1_pct": row["t1_pct"],
            "t3_pct": row["t3_pct"],
            "t5_limit_down": row["t5_limit_down"],
        }
        for row in enriched_samples[:10]
    ]

    return {
        "as_of": as_of,
        "evening_report_available": evening_report is not None,
        "stance": stance_payload.get("stance"),
        "stance_reasons": stance_payload.get("stance_reasons") or [],
        "signal_code": stance_payload.get("signal_code"),
        "signal_summary": stance_payload.get("signal_summary"),
        "abnormal_ecology": ecology,
        "samples": top_samples,
    }


def _load_concept_memberships(
    data_dir: Path,
    as_of: str,
    *,
    allow_current_fallback: bool = True,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """返回 (branch_name_or_id -> {symbol}, symbol -> {branch_name}) 映射。"""
    root = Path(data_dir)
    by_branch: dict[str, set[str]] = {}
    by_symbol: dict[str, set[str]] = {}

    # 优先读取当日晚报 readiness 中冻结的概念成分
    readiness = EveningReportStore(root).readiness(as_of)
    if readiness and isinstance(readiness.get("classifications"), list):
        concept_obs = next(
            (o for o in readiness["classifications"] if o.get("kind") == "concept"),
            None,
        )
        for row in (concept_obs or {}).get("memberships") or []:
            sym = _normalize_symbol(row.get("symbol"))
            sid = str(row.get("sector_id") or "").strip()
            sname = str(row.get("sector_name") or "").strip()
            if not sym:
                continue
            for key in (sid, sname):
                if key:
                    by_branch.setdefault(key, set()).add(sym)
            if sname:
                by_symbol.setdefault(sym, set()).add(sname)
        if by_branch:
            return by_branch, by_symbol

    if not allow_current_fallback:
        return by_branch, by_symbol

    # 回退读取 ext_gn_ths 扩展表
    store = ExtConfigStore(root)
    for cfg in store.load_all():
        field = _dimension_field(cfg, "concept")
        if not field:
            continue
        for row in _read_ext_rows(root, cfg, field):
            raw_val = row.get(field)
            if raw_val is None:
                continue
            names = [p.strip() for p in _HY_SEMI_SPLIT.split(str(raw_val)) if p.strip()]
            keys = _symbol_keys(row, cfg)
            full_syms = [k for k in keys if "." in k] or keys
            for sym in full_syms:
                norm = _normalize_symbol(sym)
                if not norm:
                    continue
                for name in names:
                    by_branch.setdefault(name, set()).add(norm)
                    by_symbol.setdefault(norm, set()).add(name)
    return by_branch, by_symbol


def _compute_branch_promotion_rates(
    data_dir: Path,
    as_of: str,
    prev_day: str | None,
    branches: list[dict[str, Any]],
    by_branch: dict[str, set[str]],
) -> dict[str, dict[str, Any]]:
    if not prev_day or not branches or not by_branch:
        return {}
    start_d, end_d = date.fromisoformat(prev_day), date.fromisoformat(as_of)
    files = SectorReviewReader(data_dir).files("kline_daily_enriched", start_d, end_d)
    if not files:
        return {}
    try:
        df = guarded_collect(
            scan_enriched_parquet(files, hive_partitioning=True)
            .filter(
                pl.col("date").is_between(start_d, end_d)
                & pl.col("quote_ts").is_null()
                & (pl.col("consecutive_limit_ups") >= 1)
            )
            .select("symbol", "date", "consecutive_limit_ups")
        ).unique(["symbol", "date"], keep="last")
    except (OSError, pl.exceptions.PolarsError):
        return {}
    st_syms = load_risk_warning_symbols(data_dir)
    lu_prev: set[str] = set()
    lu_today: set[str] = set()
    for row in df.to_dicts():
        sym = str(row["symbol"]).upper()
        if sym in st_syms:
            continue
        ds = str(row["date"])[:10]
        if ds == prev_day:
            lu_prev.add(sym)
        elif ds == as_of:
            lu_today.add(sym)

    out: dict[str, dict[str, Any]] = {}
    for br in branches:
        bid = str(br.get("id") or br.get("sector_id") or "")
        bname = str(br.get("name") or br.get("sector_name") or "")
        members = by_branch.get(bid) or by_branch.get(bname) or set()
        prev_lu = members & lu_prev
        promoted = prev_lu & lu_today
        rate = round(len(promoted) / len(prev_lu), 4) if prev_lu else None
        out[bid or bname] = {
            "prev_lu_count": len(prev_lu),
            "promoted_count": len(promoted),
            "today_promotion_rate": rate,
        }
    return out


def _compute_top5_streak_stats(
    mainline_df: pl.DataFrame,
    calendar: list[str],
    as_of: str,
) -> tuple[float | None, dict[str, int]]:
    """统计 D-19..D 进入每日 Top 5 概念分支的平均连续在榜天数与各分支当前连续天数。"""
    if mainline_df.is_empty() or "date" not in mainline_df.columns or "member" not in mainline_df.columns:
        return None, {}
    win_days = calendar[-20:]
    win_idx = {d: i for i, d in enumerate(win_days)}
    sub = mainline_df.with_columns(pl.col("date").cast(pl.String).str.slice(0, 10).alias("_d")).filter(
        pl.col("_d").is_in(win_days)
    )
    if "rank" in sub.columns:
        sub = sub.filter(pl.col("rank") <= 5)
    if sub.is_empty():
        return None, {}

    dates_by_member: dict[str, list[int]] = {}
    for row in sub.select(["_d", "member"]).unique().to_dicts():
        idx = win_idx.get(row["_d"])
        member = str(row["member"] or "").strip()
        if idx is not None and member:
            dates_by_member.setdefault(member, []).append(idx)

    all_runs: list[int] = []
    current_streaks: dict[str, int] = {}
    last_idx = win_idx.get(as_of)
    for member, idxs in dates_by_member.items():
        ordered = sorted(set(idxs))
        runs: list[tuple[int, int]] = []
        run_start = run_end = ordered[0]
        for idx in ordered[1:]:
            if idx == run_end + 1:
                run_end = idx
            else:
                runs.append((run_start, run_end))
                run_start = run_end = idx
        runs.append((run_start, run_end))
        for start_i, end_i in runs:
            length = end_i - start_i + 1
            all_runs.append(length)
            if last_idx is not None and end_i == last_idx:
                current_streaks[member] = length
    avg_streak = round(sum(all_runs) / len(all_runs), 2) if all_runs else None
    return avg_streak, current_streaks


def _fallback_top5_branches(
    market_eye_snap: dict[str, Any] | None,
    mainline_today: pl.DataFrame,
) -> list[dict[str, Any]]:
    eye_branches = (market_eye_snap or {}).get("mainline_branches") or []
    if eye_branches:
        return [dict(b) for b in eye_branches[:5]]
    if mainline_today.is_empty():
        return []
    ordered = (
        mainline_today.sort("rank")
        if "rank" in mainline_today.columns
        else mainline_today
    ).head(5)
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(ordered.to_dicts(), start=1):
        name = str(row.get("member") or "")
        out.append({
            "id": name,
            "name": name,
            "rank": int(row.get("rank") or idx),
            "score": _finite(row.get("score")),
            "is_persistent": None,
            "dims": {
                "limit_up_count": row.get("limit_up_count"),
                "max_boards": row.get("max_boards"),
                "rungs_filled": row.get("rungs_filled"),
                "ge2_count": row.get("ge2_count"),
            },
            "mid_health": None,
            "rotation_degraded": None,
        })
    return out


def _load_instrument_names(data_dir: Path) -> dict[str, str]:
    inst_dir = Path(data_dir) / "instruments"
    files = sorted(inst_dir.glob("*.parquet")) if inst_dir.is_dir() else []
    if not files:
        return {}
    try:
        df = pl.read_parquet(files)
    except (OSError, pl.exceptions.PolarsError):
        return {}
    if df.is_empty() or "symbol" not in df.columns or "name" not in df.columns:
        return {}
    out: dict[str, str] = {}
    for row in df.select("symbol", "name").to_dicts():
        sym = _normalize_symbol(row.get("symbol"))
        name = str(row.get("name") or "").strip()
        if sym and name:
            out[sym] = name
    return out


def _build_branch_seal_sequences(
    data_dir: Path,
    day: str | None,
    branches: list[dict[str, Any]],
    by_branch: dict[str, set[str]],
    symbol_names: dict[str, str],
) -> dict[str, list[dict[str, Any]] | None]:
    """提取指定交易日各分支盘中首封先后序（按 first_seal_time 升序最多 6 只；无分区置 None，无封板置 []）。"""
    if not day or not branches:
        return {str(b.get("id") or b.get("sector_id") or ""): None for b in branches}
    path = limit_up_micro.micro_path(Path(data_dir), day)
    if not path.is_file():
        return {str(b.get("id") or b.get("sector_id") or ""): None for b in branches}

    micro_map = limit_up_micro.load_limit_up_micro(Path(data_dir), [day])
    broken_map: dict[str, bool] = {}
    day_d = date.fromisoformat(day)
    enr_files = SectorReviewReader(data_dir).files("kline_daily_enriched", day_d, day_d)
    if enr_files:
        try:
            lf = scan_parquet_compat(enr_files, hive_partitioning=True)
            avail = set(lf.collect_schema().names())
            sel = [c for c in ("symbol", "date", "signal_broken_limit_up", "consecutive_limit_ups", "quote_ts") if c in avail]
            if {"symbol", "date"} <= set(sel):
                q = lf.select(sel).filter(pl.col("date").cast(pl.Date) == day_d)
                if "quote_ts" in sel:
                    q = q.filter(pl.col("quote_ts").is_null())
                for row in guarded_collect(q).unique("symbol", keep="last").to_dicts():
                    sym = _normalize_symbol(row.get("symbol"))
                    if not sym:
                        continue
                    if "signal_broken_limit_up" in row and row["signal_broken_limit_up"] is not None:
                        broken_map[sym] = bool(row["signal_broken_limit_up"])
                    elif "consecutive_limit_ups" in row and row["consecutive_limit_ups"] is not None:
                        broken_map[sym] = int(row["consecutive_limit_ups"]) == 0
        except (OSError, pl.exceptions.PolarsError):
            logger.warning("读取 %s 炸板标志失败", day, exc_info=True)

    out: dict[str, list[dict[str, Any]] | None] = {}
    for br in branches:
        bid = str(br.get("id") or br.get("sector_id") or "")
        bname = str(br.get("name") or br.get("sector_name") or "")
        members = by_branch.get(bid) or by_branch.get(bname) or set()
        entries: list[dict[str, Any]] = []
        for sym in members:
            rec = micro_map.get((sym, day))
            if not rec or not rec.get("first_seal_time"):
                continue
            obc = rec.get("open_board_count")
            is_broken = broken_map.get(sym, False)
            entries.append({
                "symbol": sym,
                "name": symbol_names.get(sym, sym),
                "first_seal_time": str(rec["first_seal_time"]),
                "open_board_count": int(obc) if obc is not None else None,
                "is_broken": bool(is_broken),
            })
        entries.sort(key=lambda x: (x["first_seal_time"], x["symbol"]))
        out[bid or bname] = entries[:6]
    return out


def _build_branch_verdict_slice(
    data_dir: Path,
    as_of: str,
    calendar: list[str],
    evening_report: dict[str, Any] | None,
    market_eye_snap: dict[str, Any] | None,
    mainline_df: pl.DataFrame,
    mainline_today: pl.DataFrame,
) -> dict[str, Any]:
    degraded = evening_report is None
    raw_branches = (
        list((evening_report.get("branches") or [])[:5])
        if evening_report is not None
        else _fallback_top5_branches(market_eye_snap, mainline_today)
    )
    by_branch, _ = _load_concept_memberships(data_dir, as_of)
    prev_day = calendar[-2] if len(calendar) >= 2 else None
    promo_map = _compute_branch_promotion_rates(data_dir, as_of, prev_day, raw_branches, by_branch)
    avg_streak, current_streaks = _compute_top5_streak_stats(mainline_df, calendar, as_of)
    symbol_names = _load_instrument_names(data_dir)
    if evening_report is not None:
        for row in evening_report.get("records") or []:
            sym = _normalize_symbol(row.get("symbol"))
            if sym and row.get("name") and sym not in symbol_names:
                symbol_names[sym] = str(row["name"])
    seal_today = _build_branch_seal_sequences(data_dir, as_of, raw_branches, by_branch, symbol_names)
    prev_by_branch = (
        _load_concept_memberships(data_dir, prev_day, allow_current_fallback=False)[0]
        if prev_day
        else {}
    )
    seal_prev = _build_branch_seal_sequences(
        data_dir, prev_day, raw_branches, prev_by_branch or by_branch, symbol_names,
    )

    collapse_stocks: list[dict[str, Any]] = []
    if evening_report is not None:
        for row in evening_report.get("records") or []:
            obs = row.get("observation") or {}
            pool = obs.get("pool") or {}
            reason_code = pool.get("reason_code") or ""
            if reason_code == "branch_mid_collapse":
                pb = obs.get("primary_branch") or {}
                collapse_stocks.append({
                    "symbol": row.get("symbol"),
                    "name": row.get("name"),
                    "sector_id": pb.get("id"),
                    "sector_name": pb.get("name"),
                    "niche": (obs.get("niche") or {}).get("id"),
                })

    branches_out: list[dict[str, Any]] = []
    for br in raw_branches:
        bid = str(br.get("id") or br.get("sector_id") or "")
        bname = str(br.get("name") or br.get("sector_name") or "")
        promo = promo_map.get(bid or bname) or {}
        branches_out.append({
            "sector_id": bid,
            "sector_name": bname,
            "rank": br.get("rank"),
            "score": _finite(br.get("score")),
            "is_persistent": br.get("is_persistent"),
            "dims": br.get("dims") or {},
            "mid_health": br.get("mid_health"),
            "rotation_degraded": br.get("rotation_degraded"),
            "today_promotion_rate": promo.get("today_promotion_rate"),
            "prev_lu_count": promo.get("prev_lu_count"),
            "promoted_count": promo.get("promoted_count"),
            "current_top5_streak": current_streaks.get(bname, current_streaks.get(bid)),
            "seal_sequence": seal_today.get(bid or bname),
            "prev_seal_sequence": seal_prev.get(bid or bname),
        })

    news_catalyst = recap_catalysts.build_branch_news_catalyst(
        data_dir,
        as_of,
        branches_out,
        by_branch=by_branch,
        evening_report=evening_report,
        symbol_names=symbol_names,
    )

    return {
        "as_of": as_of,
        "evening_report_available": not degraded,
        "degraded_without_evening_report": degraded,
        "top_branches": branches_out,
        "branch_mid_collapse": collapse_stocks,
        "avg_top5_consecutive_days_20d": avg_streak,
        "news_catalyst": news_catalyst,
    }


def _extract_headroom_summary(abnormal_move: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(abnormal_move, dict):
        return None
    nh = abnormal_move.get("next_day_headroom")
    if not isinstance(nh, dict):
        return None
    rem = nh.get("severe_headroom_pct")
    if rem is None:
        rem = nh.get("remaining_pct")
    if rem is None:
        rem = nh.get("min_remaining_pct")
    return {
        "status": nh.get("status"),
        "headroom_tight": nh.get("headroom_tight"),
        "d1_limit_triggers_severe": nh.get("d1_limit_triggers_severe"),
        "severe_headroom_pct": _finite(rem),
        "ordinary_cap_pct": _finite(nh.get("ordinary_cap_pct")),
        "binding_window": nh.get("binding_window"),
    }


def _extract_prev_dodged(abnormal_move: dict[str, Any] | None, values: dict[str, Any]) -> bool | None:
    if isinstance(abnormal_move, dict):
        prev_badges = abnormal_move.get("prev_day_badges") or abnormal_move.get("prev_badges")
        if isinstance(prev_badges, list):
            codes = {str(b.get("code") if isinstance(b, dict) else b) for b in prev_badges}
            return any(c.startswith("dodge_") for c in codes)
        if "prev_day_dodged_abnormal" in abnormal_move:
            return abnormal_move["prev_day_dodged_abnormal"]
    if values.get("bypass_stalled") is True:
        return True
    return None


def _build_recent_5d_map(
    data_dir: Path,
    as_of: str,
    calendar: list[str],
    symbols: list[str],
) -> dict[str, list[list[Any]]]:
    """为核心股构建近 5 个交易日逐日轨迹 [[date, change_pct, amount, close_position, boards]]。"""
    if not symbols:
        return {}
    win_5d = calendar[-5:] if calendar else [as_of]
    query_days = calendar[-6:] if len(calendar) >= 6 else win_5d
    start_d = date.fromisoformat(query_days[0])
    end_d = date.fromisoformat(win_5d[-1])
    files = SectorReviewReader(data_dir).files("kline_daily_enriched", start_d, end_d)
    if not files:
        return {}
    try:
        lf = scan_parquet_compat(files, hive_partitioning=True)
        avail = set(lf.collect_schema().names())
        cols = [
            c for c in (
                "symbol", "date", "open", "high", "low", "close", "volume", "amount",
                "change_pct", "consecutive_limit_ups", "quote_ts",
            )
            if c in avail
        ]
        if not ({"symbol", "date", "close"} <= set(cols)):
            return {}
        q = lf.select(cols).filter(
            pl.col("date").cast(pl.Date).is_between(start_d, end_d)
            & pl.col("symbol").is_in(symbols)
        )
        if "quote_ts" in cols:
            q = q.filter(pl.col("quote_ts").is_null())
        df = guarded_collect(q).unique(["symbol", "date"], keep="last")
    except (OSError, pl.exceptions.PolarsError):
        logger.warning("读取核心股近 5 日轨迹失败(%s)", as_of, exc_info=True)
        return {}

    by_sym_day: dict[str, dict[str, dict[str, Any]]] = {}
    for row in df.to_dicts():
        sym = _normalize_symbol(row.get("symbol"))
        ds = str(row.get("date") or "")[:10]
        if sym and ds and not _is_enriched_bar_halted(row):
            by_sym_day.setdefault(sym, {})[ds] = row

    win_set = set(win_5d)
    out: dict[str, list[list[Any]]] = {}
    for sym in symbols:
        sym_days = by_sym_day.get(sym, {})
        seq: list[list[Any]] = []
        prev_close: float | None = None
        for ds in query_days:
            row = sym_days.get(ds)
            if row is None:
                continue
            cl = _finite(row.get("close"))
            if ds in win_set:
                chg = _finite(row.get("change_pct"))
                if chg is None and cl is not None and prev_close and prev_close > 0:
                    chg = cl / prev_close - 1.0
                amt = _finite(row.get("amount"))
                hi, lo = _finite(row.get("high")), _finite(row.get("low"))
                cpos = (
                    round((cl - lo) / (hi - lo), 6)
                    if (cl is not None and hi is not None and lo is not None and hi > lo)
                    else None
                )
                boards = int(row.get("consecutive_limit_ups") or 0)
                seq.append([
                    ds,
                    _round_opt(chg, 6),
                    round(amt, 2) if amt is not None else None,
                    cpos,
                    boards,
                ])
            if cl is not None and cl > 0:
                prev_close = cl
        out[sym] = seq
    return out


def _build_core_expectation_slice(
    data_dir: Path,
    as_of: str,
    calendar: list[str],
    evening_report: dict[str, Any] | None,
    market_eye_snap: dict[str, Any] | None,
    mainline_today: pl.DataFrame,
) -> dict[str, Any]:
    degraded = evening_report is None
    by_branch, by_symbol = _load_concept_memberships(
        data_dir,
        as_of,
        allow_current_fallback=degraded,
    )

    if not degraded and evening_report is not None:
        top_branches = list((evening_report.get("branches") or [])[:5])
        branch_id_to_name = {
            str(b.get("id") or ""): str(b.get("name") or b.get("id") or "")
            for b in top_branches
        }
        top_branch_names = set(branch_id_to_name.values())
        records = evening_report.get("records") or []

        def _identity_key(rec: dict[str, Any]) -> tuple[float, float, str]:
            vals = (rec.get("observation") or {}).get("values") or {}
            eff = _finite(vals.get("effective_identity_score"))
            if eff is None:
                eff = _finite(vals.get("identity_score")) or 0.0
            amt = _finite(vals.get("amount")) or 0.0
            return (-eff, -amt, str(rec.get("symbol") or ""))

        branch_name_to_id = {name: bid for bid, name in branch_id_to_name.items() if name}
        by_top_branch: dict[str, list[dict[str, Any]]] = {}
        seen_in_branch: dict[str, set[str]] = {}

        def _extract_related_entries(rec: dict[str, Any]) -> list[tuple[str, str]]:
            obs = rec.get("observation") or {}
            raw_rel = obs.get("related_branches")
            if not isinstance(raw_rel, list):
                raw_rel = rec.get("related_branches")
            entries: list[tuple[str, str]] = []
            if not isinstance(raw_rel, list):
                return entries
            for item in raw_rel:
                if isinstance(item, dict):
                    rid = str(item.get("id") or item.get("sector_id") or "").strip()
                    rname = str(item.get("name") or item.get("sector_name") or "").strip()
                    if rid or rname:
                        entries.append((rid, rname or branch_id_to_name.get(rid, rid)))
                elif isinstance(item, str) and item.strip():
                    val = item.strip()
                    if val in branch_id_to_name:
                        entries.append((val, branch_id_to_name[val]))
                    else:
                        entries.append((branch_name_to_id.get(val, ""), val))
            return entries

        def _register_branch_candidate(target_bid: str, sym: str, rec: dict[str, Any]) -> None:
            if not target_bid or target_bid not in branch_id_to_name:
                return
            bucket = seen_in_branch.setdefault(target_bid, set())
            if sym in bucket:
                return
            bucket.add(sym)
            by_top_branch.setdefault(target_bid, []).append(rec)

        for rec in records:
            sym = str(rec.get("symbol") or "").upper()
            if not sym:
                continue
            obs = rec.get("observation") or {}
            pb = obs.get("primary_branch") or {}
            pb_id = str(pb.get("id") or "").strip()
            pb_name = str(pb.get("name") or "").strip()
            if pb_id in branch_id_to_name:
                _register_branch_candidate(pb_id, sym, rec)
            elif pb_name in branch_name_to_id:
                _register_branch_candidate(branch_name_to_id[pb_name], sym, rec)

            for rid, rname in _extract_related_entries(rec):
                if rid in branch_id_to_name:
                    _register_branch_candidate(rid, sym, rec)
                elif rname in branch_name_to_id:
                    _register_branch_candidate(branch_name_to_id[rname], sym, rec)

            for br in top_branches:
                bid = str(br.get("id") or "")
                bname = branch_id_to_name.get(bid, bid)
                if sym in by_branch.get(bid, set()) or sym in by_branch.get(bname, set()) or bname in by_symbol.get(sym, set()):
                    _register_branch_candidate(bid, sym, rec)

        deduped: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for br in top_branches:
            bid = str(br.get("id") or "")
            bname = branch_id_to_name.get(bid, bid)
            candidates = sorted(by_top_branch.get(bid, []), key=_identity_key)[:5]
            for rec in candidates:
                sym = str(rec.get("symbol") or "").upper()
                if not sym:
                    continue
                if sym in deduped:
                    if bname and bname not in deduped[sym]["related_branches"]:
                        deduped[sym]["related_branches"].append(bname)
                    continue
                obs = rec.get("observation") or {}
                vals = obs.get("values") or {}
                pb = obs.get("primary_branch") or {}
                orig_pb_id = str(pb.get("id") or "").strip() or bid
                orig_pb_name = str(pb.get("name") or "").strip() or branch_id_to_name.get(orig_pb_id, orig_pb_id)
                related: list[str] = []
                for cand_name in (
                    orig_pb_name,
                    *(rname for _, rname in _extract_related_entries(rec)),
                    bname,
                    *sorted(by_symbol.get(sym, set()) & top_branch_names),
                ):
                    if cand_name and cand_name not in related:
                        related.append(cand_name)
                deduped[sym] = {
                    "symbol": sym,
                    "name": rec.get("name") or sym,
                    "primary_branch_id": orig_pb_id,
                    "primary_branch_name": orig_pb_name,
                    "related_branches": related,
                    "selected": bool(rec.get("selected")),
                    "pool": (obs.get("pool") or {}).get("id"),
                    "niche": (obs.get("niche") or {}).get("id"),
                    "effective_identity_score": _finite(
                        vals.get("effective_identity_score")
                        if vals.get("effective_identity_score") is not None
                        else vals.get("identity_score")
                    ),
                    "consecutive_limit_ups": vals.get("consecutive_limit_ups"),
                    "change_pct": _finite(vals.get("change_pct")),
                    "daily_amplitude": _finite(vals.get("daily_amplitude")),
                    "close_position": _finite(vals.get("close_position")),
                    "remaining_abnormal_headroom": _extract_headroom_summary(obs.get("abnormal_move")),
                    "prev_day_dodged_abnormal": _extract_prev_dodged(obs.get("abnormal_move"), vals),
                    "bypass_stalled": vals.get("bypass_stalled"),
                    "beta_pos": _finite(vals.get("beta_pos")),
                    "beta_neg": _finite(vals.get("beta_neg")),
                    "asymmetric_weakness": vals.get("asymmetric_weakness"),
                }
                order.append(sym)
        recent_5d = _build_recent_5d_map(data_dir, as_of, calendar, order)
        for s in order:
            deduped[s]["recent_5d"] = recent_5d.get(s, [])
        return {
            "as_of": as_of,
            "evening_report_available": True,
            "degraded_without_evening_report": False,
            "stocks": [deduped[s] for s in order],
        }

    # 无晚报降级路径：基于盘眼/主线 Top 5 + 概念成分 + 当日正式日线构造基础表，个股预期差字段置 null
    top_branches = _fallback_top5_branches(market_eye_snap, mainline_today)
    as_of_d = date.fromisoformat(as_of)
    prev_day = calendar[-2] if len(calendar) >= 2 else None
    start_d = date.fromisoformat(prev_day) if prev_day else as_of_d
    enr_files = SectorReviewReader(data_dir).files("kline_daily_enriched", start_d, as_of_d)
    today_map: dict[str, dict[str, Any]] = {}
    prev_close_map: dict[str, float] = {}
    if enr_files:
        try:
            df = guarded_collect(
                scan_enriched_parquet(enr_files, hive_partitioning=True)
                .filter(
                    pl.col("date").is_between(start_d, as_of_d)
                    & pl.col("quote_ts").is_null()
                )
                .select("symbol", "date", "close", "amount", "consecutive_limit_ups")
            ).unique(["symbol", "date"], keep="last")
            st_syms = load_risk_warning_symbols(data_dir)
            for r in df.to_dicts():
                s = str(r["symbol"]).upper()
                if s in st_syms:
                    continue
                ds = str(r["date"])[:10]
                if ds == as_of:
                    today_map[s] = r
                elif prev_day and ds == prev_day:
                    c = _finite(r.get("close"))
                    if c and c > 0:
                        prev_close_map[s] = c
        except (OSError, pl.exceptions.PolarsError):
            pass

    top_names = {str(b.get("name") or b.get("id") or "") for b in top_branches}
    deduped_deg: dict[str, dict[str, Any]] = {}
    order_deg: list[str] = []
    for br in top_branches:
        bid = str(br.get("id") or "")
        bname = str(br.get("name") or bid)
        members = by_branch.get(bid) or by_branch.get(bname) or set()
        ranked = sorted(
            (s for s in members if s in today_map),
            key=lambda s: (
                -int(today_map[s].get("consecutive_limit_ups") or 0),
                -(_finite(today_map[s].get("amount")) or 0.0),
                s,
            ),
        )[:5]
        for sym in ranked:
            if sym in deduped_deg:
                if bname not in deduped_deg[sym]["related_branches"]:
                    deduped_deg[sym]["related_branches"].append(bname)
                continue
            row = today_map[sym]
            close_now = _finite(row.get("close"))
            close_prev = prev_close_map.get(sym)
            chg = (
                round(close_now / close_prev - 1.0, 6)
                if (close_now is not None and close_prev and close_prev > 0)
                else None
            )
            related = [bname]
            for extra in sorted(by_symbol.get(sym, set()) & top_names):
                if extra not in related:
                    related.append(extra)
            deduped_deg[sym] = {
                "symbol": sym,
                "name": sym,
                "primary_branch_id": bid,
                "primary_branch_name": bname,
                "related_branches": related,
                "selected": False,
                "pool": None,
                "niche": None,
                "effective_identity_score": None,
                "consecutive_limit_ups": row.get("consecutive_limit_ups"),
                "change_pct": chg,
                "daily_amplitude": None,
                "close_position": None,
                "remaining_abnormal_headroom": None,
                "prev_day_dodged_abnormal": None,
                "bypass_stalled": None,
                "beta_pos": None,
                "beta_neg": None,
                "asymmetric_weakness": None,
            }
            order_deg.append(sym)
    recent_5d_deg = _build_recent_5d_map(data_dir, as_of, calendar, order_deg)
    for s in order_deg:
        deduped_deg[s]["recent_5d"] = recent_5d_deg.get(s, [])
    return {
        "as_of": as_of,
        "evening_report_available": False,
        "degraded_without_evening_report": True,
        "stocks": [deduped_deg[s] for s in order_deg],
    }


def _load_sources(data_dir: Path, as_of: str) -> dict[str, Any]:
    iso = date.fromisoformat(as_of).isoformat()
    root = Path(data_dir)
    evening_report = EveningReportStore(root).get(iso, view=False)
    market_eye_snap = market_eye.load_snapshot(root, iso, slot="close")
    mainline_df = load_mainline_history(root, kind="concept")
    if not mainline_df.is_empty() and "date" in mainline_df.columns:
        mainline_today = mainline_df.filter(
            pl.col("date").cast(pl.String).str.slice(0, 10) == iso
        )
    else:
        mainline_today = pl.DataFrame()
    if evening_report is None and market_eye_snap is None and mainline_today.is_empty():
        raise SliceDataUnavailableError(
            f"{iso} 缺少晚报、盘眼快照与主线历史数据，无法装配复盘切片"
        )
    return {
        "as_of": iso,
        "evening_report": evening_report,
        "market_eye_snap": market_eye_snap,
        "mainline_df": mainline_df,
        "mainline_today": mainline_today,
        "evening_report_available": evening_report is not None,
        "degraded_without_evening_report": evening_report is None,
    }


def check_slice_availability(data_dir: Path, as_of: str) -> dict[str, bool]:
    """前置校验目标日切片数据是否可用；三者皆缺抛 SliceDataUnavailableError。"""
    src = _load_sources(data_dir, as_of)
    return {
        "evening_report_available": src["evening_report_available"],
        "degraded_without_evening_report": src["degraded_without_evening_report"],
    }


def build_stage_slice(
    data_dir: Path,
    as_of: str,
    stage: StageId,
) -> tuple[dict[str, Any], dict[str, bool]]:
    """提取指定环节的客观数据切片及降级元信息（严格只读、零网络调用）。"""
    root = Path(data_dir)
    src = _load_sources(root, as_of)
    iso = src["as_of"]
    calendar = _resolve_calendar(root, iso, require_confirmed_day=stage == "index_style")
    meta = {
        "evening_report_available": src["evening_report_available"],
        "degraded_without_evening_report": src["degraded_without_evening_report"],
    }
    if stage == "index_style":
        data_slice = _build_index_style_slice(
            root, iso, calendar, src["evening_report"], src["market_eye_snap"], src["mainline_df"],
        )
    elif stage == "abnormal_ecology":
        data_slice = _build_abnormal_ecology_slice(
            root, iso, calendar, src["evening_report"],
        )
    elif stage == "branch_verdict":
        data_slice = _build_branch_verdict_slice(
            root, iso, calendar, src["evening_report"], src["market_eye_snap"],
            src["mainline_df"], src["mainline_today"],
        )
    elif stage == "core_expectation":
        data_slice = _build_core_expectation_slice(
            root, iso, calendar, src["evening_report"], src["market_eye_snap"], src["mainline_today"],
        )
    else:
        raise ValueError(f"未知复盘环节: {stage}")
    data_slice["previous_scorecard"] = recap_scorecard.get_previous_scorecard(root, iso, limit=3)
    return data_slice, meta
