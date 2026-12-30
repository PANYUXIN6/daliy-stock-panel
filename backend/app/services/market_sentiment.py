"""共用收盘情绪：版本化的描述规则及昨日集合价格表现。

收益仅使用同一 enriched 代际的复权 close；不是成交模拟。日期来自本地交易
日历，缺行保持缺数，不能把另一交易日拼成昨日或把缺失表现写成零。
"""

from __future__ import annotations

import math
from datetime import date
from itertools import pairwise

import polars as pl

VERSION = "market-sentiment-v1"
INPUT_VERSION = "market-sentiment-inputs-v1"
MIN_SAMPLE = 10
QUANTILE_WINDOW = 120
QUANTILE_MIN_SAMPLES = 40
COHORTS = {
    "previous_limit_up": ("signal_limit_up", "previous_limit_up_premium"),
    "previous_broken": ("signal_broken_limit_up", "previous_broken_performance"),
}


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _quantile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        return ordered[0]
    pos = p * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (pos - lo) * (ordered[hi] - ordered[lo])


def _cold_start_scale(change_valid_count) -> float:
    val = _number(change_valid_count)
    if val is None or val <= 0:
        return 1.0
    return min(1.8, max(0.5, float(val) / 4500.0))


def _and(*values):
    return False if False in values else None if None in values else True


def _or(*values):
    return True if True in values else None if None in values else False


def _test(value, predicate):
    return predicate(value) if _number(value) is not None else None


def _sample(row: dict, prefix: str, value_key: str) -> dict:
    count = row.get(f"{prefix}_valid")
    complete = row.get(f"{prefix}_complete") is True
    value = _number(row.get(value_key))
    usable = (row.get("sentiment_inputs_version") == INPUT_VERSION and complete
              and count is not None and count >= MIN_SAMPLE and value is not None)
    reason = (
        "旧版未记录昨日集合表现" if row.get("sentiment_inputs_version") != INPUT_VERSION
        else "昨日集合或端点数据不完整" if not complete
        else f"有效样本不足{MIN_SAMPLE}只" if count is None or count < MIN_SAMPLE
        else None
    )
    return {
        "value": value,
        "unit": "ratio",
        "source_date": row.get("previous_trade_date"),
        "as_of": str(row["date"]),
        "pool": row.get(f"{prefix}_pool"),
        "valid": count,
        "suspended": row.get(f"{prefix}_suspended"),
        "missing": row.get(f"{prefix}_missing"),
        "limited": row.get(f"{prefix}_limited"),
        "complete": complete,
        "usable": usable,
        "missing_reason": reason,
        "price_basis": "同一数据版本前复权收盘价",
        "data_version": row.get("sentiment_data_version"),
        "rule_version": INPUT_VERSION,
        "formula": "mean(C(D)/C(D-1)-1)，昨日固定集合，剔除已确认停牌端点",
    }


def classify_sentiment(row: dict, prior_rows: list[dict]) -> dict:
    """只读取当日及此前数据；独立组合采用三态逻辑，已成立分支优先。"""
    as_of = str(row["date"])
    complete = row.get("is_complete_day") is True
    n = _number(row.get("limit_up")) if complete else None
    b = _number(row.get("broken_rate")) if complete else None
    premium = _sample(row, "previous_limit_up", "previous_limit_up_premium")
    broken = _sample(row, "previous_broken", "previous_broken_performance")
    p = premium["value"] if complete and premium["usable"] else None
    pool = _number(row.get("promo_pool"))
    j = (_number(row.get("promo_rate"))
         if complete and pool is not None and pool >= MIN_SAMPLE
         and row.get("sentiment_inputs_version") == INPUT_VERSION
         and row.get("previous_trade_date") is not None else None)
    all_prior = sorted((r for r in prior_rows if str(r["date"]) < as_of), key=lambda r: str(r["date"]))
    prior = all_prior[-5:]
    complete_prior = [
        r for r in all_prior
        if r.get("is_complete_day") is True
        and r.get("method_version") == row.get("method_version")
        and r.get("exclude_st") == row.get("exclude_st")
    ][-QUANTILE_WINDOW:]
    lu_hist = [val for r in complete_prior if (val := _number(r.get("limit_up"))) is not None]
    if len(lu_hist) >= QUANTILE_MIN_SAMPLES:
        medium_thresh = _quantile(lu_hist, 0.40)
        high_thresh = _quantile(lu_hist, 0.70)
    else:
        scale = _cold_start_scale(row.get("change_valid_count"))
        medium_thresh = round(40 * scale)
        high_thresh = round(60 * scale)
    chain = [*prior, row]
    consecutive = len(prior) == 5 and all(
        str(current.get("previous_trade_date")) == str(previous["date"])
        for previous, current in pairwise(chain)
    )
    comparable = consecutive and all(
        r.get("is_complete_day") is True
        and r.get("method_version") == row.get("method_version")
        and r.get("exclude_st") == row.get("exclude_st")
        for r in prior
    )
    vote_specs = (("limit_up", n, 5, 1), ("broken_rate", b, .03, -1),
                  ("previous_limit_up_premium", p, .005, 1))
    votes = []
    for key, value, threshold, polarity in vote_specs:
        values = [
            _number(r.get(key)) if key != "previous_limit_up_premium"
            or _sample(r, "previous_limit_up", key)["usable"] else None
            for r in prior
        ]
        mean = sum(values) / 5 if comparable and all(v is not None for v in values) else None
        delta = value - mean if value is not None and mean is not None else None
        vote = None if delta is None else (
            1 if polarity * delta >= threshold - 1e-12
            else -1 if polarity * delta <= -threshold + 1e-12 else 0
        )
        votes.append({"key": key, "value": value, "prior_mean": mean, "change": delta,
                      "vote": vote, "prior_dates": [str(r["date"]) for r in prior]})
    ballots = [v["vote"] for v in votes]
    direction = (
        "unknown" if None in ballots else "improving" if ballots.count(1) >= 2
        else "deteriorating" if ballots.count(-1) >= 2 else "mixed"
    )
    red_rate = _number(row.get("prev_lu_red_rate")) if complete and premium["usable"] else None
    big_loss = _number(row.get("prev_lu_big_loss_rate")) if complete and premium["usable"] else None
    nuclear = _number(row.get("nuclear_button_count")) if complete else None
    nuclear_ge3_ratio = (
        _number(row.get("nuclear_ge3_ratio"))
        if complete and nuclear is not None and nuclear > 0
        else None
    )
    low_board_touched = _number(row.get("low_board_touched_count")) if complete else None
    low_board_seal = (
        _number(row.get("low_board_seal_rate"))
        if complete and (low_board_touched is None or low_board_touched > 0)
        else None
    )
    limit_up_median_20d = _number(row.get("limit_up_median_20d"))
    loss_votes = []
    for key, val, thresh in (
        ("limit_down", _number(row.get("limit_down")) if complete else None, 3.0),
        ("prev_lu_big_loss_rate", big_loss, 0.05),
    ):
        p_vals = [
            _number(r.get(key)) if key != "prev_lu_big_loss_rate"
            or _sample(r, "previous_limit_up", "previous_limit_up_premium")["usable"] else None
            for r in prior
        ]
        p_mean = sum(p_vals) / 5 if comparable and all(v is not None for v in p_vals) else None
        diff = val - p_mean if val is not None and p_mean is not None else None
        lv = None if diff is None else (1 if diff >= thresh - 1e-12 else -1 if diff <= -thresh + 1e-12 else 0)
        loss_votes.append(lv)
    if None in loss_votes:
        loss_effect_trend = "unknown"
    elif sum(loss_votes) >= 1 and -1 not in loss_votes:
        loss_effect_trend = "expanding"
    elif sum(loss_votes) <= -1:
        loss_effect_trend = "converging"
    else:
        loss_effect_trend = "neutral"
    heat = "unknown" if n is None else "high" if n >= high_thresh else "medium" if n >= medium_thresh else "low"
    quality = "unknown" if b is None else "good" if b < .25 else "divergent" if b < .35 else "fragile"
    hot = _test(n, lambda v: v >= high_thresh)
    high_b = _test(b, lambda v: v >= .35)
    low_b = _test(b, lambda v: v < .25)
    p_change = votes[2]["change"]
    branches = [
        ("hot_fragile", _and(hot, high_b)),
        ("hot", _and(hot, low_b, _test(p, lambda v: v > 0))),
        ("warm", _and(hot, _test(b, lambda v: .25 <= v < .35))),
        ("cold", _and(_test(n, lambda v: v < medium_thresh), high_b,
                      _or(_test(p, lambda v: v < 0), _test(j, lambda v: v < .15)))),
        ("repair", _and(_test(n, lambda v: v < high_thresh), low_b,
                        _test(p_change, lambda v: v >= .005 - 1e-12),
                        None if direction == "unknown" else direction == "improving")),
    ]
    state = next((label for label, matched in branches if matched is True), None)
    if state is None:
        state = "unknown" if any(matched is None for _, matched in branches) else "mixed"
    return {
        "version": VERSION, "as_of": as_of, "phase": row.get("phase") or "unknown",
        "heat_level": heat, "quality_level": quality,
        "sentiment_direction": direction, "sentiment_state": state,
        "direction_votes": votes,
        "evidence": {
            "limit_up": n, "broken_rate": b,
            "seal_rate": 1 - b if b is not None else None,
            "limit_down": _number(row.get("limit_down")),
            "ge2_count": row.get("ge2_count"), "promo_rate": j, "promo_pool": pool,
            "limit_up_amount": _number(row.get("limit_up_amount")),
            "previous_limit_up_premium": premium, "previous_broken_performance": broken,
            "prev_lu_red_rate": red_rate,
            "prev_lu_big_loss_rate": big_loss,
            "nuclear_button_count": int(nuclear) if nuclear is not None else None,
            "nuclear_ge3_ratio": nuclear_ge3_ratio,
            "low_board_seal_rate": low_board_seal,
            "low_board_touched_count": int(low_board_touched) if low_board_touched is not None else None,
            "limit_up_median_20d": limit_up_median_20d,
            "loss_effect_trend": loss_effect_trend,
        },
        "unknown_reasons": (["收盘口径尚未确认"] if not complete else [])
        + (["涨停家数或炸板率不可计算"] if n is None or b is None else [])
        + (["方向需要此前连续5个完整同口径交易日及有效集合样本"] if direction == "unknown" else [])
        + ([premium["missing_reason"]] if premium["missing_reason"] else []),
        "universe": {"exclude_st": row.get("exclude_st"), "method_version": row.get("method_version")},
    }


def cohort_performance(frame: pl.DataFrame, calendar: list[date]) -> pl.DataFrame:
    """向量化左连接昨日集合到确切目标日，保留缺行和停牌分母。

    frame 已应用 ST 范围，但仍含停牌行；close 必须来自同一 enriched 代际。
    日历缺失时返回未知，绝不以自然日或最近一根有效行情替代。
    """
    if frame.is_empty() or "date" not in frame.columns:
        return pl.DataFrame()
    dates = frame.select(pl.col("date").cast(pl.Date)).unique().sort("date")
    columns = {
        "date": pl.Date,
        "previous_trade_date": pl.String,
        "sentiment_inputs_version": pl.String,
        "prev_lu_red_rate": pl.Float64,
        "prev_lu_big_loss_rate": pl.Float64,
        "nuclear_button_count": pl.Int64,
        "nuclear_ge3_ratio": pl.Float64,
        "low_board_seal_rate": pl.Float64,
        "low_board_touched_count": pl.Int64,
    }
    for prefix, (_, value_key) in COHORTS.items():
        columns[value_key] = pl.Float64
        columns.update({f"{prefix}_{suffix}": pl.Int64
                        for suffix in ("pool", "valid", "suspended", "missing", "limited")})
        columns[f"{prefix}_complete"] = pl.Boolean
    output = dates.with_columns([pl.lit(None, dtype=dtype).alias(key)
                                 for key, dtype in columns.items() if key != "date"])
    output = output.with_columns(pl.lit(INPUT_VERSION).alias("sentiment_inputs_version"))
    days = sorted(set(calendar))
    if not days or not {"symbol", "close"}.issubset(frame.columns):
        return output
    pairs = pl.DataFrame({"date": days[1:], "previous_trade_date": days[:-1]},
                         schema={"date": pl.Date, "previous_trade_date": pl.Date})
    defaults = {"volume": pl.Float64, "change_pct": pl.Float64, "quote_ts": pl.Int64,
                "high": pl.Float64, "raw_high": pl.Float64, "raw_low": pl.Float64,
                "consecutive_limit_ups": pl.Int64,
                "signal_limit_up": pl.Boolean, "signal_limit_down": pl.Boolean,
                "signal_broken_limit_up": pl.Boolean}
    df = frame.with_columns([pl.lit(None, dtype=dtype).alias(key)
                            for key, dtype in defaults.items() if key not in frame.columns])
    df = df.with_columns(pl.col("date").cast(pl.Date))
    if df.select(pl.struct("symbol", "date").is_duplicated().any()).item():
        raise ValueError("市场集合表现输入存在重复证券交易日")
    suspended = (pl.col("volume").eq(0) & pl.col("change_pct").eq(0)).fill_null(False)
    formal = pl.col("quote_ts").is_null()
    valid = pl.col("close").is_finite() & pl.col("close").gt(0) & formal
    limited = (pl.col("signal_limit_up") | pl.col("signal_limit_down")
               | (pl.col("raw_high").eq(pl.col("raw_low")) & pl.col("raw_high").gt(0))).fill_null(False)
    df = df.with_columns(suspended.alias("_suspended"), valid.fill_null(False).alias("_valid"),
                         formal.alias("_formal"), limited.alias("_limited"))
    result = dates.join(pairs, on="date", how="left")
    for prefix, (signal, value_key) in COHORTS.items():
        known = pl.col(signal).is_not_null()
        if prefix == "previous_broken":
            known &= pl.col("signal_limit_up").is_not_null()
        known |= pl.col("_suspended")
        source = df.group_by("date").agg(
            (known & pl.col("_formal")).all().alias(f"{prefix}_source_complete"))
        result = result.join(source.rename({"date": "previous_trade_date"}),
                             on="previous_trade_date", how="left")
        pool = df.filter(pl.col(signal).eq(True) & ~pl.col("_suspended"))
        if prefix == "previous_broken":
            pool = pool.filter(pl.col("signal_limit_up").eq(False))
        pool = pool.select("symbol", pl.col("date").alias("previous_trade_date"),
                           pl.col("close").alias("_previous_close"),
                           pl.col("_valid").alias("_previous_valid"),
                           pl.col("_limited").alias("_previous_limited"))
        pool = pool.join(pairs, on="previous_trade_date", how="inner")
        pool = pool.join(df.select("symbol", "date", "close", "high", "_suspended", "_valid",
                                   "_formal", "_limited"), on=["symbol", "date"], how="left")
        halted = (pl.col("_suspended") & pl.col("_formal")).fill_null(False)
        evaluable = (pl.col("_previous_valid") & pl.col("_valid") & ~halted).fill_null(False)
        ret = pl.col("close") / pl.col("_previous_close") - 1
        extra_aggs = []
        if prefix == "previous_limit_up":
            intraday_drop = (
                pl.col("high").is_finite() & pl.col("high").gt(0)
                & ((1 - pl.col("close") / pl.col("high")) >= 0.12)
            ).fill_null(False)
            big_loss = (ret <= -0.07) | intraday_drop
            extra_aggs = [
                (pl.col("close") > pl.col("_previous_close")).cast(pl.Float64).filter(evaluable).mean().alias("prev_lu_red_rate"),
                big_loss.cast(pl.Float64).filter(evaluable).mean().alias("prev_lu_big_loss_rate"),
            ]
        samples = pool.group_by("date").agg(
            pl.len().cast(pl.Int64).alias(f"{prefix}_pool"),
            evaluable.sum().cast(pl.Int64).alias(f"{prefix}_valid"),
            halted.sum().cast(pl.Int64).alias(f"{prefix}_suspended"),
            (~halted & ~evaluable).sum().cast(pl.Int64).alias(f"{prefix}_missing"),
            (evaluable & (pl.col("_limited") | pl.col("_previous_limited")))
            .sum().cast(pl.Int64).alias(f"{prefix}_limited"),
            ret.filter(evaluable).mean().alias(value_key),
            *extra_aggs,
        )
        result = result.join(samples, on="date", how="left")
        known_source = pl.col(f"{prefix}_source_complete").is_not_null()
        result = result.with_columns([
            pl.when(known_source).then(pl.col(f"{prefix}_{key}").fill_null(0))
            .otherwise(None).alias(f"{prefix}_{key}")
            for key in ("pool", "valid", "suspended", "missing", "limited")
        ])
        result = result.with_columns(
            (pl.col(f"{prefix}_source_complete") & pl.col(f"{prefix}_missing").eq(0))
            .alias(f"{prefix}_complete"))
    # 核按钮家数：昨日涨停或近3日(D-3..D-1)曾二板以上，今日非停牌收盘跌停
    prev_lu_set = (
        df.filter(pl.col("signal_limit_up").eq(True) & ~pl.col("_suspended"))
        .select("symbol", pl.col("date").alias("previous_trade_date"))
        .join(pairs, on="previous_trade_date", how="inner")
        .select("symbol", "date")
    )
    lookback_rows = [
        (days[i], days[i - k]) for i in range(len(days)) for k in (1, 2, 3) if i - k >= 0
    ]
    if lookback_rows:
        lb_df = pl.DataFrame(lookback_rows, schema={"date": pl.Date, "_src": pl.Date}, orient="row")
        recent_ge2 = (
            df.filter(pl.col("consecutive_limit_ups").ge(2).fill_null(False) & ~pl.col("_suspended"))
            .select("symbol", pl.col("date").alias("_src"))
            .join(lb_df, on="_src", how="inner")
            .select("symbol", "date")
        )
        watch_set = pl.concat([prev_lu_set, recent_ge2]).unique()
    else:
        watch_set = prev_lu_set.unique()
    limit_down_today = df.filter(
        pl.col("signal_limit_down").eq(True) & pl.col("_formal") & ~pl.col("_suspended")
    ).select("symbol", "date")
    prev_consec = (
        df.select(
            "symbol",
            pl.col("date").alias("previous_trade_date"),
            pl.col("consecutive_limit_ups").cast(pl.Int64).alias("_prev_consec"),
        )
        .join(pairs, on="previous_trade_date", how="inner")
        .select("symbol", "date", "_prev_consec")
    )
    nuclear = (
        watch_set.join(limit_down_today, on=["symbol", "date"], how="inner")
        .join(prev_consec, on=["symbol", "date"], how="left")
        .group_by("date")
        .agg(
            pl.len().cast(pl.Int64).alias("nuclear_button_count"),
            pl.col("_prev_consec").ge(3).fill_null(False).sum().cast(pl.Int64).alias("_nuclear_ge3_count"),
        )
    )
    lb_status = df.group_by("date").agg(
        ((pl.col("consecutive_limit_ups").is_not_null() | pl.col("_suspended")) & pl.col("_formal"))
        .all().alias("_lb_ok")
    )
    prev_lb_status = lb_status.rename({"date": "previous_trade_date", "_lb_ok": "_prev_lb_ok"})
    today_ld_status = df.group_by("date").agg(
        (pl.col("_formal").all() & (pl.col("signal_limit_down").is_not_null().any() | pl.col("_suspended").all()))
        .alias("_today_ld_ok")
    )
    today_touch_status = df.group_by("date").agg(
        (
            (
                (pl.col("signal_limit_up").is_not_null() & pl.col("signal_broken_limit_up").is_not_null())
                | pl.col("_suspended")
            )
            & pl.col("_formal")
        ).all().alias("_today_touch_ok")
    )
    low_board = (
        df.filter(~pl.col("_suspended") & pl.col("_formal"))
        .select("symbol", "date", "signal_limit_up", "signal_broken_limit_up")
        .join(prev_consec, on=["symbol", "date"], how="inner")
        .filter(
            pl.col("_prev_consec").is_in([0, 1])
            & (pl.col("signal_limit_up").eq(True) | pl.col("signal_broken_limit_up").eq(True))
        )
        .group_by("date")
        .agg(
            pl.len().cast(pl.Int64).alias("low_board_touched_count"),
            pl.col("signal_limit_up").eq(True).sum().cast(pl.Int64).alias("_low_board_sealed_count"),
        )
    )
    req_ge2_rows = [
        (days[i], days[i - k]) for i in range(len(days)) for k in (2, 3) if i - k >= 0
    ]
    if req_ge2_rows:
        req_df = pl.DataFrame(req_ge2_rows, schema={"date": pl.Date, "_src": pl.Date}, orient="row")
        req_agg = (
            req_df.join(lb_status.rename({"date": "_src"}), on="_src", how="left")
            .group_by("date")
            .agg(pl.col("_lb_ok").fill_null(False).all().alias("_nuclear_lookback_ok"))
        )
        result = result.join(req_agg, on="date", how="left")
    else:
        result = result.with_columns(pl.lit(True).alias("_nuclear_lookback_ok"))
    nuclear_ok = (
        pl.col("previous_limit_up_source_complete").eq(True)
        & pl.col("_nuclear_lookback_ok").fill_null(True)
        & pl.col("_today_ld_ok").fill_null(False)
    )
    low_board_ok = pl.col("_prev_lb_ok").eq(True) & pl.col("_today_touch_ok").eq(True)
    result = (
        result.join(prev_lb_status, on="previous_trade_date", how="left")
        .join(today_ld_status, on="date", how="left")
        .join(today_touch_status, on="date", how="left")
        .join(nuclear, on="date", how="left")
        .join(low_board, on="date", how="left")
        .with_columns(
            pl.when(nuclear_ok)
            .then(pl.col("nuclear_button_count").fill_null(0))
            .otherwise(None)
            .alias("nuclear_button_count"),
            pl.when(nuclear_ok & pl.col("_prev_lb_ok").eq(True) & (pl.col("nuclear_button_count").fill_null(0) > 0))
            .then(pl.col("_nuclear_ge3_count").fill_null(0).cast(pl.Float64) / pl.col("nuclear_button_count").cast(pl.Float64))
            .otherwise(None)
            .alias("nuclear_ge3_ratio"),
            pl.when(low_board_ok)
            .then(pl.col("low_board_touched_count").fill_null(0))
            .otherwise(None)
            .alias("low_board_touched_count"),
            pl.when(low_board_ok & (pl.col("low_board_touched_count").fill_null(0) > 0))
            .then(pl.col("_low_board_sealed_count").fill_null(0).cast(pl.Float64) / pl.col("low_board_touched_count").cast(pl.Float64))
            .otherwise(None)
            .alias("low_board_seal_rate"),
        )
    )
    return result.with_columns(
        pl.col("previous_trade_date").cast(pl.String),
        pl.lit(INPUT_VERSION).alias("sentiment_inputs_version"),
    ).select(list(columns))


def compute_style_spread(frame: pl.DataFrame, calendar: list[date], target_day: date | None = None) -> dict:
    """计算近5日三池(20cm弹性/10cm连板/20亿+大容量)等权累计收益与领涨风格。"""
    days = sorted(set(calendar))
    if target_day is not None:
        days = [d for d in days if d <= target_day]
    if frame.is_empty() or len(days) < 6 or not {"symbol", "date", "close"}.issubset(frame.columns):
        return {"as_of": days[-1].isoformat() if days else None, "pools": {}, "leading_style": None}
    as_of_day = days[-1]
    start_day = days[-6]
    win_days = days[-5:]
    sub = frame.with_columns(pl.col("date").cast(pl.Date)).filter(pl.col("date").is_in([start_day, *win_days]))
    if "quote_ts" in sub.columns:
        sub = sub.filter(pl.col("quote_ts").is_null())
    if sub.is_empty():
        return {"as_of": as_of_day.isoformat(), "pools": {}, "leading_style": None}
    for col, dtype in (("change_pct", pl.Float64), ("consecutive_limit_ups", pl.Int64), ("amount", pl.Float64)):
        if col not in sub.columns:
            sub = sub.with_columns(pl.lit(None, dtype=dtype).alias(col))
    c_start = sub.filter(pl.col("date") == start_day).select("symbol", pl.col("close").alias("_c0"))
    c_end = sub.filter(pl.col("date") == as_of_day).select("symbol", pl.col("close").alias("_c1"))
    ret_df = c_start.join(c_end, on="symbol", how="inner").filter(
        pl.col("_c0").is_finite() & (pl.col("_c0") > 0) & pl.col("_c1").is_finite() & (pl.col("_c1") > 0)
    ).with_columns((pl.col("_c1") / pl.col("_c0") - 1).alias("_ret5"))
    win = sub.filter(pl.col("date").is_in(win_days))
    agg = win.group_by("symbol").agg(
        (pl.col("change_pct") >= 0.07).any().fill_null(False).alias("_hit_7pct"),
        (pl.col("consecutive_limit_ups") >= 2).any().fill_null(False).alias("_hit_ge2"),
        pl.col("amount").mean().alias("_amt_mean_5d"),
    ).join(ret_df.select("symbol", "_ret5"), on="symbol", how="inner")
    is_gem = pl.col("symbol").str.contains(r"^30[01]\d{3}\.SZ$")
    is_main = pl.col("symbol").str.contains(r"^(60|00)\d{4}\.(SH|SZ)$")
    pools_spec = {
        "chinext_20cm": is_gem & pl.col("_hit_7pct"),
        "main_boards": is_main & pl.col("_hit_ge2"),
        "large_cap_20b": pl.col("_amt_mean_5d") >= 2e9,
    }
    pools = {}
    for key, cond in pools_spec.items():
        matched = agg.filter(cond)
        pools[key] = {
            "count": matched.height,
            "return_5d": round(float(matched["_ret5"].mean()), 6) if matched.height > 0 else None,
        }
    ranked = [(k, v["return_5d"]) for k, v in pools.items() if v["return_5d"] is not None]
    leading = max(ranked, key=lambda item: item[1])[0] if ranked else None
    return {"as_of": as_of_day.isoformat(), "pools": pools, "leading_style": leading}
