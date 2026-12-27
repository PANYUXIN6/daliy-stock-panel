from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.api.market_recap import BatchMemoriesRequest
from app.services import recap_index as ri
from app.services import recap_memories, recap_pipeline, recap_slices
from app.services import recap_minutes as rm
from scripts.evaluate_recap_index import classify, summarize

SH, CYB = ri.PRIMARY


def _dates(count):
    return [(date(2025, 12, 31) + timedelta(days=i)).isoformat() for i in range(count)]


def test_amount_requires_formal_records_both_exchanges_and_full_windows(tmp_path):
    days = _dates(4)
    for n, d in enumerate(days):
        path = tmp_path / "kline_daily" / f"date={d}"
        path.mkdir(parents=True)
        pl.DataFrame(
            {
                "symbol": ["600000.SH", "000001.SZ", "920001.BJ"],
                "date": [date.fromisoformat(d)] * 3,
                "amount": [10.0, 20.0 if n != 1 else 0.0, 40.0],
                "volume": [1.0, 1.0, 1.0],
                "open": [1.0, 1.0, 1.0],
                "high": [1.0, 1.0, 1.0],
                "quote_ts": [None, 1 if n == 2 else None, None],
            },
            schema_overrides={"quote_ts": pl.Int64},
        ).write_parquet(path / "part.parquet")
    assert ri.daily_history(tmp_path, days, indices=False) == {days[0]: 30.0, days[3]: 30.0}

    days = _dates(62)
    amounts = {d: 100 - i for i, d in enumerate(days)}
    facts = ri.amount_facts(days, amounts, {})
    assert facts["percentile"]["60"] == pytest.approx(1 / 60, abs=1e-6)
    assert facts["ytd_low"] == {"date": days[-1], "amount": 39}
    assert ri.amount_facts(days[1:], amounts, {})["ytd_low"] is None
    del amounts[days[-2]]
    partial = ri.amount_facts(days, amounts, {})
    assert partial["ytd_low"] is partial["delta_pct"] is partial["percentile"]["60"] is None
    assert partial["ytd_missing_days"] == 1


def test_breadth_respects_scope_and_percent_vs_ratio():
    days = _dates(6)
    obs = dict(
        method_version="v1", exclude_st=True, down_pct=0.32, above_ma20_pct=0.2, median_pct=-0.01
    )
    regimes = dict.fromkeys(days, obs)
    regimes[days[1]] = dict(obs, exclude_st=False)
    regimes[days[2]] = dict(obs, method_version="v0")
    facts = ri.breadth_facts(days, regimes)
    assert facts["last10"][1]["values"] is facts["last10"][2]["values"] is None
    row = facts["last10"][-1]["values"]
    assert (row["down_pct"], row["above_ma20_pct"], row["median_pct"]) == (0.0032, 0.2, -0.01)
    assert facts["prior_mean"]["5"]["down_pct"] is None


@pytest.mark.parametrize("start,auction", [(True, False), (False, True), (False, False)])
def test_session_checks_every_clock_minute_and_lunch_break(start, auction):
    slots = ([570] if auction else []) + list(range(571, 691)) + list(range(781, 901))
    rows = [
        (datetime(2026, 12, 24) + timedelta(minutes=t - int(start)), float(t), 1.0) for t in slots
    ]
    assert rm.session(rows) == {"closes": [630, 690, 840, 900], "am": 120 + int(auction), "pm": 120}
    assert rm.session(rows[:-1]) is None
    assert rm.session([*rows[:12], rows[13], *rows[13:]]) is None
    assert rm.session([(rows[0][0], float("nan"), 0.0), *rows[1:]]) is None


def test_hourly_nine_morning_only_no_gap_bridge_or_retrigger():
    days = _dates(5)
    closes = [
        100,
        101,
        102,
        103,
        104,
        105,
        106,
        107,
        103,
        102,
        101,
        100,
        99,
        98,
        97,
        96,
        95,
        94,
        93,
        92,
    ]
    history = {
        (SH, d): {"closes": closes[i * 4 : i * 4 + 4], "am": 1, "pm": 2} for i, d in enumerate(days)
    }
    bars = {key: {"close": value["closes"][-1]} for key, value in history.items()}
    facts = rm.minute_facts(days, history, bars)
    sh = facts["indices"][SH]
    assert sh["triggers"] == [["10:30", "low"]]
    assert sh["hourly_nine"]["trigger"] is None
    assert facts["change_pct"] == {"am": None, "pm": None}
    assert ri.nine(closes[4:17])["left_censored"]
    assert ri.nine(closes[4:17])["trigger"] is None
    bars[SH, days[2]]["close"] += 1
    mismatch = rm.minute_facts(days, history, bars)["indices"][SH]
    assert mismatch["triggers"] is None
    assert mismatch["gaps"] == {days[2]: "日线与分钟收盘不符"}
    del history[SH, days[2]]
    assert rm.minute_facts(days, history, bars)["indices"][SH]["triggers"] is None


def test_index_asof_excludes_future_prices_and_breaks_at_gap():
    days = _dates(62)
    bars = {
        (SH, d): dict(
            date=date.fromisoformat(d), open=100 + i, close=100 + i, high=101 + i, low=99 + i
        )
        for i, d in enumerate(days)
    }
    facts = ri.index_facts(SH, days[:-1], bars, {}, {})
    assert facts["ma"]["60"] == 130.5
    assert facts["ma_delta_points"]["55"] == 1
    assert facts["daily"][-1][0] == days[-2]
    assert facts["levels"]["20"]["high"] == 161
    del bars[SH, days[-3]]
    assert ri.index_facts(SH, days, bars, {}, {})["ma"]["5"] is None


def test_four_observations_and_missing_intraday():
    sh = {
        "continuous_days": 20,
        "daily": [[None, 100, 102, 99, 100, -0.01, 0.33]] * 19
        + [[None, 101, 104, 100, 103, 0.03, 0.75]],
        "levels": {"20": {"low": 99}},
        "daily_nine": {"trigger": "low"},
        "structure": {
            "low_tests": [
                {"low": 100, "amount": 200, "close_position": 0.3, "breadth": {"down_pct": 0.7}},
                {"amount": 100},
            ]
        },
    }
    indices = {SH: sh, CYB: {"continuous_days": 2, "daily": [[None, 0, 0, 0, 0, 0.01]]}}
    amounts = {"percentile": {"60": 0.1}, "delta_pct": -0.1}
    breadth = {"last10": [{"values": {"down_pct": v}} for v in (0.6, 0.3)]}
    hour = {"indices": {SH: {"triggers": [["10:30", "low"]]}}}
    groups = classify(indices, amounts, breadth, hour)
    assert groups == {
        "1_exhaustion": True,
        "1_without_location": True,
        "2_retest": True,
        "3_window": True,
        "3_dual_period": True,
        "3_dual_without_location": True,
        "4_start": True,
    }
    missing = {"last10": [{"values": None}, {"values": None}]}
    sh["levels"]["20"]["low"] = 96
    assert classify({SH: sh, CYB: {}}, amounts, missing, hour) == {"3_dual_without_location": True}
    hour["indices"][SH]["triggers"] = None
    groups = classify(indices, amounts, breadth, hour)
    assert "3_window" not in groups and "3_dual_period" not in groups


def test_repeated_signals_are_also_reported_without_overlapping_horizons():
    events = [
        dict(date=d, end=e, hit=hit, break_low=False, return_5d=0.01)
        for d, e, hit in (("01", "06", False), ("06", "11", True), ("07", "12", True))
    ]
    stats = summarize(events)
    assert stats["all"]["match"]["n"] == 2
    assert stats["non_overlapping"]["match"]["n"] == 1
    assert stats["non_overlapping"]["control"]["n"] == 1


def test_only_previous_trading_day_view_and_disabled_templates(tmp_path):
    old, today = _dates(2)
    path = recap_pipeline.archive_path(tmp_path, old)
    path.parent.mkdir(parents=True, exist_ok=True)
    output = {"verdict_tag": "观察", "invalidation": "跌破前低"}
    path.write_text(json.dumps({"stages": {"index_style": {"status": "done", "output": output}}}))
    assert recap_slices._previous_view(tmp_path, today) is None
    assert recap_slices._previous_view(tmp_path, old)["invalidation"] == "跌破前低"
    payload = Path(__file__).resolve().parents[2] / "docs/recap-index-cards.json"
    cards = BatchMemoriesRequest.model_validate_json(payload.read_text(encoding="utf-8")).cards
    assert len(cards) == 4 and all(c.stage == "index_style" and not c.enabled for c in cards)
    before = recap_memories.freeze_stage_snapshot("index_style", tmp_path)
    created = recap_memories.batch_create_memories(cards, tmp_path)
    assert len(created) == 4
    assert recap_memories.freeze_stage_snapshot("index_style", tmp_path) == before


def test_attack_keeps_yesterdays_frozen_members_and_deduplicates_leaders(tmp_path):
    days = _dates(6)
    a, b = "600000.SH", "000001.SZ"
    for d in days:
        path = tmp_path / "kline_daily_enriched" / f"date={d}"
        path.mkdir(parents=True)
        pl.DataFrame(
            {
                "symbol": [a, b],
                "date": [date.fromisoformat(d)] * 2,
                "open": [10.0, 10.0],
                "high": [11.0, 10.0],
                "close": [11.0, 9.0] if d == days[-1] else [10.0, 10.0],
                "volume": [1.0, 1.0],
                "amount": [2e9, 1e9],
                "consecutive_limit_ups": pl.Series([1, 0], dtype=pl.UInt32),
                "consecutive_limit_downs": pl.Series([0, 1], dtype=pl.UInt32),
            }
        ).write_parquet(path / "part.parquet")
    name = "示例"
    top = {days[-2]: {name: {"leader_symbol": a}, "另一概念": {"leader_symbol": a}}}
    frozen = {days[-2]: {name: {a}}, days[-1]: {name: {b}}}
    branches = [{"name": name}]
    attack = ri.attack_facts(tmp_path, days, branches, branches, frozen, top)
    assert attack["prior_leaders"]["sample"] == 1
    assert attack["branches"][0]["today_feedback"]["mean_change"] == -0.1
    assert attack["prior_branches"][0]["today_feedback"]["mean_change"] == 0.1
    assert attack["capacity"]["sample"] == 1
    assert attack["capacity"]["mean_change"] == 0.1


def test_index_style_does_not_splice_a_date_beyond_known_calendar(tmp_path):
    first, second, third = _dates(3)
    path = tmp_path / "calendar" / "trading_days.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"days": [first, second], "start": first, "end": second}))
    assert recap_slices._resolve_calendar(tmp_path, third, require_confirmed_day=True) == [third]
