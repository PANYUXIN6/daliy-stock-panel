"""当前会话的工具清单、授权执行与足迹摘要。"""

import asyncio
import logging

from .catalog import TOOLS
from .catalog.base import ToolContext as ToolContext
from .permissions import allowed_tool_names, require_tool_access

logger = logging.getLogger(__name__)

QUICK_SUGGESTS = [
    # — 行情与大盘 —
    {
        "required_tools": ("get_market_overview",),
        "id": "market-overview",
        "group": "行情与大盘",
        "label": "今天市场怎么样？",
        "prompt": "帮我看看今天的市场总览: 涨跌家数、成交额、涨停与连板梯队、情绪雷达, 以及领涨领跌板块。",
    },
    {
        "required_tools": ("get_sector_rotation",),
        "id": "sector-rotation",
        "group": "行情与大盘",
        "label": "板块在怎么轮动",
        "prompt": "看看今天概念/行业板块的轮动: 领涨领跌板块、盘中切换事件和资金排名, 简要总结主线。",
    },
    {
        "required_tools": ("get_abnormal",),
        "id": "abnormal-check",
        "group": "行情与大盘",
        "label": "今天有什么异动",
        "prompt": "今天市场上有哪些异动? 快速拉升、大笔买卖、涨跌停开板等都列一下, 按重要程度总结。",
    },
    {
        "required_tools": ("get_regime",),
        "id": "regime-check",
        "group": "行情与大盘",
        "label": "当前市场环境",
        "prompt": "最近一个月市场环境(regime)状态如何演变？今天是强势还是弱势, 情绪周期处于什么阶段？",
    },
    {
        "required_tools": ("get_indices",),
        "id": "indices-check",
        "group": "行情与大盘",
        "label": "主要指数表现",
        "prompt": "查一下主要指数今天的行情: 上证指数、深证成指、创业板指的涨跌幅与成交额, 对比一下谁强谁弱。",
    },
    # — 我的与个股 —
    {
        "required_tools": ("get_watchlist",),
        "id": "watchlist-check",
        "group": "我的与个股",
        "label": "我的自选表现如何",
        "prompt": "查一下我的自选股列表, 按今日涨跌幅排序, 标出表现最好和最差的, 并简要点评。",
    },
    {
        "required_tools": ("get_stock_quote", "get_stock_daily", "get_stock_analysis"),
        "id": "stock-analyze",
        "group": "我的与个股",
        "label": "分析一只个股",
        "prompt": "帮我分析 600519.SH: 结合分时与日K看最新走势, 给出关键价位(支撑/压力)、趋势状态和量价特征。",
    },
    {
        "required_tools": ("get_stock_quote", "get_stock_analysis"),
        "id": "stock-compare",
        "group": "我的与个股",
        "label": "横向对比几只股票",
        "prompt": "横向对比 600519.SH、000858.SZ、603288.SH: 实时行情与换手率放一张表, 结合关键价位分析说说各自强弱和更适合关注哪只。",
    },
    {
        "required_tools": ("get_stock_quote",),
        "id": "quote-batch",
        "group": "我的与个股",
        "label": "查几只股票的行情",
        "prompt": "查一下 600519.SH、000001.SZ、300750.SZ 的实时行情快照, 按涨跌幅排序并点评一句。",
    },
    {
        "required_tools": ("get_financials",),
        "id": "financials-check",
        "group": "我的与个股",
        "label": "个股财务速览",
        "prompt": "看看 600519.SH 的财务: 最新一期的营收、净利润与同比变化, ROE 和毛利率处于什么水平。",
    },
    # — 策略与信号 —
    {
        "required_tools": ("list_strategies",),
        "id": "list-strategies",
        "group": "策略与信号",
        "label": "我有哪些策略？",
        "prompt": "我目前有哪些策略？分别简述每个策略是做什么的、适用什么资产。",
    },
    {
        "required_tools": ("list_strategies", "run_backtest"),
        "id": "strategy-compare",
        "group": "策略与信号",
        "label": "对比两个策略",
        "prompt": "列出我的策略, 挑两个有代表性的各回测最近一年(每次执行前请在确认卡上点「确认」), 然后横向对比收益、回撤、夏普、胜率, 给出各自适合的市场场景。",
    },
    {
        "required_tools": ("list_strategies", "run_strategy"),
        "id": "run-strategy-today",
        "group": "策略与信号",
        "label": "跑一个选股策略",
        "prompt": "执行我的第一个选股策略, 看看按最新数据选出哪些标的, 并简要点评排在前面的几只。",
    },
    {
        "required_tools": ("list_strategies", "run_backtest"),
        "id": "backtest-pick",
        "group": "策略与信号",
        "label": "回测我的策略",
        "prompt": "先用工具看看我有哪些策略, 然后挑一个回测最近半年(执行前请在确认卡上点「确认」), 给出收益、回撤、夏普和胜率的解读。",
    },
    # — 数据与扩展 —
    {
        "required_tools": ("check_data_coverage",),
        "id": "data-coverage",
        "group": "数据与扩展",
        "label": "数据是最新的吗",
        "prompt": "帮我检查本地数据完整性: 日线/指标/分钟K/财务是不是最新、有没有缺口, 有问题告诉我怎么补全, 需要执行时先给我确认。",
    },
    {
        "required_tools": ("list_ext_tables", "query_ext_table"),
        "id": "ext-tables",
        "group": "数据与扩展",
        "label": "我的扩展数据表",
        "prompt": "列出我配置的扩展数据表: 每张表的模式、字段和数据日期; 挑数据最新的一张看看前 10 行内容。",
    },
    {
        "required_tools": ("get_sync_status", "check_data_coverage"),
        "id": "sync-status",
        "group": "数据与扩展",
        "label": "有没有任务在跑",
        "prompt": "现在有数据同步任务在跑吗? 有的话看看是什么任务、进度到哪了, 顺便告诉我数据是否完整。",
    },
    {
        "id": "review-sector",
        "group": "行情与大盘",
        "label": "调整逆势与事件共振",
        "prompt": "用最近完整交易日复盘调整中逆势的板块。",
        "required_tools": ("get_sector_review",),
    },
    {
        "id": "structure",
        "group": "行情与大盘",
        "label": "检查多空线与箱体",
        "prompt": "检查当前股票回踩多空线与箱体的位置，未指定标的时先问我。",
        "required_tools": ("inspect_stock_structure",),
    },
    {
        "id": "evening-stock",
        "group": "行情与大盘",
        "label": "解读晚报入选与低吸卡点",
        "prompt": "解读当前标的晚报资格与低吸卡点，未指定标的时先问我。",
        "required_tools": ("explain_evening_stock",),
    },
    {
        "id": "evening",
        "group": "行情与大盘",
        "label": "晚报观察名单与主线",
        "prompt": "最近一期晚报有哪些主线和观察股？",
        "required_tools": ("get_evening_report",),
    },
]


def build_tool_schemas():
    allowed = allowed_tool_names()
    return [tool.schema() for tool in TOOLS.values() if tool.name in allowed]


async def execute_assistant_tool(name: str, args: dict, ctx: ToolContext) -> dict:
    from app.services.auth import AuthError
    from app.tickflow.read_scope import cached_market_reads

    try:
        require_tool_access(name)

        def execute():
            require_tool_access(name)
            with cached_market_reads():
                return TOOLS[name].handler(args, ctx)

        return {"ok": True, "result": await asyncio.to_thread(execute)}
    except AuthError as exc:
        return {"ok": False, "error": exc.detail}
    except Exception as exc:
        logger.exception("assistant tool %s failed", name)
        return {"ok": False, "error": str(exc) or type(exc).__name__}


def summarize_tool_result(name: str, payload: dict) -> str:
    if not payload.get("ok"):
        return f"失败: {str(payload.get('error') or '执行失败')[:80]}"
    result = payload.get("result")
    return TOOLS[name].summarizer(result) if name in TOOLS and isinstance(result, dict) else "完成"
