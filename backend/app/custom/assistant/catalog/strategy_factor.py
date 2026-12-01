from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from app.market_time import cn_today

from .base import ToolContext, ToolSpec, count_rows, parameters
from .common import (
    ENRICHED_UNITS,
    _clamp,
    _clean_obj,
    _clean_value,
    _require_repo,
    _rows,
    quote_display,
)

logger = logging.getLogger(__name__)

_BACKTEST_STATS_KEYS: frozenset[str] = frozenset(
    {
        "total_return",
        "annual_return",
        "max_drawdown",
        "sharpe",
        "sortino",
        "calmar",
        "win_rate",
        "profit_factor",
        "n_trades",
        "avg_pnl",
    }
)

# 回测默认窗口 (对齐 api/backtest.py 的 FACTOR_DEFAULT_DAYS, 受控窗口防超大区间)
_DEFAULT_BACKTEST_DAYS = 180


def list_factors(asset_type: str | None = None, stable_only: bool = False) -> dict[str, Any]:
    """序列化因子目录: factors/registry.py 的 FactorSpec → 精简 dict 列表。"""
    from app.factors.registry import all_factors

    factors = [
        {
            "id": spec.id,
            "label": spec.label,
            "group": spec.group,
            "formula_text": spec.formula_text,
            "unit": spec.unit,
            "kind": spec.kind,
            "dependencies": sorted(spec.dependencies),
            "asset_types": sorted(spec.asset_types),
            "stability": spec.stability,
            "pit": spec.pit,
        }
        for spec in all_factors(asset_type=asset_type, stable_only=stable_only)
    ]
    return {"factors": factors}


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


def run_backtest(
    data_dir: str | Path,
    *,
    strategy_id: str,
    params: dict[str, Any] | None = None,
    start: str | None = None,
    end: str | None = None,
    asset_type: str = "stock",
) -> dict[str, Any]:
    """回测工具桥: 复用 StrategyBacktestConfig + make_worker_task/run_worker_task。

    同步阻塞 (spawn 子进程), 由 execute_tool 用 asyncio.to_thread 调用。
    返回 {"strategy_id", "start", "end", "stats": 精简白名单键}。
    """
    from app.backtest.strategy import StrategyBacktestConfig
    from app.backtest.worker import make_worker_task, run_worker_task
    from app.services.heavy_job_limiter import shared_heavy_job_limiter

    # 缺省结束日用北京日期; 服务器本地 date.today() 会在 UTC/美西主机少取一天。
    end_date = date.fromisoformat(end) if end else cn_today()
    start_date = (
        date.fromisoformat(start) if start else end_date - timedelta(days=_DEFAULT_BACKTEST_DAYS)
    )

    cfg = StrategyBacktestConfig(
        strategy_id=strategy_id,
        symbols=None,
        start=start_date,
        end=end_date,
        params=params,
        asset_type=asset_type,
        # 其余成本/撮合口径走默认 (与 api/backtest.py 的 /strategy/run 默认一致)
    )
    # 与其它重回测端点一致: 走共享重任务限流 (容量 2), 防并发迭代/手动回测叠加挤爆内存
    with shared_heavy_job_limiter.slot("normal"):
        from app.services.auth import AuthError, require_current_session

        if require_current_session()["role"] != "admin":
            raise AuthError("此操作仅限管理员", 403, "ADMIN_REQUIRED")
        task = make_worker_task("backtest", Path(data_dir), cfg)
        result = run_worker_task(task)

    error = result.get("error")
    if error:
        raise ValueError(f"回测失败: {error}")
    stats = result.get("stats") or {}
    return {
        "strategy_id": strategy_id,
        "start": str(start_date),
        "end": str(end_date),
        "units": {"total_return/annual_return/max_drawdown/win_rate": "ratio"},
        "stats": {key: stats[key] for key in _BACKTEST_STATS_KEYS if key in stats},
    }


def _list_factors(args, ctx):
    return list_factors(args.get("asset_type"), bool(args.get("stable_only", False)))


def _list_strategies(args, ctx):
    if ctx.engine is None:
        raise ValueError("策略引擎未就绪。")
    return list_strategies(ctx.engine)


def _run_backtest(args, ctx):
    sid = str(args.get("strategy_id") or "").strip()
    if not sid or ctx.data_dir is None:
        raise ValueError("回测需要策略 ID 和数据目录")
    if ctx.engine is not None and not ctx.engine.has(sid):
        available = ", ".join(item["id"] for item in ctx.engine.list_strategies()[:12])
        raise ValueError(f"策略 {sid} 不存在; 可用策略: {available}")
    return run_backtest(
        ctx.data_dir,
        strategy_id=sid,
        params=args.get("params"),
        start=args.get("start"),
        end=args.get("end"),
        asset_type=args.get("asset_type", "stock"),
    )


def _summarize_list_factors(result):
    factors = result.get("factors")
    return f"返回 {len(factors) if isinstance(factors, list) else 0} 个因子"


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


def _get_factor_values(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    repo = _require_repo(ctx)
    factor = str(args.get("factor") or "").strip()
    if not factor:
        raise ValueError("factor 不能为空, 可先用 list_factors 查看可用因子 id。")
    top = _clamp(args.get("top"), 5, 50, 30)
    descending = str(args.get("direction") or "desc") != "asc"
    df, as_of = repo.get_enriched_latest()
    if df is None or df.is_empty():
        raise ValueError("本地暂无行情数据, 无法读取因子值。")
    if factor not in df.columns:
        raise ValueError(f"因子 {factor} 不在物化列中, 请先用 list_factors 确认因子 id。")
    keep = [c for c in dict.fromkeys(("symbol", factor, "change_pct")) if c in df.columns]
    sub = df.select(keep).drop_nulls(subset=[factor]).sort(factor, descending=descending).head(top)
    names = repo.get_name_map(sub["symbol"].to_list()) if sub.height else {}
    rows = _rows(sub, top)
    for row in rows:
        row.setdefault("name", names.get(row.get("symbol"), ""))
    return {
        "price_basis": "qfq",
        "units": ENRICHED_UNITS,
        "factor": factor,
        "as_of": _clean_value(as_of),
        "count": len(rows),
        "rows": quote_display(rows),
    }


def _summarize_run_backtest(result):
    stats = result.get("stats")
    if not isinstance(stats, dict) or not stats:
        return "回测完成(无指标)"
    return " · ".join(
        str(p)
        for p in (
            f"总收益 {stats.get('total_return', '-')}",
            f"年化 {stats.get('annual_return', '-')}",
            f"回撤 {stats.get('max_drawdown', '-')}",
            f"夏普 {stats.get('sharpe', '-')}",
        )
    )


TOOLS = (
    ToolSpec(
        "list_factors",
        "因子目录",
        "查询可用因子的定义、分类与适用范围。",
        "策略与因子",
        "pro",
        handler=_list_factors,
        parameters=parameters(
            {
                "asset_type": {
                    "type": "string",
                    "enum": ["stock", "etf"],
                    "description": "按适用资产过滤; 缺省返回全部",
                },
                "stable_only": {"type": "boolean", "description": "只返回稳定因子 (排除实验/废弃)"},
            },
            [],
        ),
        model_description="检索可用因子目录 (约 100 个)。返回因子 id、中文名、分组、公式说明、依赖列与适用资产, 用于挑选合法的评分字段与信号依赖。可按 asset_type (stock/etf) 过滤, stable_only=true 时只返回稳定因子。",
        prompt_guidance="查询可用因子用 list_factors。",
        summarizer=_summarize_list_factors,
    ),
    ToolSpec(
        "list_strategies",
        "策略目录",
        "查询当前账号可用策略的标识、参数与说明。",
        "策略与因子",
        "pro",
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
        "pro",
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
    ToolSpec(
        "get_factor_values",
        "因子排名",
        "查询最新交易日已物化因子的市场取值排名。",
        "策略与因子",
        "pro",
        handler=_get_factor_values,
        parameters=parameters(
            {
                "factor": {"type": "string", "description": "因子 id"},
                "top": {"type": "integer", "description": "返回前 N 名 (5-50, 默认 30)"},
                "direction": {
                    "type": "string",
                    "enum": ["desc", "asc"],
                    "description": "排序方向, 默认 desc(从大到小)",
                },
            },
            ["factor"],
        ),
        model_description="查询某因子在最新交易日的全市场取值排名(Top N), 附股票名称与今日涨跌幅。factor 为因子目录中的标识。",
        prompt_guidance="因子数值与排名用 get_factor_values。",
        summarizer=lambda result: f"返回因子 {result.get('factor', '-')} Top{count_rows(result)}",
    ),
    ToolSpec(
        "run_backtest",
        "运行回测",
        "经确认后启动策略回测并返回收益和风险统计。",
        "管理员功能",
        "admin",
        handler=_run_backtest,
        parameters=parameters(
            {
                "strategy_id": {"type": "string", "description": "要回测的策略 id"},
                "params": {
                    "type": "object",
                    "description": "可选的参数覆盖 (键为参数 id, 值为数值/布尔)",
                },
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD; 缺省=最近 180 天"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD; 缺省=今天"},
                "asset_type": {
                    "type": "string",
                    "enum": ["stock", "etf"],
                    "description": "资产类型; 缺省 stock",
                },
            },
            ["strategy_id"],
        ),
        model_description="对已保存到 data/strategies/ 的策略 跑一次全量回测, 返回夏普/回撤/胜率/盈亏比等精简指标。只读操作, 不修改任何策略文件。",
        prompt_guidance="深入验证策略假设时用 run_backtest(动作, 须确认)。",
        summarizer=_summarize_run_backtest,
        locked=True,
        requires_confirmation=True,
        confirm_risk="将启动回测子进程, 占用共享计算资源, 可能需要数秒到数十秒",
    ),
)
