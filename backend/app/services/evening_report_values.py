"""按市场交易日对齐的个股事实与历史截面。"""
from math import floor
from statistics import fmean, median

import polars as pl

from app.services.evening_report_rules import all_of, ensure_str_date, finite, ratio


def _known_number(value, positive=False):
    return float(value) if finite(value, positive=positive) else None


def _previous_trading_day(calendar, index, halted):
    index -= 1
    while index >= 0 and calendar[index] in halted:
        index -= 1
    return calendar[index] if index >= 0 else None


def _daily_change(rows, calendar, index, halted):
    day = calendar[index]
    before = rows.get(_previous_trading_day(calendar, index, halted), {})
    today = rows.get(day, {})
    if day in halted or before.get("formal") is not True or today.get("formal") is not True:
        return None
    if finite(today.get("close"), positive=True) and finite(before.get("close"), positive=True):
        return today["close"] / before["close"] - 1
    return None


def stock_values(rows: dict[str, dict], calendar: list[str], halted: set[str], *, regime=None, limit_up=None, listing_date=None) -> dict:
    """Market-date windows; no skipping suspended/missing endpoints or incomplete windows."""
    def point(day, key, positive=False):
        row = rows.get(day, {})
        formal = row.get("formal")
        return _known_number(row.get(key), positive) if formal is True and day not in halted else None

    def window(key, count, *, offset=0, positive=False):
        days = calendar[len(calendar) - count - offset:len(calendar) - offset] if len(calendar) >= count + offset else []
        result = [point(day, key, positive) for day in days]
        return result if len(result) == count and None not in result else None

    close = point(calendar[-1], "close", True)
    values = {"raw_close": point(calendar[-1], "raw_close", True), "amount_day": point(calendar[-1], "amount"),
              "consecutive_limit_ups": point(calendar[-1], "consecutive_limit_ups")}
    values["change_pct"] = _daily_change(rows, calendar, len(calendar) - 1, halted)
    # 比例保留 12 位小数，使同收益在百分位、回退排名和最终排序中共用同一值。
    for count in (3, 5, 10, 20):
        start = point(calendar[-count - 1], "close", True) if len(calendar) > count else None
        values[f"return_{count}d"] = round(close / start - 1, 12) if close is not None and start else None
    flags = [False if day in halted else rows.get(day, {}).get("signal_limit_up")
             if rows.get(day, {}).get("formal") is True else None for day in calendar[-20:]]
    values["limit_up_count_20d"] = sum(flags) if len(flags) == 20 and None not in flags else None
    count, consecutive = values["limit_up_count_20d"], values["consecutive_limit_ups"]
    values["identity_score"] = min(100, count * 18 + consecutive * 14) if count is not None and consecutive is not None else None
    r20, r5 = values["return_20d"], values["return_5d"]
    values["space_score"] = min(100, r20 / .8 * 100) if r20 is not None else None
    values["acceleration_5_20"] = r5 / r20 if r20 is not None and r20 > 0 and r5 is not None else None
    highs = [point(d, "high", True) for d in calendar[-60:] if d not in halted] if len(calendar) >= 60 else []
    values["high_proximity"] = round(close / max(highs), 12) if highs and close and None not in highs else None
    amounts = window("amount", 20)
    values["amount_median_20d"] = median(amounts) if amounts else None
    for key in ("ma5", "ma10", "ma20", "bull_bear_line"):
        line = point(calendar[-1], key, True)
        values["distance_" + ("bull_bear" if key == "bull_bear_line" else key)] = close / line - 1 if close and line else None
        values[key] = line
    prev_close = point(calendar[-2], "close", True) if len(calendar) > 1 else None
    high, low = point(calendar[-1], "high", True), point(calendar[-1], "low", True)
    values["daily_amplitude"] = (high - low) / prev_close if high and low and prev_close else None
    lows = window("low", 3, positive=True)
    values["rising_lows_3d"] = lows[2] > lows[1] > lows[0] if lows else None
    high = point(calendar[-1], "high", True)
    values["intraday_drawdown"] = 1 - close / high if close and high else None
    today = calendar[-1]
    values["atr14_pct"] = ratio(point(today, "atr_14"), close)
    opening = point(today, "open", True)
    values["close_vs_open"] = close / opening - 1 if close and opening else None
    low = point(today, "low", True)
    previous = point(calendar[-2], "low", True) if len(calendar) > 1 else None
    values["low_vs_previous"] = low / previous - 1 if low and previous else None
    amounts_5 = [v for d in calendar[-5:] if (v := point(d, "amount", True)) is not None]
    prior_amounts = [v for d in calendar[-21:-1] if (v := point(d, "amount", True)) is not None]
    prior_median = median(prior_amounts) if len(prior_amounts) >= 10 else None
    def extrema(key, days, aggregate):
        prices = [point(d, key, True) for d in days if d not in halted and (not listing_date or d >= listing_date)]
        return aggregate(prices) if prices and None not in prices else None

    high_10d = extrema("high", calendar[-10:], max)
    prior_volumes = [v for d in calendar[-6:-1] if (v := point(d, "volume", True)) is not None]
    recent_amounts = [v for d in calendar[-6:-1] if (v := point(d, "amount", True)) is not None]
    new_listing = listing_date is not None and calendar[-10:][0] <= listing_date <= today
    fallback = fmean(recent_amounts) if new_listing and prior_median is None and len(recent_amounts) >= 3 else None
    previous_day = _previous_trading_day(calendar, len(calendar) - 1, halted)
    previous_close = point(previous_day, "close", True)
    raw_close = values["raw_close"]
    raw_open = point(today, "raw_open", True)
    raw_high = point(today, "raw_high", True)
    raw_low = point(today, "raw_low", True)
    sealed = flags[-1] if today not in halted else None
    prior_closes = [point(d, "close", True) for d in calendar[-21:-1] if d not in halted]
    ceiling = max(prior_closes) if len(calendar) >= 21 and prior_closes and None not in prior_closes else None
    prior_start = point(calendar[-22], "close", True) if len(calendar) >= 22 else None
    prior_end = point(calendar[-2], "close", True) if len(calendar) >= 2 else None
    if regime == "no_limit":
        limit_up = None
    elif sealed and raw_close:
        limit_up = raw_close
    elif limit_up is None and previous_close and close and raw_close and regime in ("10%", "20%"):
        # 将复权昨收还原到 D 日原始基准，再按交易所分位四舍五入。
        cents = floor(previous_close * raw_close / close * 100 + 0.5)
        limit_up = ((cents * (110 if regime == "10%" else 120) + 50) // 100) / 100

    def one_word(d):
        bar = rows.get(d, {})
        if d in halted or bar.get("formal") is not True:
            return None
        high, low = point(d, "raw_high", True), point(d, "raw_low", True)
        return all_of(bar.get("signal_limit_up"), high == low if high and low else None)

    values.update(
        high_10d=high_10d, pullback_10d=1 - close / high_10d if close and high_10d else None,
        low_5d=extrema("low", calendar[-5:], min),
        volume_ratio_5d=ratio(point(today, "volume", True), fmean(prior_volumes)) if len(prior_volumes) >= 3 else None,
        amount_ratio_fallback_5d=ratio(values["amount_day"], fallback),
        close=close, low=low, raw_open=raw_open, raw_high=raw_high, raw_low=raw_low, signal_limit_up=sealed,
        amount_mean_5d=fmean(amounts_5) if amounts_5 else None,
        amount_max_5d=max(amounts_5, default=None), amount_median_20d_prior=prior_median,
        amount_ratio_20d=ratio(values["amount_day"], prior_median),
        close_position=ratio(raw_close - raw_low, raw_high - raw_low) if raw_close and raw_low and raw_high else None,
        upper_shadow=ratio(raw_high - raw_close, raw_close) if raw_high and raw_close else None,
        prior_highest_close=ceiling,
        breakout_20d_close=close > ceiling if close and ceiling else None,
        return_20d_prior=round(prior_end / prior_start - 1, 12) if prior_end and prior_start else None,
        limit_up_count_5d=sum(flags[-5:]) if len(flags) >= 5 and None not in flags[-5:] else None,
        limit_up_price=limit_up,
        touched_limit_up=(False if regime == "no_limit" else raw_high >= limit_up if raw_high and limit_up else None),
        one_word_limit_up=one_word(today),
        prev_one_word_limit_up=one_word(calendar[-2]) if len(calendar) >= 2 else None,
        previous_high=point(previous_day, "high", True),
    )
    return values


def values_frame(prices, calendar, days, halts):
    """对齐交易日后再 shift；明确停牌与无法解释的缺行分开处理。"""
    requested = set(days)
    first = calendar.index(min(requested))
    start = max(0, first - 59)
    # 超长停牌复牌时，首日涨幅仍以停牌前最后一次有效收盘为基准。
    for halted_days in halts.values():
        bound = first - 1
        while bound >= start and calendar[bound] in halted_days:
            bound -= 1
        if bound < start:
            while bound >= 0 and calendar[bound] in halted_days:
                bound -= 1
            start = max(0, bound)
    sessions = calendar[start:calendar.index(max(requested)) + 1]
    columns = ["symbol", "date", "formal", "open", "close", "high", "amount", "signal_limit_up", "consecutive_limit_ups"]
    frame = ensure_str_date(prices.select(columns)).filter(pl.col("date").is_in(sessions))
    universe = prices.select("symbol").unique()
    dates = pl.DataFrame({"date": sessions}).with_row_index("session")
    grid = universe.join(dates, how="cross").join(frame, on=["symbol", "date"], how="left")
    suspended = pl.DataFrame(
        [(symbol, day) for symbol, dates in halts.items() for day in dates],
        schema={"symbol": pl.String, "date": pl.String}, orient="row",
    ).with_columns(halted=pl.lit(True))
    grid = grid.join(suspended, on=["symbol", "date"], how="left").sort("symbol", "session")
    valid = pl.col("formal").fill_null(False) & ~pl.col("halted").fill_null(False)
    grid = grid.with_columns(
        pl.when(valid & pl.col(c).is_finite() & (pl.col(c) > 0)).then(c).alias(c)
        for c in ("open", "close", "high", "amount")
    ).with_columns(
        pl.when(pl.col("halted")).then(False).when(valid).then("signal_limit_up").alias("signal_limit_up"),
        pl.when(valid).then("consecutive_limit_ups").alias("consecutive_limit_ups"),
        (~pl.col("halted").fill_null(False) & pl.col("close").is_null()).alias("missing_close"),
        (~pl.col("halted").fill_null(False) & pl.col("high").is_null()).alias("missing_high"),
    )
    # 复牌只跨越有证据的停牌，缺价会截断上一有效收盘链。
    grid = grid.with_columns(pl.col("missing_close").cum_sum().over("symbol").alias("block"))
    grid = grid.with_columns(
        pl.col("close").forward_fill().over("symbol", "block").alias("last_close"),
        pl.col("signal_limit_up").cast(pl.Int32).rolling_sum(20).over("symbol").alias("seals"),
        pl.col("high").rolling_max(60, min_samples=1).over("symbol").alias("high60"),
        pl.col("missing_high").rolling_sum(60).over("symbol").alias("gaps60"),
        pl.col("close").rolling_max(20, min_samples=1).shift().over("symbol").alias("prior_ceiling"),
        pl.col("missing_close").rolling_sum(20).shift().over("symbol").alias("gaps20"),
    ).with_columns(
        ((pl.col("close") / pl.col("last_close").shift().over("symbol")) - 1).round(12).alias("change_pct"),
        *[((pl.col("close") / pl.col("close").shift(n).over("symbol")) - 1).round(12).alias(f"return_{n}d")
          for n in (10, 20)],
        (18 * pl.col("seals") + 14 * pl.col("consecutive_limit_ups")).clip(upper_bound=100).alias("identity_score"),
        pl.when(pl.col("gaps60") == 0).then((pl.col("close") / pl.col("high60")).round(12)).alias("high_proximity"),
        pl.when(pl.col("gaps20") == 0).then(pl.col("close") > pl.col("prior_ceiling")).alias("breakout_20d_close"),
    )
    return grid.filter(pl.col("date").is_in(requested)).select(
        "symbol", "date", "halted", "open", "close", "high", "amount", "signal_limit_up",
        "consecutive_limit_ups", "seals", "change_pct",
        "return_10d", "return_20d", "identity_score", "high_proximity", "breakout_20d_close",
    )
