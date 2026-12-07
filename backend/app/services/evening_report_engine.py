"""从盘后正式输入生成一份按交易日定稿的观察名单。"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

import polars as pl

from app.services.evening_report_archive import SCHEMA_VERSION
from app.services.evening_report_dip import VERSION as DIP_VERSION
from app.services.evening_report_niche import SLOTS
from app.services.evening_report_observation import apply_observation, variable_definitions
from app.services.evening_report_rules import RULE_VERSION, SELECTION_POLICY_VERSION
from app.services.evening_report_tracks import VERSION as ATTACK_VERSION
from app.services.evening_report_wave import PARAMETERS
from app.services.evening_report_wave import VERSION as WAVE_VERSION

SCOPE_VERSION = "main-chinext-nonst-v1/evening-classification-v2"


@dataclass
class EveningInputs:
    trade_date: str
    calendar: list[str]
    prices: pl.DataFrame
    metadata: pl.DataFrame
    memberships: pl.DataFrame
    next_trade_date: str | None = None
    cutoff: str = ""
    market: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)
    minute_loader: Callable | None = None
    abnormal_benchmarks: pl.DataFrame = field(default_factory=pl.DataFrame)


def build_report(inputs: EveningInputs, cancel_check: Callable | None = None) -> dict:
    cancel = cancel_check or (lambda: None)
    cancel()
    day = inputs.trade_date
    calendar = sorted({str(d) for d in inputs.calendar if str(d) <= day})[-250:]
    if not calendar or calendar[-1] != day:
        raise ValueError("晚报目标日必须在交易日历内")
    if len(calendar) < 27:
        raise ValueError("分支强度所需市场交易日历不足27日")
    result = apply_observation(inputs, calendar, cancel)
    rows, selected = result["records"], result["selected"]
    assigned = [r for r in rows if r["observation"].get("niche")]
    candidates = sorted(assigned, key=lambda r: (r["observation"]["primary_branch"]["rank"],
                        list(SLOTS).index(r["observation"]["niche"]["id"]), r["observation"]["niche"]["rank"]))
    pool_counts = dict.fromkeys("ABC", 0)
    for r in candidates:
        if r["selected"]:
            pool_counts[r["observation"]["pool"]["id"]] += 1
    branches = result["branches"]
    passed = sum((r["observation"].get("liquidity") or {}).get("passed") is True for r in rows)
    reason = "没有有效分支" if not branches else "分支内无生态位" if passed else "分支内无股票通过基础流动性与资格"
    stats = {"scope_count": result["scope_count"], "eligible_count": result["eligible_count"], "branch_count": len(branches),
             "liquidity_passed": passed, "selected_count": len(selected), "quota_excluded": len(candidates) - len(selected),
             "niche_counts": dict(Counter(r["observation"]["niche"]["id"] for r in candidates if r["selected"])),
             "pool_counts": pool_counts, "zero_selection_reasons": [] if selected else [reason]}
    summary = f"{len(branches)}个主线分支，A池{pool_counts['A']}只、B池{pool_counts['B']}只、C池{pool_counts['C']}只。"
    return {"trade_date": day, "as_of": day, "cutoff": inputs.cutoff, "next_trade_date": inputs.next_trade_date,
            "rule_version": RULE_VERSION, "selection_policy_version": SELECTION_POLICY_VERSION, "storage_version": SCHEMA_VERSION,
            "scope_version": SCOPE_VERSION, "wave_rule": {"version": WAVE_VERSION, "window_sessions": 250, "parameters": PARAMETERS},
            "dip_rule_version": DIP_VERSION, "attack_rule_version": ATTACK_VERSION, "regime_route": result["route"],
            "summary": summary + ("周期禁止开仓。" if result["route"]["no_open"] else ""), "branches": branches,
            "market": inputs.market, "provenance": inputs.provenance, "industry_status": inputs.provenance.get("industry_status"),
            "statistics": stats, "selected": selected, "records": candidates, "calculations": rows,
            "audit": result["audit"], "wave_starts": result["wave_starts"],
            "variable_definitions": variable_definitions(result["audit"]["feature_keys"], inputs)}
