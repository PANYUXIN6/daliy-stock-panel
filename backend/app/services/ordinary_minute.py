"""普通分时后台采集：自选、启用监控标的与核心指数共用持久化结果。"""
from __future__ import annotations

import logging
import threading
import time as time_mod
from contextlib import nullcontext
from datetime import date, datetime, time

from app.market_time import CN_TZ, cn_now, cn_today, in_continuous_session
from app.services import (
    kline_sync,
    minute_adjust,
    preferences,
    recap_minutes,
    trading_day,
    watchlist,
)
from app.services.index_const import CORE_INDEX_SYMBOLS
from app.strategy import monitor_rules
from app.tickflow.capabilities import Cap
from app.tickflow.rate_limits import resolve_limit

logger = logging.getLogger(__name__)
MINUTE_COLLECTION_LOCK = threading.Lock()
MINUTE_TABLES = {"stock": "kline_minute", "etf": "kline_etf_minute", "index": "kline_index_minute"}


def minute_allowed(capset) -> bool:
    """是否有分钟K权限 (TickFlow Pro+ 或 custom minute 源)。"""
    if capset.has(Cap.KLINE_MINUTE_BATCH):
        return True
    provider = preferences.get_minute_data_provider()
    return kline_sync._resolve_minute_provider(provider) is not None


def _evening_report_pool_symbols(data_dir, today: str) -> set[str]:
    """只读读取最新已发布 v5 晚报的次日/当日可交易池（A / B / W / S-T0）。"""
    from app.services import evening_report_monitor
    from app.services.evening_report_rules import is_tradable_record
    from app.services.evening_report_store import EveningReportStore

    try:
        store = EveningReportStore(data_dir)
        latest_day = store.latest_published_date(today)
        if not latest_day:
            return set()
        report = store.get(latest_day, view=False)
        if not report:
            return set()
        trade_date = report.get("trade_date") or latest_day
        next_trade_date = report.get("next_trade_date")
        if not next_trade_date and trade_date:
            cal_path = data_dir / "calendar" / "trading_days.json"
            if cal_path.is_file():
                next_trade_date = evening_report_monitor._next_session(
                    data_dir, trade_date, cal_path.stat().st_mtime_ns,
                )
        if next_trade_date != today and trade_date != today:
            return set()
        return {
            str(row["symbol"])
            for row in (report.get("records") or [])
            if row.get("symbol") and is_tradable_record(row)
        }
    except Exception:  # noqa: BLE001 - 晚报只读失败不阻塞普通分钟采集
        logger.warning("普通分钟池读取晚报可交易股失败", exc_info=True)
        return set()


def _prev_day_gem_first_board_symbols(repo, data_dir, today: str) -> set[str]:
    """读取上一已收盘交易日（D-1）正式 enriched 中的非 ST 300/301 首板涨停股。"""
    import polars as pl

    from app.price_limits import is_risk_warning_name
    from app.services import evening_report_intraday

    try:
        prev_day = evening_report_intraday._previous_trade_date(data_dir, today)
        if not prev_day:
            return set()
        prev_d = date.fromisoformat(prev_day)
        st_symbols, _ = evening_report_intraday._instrument_meta(repo, data_dir)
        frame = evening_report_intraday._scan_formal_enriched(
            repo,
            data_dir,
            [prev_d],
            columns=["symbol", "date", "volume", "raw_close", "close", "consecutive_limit_ups", "quote_ts"],
        )
        if frame.is_empty() or "consecutive_limit_ups" not in frame.columns:
            return set()
        sub = frame.filter(
            pl.col("symbol").str.starts_with("300") | pl.col("symbol").str.starts_with("301")
        ).filter(pl.col("consecutive_limit_ups") == 1)
        out: set[str] = set()
        for row in sub.iter_rows(named=True):
            sym = row.get("symbol")
            if not sym or sym in st_symbols or is_risk_warning_name(row.get("name")):
                continue
            vol = row.get("volume")
            rc = row.get("raw_close", row.get("close"))
            if (vol is not None and float(vol) <= 0) or rc is None or float(rc) <= 0:
                continue
            out.add(str(sym))
        return out
    except Exception:  # noqa: BLE001 - 上一交易日首板读取失败不阻塞普通分钟采集
        logger.warning("普通分钟池读取 D-1 创业板首板失败", exc_info=True)
        return set()


def _paper_evening_stop_symbols(data_dir) -> set[str]:
    """在当前 user_scope 内只读收集带有 evening_stop_price 的未平仓持仓标的。"""
    from app.strategy import paper

    out: set[str] = set()
    try:
        for account_id in paper.list_account_ids(data_dir):
            for sym, pos in paper.load_positions(data_dir, account_id).items():
                if (pos.get("qty") or 0) > 0 and pos.get("evening_stop_price") is not None:
                    out.add(str(sym))
    except Exception:  # noqa: BLE001 - 单用户模拟盘持仓异常记日志跳过，不阻塞分钟采集
        logger.warning("普通分钟池读取用户模拟盘晚报止损持仓失败", exc_info=True)
    return out


def collection_pool(repo) -> dict[str, list[str]]:
    """只依据共享工作区配置选池，不接受浏览行为添加订阅。"""
    from contextlib import suppress

    data_dir = repo.store.data_dir
    symbols = set(CORE_INDEX_SYMBOLS)
    from app.services.auth import AuthError, get_store
    from app.services.evening_report_monitor import active_on
    from app.services.user_context import UserContext, user_scope

    today = cn_today().isoformat()
    symbols.update(_evening_report_pool_symbols(data_dir, today))
    symbols.update(_prev_day_gem_first_board_symbols(repo, data_dir, today))
    for user in get_store(data_dir).list_active_users():
        if user.get("deletion_pending") or not user.get("is_active", True):
            continue
        with suppress(AuthError), user_scope(UserContext(user['id'], user['role'], data_dir)):
            symbols.update(row["symbol"] for row in watchlist.list_symbols())
            for rule in monitor_rules.load_all(data_dir):
                if rule.get("managed_by") and not active_on(rule, data_dir, today):
                    continue
                if rule.get("enabled", True) and monitor_rules.runtime_rule_allowed(rule, user['role']):
                    symbols.update(rule.get("symbols", []))
            symbols.update(_paper_evening_stop_symbols(data_dir))
    from app.services.etf_flow import enabled_symbols

    board_etfs = set(enabled_symbols(data_dir))
    groups = {asset: [] for asset in MINUTE_TABLES}
    for symbol in sorted(symbols - board_etfs):
        groups[repo.resolve_asset_type(symbol)].append(symbol)
    groups["etf"] = sorted(set(groups["etf"]) | board_etfs)
    return groups


def collect_minutes(repo, capset, groups: dict[str, list[str]], start: datetime, end: datetime, on_progress=None, *, should_collect=None) -> int:
    """按资产与provider路由采集并写现有分钟分区；仅在写盘阶段持采集锁。"""
    import polars as pl

    from app.jobs.daily_pipeline import _refresh_single_view
    from app.services.shared_runtime import publish_data_update

    raw_basis = minute_adjust.minute_basis_is_raw(repo.store.data_dir)
    limits = resolve_limit(capset, Cap.KLINE_MINUTE_BATCH, default_batch=100, default_rpm=30, default_rpm_when_unset=False)
    total = 0
    for asset, symbols in groups.items():
        if not symbols:
            continue
        if should_collect is not None and not should_collect():
            break
        def progress(cur, count, segment="", asset=asset):
            if on_progress:
                on_progress("sync_minute", int(95 * cur / max(count, 1)), f"{asset} 分钟K {cur}/{count} {segment}")
        if on_progress:
            on_progress("sync_minute", 0, f"获取 {len(symbols)} 只{asset}分钟K…")
        df = kline_sync.sync_minute_batch(
            symbols, start_time=start, end_time=end, asset_type=asset,
            batch_size=limits.batch, rpm=limits.rpm,
            raw_basis=True if asset == "index" else raw_basis,
            on_chunk_done=progress,
        )
        if df.is_empty():
            continue
        # 源可能返回更宽的历史；只写入此次显式请求的标的和北京墙钟区间。
        df = df.filter(
            pl.col("symbol").is_in(symbols)
            & pl.col("datetime").is_between(start.replace(tzinfo=None), end.replace(tzinfo=None))
        )
        if df.is_empty():
            continue
        with MINUTE_COLLECTION_LOCK, repo._write_lock:
            total += kline_sync._write_minute_partition(df, repo.store.data_dir / MINUTE_TABLES[asset])
            _refresh_single_view(repo, MINUTE_TABLES[asset])
    if total:
        publish_data_update(repo.store.data_dir, ["minute"])
    return total


def format_index_minute_summary(result: dict) -> str:
    """按 (指数, 交易日) 组数格式化核心指数分钟核验与补采摘要。"""
    status = result.get("status")
    if status == "skipped":
        return f"核心指数分钟数据：已跳过（{result.get('reason') or '分钟能力不可用'}）"
    if status == "error":
        reason = result.get("reason") or "未知错误"
        if (result.get("expected_pairs") or 0) > 0 or (result.get("repaired_pairs") or 0) > 0:
            return (
                f"核心指数分钟数据：应核验 {result.get('expected_pairs', 0)} 组，"
                f"原有完整 {result.get('initially_complete', 0)} 组，"
                f"补齐 {result.get('repaired_pairs', 0)} 组，"
                f"仍缺 {result.get('still_missing', 0)} 组（部分异常：{reason}）"
            )
        return f"核心指数分钟数据：核验异常（{reason}），已降级放行"
    base = (
        f"核心指数分钟数据：应核验 {result['expected_pairs']} 组，"
        f"原有完整 {result['initially_complete']} 组，"
        f"补齐 {result['repaired_pairs']} 组，"
        f"仍缺 {result['still_missing']} 组"
    )
    notes: list[str] = []
    if result.get("timed_out"):
        notes.append("时间预算耗尽")
    if result.get("reason"):
        notes.append(f"部分异常：{result['reason']}")
    if notes:
        return f"{base}（{'；'.join(notes)}）"
    return base


def _backfill_core_index_day(
    repo,
    day_str: str,
    day_symbols: list[str],
    bars: dict,
    limits,
    *,
    deadline: float,
    check_cancel,
    current_gaps: dict[tuple[str, str], str],
) -> tuple[int, bool]:
    """补采单日缺失核心指数分钟：写前按单一权威验真，通过后整组原子替换。"""
    import polars as pl

    check_cancel()
    remaining = deadline - time_mod.monotonic()
    if remaining <= 0:
        return 0, True

    day_date = date.fromisoformat(day_str)
    start_dt = datetime.combine(day_date, time(9, 30), tzinfo=CN_TZ)
    end_dt = datetime.combine(day_date, time(15, 0), tzinfo=CN_TZ)
    try:
        df = kline_sync.sync_minute_batch(
            day_symbols,
            start_time=start_dt,
            end_time=end_dt,
            asset_type="index",
            batch_size=limits.batch,
            rpm=limits.rpm,
            raw_basis=True,
            timeout_s=remaining,
            check_cancel=check_cancel,
        )
    except kline_sync.SDKCallTimeoutError as exc:
        logger.warning("核心指数分钟补采 %s 超时 (%s)，中止剩余补采", day_str, exc)
        return 0, True
    except Exception as exc:  # noqa: BLE001 — 采集层非阻塞，单日拉取异常记录告警并保留缺口
        logger.warning("核心指数分钟补采 %s 失败: %s", day_str, exc)
        return 0, False

    check_cancel()
    if deadline - time_mod.monotonic() <= 0:
        logger.warning("核心指数分钟补采 %s 返回时时间预算已耗尽，放弃写盘", day_str)
        return 0, True
    if (
        df.is_empty()
        or not {"symbol", "datetime"}.issubset(df.columns)
        or not isinstance(df.schema.get("datetime"), pl.Datetime)
    ):
        logger.warning("核心指数分钟补采 %s 返回空数据或缺少必要时间列，保留原分区", day_str)
        return 0, False

    day_df = df.filter(
        pl.col("symbol").is_in(day_symbols)
        & pl.col("datetime").is_not_null()
        & pl.col("datetime").is_between(start_dt.replace(tzinfo=None), end_dt.replace(tzinfo=None))
    )
    valid_pairs: list[tuple[str, date]] = []
    for sym in day_symbols:
        sess, reason = recap_minutes.verify_minute_day_frame(
            day_df, sym, day_str, bars.get((sym, day_str)), require_ohlcv=True,
        )
        if sess is not None and reason is None:
            valid_pairs.append((sym, day_date))
        else:
            gap_reason = reason or recap_minutes.GAP_INCOMPLETE_MINUTES
            current_gaps[(sym, day_str)] = gap_reason
            logger.warning(
                "核心指数分钟写前验收未通过 (%s %s: %s)，拒绝覆盖原分区",
                sym,
                day_str,
                gap_reason,
            )
    if not valid_pairs:
        return 0, False

    check_cancel()
    if deadline - time_mod.monotonic() <= 0:
        logger.warning("核心指数分钟写盘前预算耗尽 (%s)，放弃写盘", day_str)
        return 0, True

    write_lock = getattr(repo, "_write_lock", None)
    with MINUTE_COLLECTION_LOCK, (write_lock if write_lock is not None else nullcontext()):
        check_cancel()
        if deadline - time_mod.monotonic() <= 0:
            logger.warning("核心指数分钟持锁后预算耗尽 (%s)，放弃写盘", day_str)
            return 0, True
        replaced = kline_sync.replace_minute_partition_pairs(
            day_df,
            repo.store.data_dir / MINUTE_TABLES["index"],
            valid_pairs,
        )
    if replaced > 0:
        from app.services import job_runner

        job_runner.mark_index_minute_repaired()
    for sym, _ in valid_pairs:
        current_gaps.pop((sym, day_str), None)
    return replaced, False


def ensure_core_index_minutes(
    repo,
    capset,
    as_of: date | str,
    *,
    lookback_days: int = 6,
    budget_s: float = 120.0,
    on_progress=None,
    check_cancel=None,
) -> dict:
    """盘后核验并按共享预算补采最近 lookback_days 个确认交易日的四核心指数分钟 K。"""
    from app.jobs.daily_pipeline import _refresh_single_view
    from app.services.shared_runtime import publish_data_update

    as_of_date = date.fromisoformat(as_of) if isinstance(as_of, str) else as_of
    as_of_str = as_of_date.isoformat()
    cancel_fn = check_cancel or (lambda: None)

    def emit(pct: int, msg: str) -> None:
        if on_progress is not None:
            on_progress("sync_index_minute", pct, msg)

    cancel_fn()
    if not minute_allowed(capset):
        return {
            "status": "skipped",
            "as_of": as_of_str,
            "days": [],
            "expected_pairs": 0,
            "initially_complete": 0,
            "repaired_pairs": 0,
            "still_missing": 0,
            "timed_out": False,
            "gaps": [],
            "reason": "分钟能力不可用",
        }

    cal = trading_day.calendar_status(repo.store.data_dir)
    cal_days = sorted(
        str(d)[:10] for d in (cal.get("days") or []) if str(d)[:10] <= as_of_str
    )
    target_days = cal_days[-max(1, int(lookback_days)):]
    if not target_days:
        return {
            "status": "skipped",
            "as_of": as_of_str,
            "days": [],
            "expected_pairs": 0,
            "initially_complete": 0,
            "repaired_pairs": 0,
            "still_missing": 0,
            "timed_out": False,
            "gaps": [],
            "reason": "本地交易日历尚未就绪",
        }

    emit(0, f"核验最近 {len(target_days)} 个交易日核心指数分钟 K…")
    cancel_fn()
    inspection = recap_minutes.inspect_core_index_minutes(repo.store.data_dir, target_days)
    expected_pairs = len(CORE_INDEX_SYMBOLS) * len(target_days)
    initially_complete = len(inspection["valid"])
    bars = inspection["bars"]
    current_gaps: dict[tuple[str, str], str] = {
        (item["symbol"], item["date"]): item["reason"]
        for item in inspection["missing_pairs"]
    }

    if not current_gaps:
        result = {
            "status": "complete",
            "as_of": as_of_str,
            "days": target_days,
            "expected_pairs": expected_pairs,
            "initially_complete": initially_complete,
            "repaired_pairs": 0,
            "still_missing": 0,
            "timed_out": False,
            "gaps": [],
        }
        emit(100, format_index_minute_summary(result))
        return result

    fetch_by_day: dict[str, list[str]] = {}
    for day_str in target_days:
        for sym in CORE_INDEX_SYMBOLS:
            reason = current_gaps.get((sym, day_str))
            if reason is None:
                continue
            if reason == recap_minutes.GAP_MISSING_DAILY or (sym, day_str) not in bars:
                continue
            fetch_by_day.setdefault(day_str, []).append(sym)

    deadline = time_mod.monotonic() + max(0.0, float(budget_s))
    limits = resolve_limit(
        capset, Cap.KLINE_MINUTE_BATCH, default_batch=100, default_rpm=30, default_rpm_when_unset=False,
    )
    repaired_pairs = 0
    timed_out = False
    errors: list[str] = []
    days_desc = sorted(fetch_by_day.keys(), reverse=True)
    try:
        for idx, day_str in enumerate(days_desc):
            cancel_fn()
            if deadline - time_mod.monotonic() <= 0:
                timed_out = True
                logger.warning(
                    "核心指数分钟补采时间预算耗尽 (budget=%.1fs)，跳过剩余 %d 天",
                    budget_s,
                    len(days_desc) - idx,
                )
                break
            day_symbols = fetch_by_day[day_str]
            emit(
                int(90 * idx / max(len(days_desc), 1)),
                f"补采核心指数分钟 K {day_str}（{len(day_symbols)} 只）…",
            )
            try:
                replaced, day_timed_out = _backfill_core_index_day(
                    repo,
                    day_str,
                    day_symbols,
                    bars,
                    limits,
                    deadline=deadline,
                    check_cancel=cancel_fn,
                    current_gaps=current_gaps,
                )
            except Exception as exc:  # noqa: BLE001 — 单日异常（如写盘 OSError）保留已提交组数并降级记录，取消信号为 BaseException 继续向上传播
                logger.warning(
                    "核心指数分钟补采/写盘异常 (%s: %s)，已保留本轮已补齐 %d 组",
                    day_str,
                    exc,
                    repaired_pairs,
                    exc_info=True,
                )
                errors.append(f"{day_str}: {exc}")
                break
            repaired_pairs += replaced
            if day_timed_out:
                timed_out = True
                break
    finally:
        if repaired_pairs > 0:
            try:
                write_lock = getattr(repo, "_write_lock", None)
                with MINUTE_COLLECTION_LOCK, (write_lock if write_lock is not None else nullcontext()):
                    _refresh_single_view(repo, MINUTE_TABLES["index"])
                publish_data_update(repo.store.data_dir, ["minute"])
            except Exception as exc:  # noqa: BLE001 — 视图刷新/通知异常不抹掉已落盘计数
                logger.warning("核心指数分钟刷新视图或发布通知失败: %s", exc, exc_info=True)
                errors.append(f"refresh: {exc}")

    symbol_order = {sym: idx for idx, sym in enumerate(CORE_INDEX_SYMBOLS)}
    gaps_list = [
        {"symbol": sym, "date": day_str, "reason": reason}
        for (sym, day_str), reason in sorted(
            current_gaps.items(),
            key=lambda item: (item[0][1], symbol_order.get(item[0][0], 99)),
        )
    ]
    still_missing = len(gaps_list)
    result = {
        "status": "complete" if still_missing == 0 else "partial",
        "as_of": as_of_str,
        "days": target_days,
        "expected_pairs": expected_pairs,
        "initially_complete": initially_complete,
        "repaired_pairs": repaired_pairs,
        "still_missing": still_missing,
        "timed_out": timed_out,
        "gaps": gaps_list,
    }
    if errors:
        result["reason"] = "; ".join(errors)
    summary = format_index_minute_summary(result)
    if still_missing > 0 or timed_out or errors:
        logger.warning("%s；缺口明细: %s", summary, gaps_list)
    else:
        logger.info("%s", summary)
    emit(100, summary)
    return result


def sync_symbol_minutes(repo, capset, symbol: str, days: int, on_progress=None) -> dict:
    end = cn_now()
    calendar = trading_day.calendar_status(repo.store.data_dir)
    sessions = sorted(date.fromisoformat(day) for day in calendar.get("days", []) if day <= end.date().isoformat())
    if not sessions:
        raise ValueError("交易日历尚未就绪，无法确定分钟历史区间")
    start = datetime.combine(sessions[-days:][0], time(9, 30), tzinfo=end.tzinfo)
    rows = collect_minutes(repo, capset, {repo.resolve_asset_type(symbol): [symbol]}, start, end, on_progress)
    if on_progress:
        on_progress("done", 100, f"分钟K完成，写入 {rows} 行")
    return {"symbol": symbol, "rows": rows}


_SYMBOL_FETCH_GUARD = threading.Lock()
_SYMBOL_FETCH_LOCKS: dict[tuple[str, str, date], threading.Lock] = {}


def _symbol_fetch_lock(data_dir, symbol: str, trade_date: date) -> threading.Lock:
    key = (str(data_dir), symbol, trade_date)
    with _SYMBOL_FETCH_GUARD:
        lock = _SYMBOL_FETCH_LOCKS.get(key)
        if lock is None:
            if len(_SYMBOL_FETCH_LOCKS) > 512:
                # 清理已释放的旧锁，保持有界
                for k in [k for k, v in _SYMBOL_FETCH_LOCKS.items() if not v.locked()]:
                    _SYMBOL_FETCH_LOCKS.pop(k, None)
            lock = threading.Lock()
            _SYMBOL_FETCH_LOCKS[key] = lock
        return lock


def fetch_missing_symbol_minutes(repo, capset, symbol: str, trade_date: date, on_progress=None) -> dict:
    """显式补采一个标的的一天；同标的同日串行复用，全局 MINUTE_COLLECTION_LOCK 仅锁写盘。"""
    now = cn_now()
    if trade_date > now.date():
        raise ValueError("采集日期不能晚于今天")
    asset_type = repo.resolve_asset_type(symbol)
    with _symbol_fetch_lock(repo.store.data_dir, symbol, trade_date):
        existing = repo.get_minute(symbol, trade_date, asset_type=asset_type)
        if kline_sync.minute_session_covered(existing, symbol, trade_date, now):
            rows = existing.height
            reused = True
        else:
            start = datetime.combine(trade_date, time(9, 30), tzinfo=now.tzinfo)
            end = min(now, datetime.combine(trade_date, time(15), tzinfo=now.tzinfo))
            if end <= start:
                raise ValueError("尚未开盘，暂无可采集的分钟数据")
            collect_minutes(repo, capset, {asset_type: [symbol]}, start, end, on_progress)
            rows = repo.get_minute(symbol, trade_date, asset_type=asset_type).height
            reused = False
    if on_progress:
        message = f"已复用本地 {rows} 行分钟K" if reused else f"分钟K完成，写入 {rows} 行"
        on_progress("done", 100, message)
    return {"symbol": symbol, "date": trade_date.isoformat(), "rows": rows, "reused": reused}


class OrdinaryMinuteService:
    def __init__(self, repo, *, app_state):
        self._repo = repo
        self._app_state = app_state
        self._stop = threading.Event()
        self._thread = None
        self._last_update = None
        self._last_error = None

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ordinary-minute", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def status(self):
        return {"enabled": preferences.get_ordinary_minute_enabled(),
                "running": bool(self._thread and self._thread.is_alive()),
                "interval_s": 30, "last_update": self._last_update, "error": self._last_error}

    def run_round(self):
        from app.services.pipeline_jobs import job_store

        if not preferences.get_ordinary_minute_enabled():
            return 0
        now = cn_now()
        if not in_continuous_session(now) or trading_day.is_trading_day(now, data_dir=self._repo.store.data_dir) is not True:
            return 0
        if job_store.active_id() or not minute_allowed(self._app_state.capabilities):
            return 0
        # 网络取数不持 MINUTE_COLLECTION_LOCK；collect_minutes 仅在写盘阶段加锁，避免与全量分钟互相阻塞。
        groups = collection_pool(self._repo)
        full = getattr(self._app_state, "minute_refresh", None)
        full_status = full.status() if full is not None else {}
        if full_status.get("enabled") and full_status.get("running") and full.capability_ok():
            groups["stock"] = []
        start = datetime.combine(now.date(), time(9, 30), tzinfo=now.tzinfo)
        rows = collect_minutes(
            self._repo, self._app_state.capabilities, groups, start, now,
            should_collect=preferences.get_ordinary_minute_enabled,
        )
        self._last_update = now.isoformat()
        self._last_error = None
        return rows

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.run_round()
            except Exception as exc:
                self._last_error = str(exc)
                logger.exception("普通分时采集失败")
            self._stop.wait(30)
