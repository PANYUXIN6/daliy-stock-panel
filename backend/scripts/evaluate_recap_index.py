"""只读事件研究。复盘日收盘识别信号，之后五日只用于验收。不运行模型、不注入记忆。"""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path
from statistics import median

from app.services import recap_index, recap_minutes
from app.services.market_mainline import load_mainline_history
from app.services.trading_day import calendar_status

SH, CYB = recap_index.PRIMARY


def classify(indices, amounts, breadth, intraday):
    """每组仅在共同前提成立且输入齐全时返回布尔分组。阈值仅用于离线检验。"""
    sh, cyb = indices[SH], indices[CYB]
    if sh.get("continuous_days", 0) < 20:
        return {}
    prev_down, down = ((r["values"] or {}).get("down_pct") for r in breadth["last10"][-2:])
    _, _, _, low, close, _, position, *_ = sh["daily"][-1]
    prior = sh["daily"][-2]
    groups = {}
    improves = None
    if None not in (position, prior[6], prev_down, down):
        improves = down < prev_down and position > prior[6]
    rank = amounts["percentile"]["60"]
    change = amounts["delta_pct"]
    near_low = low <= 1.02 * sh["levels"]["20"]["low"]
    if (
        improves is not None
        and rank is not None
        and rank <= 0.2
        and change is not None
        and change < 0
    ):
        holds = improves and low >= 0.99 * prior[3]
        groups["1_without_location"] = holds
        if near_low:
            groups["1_exhaustion"] = holds
    structure = sh["structure"]
    if structure and len(structure["low_tests"]) == 2:
        first, second = structure["low_tests"]
        old = (first["breadth"] or {}).get("down_pct")
        if abs(low / first["low"] - 1) <= 0.01 and None not in (
            down,
            position,
            old,
            first["close_position"],
            first["amount"],
            second["amount"],
        ):
            groups["2_retest"] = (
                position > first["close_position"]
                and down < old
                and second["amount"] < first["amount"]
            )
    triggers = intraday["indices"][SH]["triggers"]
    if triggers is not None and sh["daily_nine"]:
        daily = sh["daily_nine"]["trigger"] == "low"
        hourly = any(direction == "low" for _, direction in triggers)
        if near_low and (daily or hourly) and rank is not None and improves is not None:
            groups["3_window"] = rank <= 0.2 and improves
        if daily:
            groups["3_dual_without_location"] = hourly
            if near_low:
                groups["3_dual_period"] = hourly
    recent = sh["daily"][-6:-1]
    if (
        min(r[3] for r in recent) <= 1.02 * sh["levels"]["20"]["low"]
        and close > prior[4]
        and cyb.get("continuous_days", 0) >= 2
        and None not in (down, prev_down)
    ):
        started = (
            low > prior[3] and close > prior[2] and cyb["daily"][-1][5] > 0 and down < prev_down
        )
        groups["4_start"] = started
    return groups


def upgrade(root, past, top, sh, amounts):
    day, prev = past[-1], past[-2]
    if not amounts["mean"]["20"] or day not in top or prev not in top:
        return None
    overlap = top[day].keys() & top[prev].keys()
    if any(top[d][k]["limit_up_count"] is None for k in overlap for d in (day, prev)):
        return None
    feedback = recap_index.attack_facts(root, past, [], [], {}, top)["prior_leaders"]
    if not feedback or feedback["valid"] != feedback["sample"]:
        return None
    return (
        sh["daily"][-1][4] > sh["ma"]["20"]
        and amounts["today"] > amounts["mean"]["20"]
        and feedback["mean_change"] > 0
        and any(top[day][k]["limit_up_count"] > top[prev][k]["limit_up_count"] for k in overlap)
    )


def evaluate(root: Path, through: date):
    days = sorted({d for d in calendar_status(root).get("days", []) if d <= through.isoformat()})
    if not days:
        raise ValueError("缺少截止日以前的交易日历")
    bars = recap_index.daily_history(root, days, indices=True)
    amounts = recap_index.daily_history(root, days, indices=False)
    regimes = recap_index.regime_rows(root, days)
    minutes = recap_minutes.minute_history(root, days)
    top = recap_index.top_concepts(load_mainline_history(root), days)
    events = {
        k: []
        for k in (
            "1_exhaustion",
            "1_without_location",
            "2_retest",
            "3_window",
            "3_dual_period",
            "3_dual_without_location",
            "4_start",
            "4_upgrade",
        )
    }
    pending = {}
    for i in range(19, len(days)):
        day = days[i]
        past = days[max(0, i - 259) : i + 1]
        indices = {
            code: recap_index.index_facts(code, past, bars, amounts, regimes) for code in (SH, CYB)
        }
        volume = recap_index.amount_facts(past, amounts, bars)
        groups = classify(
            indices,
            volume,
            recap_index.breadth_facts(past, regimes),
            recap_minutes.minute_facts(past, minutes, bars),
        )
        if groups.get("4_start"):
            confirmation = upgrade(root, past, top, indices[SH], volume)
            if confirmation is not None:
                groups["4_upgrade"] = confirmation
        future = [bars.get((SH, d)) for d in days[i + 1 : i + 6]]
        if len(future) < 5 or None in future:
            if groups:
                pending[day] = groups
            continue
        if not groups:
            continue
        origin = bars[SH, day]
        for name, hit in groups.items():
            events[name].append(
                {
                    "date": day,
                    "end": days[i + 5],
                    "hit": hit,
                    "break_low": min(b["low"] for b in future) < origin["low"],
                    "return_5d": recap_index.ratio(future[-1]["close"], origin["close"]),
                }
            )
    return {
        "start": days[0],
        "through": days[-1],
        "last_signal_day": days[-6] if len(days) >= 6 else None,
        "calendar_days": len(days),
        "amount_unavailable": [d for d in days if d not in amounts],
        "sh_daily_days": sum((SH, d) in bars for d in days),
        "sh_minute_days": sum((SH, d) in minutes for d in days),
        "complete_regime_days": len(regimes),
        "unscored": pending,
        "tests": {k: summarize(v) for k, v in sorted(events.items())},
    }


def summarize(events):
    def stats(rows):
        return {
            "n": len(rows),
            "break_low": sum(r["break_low"] for r in rows),
            "higher_close": sum(r["return_5d"] > 0 for r in rows),
            "median_5d": median(r["return_5d"] for r in rows) if rows else None,
        }

    independent = []
    for row in events:
        if not independent or row["date"] > independent[-1]["end"]:
            independent.append(row)
    return {
        "events": events,
        **{
            name: {
                "match": stats([r for r in rows if r["hit"]]),
                "control": stats([r for r in rows if not r["hit"]]),
            }
            for name, rows in (("all", events), ("non_overlapping", independent))
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            evaluate(args.data_dir, args.as_of), ensure_ascii=False, allow_nan=False, indent=2
        )
    )
