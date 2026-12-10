"""ETF/指数策略依赖解析与运行期基础过滤不得依赖股票专属字段。"""
from __future__ import annotations

from pathlib import Path

from app.strategy.dependencies import StrategyDependencyResolver, _basic_filter_for_asset
from app.strategy.engine import DEFAULT_BASIC_FILTER, StrategyEngine

_BUILTIN = Path(__file__).resolve().parents[1] / "app" / "strategy" / "builtin"


def _engine() -> StrategyEngine:
    return StrategyEngine(strategy_dirs=[_BUILTIN, _BUILTIN.parent / "custom"])


def _resolve_research_plan(engine: StrategyEngine, asset_type: str = "stock"):
    research = engine.get("factor_rank_research")
    return StrategyDependencyResolver().resolve(
        research,
        params={
            "scoring": {"turnover_rate": 1.0},
            "directions": {"turnover_rate": "high"},
        },
        basic_filter=dict(research.basic_filter),
        entry_signals=research.entry_signals,
        exit_signals=research.exit_signals,
        overrides={},
        asset_type=asset_type,
    )


def test_etf_plan_does_not_require_share_fields():
    engine = _engine()
    assert engine.get("factor_rank_research").basic_filter.get("market_cap_min") is not None

    etf_plan = _resolve_research_plan(engine, asset_type="etf")
    assert "total_shares" not in etf_plan.instrument_columns
    assert "float_shares" not in etf_plan.instrument_columns

    stock_plan = _resolve_research_plan(engine, asset_type="stock")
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
