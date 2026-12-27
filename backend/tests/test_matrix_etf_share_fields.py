"""ETF/指数策略依赖解析与运行期基础过滤不得依赖股票专属字段。"""
from __future__ import annotations

from types import SimpleNamespace

from app.strategy.dependencies import StrategyDependencyResolver, _basic_filter_for_asset
from app.strategy.engine import DEFAULT_BASIC_FILTER


class _TurnoverMatrixStrategy:
    def required_fields(self) -> tuple[str, ...]:
        return ("turnover_rate",)

    def required_signals(self) -> tuple[str, ...]:
        return ()

    def required_fields_for_params(self, params: dict) -> tuple[str, ...]:
        scoring = params.get("scoring") or {}
        return tuple(scoring) if isinstance(scoring, dict) else ()

    def required_warmup_bars(self, params: dict) -> int:
        return 1


def _stub_strategy() -> SimpleNamespace:
    return SimpleNamespace(
        meta={"id": "stub_matrix", "scoring": {}},
        basic_filter={**DEFAULT_BASIC_FILTER, "market_cap_min": 5e9},
        entry_signals=[],
        exit_signals=[],
        required_features=(),
        required_signals=(),
        execution_backend="matrix_native",
        matrix_strategy=_TurnoverMatrixStrategy(),
        composite=None,
    )


def _resolve_plan(asset_type: str = "stock"):
    strategy = _stub_strategy()
    return StrategyDependencyResolver().resolve(
        strategy,
        params={
            "scoring": {"turnover_rate": 1.0},
            "directions": {"turnover_rate": "high"},
        },
        basic_filter=dict(strategy.basic_filter),
        entry_signals=strategy.entry_signals,
        exit_signals=strategy.exit_signals,
        overrides={},
        asset_type=asset_type,
    )


def test_etf_plan_does_not_require_share_fields():
    assert _stub_strategy().basic_filter.get("market_cap_min") is not None

    etf_plan = _resolve_plan(asset_type="etf")
    assert "total_shares" not in etf_plan.instrument_columns
    assert "float_shares" not in etf_plan.instrument_columns

    stock_plan = _resolve_plan(asset_type="stock")
    assert "total_shares" in stock_plan.instrument_columns


def test_basic_filter_for_asset_neutralizes_stock_only_runtime_keys() -> None:
    """#215 回归: boards 按股票代码前缀匹配、price_min=3 是股票专属口径,
    对 ETF 不可满足 —— 运行期不中和会让入场候选在掩码阶段静默清零。"""
    sanitized = _basic_filter_for_asset(dict(DEFAULT_BASIC_FILTER), "etf")
    for key in (
        "price_min", "price_max", "boards",
        "market_cap_min", "float_cap_min", "float_cap_max",
        "turnover_min", "turnover_max",
    ):
        assert sanitized[key] is None, f"{key} 应被中和"

    assert sanitized["amount_min"] == DEFAULT_BASIC_FILTER["amount_min"]
    assert sanitized["exclude_st"] is True
    assert sanitized["exclude_new_days"] == 30

    stock = _basic_filter_for_asset(dict(DEFAULT_BASIC_FILTER), "stock")
    assert stock == DEFAULT_BASIC_FILTER
