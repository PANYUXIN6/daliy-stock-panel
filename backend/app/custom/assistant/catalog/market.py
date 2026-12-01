from __future__ import annotations

import logging
import math
from datetime import timedelta
from typing import Any

import polars as pl

from app.indicators.pipeline import ENRICHED_COLUMNS
from app.market_time import cn_now, cn_today
from app.services.live_candle import latest_live_candle

from .base import ToolContext, ToolSpec, count_rows, parameters
from .common import (
    ENRICHED_UNITS,
    _asset_quote_frame,
    _clamp,
    _require_repo,
    _rows,
    _validate_symbol,
    quote_display,
)

logger = logging.getLogger(__name__)


def _finite_float(value: Any) -> float | None:
    """转 float; None / 非数字 / nan / inf 返回 None, 避免写入非法 JSON。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _num(v: Any) -> float | None:
    number = _finite_float(v)
    return None if number is None else round(number, 3)


def _intraday_chart_payload(
    ctx: ToolContext,
    symbol: str,
    name: str,
    prev_close: float | None = None,
) -> dict[str, Any] | None:
    """当日分时小图 payload — 本地分钟K收盘序列, 非模型生成(结果可核对)。

    点数封顶 240(一个交易日); 本地无分钟数据时返回 None, 不阻断行情回答。
    """
    if ctx.repo is None:
        return None
    try:
        asset_type = ctx.repo.resolve_asset_type(symbol)
        # 取行情快照所在交易日 (昨收基准线也来自快照行): 周末/节假日/开盘前快照停在
        # 最近交易日, 按服务器本地 date.today() 查分钟分区会永远为空; 无快照日期时按北京日期。
        _, trade_date = ctx.repo.get_enriched_latest_asset(asset_type, refresh=False)
        df = ctx.repo.get_minute(symbol, trade_date or cn_today(), asset_type)
    except Exception:  # noqa: BLE001 — 可选分时图失败不影响工具的其他数据
        logger.debug("assistant minute chart unavailable", exc_info=True)
        return None
    if df is None or df.is_empty() or "close" not in df.columns or "datetime" not in df.columns:
        return None
    points: list[list[Any]] = []
    for row in df.sort("datetime").to_dicts():
        dt = row.get("datetime")
        close = _finite_float(row.get("close"))
        if dt is None or close is None:
            continue
        t = dt.strftime("%H:%M") if hasattr(dt, "strftime") else str(dt)[-8:-3]
        volume = _finite_float(row.get("volume"))
        points.append([t, round(close, 3), 0.0 if volume is None else round(volume, 2)])
    if len(points) < 2:
        return None
    payload: dict[str, Any] = {
        "kind": "intraday",
        "symbol": symbol,
        "name": name,
        "points": points[-240:],
    }
    if prev_close is not None:
        payload["prev_close"] = prev_close
    return payload


def _daily_kline_chart_payload(
    symbol: str, name: str, rows: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """日K 小图 payload — [date, open, high, low, close, volume], 前端渲染蜡烛图。

    点数封顶 120, 避免长区间把 NDJSON 流式事件撑大; 不足 2 根不附图。
    """
    valid = [
        row
        for row in rows
        if row.get("date")
        and all(_finite_float(row.get(key)) is not None for key in ("open", "high", "low", "close"))
    ][-120:]
    if len(valid) < 2:
        return None
    return {
        "kind": "daily_kline",
        "symbol": symbol,
        "name": name,
        "points": [
            [
                str(row["date"]),
                *[_num(row[k]) for k in ("open", "high", "low", "close")],
                _num(row.get("volume")) or 0,
            ]
            for row in valid
        ],
        "bull_bear_line": [_num(row.get("bull_bear_line")) for row in valid],
    }


def _get_stock_quote(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if ctx.quote_service is None:
        raise ValueError("实时行情服务未启用, 无法查询个股快照。")
    raw = args.get("symbols") or []
    if not isinstance(raw, list) or not raw:
        raise ValueError("symbols 不能为空, 请传入证券代码数组 (如 ['600519.SH'])。")
    symbols = list(dict.fromkeys(_validate_symbol(s) for s in raw[:50]))
    sub = _asset_quote_frame(ctx, symbols)
    names = ctx.repo.get_name_map(symbols) if ctx.repo is not None else {}
    rows = quote_display(_rows(sub, 50))
    for row in rows:
        row.setdefault("name", names.get(row.get("symbol"), ""))
    if not rows:
        return {"count": 0, "rows": [], "note": "未匹配到行情, 请确认代码格式 (如 600519.SH)。"}
    result: dict[str, Any] = {
        "count": len(rows),
        "rows": rows,
        "price_basis": "qfq",
        "units": ENRICHED_UNITS,
    }
    # 单只查询时附当日分时小图; 批量查询 N 只附 N 张图会淹没回答, 不附。
    if len(rows) == 1:
        row = rows[0]
        prev_close = row.get("prev_close")
        if (
            prev_close is None
            and row.get("close") is not None
            and row.get("change_pct") is not None
        ):
            # 行情快照无昨收列时按 close/(1+pct) 反推, 供分时图画昨收基准线
            prev_close = round(float(row["close"]) / (1.0 + float(row["change_pct"])), 3)
        chart = _intraday_chart_payload(ctx, symbols[0], str(row.get("name") or ""), prev_close)
        if chart is not None:
            result["charts"] = [chart]
    return result


_DEFAULT_FIELDS = (
    "date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "change_pct",
    "amplitude",
    "turnover_rate",
    "ma5",
    "ma10",
    "ma20",
    "ma60",
    "bull_bear_line",
    "vol_ratio_5d",
)


def daily_rows(ctx, symbol, days, fields):
    repo = _require_repo(ctx)
    end = cn_today()
    asset = repo.resolve_asset_type(symbol)
    start = end - timedelta(days=int(days * 1.9) + 20)
    frame = repo.get_daily_asset(asset, symbol, start, end)
    history = frame.sort("date").tail(days) if not frame.is_empty() else frame
    keep = [col for col in fields if col in history.columns]
    rows = history.select(keep).to_dicts()
    for row in rows:
        row["date"] = str(row["date"])[:10]
    live = latest_live_candle(
        repo, ctx.quote_service, symbol, asset, end, fields=(*fields, "quote_ts")
    )
    status = "closed"
    last = rows[-1]["date"] if rows else ""
    # 同日盘后已落库的正式行情优先。带 quote_ts 的持久化盘中行仍可能有更新快照。
    stored_ts = history["quote_ts"][-1] if rows and "quote_ts" in history.columns else None
    now = cn_now()
    close_ts = now.replace(hour=15, minute=0, second=0, microsecond=0).timestamp() * 1000
    if last == str(end) and stored_ts is not None and stored_ts < close_ts:
        status = "intraday_live"
    if live:
        live_ts = live.get("quote_ts")
        if stored_ts is not None and live_ts is not None:
            newer = live_ts > stored_ts
        else:
            newer = now.hour < 15
        same_day_update = live["date"] == last and newer
        if live["date"] > last or same_day_update:
            if same_day_update:
                rows.pop()
            rows.append({key: live.get(key) for key in fields})
            status = "intraday_live"
        else:
            live = None
    return rows[-days:], status, live if status == "intraday_live" else None


def _get_stock_daily(args, ctx):
    from .common import _clean_obj

    symbol = _validate_symbol(args.get("symbol"))
    fields = args.get("fields", [])
    if not isinstance(fields, list) or any(
        not isinstance(f, str) or f not in ENRICHED_COLUMNS for f in fields
    ):
        raise ValueError("fields 只能包含已注册的日线指标")
    fields = list(dict.fromkeys([*_DEFAULT_FIELDS, *fields]))
    rows, status, _ = daily_rows(ctx, symbol, _clamp(args.get("days"), 10, 500, 60), fields)
    rows = _clean_obj(rows)
    quote_display(rows)
    name = ctx.repo.get_name_map([symbol]).get(symbol, "")
    result = {
        "symbol": symbol,
        "name": name,
        "count": len(rows),
        "rows": rows,
        "latest_bar_status": status if rows else "no_prices",
        "price_basis": "qfq",
        "units": ENRICHED_UNITS,
    }
    chart = _daily_kline_chart_payload(symbol, name, rows)
    if chart:
        result["charts"] = [chart]
    return result


def search_securities(args, ctx):
    from app.services.rps_rotation import _load_concept_map_df
    from app.services.security_search import search_instruments

    query = str(args.get("query") or "").strip()
    types = args.get("asset_types", ["stock", "etf", "index"])
    if (
        not query
        or not isinstance(types, list)
        or any(t not in ("stock", "index", "etf") for t in types)
    ):
        raise ValueError("请提供关键词与有效资产类型")
    limit = _clamp(args.get("limit"), 1, 50, 15)
    rows = search_instruments(ctx.repo, query, limit, list(dict.fromkeys(types)))["results"]
    if "stock" in types:
        tags = {kind: _load_concept_map_df(ctx.repo, kind)[0] for kind in ("industry", "concept")}
        seen = {row["symbol"] for row in rows}
        if len(rows) < limit:
            hits = set()
            for kind, frame in tags.items():
                hits.update(
                    frame.filter(pl.col(kind).str.contains(query, literal=True))[
                        "_sym_up"
                    ].to_list()
                )
            if hits and not (stocks := ctx.repo.get_instruments_asset("stock")).is_empty():
                matched = stocks.filter(
                    pl.col("symbol").is_in(hits) | pl.col("symbol").str.slice(0, 6).is_in(hits)
                )
                for item in (
                    matched.filter(~pl.col("symbol").is_in(seen))
                    .sort("symbol")
                    .head(limit - len(rows))
                    .to_dicts()
                ):
                    rows.append(
                        {
                            "symbol": item["symbol"],
                            "code": item["symbol"][:6],
                            "name": item.get("name"),
                            "asset_type": "stock",
                        }
                    )
        stocks = [row for row in rows if row["asset_type"] == "stock"]
        keys = {key for row in stocks for key in (row["symbol"], row["symbol"][:6])}
        for kind, frame in tags.items():
            labels = {}
            for key, label in (
                frame.filter(pl.col("_sym_up").is_in(keys)).select("_sym_up", kind).iter_rows()
            ):
                labels.setdefault(key, set()).add(label)
            for row in stocks:
                row["code"] = row["code"] or row["symbol"][:6]
                row[kind] = sorted(
                    labels.get(row["symbol"], set()) | labels.get(row["code"], set())
                )
    return {"rows": rows, "count": len(rows)}


def _get_market_overview(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.services.market_overview_builder import build_market_overview

    repo = _require_repo(ctx)
    data = build_market_overview(
        repo, quote_service=ctx.quote_service, depth_service=ctx.depth_service
    )

    for key in ("top_gainers", "top_losers", "turnover_leaders", "active_leaders"):
        quote_display(data.get(key, []))
    quote_display(data.get("indices", []), percent=True)
    total = data.get("amount", {}).get("total")
    if total is not None:
        data["amount"]["total_yi"] = round(total / 1e8, 4)
    return {
        **data,
        "units": {
            **ENRICHED_UNITS,
            "indices.change_pct": "percent",
            "breadth.up_pct/down_pct": "percent",
            "breadth.avg_pct/median_pct": "ratio",
            "trend.above_ma*_pct": "percent",
            "limit.seal_rate": "percent",
        },
        "price_basis": {"stock": "qfq", "indices": "raw"},
    }


def _summarize_get_market_overview(result):
    breadth = result.get("breadth") or {}
    limit = (result.get("limit") or {}).get("limit_up", "-")
    return f"总览: 涨 {breadth.get('up', '-')} / 跌 {breadth.get('down', '-')} · 涨停 {limit}"


def _get_indices(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if ctx.quote_service is None:
        raise ValueError("实时行情服务未启用, 无法查询指数。")
    df = ctx.quote_service.get_index_quotes()
    rows = _rows(df, 60)
    if not rows:
        return {"count": 0, "rows": [], "note": "指数实时缓存为空。"}
    return {
        "count": len(rows),
        "rows": quote_display(rows, percent=True),
        "price_basis": "raw",
        "units": {"change_pct/amplitude": "percent", "amount": "CNY", "amount_yi": "100M CNY"},
    }


def _get_regime(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.services.regime_builder import STATE_LABELS, load_regime_history

    if ctx.data_dir is None:
        raise ValueError("数据目录未就绪。")
    days = _clamp(args.get("days"), 1, 120, 30)
    df = load_regime_history(ctx.data_dir)
    if df is None or df.is_empty():
        return {"count": 0, "rows": [], "note": "本地暂无市场环境(regime)数据。"}
    keep = [
        c
        for c in (
            "date",
            "state",
            "score",
            "phase",
            "max_consecutive",
            "first_board",
            "ge2_count",
            "promo_rate",
            "seal_rate",
        )
        if c in df.columns
    ]
    sub = df.select(keep).sort("date", descending=True).head(days)
    rows = _rows(sub, days)
    for row in rows:
        state = row.get("state")
        if state:
            row["state_label"] = STATE_LABELS.get(str(state), str(state))
    return {"count": len(rows), "rows": rows, "units": {"promo_rate/seal_rate": "ratio"}}


def _summarize_get_regime(result):
    rows = result.get("rows") or []
    latest = rows[0].get("state_label") if rows else "-"
    return f"返回 {count_rows(result)} 日 regime, 最新 {latest}"


def _get_abnormal(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.services.abnormal_moves import build_intraday, build_overview

    repo = _require_repo(ctx)
    kind = str(args.get("kind") or "intraday")
    if kind not in {"intraday", "overview"}:
        raise ValueError("kind 必须是 intraday 或 overview。")
    limit = _clamp(args.get("limit"), 10, 200, 50)
    if kind == "intraday":
        data = build_intraday(repo, limit=limit)
        rows = data.get("rows") or []
        return {
            "kind": kind,
            "cache_date": data.get("cache_date"),
            "counts": data.get("counts"),
            "rows": quote_display(rows[:limit]),
            "price_basis": "qfq",
            "units": ENRICHED_UNITS,
        }
    data = build_overview(repo, ctx.quote_service, limit=limit)
    rows = data.get("rows") or []
    return {"kind": kind, "rows": rows[:limit], "price_basis": "qfq", "units": {"rt_pct": "ratio"}}


TOOLS = (
    ToolSpec(
        "get_stock_quote",
        "实时行情",
        "查询标的最新价、涨跌幅及成交等行情快照。",
        "行情与市场",
        "guest",
        handler=_get_stock_quote,
        parameters=parameters(
            {
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "证券代码数组, 如 ['600519.SH', '300750.SZ']",
                }
            },
            ["symbols"],
        ),
        model_description="查询一只或多只股票(≤50)的实时行情快照: 最新价、涨跌幅、成交额、换手率、振幅等。",
        prompt_guidance="个股实时快照用 get_stock_quote, 会自动附当日分时图。",
        summarizer=lambda result: f"查询 {count_rows(result)} 只个股实时行情",
    ),
    ToolSpec(
        "get_stock_daily",
        "日线行情",
        "查询个股最近交易日的日线、成交与均线数据。",
        "行情与市场",
        "guest",
        handler=_get_stock_daily,
        parameters=parameters(
            {
                "fields": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(ENRICHED_COLUMNS)},
                },
                "symbol": {"type": "string", "description": "证券代码, 如 600519.SH"},
                "days": {"type": "integer", "description": "返回最近 N 个交易日 (10-500, 默认 60)"},
            },
            ["symbol"],
        ),
        model_description="查询个股日线行情(近 N 个交易日, ≤500): OHLCV、涨跌幅、换手率与常用均线。",
        prompt_guidance="历史行情用 get_stock_daily, 会自动附日K图。",
        summarizer=lambda result: f"返回 {count_rows(result)} 个交易日日线",
    ),
    ToolSpec(
        "get_market_overview",
        "市场总览",
        "查询指数、市场宽度、成交、涨停梯队与情绪概览。",
        "行情与市场",
        "guest",
        handler=_get_market_overview,
        parameters=parameters({}, []),
        model_description="市场总览(看板首页口径): 指数、涨跌家数、成交额、涨停/连板梯队、涨跌幅分布、均线趋势占比、情绪雷达与领涨领跌/活跃榜。无参数。",
        prompt_guidance="大盘概况用 get_market_overview。",
        summarizer=_summarize_get_market_overview,
    ),
    ToolSpec(
        "get_indices",
        "指数行情",
        "查询核心指数的实时点位与涨跌幅。",
        "行情与市场",
        "guest",
        handler=_get_indices,
        parameters=parameters({}, []),
        model_description="查询指数实时行情表(上证/深证/创业板/科创50 等), 返回点位与涨跌幅。",
        prompt_guidance="指数行情用 get_indices。",
        summarizer=lambda result: f"返回 {count_rows(result)} 条指数行情",
    ),
    ToolSpec(
        "get_regime",
        "市场环境",
        "查询市场强弱、情绪分及周期状态的近期变化。",
        "行情与市场",
        "guest",
        handler=_get_regime,
        parameters=parameters(
            {"days": {"type": "integer", "description": "最近 N 个交易日 (1-120, 默认 30)"}}, []
        ),
        model_description="市场环境(regime)时序: 最近 N 日的强弱状态、情绪分、连板高度、晋级率/封板率与情绪周期阶段。",
        prompt_guidance="市场情绪与状态用 get_regime。",
        summarizer=_summarize_get_regime,
    ),
    ToolSpec(
        "get_abnormal",
        "异动监控",
        "查询盘中异动与交易所异动规则偏离情况。",
        "行情与市场",
        "guest",
        handler=_get_abnormal,
        parameters=parameters(
            {
                "kind": {
                    "type": "string",
                    "enum": ["intraday", "overview"],
                    "description": "默认 intraday",
                },
                "limit": {"type": "integer", "description": "返回行数上限 (10-200, 默认 50)"},
            },
            [],
        ),
        model_description="异动监控: intraday=盘中异动(涨停/炸板/跌停/新高新低/放量), overview=交易所异动规则偏离总览。",
        prompt_guidance="市场异动用 get_abnormal。",
        summarizer=lambda result: f"返回异动 {count_rows(result)} 行",
    ),
)

TOOLS += (
    ToolSpec(
        "search_securities",
        "证券寻址",
        "按名称、代码、拼音或分类标签查找标的。",
        "行情与市场",
        "guest",
        search_securities,
        parameters(
            {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
                "asset_types": {"type": "array", "items": {"enum": ["stock", "etf", "index"]}},
            },
            ["query"],
        ),
        "标的名称、代码或概念不明确时用 search_securities。",
        lambda r: f"匹配 {len(r['rows'])} 只标的",
    ),
)
