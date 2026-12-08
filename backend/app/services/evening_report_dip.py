"""使用 D 日收盘已知事实判定多波趋势回踩。"""

from app.services.evening_report_rules import all_of, any_of, compare

VERSION = "dip-rule-v6"
CHECK_LABELS = {"pullback": "有效回撤", "trend": "多空线趋势", "volume": "回调缩量", "support": "收盘企稳"}


def dip_labels(wave, values, *, day, cutoff):
    distances = (values.get(k) for k in ("distance_ma10", "distance_ma20", "distance_bull_bear"))
    near = any_of(*(all_of(compare(d, -.03), compare(d, .04, "le")) for d in distances))
    steady = compare(values.get("close_position"), .50)
    checks = {
        "pullback": any_of(compare(values.get("pullback_10d"), .04), compare(values.get("first_wave_pullback"), .05)),
        "trend": compare(values.get("distance_bull_bear"), -.02),
        "volume": compare(values.get("volume_ratio_5d"), 1., "lt"),
        "support": steady,
    }
    reasons = {f"{key}_{'unknown' if value is None else 'not_met'}":
               CHECK_LABELS[key] + ("资料待核验" if value is None else "未达标")
               for key, value in checks.items() if value is not True}
    if "suspended" in (wave.get("first_pullback_eligible") or {}).get("reason_codes", []):
        status, reasons = "none", {"suspended": "当日停牌"}
    elif not reasons:
        status, reasons = "full", {"all_gates_and_quality_passed": "多波回踩四项均通过"}
    elif checks["pullback"] is True and checks["trend"] is True:
        status = "partial"
    else:
        status = "none"
    primary = next(iter(reasons))
    return {"status": status, "rule_version": VERSION, "reason_codes": list(reasons),
            "primary_reason_code": primary, "primary_reason": reasons[primary],
            "checks": [{"check_id": key, "status": "passed" if value is True else "failed" if value is False else "unknown",
                        "value": value, "threshold": True, "unit": "boolean", "as_of": day, "known_at": cutoff}
                       for key, value in checks.items()],
            "support_evidence": {"near_line": near, "steady": steady, "rising_lows": values.get("rising_lows_3d")}}
