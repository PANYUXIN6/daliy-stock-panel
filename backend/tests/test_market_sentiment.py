from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import regime_builder, sentiment_observations
from app.services.market_sentiment import INPUT_VERSION, classify_sentiment, cohort_performance


def daily(n=60, b=.35, p=.01, j=.2, **overrides):
    return {
        "date": "2026-10-09", "previous_trade_date": "2026-09-30",
        "method_version": sentiment_observations.VERSION,
        "sentiment_inputs_version": INPUT_VERSION, "sentiment_data_version": "fixture-v1",
        "exclude_st": True, "is_complete_day": True, "phase": "rally",
        "limit_up": n, "broken_rate": b, "promo_rate": j, "promo_pool": 12,
        "previous_limit_up_premium": p, "previous_limit_up_pool": 12,
        "previous_limit_up_valid": 12, "previous_limit_up_suspended": 0,
        "previous_limit_up_missing": 0, "previous_limit_up_complete": True,
        **overrides,
    }


@pytest.mark.parametrize(("n", "b", "p", "j", "expected"), [
    (60, .35, None, None, "hot_fragile"),
    (60, .2499, .001, None, "hot"),
    (60, .2499, None, .2, "unknown"),
    (60, .2499, 0, .2, "mixed"),
    (60, .25, None, None, "warm"),
    (60, .3499, None, None, "warm"),
    (39, .35, .01, .2, "mixed"),
    (39, .35, -.001, .2, "cold"),
    (39, .35, None, .149, "cold"),
    (39, .35, None, None, "unknown"),
    (40, .35, -.01, .1, "mixed"),
    (60, None, .01, .2, "unknown"),
])
def test_independent_branches_and_thresholds(n, b, p, j, expected):
    result = classify_sentiment(daily(n, b, p, j), [])
    assert result["sentiment_state"] == expected
    assert result["phase"] == "rally"


def history(n, b, p):
    days = ["2026-09-24", "2026-09-25", "2026-09-28", "2026-09-29", "2026-09-30"]
    return [daily(n, b, p, date=day, previous_trade_date=days[i - 1] if i else "2026-09-23")
            for i, day in enumerate(days)]


def test_direction_is_independent_causal_and_requires_contiguous_complete_history():
    row = daily()
    prior = history(50, .4, 0)
    better = classify_sentiment(row, prior)
    worse = classify_sentiment(row, history(70, .3, .02))
    assert better["sentiment_state"] == worse["sentiment_state"] == "hot_fragile"
    assert better["sentiment_direction"] == "improving"
    assert worse["sentiment_direction"] == "deteriorating"
    assert better["direction_votes"][0]["prior_mean"] == 50
    assert row["date"] not in better["direction_votes"][0]["prior_dates"]
    assert classify_sentiment(row, [*prior, daily(date="2026-10-12", p=1000)]) == better
    assert classify_sentiment(row, prior[1:])["sentiment_direction"] == "unknown"
    assert classify_sentiment(row, [{**r, "exclude_st": False} for r in prior])["sentiment_direction"] == "unknown"
    prior[-1]["previous_trade_date"] = "2026-09-28"
    assert classify_sentiment(row, prior)["sentiment_direction"] == "unknown"


def test_repair_votes_and_small_samples_do_not_create_false_certainty():
    prior = history(40, .24, 0)
    repaired = classify_sentiment(daily(45, .20, .005), prior)
    assert repaired["sentiment_state"] == "repair"
    assert repaired["sentiment_direction"] == "improving"
    small = classify_sentiment(daily(60, .2, .01, previous_limit_up_valid=9), [])
    assert small["evidence"]["previous_limit_up_premium"]["value"] == .01
    assert small["evidence"]["previous_limit_up_premium"]["usable"] is False
    assert small["sentiment_state"] == "unknown"
    small_promo = classify_sentiment(daily(39, .35, .01, 0, promo_pool=9), [])
    assert small_promo["evidence"]["promo_rate"] is None
    assert small_promo["sentiment_state"] == "unknown"
    no_touches = regime_builder._aggregate_daily(pl.DataFrame({
        "date": [date(2020, 1, 2)], "change_pct": [.01],
        "signal_limit_up": [False], "signal_broken_limit_up": [False],
    })).to_dicts()[0]
    assert no_touches["seal_rate"] is None
    assert no_touches["broken_rate"] is None


def cohort_rows():
    previous, current = date(2026, 9, 30), date(2026, 10, 9)
    rows = []
    for day in (previous, current):
        for i in range(12):
            # 除权股票的原始价格下跌，统一复权端点上涨10%。
            rows.append({"symbol": str(i), "date": day, "close": 5. if day == previous else 5.5,
                         "raw_close": 10. if day == previous else 5.5,
                         "raw_high": 10. if day == previous else 5.5,
                         "raw_low": 9. if day == previous else 5.5,
                         "volume": 100., "change_pct": .1,
                         "amount": 1e8, "signal_limit_up": day == previous,
                         "signal_limit_down": False, "signal_broken_limit_up": False})
    rows.append({**rows[-1], "symbol": "new-today", "signal_limit_up": True, "close": 999.})
    return previous, current, rows


def test_previous_set_uses_adjusted_endpoints_with_halts_missing_rows_and_limits():
    previous, current, rows = cohort_rows()
    rows[12].update(volume=0., change_pct=0.)
    frame = pl.DataFrame(rows)
    result = cohort_performance(frame, [previous, current]).to_dicts()[-1]
    assert result["previous_limit_up_pool"] == 12
    assert result["previous_limit_up_valid"] == 11
    assert result["previous_limit_up_suspended"] == 1
    assert result["previous_limit_up_limited"] == 11
    assert result["previous_limit_up_premium"] == pytest.approx(.1)
    assert result["previous_limit_up_complete"] is True
    missing = cohort_performance(frame.filter(~((pl.col("symbol") == "1") & (pl.col("date") == current))), [previous, current]).to_dicts()[-1]
    assert missing["previous_limit_up_missing"] == 1
    assert missing["previous_limit_up_valid"] == 10
    assert missing["previous_limit_up_complete"] is False
    assert classify_sentiment(daily(b=.2, **missing), [])["sentiment_state"] == "unknown"
    assert cohort_performance(frame, [previous, date(2026, 10, 8), current]).to_dicts()[-1]["previous_limit_up_pool"] is None
    assert cohort_performance(frame, []).to_dicts()[-1]["previous_limit_up_premium"] is None


def test_broken_cohort_excludes_closed_limit_and_incomplete_sources_are_not_validated():
    previous, current, rows = cohort_rows()
    for row in rows[:2]:
        row.update(signal_broken_limit_up=True, signal_limit_up=False)
    rows[2].update(signal_broken_limit_up=True)  # 不计入未封住集合
    frame = pl.DataFrame(rows)
    result = cohort_performance(frame, [previous, current]).to_dicts()[-1]
    assert result["previous_broken_pool"] == result["previous_broken_valid"] == 2
    assert result["previous_broken_performance"] == pytest.approx(.1)
    rows[3]["signal_limit_up"] = None
    result = cohort_performance(pl.DataFrame(rows), [previous, current]).to_dicts()[-1]
    assert result["previous_limit_up_complete"] is False
    assert result["previous_broken_complete"] is False


def test_incremental_persistence_and_api_share_one_classification(tmp_path, monkeypatch):
    import json

    from app.api.regime import regime_history, regime_observations
    from app.services import preferences

    previous, current, rows = cohort_rows()
    calendar_path = tmp_path / "calendar" / "trading_days.json"
    calendar_path.parent.mkdir()
    calendar_path.write_text(json.dumps({"days": [str(previous), str(current)]}))
    monkeypatch.setattr(preferences, "get_sentiment_exclude_st", lambda: False)
    monkeypatch.setattr(regime_builder, "_load_index_pct", lambda *_, **__: {})
    requested = []

    def enriched(start, end):
        requested.append((start, end))
        return pl.DataFrame(rows).filter(pl.col("date").is_between(start, end))

    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_enriched_range=enriched)
    result = regime_builder.run_regime_batch(repo, current, current)
    assert requested == [(previous, current)]
    assert result["date"].to_list() == [current]
    assert result["previous_limit_up_premium"][0] == pytest.approx(.1)
    assert result["limit_up_amount"][0] == 1e8
    regime_builder.upsert_regime_history(tmp_path, result)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    stored = sentiment_observations.load_observation(tmp_path, str(current))
    assert stored["classification"] == regime_history(request, limit=120)["rows"][-1]["sentiment"]["classification"]
    assert stored == regime_observations(request, current)["sentiment"]


def test_old_and_unclosed_data_remain_unknown_without_removing_phase():
    row = daily(b=.2)
    del row["sentiment_inputs_version"]
    old = classify_sentiment(row, [])
    assert old["sentiment_state"] == "unknown"
    assert "旧版" in old["evidence"]["previous_limit_up_premium"]["missing_reason"]
    pending = classify_sentiment(daily(is_complete_day=False), [])
    assert pending["heat_level"] == pending["sentiment_state"] == "unknown"
    assert pending["phase"] == "rally"


@pytest.mark.parametrize("preserve_warmup", [False, True])
def test_missing_whole_market_day_cannot_bridge_promotion_and_trigger_cold(tmp_path, preserve_warmup):
    import json

    from app.services.market_phase import with_prev_consecutive

    days = [date(2026, 10, n) for n in (12, 13, 14)]
    calendar = tmp_path / "calendar" / "trading_days.json"
    calendar.parent.mkdir()
    calendar.write_text(json.dumps({"days": [str(day) for day in days]}))
    rows = [{"date": day, "symbol": str(i), "close": 10., "volume": 100.,
             "change_pct": .01, "signal_limit_up": day == days[0],
             "signal_broken_limit_up": day == days[2],
             "consecutive_limit_ups": 1 if day == days[0] else 0}
            for day in (days[0], days[2]) for i in range(12)]
    frame = pl.DataFrame(rows)
    if preserve_warmup:
        # 磁盘慢路径已经在预热阶段带入_prev_*列，也必须重新对照真实日历。
        frame = with_prev_consecutive(frame).filter(pl.col("date") == days[2])
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    result = regime_builder._aggregate_with_cohorts(frame, repo, days[2], days[2], {}).to_dicts()[0]
    assert result["previous_trade_date"] == str(days[1])
    assert result["previous_limit_up_complete"] is None
    assert result["promo_pool"] is None and result["promo_rate"] is None
    assert classify_sentiment(result, [])["sentiment_state"] == "unknown"


def test_cohort_nuclear_ge3_ratio_and_low_board_seal_rate():
    d0, d1, d2 = date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14)
    rows = []
    # 5 nuclear buttons on d2: 4 had D-1 consec >= 3 (ratio = 0.80), 1 had D-1 consec = 1
    for i in range(5):
        sym = f"6001{i:02d}.SH"
        prev_c = 3 if i < 4 else 1
        rows.append({"symbol": sym, "date": d0, "close": 9.0, "high": 9.0, "raw_high": 9.0, "raw_low": 8.5,
                     "volume": 100.0, "change_pct": 0.0, "signal_limit_up": False, "signal_limit_down": False,
                     "signal_broken_limit_up": False, "consecutive_limit_ups": 0})
        rows.append({"symbol": sym, "date": d1, "close": 10.0, "high": 10.0, "raw_high": 10.0, "raw_low": 9.5,
                     "volume": 100.0, "change_pct": 0.10, "signal_limit_up": True, "signal_limit_down": False,
                     "signal_broken_limit_up": False, "consecutive_limit_ups": prev_c})
        rows.append({"symbol": sym, "date": d2, "close": 9.0, "high": 9.5, "raw_high": 9.5, "raw_low": 9.0,
                     "volume": 100.0, "change_pct": -0.10, "signal_limit_up": False, "signal_limit_down": True,
                     "signal_broken_limit_up": False, "consecutive_limit_ups": 0})
    # 8 low-board (D-1 consec in {0, 1}) touching limit-up on d2: 6 sealed, 2 broken -> 0.75
    # plus 2 high-board (D-1 consec == 2) broken on d2: must NOT enter low_board denominator
    for i in range(10):
        sym = f"6002{i:02d}.SH"
        prev_c = 0 if i < 4 else (1 if i < 8 else 2)
        sealed = i < 6
        broken = 6 <= i < 10
        rows.append({"symbol": sym, "date": d0, "close": 9.0, "high": 9.0, "raw_high": 9.0, "raw_low": 8.5,
                     "volume": 100.0, "change_pct": 0.0, "signal_limit_up": False, "signal_limit_down": False,
                     "signal_broken_limit_up": False, "consecutive_limit_ups": 0})
        rows.append({"symbol": sym, "date": d1, "close": 10.0, "high": 10.0, "raw_high": 10.0, "raw_low": 9.5,
                     "volume": 100.0, "change_pct": 0.10 if prev_c > 0 else 0.01, "signal_limit_up": prev_c > 0,
                     "signal_limit_down": False, "signal_broken_limit_up": False, "consecutive_limit_ups": prev_c})
        rows.append({"symbol": sym, "date": d2, "close": 11.0 if sealed else 10.5, "high": 11.0,
                     "raw_high": 11.0, "raw_low": 10.0, "volume": 100.0, "change_pct": 0.10 if sealed else 0.05,
                     "signal_limit_up": sealed, "signal_limit_down": False, "signal_broken_limit_up": broken,
                     "consecutive_limit_ups": (prev_c + 1) if sealed else 0})
    res = cohort_performance(pl.DataFrame(rows), [d0, d1, d2]).to_dicts()[-1]
    assert res["nuclear_button_count"] == 5
    assert res["nuclear_ge3_ratio"] == pytest.approx(0.80)
    assert res["low_board_touched_count"] == 8
    assert res["low_board_seal_rate"] == pytest.approx(0.75)

    ev = classify_sentiment(daily(**res), [])["evidence"]
    assert ev["nuclear_ge3_ratio"] == pytest.approx(0.80)
    assert ev["low_board_touched_count"] == 8
    assert ev["low_board_seal_rate"] == pytest.approx(0.75)

    # nuclear_button_count == 0 -> nuclear_ge3_ratio must be None; 0 low-board touches -> count=0, rate=None
    zero_rows = [
        {**r, "signal_limit_down": False, "signal_limit_up": (r["date"] == d1 and r["consecutive_limit_ups"] > 0),
         "signal_broken_limit_up": False}
        for r in rows
    ]
    res_zero = cohort_performance(pl.DataFrame(zero_rows), [d0, d1, d2]).to_dicts()[-1]
    assert res_zero["nuclear_button_count"] == 0
    assert res_zero["nuclear_ge3_ratio"] is None
    assert res_zero["low_board_touched_count"] == 0
    assert res_zero["low_board_seal_rate"] is None
    ev_zero = classify_sentiment(daily(**res_zero), [])["evidence"]
    assert ev_zero["nuclear_ge3_ratio"] is None
    assert ev_zero["low_board_touched_count"] == 0
    assert ev_zero["low_board_seal_rate"] is None


def test_regime_limit_up_median_20d_and_detect_stale_no_loop(tmp_path, monkeypatch):
    from datetime import timedelta

    from app.services import preferences

    monkeypatch.setattr(preferences, "get_sentiment_exclude_st", lambda: True)
    (tmp_path / "kline_daily_enriched").mkdir(parents=True)
    base = date(2026, 8, 3)
    rows = []
    for i in range(25):
        d = base + timedelta(days=i)
        prev_d = (base + timedelta(days=i - 1)).isoformat() if i > 0 else None
        # Day 12 is incomplete -> must be skipped by rolling D-20..D-1 median
        complete = i != 12
        rows.append({
            "date": d,
            "previous_trade_date": prev_d,
            "method_version": sentiment_observations.VERSION,
            "sentiment_inputs_version": INPUT_VERSION,
            "exclude_st": True,
            "is_complete_day": complete,
            "limit_up": float(20 + i * 2),
            "max_consecutive": 3,
            "first_board": 20,
            "ge2_count": 5,
            "promo_rate": 0.25,
            "seal_rate": 0.72,
            "previous_limit_up_valid": 15,
            "prev_lu_red_rate": 0.55,
            "prev_lu_big_loss_rate": 0.10,
            "nuclear_button_count": 0,
            "nuclear_ge3_ratio": None,
            "low_board_touched_count": 0 if i == 5 else 12,
            "low_board_seal_rate": None if i == 5 else 0.75,
        })
    df = pl.DataFrame(rows, schema_overrides={"nuclear_ge3_ratio": pl.Float64, "low_board_seal_rate": pl.Float64})
    regime_builder.upsert_regime_history(tmp_path, df)
    # load_regime_history computes limit_up_median_20d on legacy parquet without the column
    loaded = regime_builder.load_regime_history(tmp_path).sort("date")
    assert loaded["limit_up_median_20d"][9] is None  # only 9 prior days -> < 10 -> None
    assert loaded["limit_up_median_20d"][10] == pytest.approx(29.0)  # median(20,22,...,38)
    # Day 22 prior window is D-20..D-1 = i in [2..21], excluding incomplete i=12 -> 19 valid days
    expected_22 = sorted([float(20 + k * 2) for k in range(2, 22) if k != 12])[9]
    assert loaded["limit_up_median_20d"][22] == pytest.approx(expected_22)

    # refresh_phase_labels persists limit_up_median_20d
    assert regime_builder.refresh_phase_labels(tmp_path) == 25
    reloaded = regime_builder.load_regime_history(tmp_path).sort("date")
    assert reloaded["limit_up_median_20d"][10] == pytest.approx(29.0)
    assert reloaded["limit_up_median_20d"][22] == pytest.approx(expected_22)

    # detect_stale_dates must NOT loop on legitimate None (nuclear_button_count == 0 or low_board_touched == 0)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    assert regime_builder.detect_stale_dates(tmp_path, repo) == []

    # Missing low_board_touched_count -> stale; nuclear_button_count > 0 with missing nuclear_ge3_ratio -> stale
    mutated = reloaded.with_columns(
        pl.when(pl.col("date") == base + timedelta(days=3))
        .then(None)
        .otherwise(pl.col("low_board_touched_count"))
        .alias("low_board_touched_count"),
        pl.when(pl.col("date") == base + timedelta(days=4))
        .then(2)
        .otherwise(pl.col("nuclear_button_count"))
        .alias("nuclear_button_count"),
    )
    regime_builder.atomic_write_parquet(mutated, regime_builder.regime_path(tmp_path))
    assert regime_builder.detect_stale_dates(tmp_path, repo) == [base + timedelta(days=3), base + timedelta(days=4)]


def test_mindset_v4_relative_median_index_distortion_and_rebound_order():
    from app.services.evening_report_mindset import ROUTES, evaluate_mindset

    base_sent = {
        "phase": "unclassified",
        "sentiment_state": "warm",
        "limit_up": 40,
        "limit_down": 5,
        "prev_lu_valid": 20,
        "prev_lu_red_rate": 0.60,
        "prev_lu_big_loss_rate": 0.10,
        "nuclear_button_count": 0,
        "loss_effect_trend": "neutral",
    }
    # 1) Relative 20d limit_up median replaces fixed 35 ONLY in unclassified + strong_state; None falls back to 35
    below_med = evaluate_mindset(
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**base_sent, "limit_up_median_20d": 50.0}},
    )
    assert below_med["tier"] == "trend_divergence"
    fallback_35 = evaluate_mindset(
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**base_sent, "limit_up": 34, "limit_up_median_20d": None}},
    )
    assert fallback_35["tier"] == "trend_divergence"
    above_fallback = evaluate_mindset(
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**base_sent, "limit_up": 36, "limit_up_median_20d": None}},
    )
    assert above_fallback["tier"] == "active_rotation"
    # Rally phase ignores limit_up_median_20d
    rally_low = evaluate_mindset(
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**base_sent, "phase": "rally", "limit_up": 20, "limit_up_median_20d": 60.0}},
    )
    assert rally_low["tier"] == "active_rotation"

    # 2) index_distortion: triggers -0.2 on active_rotation / ignite_repair; missing style_spread -> None
    distort_ctx = {"sh_above_ma5": True, "cyb_above_ma5_days_10d": 2, "rebound_status": None}
    neg_spread = {"pools": {"large_cap_20b": {"count": 10, "return_5d": -0.02}}}
    distorted = evaluate_mindset(
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**base_sent, "phase": "rally"}},
        style_spread=neg_spread,
        index_context=distort_ctx,
    )
    assert distorted["flags"]["index_distortion"] is True
    assert distorted["position_cap"] == pytest.approx(0.8)
    assert "上证护盘失真-0.2" in distorted["position_cap_deductions"]

    missing_spread = evaluate_mindset(
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**base_sent, "phase": "rally"}},
        style_spread=None,
        index_context=distort_ctx,
    )
    assert missing_spread["flags"]["index_distortion"] is None
    assert missing_spread["position_cap"] == pytest.approx(1.0)

    # 3) rebound_status pending/falsified downgrades active_rotation -> conservative BEFORE ROUTES & deductions
    pending = evaluate_mindset(
        {
            "slot": "close",
            "breadth": {"state": "strong"},
            "sentiment": {**base_sent, "phase": "rally", "loss_effect_trend": "neutral"},
            "index_waves": {"000001.SH": {"regime": "下杀", "pattern": "推动"}},
        },
        style_spread=neg_spread,
        index_context={**distort_ctx, "rebound_status": "rebound_pending"},
    )
    assert pending["rebound_status"] == "rebound_pending"
    assert pending["tier"] == "conservative"
    assert pending["a_min_grade"] == "A1"
    assert pending["open_tracks"]["mainline_A"] == list(ROUTES["conservative"][0])
    assert pending["open_tracks"]["gem_washout"] is False
    assert pending["open_tracks"]["slow_climb"] == ["T0"]
    # Base 0.4 - 0.2 (down wave) = 0.2; conservative does NOT trigger active_rotation 0.8 or index_distortion
    assert pending["position_cap"] == pytest.approx(0.2)
    assert "上证护盘失真-0.2" not in pending["position_cap_deductions"]

    confirmed = evaluate_mindset(
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**base_sent, "phase": "ignite"}},
        index_context={"sh_above_ma5": False, "cyb_above_ma5_days_10d": 5, "rebound_status": "confirmed"},
    )
    assert confirmed["rebound_status"] == "confirmed"
    assert confirmed["tier"] == "ignite_repair"
    assert confirmed["a_min_grade"] == "A2"

    # 0925/1430 slots force index_distortion=None and rebound_status=None
    for slot in ("0925", "1430"):
        intra = evaluate_mindset(
            {"slot": slot, "breadth": {"state": "strong"}, "sentiment": {**base_sent, "phase": "rally"}},
            style_spread=neg_spread,
            index_context={**distort_ctx, "rebound_status": "falsified"},
        )
        assert intra["flags"]["index_distortion"] is None
        assert intra["rebound_status"] is None
        assert intra["tier"] == "active_rotation"


def test_mindset_v5_continuous_nuclear_penalty_high_low_switch_and_hard_guards():
    from app.services.evening_report_mindset import evaluate_mindset

    tol_sent = {
        "phase": "rally",
        "sentiment_state": "warm",
        "limit_up": 55,
        "limit_down": 10,
        "prev_lu_valid": 20,
        "prev_lu_red_rate": 0.50,
        "prev_lu_big_loss_rate": 0.20,
        "nuclear_button_count": 4,  # r = 20% -> raw_penalty = 0.40
        "nuclear_ge3_ratio": 0.70,  # >= 0.65
        "low_board_touched_count": 5,
        "low_board_seal_rate": 0.70,
        "loss_effect_trend": "neutral",
    }
    # High-low switch halves nuclear_penalty (0.40 -> 0.20); r >= 0.10 forces A1 and closes relay;
    # active_rotation + single down wave: 1.0 -> 0.8 (non-dual-rising) - 0.2 (down wave) - 0.2 (halved nuclear) = 0.4
    ok = evaluate_mindset({
        "slot": "close",
        "breadth": {"state": "strong"},
        "sentiment": tol_sent,
        "index_waves": {"000001.SH": {"regime": "下杀", "pattern": "推动"}},
    })
    assert ok["pre_ok"] is True
    assert ok["pre_ok_reasons"] == []
    assert ok["tier"] == "active_rotation"
    assert ok["a_min_grade"] == "A1"
    assert "relay" not in ok["open_tracks"]["mainline_A"]
    assert "dragon" in ok["open_tracks"]["mainline_A"]
    assert ok["flags"]["high_low_switch_tolerate"] is True
    assert ok["position_cap"] == pytest.approx(0.4)

    # Without high-low switch structure: full raw_penalty=0.40 -> 1.0 - 0.40 = 0.60 (still open, not hard no_open)
    for patch in ({"nuclear_ge3_ratio": 0.64}, {"low_board_touched_count": 4}, {"low_board_seal_rate": 0.69}):
        full_pen = evaluate_mindset({"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**tol_sent, **patch}})
        assert full_pen["pre_ok"] is True and full_pen["tier"] == "active_rotation"
        assert full_pen["flags"]["high_low_switch_tolerate"] is False
        assert full_pen["position_cap"] == pytest.approx(0.6)
        assert full_pen["a_min_grade"] == "A1" and "relay" not in full_pen["open_tracks"]["mainline_A"]

    # Hard circuit-breakers (exact 4 systemic conditions):
    # default active_non_st=None -> 4500 * 0.005 = 22.5 -> round=22
    not_breached = evaluate_mindset({"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**tol_sent, "limit_down": 21}})
    assert not_breached["pre_ok"] is True and not_breached["tier"] == "active_rotation"

    hard_cases = [
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**tol_sent, "limit_down": 22}},
        {"slot": "close", "breadth": {"state": "strong", "active_non_st": 5000}, "sentiment": {**tol_sent, "limit_down": 25}},
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**tol_sent, "phase": "ice"}},
        {"slot": "close", "breadth": {"state": "weak"}, "sentiment": {**tol_sent, "phase": "ebb"}},
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**tol_sent, "sentiment_state": "cold"}},
        {"slot": "close", "breadth": {"state": "strong"}, "sentiment": {**tol_sent, "prev_lu_red_rate": 0.29, "prev_lu_big_loss_rate": 0.30}},
        {
            "slot": "0925",
            "breadth": {"state": "strong"},
            "sentiment": tol_sent,
            "auction": {"sh_gap": -0.02, "cyb_gap": -0.02, "prev_lu_auction_premium": -0.015},
        },
    ]
    for snap in hard_cases:
        res = evaluate_mindset(snap)
        assert res["tier"] == "no_open"
        assert res["pre_ok"] is False
        assert res["position_cap"] == 0.0
        assert res["flags"]["high_low_switch_tolerate"] is False


def test_classify_sentiment_120d_quantiles_and_cold_start_scale():
    from datetime import timedelta

    # 1) Cold-start (N < 40) with change_valid_count = 2250 -> scale = 0.5 -> medium=20, high=30
    res_small = classify_sentiment(daily(n=30, b=0.20, p=0.01, change_valid_count=2250), [])
    assert res_small["heat_level"] == "high"
    assert res_small["sentiment_state"] == "hot"
    res_small_cold = classify_sentiment(daily(n=19, b=0.40, p=-0.01, change_valid_count=2250), [])
    assert res_small_cold["heat_level"] == "low"
    assert res_small_cold["sentiment_state"] == "cold"

    # Cold-start with change_valid_count = 9000 -> scale = 1.8 -> medium=72, high=108
    res_large = classify_sentiment(daily(n=70, b=0.40, p=-0.01, change_valid_count=9000), [])
    assert res_large["heat_level"] == "low"
    assert res_large["sentiment_state"] == "cold"

    # 2) Full causal history (N = 50 >= 40 complete comparable days): limit_up in [80..129]
    # Q(0.40) = 99.6, Q(0.70) = 114.3 -> n=80 is below medium_thresh (cold) instead of old hardcoded 60 (hot)!
    base_d = date(2026, 1, 1)
    prior_50 = [
        daily(
            n=80 + i,
            b=0.20,
            p=0.01,
            date=(base_d + timedelta(days=i)).isoformat(),
            previous_trade_date=(base_d + timedelta(days=i - 1)).isoformat(),
        )
        for i in range(50)
    ]
    target_day = (base_d + timedelta(days=50)).isoformat()
    prev_day = (base_d + timedelta(days=49)).isoformat()
    shifted_cold = classify_sentiment(
        daily(n=80, b=0.40, p=-0.01, date=target_day, previous_trade_date=prev_day),
        prior_50,
    )
    assert shifted_cold["heat_level"] == "low"
    assert shifted_cold["sentiment_state"] == "cold"
    shifted_high = classify_sentiment(
        daily(n=120, b=0.20, p=0.01, date=target_day, previous_trade_date=prev_day),
        prior_50,
    )
    assert shifted_high["heat_level"] == "high"
    assert shifted_high["sentiment_state"] == "hot"


def test_intraday_0925_and_1430_pass_through_limit_up_median_20d(tmp_path):
    import json

    from app.services import evening_report_intraday, market_eye

    prev_day, cur_day = "2026-10-14", "2026-10-15"
    (tmp_path / "calendar").mkdir(parents=True)
    (tmp_path / "calendar" / "trading_days.json").write_text(json.dumps({"days": [prev_day, cur_day]}))
    market_eye.save_snapshot(tmp_path, {
        "version": market_eye.VERSION,
        "trade_date": prev_day,
        "slot": "close",
        "breadth": {"state": "strong"},
        "sentiment": {
            "phase": "unclassified",
            "sentiment_state": "warm",
            "limit_up": 40,
            "limit_up_median_20d": 55.0,
            "limit_down": 2,
            "loss_effect_trend": "neutral",
        },
        "index_waves": {},
    })
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    # 0925 slot: limit_up=40 < limit_up_median_20d=55.0 -> trend_divergence (instead of active_rotation under fixed 35)
    doc_0925 = evening_report_intraday.build_0925_slot(
        repo, date.fromisoformat(cur_day), pl.DataFrame(), send_brief=False,
    )
    assert doc_0925["market_eye"]["sentiment"]["limit_up_median_20d"] == pytest.approx(55.0)
    assert doc_0925["decision"]["tier"] == "trend_divergence"
    assert doc_0925["decision"]["rebound_status"] is None
    assert doc_0925["decision"]["flags"]["index_distortion"] is None

    # 1430 slot: live_frame has strong breadth and 40 limit-ups < limit_up_median_20d=55.0 -> trend_divergence
    live_rows = [
        {"symbol": f"6000{i:02d}.SH", "name": f"股{i}", "close": 11.0, "raw_close": 11.0, "prev_close": 10.0,
         "high": 11.0, "low": 10.5, "volume": 1000.0, "change_pct": 0.10, "signal_limit_up": i < 40,
         "signal_limit_down": False}
        for i in range(50)
    ]
    doc_1430 = evening_report_intraday.build_1430_slot(
        repo, None, date.fromisoformat(cur_day), live_frame=pl.DataFrame(live_rows), send_brief=False,
    )
    assert doc_1430 is not None
    assert doc_1430["market_eye"]["sentiment"]["limit_up_median_20d"] == pytest.approx(55.0)
    assert doc_1430["decision"]["tier"] == "trend_divergence"
    assert doc_1430["decision"]["rebound_status"] is None
    assert doc_1430["decision"]["flags"]["index_distortion"] is None
