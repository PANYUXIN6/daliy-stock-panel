from __future__ import annotations

import logging
from datetime import date
from typing import Any

from .base import SkillSpec, ToolContext, ToolSpec, parameters
from .common import (
    _clamp,
    _require_repo,
)

logger = logging.getLogger(__name__)


def _get_sector_rotation(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from app.services.sector_rotation import build_sector_rotation

    repo = _require_repo(ctx)
    kind = str(args.get("kind") or "concept")
    if kind not in {"concept", "industry"}:
        raise ValueError("kind 必须是 concept 或 industry。")
    top = _clamp(args.get("top"), 10, 50, 20)
    data = build_sector_rotation(repo, kind=kind, top=top)
    status = data.get("status")
    if status in {"no_data", "empty"}:
        return {"status": status, "reason": data.get("reason", "")}
    sectors = data.get("sectors")
    cross = data.get("cross_events")
    return {
        "kind": kind,
        "status": status,
        "sectors": sectors[:top] if isinstance(sectors, list) else sectors,
        "units": {"pct/pct_now/pct_prev": "ratio"},
        "cross_events": cross[:20] if isinstance(cross, list) else cross,
        "note": "已省略时间序列矩阵, 只保留板块榜与切换事件。",
    }


TOOLS = (
    ToolSpec(
        "get_sector_rotation",
        "板块轮动",
        "查询概念或行业活跃榜、切换事件与资金流向。",
        "行情与市场",
        "guest",
        handler=_get_sector_rotation,
        parameters=parameters(
            {
                "kind": {
                    "type": "string",
                    "enum": ["concept", "industry"],
                    "description": "板块维度, 默认 concept",
                },
                "top": {"type": "integer", "description": "榜单数量 (10-50, 默认 20)"},
            },
            [],
        ),
        model_description="盘中板块轮动(概念/行业分析页口径): 活跃板块榜、板块切换事件与资金流向排名。",
        prompt_guidance="板块轮动用 get_sector_rotation。",
        summarizer=lambda result: "完成板块轮动查询",
    ),
)

SKILLS = (
    SkillSpec(
        "sector_review",
        "板块复盘口径",
        "固定成员核对指数调整与事件后的量价响应。",
        "复盘按窗口形成日固定成员（允许形成期短期停牌，仍排除新股与快照），板块收益采用每日等权重置，聚合跳过当日停牌股并要求板块有效覆盖≥90%、全市场≥95%且无非正式快照。当前分类名册回看历史，无法还原当时所有成分调整和已退市证券。"
        "调整逆势/区间强弱使用5、10、20或60个正式交易日，分别展示绝对收益与相对基准收益：指数下跌期关注逆势上涨与相对抗跌，指数横盘或微涨期同样保留相对领涨（relative_leader）。"
        "指数下跌日的跑赢比例以可比下跌日为分母，须同时说明有效天数、缺失和小样本。事件模式固定基准与事件日T，从T到观察截止日逐日核对上涨、成交额扩张、成员广度与事前成交核心。"
        "事件模式同时区分大盘共振（daily_resonance_candidate：基准与板块双涨双放量且过半上涨）与板块独立放量走强（daily_independent_strength：不依赖大盘涨跌或放量，板块收涨、跑赢基准、自身放量且过半上涨），便于在横盘震荡、重题材轻指数行情中识别结构性主线。"
        "观察截止日最多T+3；后续走强与当日共振分别记录，较早日期缺证据时不能确定首次走强日。成交额说明交易活跃程度，不能据此推断资金净流入。"
        "少于五名形成成员的板块不能进入默认比较。成员明细按同窗口收益排序，先检查形成资格和行情完整性；解读时保留名册、覆盖率、版本与观察日期。",
    ),
)


def get_sector_review(args, ctx):
    from app.services import sector_review
    from app.services.sector_review_rules import is_strong_period

    from .common import _clean_obj

    mode = args.get("mode", "countertrend")
    as_of = date.fromisoformat(args["as_of"]) if args.get("as_of") else None
    context = dict(
        mode=mode,
        kind=args.get("kind", "concept"),
        benchmark=args.get("benchmark", "000001.SH"),
        window=args.get("window", 20),
        as_of=as_of,
        view_as_of=as_of if mode == "event" else None,
        event_date=date.fromisoformat(args["event_date"]) if args.get("event_date") else None,
    )
    snap = sector_review.get_snapshot(ctx.repo, **context).payload
    query = str(args.get("sector_query") or "").strip()
    rows = snap["rows"]
    result = {k: v for k, v in snap.items() if k != "rows"}
    if query:
        exact = [r for r in rows if query in (r["sector_id"], r["name"])]
        rows = exact or [r for r in rows if query in r["name"]]
        if len(rows) == 1:
            result["members"] = sector_review.members(
                ctx.repo,
                snapshot_id=snap["snapshot_id"],
                sector_id=rows[0]["sector_id"],
                page_size=15,
                rank_by_return=True,
                **context,
            )
    else:
        # 快照已按页面默认的相对收益降序排列，先筛选再截取。
        rows = [
            row
            for row in rows
            if row["eligible_for_comparison"]
            and (
                row["candidate"] is True
                if mode == "event"
                else is_strong_period(row)
            )
        ]
    result["rows"] = [
        {k: v for k, v in r.items() if k not in {"core_members", "observations"}} for r in rows[:15]
    ]
    if query and len(rows) == 1:
        result["rows"][0]["observations"] = rows[0].get("observations", [])
    result.update(
        matching_count=len(rows), price_basis="qfq", units={"returns": "ratio", "amount": "CNY"}
    )
    return _clean_obj(result)


TOOLS += (
    ToolSpec(
        "get_sector_review",
        "板块复盘",
        "查询调整逆势或事件共振及成分股证据。",
        "行情与市场",
        "guest",
        get_sector_review,
        parameters(
            {
                "mode": {"enum": ["countertrend", "event"]},
                "kind": {"enum": ["industry", "concept"]},
                "benchmark": {"type": "string"},
                "window": {"enum": [5, 10, 20, 60]},
                "as_of": {"type": "string", "format": "date"},
                "event_date": {"type": "string", "format": "date"},
                "sector_query": {"type": "string"},
            }
        ),
        "调整逆势、事件共振及成分股证据用 get_sector_review。",
        lambda r: f"匹配 {r['matching_count']} 个板块",
        skill_id="sector_review",
    ),
)
