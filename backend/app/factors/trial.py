"""自定义公式因子试算校验（供策略包导入等现网路径复用，不依赖离线回测子系统）。"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import polars as pl
from fastapi import HTTPException, Request

from app.factors.dsl import FACTOR_COLUMN, compile_formula
from app.factors.registry import factor_dependencies, get_factor
from app.market_time import cn_today
from app.parquet import scan_enriched_parquet
from app.strategy.scoring import (
    VIRTUAL_SCORING_DEPENDENCIES as DERIVED_FACTOR_DEPENDENCIES,
)
from app.strategy.scoring import materialize_scoring_columns
from app.tickflow.repository import enriched_dirname

logger = logging.getLogger(__name__)


def load_trial_panel(
    repo,
    start: date,
    end: date,
    columns: list[str] | None = None,
    asset_type: str = "stock",
) -> pl.DataFrame:
    """从本地 enriched Parquet 直接加载试算所需的窄列历史面板。"""
    root = getattr(getattr(repo, "store", None), "data_dir", None)
    if root is None:
        return pl.DataFrame()
    from app.services.daily_health import assert_usable

    assert_usable(Path(root), asset_type)
    enriched_glob = str(Path(root) / enriched_dirname(asset_type) / "**" / "*.parquet")
    try:
        lf = scan_enriched_parquet(enriched_glob)
        if columns is not None:
            available = set(lf.collect_schema().names())
            selected = [col for col in columns if col in available]
            if "symbol" not in selected and "symbol" in available:
                selected.insert(0, "symbol")
            if "date" not in selected and "date" in available:
                selected.insert(1, "date")
            lf = lf.select(selected)
        return (
            lf.filter((pl.col("date") >= start) & (pl.col("date") <= end))
            .sort(["symbol", "date"])
            .collect(engine="streaming")
        )
    except Exception as exc:  # noqa: BLE001 - 面板读取失败按空面板 fail-closed 处理
        logger.warning("trial load panel failed: %s", exc, exc_info=True)
        return pl.DataFrame()


def compute_missing_factors(
    panel: pl.DataFrame,
    factor_cols: set[str],
    *,
    assume_sorted: bool = False,
) -> pl.DataFrame:
    """补算公式试算所需的扩展列、内置指标、虚拟衍生因子与已注册自定义/复合因子。"""
    required = {"symbol", "date", "open", "high", "low", "close", "volume"}
    if not required.issubset(panel.columns):
        missing = sorted(required - set(panel.columns))
        logger.warning("factors %s cannot be computed, missing columns: %s", factor_cols, missing)
        return panel

    from app.factors import ext_factors
    from app.indicators.pipeline import compute_indicators

    if factor_cols & ext_factors.ext_factor_ids():
        panel = ext_factors.attach_ext_columns(panel, include_snapshot=False)

    registry_names = {
        name for name in factor_cols
        if (spec := get_factor(name)) is not None and spec.kind in ("custom", "composite")
    }
    if registry_names:
        base_deps: set[str] = set()
        for name in registry_names:
            spec = get_factor(name)
            if spec is not None:
                base_deps.update(spec.dependencies)
        base_deps -= set(panel.columns) | registry_names
        if base_deps:
            panel = compute_missing_factors(panel, base_deps, assume_sorted=assume_sorted)
        panel = materialize_scoring_columns(panel, registry_names)
        factor_cols = factor_cols - registry_names
        if not factor_cols:
            return panel

    derived = factor_cols & set(DERIVED_FACTOR_DEPENDENCIES)
    indicator_columns = factor_cols - derived
    for factor_name in derived:
        indicator_columns.update(DERIVED_FACTOR_DEPENDENCIES[factor_name])
    panel = compute_indicators(
        panel,
        needed=indicator_columns,
        assume_sorted=assume_sorted,
    )
    return materialize_scoring_columns(panel, derived)


def _prepare_financial_inputs(request: Request, panel: pl.DataFrame, compiled, asset_type: str) -> pl.DataFrame:
    if asset_type != "stock":
        return panel
    from app.data_providers.base import ProviderRateLimitError
    from app.services.financial_demand import financial_factors, prepare_factor_frame

    names = compiled.referenced_factors | compiled.dependencies
    if not financial_factors(names):
        return panel
    try:
        return prepare_factor_frame(request.app.state.repo.store.data_dir, panel, names)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except ProviderRateLimitError as exc:
        raise HTTPException(429, "财务数据源限流，请稍后重试") from exc


def _trial_nonempty(request: Request, formula: str, asset_type: str = "stock") -> None:
    """保存前置校验: 公式在最近 40 个交易日有非空输出 (fail-closed)。"""
    compiled = compile_formula(formula)
    if not compiled.ok:
        raise HTTPException(status_code=400, detail={"errors": [e.to_dict() for e in compiled.errors]})

    calendar_days = int((compiled.warmup_bars + 40) * 1.6) + 15
    base_columns = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "turnover_rate"]
    deps = set(compiled.dependencies) | set(factor_dependencies(compiled.referenced_factors)) | set(compiled.referenced_factors)
    if "pb_latest" in compiled.referenced_factors or "pb_latest" in compiled.dependencies:
        deps.add("raw_close")
    for extra in sorted(deps - set(base_columns)):
        base_columns.append(extra)
    repo = getattr(request.app.state, "repo", None)
    end = cn_today()
    panel = load_trial_panel(repo, end - timedelta(days=calendar_days), end, columns=base_columns, asset_type=asset_type)
    if panel.is_empty():
        raise HTTPException(status_code=400, detail="当前无历史数据, 无法完成保存前试算 (fail-closed)")
    panel = _prepare_financial_inputs(request, panel, compiled, asset_type)
    physical = set(panel.columns)
    to_compute = set(compiled.referenced_factors) | {d for d in compiled.dependencies if d not in physical}
    if to_compute:
        panel = compute_missing_factors(panel, to_compute)
    prepared = compiled.frame_transform(panel) if compiled.frame_transform else None
    if prepared is None or prepared[FACTOR_COLUMN].is_not_null().sum() == 0:
        raise HTTPException(status_code=400, detail="公式在最近 40 个交易日输出全为空, 拒绝保存")
