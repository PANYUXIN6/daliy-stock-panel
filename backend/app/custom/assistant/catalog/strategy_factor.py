from __future__ import annotations

import logging
from typing import Any

from .base import ToolContext, ToolSpec, parameters
from .common import (
    ENRICHED_UNITS,
    _clean_obj,
    _clean_value,
    _require_repo,
    quote_display,
)

logger = logging.getLogger(__name__)

def list_strategies(engine) -> dict[str, Any]:
    """序列化策略目录: StrategyEngine.list_strategies(include_research=True) 精简视图。"""
    strategies = []
    for meta in engine.list_strategies(include_research=True):
        strategies.append(
            {
                "id": meta.get("id"),
                "name": meta.get("name", ""),
                "description": meta.get("description", ""),
                "tags": meta.get("tags", []),
                "asset_types": meta.get("asset_types", ["stock"]),
                "timeframes": meta.get("timeframes", ["1d"]),
                "execution_backend": meta.get("execution_backend"),
                "source": meta.get("source"),
                "params": [
                    {
                        "id": p.get("id"),
                        "label": p.get("label", ""),
                        "type": p.get("type", ""),
                        "default": p.get("default"),
                    }
                    for p in meta.get("params", [])
                ],
            }
        )
    return {"strategies": strategies}


def _list_strategies(args, ctx):
    if ctx.engine is None:
        raise ValueError("策略引擎未就绪。")
    return list_strategies(ctx.engine)


def _summarize_list_strategies(result):
    strategies = result.get("strategies")
    return f"返回 {len(strategies) if isinstance(strategies, list) else 0} 个策略"


def _run_strategy(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.services.screener import ScreenerService
    from app.strategy.config import load_override

    repo = _require_repo(ctx)
    if ctx.engine is None:
        raise ValueError("策略引擎未就绪。")
    strategy_id = str(args.get("strategy_id") or "").strip()
    if not strategy_id:
        raise ValueError("strategy_id 不能为空, 可先用 list_strategies 查看。")
    if not ctx.engine.has(strategy_id):
        # 与 run_backtest 同口径: 附带可用 id, 模型一次即可自行修正
        try:
            available = ", ".join(
                str(s.get("id")) for s in ctx.engine.list_strategies()[:12] if s.get("id")
            )
        except Exception:  # noqa: BLE001 — 列举失败不影响策略不存在的错误
            logger.debug("assistant strategy list unavailable", exc_info=True)
            available = ""
        hint = f"; 可用策略: {available}" if available else "; 可先用 list_strategies 查询"
        raise ValueError(f"策略 {strategy_id} 不存在{hint}")
    svc = ScreenerService(repo)
    as_of = svc.latest_date()
    if as_of is None:
        raise ValueError("本地暂无行情数据, 无法执行策略。")
    overrides = load_override(ctx.data_dir, strategy_id) or {} if ctx.data_dir else {}
    context = svc.build_strategy_context(
        ctx.engine,
        as_of,
        [strategy_id],
        overrides_map={strategy_id: overrides},
        prepare_financials=True,
        fetch_missing_financials=False,
    )
    result = ctx.engine.run(strategy_id, context, overrides=overrides or None)
    rows = [_clean_obj(r) for r in (getattr(result, "rows", None) or [])][:30]
    gaps = getattr(result, "financial_data_gaps", [])
    total = int(getattr(result, "total", 0) or 0)
    coverage = {}
    if gaps:
        gap = gaps[0]
        note = f"{gap['strategy_id']} 本地财务因子覆盖 {gap['covered_count']}/{gap['candidate_count']} 只（{', '.join(gap['missing_factors'])}）"
        coverage = {
            "status": "partial" if total else "missing_financial_data",
            "financial_data_gaps": gaps,
            "note": f"已确认命中 {total} 只，{note}" if total else f"{note}，无法确定命中数。",
        }
    return {
        "strategy_id": strategy_id,
        "as_of": _clean_value(getattr(result, "as_of", as_of)),
        "total": None if gaps and not total else total,
        **coverage,
        "elapsed_ms": round(float(getattr(result, "elapsed_ms", 0.0) or 0.0)),
        "rows": quote_display(rows),
        "units": ENRICHED_UNITS,
        "price_basis": "qfq",
    }


TOOLS = (
    ToolSpec(
        "list_strategies",
        "策略目录",
        "查询当前账号可用策略的标识、参数与说明。",
        "策略与因子",
        "guest",
        handler=_list_strategies,
        parameters=parameters({}, []),
        model_description="检索已加载的策略目录 (含 research_only 研究模板)。返回策略 id、名称、描述、标签、适用资产/周期、可调参数与执行后端, 用于参考已有策略或路由。",
        prompt_guidance="查询可用选股策略用 list_strategies。",
        summarizer=_summarize_list_strategies,
    ),
    ToolSpec(
        "run_strategy",
        "执行选股策略",
        "运行策略并返回命中标的。",
        "策略与因子",
        "guest",
        handler=_run_strategy,
        parameters=parameters(
            {"strategy_id": {"type": "string", "description": "策略 id"}}, ["strategy_id"]
        ),
        model_description="以最新交易日报酬面执行一个选股策略并返回命中标的列表(≤30 行)。strategy_id 为策略目录中的标识。",
        prompt_guidance="执行选股策略用 run_strategy, 包括自定义策略。",
        summarizer=lambda result: (
            result.get("note") or f"命中 {result.get('total', 0)} 只 · 耗时 {result.get('elapsed_ms', '-')}ms"
        ),
    ),
)
