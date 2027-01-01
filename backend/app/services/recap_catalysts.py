"""四步白盒复盘的巨潮公告 20 秒有界预取、确定性催化打标与扩展快讯归并。

职责边界：
- 复用 cninfo_announcements / stock_announcements，不依赖 HTTP session_token；
- 严格遵守 [as_of - 5d, as_of] 因果窗口截断，杜绝任何事后公告穿越；
- 仅 as_of == cn_today() 读写共享单股最新缓存（<30m 复用）；历史日使用独立日期缓存，绝不覆写今日快照；
- build_branch_news_catalyst 严格只读、零网络调用，供 recap_slices 装配第 3 步切片。
"""
from __future__ import annotations

import inspect
import json
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import polars as pl

from app.data_providers import cninfo_announcements as cninfo
from app.market_time import cn_now, cn_today
from app.services import market_eye, recap_scorecard, regulatory_stance, stock_announcements
from app.services.evening_report_store import EveningReportStore
from app.services.fs_utils import atomic_write_text
from app.services.market_mainline import load_mainline_history

logger = logging.getLogger(__name__)

CatalystCategory = Literal[
    "earnings_positive",
    "business_catalyst",
    "abnormal_clarification",
    "negative_supply",
    "regulatory_halt",
    "routine",
]
CoverageStatus = Literal["complete", "partial", "cached_only"]
BranchCatalystStatus = Literal[
    "has_items",
    "no_recent_material_announcement",
    "fetch_unavailable",
]

_FRESH_CACHE_TTL = timedelta(minutes=30)
_CAUSAL_WINDOW_DAYS = 5
_MAX_PREFETCH_TARGETS = 20
_TOP_BRANCH_LIMIT = 5
_BRANCH_LEADER_LIMIT = 3

_REGULATORY_HALT_KW: tuple[str, ...] = (
    "停牌核查", "异常波动停牌", "严重异常波动停牌", "波动停牌", "核查停牌", "特停",
)
_NEGATIVE_SUPPLY_KW: tuple[str, ...] = (
    "减持", "解禁", "限售股上市流通", "立案", "行政处罚", "处罚决定", "监管函",
    "警示函", "预亏", "亏损", "业绩预减", "业绩下修", "同比下降", "同比减少",
    "终止重组", "终止筹划", "退市风险", "风险警示", "重大诉讼", "股权冻结", "质押违约",
)
_ABNORMAL_CLARIFY_KW: tuple[str, ...] = (
    "股票交易异常波动", "严重异常波动", "交易异常波动", "风险提示", "澄清公告",
    "澄清说明", "异动公告", "股价异动",
)
_EARNINGS_POSITIVE_KW: tuple[str, ...] = (
    "业绩预增", "业绩预盈", "扭亏为盈", "业绩快报", "业绩预告", "净利润增长",
    "大幅增长", "同比预增", "同比上升",
)
_BUSINESS_CATALYST_KW: tuple[str, ...] = (
    "中标", "重大合同", "签署合同", "战略合作", "回购", "增持", "重大资产重组",
    "重组进展", "并购", "收购", "定增", "新药", "获批", "临床试验", "注册批件",
    "订单", "产能投产", "产品认证", "股权激励", "员工持股",
)


def classify_announcement_title(title: str) -> CatalystCategory:
    """确定性关键词归类巨潮公告标题。"""
    text = (title or "").strip()
    if not text:
        return "routine"
    if any(kw in text for kw in _REGULATORY_HALT_KW):
        return "regulatory_halt"
    if any(kw in text for kw in _NEGATIVE_SUPPLY_KW):
        return "negative_supply"
    if any(kw in text for kw in _ABNORMAL_CLARIFY_KW):
        return "abnormal_clarification"
    if any(kw in text for kw in _EARNINGS_POSITIVE_KW):
        return "earnings_positive"
    if any(kw in text for kw in _BUSINESS_CATALYST_KW):
        return "business_catalyst"
    return "routine"


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _valid_cninfo_symbol(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    sym = raw.strip().upper()
    try:
        return cninfo.validate_symbol(sym)
    except ValueError:
        return None


def _history_cache_path(data_dir: Path, as_of: str, symbol: str) -> Path:
    iso = date.fromisoformat(as_of).isoformat()
    sym = cninfo.validate_symbol(symbol)
    root = Path(data_dir).resolve() / "announcements" / "recap_history" / iso
    target = root / f"{sym}.json"
    if target.resolve().parent != root:
        raise ValueError("非法的公告历史缓存路径")
    return target


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("读取公告缓存失败(%s)", path, exc_info=True)
        return None


def _window_covers(snap: dict[str, Any] | None, start_s: str, end_s: str) -> bool:
    if not isinstance(snap, dict):
        return False
    win = snap.get("window")
    if not isinstance(win, dict):
        return False
    w_start = str(win.get("start") or "")[:10]
    w_end = str(win.get("end") or "")[:10]
    return bool(w_start and w_end and w_start <= start_s and w_end >= end_s)


def _is_fresh_today_snapshot(
    snap: dict[str, Any] | None,
    *,
    now: datetime,
    start_s: str,
    end_s: str,
) -> bool:
    if not _window_covers(snap, start_s, end_s):
        return False
    fetched_raw = (snap or {}).get("fetched_at")
    if not isinstance(fetched_raw, str) or not fetched_raw:
        return False
    try:
        fetched_at = datetime.fromisoformat(fetched_raw)
    except ValueError:
        return False
    age = now - fetched_at
    return timedelta(0) <= age < _FRESH_CACHE_TTL


def _filter_causal_items(items: Any, start_s: str, end_s: str) -> list[dict[str, Any]]:
    """严格按 [start_s, end_s] 因果过滤公告，丢弃任何 published_date > as_of 的事后公告。"""
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        pub_date = str(item.get("published_date") or item.get("published_at") or "")[:10]
        if len(pub_date) != 10:
            continue
        if start_s <= pub_date <= end_s:
            out.append(item)
    return out


def _read_symbol_snapshot_for_day(
    data_dir: Path,
    as_of: str,
    symbol: str,
    *,
    now: datetime | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """只读读取单股在 as_of 视角下的近 5 日公告。返回 (snapshot_valid, causal_items)。"""
    sym = _valid_cninfo_symbol(symbol)
    if sym is None:
        return False, []
    as_of_d = date.fromisoformat(as_of)
    start_s = (as_of_d - timedelta(days=_CAUSAL_WINDOW_DAYS)).isoformat()
    end_s = as_of_d.isoformat()
    is_today = as_of_d == cn_today()
    ref_now = now or cn_now()

    if is_today:
        snap = stock_announcements.read_snapshot(Path(data_dir), sym)
        valid = _is_fresh_today_snapshot(snap, now=ref_now, start_s=start_s, end_s=end_s)
        items = _filter_causal_items(snap.get("items"), start_s, end_s)
        return valid, items

    hist_snap = _read_json_safe(_history_cache_path(Path(data_dir), end_s, sym))
    if hist_snap is not None and _window_covers(hist_snap, start_s, end_s):
        return True, _filter_causal_items(hist_snap.get("items"), start_s, end_s)

    # 历史日无日期缓存时：不认为快照新鲜完整，仅在共享缓存恰好覆盖该窗口时作为旧缓存只读兜底
    shared_snap = stock_announcements.read_snapshot(Path(data_dir), sym)
    if _window_covers(shared_snap, start_s, end_s):
        return False, _filter_causal_items(shared_snap.get("items"), start_s, end_s)
    return False, []


def _identity_rank_key(rec: dict[str, Any]) -> tuple[float, float, str]:
    vals = (rec.get("observation") or {}).get("values") or {}
    eff = _finite(vals.get("effective_identity_score"))
    if eff is None:
        eff = _finite(vals.get("identity_score")) or 0.0
    amt = _finite(vals.get("amount")) or 0.0
    return (-eff, -amt, str(rec.get("symbol") or ""))


def resolve_branch_leaders(
    data_dir: Path,
    as_of: str,
    top_branches: list[dict[str, Any]],
    *,
    by_branch: dict[str, set[str]] | None = None,
    evening_report: dict[str, Any] | None = None,
    max_per_branch: int = _BRANCH_LEADER_LIMIT,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """为 Top 5 分支各提取至多 3 只领涨股，返回 ({sector_id -> [symbols]}, {symbol -> name})。"""
    from app.parquet import scan_enriched_parquet
    from app.polars_guard import guarded_collect
    from app.services.market_mainline import load_risk_warning_symbols
    from app.tickflow.sector_review_reader import SectorReviewReader

    root = Path(data_dir)
    as_of_d = date.fromisoformat(as_of)
    names: dict[str, str] = {}
    leaders: dict[str, list[str]] = {}

    branch_recs: dict[str, list[dict[str, Any]]] = {}
    if evening_report is not None:
        b_id_map = {
            str(b.get("sector_id") or b.get("id") or ""): str(b.get("sector_name") or b.get("name") or "")
            for b in top_branches[:_TOP_BRANCH_LIMIT]
        }
        b_name_to_id = {v: k for k, v in b_id_map.items() if v}
        seen_rec: dict[str, set[str]] = {}
        for rec in evening_report.get("records") or []:
            sym = _valid_cninfo_symbol(rec.get("symbol"))
            if not sym:
                continue
            if rec.get("name"):
                names[sym] = str(rec["name"])
            obs = rec.get("observation") or {}
            pb = obs.get("primary_branch") or {}
            pb_id = str(pb.get("id") or "").strip()
            pb_name = str(pb.get("name") or "").strip()
            target_bid = pb_id if pb_id in b_id_map else b_name_to_id.get(pb_name, "")
            if target_bid:
                bucket = seen_rec.setdefault(target_bid, set())
                if sym not in bucket:
                    bucket.add(sym)
                    branch_recs.setdefault(target_bid, []).append(rec)

    # 降级/补齐时按当日正式 enriched 连板数与成交额排序
    enr_rank: dict[str, tuple[int, float]] = {}
    need_enr = any(
        len(branch_recs.get(str(b.get("sector_id") or b.get("id") or ""), [])) < max_per_branch
        for b in top_branches[:_TOP_BRANCH_LIMIT]
    )
    if need_enr and by_branch:
        files = SectorReviewReader(root).files("kline_daily_enriched", as_of_d, as_of_d)
        if files:
            try:
                df = guarded_collect(
                    scan_enriched_parquet(files, hive_partitioning=True)
                    .filter((pl.col("date") == as_of_d) & pl.col("quote_ts").is_null())
                    .select("symbol", "amount", "consecutive_limit_ups")
                ).unique("symbol", keep="last")
                st_syms = load_risk_warning_symbols(root)
                for row in df.to_dicts():
                    sym = _valid_cninfo_symbol(row.get("symbol"))
                    if sym and sym not in st_syms:
                        enr_rank[sym] = (
                            int(row.get("consecutive_limit_ups") or 0),
                            _finite(row.get("amount")) or 0.0,
                        )
            except (OSError, pl.exceptions.PolarsError):
                pass

    for br in top_branches[:_TOP_BRANCH_LIMIT]:
        sid = str(br.get("sector_id") or br.get("id") or "")
        sname = str(br.get("sector_name") or br.get("name") or sid)
        chosen: list[str] = []
        for rec in sorted(branch_recs.get(sid, []), key=_identity_rank_key):
            sym = _valid_cninfo_symbol(rec.get("symbol"))
            if sym and sym not in chosen:
                chosen.append(sym)
                if len(chosen) >= max_per_branch:
                    break
        if len(chosen) < max_per_branch and by_branch:
            members = by_branch.get(sid) or by_branch.get(sname) or set()
            valid_members = [s for s in members if _valid_cninfo_symbol(s) and s not in chosen]
            valid_members.sort(
                key=lambda s: (
                    -enr_rank.get(s, (0, 0.0))[0],
                    -enr_rank.get(s, (0, 0.0))[1],
                    s,
                )
            )
            for sym in valid_members:
                chosen.append(sym)
                if len(chosen) >= max_per_branch:
                    break
        leaders[sid] = chosen[:max_per_branch]
    return leaders, names


def _resolve_prefetch_targets(data_dir: Path, as_of: str) -> list[str]:
    """按优先级收集预取目标股：Top 5 分支前 3 领涨股（至多 15 只）+ 第 2 步异动样本（去重上限 20 只）。"""
    from app.services.recap_slices import _fallback_top5_branches

    root = Path(data_dir)
    iso = date.fromisoformat(as_of).isoformat()
    evening_report = EveningReportStore(root).get(iso, view=False)
    eye_snap = market_eye.load_snapshot(root, iso, slot="close")
    mainline_df = load_mainline_history(root, kind="concept")
    if not mainline_df.is_empty() and "date" in mainline_df.columns:
        ml_today = mainline_df.filter(pl.col("date").cast(pl.String).str.slice(0, 10) == iso)
    else:
        ml_today = pl.DataFrame()

    raw_branches = (
        list((evening_report.get("branches") or [])[:_TOP_BRANCH_LIMIT])
        if evening_report is not None
        else _fallback_top5_branches(eye_snap, ml_today)
    )
    by_branch, _ = recap_scorecard.load_pit_concept_memberships(root, iso)
    branch_leaders, _ = resolve_branch_leaders(
        root, iso, raw_branches, by_branch=by_branch, evening_report=evening_report,
    )

    targets: list[str] = []
    seen: set[str] = set()
    for br in raw_branches[:_TOP_BRANCH_LIMIT]:
        sid = str(br.get("sector_id") or br.get("id") or "")
        for sym in branch_leaders.get(sid, []):
            if sym not in seen:
                seen.add(sym)
                targets.append(sym)
                if len(targets) >= _MAX_PREFETCH_TARGETS:
                    return targets

    # 补齐第 2 步异动生态样本（去重上限 20 只）
    try:
        stance = regulatory_stance.get_regulatory_stance_for_dir(
            root, date.fromisoformat(iso), window=25, live_as_of_frame=None,
        )
    except Exception:  # noqa: BLE001 - 异动样本局部降级不阻断预取
        stance = {}

    eco_candidates: list[dict[str, Any]] = []
    eco_candidates.extend((stance.get("severe_tolerance") or {}).get("samples") or [])
    if "dodge_events" in stance:
        eco_candidates.extend(stance.get("dodge_events") or [])
    else:
        eco_candidates.extend(
            ((stance.get("pattern_premiums") or {}).get("dodge_abnormal") or {}).get("samples") or []
        )
    eco_candidates.sort(
        key=lambda x: (
            -max(int(x.get("trigger_boards") or 0), int(x.get("max_consecutive_limit_ups") or 0)),
            -(_finite(x.get("amount")) or 0.0),
            str(x.get("symbol") or ""),
        )
    )
    for item in eco_candidates:
        sym = _valid_cninfo_symbol(item.get("symbol"))
        if sym and sym not in seen:
            seen.add(sym)
            targets.append(sym)
            if len(targets) >= _MAX_PREFETCH_TARGETS:
                break
    return targets


def _save_history_snapshot(
    data_dir: Path,
    as_of: str,
    symbol: str,
    start: date,
    end: date,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    path = _history_cache_path(data_dir, as_of, symbol)
    payload = {
        "symbol": symbol,
        "as_of": as_of,
        "fetched_at": cn_now().isoformat(),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "items": _filter_causal_items(items, start.isoformat(), end.isoformat()),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return payload


def _call_with_optional_timeout(fn: Any, *args: Any, timeout: float) -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args)
    params = sig.parameters
    if "timeout" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, timeout=timeout)
    return fn(*args)


def prefetch_recap_announcements(
    data_dir: Path,
    as_of: str,
    budget_s: float = 20.0,
) -> dict[str, Any]:
    """在共享 20 秒单调预算内预取复盘目标股近 5 日巨潮公告（不依赖 HTTP session_token）。"""
    root = Path(data_dir)
    iso = date.fromisoformat(as_of).isoformat()
    as_of_d = date.fromisoformat(iso)
    window_start = as_of_d - timedelta(days=_CAUSAL_WINDOW_DAYS)
    window_end = as_of_d
    start_s, end_s = window_start.isoformat(), window_end.isoformat()
    is_today = as_of_d == cn_today()

    t0 = time.monotonic()
    deadline = t0 + max(0.0, float(budget_s))
    targets = _resolve_prefetch_targets(root, iso)

    fetched = 0
    cached = 0
    failed = 0
    timed_out = 0
    org_map_broken = False
    ann_root = root / "announcements"

    def _guard_deadline() -> None:
        if time.monotonic() >= deadline:
            raise cninfo.AnnouncementTimeoutError("复盘公告预取预算已耗尽")

    def _fetch_one(sym: str, rem: float) -> None:
        if is_today:
            _call_with_optional_timeout(
                stock_announcements.refresh, root, sym, _guard_deadline, timeout=rem,
            )
            return
        org_id = _call_with_optional_timeout(
            stock_announcements._org_id, ann_root, sym[:6], _guard_deadline, timeout=rem,
        )
        rem_items = deadline - time.monotonic()
        if rem_items <= 0:
            raise cninfo.AnnouncementTimeoutError("复盘公告预取预算已耗尽")
        items = _call_with_optional_timeout(
            cninfo.fetch_items, sym, org_id, window_start, window_end, timeout=rem_items,
        )
        _guard_deadline()
        _save_history_snapshot(root, iso, sym, window_start, window_end, items)

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recap-cninfo")
    try:
        for sym in targets:
            if is_today:
                snap = stock_announcements.read_snapshot(root, sym)
                if _is_fresh_today_snapshot(snap, now=cn_now(), start_s=start_s, end_s=end_s):
                    cached += 1
                    continue
            else:
                hist = _read_json_safe(_history_cache_path(root, iso, sym))
                if hist is not None and _window_covers(hist, start_s, end_s):
                    cached += 1
                    continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out += 1
                continue
            if org_map_broken:
                failed += 1
                continue

            fut = executor.submit(_fetch_one, sym, remaining)
            try:
                fut.result(timeout=remaining)
                fetched += 1
            except (FuturesTimeoutError, TimeoutError):
                fut.cancel()
                timed_out += 1
                logger.warning("复盘公告预取超时(%s %s, 剩余预算耗尽)", iso, sym)
            except cninfo.AnnouncementSourceError as exc:
                failed += 1
                if "证券映射获取失败" in str(exc) and not (ann_root / "org_map.json").exists():
                    org_map_broken = True
                logger.warning("复盘公告预取失败(%s %s): %s", iso, sym, exc)
            except Exception:  # noqa: BLE001 - 单股网络/解析异常不阻断其他标的与流水线
                failed += 1
                logger.warning("复盘公告预取异常(%s %s)", iso, sym, exc_info=True)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    covered = fetched + cached
    if not targets or covered == len(targets):
        coverage_status: CoverageStatus = "complete"
    elif covered > 0:
        coverage_status = "partial"
    else:
        coverage_status = "cached_only"

    return {
        "as_of": iso,
        "coverage_status": coverage_status,
        "total_targets": len(targets),
        "covered_targets": covered,
        "fetched": fetched,
        "cached": cached,
        "failed": failed,
        "timed_out": timed_out,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def _split_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw).strip()
    if not text:
        return []
    for sep in (";", "；", ",", "，"):
        if sep in text:
            return [p.strip() for p in text.split(sep) if p.strip()]
    return [text]


def _read_ext_news_catalyst(
    data_dir: Path,
    as_of: str,
    window_start: date,
) -> tuple[bool, list[dict[str, Any]]]:
    """只读读取可选标准扩展表 ext_news_catalyst（date <= as_of）；未配置静默跳过。"""
    ts_dir = Path(data_dir) / "ext_data" / "ext_news_catalyst" / "timeseries"
    if not ts_dir.is_dir():
        return False, []
    all_files = sorted(ts_dir.rglob("*.parquet"))
    if not all_files:
        return False, []

    start_s = window_start.isoformat()
    end_s = date.fromisoformat(as_of).isoformat()
    selected_files: list[Path] = []
    for p in all_files:
        parent = p.parent.name
        if parent.startswith("date="):
            ds = parent[5:15]
            if len(ds) == 10 and start_s <= ds <= end_s:
                selected_files.append(p)
        else:
            selected_files.append(p)
    if not selected_files:
        return True, []

    rows_out: list[dict[str, Any]] = []
    for path in selected_files:
        try:
            df = pl.read_parquet(path)
        except (OSError, pl.exceptions.PolarsError):
            logger.warning("读取 ext_news_catalyst 分区失败(%s)", path, exc_info=True)
            continue
        if df.is_empty():
            continue
        part_date = path.parent.name[5:15] if path.parent.name.startswith("date=") else ""
        for row in df.to_dicts():
            raw_date = str(row.get("date") or part_date or "")[:10]
            pub_at = str(row.get("published_at") or "").strip() or None
            pub_date = pub_at[:10] if pub_at and len(pub_at) >= 10 else raw_date
            if len(raw_date) != 10 or not (start_s <= raw_date <= end_s):
                continue
            if len(pub_date) == 10 and pub_date > end_s:
                continue
            title = str(row.get("title") or "").strip()
            if not title:
                continue
            raw_cat = str(row.get("category") or "").strip()
            category = raw_cat if raw_cat else classify_announcement_title(title)
            if category == "routine":
                continue
            rows_out.append({
                "title": title,
                "category": category,
                "published_date": pub_date if len(pub_date) == 10 else raw_date,
                "published_at": pub_at,
                "symbols": [s.upper() for s in _split_tags(row.get("symbols"))],
                "concepts": _split_tags(row.get("concepts")),
                "source": str(row.get("source") or "ext_news_catalyst"),
            })
    return True, rows_out


def build_branch_news_catalyst(
    data_dir: Path,
    as_of: str,
    top_branches: list[dict[str, Any]],
    *,
    by_branch: dict[str, set[str]] | None = None,
    evening_report: dict[str, Any] | None = None,
    symbol_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """严格只读构建第 3 步切片的 news_catalyst 字段（零网络调用，三态分支覆盖状态）。"""
    root = Path(data_dir)
    iso = date.fromisoformat(as_of).isoformat()
    as_of_d = date.fromisoformat(iso)
    window_start = as_of_d - timedelta(days=_CAUSAL_WINDOW_DAYS)

    pit_by_branch = (
        by_branch
        if by_branch is not None
        else recap_scorecard.load_pit_concept_memberships(root, iso)[0]
    )
    branch_leaders, report_names = resolve_branch_leaders(
        root, iso, top_branches, by_branch=pit_by_branch, evening_report=evening_report,
    )
    names_map = {**report_names, **(symbol_names or {})}
    ext_enabled, ext_items = _read_ext_news_catalyst(root, iso, window_start)

    now = cn_now()
    sym_cache: dict[str, tuple[bool, list[dict[str, Any]]]] = {}
    all_leaders: list[str] = []
    seen_leaders: set[str] = set()
    for br in top_branches[:_TOP_BRANCH_LIMIT]:
        sid = str(br.get("sector_id") or br.get("id") or "")
        for sym in branch_leaders.get(sid, []):
            if sym not in seen_leaders:
                seen_leaders.add(sym)
                all_leaders.append(sym)
            if sym not in sym_cache:
                sym_cache[sym] = _read_symbol_snapshot_for_day(root, iso, sym, now=now)

    branches_out: dict[str, dict[str, Any]] = {}
    for br in top_branches[:_TOP_BRANCH_LIMIT]:
        sid = str(br.get("sector_id") or br.get("id") or "")
        sname = str(br.get("sector_name") or br.get("name") or sid)
        leaders = branch_leaders.get(sid, [])
        total_leaders = len(leaders)
        covered_leaders = sum(1 for s in leaders if sym_cache.get(s, (False, []))[0])

        items: list[dict[str, Any]] = []
        seen_item_keys: set[tuple[str, str, str]] = set()
        for sym in leaders:
            _, raw_items = sym_cache.get(sym, (False, []))
            for it in raw_items:
                title = str(it.get("title") or "").strip()
                cat = classify_announcement_title(title)
                if cat == "routine":
                    continue
                pub_date = str(it.get("published_date") or "")[:10]
                dedup_key = (sym, pub_date, title)
                if dedup_key in seen_item_keys:
                    continue
                seen_item_keys.add(dedup_key)
                items.append({
                    "symbol": sym,
                    "name": names_map.get(sym, sym),
                    "title": title,
                    "category": cat,
                    "published_date": pub_date,
                    "published_at": it.get("published_at"),
                    "source": "cninfo",
                    "pdf_url": it.get("pdf_url"),
                })

        members = set(leaders)
        if pit_by_branch:
            members |= (pit_by_branch.get(sid) or set()) | (pit_by_branch.get(sname) or set())
        for ext in ext_items:
            matched_sym = next((s for s in ext["symbols"] if s in members), None)
            matched_concept = bool(
                (sname and sname in ext["concepts"]) or (sid and sid in ext["concepts"])
            )
            if not matched_sym and not matched_concept:
                continue
            dedup_key = (matched_sym or sid, ext["published_date"], ext["title"])
            if dedup_key in seen_item_keys:
                continue
            seen_item_keys.add(dedup_key)
            items.append({
                "symbol": matched_sym,
                "name": names_map.get(matched_sym, matched_sym) if matched_sym else None,
                "title": ext["title"],
                "category": ext["category"],
                "published_date": ext["published_date"],
                "published_at": ext["published_at"],
                "source": ext["source"],
                "pdf_url": None,
            })

        items.sort(key=lambda x: (x["published_date"], x.get("published_at") or "", x["title"]), reverse=True)
        if items:
            status: BranchCatalystStatus = "has_items"
        elif total_leaders > 0 and covered_leaders == total_leaders:
            status = "no_recent_material_announcement"
        else:
            status = "fetch_unavailable"

        branches_out[sid] = {
            "status": status,
            "covered_leaders": covered_leaders,
            "total_leaders": total_leaders,
            "items": items,
        }

    covered_all = sum(1 for s in all_leaders if sym_cache.get(s, (False, []))[0])
    if not all_leaders:
        coverage_status: CoverageStatus = "cached_only" if top_branches else "complete"
    elif covered_all == len(all_leaders):
        coverage_status = "complete"
    elif covered_all > 0:
        coverage_status = "partial"
    else:
        coverage_status = "cached_only"

    return {
        "coverage_status": coverage_status,
        "ext_news_enabled": ext_enabled,
        "branches": branches_out,
    }
