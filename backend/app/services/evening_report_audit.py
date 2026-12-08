"""Point-in-time selection evidence; consumes decisions, never selects again.

The full report owns feature snapshots. Tracking stores only sample references
and later evaluations, so audit and personal views share one price evaluator.
"""
from __future__ import annotations

import polars as pl

VERSION = 'evening-audit-v4'
SORT_VERSION = 'branch-niche-order-v1'
COHORT_VERSION = 'same-day-branch-niche-v1'
DEDUP_VERSION = 'strongest-top5-branch-v1'
NON_INDEPENDENT_NOTE = '同交易日及重叠评价窗口的样本不独立；仅作关联性观察，不能据此认定收益因果。'


def completeness(values: dict, keys) -> dict:
    missing = sorted(key for key in keys if values.get(key) is None)
    return {'status': 'complete' if not missing else 'unknown' if len(missing) == len(keys) else 'partial',
            'missing_fields': missing}


def missingness(groups: dict[str, list[dict]], feature_keys: list[str]) -> dict:
    """Counts and differences, without an IID significance test on clustered data."""
    result = {}
    for key in feature_keys:
        counts = {}
        for name, rows in groups.items():
            n = sum(key in row['missing_features'] for row in rows)
            counts[name] = {'sample_count': len(rows), 'missing_count': n,
                            'missing_rate': n / len(rows) if rows else None}
        rates = [item['missing_rate'] for item in counts.values()]
        selection_proxy = len(rates) == 2 and rates[0] == 0 and rates[1] == 1
        result[key] = {'groups': counts,
                       'missing_rate_difference': rates[0] - rates[1] if len(rates) == 2 and None not in rates else None,
                       'group_exclusive_availability': selection_proxy,
                       'attribution_warning': '该特征只在第一组有值，不能直接用于归因' if selection_proxy else None}
    return result


def _step(name: str, checks: dict[str, bool | None], *, executed=True) -> dict:
    failed = [key for key, value in checks.items() if value is False]
    unknown = [key for key, value in checks.items() if value is None]
    status = ('not_executed' if not executed else 'failed' if failed else 'unknown' if unknown else 'passed')
    return {'step': name, 'status': status, 'failed_reason_codes': failed if executed else [],
            'unknown_reason_codes': unknown if executed else []}


def annotate_audit(inputs, records, branches):
    keys = sorted({k for row in records for k in row["observation"]["values"]})
    for row in records:
        obs = row["observation"]
        branch = obs.get("primary_branch") or {}
        liquidity = obs.get("liquidity") or {}
        niche = obs.get("niche") or {}
        quota = obs.get("quota") or {}
        pool = obs.get("pool") or {}
        eligible = obs["eligibility"]["value"] is True
        steps = [
            _step("scope", obs["eligibility"]["inputs"]),
            _step("branch", {"branch_not_selected": bool(branch)}, executed=eligible),
            _step("liquidity", {"liquidity_unknown" if liquidity.get("passed") is None else "liquidity_below_threshold":
                                liquidity.get("passed")}, executed=eligible and bool(branch)),
            _step("niche", {"niche_not_qualified": bool(niche)}, executed=liquidity.get("passed") is True),
            _step("quota", {quota.get("decision", "quota"): row["selected"]}, executed=bool(niche)),
            _step("pool", {pool.get("reason_code", "pool"): bool(pool)}, executed=row["selected"]),
        ]
        reasons = [code for step in steps for code in step["failed_reason_codes"] + step["unknown_reason_codes"]]
        obs["decision"] = {"steps": steps, "all_reason_codes": reasons, "comparison_eligible": bool(niche),
                           "comparison_group": [inputs.trade_date, branch["id"], niche["id"]] if niche else None,
                           "rank_within_niche": niche.get("rank"), "quota_limit": quota.get("slot_limit")}
        obs["data_completeness"] = completeness(obs["values"], keys)
    coverage = branches["facts"].group_by("sector_id").agg(
        pl.col("missing_count").sum(), pl.col("member_count").sum().alias("expected"))
    return {"schema_version": VERSION, "as_of": inputs.trade_date, "data_cutoff": inputs.cutoff,
            "cohort_definition_version": COHORT_VERSION, "sorting_rule_version": SORT_VERSION, "dedup_rule_version": DEDUP_VERSION,
            "feature_keys": keys, "same_cycle_sample_count": len(records),
            "branch_coverage": {"theme_count": len(coverage), "affected_themes": (coverage["missing_count"] > 0).sum(),
                                "expected_member_days": coverage["expected"].sum(), "missing_member_days": coverage["missing_count"].sum()}}
