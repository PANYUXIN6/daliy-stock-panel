"""早盘竞价的独立采集与按日只读看板。"""

from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl

from app.market_time import cn_now
from app.services import auction_quotes, preferences, trading_day, watchlist
from app.services.evening_report_store import EveningReportStore
from app.services.fs_utils import atomic_write_parquet, atomic_write_text
from app.services.shared_runtime import publish_data_update

logger = logging.getLogger(__name__)
JOB_ID = "auction_snapshot_925"
_SLOT = threading.BoundedSemaphore()


class AuctionError(Exception):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def _path(root: Path, day: date) -> Path:
    return root / "auction_snapshots" / f"date={day}" / "data.parquet"


def dates(root: Path) -> list[str]:
    partitions = {
        p.parent.name[5:] for p in (root / "auction_snapshots").glob("date=*/data.parquet")
    }
    partitions.update(p.stem[5:] for p in (root / "auction_benchmark").glob("date=*.json"))
    return sorted(partitions, reverse=True)


def _window(root: Path, now: datetime) -> str:
    trading = trading_day.is_trading_day(now, data_dir=root)
    if trading is None:
        return "calendar_unknown"
    if not trading:
        return "non_trading"
    if now.time() < time(9, 25, 5):
        return "waiting"
    if now.time() > time(9, 29, 55):
        return "closed"
    return "open"


def _require_window(root: Path, now: datetime) -> None:
    state = _window(root, now)
    if state != "open":
        raise AuctionError(
            {
                "calendar_unknown": "本地交易日历尚未覆盖今天",
                "non_trading": "今天为休市日",
                "waiting": "尚未进入 09:25:05 竞价定盘窗口",
                "closed": "已过 09:29:55 竞价定盘采集窗口",
            }[state],
            409,
        )


def _last(root: Path) -> dict:
    try:
        return json.loads((root / "auction_snapshots" / "status.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save_status(root: Path, record: dict) -> None:
    path = root / "auction_snapshots" / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(record, ensure_ascii=False))


def status(root: Path) -> dict:
    now = cn_now()
    provider, usable = auction_quotes.realtime_route()
    last = _last(root)
    return {
        "date": now.date().isoformat(),
        "enabled": preferences.get_auction_scan_enabled(),
        "provider": provider,
        "usable": usable,
        "window": _window(root, now),
        "last_collected_at": last.get("last_collected_at"),
        "last_trade_date": last.get("last_trade_date"),
        "last_count": last.get("last_count", 0),
        "last_error": last.get("last_error"),
    }


def collect(repo) -> None:
    root = repo.store.data_dir
    now = cn_now()
    _require_window(root, now)
    if not _SLOT.acquire(blocking=False):
        raise AuctionError("竞价采集正在执行", 409)
    try:
        source, usable = auction_quotes.realtime_route()
        if not usable:
            raise AuctionError("当前实时行情数据源不可用，请检查数据源配置", 503)
        try:
            records = auction_quotes.fetch_quotes(source)
        except Exception as exc:
            logger.warning("竞价行情请求失败 source=%s type=%s", source, type(exc).__name__)
            raise AuctionError("竞价行情请求失败，请检查实时数据源", 502) from exc
        captured = cn_now()
        # 分页采集或供应商重试可能跨过开盘；无逐股时间戳的源同样不得混入连续竞价量。
        _require_window(root, captured)
        if captured.date() != now.date():
            raise AuctionError("行情请求跨交易日，已丢弃", 409)
        instruments = repo.get_instruments()
        frame = auction_quotes.normalize_quotes(records or [], instruments, captured)
        if frame.is_empty():
            raise AuctionError("实时数据源未返回有效的当日竞价行情", 502)
        averages = auction_quotes.prior_mean_volume(
            root, captured.date(), frame["symbol"].to_list(), instruments
        )
        frame = frame.join(averages, on="symbol", how="left").with_columns(
            pl.when(pl.col("vol_ma5_prev").is_finite() & (pl.col("vol_ma5_prev") > 0))
            .then(pl.col("auction_volume") * 240 / pl.col("vol_ma5_prev"))
            .alias("auction_vol_ratio")
        )
        path = _path(root, captured.date())
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_parquet(frame.sort("symbol"), path)
        _save_status(
            root,
            {
                "last_collected_at": captured.isoformat(),
                "last_trade_date": captured.date().isoformat(),
                "last_count": frame.height,
                "last_error": None,
            },
        )
        publish_data_update(root, ["auction_snapshot"])
        try:
            from app.services import evening_report_intraday

            extra_indices = auction_quotes.fetch_index_quotes(source)
            raw_indices = [
                r for r in (records or [])
                if isinstance(r, dict) and r.get("symbol") in auction_quotes.AUCTION_INDEX_SYMBOLS
            ]
            index_quotes = auction_quotes.extract_index_gaps(
                [*raw_indices, *(extra_indices or [])], captured,
            )
            evening_report_intraday.build_0925_slot(
                repo, captured.date(), frame, index_quotes=index_quotes,
            )
        except Exception:  # noqa: BLE001 - 09:25 盘前网关异常不得阻断竞价快照落盘
            logger.warning("09:25 晚报盘前网关生成失败", exc_info=True)
    except AuctionError as exc:
        _save_status(root, {**_last(root), "last_error": str(exc)})
        publish_data_update(root, ["auction_snapshot"])
        raise
    finally:
        _SLOT.release()


def set_schedule(root: Path, enabled: bool) -> None:
    preferences.save({"auction_scan_enabled": enabled})
    publish_data_update(root, ["auction_snapshot"])


def run_scheduled(repo, scheduler, *, retry: bool = False) -> None:
    now = cn_now()
    if (
        not preferences.get_auction_scan_enabled()
        or _window(repo.store.data_dir, now) != "open"
        or _path(repo.store.data_dir, now.date()).exists()
    ):
        return
    try:
        collect(repo)
    except AuctionError as exc:
        logger.warning("定时竞价采集未完成: %s", exc)
        retry_at = cn_now() + timedelta(seconds=60)
        if (
            not retry
            and exc.status_code == 502
            and retry_at.date() == now.date()
            and retry_at.time() < time(9, 29, 30)
        ):
            scheduler.add_job(
                run_scheduled,
                "date",
                run_date=retry_at,
                args=[repo, scheduler],
                kwargs={"retry": True},
                id=JOB_ID + "_retry",
                replace_existing=True,
                misfire_grace_time=30,
            )


def overview(root: Path, day: date, include_observation: bool = False) -> dict:
    day_str = day.isoformat()
    calendar = trading_day.calendar_status(root)
    previous = (
        max((ds for ds in calendar.get("days", []) if ds < day_str), default=None)
        if (calendar and calendar["start"] <= day_str <= calendar["end"])
        else None
    )
    report = EveningReportStore(root).get(previous, view=True) if previous else None
    def _is_tradable(obs: dict) -> bool:
        pool_id = (obs.get("pool") or {}).get("id")
        if pool_id in ("A", "B", "W"):
            return True
        return pool_id == "S" and (obs.get("slow_climb") or {}).get("grade") == "T0"

    selected = {
        r["symbol"]: r.get("observation") or {}
        for r in (report or {}).get("records", [])
        if r.get("selected") and (include_observation or _is_tradable(r.get("observation") or {}))
    }
    watched = {r["symbol"]: r["group_ids"] for r in watchlist.list_symbols()}
    result = {
        "date": day_str,
        "previous_trade_date": previous,
        "report_available": report is not None,
        "groups": watchlist.list_groups(),
        "items": [],
    }
    path = _path(root, day)
    if not path.exists():
        return result
    with path.open("rb") as stream:
        frame = pl.read_parquet(stream)
    # kline_daily 保存不复权 open/close（正式及盘中同口径），与竞价快照昨收可直接比较。
    daily = auction_quotes.daily_partition(root, day, ["symbol", "open", "close"])
    if daily.is_empty():
        frame = frame.with_columns(
            pl.lit(None, dtype=pl.Float64).alias("day0_oc_pct"),
            pl.lit(None, dtype=pl.Float64).alias("day0_pct"),
        )
    else:
        valid_close = pl.col("close").is_finite() & (pl.col("close") > 0)
        frame = (
            frame.join(daily, on="symbol", how="left")
            .with_columns(
                pl.when(valid_close & pl.col("open").is_finite() & (pl.col("open") > 0))
                .then(pl.col("close") / pl.col("open") - 1)
                .alias("day0_oc_pct"),
                pl.when(valid_close)
                .then(pl.col("close") / pl.col("prev_close") - 1)
                .alias("day0_pct"),
            )
            .drop("open", "close")
        )
    for row in frame.iter_rows(named=True):
        symbol = row["symbol"]
        obs = selected.get(symbol, {})
        row.update(
            trade_date=day_str,
            watchlisted=symbol in watched,
            group_ids=watched.get(symbol, []),
            evening_selected=symbol in selected,
            branch_name=(obs.get("primary_branch") or {}).get("name"),
            evening_pool=(obs.get("pool") or {}).get("id"),
            evening_niche=(obs.get("niche") or {}).get("label"),
            reference_price=((obs.get("next_day_plan") or {}).get("reference_prices") or {}).get("reference"),
            stop_price=(obs.get("next_day_plan") or {}).get("stop_price"),
            dip_status=(obs.get("dip") or {}).get("status"),
        )
        result["items"].append(row)
    return result
