"""将已入选证券分池，价位统一转换为报告日的原始价格。"""
from datetime import time

import polars as pl

from app.services.evening_report_rules import compare, finite, ratio

VERSION = "attack-rule-v2"
REASONS = {
    "regime_no_open": "周期禁止开仓", "abnormal_restricted": "严重异动或处于重点监控期",
    "one_word_no_turnover": "一字板无换手", "attack_not_confirmed": "突破承接未确认",
    "regime_niche_closed": "周期路由未开放", "position_not_ready": "位置尚未就绪",
    "dip_not_full": "多波低吸质量未全部成立", "attack_confirmed": "突破承接", "dip_full": "多波回踩到位",
}


def _amount_ratio(values):
    ratio_20d = values.get("amount_ratio_20d")
    return ratio_20d if ratio_20d is not None else values.get("amount_ratio_fallback_5d")


def attack_position(v, wave, niche, day, allowed):
    if not finite(v.get("raw_high"), positive=True) or not finite(v.get("raw_low"), positive=True) or v["raw_high"] <= v["raw_low"]:
        return None
    if "dragon_turnover" in allowed and niche == "dragon" and v.get("prev_one_word_limit_up") and compare(_amount_ratio(v), 1.3):
        return "dragon_turnover"
    if "second_wave" in allowed and (wave.get("second_wave_start") or {}).get("date") == day:
        return "second_wave"
    if v.get("signal_limit_up") and compare(v.get("consecutive_limit_ups"), 2):
        return "promotion"
    if v.get("breakout_20d_close"):
        return "breakout"
    if niche == "chinext_elastic" and compare(v.get("change_pct"), .10):
        return "elastic_attack"
    return None


def _reference(v, position):
    if position == "promotion":
        return v.get("limit_up_price")
    value = v.get("prior_highest_close" if position == "breakout" else "previous_high")
    factor = ratio(v.get("raw_close"), v.get("close"))
    return value * factor if factor and value else None


def minute_checks(frame, day, position, reference):
    unknown = {"status": "unavailable", "bars": 0, "coverage": 0., "positive_amount_ratio": None, "volume_ratio_5m": None}
    required = {"datetime", "close", "open", "high", "volume", "amount"}
    if frame is None or not required <= set(frame.columns):
        return unknown
    dt = pl.col("datetime")
    if frame.schema["datetime"].time_zone:
        dt = dt.dt.convert_time_zone("Asia/Shanghai").dt.replace_time_zone(None)
    frame = frame.with_columns(dt.alias("datetime"))
    clock = pl.col("datetime").dt.time()
    session = (clock.is_between(time(9, 30), time(11, 30)) | clock.is_between(time(13), time(15)))
    frame = frame.filter((pl.col("datetime").dt.date().cast(pl.String) == day) & session &
        pl.all_horizontal(pl.col(k).is_finite() & (pl.col(k) >= (0 if k in ("amount", "volume") else 0.000001))
                          for k in required - {"datetime"})).unique("datetime").sort("datetime")
    n = len(frame)
    unknown.update(bars=n, coverage=min(n / 240, 1.))
    if n < 216 or not reference:
        return unknown
    volume, amount = frame["volume"].sum(), frame["amount"].sum()
    if volume <= 0 or amount <= 0:
        return unknown
    positive = frame.filter(pl.col("close") > pl.col("open"))["amount"].sum() / amount
    field = "high" if position == "promotion" else "close"
    crossing = pl.col(field) >= reference if position == "promotion" else pl.col(field) > reference
    hits = frame.with_row_index("i").filter(crossing)
    start = 0 if frame["open"][0] > reference else None
    if start is None and len(hits):
        start = min(n - 5, max(0, hits["i"][0] - 2))
    amplification = frame["volume"].slice(start, 5).sum() / (volume / 48) if start is not None else 0.
    passed = positive >= .55 and amplification >= 2.
    return {**unknown, "status": "pass" if passed else "fail", "positive_amount_ratio": positive,
            "volume_ratio_5m": amplification}


def attack_grade(v, minute, board):
    r = _amount_ratio(v)
    pos, shadow = v.get("close_position"), v.get("upper_shadow")
    pass_max, edge_max = (6., 8.) if board == "chinext" else (3.8, 5.)
    shadow_pass, shadow_edge = (.04, .06) if board == "chinext" else (.025, .04)
    if v.get("signal_limit_up"):
        pass_max = edge_max = float("inf")
    amount = "unknown" if r is None else "pass" if 1.3 <= r <= pass_max else "edge" if 1.1 <= r <= edge_max else "fail"
    if v.get("signal_limit_up"):
        residence = "pass"
    elif pos is None or shadow is None:
        residence = "unknown"
    elif compare(pos, .70) and compare(shadow, shadow_pass, "le"):
        residence = "pass"
    elif compare(pos, .55) and compare(shadow, shadow_edge, "le"):
        residence = "edge"
    else:
        residence = "fail"
    grade = None
    if amount == residence == "pass":
        grade = "A1" if minute["status"] == "pass" else "A2"
    elif {amount, residence} == {"pass", "edge"} and minute["status"] != "fail":
        grade = "A2"
    return {"grade": grade, "checks": {"amount_ratio": amount, "residency": residence, "minute": minute["status"]},
            "minute_coverage": minute}


def _allowed(niche, obs, route):
    allowed = route["pools"]["A"]
    boards = obs["values"].get("consecutive_limit_ups")
    if route["tier"] == "ignite_repair" and niche == "relay" and boards != 2:
        return False
    return niche in allowed


def next_day_plan(record):
    obs = record["observation"]
    pool = obs["pool"]["id"]
    if pool == "C":
        return None
    v, wave = obs["values"], obs.get("wave") or {}
    factor = ratio(v["raw_close"], v["close"])
    if not factor:
        return None
    close, bull = v["raw_close"], v.get("bull_bear_line")
    support = None
    if pool == "A":
        reference = _reference(v, obs["attack"]["position"])
        candidates = {"突破阳线最低价": v["raw_low"], "多空线": bull * factor if bull else None}
        floor = close * .93
        trigger = "竞价无大幅低开，5分钟放量并站上分时均价"
    else:
        lines = [v[k] * factor for k in ("ma10", "ma20", "bull_bear_line") if v.get(k)]
        if not lines:
            return None
        support = min(lines, key=lambda line: abs(close / line - 1))
        low = (wave.get("first_pullback_low") or {}).get("price") if wave.get("first_pullback_active") else None
        low = low or v.get("low_5d") or v.get("low")
        candidates = {"多空线下方3%": bull * .97 * factor if bull else None, "回调最低价": low * factor if low else None}
        reference, floor, trigger = support, support * .93, "回踩支撑价附近且未破止损"
    basis, stop = max(((k, price) for k, price in candidates.items() if price is not None),
                      key=lambda pair: pair[1], default=("7%兜底", 0.))
    return {"track": pool, "reference_prices": {"reference": reference, "close": close}, "basis_close": close,
            "support_price": support, "stop_price": max(stop, floor), "stop_basis": "7%兜底" if stop < floor else basis,
            "floor_applied": stop < floor, "trigger": trigger}


def assign_pools(records, route, minute_loader, day):
    positions = {}

    def assign(obs, pool, reason):
        obs["pool"] = {"id": pool, "reason_code": reason, "reason": REASONS[reason], "no_open": route["no_open"]}

    def fallback(obs, reason):
        if obs["niche"]["id"] in route["pools"]["B"] and (obs.get("dip") or {}).get("status") == "full":
            assign(obs, "B", "dip_full")
        else:
            assign(obs, "C", reason)

    for row in records:
        obs = row["observation"]
        abnormal = obs.get("abnormal_move") or {}
        v, niche = obs["values"], obs["niche"]["id"]
        position = attack_position(v, obs.get("wave") or {}, niche, day, route["pools"]["A"])
        if route["no_open"]:
            assign(obs, "C", "regime_no_open")
        elif abnormal.get("status") == "severe_triggered" or (abnormal.get("key_monitoring") or {}).get("active"):
            assign(obs, "C", "abnormal_restricted")
        elif v.get("one_word_limit_up"):
            assign(obs, "C", "one_word_no_turnover")
        elif position and _allowed(niche, obs, route):
            if _reference(v, position):
                positions[row["symbol"]] = position
            else:
                fallback(obs, "position_not_ready")
        elif (obs.get("dip") or {}).get("status") == "full" and niche in route["pools"]["B"]:
            assign(obs, "B", "dip_full")
        elif niche in route["pools"]["B"]:
            assign(obs, "C", "dip_not_full" if (obs.get("dip") or {}).get("status") == "partial" else "position_not_ready")
        else:
            assign(obs, "C", "regime_niche_closed" if not _allowed(niche, obs, route) else "position_not_ready")
    minutes = minute_loader(list(positions), day) if positions and minute_loader else None
    frames = minutes.partition_by("symbol", as_dict=True) if minutes is not None and "symbol" in minutes.columns else {}
    for row in records:
        obs = row["observation"]
        position = positions.get(row["symbol"])
        if position:
            v = obs["values"]
            # 本地分钟读取接口返回与日线一致的前复权价格，预案则保存原始价。
            raw_reference = _reference(v, position)
            adjustment = ratio(v.get("close"), v.get("raw_close"))
            reference = raw_reference * adjustment if raw_reference and adjustment else None
            minute = minute_checks(frames.get((row["symbol"],)), day, position, reference)
            attack = attack_grade(v, minute, board=obs["board"])
            obs["attack"] = {**attack, "position": position}
            if attack["grade"] and (route["a_min_grade"] == "A2" or attack["grade"] == "A1"):
                assign(obs, "A", "attack_confirmed")
            else:
                fallback(obs, "attack_not_confirmed")
        plan = next_day_plan(row)
        if plan:
            obs["next_day_plan"] = plan
        elif obs["pool"]["id"] in ("A", "B"):
            assign(obs, "C", "position_not_ready")
