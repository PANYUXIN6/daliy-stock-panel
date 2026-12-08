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
