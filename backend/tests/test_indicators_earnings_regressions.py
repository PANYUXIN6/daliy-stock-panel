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
    # 600001.SH 9 日零振幅时沿用前值 K/D 而非产出 NaN/null
    carry = inc.filter(pl.col("symbol") == "600001.SH").to_dicts()[0]
    prev_600001 = prev_enriched.filter(pl.col("symbol") == "600001.SH").to_dicts()[0]
    assert carry["kdj_k"] == prev_600001["kdj_k"]
    assert carry["kdj_d"] == prev_600001["kdj_d"]

    # prev_enriched 为空时 BOLL 信号仍产出
    inc_no_prev = compute_enriched_today(live_agg, prev_enriched.head(0), quotes, None)
    assert "signal_boll_breakout_upper" in inc_no_prev.columns
    assert "signal_boll_breakdown_lower" in inc_no_prev.columns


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
