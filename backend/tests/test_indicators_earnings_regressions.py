"""回归测试：指标盘中/全量口径一致、levels 空值隔离与业绩断层快路径。"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl

from app.indicators.levels import compute_levels
from app.indicators.pipeline import compute_enriched_today, compute_indicators
from app.services.earnings_gap_review import find_gap_candidates


def test_intraday_kdj_zero_range_and_boll_strict_boundary():
    # 10 天横盘 (high == low == close == 10.0), 第 11 天当日仍横盘
    base = date(2025, 1, 2)
    hist_days = [base + timedelta(days=i) for i in range(25)]
    today = base + timedelta(days=25)

    # 构造一只正常波动股 + 一只 9 日零振幅股 (连续横盘)
    rows = []
    for i, d in enumerate([*hist_days, today]):
        # 正常股: 前期波动, 后 10 日完全横盘 (10.0)
        if i < 16:
            c = 10.0 + (i % 3) * 0.2
            hi, lo = c + 0.3, c - 0.3
        else:
            c = hi = lo = 10.0
        rows.append(("600001.SH", d, c, hi, lo, c, 1000.0, c * 1000.0))
        # 全程零振幅 (BOLL std == 0, boll_upper == boll_lower == close == 10.0)
        rows.append(("511880.SH", d, 10.0, 10.0, 10.0, 10.0, 1000.0, 10000.0))

    bars = pl.DataFrame(
        rows,
        schema=["symbol", "date", "open", "high", "low", "close", "volume", "amount"],
        orient="row",
    ).sort(["symbol", "date"])
    hist = bars.filter(pl.col("date") < today)
    hist_ind = compute_indicators(hist, assume_sorted=True)
    prev_enriched = hist_ind.filter(pl.col("date") == hist_days[-1])

    # 构造最小 live_agg 状态 (仅包含所需字段)
    live_rows = []
    for sym in ("600001.SH", "511880.SH"):
        sub = hist.filter(pl.col("symbol") == sym).sort("date")
        c_list = sub["close"].to_list()
        v_list = sub["volume"].to_list()
        prev_row = prev_enriched.filter(pl.col("symbol") == sym).to_dicts()[0]
        live_rows.append({
            "symbol": sym,
            "close": prev_row["close"],
            "high": prev_row["high"],
            "low": prev_row["low"],
            "ema5": prev_row["ema5"], "ema10": prev_row["ema10"],
            "ema20": prev_row["ema20"], "ema30": prev_row["ema30"], "ema60": prev_row["ema60"],
            "bull_bear_line": prev_row["bull_bear_line"],
            "_ema12": prev_row["close"], "_ema26": prev_row["close"],
            "macd_dea": prev_row["macd_dea"],
            "kdj_k": prev_row["kdj_k"], "kdj_d": prev_row["kdj_d"],
            "atr_14": prev_row["atr_14"],
            "_rsi_avg_gain_6": 0.1, "_rsi_avg_loss_6": 0.1,
            "_rsi_avg_gain_14": 0.1, "_rsi_avg_loss_14": 0.1,
            "_rsi_avg_gain_24": 0.1, "_rsi_avg_loss_24": 0.1,
            "_ma5_partial_sum": sum(c_list[-4:]),
            "_ma10_partial_sum": sum(c_list[-9:]),
            "_ma20_partial_sum": sum(c_list[-19:]),
            "_ma30_partial_sum": sum(c_list[-29:]),
            "_ma60_partial_sum": sum(c_list[-59:]),
            "_boll_partial_sum": sum(c_list[-19:]),
            "_boll_partial_sq_sum": sum(x * x for x in c_list[-19:]),
            "_kdj_8d_low": min(sub["low"].to_list()[-8:]),
            "_kdj_8d_high": max(sub["high"].to_list()[-8:]),
            "_vol_ma5_partial_sum": sum(v_list[-4:]),
            "_vol_ma10_partial_sum": sum(v_list[-9:]),
            "_vol_ma5_prev_sum": sum(v_list[-5:]),
            "_high_59d": max(c_list[-59:]), "_low_59d": min(c_list[-59:]),
            "_close_5d_ago": c_list[-5], "_close_10d_ago": c_list[-10],
            "_close_20d_ago": c_list[-20], "_close_30d_ago": c_list[0], "_close_60d_ago": c_list[0],
            "_vol_19d_pct_sum": 0.0, "_vol_19d_pct_sq_sum": 0.0,
            "_window_len": len(c_list),
        })
    live_agg = pl.DataFrame(live_rows)
    quotes = bars.filter(pl.col("date") == today)

    inc = compute_enriched_today(live_agg, prev_enriched, quotes, None).sort("symbol")
    flat = inc.filter(pl.col("symbol") == "511880.SH").to_dicts()[0]
    # 零振幅下 BOLL 严格 >/<, 不得同时触发上破与下破
    assert flat["signal_boll_breakout_upper"] is False
    assert flat["signal_boll_breakdown_lower"] is False
    # 600001.SH 连续 9 日零振幅时 RSV 无定义，盘中与全量口径统一为 None
    full_today = compute_indicators(bars, assume_sorted=True).filter(pl.col("date") == today)
    full_600001 = full_today.filter(pl.col("symbol") == "600001.SH").to_dicts()[0]
    carry = inc.filter(pl.col("symbol") == "600001.SH").to_dicts()[0]
    assert full_600001["kdj_k"] is None and full_600001["kdj_d"] is None
    assert carry["kdj_k"] is None and carry["kdj_d"] is None and carry["kdj_j"] is None

    # prev_enriched 为空时 BOLL 信号仍产出
    inc_no_prev = compute_enriched_today(live_agg, prev_enriched.head(0), quotes, None)
    assert "signal_boll_breakout_upper" in inc_no_prev.columns
    assert "signal_boll_breakdown_lower" in inc_no_prev.columns


def test_intraday_kdj_aligns_with_full_on_nine_flat_days_and_next_day_breakout(tmp_path):
    """回归 [P2 #12]: 连续 9 日零振幅 + 次日突破，盘中 live_agg + compute_enriched_today 与全量精确对齐。"""
    import pytest

    from app.parquet import ENRICHED_STORAGE_SCHEMA
    from app.tickflow.repository import DataStore, KlineRepository

    base = date(2025, 1, 2)
    # 95 个自然日满足 _build_live_agg 的 90 天热缓存窗口条件：
    # 0..84 正常波动(85日), 85..93 连续 9 日零振幅(10.0), 94 次日放量突破
    days = [base + timedelta(days=i) for i in range(95)]
    rows = []
    for i, d in enumerate(days):
        if i < 85:
            c = 10.0 + (i % 4) * 0.25
            hi, lo = c + 0.4, c - 0.35
        elif i < 94:
            c = hi = lo = 10.0
        else:
            c, hi, lo = 10.6, 10.8, 10.1
        rows.append({
            "symbol": "600001.SH", "date": d,
            "open": c, "high": hi, "low": lo, "close": c,
            "volume": 1000.0, "amount": c * 1000.0,
            "raw_close": c, "raw_high": hi, "raw_low": lo,
            "turnover_rate": 1.0,
            "consecutive_limit_ups": 0, "consecutive_limit_downs": 0,
            "quote_ts": None,
        })
    bars = pl.DataFrame(rows, schema=ENRICHED_STORAGE_SCHEMA)
    full = compute_indicators(bars, assume_sorted=True)

    # 1) 第 9 个零振幅日 (days[93]): 全量与盘中均为 None
    flat_day = days[93]
    flat_full = full.filter(pl.col("date") == flat_day).to_dicts()[0]
    assert flat_full["kdj_k"] is None and flat_full["kdj_d"] is None

    # 2) 将截至第 9 个零振幅日 (days[0..93]) 写入 enriched 分区，通过真实 KlineRepository 构建 live_agg
    for d in days[:94]:
        part = tmp_path / "kline_daily_enriched" / f"date={d.isoformat()}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        bars.filter(pl.col("date") == d).write_parquet(part)

    breakout_day = days[94]
    breakout_quotes = bars.filter(pl.col("date") == breakout_day).select(
        ["symbol", "date", "open", "high", "low", "close", "volume", "amount"]
    )
    prev_enriched = full.filter(pl.col("date") == flat_day)

    # 覆盖两条 live_agg 构建路径：parquet 降级路径 & _enriched_history_cache 热路径
    repo_parquet = KlineRepository(DataStore(tmp_path))
    repo_parquet._build_live_agg(flat_day)
    live_agg_parquet = repo_parquet._live_agg_cache
    assert live_agg_parquet is not None and not live_agg_parquet.is_empty()
    # 关键：live_agg 携带的是零振幅前的最近非空 kdj_k/kdj_d，而非 None
    pre_flat = full.filter(pl.col("date") == days[92]).to_dicts()[0]
    assert pre_flat["kdj_k"] is not None and pre_flat["kdj_d"] is not None
    assert live_agg_parquet["kdj_k"][0] == pytest.approx(pre_flat["kdj_k"])
    assert live_agg_parquet["kdj_d"][0] == pytest.approx(pre_flat["kdj_d"])

    inc_parquet = compute_enriched_today(live_agg_parquet, prev_enriched, breakout_quotes, None).to_dicts()[0]
    expected = full.filter(pl.col("date") == breakout_day).to_dicts()[0]
    assert expected["kdj_k"] is not None and expected["kdj_d"] is not None and expected["kdj_j"] is not None
    assert inc_parquet["kdj_k"] == pytest.approx(expected["kdj_k"], rel=1e-6, abs=1e-6)
    assert inc_parquet["kdj_d"] == pytest.approx(expected["kdj_d"], rel=1e-6, abs=1e-6)
    assert inc_parquet["kdj_j"] == pytest.approx(expected["kdj_j"], rel=1e-6, abs=1e-6)

    # 再验证第 9 个零振幅日本身用 days[0..92] 的 live_agg 增量计算也产出 None
    flat_quotes = bars.filter(pl.col("date") == flat_day).select(
        ["symbol", "date", "open", "high", "low", "close", "volume", "amount"]
    )
    repo_parquet._build_live_agg(days[92])
    live_agg_before_flat = repo_parquet._live_agg_cache
    inc_flat = compute_enriched_today(
        live_agg_before_flat, full.filter(pl.col("date") == days[92]), flat_quotes, None
    ).to_dicts()[0]
    assert inc_flat["kdj_k"] is None and inc_flat["kdj_d"] is None and inc_flat["kdj_j"] is None

    # 验证 _enriched_history_cache 热路径同样精确对齐
    repo_cached = KlineRepository(DataStore(tmp_path))
    repo_cached._enriched_history_cache = full.filter(pl.col("date") <= flat_day)
    repo_cached._build_live_agg(flat_day)
    live_agg_cached = repo_cached._live_agg_cache
    assert live_agg_cached is not None and not live_agg_cached.is_empty()
    assert live_agg_cached["kdj_k"][0] == pytest.approx(pre_flat["kdj_k"])
    assert live_agg_cached["kdj_d"][0] == pytest.approx(pre_flat["kdj_d"])
    inc_cached = compute_enriched_today(live_agg_cached, prev_enriched, breakout_quotes, None).to_dicts()[0]
    assert inc_cached["kdj_k"] == pytest.approx(expected["kdj_k"], rel=1e-6, abs=1e-6)
    assert inc_cached["kdj_d"] == pytest.approx(expected["kdj_d"], rel=1e-6, abs=1e-6)
    assert inc_cached["kdj_j"] == pytest.approx(expected["kdj_j"], rel=1e-6, abs=1e-6)


def test_levels_partial_null_atr_does_not_wipe_other_groups():
    rows = [
        {"date": date(2025, 1, 2) + timedelta(days=i), "open": 10.0 + i * 0.1,
         "high": 10.5 + i * 0.1, "low": 9.8 + i * 0.1, "close": 10.2 + i * 0.1,
         "volume": 1000.0, "atr_14": None, "boll_upper": 13.0, "boll_lower": 11.0, "ma20": 12.0}
        for i in range(25)
    ]
    df = pl.DataFrame(rows)
    levels = compute_levels(df)
    assert levels["atr_stop"] == []
    assert levels["keltner_s"] == []
    # 其他不依赖 atr_14 的价位组必须正常返回而非被顶层 except 抹空
    assert len(levels["pivot"]) == 7
    assert len(levels["sr"]) >= 1
    assert len(levels["boll"]) == 3
    assert len(levels["fib"]) == 5


def test_earnings_gap_review_uses_recent_window_and_fallbacks_for_suspended():
    as_of = date(2025, 6, 10)
    calls: list[tuple[list[str], date, date]] = []

    class _FakeRepo:
        def get_daily_batch(self, symbols, start, end, columns=None):
            calls.append((list(symbols), start, end))
            rows = []
            for sym in symbols:
                if sym == "600001.SH":
                    rows.append({"symbol": sym, "date": date(2025, 6, 9), "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "volume": 100.0, "amount": 1010.0})
                elif sym == "000002.SZ" and start <= date(2024, 1, 1):
                    # 停牌超 90 日的标的仅在全历史回退中返回
                    rows.append({"symbol": sym, "date": date(2024, 12, 1), "open": 5.0, "high": 5.1, "low": 4.9, "close": 5.0, "volume": 100.0, "amount": 500.0})
            return pl.DataFrame(rows) if rows else pl.DataFrame()

    frame = pl.DataFrame([
        {"symbol": "600001.SH", "date": as_of, "open": 10.5, "high": 11.0, "low": 10.5, "close": 10.9, "volume": 200.0, "amount": 2180.0},
        {"symbol": "000002.SZ", "date": as_of, "open": 5.5, "high": 5.8, "low": 5.4, "close": 5.7, "volume": 200.0, "amount": 1140.0},
    ])
    candidates = find_gap_candidates(_FakeRepo(), frame, as_of)
    assert set(candidates["symbol"].to_list()) == {"600001.SH", "000002.SZ"}
    # 第一次读近 90 日热缓存，第二次仅对缺前一根有效 K 的停牌股回退
    assert len(calls) == 2
    assert calls[0][1] == as_of - timedelta(days=90)
    assert calls[1][0] == ["000002.SZ"]
    assert calls[1][1] == date(1990, 1, 1)
