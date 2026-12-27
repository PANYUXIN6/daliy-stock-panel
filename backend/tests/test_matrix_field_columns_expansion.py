"""每日信号路径的字段依赖展开回归测试。

矩阵策略若通过 required_fields_for_params 声明虚拟因子依赖
(limit_up_count_* -> consecutive_limit_ups)，_matrix_field_columns 必须
将其展开为底层矩阵字段，否则 compute_signals 会抛
"MarketDataMatrix missing field: consecutive_limit_ups"。
"""
from __future__ import annotations

import types
from datetime import date, timedelta

import numpy as np
import polars as pl

from app.strategy.engine import StrategyEngine
from app.strategy.matrix import SignalMatrix, build_market_data_matrix


class _ParamVirtualFactorMatrixStrategy:
    def required_fields(self) -> tuple[str, ...]:
        return ()

    def required_signals(self) -> tuple[str, ...]:
        return ()

    def required_fields_for_params(self, params: dict) -> tuple[str, ...]:
        return ("amplitude", "limit_up_count_60d")

    def compute_signals(self, market, params: dict) -> SignalMatrix:
        _ = market.field("amplitude")
        _ = market.field("consecutive_limit_ups")
        zeros = np.zeros(market.shape, dtype=bool)
        return SignalMatrix(
            entry=zeros,
            exit=zeros,
            score=np.zeros(market.shape, dtype=np.float32),
            entry_signal_code=np.zeros(market.shape, dtype=np.int16),
            exit_signal_code=np.zeros(market.shape, dtype=np.int16),
        )


def _mined_limit_up_strategy() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        matrix_strategy=_ParamVirtualFactorMatrixStrategy(),
        basic_filter=None,
        meta={"scoring": {}},
    )


def test_matrix_field_columns_expand_parameter_scoring_dependencies():
    strategy = _mined_limit_up_strategy()
    fields = StrategyEngine._matrix_field_columns(strategy, None, {})
    assert "consecutive_limit_ups" in fields
    assert "amplitude" in fields


def test_mined_limit_up_strategy_signals_build_from_panel_fields():
    rows = []
    start = date(2024, 1, 1)
    for offset in range(80):
        close = 10.0 + offset * 0.04
        rows.append({
            "symbol": "000001.SZ",
            "date": start + timedelta(days=offset),
            "open": close - 0.05,
            "high": close + 0.15,
            "low": close - 0.15,
            "close": close,
            "volume": 1000.0 + offset * 5.0,
            "amount": 100000.0,
            "amplitude": 1.5,
            "turnover_rate": 5.0,
            "consecutive_limit_ups": (offset % 17) + 1 if offset % 17 == 0 else 0,
        })
    panel = pl.DataFrame(rows)
    strategy = _mined_limit_up_strategy()
    market = build_market_data_matrix(
        panel,
        field_columns=StrategyEngine._matrix_field_columns(strategy, None, {}),
    )
    signals = strategy.matrix_strategy.compute_signals(market, {})
    assert signals.shape == market.shape
