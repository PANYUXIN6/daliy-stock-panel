"""主线选股的正式行情、流动性与归属验收。"""
from datetime import date, timedelta

import polars as pl
import pytest

from app.services.evening_report_engine import EveningInputs, build_report
from app.services.evening_report_values import stock_values


def observation_inputs():
    days = [(date(2026, 6, 1) + timedelta(days=n)).isoformat() for n in range(70)]
    prices, metadata, memberships = [], [], []
    for theme in range(5):
        for kind in range(4):
            symbol = f"{'300' if kind == 2 else '000'}{theme * 4 + kind:03}.SZ"
            metadata.append({"symbol": symbol, "name": f"股票{theme}-{kind}", "board": "chinext" if kind == 2 else "main",
                             "in_scope": True, "trading_normal": True, "regime": "20%" if kind == 2 else "10%",
                             "qualification_pause": False, "suspension_window": False})
            memberships.append({"symbol": symbol, "source": "concept", "sector_id": f"t{theme}", "sector_name": f"产业{theme}"})
            for i, day in enumerate(days):
                progress = max(0, i - 49) / 20
                total = (.51, .20, .20, .35)[kind]
                close = 10 * (1 + total * progress)
                if kind == 2 and i >= 64:
                    close = 12 / 1.15 * (1 + .15 * (i - 64) / 5)
                prices.append({"symbol": symbol, "date": day, "close": close, "open": close * .99,
                               "high": close * 1.01, "low": close * .98, "raw_close": close,
                               "raw_open": close * .99, "raw_high": close * 1.01, "raw_low": close * .98,
                               "ma5": close * .9, "ma10": close * .99, "ma20": close * 1.05,
                               "bull_bear_line": close, "atr_14": close * .01, "high_60d": close * 1.01,
                               "amount": 550_000_000., "volume": 5_000_000., "formal": True,
                               "signal_limit_up": kind in (0, 1, 3) and i in (65, 67, 69),
                               "signal_limit_down": False, "consecutive_limit_ups": 1 if kind in (0, 1, 3) and i == 69 else 0})
    return EveningInputs(trade_date=days[-1], calendar=days, prices=pl.DataFrame(prices), metadata=pl.DataFrame(metadata),
                         memberships=pl.DataFrame(memberships),
                         market={"phase": "ebb", "state": "weak", "ge2_count": 0})


def test_liquidity_and_no_open_are_independent():
    inputs = observation_inputs()
    report = build_report(inputs)
    assert len(report["branches"]) == 5
    assert 0 < len(report["selected"]) <= 15
    assert report["statistics"]["pool_counts"] == {"A": 0, "B": 0, "C": len(report["selected"]), "W": 0, "S": 0}
    inputs.prices = inputs.prices.with_columns(pl.lit(2.9e8).alias("amount"))
    filtered = build_report(inputs)
    assert filtered["selected"] == []
    assert filtered["statistics"]["liquidity_passed"] == 0


def test_window_endpoints_halts_and_short_history():
    inputs = observation_inputs()
    rows = {r["date"]: r for r in inputs.prices.filter(pl.col("symbol") == "000000.SZ").to_dicts()}
    for day in inputs.calendar[-12:-2]:
        rows[day]["volume"] = 100
    for day in inputs.calendar[-2:]:
        rows[day]["volume"] = 50
    values = stock_values(rows, inputs.calendar, set())
    assert values["high_10d"] == max(rows[d]["high"] for d in inputs.calendar[-10:])
    assert values["low_5d"] == min(rows[d]["low"] for d in inputs.calendar[-5:])
    assert values["pullback_10d"] == pytest.approx(1 - rows[inputs.trade_date]["close"] / values["high_10d"])
    assert values["volume_ratio_5d"] == pytest.approx(50 / 90)
    recent = inputs.calendar[-5:]
    short = {d: rows[d] for d in recent}
    assert stock_values(short, inputs.calendar, set(), listing_date=recent[0])["amount_ratio_fallback_5d"] == 1
    assert stock_values(short, inputs.calendar, set())["amount_ratio_fallback_5d"] is None
    paused = stock_values(short, inputs.calendar, set(recent[1:3]), listing_date=recent[0])
    assert paused["volume_ratio_5d"] is None and paused["amount_ratio_fallback_5d"] is None
    assert values["identity_score"] == 68
    assert values["return_20d"] == pytest.approx(.51)
    assert stock_values(rows, inputs.calendar, {inputs.calendar[-21]})["return_20d"] is None
    short = stock_values(rows, inputs.calendar[-12:], set())
    assert short["return_20d"] is None and short["high_proximity"] is None
    rows[inputs.calendar[-1]]["close"] = rows[inputs.calendar[-21]]["close"] * .9
    assert stock_values(rows, inputs.calendar, set())["acceleration_5_20"] is None


def test_untrusted_current_price_excludes_only_affected_path_and_future_does_not_change_report():
    inputs = observation_inputs()
    baseline = build_report(inputs)
    future = inputs.prices.filter(pl.col("date") == inputs.trade_date).with_columns(
        pl.lit("2027-01-01").alias("date"), pl.lit(99999.).alias("high"), pl.lit(.01).alias("low"))
    inputs.prices = pl.concat([inputs.prices, future])
    assert build_report(inputs) == baseline
    inputs.prices = inputs.prices.with_columns(pl.when((pl.col("symbol") == "000000.SZ") & (pl.col("date") == inputs.trade_date))
                                               .then(False).otherwise(pl.col("formal")).alias("formal"))
    result = build_report(inputs)
    assert "000000.SZ" not in result["selected"]
    assert result["statistics"]["branch_count"] == 5


def test_missing_historical_fill_bar_does_not_invent_a_known_open_gap():
    from app.services.evening_report_observation import _position_details

    inputs = observation_inputs()
    symbol = "000000.SZ"
    inputs.prices = inputs.prices.filter(pl.col("symbol") == symbol).with_columns(
        pl.when(pl.col("date") < inputs.calendar[40]).then(12.).otherwise(17.).alias("high"),
        pl.when(pl.col("date") < inputs.calendar[40]).then(9.)
        .when(pl.col("date") == inputs.calendar[-7]).then(11.).otherwise(14.).alias("low"),
        pl.when(pl.col("date") < inputs.calendar[40]).then(10.).otherwise(15.).alias("close"))
    row = {"symbol": symbol, "name": symbol, "selected": True, "observation": {"values": {}, "board": "main"},
           "risk": {"judgement": {"inputs": {}}}, "position": {}}
    _position_details(inputs, [row], inputs.calendar)
    assert row["observation"]["price_gaps"]["status"] == "known"
    assert row["observation"]["price_gaps"]["intervals"] == []
    inputs.prices = inputs.prices.filter(pl.col("date") != inputs.calendar[-7])
    _position_details(inputs, [row], inputs.calendar)
    assert row["observation"]["price_gaps"]["status"] == "unknown"
    assert row["observation"]["price_gaps"]["intervals"] == []


def test_bypass_stalled_parentheses_precedence_and_asymmetric_beta():
    from app.services.evening_report_observation import (
        compute_asymmetric_beta,
        compute_bypass_stalled,
    )

    # 显式括号优先级：D-1 绕异动但 D 日依然 headroom_tight=True 时必须判 False（不能因 or 优先级误判 True）
    assert compute_bypass_stalled(True, False, True, 0.01, 0.30) is False
    assert compute_bypass_stalled(True, False, False, 0.01, 0.30) is True
    assert compute_bypass_stalled(False, True, False, 0.01, 0.40) is True
    assert compute_bypass_stalled(False, True, False, 0.025, 0.40) is False
    assert compute_bypass_stalled(False, True, False, 0.01, 0.55) is False
    assert compute_bypass_stalled(True, False, None, 0.01, 0.30) is None
    assert compute_bypass_stalled(None, None, False, 0.01, 0.30) is None
    assert compute_bypass_stalled(True, False, False, None, 0.30) is None

    # beta_pos / beta_neg / asymmetric_weakness 正常计算与零/小分母降级 None
    days = [f"2026-06-{i + 1:02d}" for i in range(10)]
    branch_chg = {
        days[0]: 0.02, days[1]: 0.01, days[2]: 0.03, days[3]: 0.02, days[4]: 0.02,
        days[5]: -0.02, days[6]: -0.03, days[7]: -0.01, days[8]: -0.02, days[9]: -0.02,
    }
    weak_stock = {
        days[0]: 0.005, days[1]: 0.002, days[2]: 0.008, days[3]: 0.005, days[4]: 0.005,
        days[5]: -0.04, days[6]: -0.06, days[7]: -0.02, days[8]: -0.04, days[9]: -0.04,
    }
    bp, bn, asym = compute_asymmetric_beta(weak_stock, branch_chg, days)
    assert bp == pytest.approx(0.25) and bn == pytest.approx(2.0) and asym is True

    strong_stock = {d: branch_chg[d] * (1.5 if branch_chg[d] > 0 else 0.5) for d in days}
    bp2, bn2, asym2 = compute_asymmetric_beta(strong_stock, branch_chg, days)
    assert bp2 == pytest.approx(1.5) and bn2 == pytest.approx(0.5) and asym2 is False

    # 分母过小（mean(r_b+) < 0.005）或上涨/下跌日不足 3 日均返回 (None, None, None)
    tiny_branch = {d: (0.002 if branch_chg[d] > 0 else branch_chg[d]) for d in days}
    assert compute_asymmetric_beta(weak_stock, tiny_branch, days) == (None, None, None)
    few_down = {d: (0.02 if i < 8 else -0.02) for i, d in enumerate(days)}
    assert compute_asymmetric_beta(weak_stock, few_down, days) == (None, None, None)


def test_build_report_wires_v4_inputs_abnormal_ecology_and_variable_definitions():
    inputs = observation_inputs()
    inputs.market = {"phase": "rally", "state": "strong"}
    inputs.style_spread = {"pools": {"large_cap_20b": {"return_5d": -0.02}}}
    inputs.index_context = {"sh_above_ma5": True, "cyb_above_ma5_days_10d": 1, "rebound_status": "confirmed"}
    inputs.limit_up_median_20d = 42.0
    inputs.abnormal_ecology = {
        "regime": "multi_wave_tolerant", "stance_10d": "loose",
        "severe_sample_count": 4, "severe_5d_limit_down_rate": 0.0,
        "severe_5d_new_high_rate": 0.75, "severe_3d_avg_premium": 0.08,
        "dodge_sample_count": 1, "dodge_3d_avg_premium": None,
    }
    report = build_report(inputs)
    assert report["abnormal_ecology"] == inputs.abnormal_ecology
    assert report["mindset_decision"]["rebound_status"] == "confirmed"
    assert report["mindset_decision"]["flags"]["index_distortion"] is True
    assert report["mindset_decision"]["position_cap"] == pytest.approx(0.8)
    vdefs = report["variable_definitions"]
    for key in ("effective_identity_score", "bypass_stalled", "beta_pos", "beta_neg", "asymmetric_weakness"):
        assert key in vdefs
    # 验证非 selected 但 comparison_eligible=True 的可比候选也携带 abnormal_move（供 Phase 2 环节 4 对照表消费）
    unselected_comparable = [
        r for r in report["records"]
        if not r["selected"] and (r["observation"].get("decision") or {}).get("comparison_eligible")
    ]
    assert unselected_comparable
    assert all("abnormal_move" in r["observation"] for r in unselected_comparable)
