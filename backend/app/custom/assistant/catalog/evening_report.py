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
        "查阅盘后分支、生态位、配额、三池与次日预案。",
        "周期路由决定开放的池。按宽度、梯队、6日持续性和容量选四维强度前五分支。证券唯一归属排名最高的分支，按流动性、五个生态位和配额筛选。"
        "每分支最多一只容量中军，20日涨幅至少15%或10日涨幅至少8%。A 池关注总龙、接力及活跃期20cm情绪，按板块核对放量、驻留及分钟证据。B 池核对多波回撤、趋势、缩量与支撑，C 池记录观察原因。引用归档中的参考价和止损价。",
    ),
)


def _report(args, ctx):
    store = EveningReportStore(ctx.data_dir)
    today = cn_today().isoformat()
    current = evening_report_jobs.status(ctx.data_dir, today)
    day = args.get("date") or ctx.report_date
    if not day:
        dates = store.dates()
        day = next((entry["date"] for entry in dates if entry["date"] <= today), today)
    day = date.fromisoformat(day).isoformat()
    report = store.get(day)
    if report:
        from app.services.abnormal_moves import refresh_report_moves
        refresh_report_moves(ctx.data_dir, day, report.get("records", []))
    status = current if day == today else evening_report_jobs.status(ctx.data_dir, day)
    meta = {
        "requested_date": day,
        "actual_report_date": day if report else None,
        "status": "published"
        if report
        else ("missing" if status["status"] == "published" else status["status"]),
        "today_status": current,
        "price_basis": {"wave/ma": "qfq", "raw_close": "raw"},
        "units": {"return_5d/20d/high_proximity": "ratio", "amount": "CNY"},
    }
    if report and day < today:
        meta["note"] = f"依据 {day} 已发布定稿。"
    return store, report, meta


def _pick(row, keys):
    return {key: row[key] for key in keys if key in row}


def _candidate(row):
    obs = row.get("observation", {})
    return {**_pick(row, ("symbol", "name", "selected")), **_pick(obs, (
        "primary_branch", "niche", "pool", "quota", "attack", "dip", "next_day_plan", "risks"))}


def get_evening_report(args, ctx):
    _, report, meta = _report(args, ctx)
    if report is None:
        return meta
    return {
        **meta,
        **_pick(report, ("summary", "market", "wave_starts", "version", "rule_version")),
        **_pick(report, ("branches", "regime_route", "statistics")),
        "records": [_candidate(row) for row in report["records"] if row.get("selected")],
    }


def explain_evening_stock(args, ctx):
    symbol = _validate_symbol(args.get("symbol"))
    store, report, meta = _report(args, ctx)
    if report is None:
        return meta
    row = next((r for r in report["records"] if r["symbol"] == symbol), None)
    if row is not None:
        obs = row.get("observation", {})
        decision = obs.get("decision", {})
        group = decision.get("competition_group") or decision.get("comparison_group")
        peers = [_candidate(other) for other in report["records"] if group and other["symbol"] != symbol
                 and other["observation"]["decision"]["comparison_group"] == group]
        peers.sort(key=lambda r: r["niche"]["rank"])
        quota_holders = [r for r in peers if r["selected"]]
        return {
            **meta,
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
        "pro",
        explain_evening_stock,
        parameters({"date": _DATE, "symbol": {"type": "string"}}, ["symbol"]),
        "名单及低吸归因用 explain_evening_stock。",
        lambda r: f"晚报归因 · {r.get('symbol', r['status'])}",
        skill_id="evening_report",
    ),
)
