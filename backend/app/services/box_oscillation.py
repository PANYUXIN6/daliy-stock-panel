"""本地前复权日线 -> 周期 K 线及箱体；只读，不采集、不写盘。"""
from __future__ import annotations

import calendar as month_calendar
import math
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Literal

import polars as pl

from app.indicators.box_activity import end_box_activity_at_gap
from app.indicators.box_oscillation import PERIOD_CONFIG, compute_box_oscillation
from app.indicators.pipeline import compute_indicators, filter_halt_days
from app.market_time import CN_TZ, cn_now
from app.services.trading_day import calendar_fingerprint, calendar_status

BoxPeriod = Literal["daily", "weekly", "monthly"]
_PRICE_COLUMNS = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "quote_ts"]
_CHART_INDICATORS = {
    "ma5", "ma10", "ma20", "ma60", "bull_bear_line", "macd_dif", "macd_dea",
    "macd_hist", "rsi_6", "rsi_14", "rsi_24", "kdj_k", "kdj_d", "kdj_j",
    "boll_upper", "boll_lower",
}


def _period_end(day: date, period: BoxPeriod) -> date:
    if period == "weekly":
        return day + timedelta(days=6 - day.weekday())
    if period == "monthly":
        return day.replace(day=month_calendar.monthrange(day.year, day.month)[1])
    return day


def _period_closed(last: date, end: date, period: BoxPeriod, calendar: dict) -> bool:
    """截止日之后尚有未知日期时，不把当前周/月提前封口。"""
    natural_end = _period_end(last, period)
    if natural_end <= end:
        return True
    if not calendar or calendar.get("start", "9999") > last.isoformat() or calendar.get("end", "") < natural_end.isoformat():
        return False
    return not any(last.isoformat() < day <= natural_end.isoformat() for day in calendar["days"])


def _prepare_daily(bars: pl.DataFrame, symbol: str, end: date, now: datetime) -> tuple[pl.DataFrame, list[str], list[date]]:
    diagnostics: list[str] = []
    if bars.is_empty():
        return bars, diagnostics, []
    required = {"date", "open", "high", "low", "close"}
    if not required <= set(bars.columns):
        raise ValueError("本地日线缺少 OHLC 字段")
    if bars.schema["date"] == pl.String:
        bars = bars.with_columns(pl.col("date").str.slice(0, 10).str.to_date(strict=False))
    else:
        bars = bars.with_columns(pl.col("date").cast(pl.Date, strict=False))
    bars = bars.filter(pl.col("date").is_not_null() & (pl.col("date") <= end))
    bars = bars.sort("date").unique("date", keep="last", maintain_order=True)
    if bars.is_empty():
        return bars, diagnostics, []
    for column in ("volume", "amount", "quote_ts"):
        if column not in bars.columns:
            bars = bars.with_columns(pl.lit(None, dtype=pl.Float64).alias(column))
    bars = bars.with_columns(
        pl.lit(symbol).alias("symbol"),
        # 停牌过滤的三值布尔逻辑会丢掉 null 行。局部以 NaN 保留未知值，
        # 让无效价格进入下方的隔断判断；未知量额也不能直接当成零成交停牌。
        *(pl.col(column).cast(pl.Float64, strict=False).fill_null(float("nan"))
          for column in _PRICE_COLUMNS[2:-1]),
        pl.col("quote_ts").cast(pl.Float64, strict=False),
    )
    bars = filter_halt_days(bars)
    if bars.is_empty():
        return bars, diagnostics, []
    valid_price = pl.all_horizontal(
        pl.col(column).is_finite() & (pl.col(column) > 0)
        for column in ("open", "high", "low", "close")
    ) & (pl.col("high") >= pl.max_horizontal("open", "close")) & (pl.col("low") <= pl.min_horizontal("open", "close"))
    # null quote_ts 是正式日线；非空值必须确为该日收盘后的快照。
    day_ms = pl.col("date").cast(pl.Datetime).dt.replace_time_zone("Asia/Shanghai").dt.epoch("ms")
    quote_complete = pl.col("quote_ts").is_null() | (
        pl.col("quote_ts").is_finite()
        & (pl.col("quote_ts") >= day_ms + 15 * 3_600_000)
        & (pl.col("quote_ts") < day_ms + 86_400_000)
    )
    day_closed = (pl.col("date") < now.date()) | (
        (pl.col("date") == now.date()) & pl.lit(now.time() >= dt_time(15, 30))
    )
    bars = bars.with_columns(valid_price.fill_null(False).alias("_valid"),
                             (quote_complete & day_closed).fill_null(False).alias("is_complete"))
    bars = bars.with_columns(
        pl.col("_valid").all().over(pl.col("date").dt.truncate("1w")).alias("_week_valid"),
        pl.col("_valid").all().over(pl.col("date").dt.truncate("1mo")).alias("_month_valid"),
    )
    bad_prices = bars.filter(~pl.col("_valid")).height
    stale_snapshots = bars.filter(pl.col("_valid") & ~quote_complete.fill_null(False)).height
    if bad_prices:
        diagnostics.append(f"已排除 {bad_prices} 根价格异常 K 线，箱体不会跨异常记录确认。")
    if stale_snapshots:
        diagnostics.append(f"有 {stale_snapshots} 根日线仍为未收盘快照，不参与箱体确认。")
    # 保留被过滤的真实断点日期；正常尚未收盘的当日K不终止历史结构。
    interruptions = bars.filter(day_closed & (~pl.col("_valid") | ~quote_complete.fill_null(False)))["date"].to_list()
    bars = bars.with_columns((~pl.col("_valid") | ~pl.col("is_complete")).cast(pl.Int64).cum_sum().alias("_segment"))
    bars = bars.filter(pl.col("_valid")).drop("_valid")
    return bars, diagnostics, interruptions


def _aggregate(bars: pl.DataFrame, period: BoxPeriod, end: date, now: datetime, calendar: dict) -> pl.DataFrame:
    if bars.is_empty():
        return bars
    if period == "daily":
        return bars
    window = "1w" if period == "weekly" else "1mo"
    grouped = bars.group_by_dynamic("date", every=window, label="left", closed="left").agg(
        pl.col("symbol").first(), pl.col("date").last().alias("_last_date"),
        pl.col("open").first(), pl.col("high").max(), pl.col("low").min(), pl.col("close").last(),
        pl.col("volume").sum(), pl.col("amount").sum(),
        pl.col("is_complete").all(), pl.col("_segment").last(),
        (pl.col("_segment").n_unique() == 1).alias("_unbroken"),
        pl.col("_week_valid" if period == "weekly" else "_month_valid").all().alias("_period_valid"),
    ).drop("date").rename({"_last_date": "date"}).sort("date")
    # 只判断每个周期一次；计算指标和聚合本身仍采用 Polars 批处理。
    # 月末当天若尚未收盘且仓库还没有今日行，不能仅凭“今天是月末”
    # 把昨天结尾的聚合月 K 提前确认。日历能证明今天休市时才可提前封口。
    closed_through = now.date() if now.time() >= dt_time(15, 30) else now.date() - timedelta(days=1)
    closed = [_period_closed(day, min(end, closed_through), period, calendar) for day in grouped["date"]]
    grouped = grouped.with_columns(
        (pl.col("is_complete") & pl.col("_unbroken") & pl.col("_period_valid") & pl.Series("_closed", closed)).alias("is_complete"),
    ).drop("_unbroken", "_period_valid")
    return grouped


def _active_box_ids(report: dict, start: date, end: date) -> list[str]:
    """两个行情视图共用的可展示活跃箱体，最窄者优先。"""
    close = report["as_of_close"]
    if close is None:
        return []
    first, last = start.isoformat(), end.isoformat()
    active = [
        box for box in report["boxes"]
        if box["status"] == "confirmed" and box["confirmed_date"]
        and box["duration_bars"] >= report["config"]["min_display_bars"]
        and box["start_date"] <= last and max(box["end_date"], box["observed_until"]) >= first
        and box["activity"]["state"] == "active" and box["activity"]["as_of"] == report["as_of"]
        and box["breakout"]["status"] != "pending" and box["lower"] <= close <= box["upper"]
        and box["active_segments"] and box["active_segments"][-1]["end_date"] is None
    ]
    active.sort(key=lambda box: (box["width"], -date.fromisoformat(box["start_date"]).toordinal(), box["id"]))
    return [box["id"] for box in active]


def _boxes_live_cache_token(live_fp: tuple | None, now: datetime, include_rows: bool) -> tuple | None:
    if live_fp is None:
        return None
    live_date, open_, high, low, close, volume, amount, quote_ts = live_fp
    if include_rows or live_date < now.date() or now.time() >= dt_time(15, 30):
        return tuple(
            "__nan__" if isinstance(v, float) and math.isnan(v) else v
            for v in live_fp
        )
    # 15:30 前且 include_rows=False 时，当日未收盘行不参与箱体确认，
    # 仅其停牌/价格有效性/快照时间戳完整状态影响诊断文案；停牌判据须与 filter_halt_days 完全一致。
    is_halt = (open_ == 0 and high == 0) or (volume == 0 and amount == 0)
    ohlc = (open_, high, low, close)
    valid_price = (
        all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0 for v in ohlc)
        and high >= max(open_, close)
        and low <= min(open_, close)
    )
    if quote_ts is None:
        quote_complete = True
    elif isinstance(quote_ts, (int, float)) and not isinstance(quote_ts, bool) and math.isfinite(quote_ts):
        day_ms = int(datetime.combine(live_date, dt_time.min, tzinfo=CN_TZ).timestamp() * 1000)
        quote_complete = (day_ms + 15 * 3_600_000) <= quote_ts < (day_ms + 86_400_000)
    else:
        quote_complete = False
    return ("intraday", live_date, is_halt, valid_price, quote_complete)


def get_box_oscillation(
    repo,
    symbol: str,
    start: date,
    end: date,
    period: BoxPeriod = "daily",
    *,
    now: datetime | None = None,
    include_rows: bool = True,
    bars: pl.DataFrame | None = None,
) -> dict:
    """全量已存历史确定结构；图表裁剪不丢弃历史箱体及其后续回访。"""
    now = now or cn_now()
    now = now.astimezone(CN_TZ) if now.tzinfo else now.replace(tzinfo=CN_TZ)
    end = min(end, now.date())
    asset = repo.resolve_asset_type(symbol)

    cache_key: tuple | None = None
    cache_epoch = 0
    disk_fp = None
    cal_fp = None
    if bars is None and hasattr(repo, "single_stock_disk_fingerprint"):
        disk_fp = repo.single_stock_disk_fingerprint(asset)
        if disk_fp is not None:
            cal_fp = calendar_fingerprint(repo.store.data_dir)
            after_1530 = now.time() >= dt_time(15, 30)
            live_fp = _boxes_live_cache_token(repo.live_row_fingerprint(asset, symbol, end), now, include_rows)
            cache_key = (
                str(Path(repo.store.data_dir).resolve()),
                asset,
                symbol,
                period,
                start,
                end,
                include_rows,
                disk_fp,
                cal_fp,
                now.date(),
                after_1530,
                live_fp,
            )
            cache_epoch = repo.boxes_cache_epoch()
            cached = repo.get_cached_boxes(cache_key)
            if cached is not None:
                return cached

    config = PERIOD_CONFIG[period]
    report = {
        "symbol": symbol, "asset_type": asset, "period": period, "status": "no_prices",
        "history_start": None, "as_of": None, "as_of_close": None,
        "rows": [], "boxes": [], "active_box_ids": [], "diagnostics": [],
        "config": {"pivot_window": config.pivot_left, "min_bars": config.min_bars,
                   "min_display_bars": max(config.min_bars, 15 if period == "daily" else 3),
                   "medium_bars": config.medium_bars, "long_bars": config.long_bars,
                   "touch_tolerance_ratio": config.touch_tolerance_ratio,
                   "release_distance_ratio": config.release_distance_ratio,
                   "dedup_tolerance_ratio": config.dedup_tolerance_ratio,
                   "fine_pivot_window": config.fine_pivot_window,
                   "min_width_retention_ratio": config.min_width_retention_ratio,
                   "breakout_margin_ratio": config.breakout_margin_ratio,
                   "breakout_closes": config.breakout_closes,
                   "activity_short_bars": config.activity_short_bars,
                   "activity_long_bars": config.activity_long_bars,
                   "touch_atr_cap": config.touch_atr_cap, "release_atr_cap": config.release_atr_cap,
                   "breakout_atr_cap": config.breakout_atr_cap},
    }
    if bars is not None:
        raw = bars.select([c for c in _PRICE_COLUMNS if c in bars.columns]) if not bars.is_empty() else bars
    else:
        raw = repo.get_daily_asset(asset, symbol, date(1990, 1, 1), end, columns=_PRICE_COLUMNS)
    prepared, diagnostics, interruptions = _prepare_daily(raw, symbol, end, now)
    report["diagnostics"] = diagnostics
    if prepared.is_empty():
        if cache_key is not None and repo.single_stock_disk_fingerprint(asset) == disk_fp and calendar_fingerprint(repo.store.data_dir) == cal_fp:
            repo.set_cached_boxes(cache_key, report, epoch=cache_epoch)
        return report
    calendar = calendar_status(repo.store.data_dir)
    report["history_start"] = prepared["date"][0].isoformat()
    if not calendar or calendar.get("start", "9999") > prepared["date"][0].isoformat():
        diagnostics.append("本地交易日历未覆盖全部历史，按已存有效交易记录计数，不补齐缺失 K 线。")
    else:
        saved = set(prepared["date"].to_list())
        missing = sum(1 for day in calendar["days"] if prepared["date"][0].isoformat() <= day <= end.isoformat() and date.fromisoformat(day) not in saved)
        if missing:
            diagnostics.append(f"日历范围内有 {missing} 个交易日无有效记录（可能停牌或缺采），不补点；请核对本地数据完整性。")
    periods = _aggregate(prepared, period, end, now, calendar)
    if periods.filter(~pl.col("is_complete")).height:
        diagnostics.append("未完成的日／周／月 K 线仅供展示，不参与触点、箱体或突破确认。")
    complete = periods.filter(pl.col("is_complete"))
    if not complete.is_empty():
        report["as_of"] = complete["date"][-1].isoformat()
        report["as_of_close"] = complete["close"][-1]
    report["status"] = "ready" if complete.height >= config.min_bars else "insufficient_data"
    boxes: list[dict] = []
    # 缺失/未完成的历史快照隔断判断，不能把缺口两边拼成新的往返。
    for chunk in complete.partition_by("_segment", maintain_order=True):
        found = compute_box_oscillation(chunk, period)
        interruption = next((day for day in interruptions if day > chunk["date"][-1]), None)
        if interruption is not None:
            for box in found:
                if box["status"] in {"candidate", "confirmed"}:
                    box["status"] = "invalidated"
                    box["missing_conditions"].append("后续记录不完整，结构已停止延续")
                    end_box_activity_at_gap(box, interruption.isoformat())
        boxes.extend(box for box in found if box["status"] != "invalidated" or box["confirmed_date"])
    # 已结束结构仍可能在远期再次被触及；保留记录，由显示层决定显隐。
    report["boxes"] = [box for box in boxes if box["confirmed_date"] is not None
                       or box["end_date"] >= start.isoformat()]
    report["active_box_ids"] = _active_box_ids(report, start, end)
    if include_rows:
        chart = compute_indicators(periods.with_columns(pl.col("volume").fill_nan(None).fill_null(0)), needed=_CHART_INDICATORS)
        chart = chart.filter(pl.col("date") >= start).select("date", "open", "high", "low", "close", "volume", "amount", "is_complete", *_CHART_INDICATORS)
        float_columns = [column for column, dtype in chart.schema.items() if dtype.is_float()]
        chart = chart.with_columns(pl.when(pl.col(column).is_finite()).then(pl.col(column)).otherwise(None).alias(column) for column in float_columns)
        report["rows"] = chart.to_dicts()
    if cache_key is not None and repo.single_stock_disk_fingerprint(asset) == disk_fp and calendar_fingerprint(repo.store.data_dir) == cal_fp:
        repo.set_cached_boxes(cache_key, report, epoch=cache_epoch)
    return report
