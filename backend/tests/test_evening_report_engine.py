
import polars as pl
import pytest

from app.services.evening_report_engine import build_report


def test_overlapping_branches_and_pause_cannot_duplicate_or_select_paused_stock():
    from test_evening_report_observation import observation_inputs

    inputs = observation_inputs()
    paused = "000000.SZ"
    inputs.metadata = inputs.metadata.with_columns((pl.col("symbol") == paused).alias("qualification_pause"))
    other = inputs.memberships.with_columns(pl.lit("all").alias("sector_id"), pl.lit("全部").alias("sector_name"))
    inputs.memberships = pl.concat([inputs.memberships, other])
    report = build_report(inputs)
    assert report["selected"] and paused not in report["selected"]
    assert len(set(report["selected"])) == len(report["selected"])
    for row in report["records"]:
        obs = row["observation"]
        assert all(b["rank"] > obs["primary_branch"]["rank"] for b in obs["related_branches"])


def test_published_candidate_uses_event_day_and_open_pullback_for_dip_labels():
    from test_evening_report_observation import observation_inputs

    inputs = observation_inputs()
    symbol = "000000.SZ"
    inputs.market = {"phase": "rally", "ge2_count": 3, "classification": {"sentiment_state": "warm"}}
    target = inputs.prices.filter(pl.col("symbol") == symbol).to_dicts()
    # A rise from 7, followed by a downward reversal, L0=10, H1=12 and two equal lows at 11.2.
    tail = [(7.7, 7.1, 7.7), (8.47, 7.75, 8.47), (9.32, 8.5, 9.32),
            (10.25, 9.4, 10.25), (11.15, 10.3, 11.1), (11.2, 10.5, 10.55),
            (10.7, 10., 10.55), (11.6, 10.6, 11.5), (12., 11.5, 11.9),
            (11.8, 11.2, 11.32), (11.4, 11.2, 11.30)]
    for i, row in enumerate(target):
        j = i - (len(target) - len(tail))
        high, low, close = tail[j] if j >= 0 else (7.05, 6.95, 7.)
        row.update(high=high, low=low, open=low, close=close, raw_high=high, raw_low=low,
                   raw_open=low, raw_close=close, ma10=close, bull_bear_line=close,
                   signal_limit_up=0 <= j < 4, consecutive_limit_ups=j+1 if 0 <= j < 4 else 0,
                   amount=1e9, volume=50. if i == len(target)-2 else 60. if i == len(target)-1 else 100.)
    inputs.prices = pl.concat([inputs.prices.filter(pl.col("symbol") != symbol), pl.DataFrame(target)])
    def snapshot():
        report = build_report(inputs)
        assert symbol in report["selected"]
        return next(r["observation"] for r in report["records"] if r["symbol"] == symbol)

    obs = snapshot()
    assert obs["wave"]["first_pullback_low"] is None
    assert obs["values"]["retrace_pct"] == pytest.approx(.4)
    assert obs["values"]["pullback_volume_mean"] == 55
    assert obs["values"]["first_wave_pullback"] == pytest.approx(1-11.3/12.)
    assert obs["values"]["close_position"] == pytest.approx(.50)
    assert obs["dip"]["status"] == "full"
    assert obs["dip"]["rule_version"] == "dip-rule-v6"
    assert obs["abnormal_move"]["status"] == "pending_benchmark"
    assert "e2" not in obs["dip"]

    inputs.prices = inputs.prices.with_columns(
        pl.when((pl.col("symbol") == symbol) & (pl.col("date") == inputs.trade_date))
        .then(11.19).otherwise("low").alias("low"))
    assert snapshot()["dip"]["status"] == "full"
    inputs.prices = inputs.prices.with_columns(
        pl.when((pl.col("symbol") == symbol) & (pl.col("date") == inputs.trade_date))
        .then(150.).otherwise("volume").alias("volume"))
    assert snapshot()["dip"]["status"] == "partial"
