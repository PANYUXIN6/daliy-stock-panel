from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from app.market_time import cn_today

from .base import ToolContext, ToolSpec, count_rows, parameters
from .common import (
    ENRICHED_UNITS,
    _clamp,
    _clean_obj,
    _clean_value,
    _quotes_map,
    _rows,
    _validate_symbol,
    quote_display,
)

logger = logging.getLogger(__name__)


def _partition_dates(data_dir: Path, subdir: str) -> list[str]:
    """date=YYYY-MM-DD 分区目录扫描 — 与 /api/data/status 同款轻量口径, 不读 parquet。"""
    root = data_dir / subdir
    if not root.exists():
        return []
    dates = [d.name[5:] for d in root.iterdir() if d.is_dir() and d.name.startswith("date=")]
    return sorted(dates)


def _biz_days_behind(latest_iso: str | None, today: date) -> int:
    """数据最新日落后今天约多少个工作日 — 无交易日历, 按周一~周五近似, 节假日会高估。

    数的是最新日之后、截至今天 (含) 的工作日: 周五的数据在周六/周日不算落后。
    """
    if not latest_iso:
        return 0
    try:
        latest = date.fromisoformat(str(latest_iso)[:10])
    except ValueError:
        return 0
    count = 0
    cur = latest
    while cur < today:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            count += 1
    return count


def _coverage_section(dates: list[str]) -> dict[str, Any]:
    if not dates:
        return {"present": False}
    return {
        "present": True,
        "earliest_date": dates[0],
        "latest_date": dates[-1],
        "trading_days": len(dates),
    }


def _symbol_coverage(
    ctx: ToolContext,
    symbol: str,
    global_daily_latest: str | None,
    today: date,
) -> dict[str, Any]:
    """单标的覆盖: 近 30 日日K行数/最新日 + 财务报告期, 用于「为什么这只没数据」。"""
    out: dict[str, Any] = {"symbol": symbol}
    if ctx.repo is not None:
        try:
            asset_type = ctx.repo.resolve_asset_type(symbol)
            df = ctx.repo.get_daily_asset(asset_type, symbol, today - timedelta(days=30), today)
            if df is None or df.is_empty():
                out["daily_missing"] = True
                out["latest_daily"] = None
            else:
                last = df.sort("date").tail(1).to_dicts()[0] if "date" in df.columns else {}
                latest = _clean_value(last.get("date"))
                out["latest_daily"] = latest
                out["daily_rows_30d"] = df.height
                out["daily_missing"] = bool(
                    global_daily_latest and latest and str(latest)[:10] < global_daily_latest
                )
        except Exception as exc:  # noqa: BLE001 — 覆盖诊断保留局部读取失败结果
            logger.debug("assistant daily coverage lookup failed", exc_info=True)
            out["daily_error"] = str(exc)[:80]
    if ctx.data_dir is not None:
        try:
            from app.services.financial_sync import get_financial_df

            df = get_financial_df(ctx.data_dir, "metrics")
            if df is None or df.is_empty() or "symbol" not in df.columns:
                out["has_financials"] = False
            else:
                sub = df.filter(pl.col("symbol") == symbol)
                out["has_financials"] = not sub.is_empty()
                period = next(
                    (c for c in ("period_end", "report_date", "end_date") if c in sub.columns), None
                )
                if period and sub.height:
                    out["latest_financial_period"] = _clean_value(sub[period].max())
        except Exception:  # noqa: BLE001 — 可选财务状态失败不影响日线诊断
            logger.debug("assistant financial status unavailable", exc_info=True)
    return out


def _ext_table_freshness(data_dir: Path, table_id: str, mode: str) -> dict[str, Any]:
    """扫描分区目录给出数据新鲜度(轻量, 不读 parquet 内容)。

    timeseries: 最新分区日期 + 分区数; snapshot: part.parquet 是否存在。
    """
    if mode == "snapshot":
        exists = (data_dir / "ext_data" / table_id / "part.parquet").exists()
        return {"has_data": exists}
    base = data_dir / "ext_data" / table_id / "timeseries"
    if not base.exists():
        return {"has_data": False}
    dates = sorted(
        d.name[5:]
        for d in base.iterdir()
        if d.is_dir() and d.name.startswith("date=") and (d / "part.parquet").exists()
    )
    if not dates:
        return {"has_data": False}
    return {
        "has_data": True,
        "latest_date": dates[-1],
        "earliest_date": dates[0],
        "days": len(dates),
    }


def _list_data_capabilities(args, ctx) -> dict[str, Any]:
    """序列化数据源能力目录: capabilities.py 的 CAPABILITY_REGISTRY 精简视图。"""
    from app.data_providers.capabilities import CAPABILITY_REGISTRY

    capabilities = [
        {
            "id": cap["id"],
            "label": cap["label"],
            "desc": cap["desc"],
            "tf_tier": cap["tf_tier"],
        }
        for cap in CAPABILITY_REGISTRY
    ]
    return {"capabilities": capabilities}


def fetch_financial(ctx, symbol, table, ctx_tool="get_financials"):
    from app.services import financial_demand
    from app.services.auth import AuthError, require_current_session

    from ..permissions import require_tool_access

    if require_current_session()["role"] != "admin":
        return {"financial_note": "本地暂无，补采仅限管理员"}
    if ctx.capabilities is None:
        return {"financial_note": "未配置可用财务源"}

    def _before_write():
        if require_current_session()["role"] != "admin":
            raise AuthError("此操作仅限管理员", 403, "ADMIN_REQUIRED")
        require_tool_access(ctx_tool)

    try:
        financial_demand.fetch_stock_history(
            ctx.data_dir,
            ctx.capabilities,
            symbol,
            table,
            before_write=_before_write,
        )
    except AuthError:
        raise
    except Exception as exc:  # noqa: BLE001 -- 供应商失败仅降级该股财务结果
        logger.warning("单股财务读取失败 %s %s: %s", symbol, table, type(exc).__name__)
        return {"financial_note": str(exc) if isinstance(exc, ValueError) else "财务源读取失败"}
    return {}


def _get_financials(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.services.financial_sync import FINANCIAL_TABLES, get_financial_df

    symbol = _validate_symbol(args.get("symbol"))
    table = str(args.get("table") or "metrics")
    if table not in FINANCIAL_TABLES:
        raise ValueError(f"table 必须是 {list(FINANCIAL_TABLES)} 之一。")
    periods = _clamp(args.get("periods"), 1, 8, 4)
    if ctx.data_dir is None:
        raise ValueError("数据目录未就绪。")
    from app.services import financial_demand

    note = {}
    df = get_financial_df(ctx.data_dir, table)
    if (
        ctx.repo
        and ctx.repo.resolve_asset_type(symbol) == "stock"
        and not financial_demand.history_start(ctx.data_dir, table, symbol, df)
    ):
        note = fetch_financial(ctx, symbol, table)
        df = get_financial_df(ctx.data_dir, table)
    if df is None or df.is_empty():
        return {
            **note,
            "symbol": symbol,
            "table": table,
            "rows": [],
            "note": "本地暂无财务数据, 可在数据页同步。",
        }
    sub = df.filter(pl.col("symbol") == symbol)
    if sub.is_empty():
        return {
            **note,
            "symbol": symbol,
            "table": table,
            "rows": [],
            "note": "本地财务数据中没有该标的。",
        }
    # 本地财务表的报告期列是 period_end; 物理行序取决于同步路径, 须显式排序后再取最近 N 期
    sort_col = next(
        (
            c
            for c in ("period_end", "report_date", "end_date", "ann_date", "date")
            if c in sub.columns
        ),
        None,
    )
    if sort_col:
        sub = sub.sort(sort_col)
    sub = sub.tail(periods)
    if sub.height:
        nulls = dict(zip(sub.columns, sub.null_count().row(0), strict=True))
        keep = [c for c in sub.columns if nulls.get(c, 0) < sub.height]
        if keep:
            sub = sub.select(keep)
    rows = _rows(sub, periods)
    return {
        **note,
        "symbol": symbol,
        "table": table,
        "count": len(rows),
        "rows": rows,
        "units": {
            "roe/roa/net_margin/gross_margin/revenue_yoy/net_income_yoy": "percent",
            "monetary_amounts": "CNY",
            "eps_basic/eps_diluted/bps": "CNY/share",
        },
    }


def _get_watchlist(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.services import watchlist as watchlist_service

    items = watchlist_service.list_symbols()
    if not items:
        return {"count": 0, "rows": [], "note": "自选列表为空。"}
    symbols = [str(i.get("symbol") or "") for i in items if i.get("symbol")]
    quotes = _quotes_map(ctx, symbols)
    names = ctx.repo.get_name_map(symbols) if ctx.repo is not None else {}
    rows = []
    for item in items[:300]:
        symbol = str(item.get("symbol") or "")
        quote = quotes.get(symbol, {})
        rows.append(
            {
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "note": item.get("note") or "",
                "close": quote.get("close"),
                "change_pct": quote.get("change_pct"),
            }
        )
    return {
        "count": len(rows),
        "rows": quote_display(rows),
        "price_basis": "qfq",
        "units": ENRICHED_UNITS,
    }


def _add_to_watchlist(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.services import watchlist as watchlist_service

    symbol = _validate_symbol(args.get("symbol"))
    note = str(args.get("note") or "").strip()[:80]
    current = watchlist_service.list_symbols()
    if symbol in {str(r.get("symbol")) for r in current}:
        return {
            "added": False,
            "symbol": symbol,
            "total": len(current),
            "note": f"{symbol} 已在自选列表中, 未重复添加。",
        }
    rows = watchlist_service.add(symbol, note=note)
    return {
        "added": True,
        "symbol": symbol,
        "total": len(rows),
        "note": f"已把 {symbol} 加入自选列表(当前共 {len(rows)} 只)。",
    }


def _get_lots(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.strategy.lots import load_all

    if ctx.data_dir is None:
        raise ValueError("数据目录未就绪。")
    lots = load_all(ctx.data_dir)
    if not lots:
        return {"count": 0, "rows": [], "note": "暂无持仓提醒记录。"}
    symbols = [str(lot.get("symbol") or "") for lot in lots if lot.get("symbol")]
    quotes = _quotes_map(ctx, symbols)
    names = ctx.repo.get_name_map(symbols) if ctx.repo is not None else {}
    rows = []
    for lot in lots[:100]:
        symbol = str(lot.get("symbol") or "")
        quote = quotes.get(symbol, {})
        rows.append(
            {
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "qty": lot.get("qty"),
                "cost_price": lot.get("cost_price"),
                "buy_date": _clean_value(lot.get("buy_date")),
                "target_pct": lot.get("target_pct"),
                "stop_pct": lot.get("stop_pct"),
                "close": quote.get("close"),
                "change_pct": quote.get("change_pct"),
            }
        )
    return {
        "count": len(rows),
        "rows": quote_display(rows),
        "price_basis": {"close": "qfq", "cost_price": "raw"},
        "units": {**ENRICHED_UNITS, "target_pct/stop_pct": "percent"},
    }


def _check_data_coverage(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.services.financial_sync import FINANCIAL_TABLES, get_financial_df
    from app.services.pipeline_jobs import job_store

    if ctx.data_dir is None:
        raise ValueError("数据目录未就绪。")
    today = cn_today()
    daily = _partition_dates(ctx.data_dir, "kline_daily")
    enriched = _partition_dates(ctx.data_dir, "kline_daily_enriched")
    minute = _partition_dates(ctx.data_dir, "kline_minute")
    daily_latest = daily[-1] if daily else None
    enriched_latest = enriched[-1] if enriched else None

    issues: list[str] = []
    if not daily:
        issues.append("本地没有任何股票日线数据, 请先执行数据同步(盘后管道)。")
    elif _biz_days_behind(daily_latest, today) >= 1:
        behind = _biz_days_behind(daily_latest, today)
        issues.append(
            f"日线停留在 {daily_latest}, 落后最近工作日约 {behind} 天(节假日可能高估), 建议补全。"
        )
    if daily and not enriched:
        issues.append("指标数据(enriched)尚未生成, 多数分析页与策略依赖它, 建议运行盘后管道。")
    elif daily and enriched and enriched_latest < daily_latest:
        issues.append(
            f"指标(enriched)停留在 {enriched_latest}, 落后日线 {daily_latest}, 建议重跑盘后管道。"
        )
    if not minute:
        issues.append("本地无分钟K数据(分时图/盘中信号依赖; 未开启分钟同步可忽略)。")

    financials: dict[str, Any] = {}
    any_financial = False
    for table in FINANCIAL_TABLES:
        try:
            df = get_financial_df(ctx.data_dir, table)
        except Exception:  # noqa: BLE001 — 财务覆盖按表隔离读取失败
            logger.debug("assistant financial coverage lookup failed: %s", table, exc_info=True)
            df = None
        if df is None or df.is_empty():
            financials[table] = {"present": False}
            continue
        any_financial = True
        period = next(
            (c for c in ("period_end", "report_date", "end_date") if c in df.columns), None
        )
        financials[table] = {
            "present": True,
            "rows": df.height,
            "latest_period": _clean_value(df[period].max()) if period else None,
        }
    if not any_financial:
        issues.append("本地没有任何财务数据, 财务问答需先同步财务表。")

    result: dict[str, Any] = {
        "today": today.isoformat(),
        "daily": _coverage_section(daily),
        "enriched": _coverage_section(enriched),
        "minute": _coverage_section(minute),
        "financials": financials,
        "issues": issues,
    }

    try:
        active_id = job_store.active_id()
    except Exception:  # noqa: BLE001 — 可选任务状态失败不影响数据覆盖诊断
        logger.debug("assistant active job lookup unavailable", exc_info=True)
        active_id = None
    if active_id:
        job = job_store.get(active_id) or {}
        result["active_job"] = {
            "job_id": active_id,
            "stage": job.get("stage"),
            "progress": job.get("progress"),
            "status": job.get("status"),
        }

    symbol = str(args.get("symbol") or "").strip()
    if symbol:
        symbol = _validate_symbol(symbol)
        info = _symbol_coverage(ctx, symbol, daily_latest, today)
        result["symbol"] = info
        if info.get("daily_missing"):
            issues.append(
                f"{symbol} 本地日线缺失或停更(最新 {info.get('latest_daily') or '无数据'}), "
                "可先补全数据再分析。"
            )
    return result


def _summarize_check_data_coverage(result):
    issue_count = len(result.get("issues") or [])
    return f"发现 {issue_count} 项数据缺口" if issue_count else "数据完整, 无缺口"


def _list_ext_tables(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """列出用户配置的扩展数据表: 模式、字段、说明与数据日期。"""
    if ctx.data_dir is None:
        raise ValueError("数据目录不可用")
    from app.services.ext_data import ExtConfigStore

    configs = ExtConfigStore(Path(ctx.data_dir)).load_all()
    tables: list[dict[str, Any]] = []
    for c in configs:
        item: dict[str, Any] = {
            "id": c.id,
            "label": c.label,
            "mode": c.mode,
            "market_level": c.market_level,
            "description": c.description,
            "fields": [{"name": f.name, "dtype": f.dtype, "label": f.label} for f in c.fields],
        }
        item.update(_ext_table_freshness(Path(ctx.data_dir), c.id, c.mode))
        tables.append(item)
    tables.sort(key=lambda t: (not t.get("has_data"), t["id"]))
    result: dict[str, Any] = {"tables": tables, "count": len(tables)}
    if not tables:
        result["note"] = "还没有配置任何扩展数据表; 可在数据页的扩展数据里创建或上传。"
    return result


def _summarize_list_ext_tables(result):
    count = result.get("count", 0)
    return f"返回 {count} 张扩展表" if count else "暂无扩展数据表"


def _query_ext_table(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """读取一张扩展数据表的行: 支持等值过滤、排序、日期范围, limit 封顶 100。"""
    if ctx.data_dir is None:
        raise ValueError("数据目录不可用")
    from app.services.ext_data import (
        ExtConfigStore,
        apply_row_filters,
        apply_row_sort,
        read_ext_dataframe,
    )

    table = str(args.get("table") or "").strip()
    if not table:
        raise ValueError("缺少参数 table (扩展表 id, 可先用 list_ext_tables 查询)")
    config = ExtConfigStore(Path(ctx.data_dir)).get(table)
    if config is None:
        raise ValueError(f"扩展表不存在: {table} (可先用 list_ext_tables 查看全部表)")

    df, active_date = read_ext_dataframe(
        config,
        Path(ctx.data_dir),
        str(args["date"]) if args.get("date") else None,
        str(args["start_date"]) if args.get("start_date") else None,
        str(args["end_date"]) if args.get("end_date") else None,
    )
    if args.get("filter"):
        df = apply_row_filters(df, [str(args["filter"])])
    if args.get("sort"):
        df = apply_row_sort(df, str(args["sort"]))

    total = df.height
    limit = max(1, min(100, int(args.get("limit") or 20)))
    rows = [{k: _clean_value(v) for k, v in row.items()} for row in df.head(limit).to_dicts()]
    result: dict[str, Any] = {
        "id": config.id,
        "label": config.label,
        "mode": config.mode,
        "date": active_date,
        "total": total,
        "returned": len(rows),
        "limit": limit,
        "columns": df.columns,
        "rows": rows,
    }
    if total > len(rows):
        result["note"] = (
            f"共 {total} 行, 只返回前 {len(rows)} 行; 可用 filter=字段:值1|值2 过滤、"
            "sort=字段:desc 排序后再查。"
        )
    return result


def _get_sync_status(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    import contextlib

    from app.services.pipeline_jobs import job_store

    keys = ("id", "status", "stage", "progress", "error", "started_at", "finished_at", "duration_s")
    out: dict[str, Any] = {"recent_jobs": []}
    active_id = None
    with contextlib.suppress(Exception):
        active_id = job_store.active_id()
    if active_id:
        job = job_store.get(active_id) or {}
        out["active_job"] = {k: _clean_value(job.get(k)) for k in keys if job.get(k) is not None}
    with contextlib.suppress(Exception):
        out["recent_jobs"] = [
            {k: _clean_value(j.get(k)) for k in keys if j.get(k) is not None}
            for j in job_store.list_recent(limit=5)
        ]
    fs = ctx.financial_scheduler
    if fs is not None:
        out["financial_syncing"] = bool(getattr(fs, "is_syncing", False))
        out["financial_last_sync"] = _clean_obj(getattr(fs, "last_sync", None) or {})
    if not active_id and not out.get("financial_syncing"):
        out["note"] = "当前没有正在运行的数据任务。"
    return out


def _summarize_get_sync_status(result):
    active = result.get("active_job")
    if active:
        return f"进行中: {active.get('stage', '-')} {active.get('progress', 0)}%"
    if result.get("financial_syncing"):
        return "财务表同步中"
    return "当前无同步任务"


def _summarize_list_data_capabilities(result):
    caps = result.get("capabilities")
    return f"返回 {len(caps) if isinstance(caps, list) else 0} 项能力"


TOOLS = (
    ToolSpec(
        "get_financials",
        "财务查询",
        "查询本地个股财务报表与核心指标。",
        "我的与个股",
        "guest",
        handler=_get_financials,
        parameters=parameters(
            {
                "symbol": {"type": "string", "description": "证券代码"},
                "table": {
                    "type": "string",
                    "enum": ["metrics", "income", "balance_sheet", "cash_flow", "shares"],
                    "description": "报表类型, 默认 metrics",
                },
                "periods": {"type": "integer", "description": "最近 N 个报告期 (1-8, 默认 4)"},
            },
            ["symbol"],
        ),
        model_description="查询个股财务报表数据(本地已同步的最近几个报告期)。table: metrics(核心指标)/income(利润)/balance_sheet(资产负债)/cash_flow(现金流)/shares(股本)。",
        prompt_guidance="财务五表用 get_financials。",
        summarizer=lambda result: f"返回 {result.get('table', '财务')} 近 {count_rows(result)} 期",
    ),
    ToolSpec(
        "get_watchlist",
        "我的自选",
        "查询当前账号的自选、备注与最新行情。",
        "我的与个股",
        "guest",
        handler=_get_watchlist,
        parameters=parameters({}, []),
        model_description="查询用户的自选股列表(含备注), 并合并最新价与今日涨跌幅, 用于回答「我的自选表现如何」。",
        prompt_guidance="用户自选用 get_watchlist。",
        summarizer=lambda result: f"返回自选 {count_rows(result)} 只",
    ),
    ToolSpec(
        "add_to_watchlist",
        "加入自选股",
        "经确认后把标的加入当前账号的自选列表。",
        "我的与个股",
        "guest",
        handler=_add_to_watchlist,
        parameters=parameters(
            {
                "symbol": {"type": "string", "description": "证券代码, 如 600519.SH"},
                "note": {"type": "string", "description": "备注 (可选, ≤80 字)"},
            },
            ["symbol"],
        ),
        model_description="把一只标的加入用户自选列表(动作工具, 须用户在确认卡上确认后才执行)。",
        prompt_guidance="添加自选用 add_to_watchlist(动作, 须确认)。",
        summarizer=lambda result: result.get("note") or "已加入自选",
        requires_confirmation=True,
        confirm_risk="将修改你的自选股列表",
    ),
    ToolSpec(
        "get_lots",
        "持仓提醒",
        "查询当前账号持仓提醒的数量、成本及目标和止损。",
        "管理员功能",
        "admin",
        handler=_get_lots,
        parameters=parameters({}, []),
        model_description="查询用户的持仓提醒(lots): 持仓数量、成本、目标/止损幅度, 合并最新价与今日涨跌幅。",
        prompt_guidance="用户持仓提醒用 get_lots。",
        summarizer=lambda result: f"返回持仓提醒 {count_rows(result)} 条",
        locked=True,
    ),
    ToolSpec(
        "check_data_coverage",
        "数据完整性",
        "检查本地日线、指标、分钟与财务覆盖及同步状态。",
        "数据与扩展",
        "admin",
        handler=_check_data_coverage,
        parameters=parameters(
            {"symbol": {"type": "string", "description": "可选: 顺带检查单只标的的日线/财务覆盖"}},
            [],
        ),
        model_description="检查本地数据完整性: 日线/指标(enriched)/分钟K的覆盖区间与新旧、财务表覆盖、正在运行的同步任务, 返回问题清单 issues(为空即数据完整)。发现『数据停留在旧交易日』『指标落后日线』『无财务数据』等缺口时, 建议用户补全。",
        prompt_guidance="发现数据停留在旧交易日、指标/财务缺失或用户问「数据是最新的吗」时, 用 check_data_coverage 检查并按 issues 给结论, 不必每次回答前检查。",
        summarizer=_summarize_check_data_coverage,
    ),
    ToolSpec(
        "list_ext_tables",
        "扩展表目录",
        "列出共享扩展数据表的字段、模式与数据日期。",
        "数据与扩展",
        "admin",
        handler=_list_ext_tables,
        parameters=parameters({}, []),
        model_description="列出用户配置的扩展数据表(二开扩展内容): 每张表的模式(快照/时序)、字段、说明与最新数据日期。用户问到扩展表/自定义数据/上传的数据时先调它。",
        prompt_guidance="扩展数据表列表用 list_ext_tables。",
        summarizer=_summarize_list_ext_tables,
    ),
    ToolSpec(
        "query_ext_table",
        "查询扩展表",
        "按日期、过滤与排序读取共享扩展表的数据行。",
        "数据与扩展",
        "admin",
        handler=_query_ext_table,
        parameters=parameters(
            {
                "table": {"type": "string", "description": "扩展表 id"},
                "filter": {"type": "string", "description": "等值过滤: 字段:值1|值2"},
                "sort": {"type": "string", "description": "排序字段, 降序加 :desc"},
                "date": {"type": "string", "description": "时序表单日 YYYY-MM-DD"},
                "start_date": {"type": "string", "description": "时序表起始日期(含)"},
                "end_date": {"type": "string", "description": "时序表结束日期(含)"},
                "limit": {"type": "integer", "description": "返回行数上限 (默认 20, 最大 100)"},
            },
            ["table"],
        ),
        model_description="读取一张扩展数据表的行数据。table 为扩展表 id; filter=字段:值1|值2 等值过滤(值间 OR); sort=字段 或 字段:desc 排序; 时序表支持 start_date/end_date(YYYY-MM-DD)或 date 单日。limit 默认 20, 上限 100。",
        prompt_guidance="扩展表读行用 query_ext_table: filter=字段:值1|值2 过滤, sort=字段:desc 排序, 时序表可给 start_date/end_date。",
        summarizer=lambda result: (
            f"读取扩展表 {result.get('label', '-')} {result.get('returned', 0)}/{result.get('total', 0)} 行"
        ),
    ),
    ToolSpec(
        "get_sync_status",
        "同步任务状态",
        "查询共享数据同步任务进度、近期任务与财务同步状态。",
        "数据与扩展",
        "admin",
        handler=_get_sync_status,
        parameters=parameters({}, []),
        model_description="查询数据同步任务进度: 活跃任务的阶段/百分比/消息、最近 5 个任务、财务同步状态。数据页启动采集后可用它查看状态(建议间隔数秒, 不要高频轮询)。",
        prompt_guidance="已有采集任务进度用 get_sync_status 查看。",
        summarizer=_summarize_get_sync_status,
    ),
    ToolSpec(
        "list_data_capabilities",
        "数据能力目录",
        "查询数据源能力目录及能力说明。",
        "数据与扩展",
        "admin",
        handler=_list_data_capabilities,
        parameters=parameters({}, []),
        model_description="检索可用的数据源能力目录 (日K/除权/实时/分钟/五档/财务/全量分钟等)。返回能力 id、中文名、说明与 TickFlow 档位要求, 用于判断可用数据范围。",
        prompt_guidance="了解可查询的数据类型用 list_data_capabilities。",
        summarizer=_summarize_list_data_capabilities,
    ),
)


def skill_lookup(skills):
    def lookup(args, ctx):
        topic = args.get("topic")
        if topic not in skills:
            raise ValueError("未知规则主题")
        return skills[topic].payload()

    return ToolSpec(
        "get_domain_skill",
        "领域规则",
        "查阅晚报、K线结构和板块复盘规则。",
        "数据与扩展",
        "guest",
        lookup,
        parameters({"topic": {"type": "string", "enum": list(skills)}}, ["topic"]),
        "纯规则问题用 get_domain_skill，按主题读取规则卡。",
        lambda result: result["title"],
    )
