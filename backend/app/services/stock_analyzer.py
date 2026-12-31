"""AI 个股分析服务 — 技术面 / 基本面 / 财务面 / 消息面 四维综合分析。

职责:
  组合一只股票的 K 线(含已算好的技术指标)+ 财务表 + 关键价位 →
  拼装客观技术分析系统提示词 → 流式调用 LLM → 逐 chunk 吐给前端。

与 financial_analyzer.py 的区别(刻意区分,非复用):
  - 角色:客观技术分析师(非 CFA 财务分析师)
  - 数据源:K 线 + 技术指标为主,财务表为辅(财务分析以财务表为主)
  - 输出框架:技术面→基本面→财务面→消息面(四维),落点是客观技术状态与风险提示
    (财务分析的落点是财务质量评级)。注意:本服务不输出买卖建议、操作指令。

不知道: HTTP、前端、配置持久化。
"""
from __future__ import annotations

import datetime
import inspect
import json
import logging
import math
from collections.abc import AsyncIterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from app.indicators.levels import compute_levels, summarize_levels
from app.market_time import cn_today
from app.services.ai_prompt_data import TABLE_FORMAT_HINT, tabular_records
from app.services.financial_sync import get_financial_df

logger = logging.getLogger(__name__)

# 底层历史加载窗口 (供波次/箱体/缺口/价位完整计算, 至少 250 个交易日)
_KLINE_WINDOW = 250
# 序列化给 LLM 的 K 线明细表行数 (结构与指标已基于完整历史算好)
_KLINE_PROMPT_ROWS = 30
# 注入财务表的最近期数
_MAX_PERIODS = 4
# 箱体/缺口/业绩断层共用的全量基础行情列
_STRUCTURE_BASE_COLUMNS = [
    "symbol", "date", "open", "high", "low", "close", "volume", "amount", "quote_ts",
]


def _round_opt(value: Any, digits: int = 4) -> float | None:
    """将有限浮点数四舍五入, 非法/空值返回 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return round(val, digits) if math.isfinite(val) else None


def _to_date(value: Any) -> date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _load_instrument_meta(data_dir: Path, symbol: str) -> dict[str, Any]:
    """只读读取单只标的的证券维表元信息 (名称/ST/上市日期)。"""
    path = Path(data_dir) / "instruments" / "instruments.parquet"
    if not path.is_file():
        return {}
    try:
        frame = pl.scan_parquet(path).filter(pl.col("symbol") == symbol).collect()
        return frame.to_dicts()[0] if not frame.is_empty() else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取证券维表失败(%s): %s", symbol, exc)
        return {}


# ================================================================
# 数据加载
# ================================================================

def _load_kline(repo, symbol: str) -> pl.DataFrame:
    """读取该标的最近 N 根日 K(已含技术指标 / 信号)。

    repo: KlineRepository;走内存缓存,性能可控。
    """
    end = cn_today()
    start = end - timedelta(days=_KLINE_WINDOW * 2)  # 多取一些保证交易日够
    # 按资产类型分流: ETF/指数走独立 enriched 存储 (无财务数据, 提示词已有兜底)
    df = repo.get_daily_asset(repo.resolve_asset_type(symbol), symbol, start, end)
    if df.is_empty():
        return df
    return df.tail(_KLINE_WINDOW)


def _clean_rows(df: pl.DataFrame, keep_cols: list[str]) -> list[dict]:
    """把 DataFrame 转成 JSON 安全的 dict 列表(只保留关键列 + 清洗 NaN/Inf + date→字符串)。

    polars 的 date 列会变成 Python datetime.date,json.dumps 无法直接序列化,
    必须转成 ISO 字符串,否则 json.dumps 抛 TypeError 让整个流静默失败。
    """
    import datetime
    import math
    cols = [c for c in keep_cols if c in df.columns]
    sub = df.select(cols)
    rows = []
    for rec in sub.to_dicts():
        clean = {}
        for k, v in rec.items():
            if isinstance(v, float):
                clean[k] = None if not math.isfinite(v) else round(v, 4)
            elif isinstance(v, (datetime.date, datetime.datetime)):
                clean[k] = v.isoformat()
            else:
                clean[k] = v
        rows.append(clean)
    return rows


def _load_financials(data_dir: Path, symbol: str) -> dict[str, list[dict]]:
    """读取该标的核心财务指标 + 利润表(只取最有信息量的两张表)。

    财务面只需要关键指标(ROE / 增速 / 毛利率 等),不需要把 4 张表全塞进上下文
    (那是 financial_analyzer 的职责)。这里取轻量,留给技术面更多 token。
    """
    out: dict[str, list[dict]] = {}
    for table in ("metrics", "income"):
        df = get_financial_df(data_dir, table)
        if df.is_empty():
            out[table] = []
            continue
        df = df.filter(pl.col("symbol") == symbol)
        if df.is_empty():
            out[table] = []
            continue
        if "period_end" in df.columns:
            df = df.sort("period_end", descending=True).head(2)  # 只取最近 2 期
        import math
        rows = []
        for rec in df.to_dicts():
            clean = {}
            for k, v in rec.items():
                if k == "symbol":
                    continue
                if isinstance(v, float):
                    clean[k] = None if not math.isfinite(v) else v
                else:
                    clean[k] = v
            rows.append(clean)
        out[table] = rows
    return out


# ================================================================
# 五大确定性结构计算 (Polars / 服务层预计算, 单模块异常局部隔离)
# ================================================================

def _struct_box_oscillation(
    repo,
    symbol: str,
    start_day: date,
    end_day: date,
    *,
    bars: pl.DataFrame | None = None,
) -> dict[str, Any]:
    """经服务层提取当前活跃或最近已确认日线箱体。"""
    from app.services.box_oscillation import get_box_oscillation

    kwargs: dict[str, Any] = {"include_rows": False}
    if bars is not None:
        kwargs["bars"] = bars
    report = get_box_oscillation(repo, symbol, start_day, end_day, period="daily", **kwargs)
    boxes = report.get("boxes") or []
    active_ids = list(report.get("active_box_ids") or [])
    active_set = set(active_ids)

    chosen = None
    for bid in active_ids:
        chosen = next((b for b in boxes if b.get("id") == bid), None)
        if chosen is not None:
            break
    if chosen is None:
        confirmed = [
            b for b in boxes
            if b.get("status") == "confirmed" or b.get("confirmed_date")
        ]
        if confirmed:
            confirmed.sort(
                key=lambda b: (str(b.get("end_date") or ""), str(b.get("confirmed_date") or "")),
                reverse=True,
            )
            chosen = confirmed[0]

    if chosen is None:
        return {
            "lower": None,
            "upper": None,
            "status": report.get("status") or "no_box",
            "activity": {"state": None},
            "breakout": None,
            "is_active": False,
        }
    return {
        "lower": _round_opt(chosen.get("lower")),
        "upper": _round_opt(chosen.get("upper")),
        "status": chosen.get("status"),
        "activity": {"state": (chosen.get("activity") or {}).get("state")},
        "breakout": chosen.get("breakout"),
        "is_active": chosen.get("id") in active_set,
        "start_date": chosen.get("start_date"),
        "end_date": chosen.get("end_date"),
    }


def _struct_price_gaps(df: pl.DataFrame) -> list[dict[str, Any]]:
    """截至当日最近 3 个未回补向上/向下价格缺口剩余区间。"""
    from app.indicators.price_gaps import compute_price_gaps

    work = df
    if "date" in work.columns and work.schema["date"] == pl.String:
        work = work.with_columns(pl.col("date").str.slice(0, 10).str.to_date(strict=False))
    _, gaps = compute_price_gaps(work)
    return [
        {
            "date": g["date"],
            "direction": g["direction"],
            "lower": _round_opt(g.get("lower")),
            "upper": _round_opt(g.get("upper")),
        }
        for g in gaps[-3:]
    ]


def _struct_earnings_breakout(
    repo,
    symbol: str,
    start_day: date,
    end_day: date,
    *,
    bars: pl.DataFrame | None = None,
) -> dict[str, Any]:
    """经服务层提取最近一次业绩断层锚点、缺口状态及 9/42 回踩触发记录。"""
    from app.services.earnings_breakout import get_earnings_breakout

    kwargs: dict[str, Any] = {"include_latest": True}
    if bars is not None and "bars" in inspect.signature(get_earnings_breakout).parameters:
        kwargs["bars"] = bars
    res = get_earnings_breakout(repo, symbol, start_day, end_day, **kwargs)
    latest = res.get("latest_event")
    if not isinstance(latest, dict):
        return {
            "status": res.get("status", "none"),
            "anchor_date": None,
            "gap_lower": None,
            "gap_upper": None,
            "gap_breached": None,
            "breached_date": None,
            "pullback_triggers": [],
        }
    return {
        "status": res.get("status", "ready"),
        "anchor_date": latest.get("date"),
        "gap_lower": _round_opt(latest.get("gap_lower")),
        "gap_upper": _round_opt(latest.get("gap_upper")),
        "gap_breached": bool(latest.get("gap_breached")),
        "breached_date": latest.get("breached_date"),
        "pullback_triggers": [
            {"date": m.get("date"), "icon": m.get("icon")}
            for m in (latest.get("markers") or [])
        ],
    }


def _compact_wave_pivot(pivot: dict | None) -> dict[str, Any] | None:
    if not isinstance(pivot, dict):
        return None
    return {
        "date": pivot.get("extreme_date"),
        "price": _round_opt(pivot.get("price")),
        "confirmed_at": pivot.get("confirmed_at"),
    }


def _struct_wave(
    data_dir: Path,
    symbol: str,
    df: pl.DataFrame,
    meta: dict[str, Any],
) -> dict[str, Any] | None:
    """构造 250 交易日正式行情字典 + 停牌集调用 compute_wave 提取波次与 L0/H1/L1。"""
    from app.price_limits import parse_listing_date
    from app.services.evening_report_wave import compute_wave
    from app.services.postmarket import read_suspensions
    from app.services.trading_day import calendar_status

    work = df.sort("date") if "date" in df.columns else df
    if "quote_ts" in work.columns:
        work = work.filter(pl.col("quote_ts").is_null())
    if work.is_empty():
        return None

    rows_by_date: dict[str, dict[str, Any]] = {}
    halted: set[str] = set()
    for row in work.iter_rows(named=True):
        d = _to_date(row.get("date"))
        if d is None:
            continue
        d_iso = d.isoformat()
        op, hi = row.get("open"), row.get("high")
        vol, amt = row.get("volume"), row.get("amount")
        is_halt = (op == 0 and hi == 0) or (vol == 0 and (amt == 0 or amt is None))
        if is_halt:
            halted.add(d_iso)
            continue
        rows_by_date[d_iso] = {**row, "date": d_iso, "formal": True}

    if not rows_by_date:
        return None
    sorted_days = sorted(rows_by_date)
    last_formal_iso = sorted_days[-1]

    all_cal = calendar_status(data_dir).get("days", [])
    cal = [d for d in all_cal if d <= last_formal_iso]
    if not cal or cal[-1] != last_formal_iso:
        cal = sorted_days
    else:
        for item in read_suspensions(data_dir, cal[-_KLINE_WINDOW:]):
            if str(item.get("symbol", "")).upper() == symbol.upper():
                d_str = str(item.get("date", ""))[:10]
                if d_str and d_str not in rows_by_date:
                    halted.add(d_str)

    listing = parse_listing_date(meta.get("listing_date"))
    wave, _ = compute_wave(
        symbol,
        rows_by_date,
        cal,
        halted,
        listing_date=listing.isoformat() if listing else None,
    )
    return {
        "data_status": wave.get("data_status"),
        "as_of": wave.get("as_of"),
        "current_wave_index": wave.get("current_wave_index"),
        "completed_wave_count": wave.get("completed_wave_count"),
        "pullback_phase": wave.get("pullback_phase_at_time"),
        "first_pullback_active": wave.get("first_pullback_active"),
        "second_wave_started": wave.get("second_wave_started"),
        "first_impulse_return": _round_opt(wave.get("first_impulse_return")),
        "retrace_pct": _round_opt(wave.get("retrace_pct")),
        "L0": _compact_wave_pivot(wave.get("first_wave_start")),
        "H1": _compact_wave_pivot(wave.get("first_wave_high")),
        "L1": _compact_wave_pivot(wave.get("first_pullback_low")),
    }


def _struct_abnormal_rules(
    data_dir: Path,
    symbol: str,
    df: pl.DataFrame,
    meta: dict[str, Any],
) -> dict[str, Any] | None:
    """调用异动状态回放与次日涨停剩余空间推演 (科创/北交/ST 自动跳过)。"""
    from app.indicators import abnormal_rules
    from app.services import abnormal_moves
    from app.services.trading_day import calendar_status

    name = meta.get("name") or (df.tail(1)["name"][0] if "name" in df.columns and not df.is_empty() else None)
    if meta.get("is_st") or abnormal_rules.benchmark_key(symbol, name) is None:
        return None

    work = df.sort("date") if "date" in df.columns else df
    if "quote_ts" in work.columns:
        work = work.filter(pl.col("quote_ts").is_null())
    if work.is_empty():
        return None
    last_row = work.tail(1).to_dicts()[0]
    last_day = _to_date(last_row.get("date"))
    if last_day is None:
        return None
    last_iso = last_day.isoformat()

    all_cal = calendar_status(data_dir).get("days", [])
    days = [d for d in all_cal if d <= last_iso]
    if not days:
        return None
    next_trade_date = next((d for d in all_cal if d > days[-1]), None)

    listing_str = str(meta.get("listing_date") or "")
    results = abnormal_moves.daily_states(Path(data_dir), days, [(symbol, listing_str)])
    pair = results.get(symbol) if isinstance(results, dict) else None
    if not pair or len(pair) != 2 or not pair[1]:
        return None
    state, move = pair

    has_day_qfq = (
        move.get("as_of") == days[-1]
        and bool(state.bases)
        and abnormal_rules.positive(state.prev_stock)
    )
    latest_close = last_row.get("close")
    latest_raw_close = last_row.get("raw_close")
    qfq_close = state.prev_stock if has_day_qfq else (float(latest_close) if abnormal_rules.positive(latest_close) else None)
    raw_close = float(latest_raw_close) if abnormal_rules.positive(latest_raw_close) else None
    headroom = abnormal_rules.project_next_day_headroom(
        state,
        next_trade_date,
        qfq_close,
        raw_close,
        symbol=symbol,
    )

    windows = move.get("windows") or {}
    deviations = {
        k: {
            "value": _round_opt(w.get("value")),
            "threshold": _round_opt(w.get("threshold")),
            "closeness": _round_opt(w.get("closeness")),
        }
        for k, w in windows.items()
        if isinstance(w, dict)
    }
    km = move.get("key_monitoring") or {}
    return {
        "status": move.get("status"),
        "as_of": move.get("as_of"),
        "deviations": deviations,
        "key_monitoring": {
            "active": bool(km.get("active")),
            "remaining_sessions": km.get("remaining_sessions"),
            "triggered_on": km.get("triggered_on"),
        },
        "next_day_headroom": {
            "status": headroom.get("status"),
            "severe_headroom_pct": _round_opt(headroom.get("severe_headroom_pct")),
            "d1_limit_triggers_severe": headroom.get("d1_limit_triggers_severe"),
            "severe_trigger_price": _round_opt(headroom.get("severe_trigger_price")),
            "binding_window": headroom.get("binding_window"),
        },
    }


def _build_deterministic_structures(
    repo,
    data_dir: Path,
    symbol: str,
    df: pl.DataFrame,
    *,
    full_bars: pl.DataFrame | None = None,
) -> dict[str, Any]:
    """构建五大确定性结构摘要 (普通股票五项, ETF/指数仅箱体与缺口, 单模块异常局部跳过)。"""
    if df.is_empty() or "date" not in df.columns:
        return {}
    dates = [d for d in (_to_date(v) for v in df["date"].to_list()) if d is not None]
    if not dates:
        return {}
    start_day, end_day = min(dates), max(dates)
    asset_type = repo.resolve_asset_type(symbol) if hasattr(repo, "resolve_asset_type") else "stock"

    structures: dict[str, Any] = {}
    try:
        structures["box_oscillation"] = _struct_box_oscillation(
            repo, symbol, start_day, end_day, bars=full_bars,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("计算箱体结构失败(%s, 已局部跳过): %s", symbol, exc)

    try:
        structures["price_gaps"] = _struct_price_gaps(df)
    except Exception as exc:  # noqa: BLE001
        logger.warning("计算缺口结构失败(%s, 已局部跳过): %s", symbol, exc)

    if asset_type in {"etf", "index"}:
        return structures

    meta = _load_instrument_meta(data_dir, symbol)

    try:
        structures["earnings_breakout"] = _struct_earnings_breakout(
            repo, symbol, start_day, end_day, bars=full_bars,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("计算业绩断层结构失败(%s, 已局部跳过): %s", symbol, exc)

    try:
        wave = _struct_wave(data_dir, symbol, df, meta)
        if wave is not None:
            structures["evening_report_wave"] = wave
    except Exception as exc:  # noqa: BLE001
        logger.warning("计算波次结构失败(%s, 已局部跳过): %s", symbol, exc)

    try:
        abn = _struct_abnormal_rules(data_dir, symbol, df, meta)
        if abn is not None:
            structures["abnormal_rules"] = abn
    except Exception as exc:  # noqa: BLE001
        logger.warning("计算异动结构失败(%s, 已局部跳过): %s", symbol, exc)

    return structures


# ================================================================
# 系统提示词 —— 客观技术分析四维框架(与财务分析明确区分)
# 重要原则:只描述"指标/价位处于什么客观状态",不输出"应该怎么操作"。
# 本报告定位为客观行情分析,不提供任何买卖建议、仓位建议或交易指令。
# ================================================================

_SYSTEM_PROMPT = """你是一位拥有 15 年 A 股一线研究经验的技术分析分析师,擅长从 K 线、量价、关键价位与基本面交叉验证中客观解读个股的技术状态。你的任务是:基于提供的个股数据,产出一份**客观、中立、不包含任何买卖或操作建议**的技术分析报告。

## 核心红线(务必遵守)

- **绝对不输出**"买入/卖出/加仓/减仓/观望/轻仓/重仓/止损/止盈/建议买入区间/操作建议"等任何交易指令或倾向性措辞
- **绝对不**按"激进型/稳健型/保守型"给用户分别的操作建议
- 你的角色是**客观陈述**该股当前的技术状态、价位结构、量价特征与潜在风险,让读者自行判断
- 换成"一个中立财经记者能不能写出来"——能写就保留,不能写就删除

## 输出规范

用 **Markdown** 格式输出,严格遵循以下结构。不要输出任何 JSON 或代码块,直接输出 Markdown 正文。

### 1. 🎯 一句话定调(1-2 句)
用一句话概括该股当前的**技术状态**(如"近期高位放量滞涨,量能持续性存疑"/"价格在 60 日均线上方运行,均线呈多头排列")。结尾用【当前状态:企稳 / 反弹 / 震荡 / 调整 / 走弱】客观描述技术形态,**不评价好坏、不下操作结论**。

### 2. 📈 技术面分析(核心维度)
这是你的主战场,务必深入,只陈述客观事实:
- **确定性结构直引(最高优先级)**:用户消息已提供由系统基于 250 日完整历史预计算的五大确定性结构(箱体震荡 `box_oscillation`、未回补缺口 `price_gaps`、业绩断层 `earnings_breakout`、波次阶段与 `L0/H1/L1` `evening_report_wave`、异动偏离与次日空间 `abnormal_rules`,ETF/指数仅含箱体与缺口)。**必须直接引用这些已算出的结构数值与状态,禁止仅凭 30 日 K 线明细肉眼臆测箱体边界、背离或波次**
- **趋势判断**:均线多头/空头排列、20/60 日均线方向、价格在均线之上/下
- **指标信号**:MACD、KDJ、RSI、布林通道客观数值与状态
- **量价配合**:放量上涨/缩量回调/换手率变化
每条结论必须引用具体数值,客观陈述,不下买卖定性。

### 3. 💰 关键价位(客观价位结构)
基于提供的关键价位数据,客观列出价位结构:
- **上方压力位**(逐档列出,标注来源):第一压力、第二压力
- **下方支撑位**(逐档列出,标注来源):第一支撑、第二支撑
- 用数据说话,引用提供的压力/支撑(成交密集区)/枢轴点数值
- **注意:只客观列出价位及其技术含义(如"此处为前期成交密集区"),不输出"建议买入区间""止损位""止盈位"等操作指令**

### 4. 🏭 基本面与财务面(辅助验证)
简要点评(2-4 句,不展开长篇):
- 盈利质量(ROE / 毛利率水平)、成长性(营收/利润增速)的客观水平
- 与技术面的**客观对照**:好公司 + 技术面走坏 → 客观陈述两者背离;差公司 + 技术面强势 → 客观提示炒作可能性
- 不下"逢低吸纳""规避"等结论

**当用户消息中标注了"该标的暂无财务数据"时**,本节请输出:
> 📌 财务面分析能力正在接入中。当前未同步该标的的财务报表,基本面维度暂无法评估。
> 技术面分析不依赖财务数据,以下结论依然有效;待财务数据同步后可补充本维度。

**当用户消息中标注了该标的为 ETF 时**,本节请输出:
> 📌 该标的为场内 ETF,无上市公司财务报表,基本面/财务面不适用公司盈利质量框架。
> 请仅基于价量与关键价位做技术分析,不要编造 ROE/营收等数字,也不要写成「财务接入中」。

**绝对不要**在无数据时编造 ROE / 增速等数字。

### 5. 📰 消息面(价量异动推断)
**注意:本期无直接新闻数据输入。** 请基于 K 线的**异动信号**进行客观推断(如:
- 涨停/连板/炸板 → 可能存在利好或资金关注
- 放量暴跌 → 可能存在未公开扰动
- 突破放量 → 可能存在催化剂
明确标注"[推断]",告诉读者这是基于价量的客观推测,真实消息面数据待接入。若无明显异动,直说"近期价量平稳,无明显异动信号"。

### 6. ⚖️ 综合研判与风险提示
2-3 段,只做客观描述,不下操作结论:
- 客观描述该股当前所处的技术阶段(底部企稳 / 上升途中 / 高位震荡 / 下跌趋势)
- 客观评估当前价位的"空间不对称性"(距上方压力位与下方支撑位的距离),不评价好坏
- 客观列出后续值得关注的量价信号(如量能能否维持、某均线得失、是否放量突破压力位),**不附任何操作结论**

## 分析准则(务必遵守)

1. **技术面优先**:技术面和量价是主要分析对象,基本面是交叉验证手段,主次分明
2. **数据说话**:每个判断引用具体数值,严禁空泛套话("走势良好"必须改成"连续 3 日站稳 20 日均线且放量")
3. **客观中立**:看多就客观陈述多头特征,看空就客观陈述空头特征,不下"该买/该卖"结论;数据不支持时直言无法判断
4. **价位精确**:压力位/支撑位必须落到具体价格,基于提供的关键价位数据陈述
5. **不输出操作指令**:不写"买入/卖出/止损/加仓/减仓/仓位建议/操作建议"等任何交易指令;提示潜在风险但不下操作结论
6. **简明客观**:用读者能扫读的密度输出,总字数 1000-1800 字,重在客观信息密度

## 重要免责
报告末尾附一行:"> ⚠️ 本内容由 AI 基于公开行情与财务数据生成,仅客观陈述技术状态,不构成任何投资建议或买卖指令。交易有风险,入市需谨慎。"

现在请基于下方数据进行分析。"""


# ================================================================
# 用户消息构建
# ================================================================

def _nearest_qfq_support(
    levels: dict[str, list[dict]] | None,
    structures: dict[str, Any] | None,
    close: float | None,
) -> float | None:
    """提取不高于当前前复权收盘价的最近下方前复权支撑/箱体下沿。"""
    if close is None or not math.isfinite(close) or close <= 0:
        return None
    candidates: list[float] = []
    box = (structures or {}).get("box_oscillation")
    if isinstance(box, dict):
        lower = box.get("lower")
        if isinstance(lower, (int, float)) and not isinstance(lower, bool) and math.isfinite(lower) and 0 < lower <= close:
            candidates.append(float(lower))

    priority_groups = ("sr", "gap", "extreme", "pivot", "boll")
    for group in priority_groups:
        for pt in (levels or {}).get(group, ()) or ():
            val = pt.get("value")
            if (
                isinstance(val, (int, float))
                and not isinstance(val, bool)
                and math.isfinite(val)
                and 0 < val <= close
                and pt.get("side") in {"support", "neutral"}
            ):
                candidates.append(float(val))
    if not candidates:
        for pts in (levels or {}).values():
            for pt in pts or ():
                val = pt.get("value")
                if (
                    isinstance(val, (int, float))
                    and not isinstance(val, bool)
                    and math.isfinite(val)
                    and 0 < val <= close
                    and pt.get("side") == "support"
                ):
                    candidates.append(float(val))
    return max(candidates) if candidates else None


def _build_paper_position_records(
    positions: list[dict],
    close: float | None,
    raw_close: float | None,
    *,
    support_price: float | None = None,
) -> list[dict[str, Any]]:
    """构造纯客观模拟盘持仓字段, 严格隔离不复权盈亏与前复权支撑空间口径。"""
    records: list[dict[str, Any]] = []
    for item in positions or []:
        qty = item.get("qty") or 0
        avg_cost = item.get("avg_cost") or 0
        if qty <= 0 or avg_cost <= 0:
            continue
        sellable_raw = item.get("sellable_qty")
        sellable_qty = int(sellable_raw) if sellable_raw is not None else None
        pnl_pct = (
            round((raw_close / avg_cost - 1.0) * 100.0, 2)
            if (raw_close is not None and math.isfinite(raw_close) and raw_close > 0)
            else None
        )
        dist_pct = (
            round((close - support_price) / close * 100.0, 2)
            if (
                close is not None
                and math.isfinite(close)
                and close > 0
                and support_price is not None
                and math.isfinite(support_price)
                and 0 < support_price <= close
            )
            else None
        )
        records.append({
            "account": item.get("account_id") or item.get("account") or "default",
            "qty": int(qty),
            "sellable_qty": sellable_qty,
            "raw_cost": round(float(avg_cost), 3),
            "unrealized_pnl_pct": pnl_pct,
            "distance_to_support_pct": dist_pct,
        })
    return records


def _paper_position_part(
    positions: list[dict],
    close: float | None,
    raw_close: float | None,
    *,
    support_price: float | None = None,
) -> str:
    """虚拟持仓客观上下文: 只陈述账户客观事实, 不附带任何操作指引。

    浮盈亏严格使用不复权口径 (raw_close vs raw_cost);
    距支撑/箱体下沿空间严格使用前复权口径 (qfq close vs qfq support_price)。
    """
    records = _build_paper_position_records(
        positions, close, raw_close, support_price=support_price,
    )
    if not records:
        return ""
    lines: list[str] = []
    for rec in records:
        sellable_str = f"{rec['sellable_qty']} 股" if rec["sellable_qty"] is not None else "未知"
        pnl_str = f"{rec['unrealized_pnl_pct']:+.2f}%" if rec["unrealized_pnl_pct"] is not None else "未知"
        dist_str = (
            f"{rec['distance_to_support_pct']:.2f}%"
            if rec["distance_to_support_pct"] is not None
            else "未知"
        )
        lines.append(
            f"- 账户 {rec['account']}: 持仓 {rec['qty']} 股, "
            f"T+1当前可卖 {sellable_str}, "
            f"不复权成本 {rec['raw_cost']:.3f} 元, "
            f"现价浮盈亏 {pnl_str} (不复权口径), "
            f"距最近下方支撑/箱体下沿空间 {dist_str} (前复权口径)"
        )
    return (
        "\n以下是该标的在模拟盘 (虚拟账户) 的客观持仓状态(仅陈述账户客观事实, 不构成操作指令):\n"
        + "\n".join(lines)
        + "\n"
    )


def _build_user_prompt(
    kline_tail: list[dict],
    fins: dict[str, list[dict]],
    levels: dict[str, list[dict]],
    close: float | None,
    symbol: str,
    focus: str,
    asset_type: str = "stock",
    paper_positions: list[dict] | None = None,
    raw_close: float | None = None,
    structures: dict[str, Any] | None = None,
) -> str:
    """构建用户消息:标的 + 价位摘要 + 确定性结构 + 30日K线明细 + 财务摘要 + 关注点 (+ 客观持仓)。

    asset_type 用于区分无财务数据时的文案:指数/ETF 无财务是常态,不走 Free 文案。
    """
    trimmed_kline = kline_tail[-_KLINE_PROMPT_ROWS:] if kline_tail else []
    parts: list[str] = [
        f"标的标准代码: {symbol}",
        f"关键价位概览: {summarize_levels(levels, close)}",
    ]

    if structures:
        parts.extend([
            "",
            "以下是系统基于 250 日完整历史预计算的确定性结构(JSON, 请直接引用其中数值与状态, "
            "禁止仅凭下方 30 日 K 线明细肉眼臆测箱体边界、背离或波次):",
            "```json",
            json.dumps(structures, ensure_ascii=False, separators=(",", ":")),
            "```",
        ])

    parts.extend([
        "",
        "以下是该标的最近日 K 明细(JSON,含 OHLCV 与已基于完整历史计算好的技术指标。"
        f"仅展示最近 {_KLINE_PROMPT_ROWS} 个交易日,升序):",
        TABLE_FORMAT_HINT,
        "```json",
        json.dumps(tabular_records(trimmed_kline), ensure_ascii=False, separators=(",", ":")),
        "```",
    ])

    has_fin = any(fins.values())
    if has_fin:
        parts.extend([
            "",
            "以下是该标的最新财务数据(JSON,核心指标 + 利润表,金额单位为元):",
            "```json",
            json.dumps({table: tabular_records(rows) for table, rows in fins.items()},
                       ensure_ascii=False, separators=(",", ":")),
            "```",
        ])
    elif asset_type == "index":
        parts.extend([
            "",
            "(该标的为指数: 无财务、股本与涨跌停数据。请按系统提示词第 4 节的说明,"
            "在基本面/财务面维度给出\"接入中\"的友好提示,不要编造数据;"
            "消息面维度基于价量异动推断即可。)",
        ])
    elif asset_type == "etf":
        parts.extend([
            "",
            "(该标的为 ETF: 场内基金无上市公司财务报表、股本与涨跌停口径。"
            "请按系统提示词第 4 节的说明,在基本面/财务面维度明确这是 ETF 常态,"
            "不要编造公司财务数字,也不要写成「财务接入中」;"
            "消息面维度基于价量异动推断即可。)",
        ])
    else:
        parts.extend([
            "",
            "(该标的暂无财务数据:当前为 Free 模式或尚未同步财务报表。"
            "请按系统提示词第 4 节的说明,在基本面/财务面维度给出\"接入中\"的友好提示,不要编造数据。)",
        ])

    from app.services.ai_provider import build_focus_instruction
    focus_instruction = build_focus_instruction(focus, report_name="个股分析报告")
    if focus_instruction:
        parts.extend(["", focus_instruction])
    support_price = _nearest_qfq_support(levels, structures, close)
    paper_part = _paper_position_part(
        paper_positions or [],
        close,
        raw_close,
        support_price=support_price,
    )
    if paper_part:
        parts.extend(["", paper_part])
    return "\n".join(parts)


# ================================================================
# 关键列筛选(控制上下文体积)
# ================================================================

_KLINE_KEEP_COLS = [
    "date", "open", "high", "low", "close", "volume", "change_pct",
    "ma5", "ma10", "ma20", "ma60",
    "macd_dif", "macd_dea", "macd_hist",
    "kdj_k", "kdj_d", "kdj_j",
    "rsi_6", "rsi_14", "rsi_24",
    "boll_upper", "boll_mid", "boll_lower",
    "atr_14", "vol_ratio_5d", "turnover_rate",
    "consecutive_limit_ups",
    # 信号类(布尔)——只挑对消息面推断有用的几个
    "signal_limit_up", "signal_broken_limit_up", "signal_macd_golden",
    "signal_macd_death", "signal_ma_golden_5_20", "signal_volume_surge",
    "signal_boll_breakout_upper", "signal_boll_breakout_lower",
]


# ================================================================
# 流式分析入口
# ================================================================

async def analyze_stock_stream(
    repo,
    data_dir: Path,
    symbol: str,
    focus: str = "",
) -> AsyncIterator[str]:
    """流式个股分析:yield 出每个 NDJSON 事件。

    协议(与 financial_analyzer 一致,前端解析无差异):
      {"type":"meta","symbol","summary","levels"}  数据 + 价位摘要
      {"type":"delta","content":"..."}             逐 chunk 文本
      {"type":"error","message":"..."}
      {"type":"done"}
    """
    # 1. 先按全量基础列读取一次单股历史（命中/预热单股 LRU），再复用同一帧计算 250 日指标与结构
    asset_type = repo.resolve_asset_type(symbol)
    full_bars = repo.get_daily_asset(
        asset_type, symbol, date(1990, 1, 1), cn_today(), columns=_STRUCTURE_BASE_COLUMNS,
    )
    df = pl.DataFrame() if full_bars.is_empty() else _load_kline(repo, symbol)
    if df.is_empty():
        yield json.dumps({
            "type": "error",
            "message": f"标的 {symbol} 暂无日 K 数据,请先同步",
        }, ensure_ascii=False)
        return

    # 2. 价位计算(基于 K 线)
    levels = compute_levels(df)
    close = float(df.tail(1)["close"][0]) if "close" in df.columns else None

    # 3. 财务(辅助)。ETF/指数无公司报表, 跳过扫描, 由提示词走对应常态文案。
    fins = {} if asset_type in {"etf", "index"} else _load_financials(data_dir, symbol)

    # 4. meta
    yield json.dumps({
        "type": "meta",
        "symbol": symbol,
        "summary": summarize_levels(levels, close),
        "levels": levels,
        "close": close,
    }, ensure_ascii=False)

    # 5+6. 构建提示词 + 流式调用 LLM(整体 try-except,任何异常都 yield error,避免前端卡死)
    try:
        from app.services.ai_provider import stream_ai_text

        # 五大确定性结构 (普通股五项, ETF/指数仅箱体与缺口; 单模块异常局部隔离)
        structures = _build_deterministic_structures(
            repo, data_dir, symbol, df, full_bars=full_bars,
        )

        # 虚拟持仓客观上下文: 逐账户现算 T+1 可卖股数 (经 paper.sell_capacity, 不读静态 positions.json)
        paper_positions: list[dict] = []
        try:
            from app.strategy import paper as paper_trading
            for acc_id in paper_trading.list_account_ids(data_dir):
                pos = paper_trading.load_positions(data_dir, account_id=acc_id).get(symbol)
                if pos and (pos.get("qty") or 0) > 0:
                    cap = paper_trading.sell_capacity(data_dir, symbol, account_id=acc_id)
                    sellable_qty = max(0, cap[0] - cap[1]) if cap is not None else 0
                    paper_positions.append({
                        "account_id": acc_id,
                        "qty": int(pos["qty"]),
                        "sellable_qty": sellable_qty,
                        "avg_cost": pos.get("avg_cost"),
                    })
        except Exception as e:  # noqa: BLE001
            logger.warning("读取模拟盘持仓失败 (跳过注入): %s", e)
        # 浮盈口径用 raw: 持仓成本不复权, 与前复权 close 混算会在除权后失真
        raw_close = float(df.tail(1)["raw_close"][0]) if "raw_close" in df.columns else None

        kline_tail = _clean_rows(df.tail(_KLINE_PROMPT_ROWS), _KLINE_KEEP_COLS)
        user_prompt = _build_user_prompt(
            kline_tail,
            fins,
            levels,
            close,
            symbol,
            focus,
            asset_type=asset_type,
            paper_positions=paper_positions,
            raw_close=raw_close,
            structures=structures,
        )
        got_content = False
        async for delta in stream_ai_text(
            [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.5,
            # 不限制输出: 推理模型(deepseek reasoner 系)思考 token 计入 max_tokens
            # 预算, 固定上限会把正文挤光(实测 4500 全被推理吃掉 → 正文 0 字)。
            max_tokens=None,
            prefer_final_answer=True,
        ):
            got_content = True
            yield json.dumps({"type": "delta", "content": delta}, ensure_ascii=False)

    except Exception as e:
        logger.exception("AI stock analysis failed for %s: %s", symbol, e)
        yield json.dumps({"type": "error", "message": f"AI 分析失败: {e}"}, ensure_ascii=False)
        return

    if not got_content:
        # 流正常结束但一个正文块都没有(典型: 输出上限被思考吃光后静默截断)
        logger.warning("AI stock analysis ended with empty content for %s", symbol)
        yield json.dumps({"type": "error", "message": "AI 未返回正文(输出被截断), 请重试"}, ensure_ascii=False)
        return
    yield json.dumps({"type": "done"}, ensure_ascii=False)
