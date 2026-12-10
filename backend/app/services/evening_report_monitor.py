"""定稿的次交易日盘中提醒，按管理员账号维护。"""
import logging
from functools import lru_cache
from pathlib import Path
from threading import RLock

from app.services import auth
from app.services.evening_report_store import EveningReportStore
from app.services.trading_day import calendar_status
from app.services.user_context import UserContext, user_scope
from app.strategy import custom_signals, monitor_rules

logger = logging.getLogger(__name__)
MANAGED_BY = "evening_report"
SIGNAL_ID = "evening_attack_5m"
_registry = None
_lock = RLock()


def bind_runtime(registry):
    global _registry
    _registry = registry


@lru_cache(maxsize=16)
def _next_session(root, day, calendar_revision):
    return next((d for d in calendar_status(root).get("days", []) if d > day), None)


def _target_date(rule, root):
    source = rule.get("source") or {}
    target = source.get("next_trade_date")
    if not target and root and source.get("trade_date"):
        path = Path(root) / "calendar" / "trading_days.json"
        if path.is_file():
            target = _next_session(root, source["trade_date"], path.stat().st_mtime_ns)
    return target


def active_on(rule, root, today):
    if rule.get("managed_by") != MANAGED_BY:
        return True
    return _target_date(rule, root) == today


def expired_on(rule, root, today):
    if rule.get("managed_by") != MANAGED_BY:
        return False
    target = _target_date(rule, root)
    return target is None or target < today


def desired_rules(report):
    rules, attacks = [], []
    source = {k: report.get(k) for k in ("trade_date", "next_trade_date", "version")}

    def rule(key, name, symbols, conditions, severity, seconds, kind="price"):
        return {"id": key, "name": name, "message": name, "type": kind, "scope": "symbols", "symbols": symbols,
                "conditions": conditions, "severity": severity, "cooldown_seconds": seconds, "logic": "and",
                "managed_by": MANAGED_BY, "source": source}

    for row in report["records"]:
        obs = row["observation"]
        pool_id = (obs.get("pool") or {}).get("id")
        if not row["selected"] or pool_id == "C":
            continue
        if pool_id == "S" and (obs.get("slow_climb") or {}).get("grade") != "T0":
            continue
        plan = obs.get("next_day_plan")
        if not plan:
            continue
        symbol = row["symbol"]
        key = symbol.lower().replace(".", "_")
        if pool_id == "A":
            attacks.append(symbol)
        elif pool_id == "B":
            rules.append(rule("evening_b_" + key, f"{symbol} B池回踩到位（按D日价位）", [symbol], [
                {"field": "close", "op": "<=", "value": plan["support_price"] * 1.01},
                {"field": "close", "op": ">=", "value": plan["stop_price"]}], "info", 3600))
        elif pool_id in ("W", "S"):
            label = "创业板洗盘" if pool_id == "W" else "趋势慢爬T0"
            rules.append(rule("evening_dip_" + key, f"{symbol} {label}回踩到位（按D日价位）", [symbol], [
                {"field": "close", "op": "<=", "value": plan["support_price"] * 1.01},
                {"field": "close", "op": ">=", "value": plan["stop_price"]}], "info", 3600))
        rules.append(rule("evening_stop_" + key, f"{symbol} 跌破止损参考（按D日价位）", [symbol],
                          [{"field": "close", "op": "<", "value": plan["stop_price"]}], "critical", 86400))
    rules.append(rule("evening_a_attack", "A池5分钟弱转强", attacks,
                      [{"field": "csgi_" + SIGNAL_ID, "op": "truth"}], "warn", 1800, "signal"))
    return rules


def _sync_user(root, user, wanted):
    existing = {r["id"]: r for r in monitor_rules.load_all(root)}
    signals = {s["id"]: s for s in custom_signals.load_all(root)}
    prior = signals.get(SIGNAL_ID)
    if prior and prior.get("managed_by") != MANAGED_BY:
        raise ValueError("盘中信号标识已被个人信号使用")
    signal = {"id": SIGNAL_ID, "name": "晚报A池5分钟弱转强", "kind": "entry", "timeframe": "intraday",
              "enabled": (prior or {}).get("enabled", True), "min_bars": 5, "managed_by": MANAGED_BY,
              "conditions": [{"left": "vol_ratio_5m_today", "op": ">=", "right": "2"},
                             {"left": "price", "op": ">", "right": "field:vwap"},
                             {"left": "pct_vs_prev_close", "op": ">", "right": "0"}]}
    custom_signals.validate(signal)
    expected = {}
    for spec in wanted:
        old = existing.get(spec["id"], {})
        if old and old.get("managed_by") != MANAGED_BY:
            raise ValueError("监控标识已被个人规则使用")
        manual_off = old.get("enabled") is False and not old.get("paused_reason")
        rule = monitor_rules.normalize({**spec, "enabled": not manual_off})
        if old.get("created_at"):
            rule["created_at"] = old["created_at"]
        if not spec["symbols"]:
            rule["enabled"] = False
            if not manual_off:
                rule["paused_reason"] = "当日无A池标的"
        monitor_rules.validate(rule)
        expected[rule["id"]] = rule
    changed = False
    if prior != signal:
        custom_signals.save_one(root, signal)
        custom_signals.invalidate_intraday_cache(root)
        changed = True
    for key, r in expected.items():
        if existing.get(key) != r:
            monitor_rules.save_one(root, r)
            changed = True
    for key, old in existing.items():
        if old.get("managed_by") == MANAGED_BY and key not in expected and monitor_rules.delete_one(root, key):
            changed = True
    if _registry:
        _registry.get(user).monitor_engine.set_rules(monitor_rules.load_all(root))
    if changed:
        from app.services.user_runtime import invalidate_background_active_cache

        invalidate_background_active_cache()
        if _registry and hasattr(_registry, "invalidate_background_active"):
            _registry.invalidate_background_active()
    return changed


def sync_after_publication(root, report) -> bool:
    with _lock:
        latest = EveningReportStore(root).dates()
        if latest and latest[0]["date"] > report["trade_date"]:
            return False
        rules = desired_rules(report)
        changed = False
        for account in auth.get_store(root).list_active_users():
            if account["role"] == "admin":
                user = UserContext(account["id"], "admin", root)
                try:
                    with user_scope(user):
                        changed = _sync_user(root, user, rules) or changed
                except Exception:
                    logger.exception("管理员晚报托管监控刷新失败")
        return changed


def _suspend_user_attack(root, user, today: str, reason: str) -> bool:
    existing = {r["id"]: r for r in monitor_rules.load_all(root)}
    rule = existing.get("evening_a_attack")
    if not rule or rule.get("managed_by") != MANAGED_BY:
        return False
    if not active_on(rule, root, today):
        return False
    # 尊重用户手动关闭（enabled=False 且无 paused_reason），不覆盖手工状态。
    if rule.get("enabled") is False and not rule.get("paused_reason"):
        return False
    if rule.get("enabled") is False and rule.get("paused_reason") == reason:
        return False
    updated = monitor_rules.normalize({**rule, "enabled": False, "paused_reason": reason})
    monitor_rules.validate(updated)
    monitor_rules.save_one(root, updated)
    if _registry:
        _registry.get(user).monitor_engine.set_rules(monitor_rules.load_all(root))
    from app.services.user_runtime import invalidate_background_active_cache

    invalidate_background_active_cache()
    if _registry and hasattr(_registry, "invalidate_background_active"):
        _registry.invalidate_background_active()
    return True


def suspend_attack_for_pre_ok(root, today: str, reason: str = "09:25盘前网关熔断暂停") -> bool:
    """09:25 pre_ok=False 时仅暂停托管 A 池进攻监控，保留所有止损规则不受影响。"""
    with _lock:
        changed = False
        for account in auth.get_store(root).list_active_users():
            if account["role"] == "admin":
                user = UserContext(account["id"], "admin", root)
                try:
                    with user_scope(user):
                        changed = _suspend_user_attack(root, user, today, reason) or changed
                except Exception:
                    logger.exception("管理员 09:25 托管进攻监控熔断暂停失败")
        return changed
