"""晚报盘中时点槽（09:25 盘前网关 + 14:30 尾盘先手确认）。

物理隔离约定：
- 盘中槽仅写入 `data/evening_report/intraday_slots/YYYY-MM-DD_<slot>.json.gz`
  以及 `data/market_eye/slot=<slot>/date=YYYY-MM-DD.json`。
- 绝不触碰或覆盖 `data/evening_report/reports/` 下的正式晚报归档。
- 14:30 仅消费内存实时快照与本地当日分钟线，不触发额外网络请求。
"""
from __future__ import annotations

import copy
import logging
import math
from datetime import date
from pathlib import Path
from statistics import median

import polars as pl

from app.indicators.abnormal_rules import advance as _advance_abnormal
from app.indicators.abnormal_rules import project_next_day_headroom
from app.market_time import cn_now
from app.polars_guard import guarded_collect
from app.price_limits import is_risk_warning_name, limit_price, price_limit_pct
from app.services import (
    abnormal_moves,
    dragon_tiger_seats,
    evening_report_gem_washout,
    evening_report_mindset,
    evening_report_monitor,
    evening_report_risk_screen,
    limit_up_micro,
    market_eye,
    trading_day,
)
from app.services.evening_report_rules import dip_stop_price
from app.services.evening_report_rules import is_tradable_record as _is_tradable_record
from app.services.evening_report_store import EveningReportStore, atomic_json, read_json
from app.services.evening_report_tracks import headroom_tight as _is_headroom_tight
from app.services.shared_runtime import publish_data_update
from app.strategy.intraday_features import confirm_tail_1430_pullback_entry
from app.tickflow.repository import _partition_files_in_range, _scan_kline_files

logger = logging.getLogger(__name__)
INTRADAY_SLOTS = ("0925", "1430")
JOB_ID_1430 = "evening_slot_1430"
INTRADAY_VERSION = "evening-intraday-v1"
_GEM_RE = evening_report_gem_washout.GEM_RE


def intraday_slot_path(data_dir: Path, day: str, slot: str) -> Path:
    if slot not in INTRADAY_SLOTS:
        raise ValueError(f"非法盘中时点槽: {slot}")
    iso = date.fromisoformat(day).isoformat()
    root = Path(data_dir).resolve() / "evening_report" / "intraday_slots"
    path = root / f"{iso}_{slot}.json.gz"
    if path.resolve() != path:
        raise ValueError("盘中槽归档路径不能经过符号链接")
    return path


def load_intraday_slot(data_dir: Path, day: str, slot: str) -> dict | None:
    doc = read_json(intraday_slot_path(data_dir, day, slot))
    if isinstance(doc, dict) and slot == "0925":
        items = (doc.get("payload") or {}).get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and not isinstance(item.get("recap_risk"), dict):
                    item["recap_risk"] = _default_recap_risk()
    return doc


def save_intraday_slot(data_dir: Path, day: str, slot: str, payload: dict) -> Path:
    path = intraday_slot_path(data_dir, day, slot)
    atomic_json(path, payload)
    return path


def get_intraday_slot_view(data_dir: Path, day: str, slot: str) -> dict:
    """只读读取指定日期与时点槽，永不触发重算或网络拉取。"""
    iso = date.fromisoformat(day).isoformat()
    slot_doc = load_intraday_slot(data_dir, iso, slot)
    eye = market_eye.load_snapshot(data_dir, iso, slot)
    if slot_doc is None:
        return {
            "date": iso,
            "slot": slot,
            "status": "waiting",
            "market_eye": eye,
            "decision": None,
            "payload": None,
        }
    return {
        "date": iso,
        "slot": slot,
        "status": "ready",
        "market_eye": eye or slot_doc.get("market_eye"),
        "decision": slot_doc.get("decision"),
        "payload": slot_doc.get("payload"),
        "generated_at": slot_doc.get("generated_at"),
    }


def _finite(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _instrument_meta(repo, data_dir: Path) -> tuple[set[str], dict[str, str]]:
    """读取最新证券维表中的 ST/退市警示标的集合与名称映射。"""
    df = None
    if hasattr(repo, "get_instruments") and callable(repo.get_instruments):
        try:
            inst = repo.get_instruments()
            if inst is not None and not inst.is_empty():
                df = inst
        except Exception:  # noqa: BLE001 - 维表缓存不可用时退回磁盘只读扫描
            df = None
    if df is None:
        inst_dir = data_dir / "instruments"
        files = sorted(inst_dir.glob("*.parquet")) if inst_dir.is_dir() else []
        if files:
            try:
                df = pl.read_parquet(files)
            except (OSError, pl.exceptions.PolarsError):
                df = None
    if df is None or df.is_empty() or "symbol" not in df.columns:
        return set(), {}
    if "as_of" in df.columns:
        df = df.sort("as_of")
    df = df.unique(subset=["symbol"], keep="last")
    st_symbols: set[str] = set()
    name_map: dict[str, str] = {}
    cols = [c for c in ("symbol", "name", "is_st") if c in df.columns]
    for row in df.select(cols).iter_rows(named=True):
        sym = row.get("symbol")
        if not sym:
            continue
        name = row.get("name")
        if isinstance(name, str) and name.strip():
            name_map[sym] = name
        if row.get("is_st") is True or is_risk_warning_name(name):
            st_symbols.add(sym)
    return st_symbols, name_map


def _prior_trade_dates(data_dir: Path, day_str: str, *, limit: int = 80) -> list[str]:
    cal = trading_day.calendar_status(data_dir)
    days = sorted({str(d)[:10] for d in (cal.get("days") or []) if str(d)[:10] < day_str})
    if len(days) < limit:
        enriched_dir = data_dir / "kline_daily_enriched"
        bound = days[0] if days else day_str
        if enriched_dir.is_dir():
            extra: list[str] = []
            for p in enriched_dir.glob("date=*"):
                iso = p.name.removeprefix("date=")
                if iso < bound:
                    try:
                        extra.append(date.fromisoformat(iso).isoformat())
                    except ValueError:
                        continue
            days = sorted(set(days) | set(extra))
    if not days:
        days = sorted({e["date"] for e in EveningReportStore(data_dir).dates() if e["date"] < day_str})
    return days[-limit:]


def _previous_trade_date(data_dir: Path, day_str: str) -> str | None:
    days = _prior_trade_dates(data_dir, day_str, limit=1)
    return days[-1] if days else None


def _scan_formal_enriched(
    repo,
    data_dir: Path,
    dates: list[date],
    *,
    symbols: list[str] | None = None,
    columns: list[str] | None = None,
) -> pl.DataFrame:
    """只读读取指定日期列表的正式日级 enriched（quote_ts 为空的持久化列）。"""
    if not dates:
        return pl.DataFrame()
    enriched_dir = data_dir / "kline_daily_enriched"
    start, end = min(dates), max(dates)
    parts = (
        _partition_files_in_range(enriched_dir, start, end, symbols=symbols, dates=dates)
        if enriched_dir.is_dir() else []
    )
    if parts:
        try:
            pred = pl.col("date").is_in(dates)
            if symbols:
                pred = pred & pl.col("symbol").is_in(symbols)
            lf = _scan_kline_files(parts, pred, time_column="date")
            schema_names = set(lf.collect_schema().names())
            if "quote_ts" in schema_names:
                lf = lf.filter(pl.col("quote_ts").is_null())
            if columns:
                keep = [c for c in dict.fromkeys(["symbol", "date", *columns]) if c in schema_names]
                lf = lf.select(keep)
            return guarded_collect(lf)
        except (OSError, pl.exceptions.PolarsError):
            logger.warning("读取 kline_daily_enriched 失败: %s..%s", start, end, exc_info=True)
            return pl.DataFrame()
    if hasattr(repo, "get_enriched_range") and callable(repo.get_enriched_range):
        try:
            df = repo.get_enriched_range(start, end, symbols=symbols, columns=columns, refresh=False)
            if df is not None and not df.is_empty():
                df = df.filter(pl.col("date").is_in(dates))
                if "quote_ts" in df.columns:
                    df = df.filter(pl.col("quote_ts").is_null())
                return df
        except (OSError, pl.exceptions.PolarsError):
            logger.warning("通过 repo 读取 enriched 历史失败: %s..%s", start, end, exc_info=True)
            return pl.DataFrame()
    return pl.DataFrame()


def _prev_limit_context(
    repo,
    data_dir: Path,
    prior_days: list[str],
    st_symbols: set[str],
) -> tuple[set[str], set[str], dict[str, dict]]:
    """从 D-3..D-1 正式日级 enriched 读取昨涨停集合、近3日>=2板观察池与 D-1 明细。"""
    if not prior_days:
        return set(), set(), {}
    lookback_days = [date.fromisoformat(d) for d in prior_days[-3:]]
    prev_d = lookback_days[-1]
    cols = ["symbol", "date", "low", "close", "volume", "amount", "raw_close", "raw_high", "raw_low", "consecutive_limit_ups", "quote_ts"]
    frame = _scan_formal_enriched(repo, data_dir, lookback_days, columns=cols)
    if frame.is_empty():
        return set(), set(), {}
    prev_lu: set[str] = set()
    recent_ge2: set[str] = set()
    d1_rows: dict[str, dict] = {}
    for row in frame.iter_rows(named=True):
        sym = row.get("symbol")
        if not sym or sym.endswith(".BJ") or sym in st_symbols or is_risk_warning_name(row.get("name")):
            continue
        vol = _finite(row.get("volume"))
        rc = _finite(row.get("raw_close", row.get("close")))
        if (vol is not None and vol <= 0) or rc is None or rc <= 0:
            continue
        consec = row.get("consecutive_limit_ups")
        row_d = row.get("date")
        if row_d == prev_d:
            d1_rows[sym] = row
            if consec is not None and int(consec) >= 1:
                prev_lu.add(sym)
        if consec is not None and int(consec) >= 2:
            recent_ge2.add(sym)
    return prev_lu, recent_ge2, d1_rows


def _prev_limit_up_symbols(repo, prev_day: str) -> set[str]:
    """从本地 D-1 enriched 行情读取非 ST 昨涨停标的集合。"""
    data_dir = repo.store.data_dir
    st_symbols, _ = _instrument_meta(repo, data_dir)
    prev_lu, _, _ = _prev_limit_context(repo, data_dir, [prev_day], st_symbols)
    return prev_lu


def _auction_sentiment(
    auction_frame: pl.DataFrame,
    prev_lu: set[str],
    day: date,
    *,
    nuclear_watch: set[str] | None = None,
    ge3_prev: set[str] | None = None,
    st_symbols: set[str] | None = None,
) -> dict:
    """基于 09:25 竞价快照统计实时跌停、有效非ST家数、昨涨停溢价/红盘/大面与核按钮。"""
    watch = prev_lu | (nuclear_watch or set())
    ge3_set = ge3_prev or set()
    if auction_frame.is_empty():
        return {
            "active_non_st": None,
            "limit_down": None,
            "prev_lu_valid": 0,
            "prev_lu_red_rate": None,
            "prev_lu_big_loss_rate": None,
            "nuclear_button_count": 0,
            "nuclear_ge3_ratio": None,
            "prev_lu_auction_premium": None,
        }
    gaps: list[float] = []
    active_non_st = limit_down = red = big_loss = nuclear = nuclear_ge3 = 0
    for row in auction_frame.iter_rows(named=True):
        sym = row.get("symbol")
        if not sym or sym.endswith(".BJ") or (st_symbols and sym in st_symbols) or is_risk_warning_name(row.get("name")):
            continue
        ap = _finite(row.get("auction_price"))
        pc = _finite(row.get("prev_close"))
        if ap is None or ap <= 0 or pc is None or pc <= 0:
            continue
        active_non_st += 1
        lp_dn = limit_price(pc, price_limit_pct(sym, day, is_risk_warning=False), up=False)
        is_ld = ap <= lp_dn + 1e-4
        if is_ld:
            limit_down += 1
        gap = _finite(row.get("open_gap_pct"))
        if gap is None:
            gap = ap / pc - 1.0
        if sym in prev_lu:
            gaps.append(gap)
            if gap > 0:
                red += 1
            if gap <= -0.05:
                big_loss += 1
        if sym in watch and is_ld:
            nuclear += 1
            if sym in ge3_set:
                nuclear_ge3 += 1
    valid = len(gaps)
    return {
        "active_non_st": active_non_st if active_non_st > 0 else None,
        "limit_down": limit_down,
        "prev_lu_valid": valid,
        "prev_lu_red_rate": round(red / valid, 4) if valid else None,
        "prev_lu_big_loss_rate": round(big_loss / valid, 4) if valid else None,
        "nuclear_button_count": nuclear,
        "nuclear_ge3_ratio": round(nuclear_ge3 / nuclear, 4) if nuclear > 0 else None,
        "prev_lu_auction_premium": round(median(gaps), 4) if valid else None,
    }


def _grade_plan_auction(row: dict, quote: dict | None, day: date) -> dict:
    """对照前日晚报计划为单个标的做 09:25 竞价分级。"""
    obs = row.get("observation") or {}
    plan = obs.get("next_day_plan") or {}
    pool_id = (obs.get("pool") or {}).get("id")
    stop_price = _finite(plan.get("stop_price"))
    support_price = _finite(plan.get("support_price"))
    base = {
        "symbol": row["symbol"],
        "name": row.get("name") or row["symbol"],
        "pool": pool_id,
        "branch_name": (obs.get("primary_branch") or {}).get("name"),
        "support_price": support_price,
        "stop_price": stop_price,
    }
    if not quote:
        return {**base, "grade": "停牌或无竞价", "action": "skip", "open_gap_pct": None, "auction_price": None}
    gap = _finite(quote.get("open_gap_pct"))
    ap = _finite(quote.get("auction_price"))
    vol_ratio = _finite(quote.get("auction_vol_ratio"))
    abn = obs.get("abnormal_move") or {}
    board = obs.get("board") or ("chinext" if row["symbol"].startswith(("300", "301", "302", "688", "689")) else "main")
    headroom = abn.get("next_day_headroom")
    if not isinstance(headroom, dict) and isinstance(abn.get("state"), dict) and ap and ap > 0:
        headroom = project_next_day_headroom(
            abn["state"], day, ap, ap, symbol=row["symbol"],
            is_risk_warning=is_risk_warning_name(row.get("name")),
        )
    from app.services.evening_report_tracks import headroom_tight as _is_headroom_tight

    headroom_alert = _is_headroom_tight({"next_day_headroom": headroom}, board)
    if not headroom_alert and isinstance(headroom, dict) and headroom.get("status") == "known":
        pct_left = _finite(headroom.get("severe_headroom_pct"))
        if pct_left is not None and gap is not None and gap > 0 and (pct_left - gap) <= 0.02:
            headroom_alert = True

    if headroom_alert and gap is not None and gap >= 0.02:
        grade, action = "竞价触碰异动预警", "caution"
    elif (gap is not None and gap < -0.03) or (stop_price is not None and ap is not None and ap < stop_price):
        grade, action = "大幅低开破位放弃", "abandon"
    elif gap is not None and gap > 0.03:
        grade, action = "大幅高开防追高", "chase_guard"
    else:
        grade, action = "竞价达标", "qualified"
    return {
        **base,
        "grade": grade,
        "action": action,
        "open_gap_pct": round(gap, 4) if gap is not None else None,
        "auction_price": round(ap, 2) if ap is not None else None,
        "auction_vol_ratio": round(vol_ratio, 2) if vol_ratio is not None else None,
    }


def _dispatch_brief(title: str, subtitle: str, body: str, event_type: str, meta: dict) -> None:
    """复用现有 webhook_adapter 与用户推送偏好，软失败不阻断主流程。"""
    try:
        from app.services import preferences, webhook_adapter

        channels = preferences.get_review_push_channels()
        if not channels:
            return
        for ch in channels:
            if ch == "feishu":
                url = preferences.get_feishu_webhook_url()
                if url:
                    webhook_adapter.send_feishu_card(url, title, subtitle, body, preferences.get_feishu_webhook_secret())
            elif ch == "wecom":
                url = preferences.get_wecom_webhook_url()
                if url:
                    webhook_adapter.send_wecom_markdown(url, title, f"**{subtitle}**\n\n{body}")
            elif ch == "custom":
                url = preferences.get_custom_webhook_url()
                if url:
                    webhook_adapter.send_custom(url, title, body, event_type, meta)
    except Exception:  # noqa: BLE001 - 通知推送失败不阻断盘中槽落盘
        logger.warning("晚报盘中槽简报推送失败: %s", title, exc_info=True)


_NEGATIVE_BRANCH_TAGS = frozenset({"主线证伪降级轮动", "一波流套利"})


def _default_recap_risk() -> dict:
    return {"branch_falsified": False, "stock_warned": False, "tags": []}


def _load_prev_recap_risk_context(data_dir: Path, prev_day: str | None) -> dict:
    """只读读取前一日四步复盘归档，提取负向分支与负向个股预警索引。"""
    empty = {"all_s3_ids": set(), "neg_by_id": {}, "neg_by_name": {}, "warned_syms": set()}
    if not prev_day:
        return empty
    try:
        from app.services import recap_pipeline

        archive = recap_pipeline.get_archive(data_dir, prev_day)
    except Exception:  # noqa: BLE001 - 复盘归档读取失败优雅降级为空风险
        logger.warning("读取前一日复盘归档失败(%s)", prev_day, exc_info=True)
        return empty
    if not isinstance(archive, dict):
        return empty
    stages = archive.get("stages") or {}
    all_s3_ids: set[str] = set()
    neg_by_id: dict[str, str] = {}
    neg_by_name: dict[str, str] = {}
    s3 = stages.get("branch_verdict")
    if isinstance(s3, dict) and s3.get("status") == "done" and isinstance(s3.get("output"), dict):
        for bv in s3["output"].get("branch_verdicts") or []:
            if not isinstance(bv, dict):
                continue
            sid = str(bv.get("sector_id") or "").strip()
            sname = str(bv.get("sector_name") or "").strip()
            tag = str(bv.get("tag") or "").strip()
            if sid:
                all_s3_ids.add(sid)
            if tag in _NEGATIVE_BRANCH_TAGS:
                if sid:
                    neg_by_id[sid] = tag
                if sname:
                    neg_by_name[sname] = tag
    warned_syms: set[str] = set()
    s4 = stages.get("core_expectation")
    if isinstance(s4, dict) and s4.get("status") == "done" and isinstance(s4.get("output"), dict):
        for sw in s4["output"].get("stock_warnings") or []:
            if not isinstance(sw, dict):
                continue
            sym = str(sw.get("symbol") or "").strip().upper()
            polarity = str(sw.get("polarity") or "negative_warning").strip()
            if sym and polarity == "negative_warning":
                warned_syms.add(sym)
    return {
        "all_s3_ids": all_s3_ids,
        "neg_by_id": neg_by_id,
        "neg_by_name": neg_by_name,
        "warned_syms": warned_syms,
    }


def _load_symbol_concepts(data_dir: Path, prev_day: str | None, symbols: set[str]) -> dict[str, list[tuple[str, str]]]:
    """为无 primary_branch 的独立 W/S 标的只读提取前一日展示概念 (sector_id, sector_name)。"""
    if not prev_day or not symbols:
        return {}
    out: dict[str, list[tuple[str, str]]] = {}
    ready = EveningReportStore(data_dir).readiness(prev_day)
    if isinstance(ready, dict) and ready.get("complete") is True:
        for obs in ready.get("classifications") or []:
            if obs.get("kind") != "concept":
                continue
            for m in obs.get("memberships") or []:
                sym = str(m.get("symbol") or "").strip().upper()
                if sym in symbols:
                    sid = str(m.get("sector_id") or "").strip()
                    sname = str(m.get("sector_name") or "").strip()
                    if sid or sname:
                        out.setdefault(sym, []).append((sid, sname))
        if out:
            return out
    try:
        from app.services.ext_data import clone_ext_config
        from app.services.ext_presets import get_preset
        from app.tickflow.sector_review_reader import SectorReviewReader

        preset = get_preset("ext_gn_ths")
        if preset is None:
            return out
        prev_d = date.fromisoformat(prev_day)
        reader = SectorReviewReader(data_dir)
        cls_df, _ = reader.classification_with_date(
            clone_ext_config(preset, mode="timeseries"), "所属概念", prev_d,
        )
        if cls_df is None or cls_df.is_empty():
            cls_df = reader.classification(preset, "所属概念", prev_d)
        if cls_df is not None and not cls_df.is_empty() and {"symbol", "所属概念"} <= set(cls_df.columns):
            sub = cls_df.filter(pl.col("symbol").is_in(sorted(symbols)))
            for sym, raw_labels in sub.select("symbol", "所属概念").iter_rows():
                sym_u = str(sym or "").strip().upper()
                if not sym_u:
                    continue
                for raw in str(raw_labels or "").replace("；", ";").split(";"):
                    label = raw.strip()
                    if label:
                        out.setdefault(sym_u, []).append((label, label))
    except Exception:  # noqa: BLE001 - 概念表缺失按空概念优雅降级
        logger.debug("读取独立股展示概念失败(%s)", prev_day, exc_info=True)
    return out


def _extract_record_concepts(row: dict, fallback_map: dict[str, list[tuple[str, str]]]) -> list[tuple[str, str]]:
    obs = row.get("observation") or {}
    raw_list = obs.get("display_concepts") or obs.get("concepts") or row.get("concepts")
    if isinstance(raw_list, list) and raw_list:
        parsed: list[tuple[str, str]] = []
        for item in raw_list:
            if isinstance(item, dict):
                sid = str(item.get("id") or item.get("sector_id") or "").strip()
                sname = str(item.get("name") or item.get("sector_name") or "").strip()
                if sid or sname:
                    parsed.append((sid, sname))
            elif isinstance(item, str) and item.strip():
                parsed.append(("", item.strip()))
        if parsed:
            return parsed
    return fallback_map.get(str(row.get("symbol") or "").strip().upper(), [])


def _compute_recap_risk(row: dict, recap_ctx: dict, symbol_concepts: dict[str, list[tuple[str, str]]]) -> dict:
    """按 §4.2(1) 精确派生每只计划股的 recap_risk。"""
    sym = str(row.get("symbol") or "").strip().upper()
    stock_warned = sym in recap_ctx["warned_syms"]
    branch_falsified = False
    tags: list[str] = []
    all_s3_ids = recap_ctx["all_s3_ids"]
    neg_by_id = recap_ctx["neg_by_id"]
    neg_by_name = recap_ctx["neg_by_name"]

    obs = row.get("observation") or {}
    pb = obs.get("primary_branch")
    if isinstance(pb, dict) and (pb.get("id") or pb.get("name")):
        pb_id = str(pb.get("id") or "").strip()
        pb_name = str(pb.get("name") or "").strip()
        matched_tag = None
        if pb_id and pb_id in neg_by_id:
            matched_tag = neg_by_id[pb_id]
        elif pb_name and (not pb_id or pb_id not in all_s3_ids) and pb_name in neg_by_name:
            matched_tag = neg_by_name[pb_name]
        if matched_tag:
            branch_falsified = True
            tags.append(matched_tag)
    else:
        concepts = _extract_record_concepts(row, symbol_concepts)
        if concepts:
            matched_tags: list[str] = []
            all_negative = True
            for cid, cname in concepts:
                hit = None
                if cid and cid in neg_by_id:
                    hit = neg_by_id[cid]
                elif cname and (not cid or cid not in all_s3_ids) and cname in neg_by_name:
                    hit = neg_by_name[cname]
                if hit is None:
                    all_negative = False
                    break
                if hit not in matched_tags:
                    matched_tags.append(hit)
            if all_negative and matched_tags:
                branch_falsified = True
                tags.extend(matched_tags)
    if stock_warned:
        tags.append("stock_negative_warning")
    return {"branch_falsified": branch_falsified, "stock_warned": stock_warned, "tags": tags}


def resolve_recap_risk_map(
    data_dir: Path,
    prev_day: str | None,
    *,
    report: dict | None = None,
    extra_symbols: set[str] | None = None,
) -> dict[str, dict]:
    """只读从前一日复盘归档解析计划股与候选股的 recap_risk（不依赖 09:25 槽）。"""
    recap_ctx = _load_prev_recap_risk_context(data_dir, prev_day)
    if not (recap_ctx["neg_by_id"] or recap_ctx["neg_by_name"] or recap_ctx["warned_syms"]):
        return {}
    rows_by_sym: dict[str, dict] = {}
    for rec in (report or {}).get("records") or []:
        sym = str(rec.get("symbol") or "").strip().upper()
        if sym:
            rows_by_sym[sym] = rec
    for raw_sym in extra_symbols or ():
        sym = str(raw_sym or "").strip().upper()
        if sym and sym not in rows_by_sym:
            rows_by_sym[sym] = {"symbol": sym, "observation": {}}
    if not rows_by_sym:
        return {}
    no_pb_syms = {
        sym for sym, row in rows_by_sym.items()
        if not ((row.get("observation") or {}).get("primary_branch"))
    }
    symbol_concepts = (
        _load_symbol_concepts(data_dir, prev_day, no_pb_syms)
        if (no_pb_syms and (recap_ctx["neg_by_id"] or recap_ctx["neg_by_name"]))
        else {}
    )
    return {
        sym: _compute_recap_risk(row, recap_ctx, symbol_concepts)
        for sym, row in rows_by_sym.items()
    }


def _extract_index_gaps(auction_frame: pl.DataFrame, index_quotes: dict | None) -> tuple[float | None, float | None]:
    if isinstance(index_quotes, dict):
        sh = _finite(index_quotes.get("sh_gap", index_quotes.get("000001.SH")))
        cyb = _finite(index_quotes.get("cyb_gap", index_quotes.get("399006.SZ")))
        if sh is not None or cyb is not None:
            return sh, cyb
    if auction_frame.is_empty():
        return None, None
    sub = auction_frame.filter(pl.col("symbol").is_in(["000001.SH", "399006.SZ"]))
    gaps = {r["symbol"]: _finite(r.get("open_gap_pct")) for r in sub.iter_rows(named=True)}
    return gaps.get("000001.SH"), gaps.get("399006.SZ")


def build_0925_slot(
    repo,
    day: date,
    auction_frame: pl.DataFrame,
    *,
    index_quotes: dict | None = None,
    report: dict | None = None,
    send_brief: bool = True,
) -> dict:
    """生成 09:25 盘前网关快照，落地 intraday_slots 与 market_eye，并同步托管买入监控与前日复盘风险。"""
    data_dir = repo.store.data_dir
    day_str = day.isoformat()
    st_symbols, _ = _instrument_meta(repo, data_dir)
    prior_days = _prior_trade_dates(data_dir, day_str, limit=5)
    previous = prior_days[-1] if prior_days else None
    prev_eye = market_eye.load_snapshot(data_dir, previous, "close") if previous else None
    if report is None and previous:
        report = EveningReportStore(data_dir).get(previous, view=False)

    prev_lu, recent_ge2, d1_rows = _prev_limit_context(repo, data_dir, prior_days, st_symbols)
    ge3_prev = {
        sym for sym, row in d1_rows.items()
        if row.get("consecutive_limit_ups") is not None and int(row["consecutive_limit_ups"]) >= 3
    }
    auc_sent = _auction_sentiment(
        auction_frame,
        prev_lu,
        day,
        nuclear_watch=prev_lu | recent_ge2,
        ge3_prev=ge3_prev,
        st_symbols=st_symbols,
    )
    sh_gap, cyb_gap = _extract_index_gaps(auction_frame, index_quotes)
    prev_sent = (prev_eye or {}).get("sentiment") or {}
    prev_breadth = (prev_eye or {}).get("breadth") or {}
    limit_up_median_20d = prev_sent.get("limit_up_median_20d")
    auc_active = auc_sent.get("active_non_st")
    live_active_non_st = (
        auc_active
        if (auc_active is not None and auc_active >= 1000)
        else (prev_breadth.get("active_non_st") or auc_active)
    )
    snapshot = {
        "version": market_eye.VERSION,
        "trade_date": day_str,
        "slot": "0925",
        "generated_at": cn_now().isoformat(),
        "previous_trade_date": previous,
        "index_waves": (prev_eye or {}).get("index_waves") or {},
        "index_context": (prev_eye or {}).get("index_context"),
        "breadth": {
            "state": prev_breadth.get("state") or "unavailable",
            "active_non_st": live_active_non_st,
        },
        "sentiment": {
            "phase": prev_sent.get("phase") or "unknown",
            "sentiment_state": prev_sent.get("sentiment_state"),
            "limit_up": prev_sent.get("limit_up"),
            "limit_up_median_20d": limit_up_median_20d,
            "limit_down": auc_sent["limit_down"],
            "loss_effect_trend": prev_sent.get("loss_effect_trend") or "unknown",
            "low_board_touched_count": prev_sent.get("low_board_touched_count"),
            "low_board_seal_rate": prev_sent.get("low_board_seal_rate"),
            "prev_lu_valid": auc_sent["prev_lu_valid"],
            "prev_lu_red_rate": auc_sent["prev_lu_red_rate"],
            "prev_lu_big_loss_rate": auc_sent["prev_lu_big_loss_rate"],
            "nuclear_button_count": auc_sent["nuclear_button_count"],
            "nuclear_ge3_ratio": auc_sent["nuclear_ge3_ratio"],
            "prev_lu_auction_premium": auc_sent["prev_lu_auction_premium"],
        },
        "auction": {
            "sh_gap": sh_gap,
            "cyb_gap": cyb_gap,
            "prev_lu_auction_premium": auc_sent["prev_lu_auction_premium"],
            "prev_lu_valid": auc_sent["prev_lu_valid"],
        },
    }
    decision = evening_report_mindset.evaluate_mindset(
        snapshot,
        limit_up_median_20d=limit_up_median_20d,
    )

    quote_map = {r["symbol"]: r for r in auction_frame.iter_rows(named=True)} if not auction_frame.is_empty() else {}
    tradable_rows = [row for row in (report or {}).get("records", []) if _is_tradable_record(row)]
    recap_ctx = _load_prev_recap_risk_context(data_dir, previous)
    no_pb_syms = {
        str(row["symbol"]).strip().upper()
        for row in tradable_rows
        if not ((row.get("observation") or {}).get("primary_branch"))
    }
    symbol_concepts = _load_symbol_concepts(data_dir, previous, no_pb_syms) if (no_pb_syms and (recap_ctx["neg_by_id"] or recap_ctx["neg_by_name"])) else {}
    graded = [
        {
            **_grade_plan_auction(row, quote_map.get(row["symbol"]), day),
            "recap_risk": _compute_recap_risk(row, recap_ctx, symbol_concepts),
        }
        for row in tradable_rows
    ]

    gate_changed = evening_report_monitor.apply_0925_gate(data_dir, day_str, decision, graded)
    monitor_suspended = bool(gate_changed and (decision.get("pre_ok") is False or decision.get("no_open") is True))

    market_eye.save_snapshot(data_dir, snapshot)
    doc = {
        "version": INTRADAY_VERSION,
        "date": day_str,
        "slot": "0925",
        "generated_at": snapshot["generated_at"],
        "previous_trade_date": previous,
        "market_eye": snapshot,
        "decision": decision,
        "payload": {
            "previous_trade_date": previous,
            "report_available": report is not None,
            "monitor_suspended": monitor_suspended,
            "items": graded,
            "summary": {
                "total": len(graded),
                "qualified": sum(1 for x in graded if x["action"] == "qualified"),
                "chase_guard": sum(1 for x in graded if x["action"] == "chase_guard"),
                "abandon": sum(1 for x in graded if x["action"] == "abandon"),
                "caution": sum(1 for x in graded if x["action"] == "caution"),
            },
        },
    }
    save_intraday_slot(data_dir, day_str, "0925", doc)
    publish_data_update(data_dir, ["evening_intraday_slot"])
    if send_brief:
        gate = "通过" if decision.get("pre_ok") is True else ("熔断禁止开仓" if decision.get("pre_ok") is False else "待核验")
        subtitle = f"{day_str} 09:25 · 盘前闸门:{gate} · 仓位上限:{round(decision['position_cap'] * 100)}%"
        lines = [f"- 决策原因：{decision.get('reason')}", f"- 晚报计划标的：{len(graded)} 只（达标 {doc['payload']['summary']['qualified']}）"]
        if monitor_suspended:
            lines.append("- 已自动暂停今日托管 A 池进攻监控（止损规则维持运行）")
        _dispatch_brief("晚报 09:25 盘前网关", subtitle, "\n".join(lines), "evening_0925", {"date": day_str, "pre_ok": decision.get("pre_ok")})
    return doc


def _row_limit_flags(row: dict, sym: str, day: date) -> tuple[bool, bool]:
    sig_up = row.get("signal_limit_up")
    sig_dn = row.get("signal_limit_down")
    if isinstance(sig_up, bool) and isinstance(sig_dn, bool):
        return sig_up, sig_dn
    rc = _finite(row.get("raw_close", row.get("close")))
    c_qfq = _finite(row.get("close", rc))
    pc = _finite(row.get("prev_close"))
    if rc is None or rc <= 0 or pc is None or pc <= 0:
        return sig_up is True, sig_dn is True
    pc_raw = pc / (c_qfq / rc) if (c_qfq and rc > 0) else pc
    lp_pct = price_limit_pct(sym, day, is_risk_warning=False)
    is_up = sig_up is True if isinstance(sig_up, bool) else rc >= limit_price(pc_raw, lp_pct, up=True) - 1e-4
    is_dn = sig_dn is True if isinstance(sig_dn, bool) else rc <= limit_price(pc_raw, lp_pct, up=False) + 1e-4
    return is_up, is_dn


def _live_market_stats(
    live_frame: pl.DataFrame,
    prev_lu: set[str],
    day: date,
    *,
    nuclear_watch: set[str] | None = None,
    d1_rows: dict[str, dict] | None = None,
    st_symbols: set[str] | None = None,
) -> tuple[dict, dict]:
    """基于 14:30 内存实时快照计算盘中宽度与情绪事实（零网络调用）。"""
    watch = prev_lu | (nuclear_watch or set())
    d1_map = d1_rows or {}
    up = total = active_non_st = lu = ld = above_ma20 = ma20_valid = 0
    prev_gaps: list[float] = []
    prev_red = prev_big_loss = nuclear = nuclear_ge3 = low_touched = low_sealed = 0
    has_ma20 = "ma20" in live_frame.columns
    for row in live_frame.iter_rows(named=True):
        sym = row.get("symbol")
        if not sym or sym.endswith(".BJ"):
            continue
        rc = _finite(row.get("raw_close", row.get("close")))
        c_qfq = _finite(row.get("close", rc))
        pc = _finite(row.get("prev_close"))
        pct = _finite(row.get("change_pct"))
        if pct is None:
            if c_qfq is not None and pc is not None and pc > 0:
                pct = c_qfq / pc - 1.0
            elif rc is not None and pc is not None and pc > 0:
                pct = rc / pc - 1.0
            else:
                continue
        vol = _finite(row.get("volume"))
        if vol is not None and vol <= 0 and abs(pct) < 1e-9:
            continue
        total += 1
        if pct > 0:
            up += 1
        if has_ma20:
            m20 = _finite(row.get("ma20"))
            if m20 and m20 > 0 and c_qfq is not None:
                ma20_valid += 1
                if c_qfq >= m20:
                    above_ma20 += 1
        st = (bool(st_symbols) and sym in st_symbols) or is_risk_warning_name(row.get("name"))
        if not st:
            active_non_st += 1
            is_lu, is_ld = _row_limit_flags(row, sym, day)
            if is_lu:
                lu += 1
            if is_ld:
                ld += 1
            d1_consec = int((d1_map.get(sym) or {}).get("consecutive_limit_ups") or 0)
            rh = _finite(row.get("raw_high", row.get("high")))
            if d1_consec < 2 and rc is not None and rc > 0 and rh is not None and pc is not None and pc > 0:
                pc_raw = pc / (c_qfq / rc) if (c_qfq and rc > 0) else pc
                lp_up = limit_price(pc_raw, price_limit_pct(sym, day, is_risk_warning=False), up=True)
                if is_lu or rh >= lp_up - 1e-4:
                    low_touched += 1
                    if is_lu:
                        low_sealed += 1
            if sym in prev_lu:
                prev_gaps.append(pct)
                if pct > 0:
                    prev_red += 1
                h_qfq = _finite(row.get("high", row.get("raw_high")))
                if c_qfq is not None and h_qfq is not None and h_qfq > 0:
                    drop = (1.0 - c_qfq / h_qfq) >= 0.12 - 1e-12
                elif rc is not None and rh is not None and rh > 0:
                    drop = (1.0 - rc / rh) >= 0.12 - 1e-12
                else:
                    drop = False
                if pct <= -0.07 + 1e-12 or drop:
                    prev_big_loss += 1
            if sym in watch and is_ld:
                nuclear += 1
                if d1_consec >= 3:
                    nuclear_ge3 += 1
    up_pct = round(up / total * 100, 2) if total else None
    above_pct = round(above_ma20 / ma20_valid * 100, 2) if ma20_valid else None
    state = "unavailable"
    if up_pct is not None:
        state = "strong" if up_pct >= 65 else "lean_strong" if up_pct >= 52 else "range" if up_pct >= 40 else "lean_weak" if up_pct >= 28 else "weak"
    valid = len(prev_gaps)
    breadth = {
        "state": state,
        "up_pct": up_pct,
        "above_ma20_pct": above_pct,
        "active_non_st": active_non_st if active_non_st > 0 else None,
    }
    sent = {
        "limit_up": lu,
        "limit_down": ld,
        "prev_lu_valid": valid,
        "prev_lu_red_rate": round(prev_red / valid, 4) if valid else None,
        "prev_lu_big_loss_rate": round(prev_big_loss / valid, 4) if valid else None,
        "nuclear_button_count": nuclear,
        "nuclear_ge3_ratio": round(nuclear_ge3 / nuclear, 4) if nuclear > 0 else None,
        "low_board_touched_count": low_touched,
        "low_board_seal_rate": round(low_sealed / low_touched, 4) if low_touched > 0 else None,
        "prev_lu_premium": round(median(prev_gaps), 4) if valid else None,
    }
    return breadth, sent


def _compute_live_index_context_1430(
    data_dir: Path,
    prior_days: list[str],
    quote_service,
    live_frame: pl.DataFrame,
    prev_eye: dict | None,
) -> dict:
    """零网络现算 14:30 双指数是否站上 MA5（基于内存指数实时快照 + 最近 4 个正式收盘日）。"""
    base = dict((prev_eye or {}).get("index_context") or market_eye._empty_index_context())
    live_idx: dict[str, float] = {}
    if quote_service is not None and hasattr(quote_service, "get_index_quotes"):
        try:
            idx_df = quote_service.get_index_quotes(["000001.SH", "399006.SZ"])
            if idx_df is not None and not idx_df.is_empty():
                for r in idx_df.iter_rows(named=True):
                    val = _finite(r.get("close", r.get("last_price")))
                    if r.get("symbol") in ("000001.SH", "399006.SZ") and val and val > 0:
                        live_idx[str(r["symbol"])] = val
        except Exception:  # noqa: BLE001 - 实时指数缓存异常时回退前值
            logger.debug("14:30 读取实时指数缓存失败", exc_info=True)
    if len(live_idx) < 2 and not live_frame.is_empty() and "symbol" in live_frame.columns:
        sub = live_frame.filter(pl.col("symbol").is_in(["000001.SH", "399006.SZ"]))
        for r in sub.iter_rows(named=True):
            sym = str(r.get("symbol") or "")
            val = _finite(r.get("raw_close", r.get("close")))
            if sym and sym not in live_idx and val and val > 0:
                live_idx[sym] = val
    if not live_idx or len(prior_days) < 4:
        return base
    prev4 = [date.fromisoformat(d) for d in prior_days[-4:]]
    idx_dir = data_dir / "kline_index_daily"
    parts = _partition_files_in_range(idx_dir, min(prev4), max(prev4), dates=prev4) if idx_dir.is_dir() else []
    if not parts:
        return base
    try:
        lf = _scan_kline_files(
            parts,
            pl.col("date").is_in(prev4) & pl.col("symbol").is_in(list(live_idx)),
            time_column="date",
        )
        if "quote_ts" in lf.collect_schema().names():
            lf = lf.filter(pl.col("quote_ts").is_null())
        hist = guarded_collect(lf.select("symbol", "date", "close")).unique(["symbol", "date"], keep="last")
    except (OSError, pl.exceptions.PolarsError):
        return base
    for code, field in (("000001.SH", "sh_above_ma5"), ("399006.SZ", "cyb_above_ma5")):
        cur = live_idx.get(code)
        if cur is None:
            continue
        closes = [
            float(v) for v in hist.filter(pl.col("symbol") == code)["close"].to_list()
            if _finite(v) and float(v) > 0
        ]
        if len(closes) == 4:
            ma5 = (sum(closes) + cur) / 5.0
            base[field] = bool(cur >= ma5 - 1e-12)
    return base


def _close_position(row: dict) -> float | None:
    rc = _finite(row.get("raw_close", row.get("close")))
    rh = _finite(row.get("raw_high", row.get("high")))
    rl = _finite(row.get("raw_low", row.get("low")))
    if rc is None or rh is None or rl is None or rh < rl:
        return None
    return 1.0 if rh == rl else (rc - rl) / (rh - rl)


def _resolve_vwap_map(live_map: dict[str, dict], symbols: list[str], day: date, repo) -> dict[str, float]:
    """优先使用快照成交额/成交量（元 / 手*100）计算原始价 VWAP，缺失时回退本地当日分钟线。"""
    vwap_map: dict[str, float] = {}
    need_minute: list[str] = []
    for sym in symbols:
        row = live_map.get(sym) or {}
        vwap = _finite(row.get("vwap"))
        if vwap is not None and vwap > 0:
            vwap_map[sym] = vwap
            continue
        amt = _finite(row.get("amount"))
        vol = _finite(row.get("volume"))
        if amt is not None and amt > 0 and vol is not None and vol > 0:
            vwap_map[sym] = amt / (vol * 100.0)
        else:
            need_minute.append(sym)
    if need_minute and repo is not None and hasattr(repo, "get_minute_batch") and callable(repo.get_minute_batch):
        try:
            m_df = repo.get_minute_batch(need_minute, day, adjust=False)
            if m_df is not None and not m_df.is_empty() and {"symbol", "volume", "amount"} <= set(m_df.columns):
                agg = (
                    m_df.filter((pl.col("volume") > 0) & (pl.col("amount") > 0))
                    .group_by("symbol")
                    .agg(pl.col("amount").sum().alias("_amt"), pl.col("volume").sum().alias("_vol"))
                )
                for r in agg.iter_rows(named=True):
                    if r["_vol"] and r["_vol"] > 0 and r["_amt"] and r["_amt"] > 0:
                        vwap_map[r["symbol"]] = float(r["_amt"]) / (float(r["_vol"]) * 100.0)
        except Exception:  # noqa: BLE001 - 分钟回退失败时不阻断 14:30 快照
            logger.warning("14:30 分钟 VWAP 回退失败", exc_info=True)
    return vwap_map


_VOL_SCALE_1430 = 240.0 / 210.0


def _gem_pre_check(
    row: dict | None,
    d1: dict | None,
    sym: str,
    day: date,
) -> tuple[float, float, float, float, float, float, float, float] | None:
    """D-1 首板/非一字 + D 日 14:30 等效全天量比(240/210)/涨跌幅/守MA5 快速前置过滤。"""
    if not row or not d1 or is_risk_warning_name(row.get("name")):
        return None
    is_lu, is_ld = _row_limit_flags(row, sym, day)
    rc = _finite(row.get("raw_close", row.get("close")))
    rl = _finite(row.get("raw_low", row.get("low")))
    c_qfq = _finite(row.get("close", rc))
    l_qfq = _finite(row.get("low", rl))
    ma5 = _finite(row.get("ma5"))
    pc = _finite(row.get("prev_close"))
    vol_d = _finite(row.get("volume"))
    vol_d_equiv = vol_d * _VOL_SCALE_1430 if vol_d is not None else None
    cpos = _close_position(row)
    chg = _finite(row.get("change_pct"))
    if chg is None:
        chg = (c_qfq / pc - 1.0) if (c_qfq is not None and pc and pc > 0) else None
    if rc is None or rl is None:
        return None
    checked = evening_report_gem_washout.check_washout_today_and_d1(
        d1,
        close_qfq=c_qfq,
        low_qfq=l_qfq,
        ma5=ma5,
        chg=chg,
        cpos=cpos,
        vol_d=vol_d_equiv,
        is_limit_up=is_lu,
        is_limit_down=is_ld,
        require_d1_signal_limit_up=False,
    )
    if checked is None:
        return None
    vol_prev, d1_amt, vol_ratio_d1 = checked
    return rc, float(rl), float(c_qfq), float(ma5), float(cpos), vol_ratio_d1, vol_prev, d1_amt


def _abnormal_blocked_1430(
    data_dir: Path,
    prior_days: list[str],
    day_str: str,
    syms: list[str],
    pre: dict[str, tuple[float, float, float, float, float, float, float, float]],
) -> set[str]:
    """基于截至 D-1 的异动状态机与 D 日 14:30 点时价推演次日严异空间，拦截受限标的。"""
    if not syms or not prior_days:
        return set()
    try:
        cal_days = trading_day.calendar_status(data_dir).get("days") or []
        next_day_str = next((str(d)[:10] for d in cal_days if str(d)[:10] > day_str), None)
        states = abnormal_moves.daily_states(data_dir, prior_days, [(s, "") for s in syms]) or {}
    except Exception:  # noqa: BLE001 - 历史异动状态不可用时不阻断 14:30 候选筛选
        logger.debug("14:30 创业板洗盘轨异动空间校验跳过", exc_info=True)
        return set()
    blocked: set[str] = set()
    for sym in syms:
        pair = states.get(sym)
        if not pair:
            continue
        state, prev_res = pair
        if isinstance(prev_res, dict) and (
            prev_res.get("status") == "severe_triggered"
            or prev_res.get("key_monitoring") is True
            or (isinstance(prev_res.get("key_monitoring"), dict) and prev_res["key_monitoring"].get("active") is True)
        ):
            blocked.add(sym)
            continue
        if state is None:
            continue
        rc, _, c_qfq, *_ = pre[sym]
        est_state = copy.deepcopy(state)
        est_res = _advance_abnormal(est_state, day_str, c_qfq, est_state.prev_index, None, estimate=False)
        if isinstance(est_res, dict) and (
            est_res.get("status") == "severe_triggered"
            or est_res.get("key_monitoring") is True
            or (isinstance(est_res.get("key_monitoring"), dict) and est_res["key_monitoring"].get("active") is True)
        ):
            blocked.add(sym)
            continue
        hd = project_next_day_headroom(
            est_state, next_day_str, c_qfq, rc, symbol=sym, is_risk_warning=False,
        )
        if _is_headroom_tight({"next_day_headroom": hd}, "chinext"):
            blocked.add(sym)
    return blocked


def select_gem_washout_1430(
    live_map: dict[str, dict],
    prev_lu: set[str],
    mainline_excluded: set[str],
    *,
    day: date | None,
    repo,
    prior_days: list[str],
    d1_rows: dict[str, dict],
    st_symbols: set[str],
    name_map: dict[str, str],
) -> list[dict]:
    """14:30 点时创业板首板洗盘轨共享选择器（实盘 14:30 槽与 tail_1430 回测严格同源）。"""
    if day is None or repo is None or len(prior_days) < 22:
        return []
    pre: dict[str, tuple[float, float, float, float, float, float, float, float]] = {}
    for sym in sorted(prev_lu):
        if not _GEM_RE.match(sym) or sym in mainline_excluded or sym in st_symbols:
            continue
        checked = _gem_pre_check(live_map.get(sym), d1_rows.get(sym), sym, day)
        if checked is not None:
            pre[sym] = checked
    if not pre:
        return []
    vwap_map = _resolve_vwap_map(live_map, list(pre), day, repo)
    syms = [s for s, vals in pre.items() if (vw := vwap_map.get(s)) is None or vals[0] >= vw * 0.99 - 1e-12]
    if not syms:
        return []
    data_dir, day_str, prev_day = repo.store.data_dir, day.isoformat(), prior_days[-1]
    hist_dates = [date.fromisoformat(d) for d in prior_days[-62:-1]]
    hist_df = _scan_formal_enriched(repo, data_dir, hist_dates, symbols=syms, columns=["symbol", "date", "close", "volume", "amount", "quote_ts"])
    hist_by_sym: dict[str, dict[str, dict]] = {s: {prev_day: d1_rows[s]} for s in syms}
    for hr in hist_df.iter_rows(named=True):
        hs, hd, hv = hr.get("symbol"), hr.get("date"), _finite(hr.get("volume"))
        if hs in hist_by_sym and hd is not None and (hv is None or hv > 0):
            hist_by_sym[hs][hd.isoformat()] = hr
    micro_map = limit_up_micro.load_limit_up_micro(data_dir, [prev_day])
    dump_set, _ = dragon_tiger_seats.high_dump_symbols_for_day(data_dir, prev_day, as_of=prev_day, calendar=[*prior_days, day_str])
    fin_map = evening_report_risk_screen.screen_financial_risks(
        data_dir, day_str, [{"symbol": s, "name": live_map[s].get("name") or name_map.get(s), "board": "chinext"} for s in syms],
    )
    abn_blocked = _abnormal_blocked_1430(data_dir, prior_days, day_str, syms, pre)
    ranked: list[tuple[tuple[float, float, float, str], dict]] = []
    d2_day, d22_day = prior_days[-2], prior_days[-22]
    d62_day = prior_days[-62] if len(prior_days) >= 62 else None
    for sym in syms:
        if (fin_map.get(sym) or {}).get("excluded") is True or sym in dump_set or sym in abn_blocked:
            continue
        sym_rows = hist_by_sym[sym]
        rc, low_1430, c_qfq, ma5, cpos, vol_ratio_d1, _, d1_amt = pre[sym]
        amts_5 = [a for d in prior_days[-5:] if (a := _finite((sym_rows.get(d) or {}).get("amount"))) and a > 0]
        prior_20 = [a for d in prior_days[-21:-1] if (a := _finite((sym_rows.get(d) or {}).get("amount"))) and a > 0]
        c_d2 = _finite((sym_rows.get(d2_day) or {}).get("close"))
        c_d22 = _finite((sym_rows.get(d22_day) or {}).get("close"))
        c_d62 = _finite((sym_rows.get(d62_day) or {}).get("close")) if d62_day is not None else None
        scored = evening_report_gem_washout.score_washout_history(
            d1_amt=d1_amt,
            amts_5=amts_5,
            prior_20_amts=prior_20,
            vol_ratio_d1=vol_ratio_d1,
            cpos=cpos,
            c_d2=c_d2,
            c_d22=c_d22,
            c_d62=c_d62,
            micro_row=micro_map.get((sym, prev_day)),
            close_qfq=c_qfq,
            ma5=ma5,
        )
        if scored is None:
            continue
        factor = rc / c_qfq if c_qfq > 0 else 1.0
        support_raw = ma5 * factor
        d1_low_qfq = _finite((d1_rows.get(sym) or {}).get("low"))
        d1_low_raw = (
            d1_low_qfq * factor
            if d1_low_qfq is not None and d1_low_qfq > 0
            else _finite((d1_rows.get(sym) or {}).get("raw_low"))
        )
        stop_price, _, _ = dip_stop_price(
            support_raw,
            {
                "MA5下方3%": support_raw * 0.97,
                "D-1首板最低价": d1_low_raw,
                "D日最低价下方1%": low_1430 * 0.99,
            },
            floor_ratio=0.93,
        )
        vw = vwap_map.get(sym)
        price_floor = max(stop_price, vw * 0.99) if (vw is not None and vw > 0) else stop_price
        if rc < price_floor - 1e-12:
            continue
        ranked.append(((-scored["purity"], scored["vol_ratio_d1"], scored["abs_dist_ma5"], sym), {
            "symbol": sym, "name": live_map[sym].get("name") or name_map.get(sym) or sym, "track": "gem_washout",
            "price": round(rc, 2), "ma5": round(ma5, 2), "low_1430": round(low_1430, 2),
            "close_position": round(cpos, 3),
            "vol_ratio_d1": round(scored["vol_ratio_d1"], 3), "purity_score": scored["purity"],
            "vwap": round(vw, 2) if vw is not None else None, "vwap_checked": vw is not None and vw > 0,
            "support_price": round(support_raw, 2), "stop_price": round(stop_price, 2),
        }))
    ranked.sort(key=lambda item: item[0])
    return [row for _, row in ranked[:evening_report_gem_washout.MAX_QUOTA]]


_select_gem_washout_1430 = select_gem_washout_1430


def _screen_1430_candidates(
    live_frame: pl.DataFrame,
    prev_lu: set[str],
    report: dict | None,
    *,
    day: date | None = None,
    repo=None,
    prior_days: list[str] | None = None,
    d1_rows: dict[str, dict] | None = None,
    st_symbols: set[str] | None = None,
    name_map: dict[str, str] | None = None,
    decision: dict | None = None,
    blocked_0925: set[str] | None = None,
    recap_ctx: dict | None = None,
    symbol_concepts: dict[str, list[tuple[str, str]]] | None = None,
) -> tuple[list[dict], list[dict]]:
    """14:30 两类尾盘先手确认：W 轨创业板首板次日缩量企稳 + B/S(T0) 贴线企稳。"""
    live_map = {r["symbol"]: r for r in live_frame.iter_rows(named=True)} if not live_frame.is_empty() else {}
    open_tracks = (decision or {}).get("open_tracks") or {}
    mainline_excluded = {
        rec["symbol"] for rec in (report or {}).get("records", [])
        if rec.get("selected") and ((rec.get("observation") or {}).get("pool") or {}).get("id") in ("A", "B", "C")
    }
    allow_gem = bool(open_tracks.get("gem_washout")) if decision is not None else True
    gem_hits = (
        _select_gem_washout_1430(
            live_map, prev_lu, mainline_excluded, day=day, repo=repo, prior_days=prior_days or [],
            d1_rows=d1_rows or {}, st_symbols=st_symbols or set(), name_map=name_map or {},
        )
        if allow_gem else []
    )

    st_set = st_symbols or set()
    blocked_set = blocked_0925 or set()
    names = name_map or {}
    allowed_b = set(open_tracks.get("mainline_B") or ())
    allow_slow_t0 = "T0" in (open_tracks.get("slow_climb") or ())
    candidates: list[tuple[dict, str, dict, float, float]] = []
    for rec in (report or {}).get("records", []):
        if not rec.get("selected"):
            continue
        obs = rec.get("observation") or {}
        pool_id = (obs.get("pool") or {}).get("id")
        if pool_id not in ("B", "S"):
            continue
        if pool_id == "S":
            if (obs.get("slow_climb") or {}).get("grade") != "T0" or (decision is not None and not allow_slow_t0):
                continue
        elif decision is not None:
            niche_id = (obs.get("niche") or {}).get("id")
            if not allowed_b or (niche_id and niche_id not in allowed_b):
                continue
        sym = rec["symbol"]
        if sym in st_set or sym in blocked_set:
            continue
        plan = obs.get("next_day_plan") or {}
        support, stop = _finite(plan.get("support_price")), _finite(plan.get("stop_price"))
        row = live_map.get(sym)
        if not row or support is None or stop is None or is_risk_warning_name(row.get("name")):
            continue
        vol = _finite(row.get("volume"))
        if vol is not None and vol <= 0:
            continue
        candidates.append((rec, pool_id, row, support, stop))

    vwap_map = _resolve_vwap_map(live_map, [c[0]["symbol"] for c in candidates], day, repo) if (candidates and day is not None) else {}
    pullback_hits: list[dict] = []
    for rec, pool_id, row, support, stop in candidates:
        sym = rec["symbol"]
        obs = rec.get("observation") or {}
        rc = _finite(row.get("raw_close", row.get("close")))
        rh = _finite(row.get("raw_high", row.get("high")))
        rl = _finite(row.get("raw_low", row.get("low")))
        vw = vwap_map.get(sym)
        if not confirm_tail_1430_pullback_entry(rc, rh, rl, vw, support, stop):
            continue
        cpos = _close_position(row)
        item = {
            "symbol": sym,
            "name": rec.get("name") or row.get("name") or names.get(sym) or sym,
            "pool": pool_id,
            "track": "slow_climb" if pool_id == "S" else "mainline_B",
            "branch_name": (obs.get("primary_branch") or {}).get("name"),
            "price": round(float(rc), 2),
            "support_price": round(support, 2),
            "stop_price": round(stop, 2),
            "vwap": round(vw, 2) if vw is not None else None,
            "close_position": round(float(cpos if cpos is not None else 0.5), 3),
        }
        if recap_ctx is not None:
            item["recap_risk"] = _compute_recap_risk(rec, recap_ctx, symbol_concepts or {})
        pullback_hits.append(item)
    pullback_hits.sort(key=lambda item: (-item["close_position"], item["symbol"]))
    if recap_ctx is not None and gem_hits:
        for item in gem_hits:
            item["recap_risk"] = _compute_recap_risk({"symbol": item["symbol"], "observation": {}}, recap_ctx, symbol_concepts or {})
    return gem_hits[:3], pullback_hits[:8]


def build_1430_slot(
    repo,
    quote_service,
    day: date,
    *,
    live_frame: pl.DataFrame | None = None,
    report: dict | None = None,
    send_brief: bool = True,
) -> dict | None:
    """14:30 尾盘先手窗口：只消费内存实时快照，落盘至 intraday_slots 与 market_eye，绝不触碰 reports/。"""
    data_dir = repo.store.data_dir
    day_str = day.isoformat()
    if live_frame is None:
        if quote_service is None:
            return None
        try:
            enriched, snap_day = quote_service.get_enriched_today()
        except Exception:  # noqa: BLE001 - 实时快照读取失败时不阻塞轮询
            logger.warning("14:30 实时快照不可用", exc_info=True)
            return None
        if snap_day != day or enriched is None or enriched.is_empty():
            return None
        live_frame = enriched
    if live_frame.is_empty():
        return None

    st_symbols, name_map = _instrument_meta(repo, data_dir)
    prior_days = _prior_trade_dates(data_dir, day_str, limit=65)
    previous = prior_days[-1] if prior_days else ((report or {}).get("trade_date") or None)
    prev_eye = market_eye.load_snapshot(data_dir, previous, "close") if previous else None
    if report is None and previous:
        report = EveningReportStore(data_dir).get(previous, view=False)

    prev_lu, recent_ge2, d1_rows = _prev_limit_context(repo, data_dir, prior_days, st_symbols)
    breadth, live_sent = _live_market_stats(
        live_frame,
        prev_lu,
        day,
        nuclear_watch=prev_lu | recent_ge2,
        d1_rows=d1_rows,
        st_symbols=st_symbols,
    )
    live_index_ctx = _compute_live_index_context_1430(data_dir, prior_days, quote_service, live_frame, prev_eye)
    prev_sent = (prev_eye or {}).get("sentiment") or {}
    limit_up_median_20d = prev_sent.get("limit_up_median_20d")
    snapshot = {
        "version": market_eye.VERSION,
        "trade_date": day_str,
        "slot": "1430",
        "generated_at": cn_now().isoformat(),
        "previous_trade_date": previous,
        "index_waves": (prev_eye or {}).get("index_waves") or {},
        "index_context": live_index_ctx,
        "breadth": breadth,
        "sentiment": {
            "phase": prev_sent.get("phase") or "unknown",
            "sentiment_state": prev_sent.get("sentiment_state"),
            "limit_up_median_20d": limit_up_median_20d,
            "loss_effect_trend": prev_sent.get("loss_effect_trend") or "unknown",
            **live_sent,
        },
    }
    decision = evening_report_mindset.evaluate_mindset(
        snapshot,
        limit_up_median_20d=limit_up_median_20d,
    )
    allow_screen = decision.get("pre_ok") is not False and not decision.get("no_open")
    slot_0925 = load_intraday_slot(data_dir, day_str, "0925")
    blocked_0925 = {
        str(item["symbol"])
        for item in ((slot_0925 or {}).get("payload") or {}).get("items", [])
        if item.get("symbol") and item.get("action") in evening_report_monitor.NEGATIVE_0925_ACTIONS
    }
    recap_ctx = _load_prev_recap_risk_context(data_dir, previous)
    cand_syms_for_concepts = set(prev_lu) | {
        str(rec["symbol"]).strip().upper()
        for rec in (report or {}).get("records", [])
        if rec.get("symbol") and not ((rec.get("observation") or {}).get("primary_branch"))
    }
    symbol_concepts = (
        _load_symbol_concepts(data_dir, previous, cand_syms_for_concepts)
        if (cand_syms_for_concepts and (recap_ctx["neg_by_id"] or recap_ctx["neg_by_name"]))
        else {}
    )
    gem_hits, pullback_hits = (
        _screen_1430_candidates(
            live_frame, prev_lu, report,
            day=day, repo=repo, prior_days=prior_days, d1_rows=d1_rows,
            st_symbols=st_symbols, name_map=name_map, decision=decision,
            blocked_0925=blocked_0925, recap_ctx=recap_ctx, symbol_concepts=symbol_concepts,
        )
        if allow_screen else ([], [])
    )

    market_eye.save_snapshot(data_dir, snapshot)
    doc = {
        "version": INTRADAY_VERSION,
        "date": day_str,
        "slot": "1430",
        "generated_at": snapshot["generated_at"],
        "previous_trade_date": previous,
        "market_eye": snapshot,
        "decision": decision,
        "payload": {
            "previous_trade_date": previous,
            "open_allowed": allow_screen,
            "gem_washout_candidates": gem_hits,
            "pullback_candidates": pullback_hits,
            "summary": {
                "gem_washout_count": len(gem_hits),
                "pullback_count": len(pullback_hits),
            },
        },
    }
    save_intraday_slot(data_dir, day_str, "1430", doc)
    publish_data_update(data_dir, ["evening_intraday_slot"])
    if allow_screen and (data_dir / "auth" / "auth.sqlite3").is_file():
        try:
            from app.strategy import paper_auto

            live_prices = {
                str(r["symbol"]): float(px)
                for r in live_frame.iter_rows(named=True)
                if r.get("symbol") and (px := _finite(r.get("raw_close", r.get("close")))) and px > 0
            }
            if live_prices:
                paper_auto.execute_evening_1430_for_all_accounts(
                    data_dir, day, live_prices, slot_1430=doc, slot_0925=slot_0925, report=report,
                )
        except Exception:  # noqa: BLE001 - 14:30 模拟盘尾盘跟单异常不得影响 14:30 槽落盘
            logger.warning("14:30 晚报模拟盘尾盘跟单执行失败", exc_info=True)
    if send_brief:
        subtitle = f"{day_str} 14:30 · 仓位上限:{round(decision['position_cap'] * 100)}%"
        lines = [
            f"- 盘中环境：{decision.get('cycle_tier')}（{decision.get('reason')}）",
            f"- W 轨尾盘确认：{len(gem_hits)} 只；B/S(T0) 贴线确认：{len(pullback_hits)} 只",
        ]
        _dispatch_brief("晚报 14:30 尾盘确认", subtitle, "\n".join(lines), "evening_1430", {"date": day_str})
    return doc


def run_scheduled_1430(repo) -> None:
    """交易日 14:30:05 定时执行尾盘先手窗口，幂等防重复。"""
    now = cn_now()
    root = repo.store.data_dir
    if trading_day.is_trading_day(now, data_dir=root) is not True:
        return
    if intraday_slot_path(root, now.date().isoformat(), "1430").exists():
        return
    try:
        from app.jobs import daily_pipeline

        app_state = daily_pipeline._get_app_state()
        quote_service = getattr(app_state, "quote_service", None) if app_state is not None else None
        build_1430_slot(repo, quote_service, now.date())
    except Exception:  # noqa: BLE001 - 定时 14:30 异常不中断调度器
        logger.warning("定时 14:30 尾盘先手窗口执行失败", exc_info=True)
