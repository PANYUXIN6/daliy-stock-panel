"""定稿的次交易日盘中提醒，按管理员账号维护。"""
import logging
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from threading import RLock

from app.market_time import cn_now
from app.services import auth
from app.services.evening_report_store import EveningReportStore
from app.services.trading_day import calendar_status
from app.services.user_context import UserContext, user_scope
from app.strategy import custom_signals, monitor_rules
from app.strategy.paper_auto import _positive_finite, confirm_live_intraday_dip_5m_entry

logger = logging.getLogger(__name__)
MANAGED_BY = "evening_report"
SIGNAL_ID = "evening_attack_5m"
DIP_SIGNAL_FIELD = "signal_evening_dip_5m"
NEGATIVE_0925_ACTIONS = frozenset({"abandon", "skip", "chase_guard", "caution"})
_registry = None
_lock = RLock()


def is_managed_buy_rule(rule_id: str) -> bool:
    return rule_id == "evening_a_attack" or rule_id.startswith(("evening_b_", "evening_dip_"))


def dip_5m_symbols(rules, root, today: str) -> set[str]:
    """收集当日启用中的托管 5m 右侧低吸提醒标的。"""
    syms: set[str] = set()
    for rule in rules:
        if (
            rule.get("managed_by") == MANAGED_BY
            and str(rule.get("id") or "").startswith(("evening_b_", "evening_dip_"))
            and rule.get("enabled", True)
            and active_on(rule, root, today)
        ):
            syms.update(str(s) for s in (rule.get("symbols") or []) if s)
    return syms


def evaluate_dip_5m_rules(
    rules,
    feature_frames: dict,
    root,
    today: str,
    *,
    prices: dict[str, float] | None = None,
    now: datetime | None = None,
) -> set[str]:
    """按共享实时最新完成 bar 口径评估当日启用中的托管低吸提醒，返回命中标的集合。"""
    hits: set[str] = set()
    if not feature_frames:
        return hits
    now_dt = now if now is not None else cn_now()
    for rule in rules:
        if (
            rule.get("managed_by") != MANAGED_BY
            or not str(rule.get("id") or "").startswith(("evening_b_", "evening_dip_"))
            or not rule.get("enabled", True)
            or not active_on(rule, root, today)
        ):
            continue
        source = rule.get("source") or {}
        support = source.get("support_price")
        stop = source.get("stop_price")
        if support is None or stop is None:
            continue
        for sym in rule.get("symbols") or []:
            sym_str = str(sym)
            if prices is not None:
                live_px = _positive_finite(prices.get(sym_str))
                if live_px is None:
                    continue
            else:
                live_px = None
            if (
                confirm_live_intraday_dip_5m_entry(
                    feature_frames.get(sym_str),
                    support,
                    stop,
                    live_price=live_px,
                    now=now_dt,
                )
                is not None
            ):
                hits.add(sym_str)
    return hits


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

    def rule(key, name, symbols, conditions, severity, seconds, kind="price", *, extra_source=None):
        src = {**source, **(extra_source or {})}
        return {"id": key, "name": name, "message": name, "type": kind, "scope": "symbols", "symbols": symbols,
                "conditions": conditions, "severity": severity, "cooldown_seconds": seconds, "logic": "and",
                "managed_by": MANAGED_BY, "source": src}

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
            dip_meta = {"support_price": float(plan["support_price"]), "stop_price": float(plan["stop_price"])}
            rules.append(rule("evening_b_" + key, f"{symbol} B池5分钟右侧企稳（按D日价位）", [symbol],
                              [{"field": DIP_SIGNAL_FIELD, "op": "truth"}], "info", 3600, "signal",
                              extra_source=dip_meta))
        elif pool_id in ("W", "S"):
            label = "创业板洗盘" if pool_id == "W" else "趋势慢爬T0"
            dip_meta = {"support_price": float(plan["support_price"]), "stop_price": float(plan["stop_price"])}
            rules.append(rule("evening_dip_" + key, f"{symbol} {label}5分钟右侧企稳（按D日价位）", [symbol],
                              [{"field": DIP_SIGNAL_FIELD, "op": "truth"}], "info", 3600, "signal",
                              extra_source=dip_meta))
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


def _apply_user_0925_gate(
    root,
    user,
    today: str,
    *,
    global_blocked: bool,
    global_reason: str,
    blocked_symbols: dict[str, str],
) -> bool:
    existing = monitor_rules.load_all(root)
    changed = False
    for rule in existing:
        rid = str(rule.get("id") or "")
        if rule.get("managed_by") != MANAGED_BY or not is_managed_buy_rule(rid):
            continue
        if not active_on(rule, root, today):
            continue
        # 尊重用户手动关闭（enabled=False 且无 paused_reason），不覆盖手工状态。
        manual_off = rule.get("enabled") is False and not rule.get("paused_reason")
        if global_blocked:
            if manual_off:
                continue
            if rule.get("enabled") is False and rule.get("paused_reason") == global_reason:
                continue
            updated = monitor_rules.normalize({**rule, "enabled": False, "paused_reason": global_reason})
            monitor_rules.validate(updated)
            monitor_rules.save_one(root, updated)
            changed = True
            continue
        if not blocked_symbols:
            continue
        if rid == "evening_a_attack":
            orig_syms = list(rule.get("symbols") or [])
            kept_syms = [s for s in orig_syms if s not in blocked_symbols]
            if kept_syms == orig_syms:
                continue
            spec = {**rule, "symbols": kept_syms}
            if not kept_syms and not manual_off:
                spec["enabled"] = False
                spec["paused_reason"] = "09:25盘前竞价过滤：A池标的均被拦截"
            updated = monitor_rules.normalize(spec)
            monitor_rules.validate(updated)
            monitor_rules.save_one(root, updated)
            changed = True
        else:
            hit = next((blocked_symbols[s] for s in (rule.get("symbols") or []) if s in blocked_symbols), None)
            if hit is None or manual_off:
                continue
            reason = f"09:25盘前竞价拦截（{hit}）"
            if rule.get("enabled") is False and rule.get("paused_reason") == reason:
                continue
            updated = monitor_rules.normalize({**rule, "enabled": False, "paused_reason": reason})
            monitor_rules.validate(updated)
            monitor_rules.save_one(root, updated)
            changed = True
    if changed:
        if _registry:
            _registry.get(user).monitor_engine.set_rules(monitor_rules.load_all(root))
        from app.services.user_runtime import invalidate_background_active_cache

        invalidate_background_active_cache()
        if _registry and hasattr(_registry, "invalidate_background_active"):
            _registry.invalidate_background_active()
    return changed


def apply_0925_gate(
    root,
    today: str,
    decision: dict,
    items: list[dict] | None = None,
) -> bool:
    """09:25 同步管理员托管买入规则：全局熔断全停，单股负向拦截剔除/暂停，止损规则始终保留。"""
    global_blocked = decision.get("pre_ok") is False or decision.get("no_open") is True
    global_reason = "09:25盘前网关熔断：" + (
        "；".join(decision.get("pre_ok_reasons") or []) or decision.get("reason") or "禁止开仓"
    )
    blocked_symbols = {
        str(item["symbol"]): str(item["action"])
        for item in (items or [])
        if item.get("symbol") and item.get("action") in NEGATIVE_0925_ACTIONS
    }
    if not global_blocked and not blocked_symbols:
        return False
    with _lock:
        changed = False
        for account in auth.get_store(root).list_active_users():
            if account["role"] == "admin":
                user = UserContext(account["id"], "admin", root)
                try:
                    with user_scope(user):
                        changed = _apply_user_0925_gate(
                            root,
                            user,
                            today,
                            global_blocked=global_blocked,
                            global_reason=global_reason,
                            blocked_symbols=blocked_symbols,
                        ) or changed
                except Exception:
                    logger.exception("管理员 09:25 托管买入监控同步失败")
        return changed


def _suspend_user_attack(root, user, today: str, reason: str) -> bool:
    return _apply_user_0925_gate(
        root, user, today, global_blocked=True, global_reason=reason, blocked_symbols={},
    )


def suspend_attack_for_pre_ok(root, today: str, reason: str = "09:25盘前网关熔断暂停") -> bool:
    """09:25 pre_ok=False / no_open=True 时暂停全部托管买入监控，保留所有止损规则不受影响。"""
    with _lock:
        changed = False
        for account in auth.get_store(root).list_active_users():
            if account["role"] == "admin":
                user = UserContext(account["id"], "admin", root)
                try:
                    with user_scope(user):
                        changed = _apply_user_0925_gate(
                            root,
                            user,
                            today,
                            global_blocked=True,
                            global_reason=reason,
                            blocked_symbols={},
                        ) or changed
                except Exception:
                    logger.exception("管理员 09:25 托管买入监控熔断暂停失败")
        return changed
