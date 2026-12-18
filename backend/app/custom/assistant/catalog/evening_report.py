"""每日晚报定稿与同版本审计。"""

from datetime import date

from app.market_time import cn_today
from app.services import evening_report_jobs
from app.services.evening_report_archive import AUDIT_RETENTION_DAYS
from app.services.evening_report_store import EveningReportStore

from .base import SkillSpec, ToolSpec, parameters
from .common import _validate_symbol

SKILLS = (
    SkillSpec(
        "evening_report",
        "晚报名单、波次与低吸",
        "查阅盘后盘眼心法决策、异动生态、主线分支、生态位、五池（A/B/C/W/S）与次日预案。",
        "心法网关（mindset_decision）输出 6 档周期路由、pre_ok 开仓闸门、position_cap 仓位上限、开放轨道、深V确认状态（rebound_status）及护盘失真/高低切容错标记（flags）。"
        "主线按宽度、梯队、6日持续性（含逆势率）和容量（含龙虎榜）选前五分支，并附分支中位健康度（mid_health）与轮动降级标记（rotation_degraded，触发时接力/补涨硬降 C 池 branch_mid_collapse）；"
        "五生态位结合广义辨识度（effective_identity_score）与总龙相对超额筛选，配额后入 A/B/C 池；A 池结合量比驻留联动、ATR 自适应上影及前复权分钟均价驻留（attack.minute_coverage.vwap_hold_ratio）分级，"
        "多波容忍异动生态（abnormal_ecology.regime == multi_wave_tolerant）下总龙豁免异动空间受限进 A 池且封顶 A2；"
        "横向两轨包含 W 创业板首板次日洗盘轨与 S 趋势慢爬轨（T0/T1/T2，仅 T0 给低吸预案）。"
        "A/B/W/S(T0) 均引用归档中的参考价、支撑价与止损价；C 池记录观察原因及符合条件的总龙 dragon_watch，并核对财报硬排雷 financial_risk、异动状态 abnormal_move 与个股只读预期差字段（bypass_stalled、beta_pos、beta_neg、asymmetric_weakness）。",
    ),
)


def _report(args, ctx, *, view: bool = False):
    store = EveningReportStore(ctx.data_dir)
    today = cn_today().isoformat()
    current = evening_report_jobs.status(ctx.data_dir, today)
    day = args.get("date") or ctx.report_date
    if not day:
        dates = store.dates()
        day = next((entry["date"] for entry in dates if entry["date"] <= today), today)
    day = date.fromisoformat(day).isoformat()
    report = store.get(day, view=view)
    status = current if day == today else evening_report_jobs.status(ctx.data_dir, day)
    meta = {
        "requested_date": day,
        "actual_report_date": day if report else None,
        "status": "published"
        if report
        else ("missing" if status["status"] == "published" else status["status"]),
        "today_status": current,
        "price_basis": {"wave/ma": "qfq", "raw_close": "raw"},
        "units": {
            "return_5d/20d/high_proximity/vwap_hold_ratio/beta_pos/beta_neg": "ratio",
            "effective_identity_score": "score",
            "amount": "CNY",
        },
    }
    if report and day < today:
        meta["note"] = f"依据 {day} 已发布定稿。"
    return store, report, meta


def _pick(row, keys):
    return {key: row[key] for key in keys if key in row}


_BRANCH_FIELDS = (
    "id", "name", "rank", "score", "is_persistent", "dims", "pct",
    "mid_health", "rotation_degraded", "intraday_climax_divergence",
    "early_seal_ratio", "staggered_seal_score", "broken_rate", "micro_status",
)
_CANDIDATE_VALUE_FIELDS = (
    "effective_identity_score", "bypass_stalled", "beta_pos", "beta_neg", "asymmetric_weakness",
)


def _branch(branch):
    return _pick(branch, _BRANCH_FIELDS)


def _candidate(row):
    obs = row.get("observation", {})
    picked = {**_pick(row, ("symbol", "name", "selected")), **_pick(obs, (
        "track", "primary_branch", "niche", "pool", "quota", "attack", "dip",
        "gem_washout", "slow_climb", "dragon_watch", "financial_risk",
        "abnormal_move", "next_day_plan", "risks"))}
    v4_values = _pick(obs.get("values") or {}, _CANDIDATE_VALUE_FIELDS)
    if v4_values:
        picked["values"] = v4_values
    return picked


def get_evening_report(args, ctx):
    _, report, meta = _report(args, ctx, view=True)
    if report is None:
        return meta
    return {
        **meta,
        **_pick(report, ("summary", "market", "wave_starts", "version", "rule_version", "selection_policy_version")),
        **_pick(report, ("regime_route", "mindset_decision", "market_eye_ref", "abnormal_ecology", "statistics")),
        "branches": [_branch(b) for b in report.get("branches", [])],
        "records": [_candidate(row) for row in report["records"] if row.get("selected")],
    }


def explain_evening_stock(args, ctx):
    symbol = _validate_symbol(args.get("symbol"))
    store, report, meta = _report(args, ctx, view=False)
    if report is None:
        return meta
    row = next((r for r in report["records"] if r["symbol"] == symbol), None)
    if row is not None:
        from app.services.abnormal_moves import refresh_report_moves
        refresh_report_moves(ctx.data_dir, report["date"], [row])
        obs = row.get("observation", {})
        decision = obs.get("decision", {})
        group = decision.get("competition_group") or decision.get("comparison_group")
        peers = [
            _candidate(other) for other in report["records"]
            if group and other["symbol"] != symbol
            and ((other.get("observation") or {}).get("decision") or {}).get("comparison_group") == group
        ]
        peers.sort(key=lambda r: (r.get("niche") or {}).get("rank", 999))
        quota_holders = [r for r in peers if r["selected"]]
        return {
            **meta,
            **_pick(report, ("abnormal_ecology", "selection_policy_version")),
            **_candidate(row),
            "observation": obs,
            "competitors": peers[:3],
            "quota_holders": quota_holders,
        }
    audit = store.audit(report["date"], report["version"])
    if audit is None:
        expired = (cn_today() - date.fromisoformat(report["date"])).days > AUDIT_RETENTION_DAYS
        return {
            **meta,
            "symbol": symbol,
            "audit_status": "retention_expired" if expired else "unavailable",
        }
    record = next((r for r in audit["records"] if r["symbol"] == symbol), None)
    return {
        **meta,
        "symbol": symbol,
        "audit_status": "evaluated" if record else "not_evaluated",
        "record": record,
        "branches": report.get("branches", []),
    }


_DATE = {"type": "string", "format": "date"}
TOOLS = (
    ToolSpec(
        "get_evening_report",
        "每日晚报",
        "读取指定日期或最近定稿的观察名单与题材。",
        "每日晚报",
        "guest",
        get_evening_report,
        parameters({"date": _DATE}),
        "晚报名单与主线用 get_evening_report。",
        lambda r: f"晚报 · {r['status']}",
        skill_id="evening_report",
    ),
    ToolSpec(
        "explain_evening_stock",
        "晚报个股归因",
        "核对入选与落选、同组竞争、波次及低吸条件。",
        "每日晚报",
        "guest",
        explain_evening_stock,
        parameters({"date": _DATE, "symbol": {"type": "string"}}, ["symbol"]),
        "名单及低吸归因用 explain_evening_stock。",
        lambda r: f"晚报归因 · {r.get('symbol', r['status'])}",
        skill_id="evening_report",
    ),
)
