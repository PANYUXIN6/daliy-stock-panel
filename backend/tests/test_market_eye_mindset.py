"""Slice 2 验收测试：情绪尾部亏钱效应、风格切片、统一盘眼、心法网关与题材三合一。"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.services.evening_report_branch import branch_scores, member_facts
from app.services.evening_report_mindset import evaluate_mindset, mindset_from_market
from app.services.market_eye import build_close_snapshot, load_snapshot, save_snapshot
from app.services.market_sentiment import (
    INPUT_VERSION,
    classify_sentiment,
    cohort_performance,
    compute_style_spread,
)
from app.services.sentiment_observations import VERSION as OBS_VERSION


def _tail_day(day: str, prev_day: str, *, limit_down: int = 5, big_loss: float = 0.10, red: float = 0.60, nuclear: int = 0):
    return {
        "date": day, "previous_trade_date": prev_day, "method_version": OBS_VERSION,
        "sentiment_inputs_version": INPUT_VERSION, "exclude_st": True, "is_complete_day": True,
        "phase": "rally", "limit_up": 55, "limit_down": limit_down, "broken_rate": 0.22,
        "promo_rate": 0.30, "promo_pool": 15, "previous_limit_up_premium": 0.015,
        "previous_limit_up_pool": 15, "previous_limit_up_valid": 15, "previous_limit_up_suspended": 0,
        "previous_limit_up_missing": 0, "previous_limit_up_complete": True,
        "prev_lu_red_rate": red, "prev_lu_big_loss_rate": big_loss, "nuclear_button_count": nuclear,
    }


def test_cohort_tail_risk_and_loss_effect_trend():
    d0, d1, d2 = date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14)
    rows = []
    for i in range(10):
        sym = f"6000{i:02d}.SH"
        # d1 全部涨停；d2 前 3 只红盘，第 3~5 只大面（跌幅 <= -7% 或高点回落 >= 12%），第 6~9 只跌停核按钮
        rows.append({"symbol": sym, "date": d0, "close": 9.0, "high": 9.0, "raw_high": 9.0, "raw_low": 8.5,
                     "volume": 100.0, "change_pct": 0.0, "signal_limit_up": False, "signal_limit_down": False,
                     "signal_broken_limit_up": False, "consecutive_limit_ups": 0})
        rows.append({"symbol": sym, "date": d1, "close": 10.0, "high": 10.0, "raw_high": 10.0, "raw_low": 9.5,
                     "volume": 100.0, "change_pct": 0.10, "signal_limit_up": True, "signal_limit_down": False,
                     "signal_broken_limit_up": False, "consecutive_limit_ups": 1})
        if i < 3:
            c2, h2, ld = 10.5, 10.6, False
        elif i < 5:
            # 收盘虽仅跌 -2%，但盘中冲高 11.5 回落至 9.8（回落 14.8% >= 12%）计入大面
            c2, h2, ld = 9.8, 11.5, False
        elif i == 5:
            c2, h2, ld = 9.2, 10.0, False
        else:
            c2, h2, ld = 9.0, 9.5, True
        rows.append({"symbol": sym, "date": d2, "close": c2, "high": h2, "raw_high": h2, "raw_low": c2,
                     "volume": 100.0, "change_pct": c2 / 10.0 - 1, "signal_limit_up": False, "signal_limit_down": ld,
                     "signal_broken_limit_up": False, "consecutive_limit_ups": 0})
    res = cohort_performance(pl.DataFrame(rows), [d0, d1, d2]).to_dicts()[-1]
    assert res["prev_lu_red_rate"] == pytest.approx(0.30)
    assert res["prev_lu_big_loss_rate"] == pytest.approx(0.70)
    assert res["nuclear_button_count"] == 4

    days = ["2026-10-08", "2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15"]
    prior = [_tail_day(days[i], days[i - 1] if i else "2026-09-30", limit_down=4, big_loss=0.10) for i in range(5)]
    exp = classify_sentiment(_tail_day(days[5], days[4], limit_down=9, big_loss=0.22), prior)
    assert exp["evidence"]["loss_effect_trend"] == "expanding"
    conv = classify_sentiment(_tail_day(days[5], days[4], limit_down=0, big_loss=0.02), prior)
    assert conv["evidence"]["loss_effect_trend"] == "converging"
    unk = classify_sentiment(_tail_day(days[5], days[4], limit_down=9, big_loss=0.22), prior[1:])
    assert unk["evidence"]["loss_effect_trend"] == "unknown"


def test_compute_style_spread_ranks_leading_style():
    days = [date(2026, 10, 12) + timedelta(days=i) for i in range(6)]
    rows = []
    for i, d in enumerate(days):
        rows.append({"symbol": "300001.SZ", "date": d, "close": 10.0 * (1 + 0.05 * i), "change_pct": 0.08 if i == 3 else 0.04,
                     "consecutive_limit_ups": 0, "amount": 5e8})
        rows.append({"symbol": "600001.SH", "date": d, "close": 10.0 * (1 + 0.02 * i), "change_pct": 0.02,
                     "consecutive_limit_ups": 2 if i == 4 else 0, "amount": 5e8})
        rows.append({"symbol": "600519.SH", "date": d, "close": 100.0 * (1 + 0.01 * i), "change_pct": 0.01,
                     "consecutive_limit_ups": 0, "amount": 3e9})
    spread = compute_style_spread(pl.DataFrame(rows), days)
    assert spread["leading_style"] == "chinext_20cm"
    assert spread["pools"]["chinext_20cm"]["return_5d"] == pytest.approx(0.25)
    assert spread["pools"]["large_cap_20b"]["return_5d"] == pytest.approx(0.05)


def test_mindset_gateway_pre_ok_tiers_and_position_cap(tmp_path):
    # 1) 昨涨停低红盘且高大面触发硬熔断 -> pre_ok=False, no_open, position_cap=0.0；
    #    纯核按钮改为连续线性扣仓（不再触发硬熔断）
    snap = build_close_snapshot(
        "2026-10-15",
        market={"phase": "rally", "state": "strong", "limit_up": 65, "limit_down": 6,
                "active_non_st": 4800,
                "previous_limit_up_valid": 20, "prev_lu_red_rate": 0.25,
                "prev_lu_big_loss_rate": 0.35, "nuclear_button_count": 4, "loss_effect_trend": "neutral"},
    )
    assert "pre_ok" not in snap and "position_cap" not in snap and "open_tracks" not in snap
    assert snap["breadth"]["active_non_st"] == 4800
    save_snapshot(tmp_path, snap)
    assert load_snapshot(tmp_path, "2026-10-15", "close")["version"] == "market-eye-v2"
    dec = evaluate_mindset(snap)
    assert dec["pre_ok"] is False and dec["tier"] == "no_open" and dec["position_cap"] == 0.0

    # 1b) 核按钮 4/20=20%（红盘/大面健康）不再硬熔断，而是连续扣减 0.40 且强制 A1 关 relay
    nuc_dec = mindset_from_market(
        {"phase": "rally", "state": "strong", "limit_up": 65, "limit_down": 6,
         "previous_limit_up_valid": 20, "prev_lu_red_rate": 0.50,
         "prev_lu_big_loss_rate": 0.15, "nuclear_button_count": 4, "loss_effect_trend": "neutral"},
    )
    assert nuc_dec["pre_ok"] is True and nuc_dec["tier"] == "active_rotation"
    assert nuc_dec["position_cap"] == pytest.approx(0.6)
    assert nuc_dec["a_min_grade"] == "A1" and "relay" not in nuc_dec["open_tracks"]["mainline_A"]

    # 2) 样本不足 10 不误触发硬熔断
    small = mindset_from_market({"phase": "rally", "state": "strong", "previous_limit_up_valid": 8,
                                 "prev_lu_red_rate": 0.10, "prev_lu_big_loss_rate": 0.80, "nuclear_button_count": 5})
    assert small["pre_ok"] is None and small["tier"] == "active_rotation"

    # 3) trend_divergence：连板 ebb 但广度 strong 且跌停 < 20 -> 关闭连板 A 池，开放 core_cap B 池与 slow_climb T0-T2
    td = mindset_from_market({"phase": "ebb", "state": "strong", "limit_down": 8, "previous_limit_up_valid": 15,
                              "prev_lu_red_rate": 0.55, "prev_lu_big_loss_rate": 0.10, "nuclear_button_count": 0})
    assert td["tier"] == "trend_divergence"
    assert td["open_tracks"]["mainline_A"] == []
    assert td["open_tracks"]["mainline_B"] == ["core_cap"]
    assert td["open_tracks"]["gem_washout"] is False
    assert td["open_tracks"]["slow_climb"] == ["T0", "T1", "T2"]
    assert td["position_cap"] == 0.5

    # 4) 指数下杀浪 + 亏钱效应扩散扣减 position_cap
    capped = mindset_from_market(
        {"phase": "rally", "state": "strong", "loss_effect_trend": "expanding", "previous_limit_up_valid": 15,
         "prev_lu_red_rate": 0.60, "prev_lu_big_loss_rate": 0.10, "nuclear_button_count": 0},
        index_waves={"000001.SH": {"regime": "上升", "pattern": "推动"}, "399006.SZ": {"regime": "下杀", "pattern": "锯齿"}},
    )
    assert capped["position_cap"] == pytest.approx(0.4)  # 1.0 -> 0.8 (非双上升) - 0.2 (下杀) - 0.2 (扩散)


def test_branch_scores_contrarian_and_lhb_adaptive_weights():
    days = [(date(2026, 9, 1) + timedelta(days=i)).isoformat() for i in range(27)]
    members = pl.DataFrame(
        [(f"6000{s}{i}.SH", f"S{s}", f"概念{s}") for s in (1, 2) for i in range(4)],
        schema=["symbol", "sector_id", "sector_name"], orient="row",
    )
    meta = pl.DataFrame({"symbol": members["symbol"].to_list(), "board": ["main"] * 8})
    hist_rows = []
    for idx, d in enumerate(days):
        for s in (1, 2):
            for i in range(4):
                sym = f"6000{s}{i}.SH"
                # 概念 S1 在下跌日更抗跌，其余基础维度与 S2 完全相同
                chg = 0.02 if (s == 1 and idx >= 20) else (-0.03 if (s == 2 and idx >= 20) else 0.01)
                lu = idx == 26 and i < 2
                hist_rows.append({
                    "symbol": sym, "date": d, "halted": False, "amount": 5e8,
                    "signal_limit_up": lu, "consecutive_limit_ups": 1 if lu else 0,
                    "change_pct": 0.10 if lu else chg, "return_10d": 0.10,
                })
    facts = member_facts(pl.DataFrame(hist_rows), members, meta, days)
    bench_down = {days[22]: -0.02, days[24]: -0.015}
    scored = branch_scores(
        facts, days[-1], days, benchmark_returns=bench_down,
        members=members, lhb_net_buy_symbols={"600010.SH", "600011.SH"},
    )
    assert scored[0]["id"] == "S1"
    assert scored[0]["dims"]["contrarian_rate"] > scored[1]["dims"]["contrarian_rate"]
    assert scored[0]["dims"]["lhb_net_buy_count"] == 2.0
    # 无龙虎榜缓存与无下跌日时自动退回基础权重
    fallback = branch_scores(facts, days[-1], days)
    assert all(r["dims"]["contrarian_rate"] is None and r["dims"]["lhb_net_buy_count"] is None for r in fallback)


def test_regime_incremental_and_batched_fallback_preserve_d3_nuclear_buttons(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from app.indicators.pipeline import ENRICHED_STORAGE_COLS
    from app.services import market_mainline, preferences, regime_builder

    cal = [date(2026, 9, 1) + timedelta(days=i) for i in range(30)]
    cal_str = [d.isoformat() for d in cal]
    (tmp_path / "calendar").mkdir(parents=True)
    (tmp_path / "calendar" / "trading_days.json").write_text(json.dumps({"days": cal_str}))
    inst_path = tmp_path / "instruments" / "instruments.parquet"
    inst_path.parent.mkdir(parents=True)
    inst_df = pl.DataFrame([
        {"symbol": s, "name": f"股{i}", "board": "main", "is_st": False, "listing_date": "2020-01-01", "as_of": cal_str[-1]}
        for i, s in enumerate(["600000.SH", "600001.SH"])
    ])
    inst_df.write_parquet(inst_path)

    # d25(D-3) 600000.SH 2板(10->11->12.1), d26/d27(D-2/D-1) 断板震荡(11.5), d28(D) 跌停(-10% -> 10.35)
    from app.indicators.pipeline import compute_indicators

    d24, d25, d26, d27, d28, d29 = cal[24], cal[25], cal[26], cal[27], cal[28], cal[29]
    rows = []
    for _i, d in enumerate(cal):
        for s in ("600000.SH", "600001.SH"):
            c, consec = 10.0, 0
            if s == "600000.SH":
                if d == d24:
                    c, consec = 11.0, 1
                elif d == d25:
                    c, consec = 12.1, 2
                elif d in (d26, d27):
                    c, consec = 11.5, 0
                elif d in (d28, d29):
                    c, consec = 10.35, 0
            rows.append({
                "symbol": s, "date": d, "open": c, "high": c, "low": c, "close": c,
                "volume": 1e6, "amount": 1e8, "raw_close": c, "raw_high": c, "raw_low": c,
                "turnover_rate": 5.0, "consecutive_limit_ups": consec, "consecutive_limit_downs": 1 if (s == "600000.SH" and d == d28) else 0,
                "quote_ts": None,
            })
    full_df = (
        pl.DataFrame(rows)
        .with_columns(
            pl.col("consecutive_limit_ups").cast(pl.UInt32),
            pl.col("consecutive_limit_downs").cast(pl.UInt32),
            pl.col("quote_ts").cast(pl.Int64),
        )
        .select(ENRICHED_STORAGE_COLS)
    )
    for (d_val,), part in full_df.partition_by("date", as_dict=True).items():
        p = tmp_path / "kline_daily_enriched" / f"date={d_val}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        part.write_parquet(p)

    # 1) 缺 D-2/D-3 窗口时 cohort_performance 不得静默填 0（返回 None）
    with_signals = compute_indicators(full_df.sort(["symbol", "date"]), needed={"change_pct", "ma20", "ma60"}).with_columns(
        (pl.col("consecutive_limit_ups") > 0).alias("signal_limit_up"),
        (pl.col("consecutive_limit_downs") > 0).alias("signal_limit_down"),
        pl.lit(False).alias("signal_broken_limit_up"),
    )
    partial = cohort_performance(with_signals.filter(pl.col("date").is_in([d27, d28])), cal[24:29]).filter(pl.col("date") == d28).to_dicts()[0]
    assert partial["nuclear_button_count"] is None

    monkeypatch.setattr(preferences, "get_sentiment_exclude_st", lambda: True)
    monkeypatch.setattr(market_mainline, "load_risk_warning_symbols", lambda *_: frozenset())
    monkeypatch.setattr(regime_builder, "_load_index_pct", lambda *_, **__: {})
    monkeypatch.setattr(preferences, "get_regime_warmup_days", lambda: 25)

    repo_cache = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_instruments=lambda: inst_df,
        get_historical_shares=lambda: pl.DataFrame(),
        get_enriched_range=lambda start, end: with_signals.filter(pl.col("date").is_between(start, end)),
    )
    repo_nocache = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_instruments=lambda: inst_df,
        get_historical_shares=lambda: pl.DataFrame(),
        get_enriched_range=lambda *_, **__: None,
    )
    inc_cache = regime_builder.run_regime_batch(repo_cache, d28, d28)
    inc_disk = regime_builder.run_regime_batch(repo_nocache, d28, d28)
    monkeypatch.setattr(preferences, "get_regime_batch_days", lambda: 2)
    batched = regime_builder.run_regime_batch(repo_nocache, d26, d29)
    monkeypatch.setattr(preferences, "get_regime_batch_days", lambda: 20)
    single = regime_builder.run_regime_batch(repo_nocache, d26, d29)

    assert inc_cache["nuclear_button_count"].to_list() == [1]
    assert inc_disk["nuclear_button_count"].to_list() == [1]
    assert batched.sort("date")["nuclear_button_count"].to_list() == single.sort("date")["nuclear_button_count"].to_list()
    assert batched.filter(pl.col("date") == d28)["nuclear_button_count"].item() == 1


def test_save_ready_close_snapshot_populates_style_space_and_mainline(tmp_path):
    import json

    from app.enriched_generation import bump_enriched_generation
    from app.indicators.pipeline import ENRICHED_STORAGE_COLS
    from app.services.daily_coverage import DailyCoverage
    from app.services.evening_report_inputs import save_ready

    cal = [(date(2026, 8, 1) + timedelta(days=i)).isoformat() for i in range(40)]
    (tmp_path / "calendar").mkdir(parents=True)
    (tmp_path / "calendar" / "trading_days.json").write_text(json.dumps({"days": cal, "start": cal[0], "end": cal[-1]}))
    bump_enriched_generation(tmp_path, "stock")

    symbols = ["300001.SZ", "600001.SH", "600002.SH", "600003.SH", "600004.SH", "600099.SH"]
    meta_rows = [
        {"symbol": s, "name": "*ST干扰" if s == "600099.SH" else f"公司{i}", "type": "stock",
         "exchange": "SZ" if s.endswith(".SZ") else "SH", "board": "chinext" if s.startswith("300") else "main",
         "security_type": "a_share", "is_st": s == "600099.SH", "is_current": True,
         "listing_date": "2020-01-01", "as_of": cal[-1]}
        for i, s in enumerate(symbols)
    ]
    inst_p = tmp_path / "instruments" / "instruments.parquet"
    inst_p.parent.mkdir(parents=True)
    pl.DataFrame(meta_rows).write_parquet(inst_p)

    raw_rows, enr_rows, idx_rows = [], [], []
    for i, day_s in enumerate(cal):
        d_obj = date.fromisoformat(day_s)
        idx_rows.append({"symbol": "000002.SH", "date": d_obj, "open": 3000.0, "high": 3010.0, "low": 2990.0,
                         "close": 3000.0, "volume": 1e9, "amount": 1e11, "quote_ts": None})
        for s in symbols:
            c, amt, consec = 10.0, 3e8, 0
            if s == "300001.SZ" and i >= 35:
                c = 10.0 * (1.08 ** (i - 34))
            elif s == "600001.SH" and i >= 35:
                amt = 2.5e9
                if i >= 38:
                    c, consec = (11.0 if i == 38 else 12.1), (1 if i == 38 else 2)
            elif s == "600002.SH" and i == 39:
                c, amt, consec = 11.0, 5e8, 1
            elif s == "600099.SH" and i >= 37:
                c, amt, consec = 10.0, 1e8, i - 36  # *ST 3板不应进入非ST空间与风格统计
            raw_rows.append({"symbol": s, "date": d_obj, "open": c, "high": c, "low": c, "close": c,
                             "volume": amt / c, "amount": amt, "quote_ts": None})
            enr_rows.append({"symbol": s, "date": d_obj, "open": c, "high": c, "low": c, "close": c,
                             "volume": amt / c, "amount": amt, "raw_close": c, "raw_high": c, "raw_low": c,
                             "turnover_rate": 4.0, "consecutive_limit_ups": consec, "consecutive_limit_downs": 0, "quote_ts": None})

    enr_frame = (
        pl.DataFrame(enr_rows)
        .with_columns(
            pl.col("consecutive_limit_ups").cast(pl.UInt32),
            pl.col("consecutive_limit_downs").cast(pl.UInt32),
            pl.col("quote_ts").cast(pl.Int64),
        )
        .select(ENRICHED_STORAGE_COLS)
    )
    raw_frame = pl.DataFrame(raw_rows).with_columns(pl.col("quote_ts").cast(pl.Int64))
    idx_frame = pl.DataFrame(idx_rows).with_columns(pl.col("quote_ts").cast(pl.Int64))
    for name, df in (("kline_daily", raw_frame), ("kline_daily_enriched", enr_frame), ("kline_index_daily", idx_frame)):
        for (d_val,), part in df.partition_by("date", as_dict=True).items():
            p = tmp_path / name / f"date={d_val}" / "part.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            part.write_parquet(p)

    day_obj = date.fromisoformat(cal[-1])
    cov = DailyCoverage(day_obj)
    cov.observe(pl.DataFrame(raw_rows).filter(pl.col("date") == day_obj))
    concept_members_list = ["600001.SH", "600002.SH", "600003.SH", "600004.SH"]
    observations = [{"kind": "concept", "id": "c1", "source": "concept", "obtained_at": f"{cal[-1]}T16:00:00+08:00",
                     "complete": True, "symbols": [s for s in symbols if s != "600099.SH"],
                     "memberships": [{"source": "concept", "symbol": s, "sector_id": "S1", "sector_name": "主线核心"} for s in concept_members_list]}]
    save_ready(tmp_path, day_obj, cov, observations, {"phase": "rally", "state": "strong"})
    snap = load_snapshot(tmp_path, cal[-1], "close")
    assert snap is not None
    assert snap["version"] == "market-eye-v2"
    assert "index_context" in snap and "abnormal_ecology" in snap
    assert snap["breadth"]["active_non_st"] == 5
    assert snap["style_spread"]["leading_style"] == "chinext_20cm"
    assert snap["style_spread"]["pools"]["chinext_20cm"]["count"] == 1
    assert snap["style_spread"]["pools"]["main_boards"]["count"] == 1
    assert snap["style_spread"]["pools"]["large_cap_20b"]["count"] == 1
    assert snap["space_regulation"]["max_consecutive"] == 2
    assert snap["space_regulation"]["ge2_count"] == 1
    assert snap["space_regulation"]["high_boards"][0]["symbol"] == "600001.SH"
    assert len(snap["mainline_branches"]) == 1
    assert snap["mainline_branches"][0]["id"] == "S1"
    assert snap["mainline_branches"][0]["score"] > 0
    assert "mid_health" in snap["mainline_branches"][0]
    assert snap["mainline_branches"][0]["rotation_degraded"] is False


def _d10_contrarian_bar(b: int, m: int, i: int) -> tuple[float, float, int]:
    if b == 11:
        if i <= 28:
            return 10.0, 1e8, 0
        if i == 29:
            return 10.2, 1e8, 0
        if i <= 35:
            return round(10.2 * (1.06 ** (i - 29)), 4), 1e8, 0
        c35 = 10.2 * (1.06**6)
        if i == 36:
            return round(c35 * 1.02, 4), 1e8, 0
        c37 = c35 * 1.02 * 1.06
        if i == 37:
            return round(c37, 4), 1e8, 0
        c38 = c37 * (1.10 if m == 0 else 1.05)
        if i == 38:
            return round(c38, 4), 1.2e9, 1 if m == 0 else 0
        return round(c38 * 1.10, 4), 1.2e9, 2 if m == 0 else 1

    if i <= 28:
        return 10.0, 1e8, 0
    if i == 29:
        return (9.6 if b == 5 else 10.2), 1e8, 0
    if i in (30, 31, 32, 34):
        return 10.0, 1e8, 0
    if i in (33, 35):
        lim = m < (3 if b <= 4 else 2)
        return (11.0, 1e8, 1) if lim else (10.0, 1e8, 0)
    if i == 36:
        return 9.6, 1e8, 0
    if b <= 4:
        if i == 37:
            return (10.56, 1e8, 1) if m < 3 else (9.6, 1e8, 0)
        if i == 38:
            return (11.616, 1.0e9, 2) if m < 3 else (9.6, 1e8, 0)
        return (12.7776, 1e8, 3) if m == 0 else ((11.616, 1e8, 0) if m < 3 else (9.6, 1e8, 0))
    if b == 5:
        if i == 37:
            return (10.56, 1e8, 1) if m < 2 else ((10.368, 1e8, 0) if m == 2 else (9.6, 1e8, 0))
        if i == 38:
            return (11.616, 1.0e9 if m == 0 else 1e8, 2) if m < 2 else ((10.368, 1e8, 0) if m == 2 else (9.6, 1e8, 0))
        return (12.7776, 1e8, 3) if m == 0 else ((11.616, 1e8, 0) if m == 1 else ((10.368, 1e8, 0) if m == 2 else (9.6, 1e8, 0)))
    if i == 37:
        return (10.56, 1e8, 1) if m >= 2 else (9.6, 1e8, 0)
    if i == 38:
        return 10.56, 1e8, 1 if m < 2 else 0
    return (11.616, 1e8, 2) if m == 0 else (10.56, 1e8, 0)


def test_save_ready_close_snapshot_includes_d10_benchmark_return_for_d1_persistence(tmp_path):
    import json
    import shutil
    from types import SimpleNamespace

    from app.enriched_generation import bump_enriched_generation
    from app.indicators.pipeline import ENRICHED_STORAGE_COLS
    from app.services.daily_coverage import DailyCoverage
    from app.services.evening_report_branch import rank_branches
    from app.services.evening_report_inputs import load_inputs, save_ready

    cal = [(date(2026, 8, 1) + timedelta(days=i)).isoformat() for i in range(40)]
    (tmp_path / "calendar").mkdir(parents=True)
    (tmp_path / "calendar" / "trading_days.json").write_text(json.dumps({"days": cal, "start": cal[0], "end": cal[-1]}))
    bump_enriched_generation(tmp_path, "stock")

    members = [(f"60{b:02d}{m:02d}.SH", f"B{b:02d}", f"概念{b:02d}", b, m) for b in range(1, 12) for m in range(4)]
    meta_rows = [
        {"symbol": sym, "name": f"股{b:02d}{m}", "type": "stock", "exchange": "SH", "board": "main",
         "security_type": "a_share", "is_st": False, "is_current": True, "listing_date": "2020-01-01", "as_of": cal[-1]}
        for sym, _sid, _sname, b, m in members
    ]
    inst_p = tmp_path / "instruments" / "instruments.parquet"
    inst_p.parent.mkdir(parents=True)
    pl.DataFrame(meta_rows).write_parquet(inst_p)

    raw_rows, enr_rows, idx_rows = [], [], []
    for i, day_s in enumerate(cal):
        d_obj = date.fromisoformat(day_s)
        idx_close = 3000.0 if i <= 28 else (2940.0 if i <= 35 else 2881.2)
        idx_rows.append({"symbol": "000002.SH", "date": d_obj, "open": idx_close, "high": idx_close, "low": idx_close,
                         "close": idx_close, "volume": 1e9, "amount": 1e11, "quote_ts": None})
        for sym, _sid, _sname, b, m in members:
            c, amt, consec = _d10_contrarian_bar(b, m, i)
            raw_rows.append({"symbol": sym, "date": d_obj, "open": c, "high": c, "low": c, "close": c,
                             "volume": amt / c, "amount": amt, "quote_ts": None})
            enr_rows.append({"symbol": sym, "date": d_obj, "open": c, "high": c, "low": c, "close": c,
                             "volume": amt / c, "amount": amt, "raw_close": c, "raw_high": c, "raw_low": c,
                             "turnover_rate": 4.0, "consecutive_limit_ups": consec, "consecutive_limit_downs": 0, "quote_ts": None})

    enr_frame = pl.DataFrame(enr_rows).with_columns(
        pl.col("consecutive_limit_ups").cast(pl.UInt32),
        pl.col("consecutive_limit_downs").cast(pl.UInt32),
        pl.col("quote_ts").cast(pl.Int64),
    ).select(ENRICHED_STORAGE_COLS)
    raw_frame = pl.DataFrame(raw_rows).with_columns(pl.col("quote_ts").cast(pl.Int64))
    idx_frame = pl.DataFrame(idx_rows).with_columns(pl.col("quote_ts").cast(pl.Int64))
    for name, frame in (("kline_daily", raw_frame), ("kline_daily_enriched", enr_frame), ("kline_index_daily", idx_frame)):
        for (d_val,), part in frame.partition_by("date", as_dict=True).items():
            p = tmp_path / name / f"date={d_val}" / "part.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            part.write_parquet(p)

    day_obj = date.fromisoformat(cal[-1])
    cov = DailyCoverage(day_obj)
    cov.observe(raw_frame.filter(pl.col("date") == day_obj))
    obs = [{"kind": "concept", "id": "c1", "source": "concept", "obtained_at": f"{cal[-1]}T16:00:00+08:00",
            "complete": True, "symbols": [sym for sym, *_ in members],
            "memberships": [{"source": "concept", "symbol": sym, "sector_id": sid, "sector_name": sname}
                            for sym, sid, sname, *_ in members]}]
    evidence = save_ready(tmp_path, day_obj, cov, obs, {"phase": "rally", "state": "strong"})
    snap = load_snapshot(tmp_path, cal[-1], "close")
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_enriched_history_span=lambda: (date.fromisoformat(cal[0]), day_obj),
        get_enriched_range=lambda start, end, **_kw: enr_frame.filter(pl.col("date").is_between(start, end))
        .select("symbol", "date", "quote_ts", pl.col("close").alias("ma10")),
        get_minute_by_dates=lambda *_a, **_kw: pl.DataFrame(),
    )
    er_branches = rank_branches(load_inputs(repo, day_obj, evidence), cal, {})
    assert "B11" in er_branches["previous_top_ids"] and "B05" not in er_branches["previous_top_ids"]
    assert [(b["id"], b["rank"], b["is_persistent"], pytest.approx(b["score"])) for b in snap["mainline_branches"]] == [
        (b["id"], b["rank"], b["is_persistent"], pytest.approx(b["score"])) for b in er_branches["top"]
    ]
    assert next(b for b in snap["mainline_branches"] if b["id"] == "B11")["is_persistent"] is True

    # 反事实对照：若缺少 D-11 收盘价则无法计算 D-10 指数收益，B11 跌出 D-1 前5并导致 is_persistent 变为 False
    shutil.rmtree(tmp_path / "kline_index_daily" / f"date={cal[-12]}")
    save_ready(tmp_path, day_obj, cov, obs, {"phase": "rally", "state": "strong"})
    snap_without_d11 = load_snapshot(tmp_path, cal[-1], "close")
    assert next(b for b in snap_without_d11["mainline_branches"] if b["id"] == "B11")["is_persistent"] is False


def test_compute_index_context_warmup_quote_ts_and_rebound_state_machine(tmp_path):
    from app.services.market_eye import compute_index_context

    cal = [(date(2026, 7, 1) + timedelta(days=i)).isoformat() for i in range(32)]

    def write_bars(bars_by_code):
        for i, day_s in enumerate(cal):
            d_obj = date.fromisoformat(day_s)
            rows = []
            for code, seq in bars_by_code.items():
                o, h, lo, c = seq[i]
                rows.append({
                    "symbol": code, "date": d_obj, "open": o, "high": h, "low": lo, "close": c,
                    "volume": 1e9, "amount": 1e11, "quote_ts": None,
                })
                # 注入同日盘中脏行（quote_ts 非空），必须被严格过滤不污染正式 OHLC
                rows.append({
                    "symbol": code, "date": d_obj, "open": o * 2, "high": h * 2, "low": lo * 0.5, "close": c * 2,
                    "volume": 1e9, "amount": 1e11, "quote_ts": 1700000000,
                })
            p = tmp_path / "kline_index_daily" / f"date={day_s}" / "part.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pl.DataFrame(rows).with_columns(pl.col("quote_ts").cast(pl.Int64)).write_parquet(p)

    # 下跌通道基线：前 29 日逐日缓跌（close < ma20），D-2 (i=29) 在下跌通道
    base = [(100.0 - i * 0.5, 100.5 - i * 0.5, 99.5 - i * 0.5, 100.0 - i * 0.5) for i in range(32)]
    c29 = base[29][3]  # 85.5
    # D-1 (i=30) 双指数同时触发深 V：low/c29 - 1 = -3.5% <= -2.5%, close_pos = 0.85 >= 0.70, chg = +1.0% >= 0.5%
    deep_v_d1 = (c29 * 0.99, c29 * 1.018, c29 * 0.965, c29 * 1.01)  # mid = (0.99+1.01)/2 * c29 = c29
    c30 = deep_v_d1[3]

    # 1) D-1 与 D 连续深 V -> rebound_pending
    deep_v_d0 = (c30 * 0.99, c30 * 1.018, c30 * 0.965, c30 * 1.01)
    sh_seq = [*base[:30], deep_v_d1, deep_v_d0]
    cyb_seq = [*base[:30], deep_v_d1, deep_v_d0]
    write_bars({"000001.SH": sh_seq, "399006.SZ": cyb_seq})
    ctx_pending = compute_index_context(tmp_path, cal, cal[-1], {cal[-2]: 1e12, cal[-1]: 1e12})
    assert ctx_pending["rebound_status"] == "rebound_pending"
    assert ctx_pending["sh_above_ma5"] is True
    assert ctx_pending["cyb_above_ma5"] is True
    assert ctx_pending["sh_above_ma5_days_10d"] is not None and ctx_pending["cyb_above_ma5_days_10d"] is not None

    # 2) D-1 双指数深 V，D 均守住中位（>= c29）且量能 >= 90% -> confirmed；缺 total_amount -> None；缩量 <90% -> falsified
    hold_d0 = (c30, c30 * 1.01, c30 * 0.995, c29 * 1.005)
    write_bars({"000001.SH": [*base[:30], deep_v_d1, hold_d0], "399006.SZ": [*base[:30], deep_v_d1, hold_d0]})
    assert compute_index_context(tmp_path, cal, cal[-1], {cal[-2]: 1e12, cal[-1]: 9e11})["rebound_status"] == "confirmed"
    assert compute_index_context(tmp_path, cal, cal[-1], {cal[-2]: 1e12})["rebound_status"] is None
    assert compute_index_context(tmp_path, cal, cal[-1], {cal[-2]: 1e12, cal[-1]: 8.5e11})["rebound_status"] == "falsified"

    # 3) 双指数一真一假（SH 守住中位、CYB 跌破中位）-> falsified
    fail_d0 = (c30, c30 * 1.005, c29 * 0.98, c29 * 0.99)
    write_bars({"000001.SH": [*base[:30], deep_v_d1, hold_d0], "399006.SZ": [*base[:30], deep_v_d1, fail_d0]})
    assert compute_index_context(tmp_path, cal, cal[-1], {cal[-2]: 1e12, cal[-1]: 1e12})["rebound_status"] == "falsified"


def test_mindset_v4_distortion_rebound_order_high_low_switch_and_intraday_slots(tmp_path):
    import json
    from types import SimpleNamespace

    from app.services.evening_report_intraday import build_0925_slot, build_1430_slot

    # 1) index_distortion 缺 style_spread 降级 None；满足时在 active_rotation 扣 -0.2
    idx_ctx = {"sh_above_ma5": True, "cyb_above_ma5_days_10d": 1, "rebound_status": None}
    no_style = mindset_from_market({"phase": "rally", "state": "strong"}, index_context=idx_ctx, style_spread=None)
    assert no_style["flags"]["index_distortion"] is None and no_style["position_cap"] == 1.0
    with_style = mindset_from_market(
        {"phase": "rally", "state": "strong"},
        index_context=idx_ctx,
        style_spread={"pools": {"large_cap_20b": {"return_5d": -0.02}}},
    )
    assert with_style["flags"]["index_distortion"] is True
    assert with_style["position_cap"] == pytest.approx(0.8)
    assert "上证护盘失真-0.2" in with_style["position_cap_deductions"]

    # 2) rebound_status 先降 conservative(0.4, A1) 再扣仓(-0.2) -> 0.2
    reb = mindset_from_market(
        {"phase": "rally", "state": "strong", "loss_effect_trend": "expanding"},
        index_context={"sh_above_ma5": False, "cyb_above_ma5_days_10d": 5, "rebound_status": "rebound_pending"},
    )
    assert reb["tier"] == "conservative" and reb["a_min_grade"] == "A1"
    assert reb["rebound_status"] == "rebound_pending" and reb["position_cap"] == pytest.approx(0.2)

    # 3) 高低切核按钮连续扣仓减半（4/20=20% -> 惩罚 0.40 减半为 0.20，1.0 -> 0.80）；不覆写 limit_down>=22 / ice / ebb+weak
    base_hl = {
        "phase": "rally", "state": "strong", "limit_down": 5, "previous_limit_up_valid": 20,
        "prev_lu_red_rate": 0.55, "prev_lu_big_loss_rate": 0.15, "nuclear_button_count": 4,
        "nuclear_ge3_ratio": 0.85, "low_board_touched_count": 6, "low_board_seal_rate": 0.80,
    }
    ok_hl = mindset_from_market(base_hl)
    assert ok_hl["pre_ok"] is True and ok_hl["tier"] == "active_rotation"
    assert ok_hl["position_cap"] == pytest.approx(0.8) and ok_hl["flags"]["high_low_switch_tolerate"] is True
    assert ok_hl["a_min_grade"] == "A1" and "relay" not in ok_hl["open_tracks"]["mainline_A"]
    for bad_override in ({"limit_down": 22}, {"phase": "ice"}, {"phase": "ebb", "state": "weak"}):
        blocked = mindset_from_market({**base_hl, **bad_override})
        assert blocked["tier"] == "no_open" and blocked["pre_ok"] is False and blocked["flags"]["high_low_switch_tolerate"] is False

    # 4) 0925 / 1430 槽透传 prev_eye.sentiment.limit_up_median_20d 且不触发 index_distortion / rebound_status
    (tmp_path / "calendar").mkdir(parents=True)
    (tmp_path / "calendar" / "trading_days.json").write_text(json.dumps({"days": ["2026-10-15", "2026-10-16"]}))
    prev_snap = build_close_snapshot(
        "2026-10-15",
        market={
            "phase": "unclassified", "state": "strong", "limit_up": 40, "limit_up_median_20d": 50.0,
            "limit_down": 2, "previous_limit_up_valid": 15, "prev_lu_red_rate": 0.6,
            "prev_lu_big_loss_rate": 0.1, "nuclear_button_count": 0, "loss_effect_trend": "neutral",
        },
        style_spread={"pools": {"large_cap_20b": {"return_5d": -0.05}}},
        index_context={"sh_above_ma5": True, "cyb_above_ma5_days_10d": 0, "rebound_status": "rebound_pending"},
    )
    save_snapshot(tmp_path, prev_snap)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    s0925 = build_0925_slot(repo, date(2026, 10, 16), pl.DataFrame(), send_brief=False)
    assert s0925["market_eye"]["sentiment"]["limit_up_median_20d"] == pytest.approx(50.0)
    # limit_up=40 < limit_up_median_20d=50.0 -> trend_divergence（旧固定35则会落入 active_rotation）
    assert s0925["decision"]["tier"] == "trend_divergence"
    assert s0925["decision"]["rebound_status"] is None and s0925["decision"]["flags"]["index_distortion"] is None

    live_rows = [
        {"symbol": f"600{i:03d}.SH", "close": 11.0 if i < 40 else 10.2, "prev_close": 10.0,
         "open": 10.1, "high": 11.0 if i < 40 else 10.3, "low": 10.0, "amount": 1e8, "volume": 1e6}
        for i in range(50)
    ]
    s1430 = build_1430_slot(repo, None, date(2026, 10, 16), live_frame=pl.DataFrame(live_rows), send_brief=False)
    assert s1430 is not None
    assert s1430["market_eye"]["sentiment"]["limit_up_median_20d"] == pytest.approx(50.0)
    assert s1430["decision"]["rebound_status"] is None and s1430["decision"]["flags"]["index_distortion"] is None


def test_mindset_v5_nuclear_continuity_anti_dust_and_reversal_wave_exemption():
    # 1) Continuity around r = 9.9% vs 10.1% when pre-nuclear remaining cap >= 0.30 (defensive_converge=0.30)
    base = {
        "phase": "climax", "state": "strong", "limit_down": 5,
        "previous_limit_up_valid": 1000, "prev_lu_red_rate": 0.55, "prev_lu_big_loss_rate": 0.15,
        "loss_effect_trend": "neutral",
    }
    cap_99 = mindset_from_market({**base, "nuclear_button_count": 99})   # r = 9.9%
    cap_101 = mindset_from_market({**base, "nuclear_button_count": 101}) # r = 10.1%
    assert cap_99["tier"] == "defensive_converge" and cap_101["tier"] == "defensive_converge"
    assert abs(cap_99["position_cap"] - cap_101["position_cap"]) < 0.02
    assert cap_99["a_min_grade"] == "A2" and cap_101["a_min_grade"] == "A1"

    # 2) Anti-dust truncation (< 0.15): defensive_converge (0.3) - down wave (0.2) = 0.10 < 0.15 ->
    #    truncated to 0.0, tier="no_open", all tracks/pools closed, PRESERVING original pre_ok!
    dust_true = mindset_from_market(
        {**base, "nuclear_button_count": 0},
        index_waves={"000001.SH": {"regime": "下杀", "pattern": "锯齿"}},
    )
    assert dust_true["position_cap"] == 0.0
    assert dust_true["tier"] == "no_open" and dust_true["no_open"] is True
    assert dust_true["pre_ok"] is True  # preserved!
    assert dust_true["open_tracks"] == {"mainline_A": [], "mainline_B": [], "gem_washout": False, "slow_climb": []}
    assert dust_true["pools"]["A"] == [] and dust_true["pools"]["B"] == []
    assert "15%" in dust_true["reason"]

    dust_none = mindset_from_market(
        {"phase": "climax", "state": "strong", "limit_down": 5, "loss_effect_trend": "neutral"},
        index_waves={"000001.SH": {"regime": "下杀", "pattern": "锯齿"}},
    )
    assert dust_none["tier"] == "no_open" and dust_none["position_cap"] == 0.0
    assert dust_none["pre_ok"] is None  # preserved!

    # 3) Reversal wave lag exemption in ignite_repair:
    down_wave = {"000001.SH": {"regime": "下杀", "pattern": "锯齿"}}
    # 3a) rebound_status == "confirmed" exempts lagged down-wave -0.2
    exempt_reb = mindset_from_market(
        {"phase": "ignite", "state": "range", "loss_effect_trend": "neutral"},
        index_waves=down_wave,
        index_context={"sh_above_ma5": False, "cyb_above_ma5": False, "rebound_status": "confirmed"},
    )
    assert exempt_reb["tier"] == "ignite_repair"
    assert exempt_reb["flags"]["reversal_wave_lag_exempt"] is True
    assert exempt_reb["position_cap"] == pytest.approx(0.6)
    assert "基准指数下杀浪-0.2" not in exempt_reb["position_cap_deductions"]

    # 3b) dual index above MA5 + strong/lean_strong + loss_trend != expanding exempts lagged down-wave -0.2
    exempt_ma5 = mindset_from_market(
        {"phase": "repair", "state": "lean_strong", "loss_effect_trend": "converging"},
        index_waves=down_wave,
        index_context={"sh_above_ma5": True, "cyb_above_ma5": True, "rebound_status": None},
    )
    assert exempt_ma5["flags"]["reversal_wave_lag_exempt"] is True
    assert exempt_ma5["position_cap"] == pytest.approx(0.6)

    # 3c) NOT exempted when loss_trend == "expanding" or cyb_above_ma5 is False
    not_exempt = mindset_from_market(
        {"phase": "repair", "state": "strong", "loss_effect_trend": "expanding"},
        index_waves=down_wave,
        index_context={"sh_above_ma5": True, "cyb_above_ma5": True, "rebound_status": None},
    )
    assert not_exempt["flags"]["reversal_wave_lag_exempt"] is False
    assert "基准指数下杀浪-0.2" in not_exempt["position_cap_deductions"]
    assert not_exempt["position_cap"] == pytest.approx(0.2)  # 0.6 - 0.2 - 0.2

    # 4) Benign pullback ("横盘", "良性回踩") does NOT deduct -0.2 down wave
    benign = mindset_from_market(
        {"phase": "ignite", "state": "range", "loss_effect_trend": "neutral"},
        index_waves={"000001.SH": {"regime": "横盘", "wave": "A", "pattern": "良性回踩"}},
    )
    assert benign["position_cap"] == pytest.approx(0.6)
    assert "基准指数下杀浪-0.2" not in benign["position_cap_deductions"]
