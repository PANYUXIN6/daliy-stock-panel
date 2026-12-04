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
        "按定稿还原题材、角色和五道门。",
        "历史查询以该期定稿的规则版本、入围状态与排名为准。当前版五日题材强度按 2^(−k/2.5) 衰减，累加收盘涨停数及未封板涨幅至少7%的半数。取正强度前五，每股归属排名最高的入围题材。"
        "每题材最多两名龙头和一名创业板情绪股。真龙需20日收益≥50%、辨识度≥45、高点接近度≥85%；兜底龙需20日收益≥30%或辨识度≥30。"
        "近五日真龙可列历史待复核。情绪股需5日收益≥12%、加速比≥0.45、20日收益<55%。同档领先分按20日与5日相对收益百分位、高点接近度取50/30/20权重。"
        "比较组不足六只或同档证据不可比，整档回退到20日收益排名。真龙、兜底龙和历史待复核共用两个龙头名额，归因时按归档核对实际占位者。名额与低吸分别判定。五道门核对环境、地位、成交承接、市场连板及首波回调。"
        "五道门全过且五项首波质量全过为完全符合。共同门全过且量价证据、回撤、缩量、支撑部分成立为部分符合。异动状态独立展示。",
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
    return {
        **_pick(row, ("symbol", "name", "selected")),
        **_pick(
            obs,
            (
                "primary_theme",
                "role",
                "daily_role",
                "role_status",
                "rank_within_theme_role",
                "reason",
            ),
        ),
        "dip": _pick(obs.get("dip", {}), ("status", "primary_reason", "grade", "rule_version", "gates")),
        "abnormal_move": obs.get("abnormal_move"),
        "values": _pick(
            obs.get("values", {}),
            (
                "return_5d",
                "return_20d",
                "identity_score",
                "space_score",
                "high_proximity",
                "acceleration_5_20",
            ),
        ),
        "sorting": _pick(
            obs.get("theme_lead_evidence", {}),
            ("score", "metric", "sorting_value", "competition_group", "fallback_reason"),
        ),
    }


def _theme_summary(report):
    sectors = report.get("sectors", [])
    if report.get("rule_version") == "evening-v1":
        # 旧版入围由情绪或趋势入口决定。生态排名按分类计算，数据不足时留空。
        eligible = [s for s in sectors if s["entry"]["value"] is True]
        eligible.sort(
            key=lambda s: (
                s["ecology"]["rank"] is None,
                s["ecology"]["rank"],
                s["id"],
            )
        )
        return {
            "theme_count": len(eligible),
            "theme_note": "最多展示5个通过旧版入口的板块；生态排名按分类记录，缺失时按板块ID展示。",
            "themes": [
                {
                    "id": s["id"],
                    "name": s["sector_name"],
                    "source": s["source"],
                    "entry": True,
                    "ecology_rank": s["ecology"]["rank"],
                    **_pick(s, ("member_count", "emotion_entry", "trend_entry", "today_top5")),
                }
                for s in eligible[:5]
            ],
        }
    themes = [
        s["observation"] for s in sectors if s.get("observation", {}).get("selected_theme") is True
    ]
    themes.sort(key=lambda theme: theme["rank"])
    return {
        "theme_count": len(themes),
        "themes": [
            _pick(
                theme,
                (
                    "id",
                    "name",
                    "rank",
                    "strength",
                    "daily",
                    "selected_theme",
                    "member_count",
                    "selected_count",
                    "missing_count",
                    "complete",
                ),
            )
            for theme in themes[:5]
        ],
    }


def get_evening_report(args, ctx):
    _, report, meta = _report(args, ctx)
    if report is None:
        return meta
    return {
        **meta,
        **_pick(report, ("summary", "market", "wave_starts", "version", "rule_version")),
        **_theme_summary(report),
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
        quota = decision.get("competed_quota_type")
        theme = decision.get("final_theme")
        quota_holders = []
        peers = []
        for other in report["records"]:
            evidence = other.get("observation", {}).get("decision", {})
            if (
                quota
                and theme
                and other["selected"]
                and evidence.get("final_theme") == theme
                and evidence.get("occupied_quota_type") == quota
            ):
                holder = _candidate(other)
                if not holder["sorting"].get("competition_group"):
                    holder["sorting"].update(
                        _pick(evidence, ("competition_group", "comparison_group"))
                    )
                quota_holders.append({**holder, "occupied_quota_type": quota})
            if (
                group
                and (evidence.get("competition_group") or evidence.get("comparison_group")) == group
                and other["symbol"] != symbol
            ):
                peers.append(_candidate(other))
        peers.sort(key=lambda r: (r.get("rank_within_theme_role") or 10000, r["symbol"]))
        quota_holders.sort(key=lambda r: r["rank_within_theme_role"])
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
    ids = set((record or {}).get("related_theme_ids_all", []))
    themes = [
        _pick(t, ("id", "name", "rank", "theme_strength_5d", "selected_theme"))
        for t in audit.get("themes", [])
        if t["id"] in ids
    ]
    return {
        **meta,
        "symbol": symbol,
        "audit_status": "evaluated" if record else "not_evaluated",
        "record": record,
        "themes": themes,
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
