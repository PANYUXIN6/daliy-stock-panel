"""市场情绪周期阶段(market_phase)单元测试 — 梯队指标与阶段规则引擎。"""
from __future__ import annotations

from datetime import date, timedelta
from itertools import pairwise

import polars as pl

from app.services.market_phase import (
    CLIMAX_GE2,
    EBB_PROMO,
    ICE_FIRST_BOARD,
    ICE_GE2,
    ICE_HEIGHT,
    PHASE_CLIMAX,
    PHASE_EBB,
    PHASE_ICE,
    PHASE_IGNITE,
    PHASE_RALLY,
    PHASE_REPAIR,
    PHASE_UNCLASSIFIED,
    PHASE_UNKNOWN,
    _ema,
    classify_phase_series,
    finalize_ladder_row,
    with_prev_consecutive,
)
from app.services.regime_builder import _aggregate_daily, refresh_phase_labels, regime_path


def _days(n: int, start: str = "2024-01-01") -> list[date]:
    d0 = date.fromisoformat(start)
    out, cur = [], d0
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _frame(rows: list[dict]) -> pl.DataFrame:
    base = {
        "change_pct": 0.01, "amount": 1e8, "close": 10.0, "ma20": 9.5,
        "signal_limit_up": True, "signal_limit_down": False,
        "signal_broken_limit_up": False,
    }
    return pl.DataFrame([{**base, **r} for r in rows])


class TestLadderMetrics:
    def test_prev_consecutive_and_counts(self):
        d1, d2, d3 = _days(3)
        df = _frame([
            {"symbol": "A", "date": d1, "consecutive_limit_ups": 1},
            {"symbol": "A", "date": d2, "consecutive_limit_ups": 2},
            {"symbol": "A", "date": d3, "consecutive_limit_ups": 0},
            {"symbol": "B", "date": d1, "consecutive_limit_ups": 1},
            {"symbol": "B", "date": d2, "consecutive_limit_ups": 0},
            {"symbol": "C", "date": d2, "consecutive_limit_ups": 3},
        ])
        out = with_prev_consecutive(df)
        prev = {r["symbol"] + str(r["date"]): r["_prev_consec"] for r in out.iter_rows(named=True)}
        assert prev["A" + str(d1)] is None
        assert prev["A" + str(d2)] == 1
        assert prev["B" + str(d2)] == 1

        agg = _aggregate_daily(df)
        by_date = {r["date"]: r for r in agg.iter_rows(named=True)}
        assert by_date[d1]["first_board"] == 2
        assert by_date[d1]["ge2_count"] == 0
        # d2: A=2板(晋级), B=断板(昨1今0), C=3板(新面孔); pool=2(A,B) <10 → promo null
        assert by_date[d2]["ge2_count"] == 2
        assert by_date[d2]["promo_pool"] == 2
        assert by_date[d2]["promo_rate"] is None
        assert by_date[d2]["ladder_completeness"] == 1.0  # 档位 {2,3}, height=3 → 2/2
        assert by_date[d3]["first_board"] == 0

    def test_promo_rate_with_sufficient_pool(self):
        d1, d2 = _days(2)
        rows = []
        for i in range(12):
            rows.append({"symbol": f"S{i}", "date": d1, "consecutive_limit_ups": 1})
            rows.append({
                "symbol": f"S{i}", "date": d2,
                "consecutive_limit_ups": 2 if i < 4 else 0,  # 4 晋级, 8 断板
            })
        agg = _aggregate_daily(_frame(rows))
        d2_row = {r["date"]: r for r in agg.iter_rows(named=True)}[d2]
        assert d2_row["promo_pool"] == 12
        assert d2_row["promo_rate"] == round(4 / 12, 4)

    def test_promo_small_pool_is_null(self):
        row = {"promo_pool": 5, "promo_ok": 5, "max_consecutive": 3, "rungs_filled": 2}
        assert finalize_ladder_row(row)["promo_rate"] is None
        row2 = {"promo_pool": 20, "promo_ok": 8, "max_consecutive": 3, "rungs_filled": 2}
        assert finalize_ladder_row(row2)["promo_rate"] == 0.4

    def test_completeness_gap(self):
        # height=5, 只有 2板和5板 → rungs {2,5} → 2/4
        row = {"max_consecutive": 5, "rungs_filled": 2, "promo_pool": 0, "promo_ok": 0}
        assert finalize_ladder_row(row)["ladder_completeness"] == 0.5


def _series(specs: list[dict]) -> pl.DataFrame:
    """specs: [{days, height, first, ge2, promo, seal, state}] 逐段展开成日序。"""
    rows = []
    for sp in specs:
        for _ in range(sp["days"]):
            rows.append({
                "date": None,  # 由调用方生成后填充
                "max_consecutive": sp["height"],
                "first_board": sp["first"],
                "ge2_count": sp["ge2"],
                "promo_rate": sp["promo"],
                "seal_rate": sp["seal"],
                **({"state": sp.get("state", "range")} if sp.get("state") else {}),
            })
    dates = _days(len(rows))
    for r, d in zip(rows, dates, strict=True):
        r["date"] = d
    return pl.DataFrame(rows)


class TestClassifyPhaseSeries:
    def _labels(self, specs):
        df = _series(specs)
        return classify_phase_series(df)["phase"].to_list()

    def test_climax_and_persistence(self):
        labels = self._labels([
            {"days": 6, "height": 5, "first": 40, "ge2": 12, "promo": 0.2, "seal": 0.6, "state": "strong"},
            {"days": 5, "height": 12, "first": 300, "ge2": CLIMAX_GE2 + 40, "promo": 0.5, "seal": 0.7, "state": "strong"},
            {"days": 8, "height": 5, "first": 40, "ge2": 12, "promo": 0.2, "seal": 0.6, "state": "range"},
        ])
        assert PHASE_CLIMAX in labels
        assert labels[-1] == PHASE_UNCLASSIFIED
        # EMA 平滑 + 2 日确认: 阶段切换总数有限, 不出现 1 日翻转噪声
        switches = sum(1 for a, b in pairwise(labels) if a != b)
        assert switches <= 4

    def test_rally_positive_state(self):
        labels = self._labels([
            {"days": 8, "height": 8, "first": 60, "ge2": 18, "promo": 0.3, "seal": 0.7, "state": "strong"},
        ])
        assert PHASE_RALLY in labels

    def test_short_term_rally_can_diverge_from_weak_state(self):
        labels = self._labels([
            {"days": 8, "height": 8, "first": 60, "ge2": 18, "promo": 0.3, "seal": 0.7, "state": "weak"},
        ])
        assert labels[0] == PHASE_UNCLASSIFIED
        assert labels[1:] == [PHASE_RALLY] * 7

    def test_ice(self):
        labels = self._labels([
            {"days": 6, "height": ICE_HEIGHT - 1, "first": ICE_FIRST_BOARD - 1,
             "ge2": ICE_GE2 - 1, "promo": 0.1, "seal": 0.5, "state": "range"},
        ])
        assert PHASE_ICE in labels

    def test_ebb_from_high(self):
        labels = self._labels([
            {"days": 8, "height": 9, "first": 60, "ge2": 20, "promo": 0.3, "seal": 0.7, "state": "strong"},
            {"days": 6, "height": 6, "first": 30, "ge2": 6, "promo": EBB_PROMO - 0.03, "seal": 0.5, "state": "range"},
        ])
        assert PHASE_EBB in labels

    def test_ignite_expansion(self):
        labels = self._labels([
            {"days": 6, "height": 4, "first": 25, "ge2": 5, "promo": 0.15, "seal": 0.6, "state": "range"},
            {"days": 8, "height": 6, "first": 50, "ge2": 14, "promo": 0.24, "seal": 0.68, "state": "lean_strong"},
        ])
        assert PHASE_IGNITE in labels

    def test_promo_null_leading_days_not_backfilled(self):
        specs = [
            {"days": 4, "height": 5, "first": 40, "ge2": 10, "promo": None, "seal": 0.6, "state": "range"},
            {"days": 4, "height": 6, "first": 50, "ge2": 14, "promo": 0.25, "seal": 0.68, "state": "strong"},
        ]
        df = _series(specs)
        out = classify_phase_series(df)
        assert out["phase"].null_count() == 0


class TestRefreshPhaseLabels:
    def test_roundtrip_writes_phase_keeps_state(self, tmp_path):
        specs = [
            {"days": 10, "height": 8, "first": 60, "ge2": 18, "promo": 0.3, "seal": 0.7, "state": "strong"},
        ]
        df = _series(specs)
        regime_path(tmp_path).parent.mkdir(parents=True)
        df.write_parquet(regime_path(tmp_path))
        n = refresh_phase_labels(tmp_path)
        assert n == 10
        out = pl.read_parquet(regime_path(tmp_path))
        assert {"phase_reason", "phase_candidate", "phase_candidate_count"}.issubset(out.columns)
        assert "phase" in out.columns
        assert PHASE_RALLY in set(out["phase"].to_list())
        assert set(out["state"].to_list()) == {"strong"}

    def test_missing_columns_returns_zero(self, tmp_path):
        regime_path(tmp_path).parent.mkdir(parents=True)
        pl.DataFrame({"date": _days(3), "state": ["range"] * 3}).write_parquet(regime_path(tmp_path))
        assert refresh_phase_labels(tmp_path) == 0


class TestCausalPhaseContract:
    def test_ema_missing_resets_without_future_fill(self):
        assert _ema([None, float("nan"), 3.0, None, 6.0]) == [None, None, 3.0, None, 6.0]
        assert _ema([None, None]) == [None, None]

    def test_prefix_invariance_and_unsorted_alignment(self):
        df = _series([
            {"days": 3, "height": 5, "first": 40, "ge2": 18, "promo": None, "seal": .7},
            {"days": 8, "height": 8, "first": 60, "ge2": 18, "promo": .4, "seal": .7},
        ])
        full = classify_phase_series(df)
        for n in range(1, df.height + 1):
            assert classify_phase_series(df.head(n))["phase"].to_list() == full["phase"].head(n).to_list()
        assert classify_phase_series(df.reverse()).equals(full)

    def test_initial_confirmation_and_missing_interrupt(self):
        df = _series([{"days": 5, "height": 8, "first": 60, "ge2": 18, "promo": .3, "seal": .7}])
        df = df.with_columns(pl.Series("max_consecutive", [8, None, 8, 8, 8]))
        assert classify_phase_series(df)["phase"].to_list() == [
            PHASE_UNCLASSIFIED, PHASE_UNKNOWN, PHASE_UNCLASSIFIED, PHASE_RALLY, PHASE_RALLY,
        ]

    def test_flat_is_not_repair_and_improvement_requires_full_window(self):
        df = _series([{"days": 6, "height": 5, "first": 40, "ge2": 7, "promo": .16, "seal": .65}])
        assert classify_phase_series(df)["phase"].to_list() == [PHASE_UNCLASSIFIED] * 6
        improved = _series([
            {"days": 5, "height": 5, "first": 40, "ge2": 7, "promo": .16, "seal": .65},
            {"days": 3, "height": 5, "first": 40, "ge2": 8, "promo": .18, "seal": .65},
        ])
        labels = classify_phase_series(improved)["phase"].to_list()
        assert labels[:6] == [PHASE_UNCLASSIFIED] * 6
        assert labels[6:] == [PHASE_REPAIR] * 2


    def test_repair_cannot_cross_missing_or_truncated_history(self):
        df = _series([
            {"days": 5, "height": 5, "first": 40, "ge2": 7, "promo": .16, "seal": .65},
            {"days": 3, "height": 5, "first": 40, "ge2": 8, "promo": .18, "seal": .65},
        ])
        assert PHASE_REPAIR not in classify_phase_series(df.tail(5))["phase"].to_list()
        interrupted = df.with_columns(pl.Series("promo_rate", [.16, .16, None, .16, .16, .18, .18, .18]))
        assert PHASE_REPAIR not in classify_phase_series(interrupted)["phase"].to_list()


class TestLadderMissingAndAdjacency:
    def test_missing_counts_are_not_zero(self):
        assert all(v is None for v in finalize_ladder_row({}).values())
        row = finalize_ladder_row({"first_board": 0, "ge2_count": 0, "promo_pool": 0})
        assert row["first_board"] == row["ge2_count"] == row["promo_pool"] == 0
        assert row["promo_rate"] is None
        assert finalize_ladder_row({"promo_pool": 20})["promo_rate"] is None

    def test_null_ladder_does_not_aggregate_as_zero(self):
        d = _days(1)[0]
        row = _aggregate_daily(_frame([
            {"symbol": "A", "date": d, "consecutive_limit_ups": None},
        ])).row(0, named=True)
        assert row["first_board"] is None
        assert row["ge2_count"] is None
        assert row["promo_pool"] is None

    def test_gap_is_not_previous_market_day_and_warmup_survives(self):
        d1, d2, d3 = _days(3)
        df = pl.DataFrame([
            {"symbol": "A", "date": d1, "consecutive_limit_ups": 1},
            {"symbol": "A", "date": d3, "consecutive_limit_ups": 2},
            {"symbol": "B", "date": d1, "consecutive_limit_ups": 1},
            {"symbol": "B", "date": d2, "consecutive_limit_ups": 2},
            {"symbol": "B", "date": d3, "consecutive_limit_ups": 3},
        ])
        # Caller-supplied value alone is not trusted.
        out = with_prev_consecutive(df.with_columns(pl.lit(99).alias("_prev_consec")))
        last = with_prev_consecutive(out.filter(pl.col("date") == d3))
        assert dict(last.select("symbol", "_prev_consec").iter_rows()) == {"A": None, "B": 2}
        from app.services.market_phase import ladder_promo_aggs
        assert last.group_by("date").agg(ladder_promo_aggs())["promo_pool"][0] == 1


    def test_partial_null_ladder_is_not_complete_count(self):
        d = _days(1)[0]
        row = _aggregate_daily(_frame([
            {"symbol": "A", "date": d, "consecutive_limit_ups": 2},
            {"symbol": "B", "date": d, "consecutive_limit_ups": None},
        ])).row(0, named=True)
        assert row["first_board"] is None
        assert row["ge2_count"] is None
        assert row["ladder_completeness"] is None
        assert row["promo_pool"] is None

    def test_no_previous_samples_and_real_empty_pool_differ(self):
        d1, d2 = _days(2)
        df = _frame([
            {"symbol": "A", "date": d1, "consecutive_limit_ups": 0},
            {"symbol": "A", "date": d2, "consecutive_limit_ups": 0},
        ])
        rows = _aggregate_daily(df).sort("date").to_dicts()
        assert rows[0]["promo_pool"] is None
        assert rows[1]["promo_pool"] == 0
        assert rows[1]["promo_rate"] is None


def test_phase_reason_pending_and_confirmed_preserves_existing_phase():
    rows = pl.DataFrame({
        "date": _days(4), "max_consecutive": [3, 3, 20, 20],
        "first_board": [10, 10, 1000, 1000], "ge2_count": [2, 2, 100, 100],
        "promo_rate": [.1] * 4, "seal_rate": [.5] * 4,
    })
    result = classify_phase_series(rows).to_dicts()
    assert result[0]["phase"] == "unclassified"
    assert result[0]["phase_reason"] == "pending_confirmation"
    assert result[0]["phase_candidate"] == "ice" and result[0]["phase_candidate_count"] == 1
    assert result[1]["phase"] == "ice"
    assert result[2]["phase"] == "ice"  # Pending switch keeps the prior confirmed phase.
    assert result[2]["phase_reason"] == "pending_confirmation"
    assert result[3]["phase_candidate_count"] == 2


class TestPhaseDynamicQuantilesAndColdStartScale:
    def test_cold_start_scales_count_thresholds_but_not_height(self):
        # N < 40, change_valid_count = 2250 -> scale = 0.5:
        # rally primary: ge2 >= max(10.0, 15.0 * 0.5)=10.0, height >= max(5.0, 7.0)=7.0 (NOT scaled!), promo >= 0.23
        # rally alt: promo >= 0.30, ge2 >= 12.0 * 0.5 = 6.0, height >= 5.0
        # ice: ge2 <= max(3.0, 6.0 * 0.5)=3.0, first <= max(12.0, 24.0 * 0.5)=12.0, height <= 4.0
        dates = _days(6)
        # height=6 (< 7.0 unscaled) with promo=0.25 (< 0.30 alt), ge2=11 (>= 10.0): must NOT trigger rally!
        df_unscaled_height = pl.DataFrame({
            "date": dates,
            "max_consecutive": [6] * 6,
            "first_board": [30] * 6,
            "ge2_count": [11] * 6,
            "promo_rate": [0.25] * 6,
            "seal_rate": [0.70] * 6,
            "change_valid_count": [2250] * 6,
        })
        assert PHASE_RALLY not in classify_phase_series(df_unscaled_height)["phase"].to_list()

        # height=7 (>= 7.0) with same ge2=11, promo=0.25 -> triggers rally!
        df_height_ok = df_unscaled_height.with_columns(pl.lit(7).alias("max_consecutive"))
        assert classify_phase_series(df_height_ok)["phase"].to_list()[-1] == PHASE_RALLY

        # change_valid_count = 9000 -> scale = 1.8 (clipped):
        # ice: ge2 <= max(3.0, 6.0 * 1.8)=10.8, first <= max(12.0, 24.0 * 1.8)=43.2, height <= 4.0
        df_large_ice = pl.DataFrame({
            "date": dates,
            "max_consecutive": [4] * 6,
            "first_board": [40] * 6,
            "ge2_count": [10] * 6,
            "promo_rate": [0.15] * 6,
            "seal_rate": [0.60] * 6,
            "change_valid_count": [9000] * 6,
        })
        assert classify_phase_series(df_large_ice)["phase"].to_list()[-1] == PHASE_ICE

    def test_120d_causal_quantile_adapts_thresholds_and_is_prefix_invariant(self):
        # Build 45 complete baseline days in a high-capacity market (ge2=30, first=100, height=8),
        # then 4 days with ge2=20, first=70, height=4, promo=0.18, seal=0.65:
        # Q(ge2_s, 0.15) == 30.0 -> ge2_s <= 30.0 & first_s <= 100.0 & height_s <= 4.0 -> ice!
        # Under static v4 thresholds (ge2 <= 6, first <= 24), this could NEVER be ice.
        rows = []
        for _ in range(45):
            rows.append({
                "date": None, "max_consecutive": 8, "first_board": 100, "ge2_count": 30,
                "promo_rate": 0.21, "seal_rate": 0.65, "is_complete_day": True,
                "method_version": "observations-v1", "exclude_st": True, "change_valid_count": 4500,
            })
        for _ in range(10):
            rows.append({
                "date": None, "max_consecutive": 3, "first_board": 40, "ge2_count": 15,
                "promo_rate": 0.18, "seal_rate": 0.65, "is_complete_day": True,
                "method_version": "observations-v1", "exclude_st": True, "change_valid_count": 4500,
            })
        dates = _days(len(rows))
        for r, d in zip(rows, dates, strict=True):
            r["date"] = d
        df = pl.DataFrame(rows)
        full = classify_phase_series(df)
        assert full["phase"].to_list()[-1] == PHASE_ICE
        # Strictly causal prefix invariance
        for cut in (40, 45, 50, len(rows)):
            assert classify_phase_series(df.head(cut))["phase"].to_list() == full["phase"].head(cut).to_list()
