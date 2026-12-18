"""将已入选证券分池，价位统一转换为报告日的原始价格。"""
from datetime import time

import polars as pl

from app.services.evening_report_rules import compare, dip_stop_price, finite, ratio

VERSION = "attack-rule-v4"
REASONS = {
    "regime_no_open": "周期禁止开仓", "abnormal_restricted": "严重异动或处于重点监控期",
    "abnormal_headroom_tight": "次日触及严重异动红线或空间受限",
    "financial_risk_excluded": "财务硬排雷剔除出可交易池",
    "branch_mid_collapse": "分支中位股亏钱效应扩散，接力/补涨降级观察",
    "branch_climax_divergence": "前日一致秒板次日炸板分歧，非总龙仅放行A1",
    "one_word_no_turnover": "一字板无换手", "attack_not_confirmed": "突破承接未确认",
    "regime_niche_closed": "周期路由未开放", "position_not_ready": "位置尚未就绪",
    "dip_not_full": "多波低吸质量未全部成立", "attack_confirmed": "突破承接", "dip_full": "多波回踩到位",
}


def headroom_tight(abnormal, board):
    headroom = (abnormal or {}).get("next_day_headroom") or {}
    if headroom.get("status") != "known":
        return False
    if headroom.get("d1_limit_triggers_severe") is True:
        return True
    pct = headroom.get("severe_headroom_pct")
    half_limit = 0.10 if board == "chinext" else 0.05
    return finite(pct) and pct < half_limit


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
    unknown = {
        "status": "unavailable", "bars": 0, "coverage": 0.,
        "positive_amount_ratio": None, "vwap_hold_ratio": None, "volume_ratio_5m": None,
    }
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
    frame = frame.with_columns(
        pl.col("volume").cast(pl.Float64).cum_sum().alias("_cum_vol"),
        (pl.col("close").cast(pl.Float64) * pl.col("volume").cast(pl.Float64)).cum_sum().alias("_cum_pv"),
    ).with_columns(
        pl.when(pl.col("_cum_vol") > 0)
        .then(pl.col("_cum_pv") / pl.col("_cum_vol"))
        .otherwise(None)
        .alias("_vwap_qfq")
    )
    field = "high" if position == "promotion" else "close"
    crossing = pl.col(field) >= reference if position == "promotion" else pl.col(field) > reference
    hits = frame.with_row_index("i").filter(crossing)
    if frame["open"][0] > reference:
        idx0 = 0
        start = 0
    elif len(hits):
        idx0 = int(hits["i"][0])
        start = min(n - 5, max(0, idx0 - 2))
    else:
        return {
            **unknown, "status": "fail", "positive_amount_ratio": positive,
            "vwap_hold_ratio": None, "volume_ratio_5m": 0.,
        }
    amplification = frame["volume"].slice(start, 5).sum() / (volume / 48)
    tail = frame.slice(idx0)
    valid_tail = tail.filter(pl.col("_vwap_qfq").is_not_null())
    vwap_hold_ratio = (
        valid_tail.filter(pl.col("close") >= pl.col("_vwap_qfq") - 1e-12).height / len(valid_tail)
        if len(valid_tail) > 0
        else None
    )
    if len(tail) < 5 or vwap_hold_ratio is None:
        return {
            **unknown, "status": "unavailable", "positive_amount_ratio": positive,
            "vwap_hold_ratio": vwap_hold_ratio, "volume_ratio_5m": amplification,
        }
    passed = compare(vwap_hold_ratio, .60) is True and compare(amplification, 2.) is True
    return {
        **unknown, "status": "pass" if passed else "fail", "positive_amount_ratio": positive,
        "vwap_hold_ratio": vwap_hold_ratio, "volume_ratio_5m": amplification,
    }


def attack_grade(v, minute, board):
    r = _amount_ratio(v)
    pos, shadow, atr14_pct = v.get("close_position"), v.get("upper_shadow"), v.get("atr14_pct")
    pass_max, edge_max = (6., 8.) if board == "chinext" else (3.8, 5.)
    base_shadow_pass, base_shadow_edge = (.04, .06) if board == "chinext" else (.025, .04)
    if finite(atr14_pct) and atr14_pct >= 0:
        shadow_pass = max(base_shadow_pass, 0.50 * atr14_pct)
        shadow_edge = max(base_shadow_edge, 0.75 * atr14_pct)
    else:
        shadow_pass, shadow_edge = base_shadow_pass, base_shadow_edge
    if v.get("signal_limit_up"):
        pass_max = edge_max = float("inf")
    if r is None or not finite(r):
        amount = "unknown"
    elif (1.3 <= r <= pass_max) or (pass_max < r <= edge_max and compare(pos, .75) is True):
        amount = "pass"
    elif 1.1 <= r <= edge_max:
        amount = "edge"
    else:
        amount = "fail"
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
        pos = obs["attack"]["position"]
        reference = _reference(v, pos)
        raw_open = v.get("raw_open")
        # T字板等开收贴近(raw_open >= close*0.99)无实质阳线实体，不取实体中位，避免0%零距离止损。
        body_mid = (
            (raw_open + close) / 2.0
            if finite(raw_open, positive=True) and raw_open < close * 0.99
            else None
        )
        # 涨停晋级时 reference 为当日涨停价(==收盘价)，不作颈线；其余突破位在颈线不高于收盘时取 reference*0.985
        neckline = (
            reference * 0.985
            if pos != "promotion" and finite(reference, positive=True) and reference <= close
            else None
        )
        candidates = {
            "突破阳线实体中位": body_mid,
            "突破参考颈线": neckline,
            "多空线": bull * factor if bull else None,
        }
        floor_ratio = 0.955 if obs.get("board") == "chinext" else 0.96
        floor = close * floor_ratio
        floor_label = "4.5%兜底" if obs.get("board") == "chinext" else "4%兜底"
        ceiling = close * 0.985
        trigger = "竞价无大幅低开，5分钟放量并站上分时均价"
        basis, stop = max(((k, price) for k, price in candidates.items() if price is not None and price <= ceiling),
                          key=lambda pair: pair[1], default=(floor_label, 0.))
        stop_price = max(stop, floor)
        stop_basis = floor_label if stop < floor else basis
        floor_applied = stop < floor
    else:
        lines = [v[k] * factor for k in ("ma10", "ma20", "bull_bear_line") if v.get(k)]
        if not lines:
            return None
        support = min(lines, key=lambda line: abs(close / line - 1))
        low = (wave.get("first_pullback_low") or {}).get("price") if wave.get("first_pullback_active") else None
        low = low or v.get("low_5d") or v.get("low")
        candidates = {"多空线下方3%": bull * .97 * factor if bull else None, "回调最低价": low * factor if low else None}
        reference, trigger = support, "回踩支撑价附近且未破止损"
        stop_price, stop_basis, floor_applied = dip_stop_price(support, candidates, ceiling=close)
    return {"track": pool, "reference_prices": {"reference": reference, "close": close}, "basis_close": close,
            "support_price": support, "stop_price": stop_price, "stop_basis": stop_basis,
            "floor_applied": floor_applied, "trigger": trigger}


def dragon_watch(record):
    """仅对 C 池总龙输出极简深水/控异动关注位（纯展示参考，不生成交易计划或托管监控）。"""
    obs = record["observation"]
    pool = obs.get("pool") or {}
    if pool.get("id") != "C" or (obs.get("niche") or {}).get("id") != "dragon":
        return None
    if pool.get("reason_code") in ("financial_risk_excluded", "abnormal_restricted", "one_word_no_turnover"):
        return None
    if (obs.get("financial_risk") or {}).get("excluded") is True:
        return None
    abnormal = obs.get("abnormal_move") or {}
    if abnormal.get("status") == "severe_triggered" or (abnormal.get("key_monitoring") or {}).get("active") is True:
        return None
    v = obs.get("values") or {}
    raw_high, raw_low = v.get("raw_high"), v.get("raw_low")
    if v.get("one_word_limit_up") is True or (
        finite(raw_high, positive=True) and finite(raw_low, positive=True) and raw_high <= raw_low
    ):
        return None
    factor = ratio(v.get("raw_close"), v.get("close"))
    ma5 = v.get("ma5")
    if not finite(factor, positive=True) or not finite(ma5, positive=True) or not compare(v.get("close"), ma5):
        return None
    hd = abnormal.get("next_day_headroom") or {}
    hd_pct = hd.get("severe_headroom_pct") if hd.get("status") == "known" and finite(hd.get("severe_headroom_pct")) else None
    is_ctrl = headroom_tight(abnormal, obs.get("board"))
    is_break_hold = (v.get("consecutive_limit_ups") or 0) == 0 and compare(v.get("return_5d"), 0.15) is True
    if not (is_ctrl or is_break_hold):
        return None
    return {
        "tag": "控异动总龙" if is_ctrl else "总龙深水关注",
        "ma5": round(ma5 * factor, 2),
        "low_ref": round(raw_low, 2) if finite(raw_low, positive=True) else None,
        "headroom_pct": round(hd_pct, 4) if hd_pct is not None else None,
    }


def assign_pools(records, route, minute_loader, day, abnormal_ecology: dict | None = None):
    positions = {}
    exempt_symbols: set[str] = set()
    is_multi_wave = (abnormal_ecology or {}).get("regime") == "multi_wave_tolerant"

    def assign(obs, pool, reason, text=None):
        obs["pool"] = {"id": pool, "reason_code": reason, "reason": text or REASONS[reason], "no_open": route["no_open"]}

    def fallback(obs, reason):
        degraded_block = (
            (obs.get("primary_branch") or {}).get("rotation_degraded") is True
            and obs["niche"]["id"] in ("relay", "catch_up")
        )
        if not degraded_block and obs["niche"]["id"] in route["pools"]["B"] and (obs.get("dip") or {}).get("status") == "full":
            assign(obs, "B", "dip_full")
        else:
            assign(obs, "C", reason)

    for row in records:
        obs = row["observation"]
        abnormal = obs.get("abnormal_move") or {}
        v, niche = obs["values"], obs["niche"]["id"]
        position = attack_position(v, obs.get("wave") or {}, niche, day, route["pools"]["A"])
        is_tight = headroom_tight(abnormal, obs.get("board"))
        dragon_headroom_exempt = is_tight and is_multi_wave and niche == "dragon"
        branch_degraded = (obs.get("primary_branch") or {}).get("rotation_degraded") is True
        if route["no_open"]:
            assign(obs, "C", "regime_no_open", route.get("reason") or REASONS["regime_no_open"])
        elif (obs.get("financial_risk") or {}).get("excluded") is True:
            assign(obs, "C", "financial_risk_excluded")
        elif abnormal.get("status") == "severe_triggered" or (abnormal.get("key_monitoring") or {}).get("active"):
            assign(obs, "C", "abnormal_restricted")
        elif v.get("one_word_limit_up"):
            assign(obs, "C", "one_word_no_turnover")
        elif is_tight and not dragon_headroom_exempt:
            fallback(obs, "abnormal_headroom_tight")
        elif branch_degraded and niche in ("relay", "catch_up"):
            assign(obs, "C", "branch_mid_collapse")
        elif position and _allowed(niche, obs, route):
            if _reference(v, position):
                positions[row["symbol"]] = position
                if dragon_headroom_exempt:
                    exempt_symbols.add(row["symbol"])
            else:
                fallback(obs, "abnormal_headroom_tight" if dragon_headroom_exempt else "position_not_ready")
        elif dragon_headroom_exempt:
            fallback(obs, "abnormal_headroom_tight")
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
            if row["symbol"] in exempt_symbols and attack["grade"] == "A1":
                attack = {**attack, "grade": "A2"}
            obs["attack"] = {**attack, "position": position}
            branch_climax = (obs.get("primary_branch") or {}).get("intraday_climax_divergence") is True
            require_a1 = route["a_min_grade"] == "A1" or (branch_climax and obs["niche"]["id"] != "dragon")
            if attack["grade"] and (not require_a1 or attack["grade"] == "A1"):
                assign(obs, "A", "attack_confirmed")
            else:
                if row["symbol"] in exempt_symbols:
                    reason = "abnormal_headroom_tight"
                elif attack["grade"] == "A2" and branch_climax and obs["niche"]["id"] != "dragon":
                    reason = "branch_climax_divergence"
                else:
                    reason = "attack_not_confirmed"
                fallback(obs, reason)
        plan = next_day_plan(row)
        if plan:
            obs["next_day_plan"] = plan
        elif obs["pool"]["id"] in ("A", "B"):
            assign(obs, "C", "position_not_ready")
        watch = dragon_watch(row)
        if watch:
            obs["dragon_watch"] = watch
