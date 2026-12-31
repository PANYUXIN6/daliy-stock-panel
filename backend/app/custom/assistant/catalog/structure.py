from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import polars as pl

from app.market_time import cn_today

from .base import SkillSpec, ToolContext, ToolSpec, parameters
from .common import (
    ENRICHED_UNITS,
    _clean_obj,
    _clean_value,
    _require_repo,
    _rows,
    _validate_symbol,
    quote_display,
)
from .market import _DEFAULT_FIELDS, _daily_kline_chart_payload, daily_rows

logger = logging.getLogger(__name__)


def _get_stock_analysis(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.indicators.levels import compute_levels, summarize_levels

    repo = _require_repo(ctx)
    symbol = _validate_symbol(args.get("symbol"))
    end = cn_today()
    df = repo.get_daily_asset(
        repo.resolve_asset_type(symbol), symbol, end - timedelta(days=500), end
    )
    if df is None or df.is_empty():
        return {"symbol": symbol, "note": "本地没有该标的的日线数据, 无法分析。"}
    recent = df.tail(120)
    close = float(recent["close"][-1]) if recent.height else None
    levels = compute_levels(recent)
    keep = [
        c
        for c in (
            "date",
            "close",
            "change_pct",
            "amount",
            "turnover_rate",
            "amplitude",
            "ma5",
            "ma10",
            "ma20",
            "ma60",
            "high_60d",
            "low_60d",
        )
        if c in recent.columns
    ]
    latest_rows = quote_display(_rows(recent.select(keep).tail(1), 1))
    names = repo.get_name_map([symbol])
    return {
        "symbol": symbol,
        "name": names.get(symbol, ""),
        "close": _clean_value(close),
        "summary": summarize_levels(levels, close),
        "latest": latest_rows[0] if latest_rows else {},
        "levels": _clean_obj(levels),
        "price_basis": "qfq",
        "units": ENRICHED_UNITS,
    }


TOOLS = (
    ToolSpec(
        "get_stock_analysis",
        "个股技术分析",
        "依据本地日线计算支撑、压力等关键价位与摘要。",
        "我的与个股",
        "guest",
        handler=_get_stock_analysis,
        parameters=parameters(
            {"symbol": {"type": "string", "description": "证券代码"}}, ["symbol"]
        ),
        model_description="个股分析: 基于 120 日日线计算 11 类关键价位(支撑/压力/枢轴/布林等)与文字摘要, 附最新行情快照。",
        prompt_guidance="关键价位用 get_stock_analysis。",
        summarizer=lambda result: "完成个股关键价位分析",
    ),
)

SKILLS = (
    SkillSpec(
        "kline_structure",
        "K线结构与回踩",
        "区分盘中几何关系与已确认的结构信号。",
        "日线OHLC与均线均按前复权价比较。多空线是典型价（最高、最低、收盘的均值）的10期EMA。"
        "偏离率为价格除以相应均线减一；最低价刺穿后收盘守住，只描述当日价格位置。连涨连跌按相邻有效交易记录判断，盘中行随快照变化。"
        "箱体用已完成日、周、月K线确认，触点必须在当时可确认；触边容差与ATR共同约束。活跃度按最近试探和突破情况更新，短长新鲜度窗口日线20/60、周线12/26、月线8/18根。"
        "日线主图展示至少15根的箱体，当前完成收盘落在多个可展示的开放活跃段时取较窄者。未回补缺口按后续最高或最低价逐步缩小剩余价格带，盘中使用同日实时极值。"
        "业绩断层须按当时可用的利润表版本、交易日历和向上跳空共同核验。9与42是标记编号。9核对跳空后两根的支撑确认与其后125根内的回踩，42核对四根守住事件中点后十根内的回踩。两类均需PSY≤50、收在多空线上方、线或MA20上行且收阳。"
        "缺少财务源或版本时，财报结论待核验，其余价量结构仍可独立读取。",
    ),
)


def _lines(rows, window):
    lines = ["bull_bear_line", "ma5", "ma10", "ma20", "ma60"]
    if not rows:
        return {}
    df = pl.DataFrame(rows, infer_schema_length=None)
    for col in [*lines, "low", "high", "close", "vol_ratio_5d"]:
        if col not in df.columns:
            df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias(col))
    df = df.with_columns(
        [
            (pl.col(price) / pl.when(pl.col(line) > 0).then(pl.col(line)) - 1).alias(
                f"{price}_vs_{line}"
            )
            for line in lines
            for price in ("low", "high", "close")
        ],
    ).with_columns(pl.col("bull_bear_line").diff().alias("slope"))
    last = df.tail(1).to_dicts()[0]
    slope = last["slope"]
    streak = 0
    for value in reversed(df["slope"].to_list()):
        if slope is None or value is None or slope * value <= 0:
            break
        streak += 1
    held = (
        df.tail(window)
        .filter(pl.col("close_vs_bull_bear_line") >= 0)
        .select("date", "low_vs_bull_bear_line", "close_vs_bull_bear_line", "vol_ratio_5d")
    )
    closest = (
        held.drop_nulls("low_vs_bull_bear_line").sort(pl.col("low_vs_bull_bear_line").abs()).head(1)
    )
    return {
        "latest": {col: last[col] for col in ["date", "low", "high", "close", *lines]},
        "deviations": {k: v for k, v in last.items() if "_vs_" in k},
        "slope": slope,
        "streak": streak,
        "streak_window_bars": df.height,
        "closest": closest.to_dicts(),
        "pierced_and_held": held.filter(pl.col("low_vs_bull_bear_line") <= 0).to_dicts(),
    }


def inspect_stock_structure(args, ctx):
    from app.services import box_oscillation, earnings_breakout, price_gaps

    from .common import _clamp
    from .workspace_data import fetch_financial

    symbol = _validate_symbol(args.get("symbol"))
    window = _clamp(args.get("window"), 10, 120, 20)
    period = args.get("box_timeframe", "daily")
    sections = args.get("sections", ["lines", "boxes", "gaps", "earnings"])
    if (
        period not in ("daily", "weekly", "monthly")
        or not isinstance(sections, list)
        or set(sections) - {"lines", "boxes", "gaps", "earnings"}
    ):
        raise ValueError("无效的结构分项或箱体周期")
    end = cn_today()
    start = end - timedelta(days=window * 2 + 20)
    rows, status, live = daily_rows(ctx, symbol, max(window, 120), _DEFAULT_FIELDS)
    result = {
        "symbol": symbol,
        "bar_status": status if rows else "no_prices",
        "price_basis": "qfq",
        "units": {
            "deviations": "ratio",
            "slope": "price_per_bar",
            "net_income_yoy": "percent",
            "close_vs_lower/upper": "ratio",
        },
    }
    chart = _daily_kline_chart_payload(
        symbol, ctx.repo.get_name_map([symbol]).get(symbol, ""), rows[-window:]
    )
    if "lines" in sections:
        result["lines"] = _lines(rows, window)
    if "boxes" in sections:
        boxes = box_oscillation.get_box_oscillation(
            ctx.repo, symbol, start, end, period, include_rows=False
        )
        confirmed = sorted(
            (b for b in boxes["boxes"] if b.get("confirmed_date")),
            key=lambda b: b["confirmed_date"],
            reverse=True,
        )
        active_ids = boxes["active_box_ids"]
        active = next(b for b in confirmed if b["id"] == active_ids[0]) if active_ids else None
        result["boxes"] = {k: v for k, v in boxes.items() if k not in ("rows", "boxes", "active_box_ids")}

        def box_view(box):
            if not box:
                return None
            close = rows[-1]["close"] if rows else None
            return {
                **{
                    k: v
                    for k, v in box.items()
                    if k
                    in (
                        "id",
                        "duration_bars",
                        "lower",
                        "upper",
                        "start_date",
                        "end_date",
                        "confirmed_date",
                        "thresholds",
                        "lower_zone",
                        "upper_zone",
                        "activity",
                        "status",
                        "breakout",
                    )
                },
                "close_vs_lower": close / box["lower"] - 1 if close and box["lower"] else None,
                "close_vs_upper": close / box["upper"] - 1 if close and box["upper"] else None,
            }

        result["boxes"].update(
            active=box_view(active), recent=[box_view(b) for b in confirmed[:5] if b is not active]
        )
        if chart and active:
            chart["active_box"] = {
                "lower": active["lower"],
                "upper": active["upper"],
                "start_date": active["active_segments"][-1]["start_date"],
            }
    if "gaps" in sections:
        result["gaps"] = price_gaps.get_price_gaps(ctx.repo, symbol, end, live_row=live)
    if "earnings" in sections:
        if ctx.repo.resolve_asset_type(symbol) == "stock":
            evidence = earnings_breakout.get_earnings_breakout(
                ctx.repo, symbol, start, end, live_row=live, include_latest=True
            )
            if evidence["status"] == "no_versions":
                note = fetch_financial(ctx, symbol, "income", "inspect_stock_structure")
                result.update(note)
                if not note:
                    evidence = earnings_breakout.get_earnings_breakout(
                        ctx.repo, symbol, start, end, live_row=live, include_latest=True
                    )
            result["earnings"] = evidence
        else:
            result["earnings"] = {"status": "unsupported"}
    if chart:
        result["charts"] = [chart]
    return _clean_obj(result)


TOOLS += (
    ToolSpec(
        "inspect_stock_structure",
        "个股K线结构",
        "核对多空线、箱体、缺口与业绩断层。",
        "我的与个股",
        "guest",
        inspect_stock_structure,
        parameters(
            {
                "symbol": {"type": "string"},
                "window": {"type": "integer", "minimum": 10, "maximum": 120},
                "box_timeframe": {"enum": ["daily", "weekly", "monthly"]},
                "sections": {
                    "type": "array",
                    "items": {"enum": ["lines", "boxes", "gaps", "earnings"]},
                },
            },
            ["symbol"],
        ),
        "查询回踩多空线、箱体、未补缺口和断层用 inspect_stock_structure。",
        lambda r: f"{r['symbol']} · K线结构",
        skill_id="kline_structure",
    ),
)
