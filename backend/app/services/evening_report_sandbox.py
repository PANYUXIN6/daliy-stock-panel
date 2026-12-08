"""与正式归档物理隔离的晚报历史回放。"""

from datetime import date

import polars as pl

from app.market_time import cn_today
from app.price_limits import parse_listing_date
from app.services import regime_builder
from app.services.daily_coverage import DailyCoverage, DailyCoverageError
from app.services.evening_report_backtest import compact_sample
from app.services.evening_report_engine import build_report
from app.services.evening_report_inputs import _scope, load_inputs
from app.services.evening_report_replay_coverage import (
    history_price_gaps,
    valid_prices,
)
from app.services.evening_report_rules import SELECTION_POLICY_VERSION
from app.services.evening_report_store import EveningReportStore, atomic_json, read_json
from app.services.evening_report_wave import WINDOW
from app.services.ext_presets import get_preset
from app.services.postmarket import read_suspensions
from app.services.sentiment_observations import load_observation
from app.services.trading_day import calendar_status
from app.tickflow.sector_review_reader import SectorReviewReader

NOTICE = "采用当前概念快照回看，历史证券资格缺失时沿用当前维表。"


def sandbox_path(root, day):
    path = (
        root.resolve()
        / "evening_report"
        / "backtest_sandbox"
        / SELECTION_POLICY_VERSION
        / (date.fromisoformat(day).isoformat() + ".json.gz")
    )
    if path.resolve() != path:
        raise ValueError("回放文件路径不能经过符号链接")
    return path


def _classifications(reader):
    result = []
    for kind, preset, field in [
        ("concept", "ext_gn_ths", "所属概念"),
        ("industry", "ext_hy_ths", "所属同花顺行业"),
    ]:
        frame = reader.classification(get_preset(preset), field, cn_today())
        if frame.is_empty():
            if kind == "concept":
                raise DailyCoverageError("缺少当前概念快照，无法回放")
            continue
        memberships = [
            {"symbol": symbol, "sector_id": label, "sector_name": label, "source": kind}
            for symbol, labels in frame.select("symbol", field).iter_rows()
            for label in (labels or "").split(";")
            if label
        ]
        result.append({"kind": kind, "source": kind, "memberships": memberships})
    return result


def _day_coverage(root, reader, target, metadata, original):
    raw = reader.raw("kline_daily", target, target)
    proofs = [*read_suspensions(root, [target.isoformat()]), *original.get("halted_evidence", [])]
    expected = {
        m["symbol"]
        for m in metadata
        if _scope(m) is True and (parse_listing_date(m.get("listing_date")) or date.min) <= target
    }
    observed = DailyCoverage(target)
    observed.observe(raw)
    active = observed.active & expected
    halted = ({r["symbol"] for r in proofs if r.get("confirmed")} | observed.halted) - active
    historical = original.get("complete") is True
    if historical:
        expected &= set(original["active_symbols"]) | set(original["halted_symbols"])
        active &= expected
    missing = expected - active - halted
    # Only a current membership estimate can drift from the historical universe.
    allowance = 0 if historical else len(expected) // 100
    if not active or len(missing) > allowance:
        raise DailyCoverageError(
            f"正式日线覆盖不足：应核对 {len(expected)} 只，"
            f"有行情或停牌证据 {len(expected - missing)} 只"
        )
    return (
        active,
        halted,
        {
            "universe": "当日归档" if historical else "当前维表估算",
            "expected": len(expected),
            "covered": len(expected - missing),
            "missing": len(missing),
        },
        proofs,
    )


def replay(repo, start: date, end: date, progress):
    root = repo.store.data_dir
    reader = SectorReviewReader(root)
    calendar = calendar_status(root)
    days = calendar.get("days", [])
    selected = [d for d in days if start.isoformat() <= d <= end.isoformat()]
    if not selected:
        raise ValueError("区间内没有已确认交易日")
    classifications = _classifications(reader)
    instruments = root / "instruments" / "instruments.parquet"
    metadata = pl.read_parquet(instruments).to_dicts() if instruments.is_file() else []
    markets = {str(r["date"]): r for r in regime_builder.load_regime_history(root).to_dicts()}
    store = EveningReportStore(root)
    first = days.index(selected[0])
    issues = {}
    # 旧失败记录仅定位需要按逐股口径复验的日期。原始行情、停牌和复权指标均取本轮数据。
    rechecked: dict[str, set[str] | None] = {}
    for day in days[max(26, first - WINDOW + 1) : first]:
        prior = read_json(sandbox_path(root, day))
        if prior and prior.get("status") == "unavailable":
            progress("evening_sandbox", 0, f"复核历史行情 {day}", skip_log=True)
            original = store.readiness(day) or {}
            try:
                active, _, _, _ = _day_coverage(
                    root, reader, date.fromisoformat(day), original.get("metadata") or metadata, original
                )
                rechecked[day] = active
            except DailyCoverageError:
                rechecked[day] = None
    completed = 0
    for i, day in enumerate(selected):
        pos = first + i

        def check(i=i, day=day):
            progress("evening_sandbox", int(i * 100 / len(selected)), f"回放 {day}", skip_log=True)

        check()
        target = date.fromisoformat(day)
        snapshot = {"trade_date": day, "mode": "sandbox", "notice": NOTICE, "selection_policy_version": SELECTION_POLICY_VERSION}
        try:
            if pos < 26:
                raise DailyCoverageError("题材强度所需市场交易日历不足 27 日")
            original = store.readiness(day) or {}
            members = original.get("metadata") or metadata
            active, halted, coverage, proofs = _day_coverage(root, reader, target, members, original)
            market = original.get("market") or {
                **markets.get(day, {}),
                "sentiment": load_observation(root, day),
            }
            evidence = {
                **original,
                "date": day,
                "calendar": calendar,
                "cutoff": day + "T16:00:00+08:00",
                "classifications": classifications,
                "classification_comparisons": [],
                "market": market,
                "industry_status": "available" if len(classifications) == 2 else "missing",
                "metadata": members,
                "stock_generation": original.get("stock_generation"),
                "active_symbols": active,
                "halted_symbols": halted,
                "halted_evidence": proofs,
            }
            inputs = load_inputs(repo, target, evidence, check, replay=True)
            enriched = valid_prices(inputs.prices)
            missing = active - set(enriched.filter(pl.col("date") == target)["symbol"])
            if missing:
                raise DailyCoverageError(
                    f"正式复权日线或涨跌停指标缺少 {len(missing)} / {len(active)} 只"
                )
            lookback = days[max(0, pos - WINDOW + 1) : pos]
            price_gaps = history_price_gaps(
                lookback,
                enriched,
                members,
                inputs.provenance.get("suspensions", []),
                rechecked,
            )
            recent = set(days[max(0, pos - 26):pos])
            history_gaps = sorted(recent.intersection(issues.keys() | set(price_gaps)))
            report = build_report(inputs, cancel_check=check)
            coverage["theme_members"] = report["audit"]["branch_coverage"]
            snapshot.update(
                status="complete",
                coverage=coverage,
                history_gaps=history_gaps,
                price_gaps=price_gaps,
                market={"phase": market.get("phase"), "state": market.get("state")},
                selection_policy_version=SELECTION_POLICY_VERSION,
                regime_route=report["regime_route"],
                statistics=report["statistics"],
                capacity_exclusions=[
                    {"symbol": row["symbol"], "branch": row["observation"]["primary_branch"]["id"],
                     "reason": row["observation"]["quota"]["decision"]}
                    for row in report["records"]
                    if not row["selected"] and (row["observation"].get("niche") or {}).get("id") == "core_cap"
                ],
                records=[compact_sample(r) for r in report["records"] if r["selected"]],
            )
            completed += 1
            del report, inputs
        except DailyCoverageError as exc:
            issues[day] = str(exc)
            if pos >= 26:
                rechecked[day] = None
            snapshot.update(status="unavailable", reason=str(exc))
        atomic_json(sandbox_path(root, day), snapshot, before_commit=check)
    return {
        "days": completed,
        "start": selected[0],
        "end": selected[-1],
        "notice": NOTICE,
        "unavailable": {d: reason for d, reason in issues.items() if d >= selected[0]},
        "warmup_unavailable": {d: reason for d, reason in issues.items() if d < selected[0]},
    }
