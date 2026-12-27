from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
import polars as pl
import pytest

from app.factors.fundamentals import (
    FUNDAMENTAL_FACTOR_NAMES,
    attach_fundamental_factors,
)
from app.factors.registry import factor_columns_view
from app.factors.trial import compute_missing_factors
from app.indicators.pipeline import compute_indicators
from app.indicators.pipeline import compute_signals as compute_indicator_signals
from app.strategy import matrix as matrix_module
from app.strategy.engine import StrategyDataContext, StrategyEngine
from app.strategy.matrix import (
    MatrixPipelineConfig,
    MatrixStrategyPipeline,
    RealtimeMarketDataMatrix,
    build_market_data_matrix,
    build_matrix_score,
    make_signal_matrix,
    matrix_feature,
    validate_signal_matrix,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

def test_common_matrix_features_match_polars_indicator_pipeline():
    rows = []
    start = date(2024, 1, 1)
    for offset in range(100):
        close = 10.0 + offset * 0.03 + np.sin(offset / 4.0) * 0.8
        rows.append({
            "symbol": "000001.SZ",
            "date": start + timedelta(days=offset),
            "open": close - 0.1,
            "high": close + 0.3 + (offset % 3) * 0.02,
            "low": close - 0.25,
            "close": close,
            "volume": 1000.0 + (offset % 7) * 130.0,
        })
    panel = pl.DataFrame(rows)
    features = {
        "prev_close", "change_pct", "change_amount", "amplitude",
        "ma5", "ma20", "ma60", "boll_upper", "boll_lower",
        "high_60d", "low_60d", "momentum_60d", "vol_ratio_5d",
        "annual_vol_20d", "rsi_14",
    }
    enriched = compute_indicators(panel, needed=features)
    market = build_market_data_matrix(panel)

    for name in sorted(features):
        expected = enriched.sort(["date", "symbol"])[name].to_numpy()
        actual = matrix_feature(market, name)[:, 0]
        np.testing.assert_allclose(actual, expected, rtol=2e-5, atol=2e-5, equal_nan=True)

    expected_bias = (
        enriched.sort(["date", "symbol"])["close"].to_numpy()
        / enriched.sort(["date", "symbol"])["ma20"].to_numpy()
        - 1.0
    )
    np.testing.assert_allclose(
        matrix_feature(market, "ma20_bias")[:, 0],
        expected_bias,
        rtol=2e-5,
        atol=2e-5,
        equal_nan=True,
    )


def test_research_factor_catalog_matches_matrix_features():
    rows = []
    start = date(2024, 1, 1)
    for offset in range(120):
        for asset_id, symbol in enumerate(("000001.SZ", "600000.SH")):
            close = 10.0 + asset_id * 5.0 + offset * (0.02 + asset_id * 0.01) + np.sin(offset / 5.0)
            volume = 1000.0 + asset_id * 250.0 + (offset % 9) * 80.0
            rows.append({
                "symbol": symbol,
                "date": start + timedelta(days=offset),
                "open": close - 0.15 + (offset % 3) * 0.02,
                "high": close + 0.35 + asset_id * 0.03,
                "low": close - 0.3,
                "close": close,
                "raw_close": close * 1.8,
                "volume": volume,
                "amount": volume * close,
                "turnover_rate": 1.0 + asset_id * 0.2 + (offset % 7) * 0.05,
                "consecutive_limit_ups": (
                    (offset % 17) + 1 if (asset_id == 0 and offset % 17 == 0)
                    else (2 if (asset_id == 1 and offset % 23 == 0) else 0)
                ),
            })
    panel = pl.DataFrame(rows)
    factor_names = {item["id"] for item in factor_columns_view()}
    expected = compute_missing_factors(panel, factor_names)

    fundamental_names = sorted(factor_names & FUNDAMENTAL_FACTOR_NAMES)
    if fundamental_names:
        # 夹具无财务数据: 两条路径都应得到全 null/NaN 列, 而不是报错。
        expected = expected.with_columns([
            pl.lit(None, dtype=pl.Float64).alias(name)
            for name in fundamental_names
            if name not in expected.columns
        ])
    panel = attach_fundamental_factors(panel, None, fundamental_names)
    market = build_market_data_matrix(
        panel,
        field_columns={
            "raw_close", "amount", "turnover_rate", "consecutive_limit_ups",
            *fundamental_names,
        },
    )

    for name in sorted(factor_names):
        expected_values = expected.sort(["date", "symbol"])[name].to_numpy().reshape(market.shape)
        np.testing.assert_allclose(
            matrix_feature(market, name),
            expected_values,
            rtol=2e-4,
            atol=2e-4,
            equal_nan=True,
            err_msg=name,
        )


def _panel_with_missing_asset_bar() -> pl.DataFrame:
    rows = []
    start = date(2024, 1, 1)
    for offset in range(110):
        for asset_id, symbol in enumerate(("000001.SZ", "600000.SH")):
            if symbol == "000001.SZ" and offset == 43:
                continue
            if asset_id == 0:
                close = (
                    20.0 - offset * 0.15
                    if offset < 35
                    else 14.75 + (offset - 35) * 0.25
                )
            else:
                close = 18.0 + offset * 0.025 + np.sin(offset / 5.0) * 0.7
            rows.append({
                "symbol": symbol,
                "date": start + timedelta(days=offset),
                "open": close - 0.1,
                "high": close + 0.3,
                "low": close - 0.25,
                "close": close,
                "volume": 1000.0 + asset_id * 200.0 + (offset % 7) * 130.0,
            })
    return pl.DataFrame(rows)


def test_matrix_features_skip_missing_asset_bars_like_polars_groups():
    panel = _panel_with_missing_asset_bar()
    features = {
        "prev_close", "change_pct", "change_amount", "amplitude",
        "ma5", "ma20", "ma60", "boll_upper", "boll_lower",
        "high_60d", "low_60d", "momentum_60d", "vol_ratio_5d",
        "annual_vol_20d", "rsi_14",
    }
    enriched = compute_indicators(panel, needed=features)
    market = build_market_data_matrix(panel)
    time_id_by_date = {
        label[:10]: time_id
        for time_id, label in enumerate(market.timestamp_labels)
    }

    for symbol in market.symbols:
        expected_rows = enriched.filter(pl.col("symbol") == symbol).sort("date")
        time_ids = np.array(
            [time_id_by_date[str(value)] for value in expected_rows["date"]],
            dtype=np.intp,
        )
        asset_id = market.symbols.index(symbol)
        for name in sorted(features):
            expected = expected_rows[name].to_numpy()
            actual = matrix_feature(market, name)[time_ids, asset_id]
            np.testing.assert_allclose(
                actual,
                expected,
                rtol=2e-5,
                atol=2e-5,
                equal_nan=True,
                err_msg=f"{symbol} {name}",
            )

    missing_time_id = time_id_by_date["2024-02-13"]
    missing_asset_id = market.symbols.index("000001.SZ")
    for name in features:
        assert np.isnan(matrix_feature(market, name)[missing_time_id, missing_asset_id])


def test_matrix_pipeline_builds_and_reuses_one_compact_valid_bar_index():
    panel = _panel_with_missing_asset_bar()
    market = build_market_data_matrix(panel)
    base_bytes = market.nbytes
    strategy = StrategyEngine._load_file(
        REPO_ROOT / "backend" / "app" / "strategy" / "builtin" / "ma_golden_cross.py"
    ).matrix_strategy

    with patch.object(
        matrix_module,
        "_build_valid_bar_index",
        wraps=matrix_module._build_valid_bar_index,
    ) as build_index:
        MatrixStrategyPipeline().run(
            strategy,
            market,
            {
                "require_ma_golden": True,
                "use_volume_filter": False,
                "require_above_ma60": False,
            },
            MatrixPipelineConfig(
                basic_filter={"enabled": False},
                scoring={},
                order_by=None,
                descending=True,
            ),
        )

    index = market.valid_bars
    assert build_index.call_count == 1
    assert index.rows.size == panel.height
    assert index.offsets.tolist() == [0, 109, 219]
    assert market.valid_bars is index
    assert market.nbytes == base_bytes + index.nbytes


@pytest.mark.parametrize(
    ("strategy_file", "entry_column", "exit_column", "params"),
    [
        (
            "ma_golden_cross.py",
            "signal_ma_golden_5_20",
            "signal_ma_dead_5_20",
            {
                "require_ma_golden": True,
                "use_volume_filter": False,
                "require_above_ma60": False,
            },
        ),
        (
            "macd_golden.py",
            "signal_macd_golden",
            "signal_macd_dead",
            {"require_macd_golden": True, "use_volume_filter": False},
        ),
    ],
)
def test_matrix_crossovers_skip_missing_asset_bars_like_polars_signals(
    strategy_file: str,
    entry_column: str,
    exit_column: str,
    params: dict,
):
    panel = _panel_with_missing_asset_bar()
    indicator_names = (
        {"ma5", "ma20"}
        if strategy_file == "ma_golden_cross.py"
        else {"macd_dif", "macd_dea"}
    )
    enriched = compute_indicators(panel, needed=indicator_names)
    expected = compute_indicator_signals(
        enriched,
        needed={entry_column, exit_column},
    )
    market = build_market_data_matrix(panel)
    strategy_def = StrategyEngine._load_file(
        REPO_ROOT / "backend" / "app" / "strategy" / "builtin" / strategy_file
    )
    actual = strategy_def.matrix_strategy.compute_signals(market, params)
    time_id_by_date = {
        label[:10]: time_id
        for time_id, label in enumerate(market.timestamp_labels)
    }

    for symbol in market.symbols:
        expected_rows = expected.filter(pl.col("symbol") == symbol).sort("date")
        time_ids = np.array(
            [time_id_by_date[str(value)] for value in expected_rows["date"]],
            dtype=np.intp,
        )
        asset_id = market.symbols.index(symbol)
        expected_entry = (
            expected_rows[entry_column].fill_null(False).cast(pl.UInt8).to_numpy()
        )
        expected_exit = (
            expected_rows[exit_column].fill_null(False).cast(pl.UInt8).to_numpy()
        )
        np.testing.assert_array_equal(actual.entry[time_ids, asset_id], expected_entry)
        np.testing.assert_array_equal(actual.exit[time_ids, asset_id], expected_exit)

    missing_time_id = time_id_by_date["2024-02-13"]
    missing_asset_id = market.symbols.index("000001.SZ")
    assert actual.entry[missing_time_id, missing_asset_id] == 0
    assert actual.exit[missing_time_id, missing_asset_id] == 0
    assert actual.entry.any() or actual.exit.any()


def test_builtin_matrix_strategies_use_their_declared_formula_modules():
    strategy_dir = REPO_ROOT / "backend" / "app" / "strategy" / "builtin"
    strategy_files = sorted(
        path for path in strategy_dir.glob("*.py") if path.name != "__init__.py"
    )

    matrix_strategies = []
    for strategy_path in strategy_files:
        strategy = StrategyEngine._load_file(strategy_path)
        if strategy.execution_backend == "matrix_native":
            matrix_strategies.append((strategy_path, strategy))

    assert matrix_strategies
    for strategy_path, strategy in matrix_strategies:
        assert strategy.matrix_strategy is not None
        assert strategy.matrix_strategy.__class__.__module__ == strategy_path.stem
        assert strategy.filter_fn is None
        assert strategy.filter_history_fn is None


def test_market_matrix_derives_live_raw_close_when_requested():
    panel = pl.DataFrame({
        "symbol": ["000001.SZ", "600000.SH"],
        "date": [date(2024, 1, 1)] * 2,
        "open": [10.0, 20.0],
        "high": [10.2, 20.2],
        "low": [9.8, 19.8],
        "close": [10.1, 20.1],
        "volume": [1_000.0, 2_000.0],
    })
    market = build_market_data_matrix(panel, field_columns={"raw_close"})

    np.testing.assert_array_equal(market.field("raw_close"), market.close)

    live = RealtimeMarketDataMatrix(
        panel,
        field_columns={"raw_close"},
    )
    live.update(panel.with_columns(pl.lit(date(2024, 1, 2)).alias("date")))
    snapshot = live.snapshot()
    np.testing.assert_array_equal(snapshot.field("raw_close")[-1], snapshot.close[-1])



def test_chunked_matrix_score_matches_previous_full_matrix_formula():
    row_count = 4
    asset_count = 600
    symbols = [f"{asset_id:06d}.SZ" for asset_id in range(asset_count)]
    rows = []
    rng = np.random.default_rng(20260715)
    for time_id in range(row_count):
        for asset_id, symbol in enumerate(symbols):
            rows.append({
                "symbol": symbol,
                "date": date(2024, 1, 1) + timedelta(days=time_id),
                "open": 10.0,
                "high": 10.0,
                "low": 10.0,
                "close": 10.0,
                "volume": 1_000.0,
                "feature_a": float(rng.normal()),
                "feature_b": float((asset_id % 7) - 3),
            })
    market = build_market_data_matrix(
        pl.DataFrame(rows),
        field_columns={"feature_a", "feature_b"},
    )
    universe = rng.random(market.shape) > 0.2
    weights = {"feature_a": 0.75, "feature_b": 0.25}

    expected = np.zeros(market.shape, dtype=np.float32)
    all_finite = universe.copy()
    total_weight = sum(weights.values())
    for name, weight in weights.items():
        values = market.field(name)
        finite = universe & np.isfinite(values)
        all_finite &= np.isfinite(values)
        row_min = np.min(np.where(finite, values, np.inf), axis=1)
        row_max = np.max(np.where(finite, values, -np.inf), axis=1)
        row_range = row_max - row_min
        normalized = np.zeros(market.shape, dtype=np.float32)
        varying = finite & np.isfinite(row_range[:, None]) & (row_range[:, None] > 0)
        equal = finite & ~varying
        np.divide(
            values - row_min[:, None],
            row_range[:, None],
            out=normalized,
            where=varying,
        )
        normalized[equal] = np.float32(0.5)
        expected += normalized * np.float32(weight / total_weight)
    expected *= np.float32(100.0)
    expected[~universe | ~all_finite] = 0.0

    actual = build_matrix_score(
        market,
        universe,
        weights,
        "score",
        True,
        fallback=np.zeros(market.shape, dtype=np.float32),
    )
    np.testing.assert_array_equal(actual, expected)

    inverted = build_matrix_score(
        market,
        universe,
        weights,
        "score",
        True,
        fallback=np.zeros(market.shape, dtype=np.float32),
        directions={"feature_a": "low", "feature_b": "low"},
    )
    np.testing.assert_allclose(
        inverted[universe],
        np.float32(100.0) - expected[universe],
        rtol=1e-6,
        atol=1e-6,
    )



def test_matrix_pipeline_applies_basic_filter_and_candidate_scoring():
    panel = pl.DataFrame({
        "symbol": ["000001.SZ", "600000.SH"],
        "name": ["A", "B"],
        "date": [date(2024, 1, 1)] * 2,
        "open": [10.0, 20.0],
        "high": [10.0, 20.0],
        "low": [10.0, 20.0],
        "close": [10.0, 20.0],
        "volume": [100.0, 100.0],
        "amount": [50.0, 500.0],
    })
    market = build_market_data_matrix(panel, field_columns={"amount"})

    class AllEntries:
        def required_fields(self):
            return frozenset({"close"})

        def required_warmup_bars(self, params):
            return 1

        def compute_signals(self, market, params):
            return make_signal_matrix(market.shape, entry=np.ones(market.shape, dtype=np.uint8))

    signals = MatrixStrategyPipeline().run(
        AllEntries(),
        market,
        {},
        MatrixPipelineConfig(
            basic_filter={"enabled": True, "amount_min": 100.0},
            scoring={"close": 1.0},
            order_by="score",
            descending=True,
        ),
    )

    assert signals.entry.tolist() == [[0, 1]]
    assert signals.score.tolist() == [[0.0, 50.0]]


def test_signal_matrix_validation_rejects_mutable_strategy_output():
    signals = make_signal_matrix((2, 1))
    mutable_entry = signals.entry.copy()
    invalid = type(signals)(
        entry=mutable_entry,
        exit=signals.exit,
        score=signals.score,
        entry_signal_code=signals.entry_signal_code,
        exit_signal_code=signals.exit_signal_code,
    )
    with pytest.raises(ValueError, match="read-only"):
        validate_signal_matrix(invalid, (2, 1))


def test_matrix_pipeline_applies_asset_pool_before_cross_sectional_scoring():
    panel = pl.DataFrame({
        "symbol": ["000001.SZ", "600000.SH"],
        "name": ["A", "B"],
        "date": [date(2024, 1, 1)] * 2,
        "open": [10.0, 20.0],
        "high": [10.0, 20.0],
        "low": [10.0, 20.0],
        "close": [10.0, 20.0],
        "volume": [100.0, 100.0],
    })
    market = build_market_data_matrix(panel)

    class AllEntries:
        def required_fields(self):
            return frozenset({"close"})

        def required_warmup_bars(self, params):
            return 1

        def compute_signals(self, market, params):
            return make_signal_matrix(market.shape, entry=np.ones(market.shape, dtype=np.uint8))

    signals = MatrixStrategyPipeline().run(
        AllEntries(),
        market,
        {},
        MatrixPipelineConfig(
            basic_filter={"enabled": False},
            scoring={"close": 1.0},
            order_by="score",
            descending=True,
            asset_mask=np.array([False, True]),
        ),
    )

    assert signals.entry.tolist() == [[0, 1]]
    assert signals.score.tolist() == [[0.0, 50.0]]


def test_realtime_market_matrix_overwrites_last_row_and_appends_new_bar():
    panel = pl.DataFrame({
        "symbol": ["000001.SZ", "600000.SH"] * 2,
        "name": ["A", "B"] * 2,
        "date": [date(2024, 1, 1)] * 2 + [date(2024, 1, 2)] * 2,
        "open": [10.0, 20.0, 10.5, 20.5],
        "high": [10.2, 20.2, 10.7, 20.7],
        "low": [9.8, 19.8, 10.3, 20.3],
        "close": [10.1, 20.1, 10.6, 20.6],
        "volume": [1_000.0, 2_000.0, 1_100.0, 2_100.0],
        "amount": [10_100.0, 40_200.0, 11_660.0, 43_260.0],
    })
    buffer = RealtimeMarketDataMatrix(panel, field_columns={"amount"})

    same_bar = panel.filter(pl.col("date") == date(2024, 1, 2)).with_columns(
        (pl.col("close") + 5.0).alias("close")
    )
    buffer.update(same_bar)
    snapshot = buffer.snapshot()
    assert snapshot.shape == (2, 2)
    assert snapshot.close[-1].tolist() == pytest.approx(same_bar.sort("symbol")["close"].to_list())
    assert buffer.build_count == 1
    assert buffer.update_count == 1
    assert not snapshot.close.flags.writeable

    next_bar = same_bar.with_columns(pl.lit(date(2024, 1, 3)).alias("date"))
    buffer.update(next_bar)
    assert buffer.snapshot().shape == (3, 2)
    assert buffer.build_count == 1
    assert buffer.update_count == 2


def test_strategy_engine_runs_matrix_strategy_without_legacy_filter():
    start = date(2024, 1, 1)
    rows = []
    for offset in range(65):
        values = (
            ("000001.SZ", 10.0 + offset * 0.05),
            ("600000.SH", 20.0 + offset * 0.03),
        )
        for symbol, close in values:
            rows.append({
                "symbol": symbol,
                "name": symbol,
                "date": start + timedelta(days=offset),
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": 1_000_000.0,
                "amount": 100_000_000.0,
                "total_shares": 1_000_000_000.0,
                "float_shares": 800_000_000.0,
            })
    history = pl.DataFrame(rows)
    target = start + timedelta(days=64)
    engine = StrategyEngine(
        strategy_dirs=[REPO_ROOT / "backend" / "app" / "strategy" / "builtin"],
    )
    strategy = engine.get("macd_golden")
    assert strategy.filter_fn is None

    result = engine.run(
        "macd_golden",
        StrategyDataContext(
            asset_type="stock",
            timeframe="1d",
            as_of=target,
            current=history.filter(pl.col("date") == target),
            history=history,
        ),
        pool=["600000.SH"],
        params={"require_macd_golden": False, "use_volume_filter": False},
        overrides={"basic_filter": {"enabled": False}},
    )

    assert [row["symbol"] for row in result.rows] == ["600000.SH"]
    assert result.total == 1
    strategy.meta.update({"order_by": "close", "descending": False, "limit": 1})
    ascending = engine.run(
        "macd_golden", StrategyDataContext(asset_type="stock", timeframe="1d", as_of=target,
                                           current=history.filter(pl.col("date") == target), history=history),
        params={"require_macd_golden": False, "use_volume_filter": False},
        overrides={"basic_filter": {"enabled": False}, "scoring_replace": True},
    )
    assert [row["symbol"] for row in ascending.rows] == ["000001.SZ"]



def test_strategy_engine_run_all_builds_one_shared_matrix():
    start = date(2024, 1, 1)
    rows = []
    for offset in range(65):
        close = 10.0 + offset * 0.05
        rows.append({
            "symbol": "000001.SZ",
            "name": "A",
            "date": start + timedelta(days=offset),
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 1_000_000.0,
            "amount": 100_000_000.0,
            "total_shares": 1_000_000_000.0,
            "float_shares": 800_000_000.0,
        })
    history = pl.DataFrame(rows)
    target = start + timedelta(days=64)
    engine = StrategyEngine(
        strategy_dirs=[REPO_ROOT / "backend" / "app" / "strategy" / "builtin"],
    )
    original = engine.get("macd_golden")
    engine._strategies["macd_copy"] = replace(
        original,
        meta={**original.meta, "id": "macd_copy"},
    )
    params = {"require_macd_golden": False, "use_volume_filter": False}
    overrides = {"basic_filter": {"enabled": False}}

    with patch(
        "app.strategy.matrix.build_market_data_matrix",
        wraps=matrix_module.build_market_data_matrix,
    ) as build:
        results = engine.run_all(
            StrategyDataContext(
                asset_type="stock",
                timeframe="1d",
                as_of=target,
                current=history.filter(pl.col("date") == target),
                history=history,
            ),
            strategy_ids=["macd_golden", "macd_copy"],
            params_map={"macd_golden": params, "macd_copy": params},
            overrides_map={"macd_golden": overrides, "macd_copy": overrides},
        )

    assert build.call_count == 1
    assert results["macd_golden"].total == 1
    assert results["macd_copy"].total == 1


def _market_row(symbol: str, day: int, price: float, **overrides) -> dict:
    return {
        "symbol": symbol,
        "name": symbol,
        "date": date(2024, 1, 1) + timedelta(days=day),
        "open": overrides.get("open", price),
        "high": overrides.get("high", price),
        "low": overrides.get("low", price),
        "close": overrides.get("close", price),
        "volume": overrides.get("volume", 100_000.0),
        "signal_limit_up": overrides.get("signal_limit_up", False),
        "signal_limit_down": overrides.get("signal_limit_down", False),
    }


def test_build_market_data_matrix_sparse_alignment_is_stable_readonly_and_not_forward_filled():
    """补回 [P2 #22]: build_market_data_matrix 稀疏对齐、只读、不前向填充且与输入行序无关。"""
    panel = pl.DataFrame([
        _market_row("B", 1, 20.0),
        _market_row("A", 2, 12.0),
        _market_row("A", 0, 10.0),
    ])
    matrix = build_market_data_matrix(panel)

    assert matrix.symbols == ("A", "B")
    assert matrix.timestamp_labels == ("2024-01-01", "2024-01-02", "2024-01-03")
    assert matrix.shape == (3, 2)
    assert np.isnan(matrix.close[1, 0])
    assert matrix.tradable[1, 0] == 0
    assert matrix.close.flags.writeable is False
    assert matrix.tradable.flags.writeable is False

    reversed_matrix = build_market_data_matrix(panel.reverse())
    np.testing.assert_allclose(matrix.close, reversed_matrix.close, equal_nan=True)
    np.testing.assert_array_equal(matrix.tradable, reversed_matrix.tradable)


def test_build_market_data_matrix_rejects_duplicate_timestamp_symbol():
    """补回 [P2 #22]: 重复 (timestamp, symbol) 必须显式拒绝。"""
    panel = pl.DataFrame([_market_row("A", 0, 10.0), _market_row("A", 0, 11.0)])
    with pytest.raises(ValueError, match="unique timestamp/symbol"):
        build_market_data_matrix(panel)


def test_build_market_data_matrix_intraday_timestamps_share_daily_session_id():
    """补回 [P2 #22]: 同日多根分钟 K 必须归并到同一个 session_id。"""
    panel = pl.DataFrame({
        "symbol": ["A", "A", "A"],
        "datetime": [
            "2024-01-01 09:30:00",
            "2024-01-01 10:30:00",
            "2024-01-02 09:30:00",
        ],
        "open": [10.0, 10.1, 10.2],
        "high": [10.0, 10.1, 10.2],
        "low": [10.0, 10.1, 10.2],
        "close": [10.0, 10.1, 10.2],
        "volume": [100.0, 100.0, 100.0],
    }).with_columns(pl.col("datetime").str.to_datetime())

    matrix = build_market_data_matrix(panel)
    assert matrix.session_ids.tolist() == [0, 0, 1]


def test_build_market_data_matrix_tradable_matches_suspension_rules():
    """补回 [P2 #22]: 停牌判定契约（零量平价不可交易，零量有波动可交易，零价不可交易）。"""
    panel = pl.DataFrame([
        _market_row("A", 0, 10.0, volume=100.0),
        _market_row("B", 0, 10.0, volume=0.0),
        _market_row("C", 0, 10.0, volume=0.0, high=11.0, low=9.0),
        _market_row("D", 0, 0.0, volume=100.0),
    ])
    matrix = build_market_data_matrix(panel)
    tradable = dict(zip(matrix.symbols, matrix.tradable[0].tolist(), strict=True))
    assert tradable == {"A": 1, "B": 0, "C": 1, "D": 0}
