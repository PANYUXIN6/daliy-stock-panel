"""盘后市场状态决定各池可用的生态位。"""

ACTIVE_A = ("dragon", "relay", "chinext_elastic", "second_wave", "dragon_turnover")
CORE_B = ("dragon", "core_cap")
OPEN_B = (*CORE_B, "relay", "chinext_elastic", "catch_up")
ROUTES = {
    "no_open": ((), (), "周期禁止开仓"),
    "defensive_converge": ((), CORE_B, "收敛防御"),
    "ignite_repair": (("dragon", "relay", "second_wave"), OPEN_B, "启动修复"),
    "active_rotation": (ACTIVE_A, OPEN_B, "活跃轮动"),
    "conservative": (("dragon", "relay", "second_wave", "dragon_turnover"), OPEN_B, "环境待核验，仅开放标准进攻"),
}


def route(market):
    classification = (market.get("sentiment") or {}).get("classification") or market.get("classification") or {}
    phase = market.get("phase") or classification.get("phase") or "unknown"
    state = market.get("state") or "unavailable"
    sentiment = classification.get("sentiment_state")
    if phase in ("ebb", "ice") or sentiment == "cold":
        tier = "no_open"
    elif phase == "climax" or sentiment == "hot_fragile" or (phase == "unclassified" and state in ("lean_weak", "weak")):
        tier = "defensive_converge"
    elif phase in ("ignite", "repair"):
        tier = "ignite_repair"
    elif phase == "rally" or (phase == "unclassified" and state in ("strong", "lean_strong", "range")):
        tier = "active_rotation"
    else:
        tier = "conservative"
    attack, dip, reason = ROUTES[tier]
    return {"tier": tier, "phase": phase, "state": state, "sentiment_state": sentiment,
            "pools": {"A": list(attack), "B": list(dip), "C": True},
            "a_min_grade": "A1" if tier == "conservative" else "A2", "no_open": tier == "no_open", "reason": reason}
