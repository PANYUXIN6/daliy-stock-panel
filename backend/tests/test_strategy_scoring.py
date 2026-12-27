from datetime import date, timedelta

import polars as pl
import pytest

from app.strategy.engine import StrategyEngine
from app.strategy.scoring import effective_scoring


def _candidates() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["A", "B"],
        "date": [date(2024, 1, 2)] * 2,
        "close": [11.0, 12.0],
        "ma20": [10.0, 10.0],
        "vol_ratio_5d": [2.0, 1.0],
    })


def test_virtual_scoring_does_not_add_virtual_column():
    weights = {"ma20_bias": 0.6, "vol_ratio_5d": 0.4}
    realtime = StrategyEngine._apply_scoring(_candidates(), weights)

    assert realtime["score"].to_list() == pytest.approx([40.0, 60.0])
    assert "ma20_bias" not in realtime.columns


def test_scoring_reweights_only_available_fields():
    scored = StrategyEngine._apply_scoring(
        _candidates().drop("ma20"),
        {"ma20_bias": 0.6, "vol_ratio_5d": 0.4},
    )

    assert scored["score"].to_list() == pytest.approx([100.0, 0.0])


def test_scoring_can_prefer_lower_factor_values():
    scored = StrategyEngine._apply_scoring(
        _candidates(),
        {"ma20_bias": 0.6, "vol_ratio_5d": 0.4},
        {"ma20_bias": "low"},
    )

    assert scored["score"].to_list() == pytest.approx([100.0, 0.0])


def test_realtime_scoring_materializes_rolling_factor_from_history():
    start = date(2024, 1, 1)
    history = pl.DataFrame({
        "symbol": [symbol for offset in range(11) for symbol in ("A", "B")],
        "date": [start + timedelta(days=offset) for offset in range(11) for _ in range(2)],
        "volume": [
            20.0 if symbol == "A" and offset == 10 else 10.0
            for offset in range(11)
            for symbol in ("A", "B")
        ],
    })
    current = history.filter(pl.col("date") == start + timedelta(days=10))

    scored_current, scored_history = StrategyEngine._materialize_scoring_frames(
        current,
        history,
        {"vol_ratio_10d": 1.0},
    )

    assert scored_current is not None
    assert scored_history is not None
    assert scored_current.sort("symbol")["vol_ratio_10d"].to_list() == pytest.approx([2.0, 1.0])
    assert scored_history["vol_ratio_10d"].drop_nulls().len() == 2


def test_effective_scoring_keeps_legacy_merge_and_supports_full_replace():
    defaults = {"momentum_20d": 0.6, "vol_ratio_5d": 0.4}

    assert effective_scoring(defaults, {"scoring": {"vol_ratio_5d": 0.8}}) == {
        "momentum_20d": 0.6,
        "vol_ratio_5d": 0.8,
    }
    assert effective_scoring(defaults, {
        "scoring": {"rsi_14": 1.0},
        "scoring_replace": True,
    }) == {"rsi_14": 1.0}
    assert effective_scoring(defaults, {
        "scoring": {},
        "scoring_replace": True,
    }) == {}


def test_polars_scoring_drops_missing_and_infinite_inputs_before_ranking():
    frame = pl.DataFrame({"symbol": ["a", "b", "c", "d"], "roe_latest": [None, 10.0, 20.0, float("inf")]})
    scored = StrategyEngine._apply_scoring(frame, {"roe_latest": 1.0})
    assert scored["symbol"].to_list() == ["b", "c"]
    assert scored["score"].to_list() == [0.0, 100.0]
    assert StrategyEngine._apply_scoring(frame, {"roe_latest": 1.0, "pb_latest": 1.0}).is_empty()


def test_missing_matrix_score_is_nan_and_cannot_distort_other_candidates():
    from dataclasses import replace
    from types import MappingProxyType

    import numpy as np

    from app.strategy.matrix import build_market_data_matrix, build_matrix_score

    rows = []
    for day in (date(2024, 1, 2), date(2024, 1, 3)):
        for idx, sym in enumerate(("A.SH", "B.SH", "C.SH", "D.SH"), start=1):
            rows.append({
                "symbol": sym,
                "date": day,
                "open": 10.0,
                "high": 10.0,
                "low": 10.0,
                "close": 10.0,
                "volume": 100.0,
                "amount": 1000.0 * idx,
            })
    market = build_market_data_matrix(pl.DataFrame(rows), field_columns=("amount",))
    roe = np.array([[np.nan, 10.0, 20.0, 30.0]] * 2, dtype=np.float32)
    market = replace(market, fields=MappingProxyType({**market.fields, "roe_latest": roe}))
    score = build_matrix_score(
        market,
        np.ones(market.shape, dtype=bool),
        {"roe_latest": 1.0, "amount": 1.0},
        "score",
        True,
        fallback=np.zeros(market.shape, dtype=np.float32),
    )
    assert np.isnan(score[:, 0]).all()
    np.testing.assert_allclose(score[0, 1:], [0.0, 50.0, 100.0])
