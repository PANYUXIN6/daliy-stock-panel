"""市场环境(regime)计算 — 纯函数模块。

职责: 从已算好的 enriched 数据(含信号列)按日聚合环境指标, 用规则引擎分类离散状态,
持久化为时序表。不重算指标(不走 compute_indicators), 不依赖 quote/depth service。

性能设计:
- run_regime_batch 用 polars group_by("date").agg(...) 一次聚合多日, 非逐日循环。
- 数据走 repo.get_enriched_range(内存缓存, 已含信号列); 缓存不覆盖时走 scan_parquet 慢路径。

与 market_overview_builder 的区别:
- overview 面向单日详情(实时总览), 重算指标。
- regime 面向多日聚合统计(时序分析), 只聚合不重算。
"""
from __future__ import annotations

import logging
import math
from datetime import date
from pathlib import Path
from statistics import median

import polars as pl

from app.market_time import cn_now, cn_today
from app.polars_guard import guarded_collect
from app.services.fs_utils import atomic_write_parquet
from app.services.market_sentiment import cohort_performance
from app.services.sentiment_observations import VERSION, filter_universe

logger = logging.getLogger(__name__)

# ───────────────────────── 状态分类阈值(可调) ─────────────────────────
# 评分模型对齐看板情绪分(market_overview_builder): 采用 _score(low,high) 归一化
# (比多点插值简洁、不易设错), 4 个轻量维度(赚钱/投机/抗跌/趋势), 阈值与看板统一。
# 设计取舍: 不复制看板的"量能/主线"维度 — 它们依赖 vol_ratio_5d/概念主线等重列,
# 全量回填补算会爆内存; 这两维对历史择时影响小, 且用户可在看板单独查看。

WEIGHTS = {
    "profit": 0.35,        # 赚钱(涨家数/均涨幅/中位涨幅/强弱差) — 最反映赚钱难度
    "speculation": 0.25,   # 投机(涨停数/封板率/连板高度)
    "resilience": 0.20,    # 抗跌(跌家数/大跌股占比) — 识别弱势的关键, 原模型缺失
    "trend": 0.20,         # 趋势(指数涨幅/MA20上方占比)
}

# 离散状态阈值(与看板情绪分统一)
STATE_STRONG = 70       # >= 强势
STATE_LEAN_STRONG = 55  # 55-70 偏强
STATE_RANGE = 45        # 45-55 震荡
STATE_LEAN_WEAK = 30    # 30-45 偏弱
# < 30 弱势

STATE_LABELS = {
    "unavailable": "不可计算",
    "strong": "强势",
    "lean_strong": "偏强",
    "range": "震荡",
    "lean_weak": "偏弱",
    "weak": "弱势",
}


def _score(value: float, low: float, high: float) -> float:
    """归一化: 把 value 在 [low, high] 区间线性映射到 [0, 100], 钳制边界。

    与看板 market_overview_builder._score 同款。low/high 用 A 股真实分位数校准。
    """
    if high <= low:
        return 50.0
    if not math.isfinite(value):
        # 非有限输入(inf/-inf/nan)不在 [low, high] 映射域内。原先直接 round() 会抛
        # OverflowError(inf) / ValueError(nan) ⇒ 单个坏值中断整段 regime 计算
        # (2026-09-15: 停牌补零 ⇒ avg_pct=inf ⇒ regime_history 停更)。取中性 50 =
        # "该维度不可计算", 既不伪造看多也不伪造看空。
        return 50.0
    return float(max(0, min(100, round((value - low) / (high - low) * 100))))


def _valid_metric(metrics: dict, key: str) -> bool:
    value = metrics.get(key)
    return value is not None and math.isfinite(value)


def _compute_subscores(metrics: dict) -> dict:
    """计算 4 个子维度分 + 综合分(未取整)。任一必填输入缺失或非有限则该维度为 None。

    返回 {profit, speculation, resilience, trend, score(float | None, 0-100)}。
    _score 的 low/high 用 A 股 2022-2026 真实 p15/p85 分位数校准,
    使各子分 ~70% 数据落在 15-85 分, 综合分呈健康钟形(避免两极化/挤压震荡)。
    """
    profit = (
        _score(metrics["up_pct"], 21, 75) * 0.45
        + _score(metrics["avg_pct"] * 100, -1.2, 1.3) * 0.25
        + _score(metrics["median_pct"] * 100, -1.2, 1.3) * 0.20
        + _score(metrics["strong_diff_pct"], -13, 14) * 0.10
    ) if all(_valid_metric(metrics, k) for k in ("up_pct", "avg_pct", "median_pct", "strong_diff_pct")) else None

    speculation = (
        _score(metrics["limit_up"], 35, 97) * 0.30
        + _score(metrics["seal_rate"] * 100, 57, 75) * 0.40
        + _score(metrics["max_consecutive"], 4, 9) * 0.30
    ) if all(_valid_metric(metrics, k) for k in ("limit_up", "seal_rate", "max_consecutive")) else None

    resilience = (
        100 - _score(metrics["strong_down_pct"], 2, 18)
    ) if _valid_metric(metrics, "strong_down_pct") else None

    trend = (
        _score(metrics["index_pct"] * 100, -2.5, 2.5) * 0.50
        + _score(metrics["above_ma20_pct"] * 100, 22, 76) * 0.50
    ) if all(_valid_metric(metrics, k) for k in ("index_pct", "above_ma20_pct")) else None

    result = {
        "profit": profit,
        "speculation": speculation,
        "resilience": resilience,
        "trend": trend,
    }
    result["score"] = (
        sum(result[k] * w for k, w in WEIGHTS.items())
        if all(result[k] is not None for k in WEIGHTS)
        else None
    )
    return result


def classify_state(metrics: dict) -> tuple[str, int | None]:
    """规则引擎: 4 维指标 → 离散状态 + 综合分(0-100)。

    对齐看板情绪分的轻量维度(去掉量能/主线以控制内存):
    - 赚钱 profit: 涨家数占比 + 均涨幅 + 中位涨幅 + 强弱差
    - 投机 speculation: 涨停数 + 封板率 + 连板高度
    - 抗跌 resilience: 跌家数占比 + 大跌股占比(大跌日此项暴跌 → 总分进 weak)
    - 趋势 trend: 指数涨幅 + MA20 上方占比

    metrics 期望字段(由 _aggregate_daily 聚合):
      up_pct, down_pct, avg_pct, median_pct, strong_up_pct, strong_down_pct,
      strong_diff_pct, limit_up, seal_rate(0-1), max_consecutive,
      index_pct(小数), above_ma20_pct(0-1)
    """
    sub = _compute_subscores(metrics)
    if sub["score"] is None:
        return "unavailable", None
    score = max(0, min(100, round(sub["score"])))

    if score >= STATE_STRONG:
        state = "strong"
    elif score >= STATE_LEAN_STRONG:
        state = "lean_strong"
    elif score >= STATE_RANGE:
        state = "range"
    elif score >= STATE_LEAN_WEAK:
        state = "lean_weak"
    else:
        state = "weak"
    return state, score


# ───────────────────────── 批量聚合 ─────────────────────────

def _aggregate_daily(df: pl.DataFrame, index_pct_map: dict | None = None) -> pl.DataFrame:
    """对多日多 symbol 的 enriched DataFrame 按 date 聚合环境指标。

    纯 polars 聚合, 不重算指标(假设 df 已含 signal_*/change_pct/ma20 等列)。
    index_pct_map: {date: 指数涨幅} 可选, 由调用方从指数数据预先算好。
    梯队指标(首板/N板宽度/晋级率)由 market_phase 提供; phase 列不在此算
    (需要完整日序做平滑), 由 refresh_phase_labels 在 upsert 后统一重标。
    """
    from datetime import time as dt_time

    # 本地环境统计按连续竞价收盘确认；历史快照修补另校验盘后交易结束。
    close_cutoff = dt_time(15, 0)
    from app.services.market_phase import (
        finalize_ladder_row,
        ladder_daily_aggs,
        ladder_promo_aggs,
        with_prev_consecutive,
    )

    df = filter_universe(df)
    needed = ["date", "change_pct", "amount", "signal_limit_up",
              "signal_limit_down", "signal_broken_limit_up",
              "consecutive_limit_ups", "close", "ma20", "ma60"]
    avail = [c for c in needed if c in df.columns]
    if "date" not in avail or "change_pct" not in avail:
        return pl.DataFrame()

    now = cn_now()
    complete = (pl.col("date") < now.date()) | (
        (pl.col("date") == now.date()) & pl.lit(now.time() >= close_cutoff)
    )
    if "quote_ts" in df.columns:
        # Null timestamps are authoritative daily history. Every live row must
        # belong to this day's close; a newer stock cannot certify stale peers.
        midnight = pl.col("date").cast(pl.Datetime("ms")).dt.replace_time_zone("Asia/Shanghai").dt.timestamp("ms")
        close_ms = midnight + (close_cutoff.hour * 60 + close_cutoff.minute) * 60_000
        complete &= pl.col("quote_ts").is_null() | pl.col("quote_ts").cast(
            pl.Int64, strict=False
        ).is_between(close_ms, midnight + 86_400_000, closed="left")

    if "consecutive_limit_ups" in avail and "symbol" in df.columns:
        df = with_prev_consecutive(df)

    # 基础聚合 — 全部用 group_by 一次性向量化算出, 避免逐日 filter 扫全表(OOM/超时元凶)。
    if "close" not in df.columns:
        df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias("close"))
    df = df.with_columns(pl.when(pl.col("change_pct").is_finite()).then(pl.col("change_pct")).otherwise(None).alias("change_pct"))
    for ma in ("ma20", "ma60"):
        if ma not in df.columns:
            df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias(ma))
    grouped = df.group_by("date").agg(
        complete.fill_null(False).all().alias("is_complete_day"),
        *[
            pl.col("change_pct").gt(0).sum().alias("up_count")
            if "change_pct" in avail else pl.lit(0).alias("up_count"),
            pl.col("change_pct").lt(0).sum().alias("down_count")
            if "change_pct" in avail else pl.lit(0).alias("down_count"),
            pl.len().alias("total_count"),
            pl.col("change_pct").is_finite().sum().alias("change_valid_count"),
        ],
        # 新增: 涨跌幅分布(赚钱/抗跌维度所需) — 全部向量化, 一次算出
        *(
            [
                pl.col("change_pct").filter(pl.col("change_pct").is_finite()).mean().alias("avg_pct"),
                pl.col("change_pct").filter(pl.col("change_pct").is_finite()).median().alias("median_pct"),
                pl.col("change_pct").ge(0.03).sum().alias("strong_up_count"),
                pl.col("change_pct").le(-0.03).sum().alias("strong_down_count"),
            ]
            if "change_pct" in avail else [
                pl.lit(0).alias("avg_pct"), pl.lit(0).alias("median_pct"),
                pl.lit(0).alias("strong_up_count"), pl.lit(0).alias("strong_down_count"),
            ]
        ),
        *(
            [pl.col("signal_limit_up").cast(pl.Boolean).sum().alias("limit_up")]
            if "signal_limit_up" in avail else [pl.lit(0).alias("limit_up")]
        ),
        *(
            [pl.when(pl.col("signal_limit_up").is_not_null().all()
                     & (pl.col("amount").is_finite() & pl.col("amount").ge(0))
                     .filter(pl.col("signal_limit_up").eq(True)).fill_null(False).all())
             .then(pl.col("amount").filter(pl.col("signal_limit_up").eq(True)).sum())
             .otherwise(None).alias("limit_up_amount")]
            if {"signal_limit_up", "amount"}.issubset(avail)
            else [pl.lit(None, dtype=pl.Float64).alias("limit_up_amount")]
        ),
        *(
            [pl.col("signal_limit_down").cast(pl.Boolean).sum().alias("limit_down")]
            if "signal_limit_down" in avail else [pl.lit(0).alias("limit_down")]
        ),
        *(
            [pl.col("signal_broken_limit_up").cast(pl.Boolean).sum().alias("broken_limit")]
            if "signal_broken_limit_up" in avail else [pl.lit(0).alias("broken_limit")]
        ),
        *(
            [pl.col("consecutive_limit_ups").max().alias("max_consecutive")]
            if "consecutive_limit_ups" in avail else [pl.lit(0).alias("max_consecutive")]
        ),
        *(
            [pl.when(pl.col("amount").is_finite().fill_null(False).all()).then(pl.col("amount").sum()).otherwise(None).alias("total_amount")]
            if "amount" in avail else [pl.lit(None).alias("total_amount")]
        ),
        *(
            [pl.col("amount").mean().alias("avg_amount")]
            if "amount" in avail else [pl.lit(0).alias("avg_amount")]
        ),
        *[expr for ma in ("ma20", "ma60") for expr in (
            (pl.col(ma).is_finite() & (pl.col(ma) > 0) & pl.col("close").is_finite() & (pl.col("close") > 0)).sum().alias(f"{ma}_valid_count"),
            (pl.col(ma).is_finite() & (pl.col(ma) > 0) & pl.col("close").is_finite() & (pl.col("close") > 0) & (pl.col("close") > pl.col(ma))).sum().alias(f"{ma}_above_count"),
        )],
        *[pl.col(c).count().alias(f"{c}_valid") for c in
          ("signal_limit_up", "signal_limit_down", "signal_broken_limit_up", "consecutive_limit_ups") if c in avail],
        # 梯队指标(阶段判定所需): 首板/N板宽度/非空档位数; 晋级率需 _prev_consec
        *(
            ladder_daily_aggs()
            if "consecutive_limit_ups" in avail else []
        ),
        *(
            ladder_promo_aggs()
            if "consecutive_limit_ups" in avail and "_prev_consec" in df.columns else []
        ),
    ).sort("date")

    # 转成 dict 列表做分类(规则引擎需逐日算, 但只扫 grouped 行数=天数, 不再回扫全表)
    index_pct_map = index_pct_map or {}
    rows = []
    for r in grouped.iter_rows(named=True):
        up = r.get("up_count", 0) or 0
        down = r.get("down_count", 0) or 0
        total = r.get("total_count", 0) or 0
        limit_up = r.get("limit_up", 0) or 0
        broken = r.get("broken_limit", 0) or 0
        # MA20 上方占比: 来自向量化聚合 (None→0)
        valid_cnt = r.get("ma20_valid_count") or 0
        above_cnt = r.get("ma20_above_count") or 0
        ma20_above = (above_cnt / valid_cnt) if valid_cnt > 0 else None
        valid_change = r["change_valid_count"]
        # 涨跌幅分布(占比, 0-100)
        up_pct = (up / valid_change * 100) if valid_change > 0 else None
        down_pct = (down / valid_change * 100) if valid_change > 0 else None
        strong_up_pct = ((r.get("strong_up_count", 0) or 0) / valid_change * 100) if valid_change > 0 else None
        strong_down_pct = ((r.get("strong_down_count", 0) or 0) / valid_change * 100) if valid_change > 0 else None
        avg_pct = r.get("avg_pct")
        median_pct = r.get("median_pct")
        metrics = {
            "limit_up": limit_up,
            "limit_down": r.get("limit_down", 0) or 0,
            "broken_limit": broken,
            "max_consecutive": r.get("max_consecutive", 0) or 0,
            "seal_rate": (limit_up / (limit_up + broken)) if (limit_up + broken) > 0 else None,
            "up_count": up,
            "down_count": down,
            "up_ratio": (up / down) if down > 0 else (float(up) if up > 0 else 1.0),
            "index_pct": index_pct_map.get(r["date"]),
            "above_ma20_pct": ma20_above,
            "total_amount": r.get("total_amount"),
            "avg_turnover": r.get("avg_amount", 0) or 0,
            # 新模型所需(对齐看板)
            "up_pct": up_pct,
            "down_pct": down_pct,
            "avg_pct": avg_pct,
            "median_pct": median_pct,
            "strong_up_pct": strong_up_pct,
            "strong_down_pct": strong_down_pct,
            "strong_diff_pct": strong_up_pct - strong_down_pct if valid_change else None,
        }
        for key, source in {"limit_up": "signal_limit_up", "limit_down": "signal_limit_down", "max_consecutive": "consecutive_limit_ups"}.items():
            if source not in avail or r.get(f"{source}_valid", 0) < total:
                metrics[key] = None
        if any(r.get(f"{source}_valid", 0) < total for source in ("signal_limit_up", "signal_broken_limit_up")) or not {"signal_limit_up", "signal_broken_limit_up"}.issubset(avail):
            metrics["seal_rate"] = None
        state, score = classify_state(metrics)
        # 4 个子维度分(供趋势图展示"综合分由什么驱动" + 未来策略按子维度过滤)
        sub = _compute_subscores(metrics)
        rows.append({
            "date": r["date"],
            "method_version": VERSION,
            "is_complete_day": r["is_complete_day"],
            "total_count": total,
            "change_valid_count": valid_change,
            "up_pct": up_pct, "down_pct": down_pct,
            "ma20_valid_count": valid_cnt,
            "ma60_valid_count": r["ma60_valid_count"],
            "above_ma60_pct": r["ma60_above_count"] / r["ma60_valid_count"] if r["ma60_valid_count"] else None,
            "touched_limit": limit_up + broken if all(r.get(f"{c}_valid", 0) == total for c in ("signal_limit_up", "signal_broken_limit_up")) else None,
            "broken_rate": broken / (limit_up + broken) if limit_up + broken and metrics["seal_rate"] is not None else None,
            "limit_up_pct": limit_up / total * 100 if total and metrics["limit_up"] is not None else None,
            "limit_down_pct": metrics["limit_down"] / total * 100 if total and metrics["limit_down"] is not None else None,
            "state": state,
            "score": score,
            "limit_up": metrics["limit_up"],
            "limit_up_amount": r.get("limit_up_amount"),
            "limit_down": metrics["limit_down"],
            "broken_limit": broken if r.get("signal_broken_limit_up_valid", 0) == total else None,
            "max_consecutive": metrics["max_consecutive"],
            "seal_rate": round(metrics["seal_rate"], 4) if metrics["seal_rate"] is not None else None,
            "up_count": up,
            "down_count": down,
            "up_ratio": round(metrics["up_ratio"], 4),
            "index_pct": round(metrics["index_pct"], 4) if metrics["index_pct"] is not None else None,
            "above_ma20_pct": ma20_above,
            "total_amount": metrics["total_amount"],
            "avg_turnover": metrics["avg_turnover"],
            # 新增列(供未来策略按强势股占比等过滤)
            "avg_pct": round(avg_pct, 4) if avg_pct is not None else None,
            "median_pct": round(median_pct, 4) if median_pct is not None else None,
            "strong_up_pct": round(strong_up_pct, 4) if strong_up_pct is not None else None,
            "strong_down_pct": round(strong_down_pct, 4) if strong_down_pct is not None else None,
            # 4 个子维度分(0-100, 综合分加权来源): 赚钱/投机/抗跌/趋势
            "profit_score": round(sub["profit"]) if sub["profit"] is not None else None,
            "speculation_score": round(sub["speculation"]) if sub["speculation"] is not None else None,
            "resilience_score": round(sub["resilience"]) if sub["resilience"] is not None else None,
            "trend_score": round(sub["trend"]) if sub["trend"] is not None else None,
            # 梯队指标(阶段判定所需); phase 由 refresh_phase_labels 统一重标
            **(finalize_ladder_row(r) if "consecutive_limit_ups" in avail else dict.fromkeys(["first_board", "ge2_count", "ge3_count", "ge5_count", "promo_rate", "promo_pool", "ladder_completeness"])),
        })
    return pl.DataFrame(rows) if rows else pl.DataFrame()


# 全量回填分批参数(控制内存峰值) —— 实际值从用户偏好读取(preferences.get_regime_*),
# 这里的常量仅作 fallback(偏好读取失败时)和文档说明:
# - batch_days: 每批目标交易日数。越小内存越省、批次越多越慢; ma20 需 20 交易日。
# - warmup_days: 每批前缀预热天数(日历日), 必须 > ma20 的 20 交易日(≈28 日历日)。
_REGIME_BATCH_DAYS_DEFAULT = 60
_REGIME_WARMUP_DAYS_DEFAULT = 40


def _compute_batch(repo, enriched_dir, instruments, historical_shares,
                   batch_start: date, batch_end: date, warmup_days: int) -> pl.DataFrame:
    """单批: 读 [batch_start-warmup, batch_end] → 算指标 → 截断回 [batch_start, batch_end]。

    warmup 前缀保证每批边界的滚动窗口指标(ma20)正确, 不依赖相邻批次。
    返回目标区间(不含 warmup)的含指标列 DataFrame。
    """
    from datetime import timedelta

    from app.indicators.pipeline import compute_indicators, compute_limit_signals
    from app.services.market_mainline import _enriched_files_in_range

    warmup_start = batch_start - timedelta(days=warmup_days)
    files = _enriched_files_in_range(enriched_dir, warmup_start, batch_end) if enriched_dir.is_dir() else []
    if not files:
        return pl.DataFrame()
    df = guarded_collect(
        pl.scan_parquet(files).filter(
            (pl.col("date") >= warmup_start) & (pl.col("date") <= batch_end)
        )
    )
    if df.is_empty():
        return pl.DataFrame()
    # 新评分模型只需 change_pct(赚钱/抗跌维) + ma20(趋势维); 不再需要 vol_ratio_5d
    # (compute_limit_signals 文档虽提及但函数体未实际使用, 已验证可安全省去 → 省内存)
    df = compute_indicators(df, needed={"change_pct", "ma20", "ma60"})
    if instruments is not None and not instruments.is_empty():
        df = compute_limit_signals(
            df, instruments,
            needed={"signal_limit_up", "signal_limit_down", "signal_broken_limit_up"},
            historical_shares=historical_shares,
        )
    # 晋级率需要昨日连板数: 在裁掉 warmup 之前先按 symbol 平移,
    # 保证每批首日的 _prev_consec 来自 warmup 的最后一个交易日而非 null。
    from app.services.market_phase import with_prev_consecutive
    df = with_prev_consecutive(df)
    # 保留批前最多 3 个交易日(D-3..D-1)供昨日集合及近 3 日核按钮窗口计算；聚合后再裁回本批目标区间。
    prior_dates = sorted(df.filter(pl.col("date") < batch_start)["date"].unique().to_list())
    keep_start = prior_dates[-3] if len(prior_dates) >= 3 else (prior_dates[0] if prior_dates else batch_start)
    return df.filter((pl.col("date") >= keep_start) & (pl.col("date") <= batch_end))


def _aggregate_with_cohorts(df, repo, start, end, index_pct_map):
    from app.services.market_phase import with_prev_consecutive
    from app.services.trading_day import calendar_status

    calendar = [date.fromisoformat(day) for day in calendar_status(repo.store.data_dir).get("days", [])]
    if {"symbol", "consecutive_limit_ups"}.issubset(df.columns):
        df = with_prev_consecutive(df)
        days = sorted(set(calendar))
        expected = pl.DataFrame({"date": days, "_calendar_previous": [None, *days[:-1]] if days else []},
                                schema={"date": pl.Date, "_calendar_previous": pl.Date})
        df = df.join(expected, on="date", how="left").with_columns(
            pl.when(pl.col("_prev_consec_date") == pl.col("_calendar_previous"))
            .then(pl.col("_prev_consec")).otherwise(None).alias("_prev_consec"),
            pl.col("_calendar_previous").alias("_prev_market_date"),
        ).drop("_calendar_previous")
    cohorts = cohort_performance(df, calendar)
    daily = _aggregate_daily(df.filter(pl.col("date").is_between(start, end)), index_pct_map)
    return daily.join(cohorts, on="date", how="left") if not daily.is_empty() and not cohorts.is_empty() else daily


def _filter_excluded_symbols(df: pl.DataFrame, excluded_symbols: list[str]) -> pl.DataFrame:
    if excluded_symbols and "symbol" in df.columns:
        return df.filter(~pl.col("symbol").str.to_uppercase().is_in(excluded_symbols))
    return df


def _scan_enriched_fallback(
    repo,
    start: date,
    end: date,
    *,
    index_pct_map: dict | None = None,
    excluded_symbols: list[str] | None = None,
) -> pl.DataFrame | None:
    """缓存不覆盖时的慢路径: 分批扫描并直接返回日级环境聚合。

    仅在 regime 首次全量回填或缓存未预热时触发。

    内存控制(关键, 两层优化):
    1. needed 白名单: regime 只需 change_pct/ma20/涨跌停信号等少数列, 不用 compute_all
       算 72 列全套指标(那会让全量峰值达 6.8GB)。
    2. 分批: 每批带 warmup 前缀算完后立即聚合为日级行, 不保留跨批个股明细。
       batch_days / warmup_days 由用户偏好控制(数据页「市场环境」卡片设置),
       峰值随单批大小受控, 不再随完整历史长度线性增长。
    必须传入 instruments(涨跌停价表), 否则 compute_limit_signals 会跳过涨跌停信号。
    """
    try:
        from app.services import preferences
        batch_days = preferences.get_regime_batch_days()
        warmup_days = max(120, preferences.get_regime_warmup_days())
    except Exception:  # noqa: BLE001
        batch_days = _REGIME_BATCH_DAYS_DEFAULT
        warmup_days = _REGIME_WARMUP_DAYS_DEFAULT

    try:
        enriched_dir = repo.store.data_dir / "kline_daily_enriched"
        if not enriched_dir.exists():
            return None
        excluded_symbols = excluded_symbols or []
        instruments = repo.get_instruments()
        historical_shares = repo.get_historical_shares()

        # 收集目标区间内所有交易日, 决定是否分批
        target_dates = sorted(d for d in enriched_date_set(repo)
                              if start <= d <= end)
        if not target_dates:
            return None

        # 小范围: 单次算(无分批开销)
        if len(target_dates) <= batch_days:
            df = _compute_batch(repo, enriched_dir, instruments, historical_shares,
                                target_dates[0], target_dates[-1], warmup_days)
            if df.is_empty():
                return None
            df = _filter_excluded_symbols(df, excluded_symbols)
            result = _aggregate_with_cohorts(df, repo, start, end, index_pct_map)
            return result if not result.is_empty() else None

        # 大范围: 每批个股明细立即压缩为日级行, 只保留小型聚合结果。
        batches = [
            (target_dates[i], target_dates[min(i + batch_days - 1, len(target_dates) - 1)])
            for i in range(0, len(target_dates), batch_days)
        ]
        logger.info("regime fallback: %d 天分 %d 批逐批聚合 (每批≤%d天 + %d天warmup)",
                    len(target_dates), len(batches), batch_days, warmup_days)
        daily_parts: list[pl.DataFrame] = []
        for bs, be in batches:
            df = _compute_batch(repo, enriched_dir, instruments, historical_shares, bs, be, warmup_days)
            if df.is_empty():
                continue
            df = _filter_excluded_symbols(df, excluded_symbols)
            daily = _aggregate_with_cohorts(df, repo, bs, be, index_pct_map)
            if not daily.is_empty():
                daily_parts.append(daily)
        if not daily_parts:
            return None
        return pl.concat(daily_parts, how="vertical_relaxed")
    except Exception as e:  # noqa: BLE001
        logger.warning("regime scan_enriched_fallback failed: %s", e)
        return None


def _load_index_pct(repo, start: date, end: date, symbol: str = "000001.SH") -> dict:
    """读取主力指数日K, 算每日涨幅 → {date: pct}。指数数量少, 单次读取可接受。"""
    try:
        df = repo.get_index_daily(symbol, start, end, columns=["date", "change_pct"])
        if df.is_empty() or "change_pct" not in df.columns:
            return {}
        return {r["date"]: float(r["change_pct"]) for r in df.iter_rows(named=True) if r["change_pct"] is not None and math.isfinite(r["change_pct"])}
    except Exception as e:  # noqa: BLE001
        logger.warning("regime load_index_pct failed: %s", e)
        return {}


def run_regime_batch(repo, start: date, end: date) -> pl.DataFrame:
    """批算 [start, end] 的环境时序。

    性能: 优先 repo.get_enriched_range(内存缓存); 缓存不覆盖走 scan_parquet 慢路径。
    按 date group_by 聚合, 不逐日重算。返回完整时序 DataFrame(可能为空)。
    """
    if start > end:
        return pl.DataFrame()

    # 指数涨幅(主力指数)
    index_pct_map = _load_index_pct(repo, start, end)

    # 口径: 默认剔除风险警示(ST)股(与主线统计同一开关) — 主板 ST 在 2026-07 前
    # 享 5% 涨跌幅且是跨行业状态桶, 混入会系统性抬高涨停宽度/高度(弱市炒 ST 尤甚)。
    # 涨跌家数/MA20 占比等宽度指标几乎不受影响。切换口径需全量重算 regime。
    try:
        from app.services import preferences as _prefs_st
        exclude_st = _prefs_st.get_sentiment_exclude_st()
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
        logger.debug("市场环境风险警示过滤偏好读取失败", exc_info=True)
        exclude_st = True
    excluded_symbols: list[str] = []
    if exclude_st:
        from app.services.market_mainline import load_risk_warning_symbols

        st_syms = load_risk_warning_symbols(repo.store.data_dir)
        excluded_symbols = sorted(st_syms)

    # enriched 多日数据(优先缓存)。慢路径在每批内部完成过滤和日级聚合,
    # 避免把所有批次的个股明细同时保留到最终 group_by。
    # 单日增量与分批须回溯 start 前第 3 个市场交易日(D-3..D-1)，保障晋级率与近 3 日二板核按钮口径一致。
    from app.services.trading_day import calendar_status

    calendar = [date.fromisoformat(day) for day in calendar_status(repo.store.data_dir).get("days", [])]
    prior_dates = sorted(d for d in calendar if d < start)
    if not prior_dates:
        prior_dates = sorted(d for d in enriched_date_set(repo) if d < start)
    lookback_start = prior_dates[-3] if len(prior_dates) >= 3 else (prior_dates[0] if prior_dates else start)
    df = repo.get_enriched_range(lookback_start, end)
    if df is None or df.is_empty():
        logger.info("regime batch: enriched cache miss [%s~%s], fallback to scan", start, end)
        result = _scan_enriched_fallback(
            repo,
            start,
            end,
            index_pct_map=index_pct_map,
            excluded_symbols=excluded_symbols,
        )
        if result is None or result.is_empty():
            logger.info("regime batch: no enriched data for [%s~%s]", start, end)
            return pl.DataFrame()
        return _attach_daily_context(result, repo, exclude_st)

    df = _filter_excluded_symbols(df, excluded_symbols)
    if df.is_empty():
        return pl.DataFrame()
    if {"symbol", "consecutive_limit_ups"}.issubset(df.columns):
        from app.services.market_phase import with_prev_consecutive

        df = with_prev_consecutive(df)
    return _attach_daily_context(_aggregate_with_cohorts(df, repo, start, end, index_pct_map), repo, exclude_st)


def _attach_daily_context(df, repo, exclude_st):
    if df.is_empty():
        return df
    generation = getattr(repo, "_enriched_history_generation", None)
    factor_path = repo.store.data_dir / "adj_factor" / "all.parquet"
    try:
        stat = factor_path.stat()
        factor_version = f"{stat.st_mtime_ns}:{stat.st_size}"
    except FileNotFoundError:
        factor_version = "unavailable"
    df = df.with_columns(pl.lit(exclude_st).alias("exclude_st"),
                         pl.lit(f"enriched={generation or 'unavailable'};factors={factor_version}")
                         .alias("sentiment_data_version"))
    from datetime import timedelta
    try:
        index = repo.get_index_daily("000001.SH", df["date"].min() - timedelta(days=300), df["date"].max())
        if index.is_empty() or "close" not in index.columns:
            return df
        index = index.sort("date")
        close = pl.col("close")
        exprs = []
        for n in (60, 120):
            lo, hi = close.rolling_min(n), close.rolling_max(n)
            exprs += [pl.when(hi > lo).then((close-lo)/(hi-lo)).alias(f"index_position_{n}"),
                      pl.when(hi > 0).then(close/hi-1).alias(f"index_drawdown_{n}")]
        gain = close.diff().clip(lower_bound=0).rolling_mean(21)
        loss = (-close.diff()).clip(lower_bound=0).rolling_mean(21)
        exprs += [pl.when(gain + loss > 0).then(100 * gain / (gain + loss)).alias("index_rsi21")]
        index = index.select("date", *exprs)
        return df.join(index, on="date", how="left")
    except (AttributeError, TypeError, OSError, pl.exceptions.PolarsError):
        logger.debug("Index price context unavailable", exc_info=True)
        return df


# ───────────────────────── 持久化(upsert) ─────────────────────────

REGIME_DIR = "regime_history"


def regime_path(data_dir: Path) -> Path:
    return data_dir / REGIME_DIR / "part.parquet"


# (path, mtime_ns, size, inode) 签名缓存 — regime 三个端点每请求各读一次全量 parquet,
# 重算/导入改变文件后 mtime 变化自动失效; Polars 帧由调用方只读 (操作均为函数式)
_REGIME_HISTORY_SNAPSHOT: tuple[tuple[str, int, int, int], pl.DataFrame] | None = None


def compute_limit_up_median_20d(df: pl.DataFrame) -> pl.DataFrame:
    """基于完整历史有效日（is_complete_day 且同 method_version）按 D-20..D-1（至少 10 有效日）滚动计算 limit_up_median_20d。"""
    if df.is_empty():
        return df
    if not {"date", "limit_up", "is_complete_day", "method_version"}.issubset(df.columns):
        return df.with_columns(pl.lit(None, dtype=pl.Float64).alias("limit_up_median_20d"))
    has_exclude_st = "exclude_st" in df.columns
    cols = ["date", "limit_up", "is_complete_day", "method_version", *(["exclude_st"] if has_exclude_st else [])]
    ordered = df.select(cols).sort("date").unique(subset=["date"], keep="last").to_dicts()
    medians_by_date: dict = {}
    for i, row in enumerate(ordered):
        cur_mv = row.get("method_version")
        cur_st = row.get("exclude_st") if has_exclude_st else None
        if cur_mv is None:
            medians_by_date[row["date"]] = None
            continue
        valid_vals: list[float] = []
        for prev in ordered[max(0, i - 20):i]:
            if prev.get("is_complete_day") is not True or prev.get("method_version") != cur_mv:
                continue
            if has_exclude_st and prev.get("exclude_st") != cur_st:
                continue
            lu = prev.get("limit_up")
            if isinstance(lu, (int, float)) and not isinstance(lu, bool) and math.isfinite(lu):
                valid_vals.append(float(lu))
        medians_by_date[row["date"]] = float(median(valid_vals)) if len(valid_vals) >= 10 else None
    series = pl.Series(
        "limit_up_median_20d",
        [medians_by_date.get(d) for d in df["date"].to_list()],
        dtype=pl.Float64,
    )
    return df.with_columns(series)


def load_regime_history(data_dir: Path) -> pl.DataFrame:
    """读取全部 regime 时序; 不存在返回空 DataFrame (带 mtime 签名缓存)。"""
    global _REGIME_HISTORY_SNAPSHOT
    p = regime_path(data_dir).resolve()
    try:
        stat = p.stat()
        sig = (str(p), stat.st_mtime_ns, stat.st_size, stat.st_ino)
    except OSError:
        return pl.DataFrame()
    snapshot = _REGIME_HISTORY_SNAPSHOT
    if snapshot is not None and sig == snapshot[0]:
        return snapshot[1]
    try:
        df = pl.read_parquet(p)
        if not df.is_empty() and "limit_up_median_20d" not in df.columns:
            df = compute_limit_up_median_20d(df)
        _REGIME_HISTORY_SNAPSHOT = (sig, df)
        return df
    except Exception as e:  # noqa: BLE001
        logger.warning("load_regime_history failed: %s", e)
        return pl.DataFrame()


def refresh_phase_labels(data_dir: Path, *, start: date | None = None) -> int:
    """对全量 regime 时序重标情绪周期阶段(冰点/启动/主升/高潮/退潮/修复)。

    阶段判定需要完整日序(EMA 平滑 + 持续性确认), 不能在单批内完成,
    因此每次 upsert 后调用本函数整体重标并写回。行数为天数(千级), 开销可忽略。
    同次分类的 phase_reason / phase_candidate / phase_candidate_count 一并原子保存，
    不从后来的阶段反推历史发布原因。
    返回标注的天数; 阶段列缺失所需指标(旧 schema 未重算)时返回 0。
    """
    from app.services.market_phase import classify_phase_series

    df = load_regime_history(data_dir)
    required = {"date", "max_consecutive", "first_board", "ge2_count", "promo_rate", "seal_rate"}
    if df.is_empty() or not required.issubset(df.columns):
        return 0
    try:
        labeled = classify_phase_series(df)
    except (OSError, pl.exceptions.PolarsError) as e:
        logger.warning("refresh_phase_labels failed: %s", e, exc_info=True)
        return 0
    if start is not None:
        labeled = pl.concat([df.filter(pl.col("date") < start), labeled.filter(pl.col("date") >= start)], how="diagonal_relaxed").sort("date")
    labeled = compute_limit_up_median_20d(labeled)
    atomic_write_parquet(labeled, regime_path(data_dir))
    return labeled.height


def replace_regime_range(data_dir: Path, start: date, end: date, new_rows: pl.DataFrame) -> None:
    """历史修正允许删除已不再存在的统计行, 不保留旧的假结果。"""
    old = load_regime_history(data_dir)
    kept = old.filter(~pl.col("date").is_between(start, end)) if not old.is_empty() else old
    combined = pl.concat([kept, new_rows], how="diagonal_relaxed").sort("date")
    atomic_write_parquet(combined, regime_path(data_dir))


def upsert_regime_history(data_dir: Path, new_rows: pl.DataFrame) -> None:
    """按 date 覆盖(upsert): 重算的天覆盖旧行, 新天追加。

    读旧 → anti-join 掉 new_rows 的天 → concat new_rows → 排序 → 写回。
    schema 兼容: 旧 parquet 可能缺新列(评分模型迭代新增的 avg_pct 等),
    concat 前给旧数据补缺失列(null), 让旧 parquet 首次重写时自动迁移到新 schema。
    """
    if new_rows.is_empty() or "date" not in new_rows.columns:
        return
    p = regime_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    new_dates = set(new_rows["date"].to_list())
    old = load_regime_history(data_dir)
    if old.is_empty():
        combined = new_rows
    else:
        kept = old.filter(~pl.col("date").is_in(list(new_dates)))
        # Preserve optional columns when a new batch has unavailable source data.
        combined = pl.concat([kept, new_rows], how="diagonal_relaxed")
    combined = combined.sort("date").unique(subset=["date"], keep="last")
    # 原子写: 半截文件会让 load_regime_history 返回空表, 下一次 upsert 只写回本批新行
    atomic_write_parquet(combined, p)


def get_regime_coverage(data_dir: Path) -> dict:
    """返回 regime 时序的覆盖元信息(供数据画像/API)。"""
    df = load_regime_history(data_dir)
    if df.is_empty():
        return {"rows": 0, "earliest_date": None, "latest_date": None}
    return {
        "rows": df.height,
        "earliest_date": str(df["date"].min()),
        "latest_date": str(df["date"].max()),
    }


def detect_stale_dates(data_dir: Path, repo) -> list[date]:
    """检测 regime 已有但需要重算的天(enriched 被覆写)。

    用 mtime 比对: enriched 分区 parquet 的 mtime > regime parquet 的 mtime
    → 该日 enriched 更新过, regime 需重算。
    """
    regime_p = regime_path(data_dir)
    if not regime_p.exists():
        return []
    regime_mtime = regime_p.stat().st_mtime
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    if not enriched_dir.exists():
        return []
    stale: list[date] = []
    existing = load_regime_history(data_dir)
    if existing.is_empty():
        return []
    existing_dates = set(existing["date"].to_list())
    if not {"method_version", "exclude_st", "is_complete_day"}.issubset(existing.columns):
        return sorted(existing_dates)
    tail_cols = {
        "prev_lu_red_rate",
        "prev_lu_big_loss_rate",
        "nuclear_button_count",
        "nuclear_ge3_ratio",
        "low_board_seal_rate",
        "low_board_touched_count",
    }
    has_sentiment_schema = bool(
        ({"sentiment_inputs_version", "previous_limit_up_valid"} | tail_cols) & set(existing.columns)
    )
    if has_sentiment_schema and not tail_cols.issubset(existing.columns):
        return sorted(existing_dates)
    from app.services import preferences
    exclude_st = preferences.get_sentiment_exclude_st()
    stale_expr = (
        (pl.col("method_version") != VERSION).fill_null(True)
        | (pl.col("exclude_st") != exclude_st).fill_null(True)
        | pl.col("is_complete_day").is_null()
    )
    if has_sentiment_schema:
        complete_mask = pl.col("is_complete_day").fill_null(False)
        if "previous_trade_date" in existing.columns:
            complete_mask = complete_mask & pl.col("previous_trade_date").is_not_null()
        tail_missing = complete_mask & (
            pl.col("nuclear_button_count").is_null()
            | pl.col("low_board_touched_count").is_null()
            | ((pl.col("nuclear_button_count").fill_null(0) > 0) & pl.col("nuclear_ge3_ratio").is_null())
        )
        if "previous_limit_up_valid" in existing.columns:
            has_prev_lu = complete_mask & (pl.col("previous_limit_up_valid").fill_null(0) > 0)
            tail_missing = tail_missing | (
                has_prev_lu & (pl.col("prev_lu_red_rate").is_null() | pl.col("prev_lu_big_loss_rate").is_null())
            )
        stale_expr = stale_expr | tail_missing
    stale.extend(existing.filter(stale_expr)["date"].to_list())
    for part in enriched_dir.glob("date=*/part.parquet"):
        try:
            ds = part.parent.name.replace("date=", "")
            d = date.fromisoformat(ds)
        except (ValueError, OSError):
            continue
        if d not in existing_dates:
            continue
        try:
            if part.stat().st_mtime > regime_mtime:
                stale.append(d)
        except OSError:
            continue
    return sorted(set(stale))


def latest_phase_transition(data_dir: Path) -> tuple[str, str, str] | None:
    """读取 regime 时序末两日, 返回最近一次阶段切换 (prev, new, 日期str)。

    末两日阶段相同(或数据不足/无阶段列)返回 None。供盘后管道推送阶段切换通知。
    """
    hist = load_regime_history(data_dir)
    if hist.is_empty() or "phase" not in hist.columns:
        return None
    tail = hist.select(["date", "phase"]).sort("date").tail(2)
    if tail.height < 2:
        return None
    prev_phase, cur_phase = tail["phase"].to_list()
    if not prev_phase or not cur_phase or prev_phase == cur_phase:
        return None
    return prev_phase, cur_phase, str(tail["date"][-1])


def compute_regime_incremental(repo, data_dir: Path, *, today: date | None = None,
                               refresh_today: bool = False, refresh_from: date | None = None) -> pl.DataFrame:
    """增量计算 regime(供 daily_pipeline / 启动补算调用)。

    双检测: 1) 缺口(enriched 有但 regime 没有) 2) stale(enriched 被覆写)。
    自动补齐所有需要的日。返回本次新算的 DataFrame。
    """
    today = today or cn_today()
    existing = load_regime_history(data_dir)

    # 缺口: enriched 有哪些天, regime 缺哪些
    enriched_dates = enriched_date_set(repo)
    existing_dates = set(existing["date"].to_list()) if not existing.is_empty() else set()
    missing = sorted(d for d in enriched_dates if d not in existing_dates and d <= today)

    # stale: enriched 覆写过
    stale = detect_stale_dates(data_dir, repo)

    requested = {day for day in enriched_dates if day >= refresh_from} if refresh_from is not None else set()
    to_compute = sorted(d for d in set(missing) | set(stale) | requested if d <= today)
    if refresh_today and today in enriched_dates:
        to_compute = sorted(set(to_compute) | {today})
    if not to_compute:
        logger.debug("regime incremental: nothing to compute")
        return pl.DataFrame()

    logger.info("regime incremental: compute %d days (missing=%d, stale=%d)",
                len(to_compute), len(missing), len(stale))
    new_rows = run_regime_batch(repo, start=to_compute[0], end=to_compute[-1])
    if not new_rows.is_empty():
        upsert_regime_history(data_dir, new_rows)
        refresh_phase_labels(data_dir)
    return new_rows


def enriched_date_set(repo) -> set[date]:
    """扫描 kline_daily_enriched 分区目录, 返回所有已有日期集合。"""
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    dates: set[date] = set()
    if not enriched_dir.exists():
        return dates
    for part in enriched_dir.glob("date=*/part.parquet"):
        try:
            ds = part.parent.name.replace("date=", "")
            dates.add(date.fromisoformat(ds))
        except ValueError:
            continue
    return dates


def earliest_enriched_date(repo) -> date | None:
    """返回 enriched 最早日期(供全量重算定起点)。无数据返回 None。"""
    dates = enriched_date_set(repo)
    return min(dates) if dates else None
