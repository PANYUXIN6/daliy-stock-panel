"""四步白盒复盘的零 LLM 客观核销台账（Recap Scorecard）与记忆卡胜率归因。

核心契约（§5.3）：
- 纯本地正式前复权日线 + 指数日线 + 点时/readiness 概念成分，零 LLM 调用、零网络请求；
- 持久化于 data/recap_scorecard/scorecard.json（path_lock + atomic_write_text），版本 recap-scorecard-v1；
- 已核销快照不可变冻结：某日某环节一旦 d1 或 d3 脱离 pending，该环节裁决与 cited_memories 永久锁定；
- 单窗口严格按 miss > hit > neutral 证伪优先短路求值；记忆卡胜率在 d3 到期后直接取 d3 终局结论。
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import date
from pathlib import Path
from statistics import mean, median
from typing import Any, Literal

import polars as pl

from app.indicators.abnormal_rules import is_positive_key_monitoring, positive_severe_reasons
from app.market_time import cn_now
from app.parquet import scan_daily_parquet, scan_parquet_compat
from app.polars_guard import guarded_collect
from app.services import recap_index
from app.services.evening_report_store import EveningReportStore
from app.services.evening_report_tracks import headroom_tight
from app.services.fs_utils import atomic_write_text
from app.services.market_mainline import load_risk_warning_symbols
from app.services.path_locks import path_lock
from app.services.postmarket import read_suspensions
from app.services.recap_memories import STAGE_IDS
from app.services.trading_day import calendar_status
from app.tickflow.sector_review_reader import SectorReviewReader

logger = logging.getLogger(__name__)

SCORECARD_VERSION = "recap-scorecard-v1"
VerdictStatus = Literal["hit", "miss", "neutral", "pending"]
_SETTLED: frozenset[str] = frozenset({"hit", "miss", "neutral"})
_SEMI_SPLIT = re.compile(r"[;；]+")
_BIG_LOSS_THRESHOLD = -0.07


def scorecard_path(data_dir: Path) -> Path:
    return Path(data_dir) / "recap_scorecard" / "scorecard.json"


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def load_scorecard(data_dir: Path) -> dict[str, Any] | None:
    """纯只读加载 scorecard.json；文件缺失或损坏返回 None。"""
    path = scorecard_path(data_dir)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        logger.warning("recap_scorecard/scorecard.json 损坏，按缺失降级: %s", path, exc_info=True)
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("days"), dict):
        logger.warning("recap_scorecard/scorecard.json 结构无效，按缺失降级: %s", path)
        return None
    return raw


def get_day_scorecard(data_dir: Path, recap_date: str) -> dict[str, Any] | None:
    """只读返回指定复盘日的核销记录（含 d1/d3 裁决与 cited_memories）。"""
    try:
        iso = date.fromisoformat(recap_date).isoformat()
    except ValueError:
        return None
    sc = load_scorecard(data_dir)
    if not sc:
        return None
    entry = (sc.get("days") or {}).get(iso)
    return entry if isinstance(entry, dict) else None


def get_memory_stats(data_dir: Path) -> dict[str, dict[str, Any]]:
    """只读返回按 card_id@r{revision} 索引的客观胜率统计映射。"""
    sc = load_scorecard(data_dir)
    if not sc:
        return {}
    stats = sc.get("memory_stats")
    return dict(stats) if isinstance(stats, dict) else {}


def _day_has_d1_settled(day_entry: dict[str, Any]) -> bool:
    stages = day_entry.get("stages")
    if not isinstance(stages, dict):
        return False
    for key in ("index_style", "abnormal_ecology"):
        st = stages.get(key)
        if isinstance(st, dict) and st.get("d1") in _SETTLED:
            return True
    for key in ("branch_verdict", "core_expectation"):
        items = stages.get(key)
        if isinstance(items, list) and any(
            isinstance(it, dict) and it.get("d1") in _SETTLED for it in items
        ):
            return True
    return False


def _project_stage_as_of(
    stage_id: str,
    val: Any,
    *,
    d3_visible: bool,
) -> Any:
    """只读构造截至 as_of 的因果投影；未到期 d3 统一掩码为 pending，绝不修改磁盘冻结态。"""
    if stage_id in ("index_style", "abnormal_ecology"):
        if not isinstance(val, dict):
            return None
        projected = dict(val)
        if not d3_visible:
            projected["d3"] = "pending"
        return projected
    if stage_id == "branch_verdict":
        if not isinstance(val, list):
            return []
        out_bv: list[dict[str, Any]] = []
        for it in val:
            if not isinstance(it, dict):
                continue
            projected = dict(it)
            if not d3_visible:
                projected["d3"] = "pending"
            out_bv.append(projected)
        return out_bv
    if stage_id == "core_expectation":
        if not isinstance(val, list):
            return []
        return [dict(it) for it in val if isinstance(it, dict)]
    return val


def get_previous_scorecard(
    data_dir: Path,
    as_of: str,
    *,
    limit: int = 3,
) -> dict[str, Any]:
    """只读提取截至 as_of 因果可见（recap_date < as_of 且 d1_due_date <= as_of）的最近 3 个已核销复盘日。"""
    empty = {"available": False, "recent_days": []}
    try:
        iso = date.fromisoformat(as_of).isoformat()
    except ValueError:
        return empty
    sc = load_scorecard(data_dir)
    if not sc:
        return empty
    days_map = sc.get("days") or {}
    matched_dates: list[str] = []
    for d, entry in days_map.items():
        if not (isinstance(d, str) and d < iso and isinstance(entry, dict)):
            continue
        d1_due = str(entry.get("d1_due_date") or "").strip()[:10]
        if not (len(d1_due) == 10 and d1_due <= iso):
            continue
        if _day_has_d1_settled(entry):
            matched_dates.append(d)
    matched_dates.sort(reverse=True)
    matched_dates = matched_dates[:limit]
    if not matched_dates:
        return empty
    recent_days: list[dict[str, Any]] = []
    for d in matched_dates:
        entry = days_map[d]
        d3_due = str(entry.get("d3_due_date") or "").strip()[:10]
        d3_visible = len(d3_due) == 10 and d3_due <= iso
        stages = entry.get("stages") or {}
        recent_days.append({
            "recap_date": d,
            "index_style": _project_stage_as_of("index_style", stages.get("index_style"), d3_visible=d3_visible),
            "abnormal_ecology": _project_stage_as_of("abnormal_ecology", stages.get("abnormal_ecology"), d3_visible=d3_visible),
            "branch_verdict": _project_stage_as_of("branch_verdict", stages.get("branch_verdict"), d3_visible=d3_visible),
            "core_expectation": _project_stage_as_of("core_expectation", stages.get("core_expectation"), d3_visible=d3_visible),
        })
    return {"available": True, "recent_days": recent_days}


def _full_calendar(data_dir: Path) -> list[str]:
    days = sorted({
        str(d)[:10]
        for d in (calendar_status(data_dir).get("days") or [])
        if len(str(d)[:10]) == 10
    })
    if days:
        return days
    found: set[str] = set()
    for table in ("kline_daily_enriched", "kline_daily", "kline_index_daily"):
        root = Path(data_dir) / table
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            if entry.is_dir() and entry.name.startswith("date="):
                ds = entry.name[5:15]
                if len(ds) == 10:
                    found.add(ds)
    return sorted(found)


def _is_bar_halted(row: dict[str, Any] | None) -> bool:
    if not row:
        return True
    close_v = _finite(row.get("close"))
    if close_v is None or close_v <= 0:
        return True
    op = _finite(row.get("open"))
    hi = _finite(row.get("high"))
    vol = _finite(row.get("volume"))
    amt = _finite(row.get("amount"))
    if op == 0.0 and hi == 0.0:
        return True
    return bool(vol == 0.0 and (amt is None or amt == 0.0))


def _is_limit_up(row: dict[str, Any]) -> bool:
    if row.get("signal_limit_up") is True:
        return True
    return int(row.get("consecutive_limit_ups") or 0) >= 1


def _is_limit_down(row: dict[str, Any]) -> bool:
    if row.get("signal_limit_down") is True:
        return True
    return int(row.get("consecutive_limit_downs") or 0) >= 1


def load_pit_concept_memberships(
    data_dir: Path,
    cutoff: str,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """严格仅从 cutoff 当日 readiness 或 ext_gn_ths/timeseries(date<=cutoff) 读取概念成分。

    返回 (branch_id_or_name -> {symbol}, symbol -> {branch_name})；
    无可用点时历史成分时返回 ({}, {})，绝不回退顶层最新快照。
    """
    root = Path(data_dir)
    by_branch: dict[str, set[str]] = {}
    by_symbol: dict[str, set[str]] = {}

    readiness = EveningReportStore(root).readiness(cutoff)
    if readiness and isinstance(readiness.get("classifications"), list):
        concept_obs = next(
            (o for o in readiness["classifications"] if o.get("kind") == "concept"),
            None,
        )
        for row in (concept_obs or {}).get("memberships") or []:
            sym = str(row.get("symbol") or "").strip().upper()
            if not sym:
                continue
            sid = str(row.get("sector_id") or "").strip()
            sname = str(row.get("sector_name") or "").strip()
            for key in (sid, sname):
                if key:
                    by_branch.setdefault(key, set()).add(sym)
            if sname:
                by_symbol.setdefault(sym, set()).add(sname)
        if by_branch:
            return by_branch, by_symbol

    ts_dir = root / "ext_data" / "ext_gn_ths" / "timeseries"
    if not ts_dir.is_dir():
        return by_branch, by_symbol
    candidates: list[tuple[str, Path]] = []
    for p in ts_dir.glob("date=*"):
        if not p.is_dir():
            continue
        ds = p.name[5:15]
        if len(ds) == 10 and ds <= cutoff:
            candidates.append((ds, p))
    if not candidates:
        return by_branch, by_symbol
    _, latest_dir = max(candidates, key=lambda x: x[0])
    files = sorted(latest_dir.glob("*.parquet"))
    if not files:
        return by_branch, by_symbol
    try:
        df = pl.read_parquet(files)
    except (OSError, pl.exceptions.PolarsError):
        return by_branch, by_symbol
    if df.is_empty():
        return by_branch, by_symbol
    sym_col = next((c for c in ("symbol", "code", "股票代码", "代码") if c in df.columns), None)
    gn_col = next((c for c in df.columns if "概念" in c or "concept" in c.lower()), None)
    if not sym_col or not gn_col:
        return by_branch, by_symbol
    for row in df.select([sym_col, gn_col]).to_dicts():
        sym = str(row.get(sym_col) or "").strip().upper()
        raw = row.get(gn_col)
        if not sym or raw is None:
            continue
        for name in _SEMI_SPLIT.split(str(raw)):
            clean = name.strip()
            if clean:
                by_branch.setdefault(clean, set()).add(sym)
                by_symbol.setdefault(sym, set()).add(clean)
    return by_branch, by_symbol


def _load_pit_branch_memberships(data_dir: Path, recap_date: str) -> dict[str, set[str]]:
    """严格仅从当日 readiness 或 ext_gn_ths/timeseries(date<=D) 读取分支成分；绝不回退当前顶层快照。"""
    return load_pit_concept_memberships(data_dir, recap_date)[0]


def _load_window_market_data(
    data_dir: Path,
    days: list[str],
    st_syms: set[str],
) -> dict[str, Any]:
    """加载 [D..D+3]（至多 4 个交易日）的正式前复权日线、指数日线、停牌名单与市场广度。"""
    root = Path(data_dir)
    if not days:
        return {"bars": {}, "idx": {}, "halts": {}, "regimes": {}}
    start_d, end_d = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    reader = SectorReviewReader(root)

    halts: dict[str, set[str]] = {}
    for item in read_suspensions(root, days):
        sym_h = str(item.get("symbol") or "").upper()
        d_h = str(item.get("date") or "")[:10]
        if sym_h and d_h:
            halts.setdefault(d_h, set()).add(sym_h)

    # 1. 股票正式前复权日线（剔除 ST 与停牌）
    bars: dict[str, dict[str, dict[str, Any]]] = {}
    enr_files = reader.files("kline_daily_enriched", start_d, end_d)
    if enr_files:
        try:
            lf = scan_parquet_compat(enr_files, hive_partitioning=True)
            avail = set(lf.collect_schema().names())
            cols = [
                c for c in (
                    "symbol", "date", "open", "high", "close", "volume", "amount",
                    "consecutive_limit_ups", "consecutive_limit_downs",
                    "signal_limit_up", "signal_limit_down", "quote_ts",
                )
                if c in avail
            ]
            if {"symbol", "date", "close"} <= set(cols):
                q = lf.select(cols).filter(pl.col("date").cast(pl.Date).is_between(start_d, end_d))
                if "quote_ts" in cols:
                    q = q.filter(pl.col("quote_ts").is_null())
                df = guarded_collect(q).unique(["symbol", "date"], keep="last")
                for row in df.to_dicts():
                    sym = str(row["symbol"]).upper()
                    ds = str(row["date"])[:10]
                    if sym in st_syms or sym in halts.get(ds, set()) or _is_bar_halted(row):
                        continue
                    bars.setdefault(ds, {})[sym] = row
        except (OSError, pl.exceptions.PolarsError):
            logger.warning("核销台账读取 enriched 失败(%s..%s)", days[0], days[-1], exc_info=True)

    # 2. 指数正式日线（000001.SH & 399006.SZ）
    idx_bars: dict[tuple[str, str], dict[str, Any]] = {}
    idx_files = reader.files("kline_index_daily", start_d, end_d)
    if idx_files:
        try:
            idf = guarded_collect(
                scan_daily_parquet(idx_files, hive_partitioning=True)
                .filter(
                    pl.col("date").is_between(start_d, end_d)
                    & pl.col("symbol").is_in(["000001.SH", "399006.SZ"])
                    & pl.col("quote_ts").is_null()
                )
                .select("symbol", "date", "open", "high", "low", "close")
            ).unique(["symbol", "date"], keep="last")
            for row in idf.to_dicts():
                sym = str(row["symbol"]).upper()
                ds = str(row["date"])[:10]
                if _finite(row.get("close")) and _finite(row.get("low")):
                    idx_bars[(sym, ds)] = row
        except (OSError, pl.exceptions.PolarsError):
            logger.warning("核销台账读取指数日线失败(%s..%s)", days[0], days[-1], exc_info=True)

    regimes = recap_index.regime_rows(root, days)
    return {"bars": bars, "idx": idx_bars, "halts": halts, "regimes": regimes}


def _group_equal_weight_ret(
    symbols: set[str],
    bars_d: dict[str, dict[str, Any]],
    bars_t: dict[str, dict[str, Any]],
) -> float | None:
    rets: list[float] = []
    for sym in symbols:
        r0 = bars_d.get(sym)
        rt = bars_t.get(sym)
        if not r0 or not rt:
            continue
        c0 = _finite(r0.get("close"))
        ct = _finite(rt.get("close"))
        if c0 and c0 > 0 and ct and ct > 0:
            rets.append(ct / c0 - 1.0)
    return mean(rets) if rets else None


def _all_a_return_stats(
    bars_d: dict[str, dict[str, Any]],
    bars_t: dict[str, dict[str, Any]],
) -> tuple[float | None, float | None]:
    rets: list[float] = []
    for sym, r0 in bars_d.items():
        rt = bars_t.get(sym)
        if not rt:
            continue
        c0 = _finite(r0.get("close"))
        ct = _finite(rt.get("close"))
        if c0 and c0 > 0 and ct and ct > 0:
            rets.append(ct / c0 - 1.0)
    if not rets:
        return None, None
    return mean(rets), median(rets)


def _down_pct_for_day(
    day: str,
    prev_day: str,
    mdata: dict[str, Any],
) -> float | None:
    reg = (mdata.get("regimes") or {}).get(day)
    if isinstance(reg, dict):
        dp = _finite(reg.get("down_pct"))
        if dp is not None:
            # regime_builder 持久化 down_pct 恒为百分数口径 (0..100)，无条件除以 100
            return dp / 100.0
    b_prev = mdata["bars"].get(prev_day) or {}
    b_cur = mdata["bars"].get(day) or {}
    total = 0
    downs = 0
    for sym, rc in b_cur.items():
        rp = b_prev.get(sym)
        if not rp:
            continue
        c0 = _finite(rp.get("close"))
        c1 = _finite(rc.get("close"))
        if c0 and c0 > 0 and c1 and c1 > 0:
            total += 1
            if c1 < c0:
                downs += 1
    return (downs / total) if total > 0 else None


def _top5_branch_spread_vs_median(
    top_branches: list[dict[str, Any]],
    pit_members: dict[str, set[str]],
    bars_d: dict[str, dict[str, Any]],
    bars_t: dict[str, dict[str, Any]],
    all_a_median: float | None,
) -> float | None:
    if all_a_median is None or not top_branches or not pit_members:
        return None
    br_rets: list[float] = []
    for br in top_branches[:5]:
        sid = str(br.get("sector_id") or br.get("id") or "")
        sname = str(br.get("sector_name") or br.get("name") or "")
        members = pit_members.get(sid) or pit_members.get(sname) or set()
        if not members:
            continue
        ret = _group_equal_weight_ret(members, bars_d, bars_t)
        if ret is not None:
            br_rets.append(ret)
    if not br_rets:
        return None
    return mean(br_rets) - all_a_median


def _eval_index_style(
    verdict: str,
    window: Literal["d1", "d3"],
    day_d: str,
    eval_days: list[str],
    mdata: dict[str, Any],
    top_branches: list[dict[str, Any]],
    pit_members: dict[str, set[str]],
) -> VerdictStatus:
    """第 1 步 index_style 单窗口核销（miss > hit > neutral）。"""
    idx = mdata["idx"]
    target_day = eval_days[0] if window == "d1" else eval_days[2]
    sh_d, cyb_d = idx.get(("000001.SH", day_d)), idx.get(("399006.SZ", day_d))
    sh_t, cyb_t = idx.get(("000001.SH", target_day)), idx.get(("399006.SZ", target_day))
    if not (sh_d and cyb_d and sh_t and cyb_t):
        return "neutral"
    sh_ret = sh_t["close"] / sh_d["close"] - 1.0
    cyb_ret = cyb_t["close"] / cyb_d["close"] - 1.0
    idx_ret = (sh_ret + cyb_ret) / 2.0
    sh_low_d = sh_d["low"]

    if verdict == "bullish":
        if window == "d1":
            if sh_t["low"] < sh_low_d * 0.99 or idx_ret <= -0.008:
                return "miss"
            if idx_ret >= 0.004:
                return "hit"
            return "neutral"
        lows_3d = [idx[("000001.SH", d)]["low"] for d in eval_days[:3] if ("000001.SH", d) in idx]
        min_low = min(lows_3d) if lows_3d else sh_t["low"]
        if min_low < sh_low_d * 0.99 and idx_ret < 0:
            return "miss"
        if idx_ret >= 0.008:
            return "hit"
        return "neutral"

    if verdict == "defensive_bearish":
        if window == "d1":
            down_1d = _down_pct_for_day(eval_days[0], day_d, mdata)
            if sh_ret > 0 and cyb_ret > 0 and idx_ret >= 0.008:
                return "miss"
            if (down_1d is not None and down_1d >= 0.55) or idx_ret <= -0.003:
                return "hit"
            return "neutral"
        prev_pairs = [(eval_days[0], day_d), (eval_days[1], eval_days[0]), (eval_days[2], eval_days[1])]
        downs_3d = [v for cur, prv in prev_pairs if (v := _down_pct_for_day(cur, prv, mdata)) is not None]
        mean_down = mean(downs_3d) if downs_3d else None
        if sh_ret > 0 and cyb_ret > 0 and idx_ret >= 0.012:
            return "miss"
        if (mean_down is not None and mean_down >= 0.55) or idx_ret <= -0.005:
            return "hit"
        return "neutral"

    if verdict == "range_structural":
        bars_d = mdata["bars"].get(day_d) or {}
        bars_t = mdata["bars"].get(target_day) or {}
        _, all_a_med = _all_a_return_stats(bars_d, bars_t)
        spread = _top5_branch_spread_vs_median(top_branches, pit_members, bars_d, bars_t, all_a_med)
        if window == "d1":
            if abs(idx_ret) >= 0.018:
                return "miss"
            if abs(idx_ret) < 0.010 and spread is not None and spread >= 0.010:
                return "hit"
            return "neutral"
        if abs(idx_ret) >= 0.025:
            return "miss"
        if abs(idx_ret) < 0.012 and spread is not None and spread >= 0.015:
            return "hit"
        return "neutral"

    return "neutral"


def _max_boards(bars_day: dict[str, dict[str, Any]]) -> int:
    if not bars_day:
        return 0
    return max((int(r.get("consecutive_limit_ups") or 0) for r in bars_day.values()), default=0)


def _ge2_count(bars_day: dict[str, dict[str, Any]]) -> int:
    return sum(1 for r in bars_day.values() if int(r.get("consecutive_limit_ups") or 0) >= 2)


def _market_promo_rate(
    bars_prev: dict[str, dict[str, Any]],
    bars_cur: dict[str, dict[str, Any]],
) -> float | None:
    prev_lu = [sym for sym, r in bars_prev.items() if _is_limit_up(r) and sym in bars_cur]
    if not prev_lu:
        return None
    promoted = sum(1 for sym in prev_lu if _is_limit_up(bars_cur[sym]))
    return promoted / len(prev_lu)


def _is_positive_severe_abnormal(am: dict[str, Any]) -> bool:
    """判定真实 abnormal_move 载荷是否处于正向(上涨方向)严重异动或正向重点监控期。"""
    if not isinstance(am, dict) or not am:
        return False
    if is_positive_key_monitoring(am):
        return True
    if positive_severe_reasons(am):
        return True
    status = str(am.get("status") or "")
    if status not in ("severe_triggered", "severe"):
        return False
    if am.get("direction") == "down" or am.get("key_monitoring_direction") == "down":
        return False
    for ev in reversed(am.get("recent_events") or am.get("events") or ()):
        if isinstance(ev, dict) and ev.get("level") == "severe":
            return ev.get("direction") != "down"
    return True


def _resolve_ecology_groups(
    data_dir: Path,
    day_d: str,
    archive: dict[str, Any],
    bars_d: dict[str, dict[str, Any]],
) -> tuple[set[str], set[str], set[str]]:
    """构建 D 日收盘客观在场池：(high_board_d, severe_group, bypass_group)。"""
    high_board_d = {
        sym for sym, r in bars_d.items() if int(r.get("consecutive_limit_ups") or 0) >= 3
    }
    severe_group = set(high_board_d)
    bypass_ranked: list[tuple[float, float, str]] = []
    bypass_seen: set[str] = set()

    s2 = (archive.get("stages") or {}).get("abnormal_ecology") or {}
    s2_slice = s2.get("data_slice") if isinstance(s2, dict) else None
    s2_out = s2.get("output") if isinstance(s2, dict) else None

    report = EveningReportStore(Path(data_dir)).get(day_d, view=False)
    if isinstance(report, dict):
        for rec in report.get("records") or []:
            sym = str(rec.get("symbol") or "").upper()
            if sym not in bars_d:
                continue
            obs = rec.get("observation") or {}
            am = obs.get("abnormal_move") or {}
            if _is_positive_severe_abnormal(am):
                severe_group.add(sym)
                continue
            raw_badges: list[Any] = []
            for key in ("badges", "today_badges"):
                val = am.get(key)
                if isinstance(val, list):
                    raw_badges.extend(val)
            badge_codes = {str(b.get("code") if isinstance(b, dict) else b) for b in raw_badges}
            nh = am.get("next_day_headroom") or {}
            is_tight = headroom_tight(am, obs.get("board")) or nh.get("headroom_tight") is True
            if any(c.startswith("dodge_") for c in badge_codes) or is_tight:
                vals = obs.get("values") or {}
                eff = _finite(vals.get("effective_identity_score")) or _finite(vals.get("identity_score")) or 0.0
                amt = _finite(vals.get("amount")) or _finite(bars_d[sym].get("amount")) or 0.0
                bypass_seen.add(sym)
                bypass_ranked.append((-eff, -amt, sym))

    if isinstance(s2_slice, dict):
        for item in s2_slice.get("samples") or []:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "").upper()
            if sym not in bars_d:
                continue
            if str(item.get("event_date") or "")[:10] != day_d:
                continue
            if item.get("kind") == "severe":
                severe_group.add(sym)
            elif item.get("kind") == "dodge_abnormal" and sym not in severe_group and sym not in bypass_seen:
                amt = _finite(bars_d[sym].get("amount")) or 0.0
                bypass_seen.add(sym)
                bypass_ranked.append((0.0, -amt, sym))

    bypass_ranked.sort()
    bypass_group = {sym for _, _, sym in [x for x in bypass_ranked if x[2] not in severe_group][:10]}

    benchmarks = {
        str(s).upper()
        for s in ((s2_out or {}).get("benchmark_symbols") or [])
        if str(s).upper() in bars_d
    }
    if not severe_group:
        severe_group = set(benchmarks)
    if not bypass_group:
        bypass_group = set(benchmarks)
    return high_board_d, severe_group, bypass_group


def _eval_abnormal_ecology(
    verdict: str,
    window: Literal["d1", "d3"],
    day_d: str,
    eval_days: list[str],
    mdata: dict[str, Any],
    high_board_d: set[str],
    severe_group: set[str],
    bypass_group: set[str],
) -> VerdictStatus:
    """第 2 步 abnormal_ecology 单窗口核销（miss > hit > neutral）。"""
    bars = mdata["bars"]
    bars_d = bars.get(day_d) or {}
    target_day = eval_days[0] if window == "d1" else eval_days[2]
    bars_t = bars.get(target_day) or {}
    if not bars_d or not bars_t:
        return "neutral"

    max_b_d = _max_boards(bars_d)
    sev_ret = _group_equal_weight_ret(severe_group, bars_d, bars_t)
    byp_ret = _group_equal_weight_ret(bypass_group, bars_d, bars_t)
    all_a_mean, _ = _all_a_return_stats(bars_d, bars_t)

    if verdict == "multi_wave":
        if window == "d1":
            hb_ld = sum(1 for s in high_board_d if s in bars_t and _is_limit_down(bars_t[s]))
            max_b_1 = _max_boards(bars_t)
            if hb_ld >= 2 or (max_b_d - max_b_1 >= 2):
                return "miss"
            if sev_ret is not None and max_b_1 >= max_b_d and sev_ret > 0:
                return "hit"
            return "neutral"
        max_b_3 = max((_max_boards(bars.get(d) or {}) for d in eval_days[:3]), default=0)
        if max_b_3 < max_b_d and sev_ret is not None and sev_ret <= -0.03:
            return "miss"
        if max_b_3 >= max_b_d and sev_ret is not None and sev_ret > 0:
            return "hit"
        return "neutral"

    if verdict == "bypass_group":
        if byp_ret is None:
            return "neutral"
        if window == "d1":
            if byp_ret <= -0.02 and sev_ret is not None and byp_ret < sev_ret:
                return "miss"
            if all_a_mean is not None and byp_ret > all_a_mean and sev_ret is not None and byp_ret > sev_ret:
                return "hit"
            return "neutral"
        max_b_3 = max((_max_boards(bars.get(d) or {}) for d in eval_days[:3]), default=0)
        if byp_ret <= -0.02 and max_b_3 > max_b_d:
            return "miss"
        if all_a_mean is not None and byp_ret > all_a_mean and sev_ret is not None and byp_ret > sev_ret:
            return "hit"
        return "neutral"

    if verdict == "contracting":
        if window == "d1":
            ge2_d = _ge2_count(bars_d)
            ge2_1 = _ge2_count(bars_t)
            hb_active = [s for s in high_board_d if s in bars_t]
            hb_ld = sum(1 for s in hb_active if _is_limit_down(bars_t[s]))
            hb_promo = sum(1 for s in hb_active if _is_limit_up(bars_t[s]))
            if len(high_board_d) >= 1 and ge2_1 > ge2_d and hb_ld == 0 and hb_promo >= 1:
                return "miss"
            promo_1 = _market_promo_rate(bars_d, bars_t)
            hb_big_loss_rate: float | None = None
            if hb_active:
                big_losses = 0
                for s in hb_active:
                    c0 = _finite(bars_d[s].get("close"))
                    c1 = _finite(bars_t[s].get("close"))
                    ret_s = (c1 / c0 - 1.0) if (c0 and c0 > 0 and c1 and c1 > 0) else None
                    if _is_limit_down(bars_t[s]) or (ret_s is not None and ret_s <= _BIG_LOSS_THRESHOLD):
                        big_losses += 1
                hb_big_loss_rate = big_losses / len(hb_active)
            if (promo_1 is not None and promo_1 <= 0.25) or (
                hb_big_loss_rate is not None and hb_big_loss_rate >= 0.30
            ):
                return "hit"
            return "neutral"
        bars_1 = bars.get(eval_days[0]) or {}
        bars_2 = bars.get(eval_days[1]) or {}
        bars_3 = bars.get(eval_days[2]) or {}
        hb_ret_3 = _group_equal_weight_ret(high_board_d, bars_d, bars_3)
        if (
            _ge2_count(bars_1) > _ge2_count(bars_d)
            and _ge2_count(bars_2) > _ge2_count(bars_1)
            and hb_ret_3 is not None
            and hb_ret_3 > 0
        ):
            return "miss"
        promos = [
            p for p in (
                _market_promo_rate(bars_d, bars_1),
                _market_promo_rate(bars_1, bars_2),
                _market_promo_rate(bars_2, bars_3),
            )
            if p is not None
        ]
        mean_promo = mean(promos) if promos else None
        max_b_3 = max((_max_boards(bars.get(d) or {}) for d in eval_days[:3]), default=0)
        if (mean_promo is not None and mean_promo <= 0.25) or max_b_3 <= max_b_d:
            return "hit"
        return "neutral"

    return "neutral"


def _eval_branch_verdict_item(
    tag: str,
    window: Literal["d1", "d3"],
    day_d: str,
    eval_days: list[str],
    members: set[str],
    mdata: dict[str, Any],
) -> VerdictStatus:
    """第 3 步 branch_verdict 单分支单窗口核销（无 PIT/readiness 成分直接判 neutral）。"""
    if not members:
        return "neutral"
    bars = mdata["bars"]
    bars_d = bars.get(day_d) or {}
    target_day = eval_days[0] if window == "d1" else eval_days[2]
    bars_t = bars.get(target_day) or {}
    if not bars_d or not bars_t:
        return "neutral"

    br_ret = _group_equal_weight_ret(members, bars_d, bars_t)
    all_a_mean, _ = _all_a_return_stats(bars_d, bars_t)
    if br_ret is None or all_a_mean is None:
        return "neutral"
    excess = br_ret - all_a_mean

    def _lu_count(day: str) -> int:
        b = bars.get(day) or {}
        return sum(1 for s in members if s in b and _is_limit_up(b[s]))

    lu_d = _lu_count(day_d)
    lu_d1 = _lu_count(eval_days[0])

    if tag == "真主线扩张":
        if window == "d1":
            if br_ret <= -0.015 or excess <= -0.015:
                return "miss"
            if excess > 0 and lu_d1 >= 2:
                return "hit"
            return "neutral"
        if excess <= -0.015:
            return "miss"
        if excess > 0 and max(_lu_count(d) for d in eval_days[:3]) >= 2:
            return "hit"
        return "neutral"

    if tag in ("主线证伪降级轮动", "一波流套利"):
        if window == "d1":
            promo_1d: float | None = None
            if lu_d > 0:
                b1 = bars.get(eval_days[0]) or {}
                prev_lu_active = [s for s in members if s in bars_d and _is_limit_up(bars_d[s]) and s in b1]
                if prev_lu_active:
                    promo_1d = sum(1 for s in prev_lu_active if _is_limit_up(b1[s])) / len(prev_lu_active)
            if lu_d1 > lu_d and excess >= 0.015:
                return "miss"
            if (promo_1d is not None and promo_1d <= 0.25) or excess <= 0:
                return "hit"
            return "neutral"
        lu_d2 = _lu_count(eval_days[1])
        if lu_d < lu_d1 < lu_d2 and excess >= 0.02:
            return "miss"
        if excess <= 0:
            return "hit"
        return "neutral"

    return "neutral"


def _eval_core_expectation_item(
    symbol: str,
    polarity: str,
    day_d: str,
    d1_day: str,
    mdata: dict[str, Any],
    primary_branch_members: set[str],
) -> VerdictStatus:
    """第 4 步 core_expectation 单股 D+1 核销（停牌/缺行判 neutral，基准优先主分支否则全 A）。"""
    sym = symbol.upper()
    if sym in (mdata.get("halts") or {}).get(d1_day, set()):
        return "neutral"
    bars_d = mdata["bars"].get(day_d) or {}
    bars_1 = mdata["bars"].get(d1_day) or {}
    r0 = bars_d.get(sym)
    r1 = bars_1.get(sym)
    if not r0 or not r1:
        return "neutral"
    c0 = _finite(r0.get("close"))
    c1 = _finite(r1.get("close"))
    if not (c0 and c0 > 0 and c1 and c1 > 0):
        return "neutral"

    ret_1d = c1 / c0 - 1.0
    bench_1d = (
        _group_equal_weight_ret(primary_branch_members, bars_d, bars_1)
        if primary_branch_members
        else None
    )
    if bench_1d is None:
        bench_1d, _ = _all_a_return_stats(bars_d, bars_1)
    excess_1d = (ret_1d - bench_1d) if bench_1d is not None else None
    is_lu_1d = _is_limit_up(r1)

    if polarity == "negative_warning":
        if is_lu_1d or (excess_1d is not None and excess_1d >= 0.04):
            return "miss"
        if (excess_1d is not None and excess_1d < 0) or ret_1d < 0:
            return "hit"
        return "neutral"

    if polarity == "positive_karwei":
        if ret_1d <= -0.03 or (excess_1d is not None and excess_1d <= -0.025):
            return "miss"
        if ret_1d > 0 and excess_1d is not None and excess_1d > 0:
            return "hit"
        return "neutral"

    return "neutral"


def _stage_day_outcome(stage_id: str, stage_val: Any) -> Literal["hit", "miss", "neutral"] | None:
    """按 §5.3 折算单日单环节结论：第 1~3 步一旦 d3 到期直接采 d3 终局结论（含 neutral 不退回 d1）。"""
    if stage_id in ("index_style", "abnormal_ecology"):
        if not isinstance(stage_val, dict):
            return None
        d3 = stage_val.get("d3")
        if d3 in _SETTLED:
            return d3
        d1 = stage_val.get("d1")
        if d1 in _SETTLED:
            return d1
        return None

    if stage_id == "branch_verdict":
        if not isinstance(stage_val, list) or not stage_val:
            return None
        d3_vals = [it["d3"] for it in stage_val if isinstance(it, dict) and it.get("d3") in _SETTLED]
        if d3_vals:
            statuses = d3_vals
        else:
            d1_vals = [it["d1"] for it in stage_val if isinstance(it, dict) and it.get("d1") in _SETTLED]
            if not d1_vals:
                return None
            statuses = d1_vals
        hits = statuses.count("hit")
        misses = statuses.count("miss")
        if hits > misses:
            return "hit"
        if misses > hits:
            return "miss"
        return "neutral"

    if stage_id == "core_expectation":
        if not isinstance(stage_val, list) or not stage_val:
            return None
        d1_vals = [it["d1"] for it in stage_val if isinstance(it, dict) and it.get("d1") in _SETTLED]
        if not d1_vals:
            return None
        hits = d1_vals.count("hit")
        misses = d1_vals.count("miss")
        if hits > misses:
            return "hit"
        if misses > hits:
            return "miss"
        return "neutral"

    return None


def recompute_memory_stats(days: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """基于 days 全量幂等重算按 (card_id, revision) 聚合的客观胜率统计。"""
    acc: dict[str, dict[str, Any]] = {}
    for day_entry in days.values():
        if not isinstance(day_entry, dict):
            continue
        cited_map = day_entry.get("cited_memories") or {}
        stages = day_entry.get("stages") or {}
        for stage_id in STAGE_IDS:
            outcome = _stage_day_outcome(stage_id, stages.get(stage_id))
            if outcome is None:
                continue
            cited_list = cited_map.get(stage_id)
            if not isinstance(cited_list, list):
                continue
            seen_keys: set[str] = set()
            for ref in cited_list:
                if not isinstance(ref, dict):
                    continue
                cid = str(ref.get("card_id") or "").strip()
                rev = int(ref.get("revision") or 1)
                if not cid:
                    continue
                key = f"{cid}@r{rev}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                bucket = acc.setdefault(
                    key,
                    {"card_id": cid, "revision": rev, "hits": 0, "misses": 0, "neutrals": 0},
                )
                if outcome == "hit":
                    bucket["hits"] += 1
                elif outcome == "miss":
                    bucket["misses"] += 1
                else:
                    bucket["neutrals"] += 1

    out: dict[str, dict[str, Any]] = {}
    for key in sorted(acc):
        b = acc[key]
        evaluated = b["hits"] + b["misses"] + b["neutrals"]
        decided = b["hits"] + b["misses"]
        out[key] = {
            "card_id": b["card_id"],
            "revision": b["revision"],
            "evaluated_days": evaluated,
            "decided_days": decided,
            "hits": b["hits"],
            "misses": b["misses"],
            "neutrals": b["neutrals"],
            "hit_rate": round(b["hits"] / decided, 6) if decided > 0 else None,
        }
    return out


def _stage_is_frozen(stage_id: str, existing_val: Any) -> bool:
    """一旦某环节 d1 或 d3 脱离 pending，即不可变冻结，不被历史重跑覆写。"""
    if stage_id in ("index_style", "abnormal_ecology"):
        return isinstance(existing_val, dict) and (
            existing_val.get("d1") in _SETTLED or existing_val.get("d3") in _SETTLED
        )
    if stage_id == "branch_verdict":
        return isinstance(existing_val, list) and any(
            isinstance(it, dict) and (it.get("d1") in _SETTLED or it.get("d3") in _SETTLED)
            for it in existing_val
        )
    if stage_id == "core_expectation":
        return isinstance(existing_val, list) and any(
            isinstance(it, dict) and it.get("d1") in _SETTLED
            for it in existing_val
        )
    return False


def _extract_cited_memories(stage_entry: dict[str, Any]) -> list[dict[str, Any]]:
    output = stage_entry.get("output")
    if not isinstance(output, dict):
        return []
    cited_ids = output.get("cited_memory_ids") or []
    snap_rev: dict[str, int] = {}
    for snap in stage_entry.get("injected_memories_snapshot") or []:
        if isinstance(snap, dict) and snap.get("id"):
            snap_rev[str(snap["id"])] = int(snap.get("revision") or 1)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cid in cited_ids:
        s = str(cid).strip()
        if s and s not in seen:
            seen.add(s)
            out.append({"card_id": s, "revision": snap_rev.get(s, 1)})
    return out


def _pending_stage_from_archive(
    stage_id: str,
    stage_entry: dict[str, Any] | None,
) -> tuple[Any, list[dict[str, Any]]]:
    """从归档单环节提取待核销结构与 cited_memories；旧归档缺枚举时跳过返回 None。"""
    if not isinstance(stage_entry, dict) or stage_entry.get("status") != "done":
        return None, []
    output = stage_entry.get("output")
    if not isinstance(output, dict):
        return None, []

    if stage_id == "index_style":
        bias = output.get("direction_bias")
        if bias not in ("bullish", "range_structural", "defensive_bearish"):
            return None, []
        return (
            {
                "verdict": bias,
                "verdict_tag": str(output.get("verdict_tag") or ""),
                "d1": "pending",
                "d3": "pending",
            },
            _extract_cited_memories(stage_entry),
        )

    if stage_id == "abnormal_ecology":
        pref = output.get("regime_preference")
        if pref not in ("multi_wave", "bypass_group", "contracting"):
            return None, []
        return (
            {
                "verdict": pref,
                "verdict_tag": str(output.get("verdict_tag") or ""),
                "d1": "pending",
                "d3": "pending",
            },
            _extract_cited_memories(stage_entry),
        )

    if stage_id == "branch_verdict":
        verdicts = output.get("branch_verdicts")
        if not isinstance(verdicts, list) or not verdicts:
            return [], []
        items = [
            {
                "sector_id": str(v.get("sector_id") or ""),
                "sector_name": str(v.get("sector_name") or ""),
                "tag": str(v.get("tag") or ""),
                "d1": "pending",
                "d3": "pending",
            }
            for v in verdicts
            if isinstance(v, dict) and (v.get("sector_id") or v.get("sector_name"))
        ]
        return items, (_extract_cited_memories(stage_entry) if items else [])

    if stage_id == "core_expectation":
        warnings = output.get("stock_warnings")
        if not isinstance(warnings, list) or not warnings:
            return [], []
        items = [
            {
                "symbol": str(w.get("symbol") or "").upper(),
                "polarity": str(w.get("polarity") or "negative_warning"),
                "d1": "pending",
            }
            for w in warnings
            if isinstance(w, dict) and w.get("symbol")
        ]
        return items, (_extract_cited_memories(stage_entry) if items else [])

    return None, []


def _has_market_data_for_day(mdata: dict[str, Any], day: str) -> bool:
    return bool(mdata["bars"].get(day)) or ("000001.SH", day) in mdata["idx"]


def _sync_single_day(
    data_dir: Path,
    recap_date: str,
    as_of: str,
    cal: list[str],
    st_syms: set[str],
    archive: dict[str, Any],
    existing: dict[str, Any] | None,
) -> dict[str, Any]:
    eval_days = [d for d in cal if d > recap_date][:3]
    d1_due = eval_days[0] if len(eval_days) >= 1 else ""
    d3_due = eval_days[2] if len(eval_days) >= 3 else ""

    existing_stages = (existing or {}).get("stages") if isinstance(existing, dict) else {}
    existing_cited = (existing or {}).get("cited_memories") if isinstance(existing, dict) else {}
    if not isinstance(existing_stages, dict):
        existing_stages = {}
    if not isinstance(existing_cited, dict):
        existing_cited = {}

    stages_out: dict[str, Any] = {}
    cited_out: dict[str, list[dict[str, Any]]] = {}
    arch_stages = archive.get("stages") if isinstance(archive.get("stages"), dict) else {}

    for stage_id in STAGE_IDS:
        prev_val = existing_stages.get(stage_id)
        if _stage_is_frozen(stage_id, prev_val):
            # 深拷贝冻结快照，绝不从重跑归档覆盖 verdict 或 cited_memories
            stages_out[stage_id] = json.loads(json.dumps(prev_val, ensure_ascii=False))
            cited_out[stage_id] = json.loads(
                json.dumps(existing_cited.get(stage_id) or [], ensure_ascii=False)
            )
        else:
            val, cited = _pending_stage_from_archive(stage_id, arch_stages.get(stage_id))
            stages_out[stage_id] = val
            cited_out[stage_id] = cited

    # 判断是否需要加载行情核销 d1 / d3
    d1_eligible = bool(d1_due and d1_due <= as_of)
    d3_eligible = bool(d3_due and d3_due <= as_of)
    need_eval = False
    if d1_eligible or d3_eligible:
        for sid in ("index_style", "abnormal_ecology"):
            st = stages_out.get(sid)
            if isinstance(st, dict) and (
                (d1_eligible and st.get("d1") == "pending")
                or (d3_eligible and st.get("d3") == "pending")
            ):
                need_eval = True
        for it in stages_out.get("branch_verdict") or []:
            if isinstance(it, dict) and (
                (d1_eligible and it.get("d1") == "pending")
                or (d3_eligible and it.get("d3") == "pending")
            ):
                need_eval = True
        for it in stages_out.get("core_expectation") or []:
            if isinstance(it, dict) and d1_eligible and it.get("d1") == "pending":
                need_eval = True

    if need_eval:
        window_days = [recap_date, *[d for d in eval_days if d <= as_of]]
        mdata = _load_window_market_data(data_dir, window_days, st_syms)
        d1_ready = d1_eligible and _has_market_data_for_day(mdata, d1_due)
        d3_ready = d3_eligible and len(eval_days) >= 3 and _has_market_data_for_day(mdata, d3_due)

        pit_members = _load_pit_branch_memberships(data_dir, recap_date)
        s3_slice = (arch_stages.get("branch_verdict") or {}).get("data_slice") or {}
        top_branches = list(s3_slice.get("top_branches") or [])
        if not top_branches:
            rep = EveningReportStore(data_dir).get(recap_date, view=False)
            if isinstance(rep, dict):
                top_branches = list((rep.get("branches") or [])[:5])

        # Stage 1: index_style
        s1 = stages_out.get("index_style")
        if isinstance(s1, dict):
            if d1_ready and s1.get("d1") == "pending":
                s1["d1"] = _eval_index_style(
                    s1["verdict"], "d1", recap_date, eval_days, mdata, top_branches, pit_members,
                )
            if d3_ready and s1.get("d3") == "pending":
                s1["d3"] = _eval_index_style(
                    s1["verdict"], "d3", recap_date, eval_days, mdata, top_branches, pit_members,
                )

        # Stage 2: abnormal_ecology
        s2 = stages_out.get("abnormal_ecology")
        if isinstance(s2, dict) and ((d1_ready and s2.get("d1") == "pending") or (d3_ready and s2.get("d3") == "pending")):
            hb_d, sev_g, byp_g = _resolve_ecology_groups(
                data_dir, recap_date, archive, mdata["bars"].get(recap_date) or {},
            )
            if d1_ready and s2.get("d1") == "pending":
                s2["d1"] = _eval_abnormal_ecology(
                    s2["verdict"], "d1", recap_date, eval_days, mdata, hb_d, sev_g, byp_g,
                )
            if d3_ready and s2.get("d3") == "pending":
                s2["d3"] = _eval_abnormal_ecology(
                    s2["verdict"], "d3", recap_date, eval_days, mdata, hb_d, sev_g, byp_g,
                )

        # Stage 3: branch_verdict
        for item in stages_out.get("branch_verdict") or []:
            if not isinstance(item, dict):
                continue
            members = pit_members.get(item.get("sector_id") or "") or pit_members.get(item.get("sector_name") or "") or set()
            if d1_ready and item.get("d1") == "pending":
                item["d1"] = _eval_branch_verdict_item(
                    item["tag"], "d1", recap_date, eval_days, members, mdata,
                )
            if d3_ready and item.get("d3") == "pending":
                item["d3"] = _eval_branch_verdict_item(
                    item["tag"], "d3", recap_date, eval_days, members, mdata,
                )

        # Stage 4: core_expectation (d1 only)
        if d1_ready:
            s4_slice = (arch_stages.get("core_expectation") or {}).get("data_slice") or {}
            stock_branch_map: dict[str, tuple[str, str]] = {}
            for st_row in s4_slice.get("stocks") or []:
                if isinstance(st_row, dict) and st_row.get("symbol"):
                    stock_branch_map[str(st_row["symbol"]).upper()] = (
                        str(st_row.get("primary_branch_id") or ""),
                        str(st_row.get("primary_branch_name") or ""),
                    )
            for item in stages_out.get("core_expectation") or []:
                if not isinstance(item, dict) or item.get("d1") != "pending":
                    continue
                pb_id, pb_name = stock_branch_map.get(item["symbol"], ("", ""))
                pb_members = pit_members.get(pb_id) or pit_members.get(pb_name) or set()
                item["d1"] = _eval_core_expectation_item(
                    item["symbol"], item["polarity"], recap_date, d1_due, mdata, pb_members,
                )

    return {
        "d1_due_date": d1_due,
        "d3_due_date": d3_due,
        "cited_memories": cited_out,
        "stages": stages_out,
    }


def sync_scorecard(data_dir: Path, as_of: str) -> dict[str, Any]:
    """扫描 recap_pipeline 归档并核销截至 as_of 已到期窗口，原子持久化至 scorecard.json。"""
    from app.services import recap_pipeline

    root = Path(data_dir)
    iso = date.fromisoformat(as_of).isoformat()
    path = scorecard_path(root)

    with path_lock(path):
        existing = load_scorecard(root)
        old_days = dict((existing or {}).get("days") or {})
        days_out = json.loads(json.dumps(old_days, ensure_ascii=False))
        old_stats = (existing or {}).get("memory_stats") or {}

        cal = _full_calendar(root)
        st_syms = load_risk_warning_symbols(root)
        archive_dates = sorted(d for d in recap_pipeline.list_dates(root) if d <= iso)

        for recap_date in archive_dates:
            archive = recap_pipeline.get_archive(root, recap_date)
            if not isinstance(archive, dict):
                continue
            days_out[recap_date] = _sync_single_day(
                root, recap_date, iso, cal, st_syms, archive, days_out.get(recap_date),
            )

        memory_stats = recompute_memory_stats(days_out)
        changed = (not path.exists()) or (days_out != old_days) or (memory_stats != old_stats)
        payload = {
            "version": SCORECARD_VERSION,
            "updated_at": (
                cn_now().isoformat(timespec="seconds")
                if changed
                else str((existing or {}).get("updated_at") or cn_now().isoformat(timespec="seconds"))
            ),
            "days": days_out,
            "memory_stats": memory_stats,
        }
        if changed:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
        return payload
