"""以晚报推荐日 D 为锚点的交易日回看，所有收益均为小数制。"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time
from itertools import groupby
from math import isfinite
from statistics import median

import polars as pl

from app.market_time import CN_TZ
from app.price_limits import limit_price, price_limit_pct

COMMISSION_PCT = 0.00025
STAMP_TAX_PCT = 0.0005
NORMAL_SLIPPAGE_BPS = 5.0
DEFAULT_STOP_SLIPPAGE_BPS = 25.0
FEE = COMMISSION_PCT + NORMAL_SLIPPAGE_BPS / 10000.0
TRACK_LABELS = {
    "mainline": "主线生态位轨",
    "gem_washout": "创业板首板洗盘轨",
    "slow_climb": "趋势慢爬轨",
}
POOL_LABELS = {
    "A": "A 进攻",
    "B": "B 低吸",
    "C": "C 观察",
    "W": "W 创业板洗盘",
    "S": "S 趋势慢爬",
}
SUPPORT_RATIOS = {
    "ma10": "distance_ma10",
    "bull_bear_line": "distance_bull_bear",
    "ma5": "distance_ma5",
    "ma20": "distance_ma20",
}


def compact_sample(record):
    """Keep only the archival facts used for entry pricing and group membership."""
    obs = record.get("observation") or {}
    values = obs.get("values") or {}
    dip = obs.get("dip") or {}
    wave = obs.get("wave") or {}
    return {key: record.get(key) for key in ("symbol", "name", "regime", "selected")} | {
        "observation": {
            "track": obs.get("track") or "mainline",
            "pool": obs.get("pool"), "niche": obs.get("niche"), "next_day_plan": obs.get("next_day_plan"),
            "attack": {k: value for k, value in (obs.get("attack") or {}).items() if k in ("grade", "minute_coverage")},
            "slow_climb": {k: value for k, value in (obs.get("slow_climb") or {}).items() if k in ("grade", "slope", "r2")} if obs.get("slow_climb") else None,
            "gem_washout": {k: value for k, value in (obs.get("gem_washout") or {}).items() if k in ("purity_score", "vol_ratio_d1")} if obs.get("gem_washout") else None,
            "board": obs.get("board"),
            "values": {key: values.get(key) for key in (*SUPPORT_RATIOS, *SUPPORT_RATIOS.values())},
            "dip": {"status": dip.get("status")},
            "wave": {
                key: wave.get(key)
                for key in (
                    "current_wave_index",
                    "first_pullback_low",
                    "structure_invalidated",
                    "second_wave_started",
                    "first_pullback_active",
                )
            },
        }
    }


def benchmark_label(indexed, benchmark, day, board):
    from app.services.index_wave_regime import BENCHMARKS

    if benchmark == "resonance":
        a, b = (indexed[c].get(day) for c in BENCHMARKS)
        if not a or not b or a["regime"] != b["regime"]:
            return None
        return f"{a['regime']} · 沪{a['wave']} / 创{b['wave']}"
    code = (
        {"chinext": BENCHMARKS[1], "main": BENCHMARKS[0]}.get(board)
        if benchmark == "auto"
        else benchmark
    )
    state = indexed.get(code, {}).get(day)
    return f"{state['regime']} · {state['wave']}浪" if state else "浪态待定"


def price(row, key):
    value = row.get(key)
    return (
        value
        if isinstance(value, (float, int)) and not isinstance(value, bool) and isfinite(value) and value > 0
        else None
    )


def _is_observation_only(obs: dict) -> bool:
    pool_id = (obs.get("pool") or {}).get("id")
    if pool_id == "C":
        return True
    if pool_id == "S":
        return (obs.get("slow_climb") or {}).get("grade") != "T0"
    return False


def _clean_minute_day(
    minute_frame: pl.DataFrame | None,
    day_str: str,
    *,
    max_time: time | None = None,
) -> pl.DataFrame | None:
    """过滤指定交易日北京墙钟常规交易时段分钟K，并校验 OHLCV 有限性。"""
    required = {"datetime", "open", "high", "low", "close", "volume", "amount"}
    if minute_frame is None or minute_frame.is_empty() or not required <= set(minute_frame.columns):
        return None
    dt = pl.col("datetime")
    if minute_frame.schema["datetime"].time_zone:
        dt = dt.dt.convert_time_zone("Asia/Shanghai").dt.replace_time_zone(None)
    frame = minute_frame.with_columns(dt.alias("datetime"))
    clock = pl.col("datetime").dt.time()
    session = clock.is_between(time(9, 30), time(11, 30)) | clock.is_between(time(13, 0), time(15, 0))
    pred = (
        (pl.col("datetime").dt.date().cast(pl.String) == day_str)
        & session
        & pl.all_horizontal(
            pl.col(c).is_finite() & (pl.col(c) >= (0 if c in ("amount", "volume") else 1e-6))
            for c in required - {"datetime"}
        )
    )
    if max_time is not None:
        pred = pred & (clock <= max_time)
    return frame.filter(pred).unique("datetime").sort("datetime")


def _daily_adj_ratio(buy_bar: dict, *, adj_ratio: float | None = None) -> float | None:
    """返回当日原始价 -> as_of 前复权评价系的显式复权乘数 F(T)/F(as_of)。

    严格仅依赖当日确定的公司行为因子或显式 raw/qfq 成对字段，绝不从分钟收盘反推。
    任何显式提供但非法（None / <= 0 / NaN）的因子或原始价基准均 fail-closed 返回 None。
    """
    if adj_ratio is not None:
        return (
            float(adj_ratio)
            if isinstance(adj_ratio, (int, float))
            and not isinstance(adj_ratio, bool)
            and isfinite(adj_ratio)
            and adj_ratio > 0
            else None
        )
    for key in ("adj_ratio", "adj_factor"):
        if key in buy_bar:
            return price(buy_bar, key)
    if "raw_open" in buy_bar:
        o_qfq, o_raw = price(buy_bar, "open"), price(buy_bar, "raw_open")
        return (o_qfq / o_raw) if (o_qfq and o_raw) else None
    if "raw_close" in buy_bar:
        c_qfq, c_raw = price(buy_bar, "close"), price(buy_bar, "raw_close")
        return (c_qfq / c_raw) if (c_qfq and c_raw) else None
    h_qfq, h_raw = price(buy_bar, "high"), price(buy_bar, "raw_high")
    l_qfq, l_raw = price(buy_bar, "low"), price(buy_bar, "raw_low")
    if h_qfq and h_raw and l_qfq and l_raw:
        r_hi, r_lo = h_qfq / h_raw, l_qfq / l_raw
        if abs(r_hi / r_lo - 1.0) <= 1e-6:
            return r_hi
    return None


def _verified_opening_minute_price(frame: pl.DataFrame) -> float | None:
    """仅当首根有效分钟K确为官方开盘分钟（09:30 或终点标签 09:31）时返回其开盘价。"""
    if frame.is_empty() or not {"datetime", "open"} <= set(frame.columns):
        return None
    dt_dtype = frame.schema["datetime"]
    if not isinstance(dt_dtype, pl.Datetime):
        return None
    dt_series = frame["datetime"]
    if dt_dtype.time_zone is not None:
        dt_series = dt_series.dt.convert_time_zone("Asia/Shanghai").dt.replace_time_zone(None)
    first_idx = dt_series.arg_min()
    if first_idx is None:
        return None
    first_dt = dt_series[first_idx]
    if not isinstance(first_dt, datetime):
        return None
    first_t = first_dt.time()
    if first_t == time(9, 30):
        pass
    elif first_t == time(9, 31):
        # 起点标签（09:30..11:29, 13:00..14:59）含 13:00 且无 11:30/15:00；
        # 若首根为 09:31 却呈起点标签特征，说明缺失 09:30 开盘根，不可用作开盘锚点。
        times = dt_series.dt.time()
        last_dt = dt_series.max()
        has_1300 = bool((times == time(13, 0)).any())
        has_end_marker = bool(((times == time(11, 30)) | (times == time(15, 0))).any())
        if has_1300 or (
            isinstance(last_dt, datetime) and last_dt.time() >= time(11, 30) and not has_end_marker
        ):
            return None
    else:
        return None
    min_open_raw = frame["open"][first_idx]
    return (
        float(min_open_raw)
        if isinstance(min_open_raw, (int, float))
        and not isinstance(min_open_raw, bool)
        and isfinite(min_open_raw)
        and min_open_raw > 0
        else None
    )


def _resolve_minute_scale(
    frame: pl.DataFrame,
    buy_bar: dict,
    minute_basis: str = "auto",
    *,
    adj_ratio: float | None = None,
) -> float | None:
    """将分钟K价零穿越折算至 as_of 前复权评价系，无法确定价格基准时 fail-closed 返回 None。

    严禁使用 buy_close / last_min_close 反推比例，避免将 15:00 收盘信息反向注入盘中执行；
    未标记 .raw_basis（minute_basis="auto"）时仅允许以经核验的官方开盘分钟作为锚点。
    """
    if minute_basis == "qfq":
        return 1.0
    if minute_basis not in ("raw", "auto"):
        return None
    qfq_ratio = _daily_adj_ratio(buy_bar, adj_ratio=adj_ratio)
    if qfq_ratio is None:
        return None
    if minute_basis == "raw":
        return qfq_ratio

    bar_open = price(buy_bar, "open")
    min_open = _verified_opening_minute_price(frame)
    if bar_open is None or min_open is None:
        return None
    if abs(qfq_ratio - 1.0) <= 1e-6:
        if abs(min_open / bar_open - 1.0) > 0.15:
            return None
        return 1.0
    err_qfq = abs(min_open / bar_open - 1.0)
    err_raw = abs((min_open * qfq_ratio) / bar_open - 1.0)
    if err_qfq == err_raw or min(err_qfq, err_raw) > 0.05:
        return None
    return qfq_ratio if err_raw < err_qfq else 1.0


def confirm_intraday_5m_entry(
    minute_frame: pl.DataFrame | None,
    symbol: str,
    buy_day: str,
    day_close: float,
    buy_bar: dict | float | None = None,
    *,
    minute_basis: str = "auto",
    adj_ratio: float | None = None,
) -> tuple[str, float | None]:
    """按 evening_attack_5m 契约在 D+1 分钟K 中匹配首次 5 分钟弱转强触发价。"""
    from app.strategy.intraday_features import build_feature_frame

    frame = _clean_minute_day(minute_frame, buy_day)
    if frame is None or len(frame) < 216:
        return "分钟数据不足", None
    bar_dict = buy_bar if isinstance(buy_bar, dict) else {}
    scale = _resolve_minute_scale(frame, bar_dict, minute_basis, adj_ratio=adj_ratio)
    if scale is None:
        return "分钟价格基准未知", None
    prev_close_minute_basis = day_close / scale
    if "symbol" not in frame.columns:
        frame = frame.with_columns(pl.lit(symbol).alias("symbol"))
    feats = build_feature_frame(frame, prev_close={symbol: prev_close_minute_basis})
    hits = feats.with_row_index("_idx").filter(
        (pl.col("_idx") >= 4)
        & (pl.col("vol_ratio_5m_today") >= 2.0)
        & (pl.col("price") > pl.col("vwap"))
        & (pl.col("pct_vs_prev_close") > 0.0)
    )
    if hits.is_empty():
        return "盘中未确认过滤", None
    trigger_price = hits["price"][0]
    if not isinstance(trigger_price, (int, float)) or not isfinite(trigger_price) or trigger_price <= 0:
        return "盘中未确认过滤", None
    return "已成交", float(trigger_price) * scale


def _confirm_intraday_dip_5m_backtest(
    minute_frame: pl.DataFrame | None,
    symbol: str,
    buy_day: str,
    line: float,
    adj_stop: float | None,
    buy_bar: dict,
    *,
    minute_basis: str = "auto",
    adj_ratio: float | None = None,
) -> tuple[str, float | None]:
    """复用 intraday_features.confirm_intraday_dip_5m_entry 匹配低吸 5m 右侧首触发价。"""
    from app.strategy.intraday_features import build_feature_frame, confirm_intraday_dip_5m_entry

    frame = _clean_minute_day(minute_frame, buy_day)
    if frame is None or len(frame) < 216:
        return "分钟数据不足", None
    scale = _resolve_minute_scale(frame, buy_bar, minute_basis, adj_ratio=adj_ratio)
    if scale is None:
        return "分钟价格基准未知", None
    support_m = line / scale
    stop_m = (adj_stop / scale) if adj_stop is not None else (support_m * 0.93)
    if "symbol" not in frame.columns:
        frame = frame.with_columns(pl.lit(symbol).alias("symbol"))
    feats = build_feature_frame(frame)
    hit = confirm_intraday_dip_5m_entry(feats, support_m, stop_m)
    if hit is None:
        return "盘中低吸未确认", None
    return "已成交", float(hit["price"]) * scale


def _confirm_tail_1430_pullback_backtest(
    minute_frame: pl.DataFrame | None,
    symbol: str,
    buy_day: str,
    line: float,
    adj_stop: float | None,
    buy_bar: dict,
    *,
    slot_1430: dict | None = None,
    minute_basis: str = "auto",
    adj_ratio: float | None = None,
) -> tuple[str, float | None]:
    """B / S(T0) 在 D+1 14:30 的尾盘先手确认（优先实盘 1430 槽，否则严格消费 <=14:30 分钟K）。"""
    from app.strategy.intraday_features import confirm_tail_1430_pullback_entry

    if slot_1430 is not None:
        payload = slot_1430.get("payload") or {}
        if payload.get("open_allowed") is False:
            return "14:30门控未开仓", None
        hit = next(
            (c for c in (payload.get("pullback_candidates") or ()) if c.get("symbol") == symbol),
            None,
        )
        if hit is None:
            return "14:30尾盘未确认", None
        p_raw = price(hit, "price")
        if p_raw is None:
            return "14:30尾盘未确认", None
        qfq_ratio = _daily_adj_ratio(buy_bar, adj_ratio=adj_ratio)
        if qfq_ratio is None:
            return "行情待核实", None
        return "已成交", p_raw * qfq_ratio

    frame = _clean_minute_day(minute_frame, buy_day, max_time=time(14, 30))
    if frame is None or len(frame) < 180:
        return "分钟数据不足", None
    scale = _resolve_minute_scale(frame, buy_bar, minute_basis, adj_ratio=adj_ratio)
    if scale is None:
        return "分钟价格基准未知", None
    p_1430 = float(frame["close"][-1]) * scale
    hi_1430 = float(frame["high"].max()) * scale
    lo_1430 = float(frame["low"].min()) * scale
    vol = float(frame["volume"].sum())
    amt = float(frame["amount"].sum())
    vwap_1430 = (amt / (vol * 100.0) * scale) if (vol > 0 and amt > 0) else None
    stop_eff = adj_stop if adj_stop is not None else (line * 0.93)
    if confirm_tail_1430_pullback_entry(p_1430, hi_1430, lo_1430, vwap_1430, line, stop_eff):
        return "已成交", p_1430
    return "14:30尾盘未确认", None


def _is_locked_limit_down(bar: dict) -> bool:
    rh, rl = price(bar, "raw_high"), price(bar, "raw_low")
    return rh is not None and rl is not None and rh == rl and bar.get("signal_limit_down") is True


def _limit_down_qfq(
    symbol: str,
    days: list[str],
    bars: list[dict],
    halts: set[tuple[str, str]],
    idx: int,
) -> float | None:
    """由前一有效交易日除权参考前收结合板块涨跌幅限制算得当日跌停价，再按当日复权比折入前复权系。"""
    bar = bars[idx]
    if bar.get("no_limit") is True or bar.get("is_no_limit") is True:
        return None
    c_qfq, c_raw = price(bar, "close"), price(bar, "raw_close")
    if not (c_qfq and c_raw):
        return None
    prev_bar = None
    for j in range(idx - 1, -1, -1):
        if (symbol, days[j]) in halts:
            continue
        cand = bars[j]
        if price(cand, "raw_close") is not None or price(cand, "close") is not None:
            prev_bar = cand
            break
    if prev_bar is None:
        return None
    prev_qfq = price(prev_bar, "close")
    prev_raw = price(prev_bar, "raw_close")
    if prev_qfq is not None:
        # 用前日 qfq 折算至当日 raw 口径：平日常态等价于 prev_raw，除权日精确等于除权参考价
        prev_ref_raw = prev_qfq * (c_raw / c_qfq)
    elif prev_raw is not None:
        prev_ref_raw = prev_raw
    else:
        return None
    lp_pct = price_limit_pct(symbol, date.fromisoformat(days[idx]), is_risk_warning=bool(bar.get("is_st")))
    ld_raw = limit_price(prev_ref_raw, lp_pct, up=False)
    return ld_raw * (c_qfq / c_raw)


def _resolve_stop_exit(
    symbol: str,
    days: list[str],
    bars: list[dict],
    halts: set[tuple[str, str]],
    *,
    entry_idx: int,
    window_start_idx: int,
    fill: float,
    adj_stop: float,
    as_of: str,
    buy_cost_mult: float,
    commission_pct: float,
    stamp_tax_pct: float,
    normal_slippage_bps: float,
    stop_slippage_bps: float,
) -> dict | None:
    """扫描评价窗口首次破止损日，跨停牌与一字跌停追索至最远 entry_idx + 14。"""
    trigger_idx = None
    max_eval_idx = min(len(days) - 1, window_start_idx + 4)
    for idx in range(window_start_idx, max_eval_idx + 1):
        target = days[idx]
        if target > as_of:
            break
        if (symbol, target) in halts:
            continue
        bar_low = price(bars[idx], "low")
        if bar_low is not None and bar_low < adj_stop - 1e-10:
            trigger_idx = idx
            break
    if trigger_idx is None:
        return None

    max_search_idx = min(len(days) - 1, entry_idx + 14)
    effective_slip_bps = max(float(stop_slippage_bps), float(normal_slippage_bps))
    sell_tax_mult = 1.0 - commission_pct - stamp_tax_pct
    last_known_close = None
    last_checked_idx = trigger_idx
    for idx in range(trigger_idx, max_search_idx + 1):
        target = days[idx]
        if target > as_of:
            break
        last_checked_idx = idx
        is_halted = (symbol, target) in halts
        bar = bars[idx]
        if not is_halted:
            c_val = price(bar, "close")
            if c_val is not None:
                last_known_close = c_val
        if is_halted or _is_locked_limit_down(bar):
            continue
        bar_open = price(bar, "open")
        if bar_open is None:
            continue
        deferred = idx - trigger_idx
        stop_base = min(bar_open, adj_stop) if deferred == 0 else bar_open
        slipped = stop_base * (1.0 - effective_slip_bps / 10000.0)
        ld_floor = _limit_down_qfq(symbol, days, bars, halts, idx)
        if ld_floor is not None:
            slipped = max(ld_floor, slipped)
        net_exit = slipped * sell_tax_mult
        return {
            "trigger_idx": trigger_idx,
            "stopped_on": target,
            "stop_deferred_days": deferred,
            "stopped_net": net_exit / (fill * buy_cost_mult) - 1.0,
            "exit_price": slipped,
            "unresolved_locked": False,
        }

    # 追索至 as_of 或窗口末尾仍停牌/一字跌停未开板：按最后已知跌停收盘价扣费暂计浮亏
    if last_known_close is None:
        for j in range(trigger_idx, -1, -1):
            c_val = price(bars[j], "close")
            if c_val is not None:
                last_known_close = c_val
                break
    tentative_net = (
        last_known_close * sell_tax_mult / (fill * buy_cost_mult) - 1.0
        if last_known_close is not None
        else None
    )
    return {
        "trigger_idx": trigger_idx,
        "stopped_on": None,
        "stop_deferred_days": last_checked_idx - trigger_idx,
        "stopped_net": tentative_net,
        "exit_price": last_known_close,
        "unresolved_locked": True,
    }


def evaluate_sample(
    record,
    days,
    prices,
    halts,
    *,
    basis,
    support,
    gap_min,
    gap_max,
    as_of,
    published_at=None,
    stop_exit=False,
    a_entry="next_open",
    dip_entry="intraday_dip_5m",
    stop_slippage_bps=DEFAULT_STOP_SLIPPAGE_BPS,
    commission_pct=COMMISSION_PCT,
    stamp_tax_pct=STAMP_TAX_PCT,
    normal_slippage_bps=NORMAL_SLIPPAGE_BPS,
    minute_frame=None,
    slot_1430=None,
    minute_basis="auto",
    preset_entry=None,
):
    """days[0] is D. Missing bars never advance the target or substitute another fill."""
    obs = record.get("observation") or {}
    values = obs.get("values") or {}
    wave = obs.get("wave") or {}
    pool_id = (obs.get("pool") or {}).get("id")
    observation_only = _is_observation_only(obs)
    use_plan_support = basis == "auto" or support == "either"
    if preset_entry is not None:
        basis = "tail_1430"
    elif observation_only or basis == "auto":
        if observation_only:
            basis = "report_close"
        elif pool_id == "A":
            basis = a_entry
        elif pool_id in ("B", "W", "S"):
            basis = dip_entry
        else:
            basis = "report_close"

    symbol = record["symbol"]
    bars = [prices.get((symbol, d), {}) for d in days]
    day_close = price(bars[0], "close")
    buy_day = days[1] if len(days) > 1 else None
    buy = bars[1] if len(days) > 1 else {}
    opening = price(buy, "open") if price(buy, "close") else None
    raw_high = price(buy, "raw_high")
    locked = raw_high is not None and raw_high == price(buy, "raw_low")
    status = "已成交"
    fill = gap = touched = None

    if preset_entry is not None:
        entry_idx = int(preset_entry.get("entry_idx", 0))
        window_start_idx = entry_idx + 1
        entry_date = days[entry_idx] if entry_idx < len(days) else None
        access = "可买"
    else:
        entry_idx = 0 if basis == "report_close" else 1
        window_start_idx = 2
        entry_date = days[0] if basis == "report_close" else buy_day
        if not buy_day or buy_day > as_of:
            access = "未到买入日"
        elif (symbol, buy_day) in halts:
            access = "停牌"
        elif locked and buy.get("signal_limit_up"):
            access = "一字涨停"
        elif (
            not opening
            or not day_close
            or not raw_high
            or not price(buy, "raw_low")
            or (locked and buy.get("signal_limit_up") is None)
        ):
            access = "行情待核实"
        else:
            access = "可买"
            gap = opening / day_close - 1

    # D 日归档的均线、L1 与 D 收盘同一复权基准；用无量纲距离转入本次评价基准。
    ratios = {
        "ma10": values.get("distance_ma10"),
        "bull_bear_line": values.get("distance_bull_bear"),
    }
    supports = ratios.values() if support == "either" else [ratios[support]]
    line = max(
        (
            day_close / (1 + dist)
            for dist in supports
            if day_close and dist is not None and dist > -1
        ),
        default=None,
    )
    plan = obs.get("next_day_plan") or {}
    if use_plan_support and day_close and price(plan, "support_price") and price(plan, "basis_close"):
        line = day_close * (plan["support_price"] / plan["basis_close"])
    adj_stop = (
        day_close * (plan["stop_price"] / plan["basis_close"])
        if day_close and price(plan, "stop_price") and price(plan, "basis_close")
        else None
    )
    archived_close = next(
        (
            values[key] * (1 + values[ratio])
            for key, ratio in SUPPORT_RATIOS.items()
            if price(values, key) and values.get(ratio) is not None
        ),
        None,
    )
    l1 = price(wave.get("first_pullback_low") or {}, "price")
    defense = l1 * day_close / archived_close if l1 and day_close and archived_close else None

    if preset_entry is not None:
        preset_status = preset_entry.get("status") or "已成交"
        if preset_status != "已成交":
            status = preset_status
        else:
            d_bar = bars[entry_idx] if entry_idx < len(bars) else {}
            d_qfq = price(d_bar, "close")
            qfq_ratio = _daily_adj_ratio(d_bar)
            raw_fill = price(preset_entry, "raw_fill")
            if raw_fill is None or d_qfq is None or qfq_ratio is None:
                status = "行情待核实"
            else:
                fill = raw_fill * qfq_ratio
                raw_stop = price(preset_entry, "raw_stop")
                if raw_stop is not None:
                    adj_stop = raw_stop * qfq_ratio
                status = "已成交"
                touched = True
    elif basis == "report_close":
        fill = day_close
        status = ("观察样本" if observation_only else "收盘观察") if fill else "行情待核实"
    elif access != "可买":
        status = access
    elif published_at and published_at >= buy_day + "T09:30:00":
        status = "开盘时尚未定稿"
    elif basis == "next_open":
        if gap_min - 1e-10 <= gap <= gap_max + 1e-10:
            fill = opening
        else:
            status = "开盘过滤"
    elif basis == "intraday_5m_confirm":
        if gap_min - 1e-10 <= gap <= gap_max + 1e-10:
            status, fill = confirm_intraday_5m_entry(
                minute_frame, symbol, buy_day, day_close, buy, minute_basis=minute_basis,
            )
        else:
            status = "开盘过滤"
    elif basis == "intraday_dip_5m":
        if locked and buy.get("signal_limit_down"):
            status = "一字跌停过滤"
        elif adj_stop is not None and opening < adj_stop - 1e-10:
            status = "低开破止损过滤"
        elif gap is not None and gap > 0.03 + 1e-10:
            status = "大幅高开防追高过滤"
        elif not line:
            status = "支撑待核实"
        else:
            status, fill = _confirm_intraday_dip_5m_backtest(
                minute_frame, symbol, buy_day, line, adj_stop, buy, minute_basis=minute_basis,
            )
            if fill is not None:
                touched = True
    elif basis == "tail_1430":
        if locked and buy.get("signal_limit_down"):
            status = "一字跌停过滤"
        elif not line:
            status = "支撑待核实"
        else:
            status, fill = _confirm_tail_1430_pullback_backtest(
                minute_frame, symbol, buy_day, line, adj_stop, buy,
                slot_1430=slot_1430, minute_basis=minute_basis,
            )
            if fill is not None:
                touched = True
    elif line and price(buy, "low"):
        if locked and buy.get("signal_limit_down"):
            status = "一字跌停过滤"
        elif adj_stop is not None and opening < adj_stop - 1e-10:
            status = "低开破止损过滤"
        else:
            touched = buy["low"] <= line
            if touched:
                fill = min(opening, line)
            else:
                status = "未触达"
    else:
        status = "支撑待核实"

    buy_cost_mult = 1.0 + commission_pct + normal_slippage_bps / 10000.0
    sell_close_mult = 1.0 - commission_pct - stamp_tax_pct - normal_slippage_bps / 10000.0
    use_stop_exit = bool(stop_exit and fill and adj_stop is not None and basis != "report_close")
    stop_info = (
        _resolve_stop_exit(
            symbol, days, bars, halts,
            entry_idx=entry_idx,
            window_start_idx=window_start_idx,
            fill=fill,
            adj_stop=adj_stop,
            as_of=as_of,
            buy_cost_mult=buy_cost_mult,
            commission_pct=commission_pct,
            stamp_tax_pct=stamp_tax_pct,
            normal_slippage_bps=normal_slippage_bps,
            stop_slippage_bps=stop_slippage_bps,
        )
        if use_stop_exit
        else None
    )

    outcomes = []
    peak = None
    missing_high = False
    stopped_on = stop_info["stopped_on"] if stop_info else None
    stop_deferred_days = stop_info["stop_deferred_days"] if stop_info else None
    trigger_idx = stop_info["trigger_idx"] if stop_info else None
    for n in range(1, 6):
        idx = window_start_idx + n - 1
        target = days[idx] if idx < len(days) else None
        bar = bars[idx] if idx < len(bars) else {}
        close, high = price(bar, "close"), price(bar, "high")
        bar_open, bar_low = price(bar, "open"), price(bar, "low")
        halted = (symbol, target) in halts
        net = hit = broken = None
        state = "未到期"
        if stop_info is not None and trigger_idx is not None and idx >= trigger_idx:
            if fill and target and target <= as_of:
                if stop_info["unresolved_locked"]:
                    state = "跌停锁死未开板"
                else:
                    state = "止损离场" if idx == trigger_idx else "已止损"
                net = stop_info["stopped_net"]
                if defense and stop_info["exit_price"] is not None:
                    broken = stop_info["exit_price"] < defense
                if peak and peak >= fill * 1.05 - 1e-10:
                    hit = True
                elif not missing_high:
                    hit = False
        else:
            missing_high |= (not high or not close) and not halted
            if high and close:
                peak = max(peak or high, high)
            if fill and target and target <= as_of:
                if use_stop_exit and not halted and close and (bar_low is None or bar_open is None):
                    state = "行情待核实"
                else:
                    state = "停牌" if halted else "可评价" if close else "行情待核实"
                    if close and not halted:
                        net = close * sell_close_mult / (fill * buy_cost_mult) - 1.0
                        broken = close < defense if defense else None
                if peak and peak >= fill * 1.05 - 1e-10:
                    hit = True
                elif not missing_high:
                    hit = False
        outcomes.append(
            {
                "n": n,
                "date": target,
                "status": status if not fill else state,
                "net": net,
                "hit": hit,
                "broken": broken,
            }
        )
    return {
        "entry_basis": basis,
        "entry_date": entry_date,
        "entry": fill,
        "access": access,
        "status": status,
        "gap": gap,
        "touch": touched,
        "stopped_on": stopped_on,
        "stop_deferred_days": stop_deferred_days,
        "windows": outcomes,
    }


def _ratio(values):
    return sum(values) / len(values) if values else None


def summarize(samples):
    groups = defaultdict(list)
    for sample in samples:
        groups[sample["group"]].append(sample)
    summary = []
    for group, members in sorted(groups.items()):
        touch = [s["touch"] for s in members if s["touch"] is not None]
        windows = []
        for i in range(5):
            rows = [s["windows"][i] for s in members]
            nets = [r["net"] for r in rows if r["net"] is not None]
            positive, negative = [r for r in nets if r > 0], [-r for r in nets if r < 0]
            hits = [r["hit"] for r in rows if r["hit"] is not None]
            breaks = [r["broken"] for r in rows if r["broken"] is not None]
            status_counts = dict(Counter(r["status"] for r in rows if r.get("status")))
            windows.append(
                {
                    "n": i + 1,
                    "evaluated": len(nets),
                    "win": _ratio([r > 0 for r in nets]),
                    "hit": _ratio(hits),
                    "hit_count": len(hits),
                    "loss": _ratio([r <= -0.05 for r in nets]),
                    "broken": _ratio(breaks),
                    "defense_count": len(breaks),
                    "median": median(nets) if nets else None,
                    "odds": median(positive) / median(negative) if positive and negative else None,
                    "locked_limit_down_count": status_counts.get("跌停锁死未开板", 0),
                    "status_counts": status_counts,
                }
            )
        summary.append(
            {
                "group": group,
                "count": len(members),
                "touch": _ratio(touch),
                "touch_count": len(touch),
                "windows": windows,
            }
        )
    return summary


def sample_group(dimension, record, market, state, appearance):
    obs = record.get("observation") or {}
    wave = obs.get("wave") or {}
    dip = obs.get("dip") or {}
    if dimension == "wave":
        return state
    if dimension == "emotion":
        from app.services.market_phase import PHASE_LABELS

        classification = (
            (market.get("sentiment") or {}).get("classification")
            or market.get("classification")
            or {}
        )
        return (
            state
            + " · "
            + PHASE_LABELS.get(market.get("phase") or classification.get("phase"), "阶段待定")
        )
    if dimension == "dip":
        return {"none": "无低吸点", "partial": "部分符合", "full": "完全符合"}.get(dip.get("status"), "未知")
    if dimension == "pool":
        pool_id = (obs.get("pool") or {}).get("id")
        if pool_id == "S":
            return "S 趋势慢爬(T0)" if (obs.get("slow_climb") or {}).get("grade") == "T0" else "S 观察(T1/T2)"
        return POOL_LABELS.get(pool_id, "未知")
    if dimension == "track":
        return TRACK_LABELS.get(obs.get("track") or "mainline", "未知")
    if dimension == "niche":
        return (obs.get("niche") or {}).get("label", "未知")
    if dimension == "appearance":
        if wave.get("structure_invalidated"):
            phase = "结构失效"
        elif wave.get("second_wave_started"):
            phase = "二波启动"
        elif wave.get("first_pullback_active"):
            phase = "首波回调"
        else:
            phase = (
                f"第{wave['current_wave_index']}波"
                if wave.get("current_wave_index")
                else "波次待定"
            )
        return appearance + " · " + phase
    return "未知"


def _extract_w_tail_1430_for_day(
    root,
    repo,
    day: str,
    pos: int,
    calendar: list[str],
    *,
    prev_item: dict | None,
    st_symbols: set[str],
    name_map: dict[str, str],
) -> list[tuple[str, dict]]:
    """独立按交易日 D 抽取 14:30 W 轨候选（优先实盘 1430 槽，否则严格因果聚合 <=14:30 分钟K）。"""
    from app.services import (
        evening_report_gem_washout,
        evening_report_intraday,
        evening_report_mindset,
        market_eye,
    )

    slot_1430 = evening_report_intraday.load_intraday_slot(root, day, "1430")
    if slot_1430 is not None:
        payload = slot_1430.get("payload") or {}
        if payload.get("open_allowed") is False:
            return []
        return [("已成交", hit) for hit in (payload.get("gem_washout_candidates") or ())]

    # 无 1430 快照：因果顺序读取 D 0925 槽 -> 回退 D-1 收盘心法，绝不借用 D 15:00 收盘心法
    slot_0925 = evening_report_intraday.load_intraday_slot(root, day, "0925")
    dec = slot_0925.get("decision") if isinstance(slot_0925, dict) else None
    if not isinstance(dec, dict) and isinstance(prev_item, dict):
        dec = prev_item.get("regime_route") or prev_item.get("mindset_decision")
    if not isinstance(dec, dict) and pos >= 1:
        prev_eye = market_eye.load_snapshot(root, calendar[pos - 1], "close")
        if isinstance(prev_eye, dict):
            dec = evening_report_mindset.evaluate_mindset(
                prev_eye,
                limit_up_median_20d=(prev_eye.get("sentiment") or {}).get("limit_up_median_20d"),
            )
    if not (
        isinstance(dec, dict)
        and dec.get("pre_ok") is not False
        and not dec.get("no_open")
        and (dec.get("open_tracks") or {}).get("gem_washout")
    ):
        return []

    prior_days = calendar[max(0, pos - 65) : pos]
    if len(prior_days) < 22:
        return []
    mainline_excluded = {
        rec["symbol"]
        for rec in (prev_item or {}).get("records", [])
        if rec.get("selected") and ((rec.get("observation") or {}).get("pool") or {}).get("id") in ("A", "B", "C")
    }
    prev_lu, _, d1_rows = evening_report_intraday._prev_limit_context(repo, root, prior_days[-3:], st_symbols)
    gem_candidates = [
        s
        for s in sorted(prev_lu)
        if evening_report_gem_washout.GEM_RE.match(s)
        and s not in mainline_excluded
        and s not in st_symbols
        and (d1_rows.get(s) or {}).get("consecutive_limit_ups") == 1
    ]
    if not gem_candidates:
        return []

    day_obj = date.fromisoformat(day)
    m_df = repo.get_minute_batch(gem_candidates, day_obj, adjust=False)
    by_sym: dict[str, pl.DataFrame] = {}
    if m_df is not None and not m_df.is_empty() and {"symbol", "datetime"} <= set(m_df.columns):
        for (sym,), sub in m_df.partition_by("symbol", as_dict=True).items():
            cleaned = _clean_minute_day(sub, day, max_time=time(14, 30))
            if cleaned is not None and len(cleaned) >= 180:
                by_sym[sym] = cleaned

    missing_results: list[tuple[str, dict]] = []
    ready_syms: list[str] = []
    for sym in gem_candidates:
        if sym not in by_sym:
            missing_results.append((
                "分钟数据不足",
                {"symbol": sym, "name": name_map.get(sym) or sym, "track": "gem_washout"},
            ))
        else:
            ready_syms.append(sym)
    if not ready_syms:
        return missing_results

    ma_dates = [date.fromisoformat(d) for d in prior_days[-4:]]
    ma_df = evening_report_intraday._scan_formal_enriched(
        repo, root, ma_dates, symbols=ready_syms, columns=["symbol", "date", "close", "raw_close", "quote_ts"],
    )
    prior_closes: dict[str, list[float]] = defaultdict(list)
    if not ma_df.is_empty():
        for r in ma_df.sort(["symbol", "date"]).iter_rows(named=True):
            c_val = price(r, "close")
            if c_val is not None:
                prior_closes[r["symbol"]].append(c_val)
    d_enr = evening_report_intraday._scan_formal_enriched(
        repo, root, [day_obj], symbols=ready_syms, columns=["symbol", "date", "close", "raw_close", "quote_ts"],
    )
    d_qfq_ratio: dict[str, float] = {}
    if not d_enr.is_empty():
        for r in d_enr.iter_rows(named=True):
            cq, cr = price(r, "close"), price(r, "raw_close")
            if cq and cr:
                d_qfq_ratio[r["symbol"]] = cq / cr

    live_map: dict[str, dict] = {}
    for sym in ready_syms:
        frame = by_sym[sym]
        d1 = d1_rows.get(sym) or {}
        d1_cq, d1_cr = price(d1, "close"), price(d1, "raw_close")
        qfq_ratio = d_qfq_ratio.get(sym) or ((d1_cq / d1_cr) if (d1_cq and d1_cr) else None)
        if qfq_ratio is None:
            missing_results.append((
                "分钟价格基准未知",
                {"symbol": sym, "name": name_map.get(sym) or sym, "track": "gem_washout"},
            ))
            continue
        p_raw = float(frame["close"][-1])
        h_raw = float(frame["high"].max())
        l_raw = float(frame["low"].min())
        cum_vol = float(frame["volume"].sum())
        cum_amt = float(frame["amount"].sum())
        vwap_raw = (cum_amt / (cum_vol * 100.0)) if (cum_vol > 0 and cum_amt > 0) else None
        p_qfq = p_raw * qfq_ratio
        prev4 = prior_closes.get(sym, [])
        ma5_1430 = (sum(prev4[-4:]) + p_qfq) / 5.0 if len(prev4) >= 4 else None
        live_map[sym] = {
            "symbol": sym,
            "name": name_map.get(sym) or sym,
            "raw_close": p_raw,
            "close": p_qfq,
            "raw_high": h_raw,
            "high": h_raw * qfq_ratio,
            "raw_low": l_raw,
            "low": l_raw * qfq_ratio,
            "prev_close": d1_cq or d1_cr,
            "ma5": ma5_1430,
            "volume": cum_vol,
            "amount": cum_amt,
            "vwap": vwap_raw,
            "change_pct": (p_qfq / d1_cq - 1.0) if (d1_cq and d1_cq > 0) else None,
        }

    hits = evening_report_intraday.select_gem_washout_1430(
        live_map,
        set(live_map),
        mainline_excluded,
        day=day_obj,
        repo=repo,
        prior_days=prior_days,
        d1_rows=d1_rows,
        st_symbols=st_symbols,
        name_map=name_map,
    )
    return [("已成交", hit) for hit in hits] + missing_results


def analyze(
    root,
    start,
    end,
    *,
    pool,
    basis,
    support,
    gap_min,
    gap_max,
    dimension,
    benchmark,
    mode,
    segment_start=None,
    segment_end=None,
    stop_exit=False,
    a_entry="next_open",
    dip_entry="intraday_dip_5m",
    stop_slippage_bps=DEFAULT_STOP_SLIPPAGE_BPS,
    pit_only=False,
    track="all",
):
    from app.services import evening_report_intraday, market_eye
    from app.services.evening_report_inputs import load_evaluation_inputs
    from app.services.evening_report_sandbox import NOTICE, sandbox_path
    from app.services.evening_report_store import EveningReportStore, is_live_original, read_json
    from app.services.index_wave_regime import closed_through, index_history
    from app.services.minute_adjust import minute_basis_is_raw
    from app.services.trading_day import calendar_status
    from app.tickflow.repository import DataStore, KlineRepository

    as_of = closed_through()
    calendar = calendar_status(root).get("days", [])
    indices = index_history(root, start, end)
    indexed = {code: {r["date"]: r[mode] for r in rows} for code, rows in indices.items()}
    store = EveningReportStore(root)

    def report(day):
        if pool == "sandbox":
            from app.services.evening_report_rules import SELECTION_POLICY_VERSION
            snapshot = read_json(sandbox_path(root, day))
            return snapshot if snapshot and snapshot.get("selection_policy_version") == SELECTION_POLICY_VERSION else None
        item = store.get(day)
        return item if item and is_live_original(item) else None

    positions = {d: i for i, d in enumerate(calendar)}
    selected = [
        d
        for d in calendar
        if start <= d <= min(end, as_of.isoformat())
        and (not segment_start or segment_start <= d)
        and (not segment_end or d <= segment_end)
    ]
    prev = None
    if selected and positions[selected[0]]:
        prev = report(calendar[positions[selected[0]] - 1])

    independent_w_1430 = (
        dip_entry == "tail_1430"
        and basis in ("auto", "tail_1430")
        and track in ("all", "gem_washout")
    )
    repo_lazy: KlineRepository | None = None
    st_symbols_cache: set[str] | None = None
    name_map_cache: dict[str, str] | None = None

    def _get_repo():
        nonlocal repo_lazy
        if repo_lazy is None:
            repo_lazy = KlineRepository(DataStore(root))
        return repo_lazy

    candidates = []
    coverage = 0
    diagnostics = []
    exact_pit_days = lagged_pit_days = fallback_days = 0
    pit_dates: list[str] = []
    for day in selected:
        item = report(day)
        if pool == "sandbox" and item:
            if item.get("status") != "complete":
                diagnostics.append({"day": day, "reason": item.get("reason") or "旧版沙盒未核验覆盖，请重新回放"})
                item = None
            else:
                history = item.get("history_gaps", [])
                cov = item["coverage"]
                notes = []
                theme = cov.get("theme_members")
                if theme is None:
                    notes.append("旧版回放未记录题材成员覆盖，重新回放后可核验")
                elif theme["missing_member_days"]:
                    notes.append(
                        f"近 27 日有 {theme['affected_themes']}/{theme['theme_count']} 个参与排名的概念缺行情，"
                        f"缺 {theme['missing_member_days']}/{theme['expected_member_days']} 个题材成员交易日，"
                        "可能改变前五题材和名单（同股跨题材分别计数）"
                    )
                if cov["missing"]:
                    notes.append(f"{cov['universe']}覆盖 {cov['covered']}/{cov['expected']} 只")
                if item.get("price_gaps"):
                    notes.append("历史行情缺口可能影响指标和名单：" + "、".join(item["price_gaps"]))
                if history:
                    notes.append("分支历史行情资料不全：" + "、".join(history))
                if notes:
                    diagnostics.append({"day": day, "reason": "；".join(notes)})

        day_pit_ok = True
        if item:
            c_source = item.get("concept_source") if pool == "sandbox" else "point_in_time"
            c_snap = item.get("concept_snapshot_date") if pool == "sandbox" else day
            if c_source == "point_in_time":
                exact_pit_days += 1
                pit_dates.append(c_snap or day)
            elif c_source == "point_in_time_lagged":
                lagged_pit_days += 1
                pit_dates.append(c_snap or day)
            else:
                fallback_days += 1
                if pit_only:
                    day_pit_ok = False

        if item and day_pit_ok:
            coverage += 1
            seen = (
                {row["symbol"] for row in prev.get("records", []) if row.get("selected")}
                if prev and (pool == "live" or prev.get("status") == "complete")
                else None
            )
            published_at = item.get("generated_at") if pool == "live" else None
            if published_at:
                stamp = datetime.fromisoformat(published_at)
                published_at = (
                    (stamp if stamp.tzinfo else stamp.replace(tzinfo=CN_TZ))
                    .astimezone(CN_TZ)
                    .isoformat()
                )
            for row in item.get("records", []):
                if not row.get("selected"):
                    continue
                obs = row.get("observation") or {}
                row_track = obs.get("track") or "mainline"
                pool_id = (obs.get("pool") or {}).get("id")
                if independent_w_1430 and pool_id == "W":
                    continue
                if track != "all" and row_track != track:
                    continue
                symbol = row["symbol"]
                label = benchmark_label(indexed, benchmark, day, obs.get("board"))
                if label is None:
                    continue
                appearance = (
                    "前期缺报" if seen is None else "连续上榜" if symbol in seen else "本轮首次上榜"
                )
                group = sample_group(dimension, row, item.get("market") or {}, label, appearance)
                days = calendar[positions[day] : positions[day] + 16]
                candidates.append((compact_sample(row), days, group, published_at, None))

        # tail_1430 下 W 轨独立按交易日 D 抽取 14:30 点时样本，绕开 D 15:00 幸存名单与 published_at
        if independent_w_1430:
            w_day_eligible = (
                (item is not None and day_pit_ok)
                if pool == "sandbox"
                else (item is not None or evening_report_intraday.load_intraday_slot(root, day, "1430") is not None)
            )
            if w_day_eligible:
                if st_symbols_cache is None or name_map_cache is None:
                    st_symbols_cache, name_map_cache = evening_report_intraday._instrument_meta(_get_repo(), root)
                w_hits = _extract_w_tail_1430_for_day(
                    root, _get_repo(), day, positions[day], calendar,
                    prev_item=prev, st_symbols=st_symbols_cache, name_map=name_map_cache,
                )
                curr_rec_map = {
                    r["symbol"]: r for r in (item or {}).get("records", []) if r.get("selected")
                }
                prev_market = (prev or {}).get("market") or {}
                if not prev_market and positions[day] >= 1:
                    prev_eye = market_eye.load_snapshot(root, calendar[positions[day] - 1], "close")
                    if isinstance(prev_eye, dict):
                        prev_market = {"phase": (prev_eye.get("sentiment") or {}).get("phase")}
                seen_w = (
                    {row["symbol"] for row in prev.get("records", []) if row.get("selected")}
                    if prev and (pool == "live" or prev.get("status") == "complete")
                    else None
                )
                for entry_status, hit in w_hits:
                    sym = hit["symbol"]
                    label = benchmark_label(indexed, benchmark, day, "chinext")
                    if label is None:
                        continue
                    curr_rec = curr_rec_map.get(sym)
                    w_row = {
                        "symbol": sym,
                        "name": hit.get("name") or (curr_rec or {}).get("name") or sym,
                        "regime": (curr_rec or {}).get("regime"),
                        "selected": True,
                        "observation": {
                            "track": "gem_washout",
                            "pool": {"id": "W"},
                            "niche": None,
                            "board": "chinext",
                            "next_day_plan": {
                                "support_price": hit.get("support_price"),
                                "stop_price": hit.get("stop_price"),
                                "basis_close": hit.get("price"),
                            },
                            "gem_washout": {
                                "purity_score": hit.get("purity_score"),
                                "vol_ratio_d1": hit.get("vol_ratio_d1"),
                            },
                            "values": ((curr_rec or {}).get("observation") or {}).get("values") or {},
                            "dip": ((curr_rec or {}).get("observation") or {}).get("dip") or {},
                            "wave": ((curr_rec or {}).get("observation") or {}).get("wave") or {},
                        },
                    }
                    if curr_rec is not None:
                        appearance = (
                            "前期缺报" if seen_w is None else "连续上榜" if sym in seen_w else "本轮首次上榜"
                        )
                        grp_market = (item or {}).get("market") or prev_market
                        group = sample_group(dimension, w_row, grp_market, label, appearance)
                    elif dimension == "appearance" and not w_row["observation"]["wave"]:
                        group = "14:30点时 · 波次待定"
                    else:
                        group = sample_group(dimension, w_row, prev_market, label, "14:30点时")
                    days = calendar[positions[day] : positions[day] + 16]
                    preset = {
                        "entry_idx": 0,
                        "raw_fill": hit.get("price"),
                        "raw_stop": hit.get("stop_price"),
                        "status": entry_status,
                    }
                    candidates.append((compact_sample(w_row), days, group, None, preset))
        prev = item

    samples = []
    slot_1430_cache: dict[str, dict | None] = {}
    is_raw_min = minute_basis_is_raw(root)

    def _slot_1430_for(d_str: str) -> dict | None:
        if d_str not in slot_1430_cache:
            slot_1430_cache[d_str] = evening_report_intraday.load_intraday_slot(root, d_str, "1430")
        return slot_1430_cache[d_str]

    # Bound the securities × dates scan even for multi-year report intervals.
    for _, batch in groupby(candidates, key=lambda x: x[1][0][:7]):
        month = list(batch)
        dates = {day for _, sessions, _, _, _ in month for day in sessions}
        market = load_evaluation_inputs(
            root,
            as_of,
            days=dates,
            symbols={row["symbol"] for row, _, _, _, _ in month},
            include_multipliers=True,
            include_constraints=True,
        )
        multipliers = market.provenance.get("evaluation_multipliers") or {}
        prices = {}
        for r in market.prices.iter_rows(named=True):
            if r["formal"]:
                sym_k, day_k = r["symbol"], str(r["date"])
                if sym_k in multipliers and day_k in multipliers[sym_k]:
                    r["adj_ratio"] = multipliers[sym_k][day_k]
                prices[(sym_k, day_k)] = r
        halts = {(r["symbol"], str(r["date"])) for r in market.provenance["suspensions"]}
        minute_map: dict[tuple[str, str], pl.DataFrame] = {}
        need_minutes_by_day: dict[str, set[str]] = defaultdict(set)
        for row, days, _, _, preset in month:
            if preset is not None or len(days) <= 1 or days[1] > as_of.isoformat():
                continue
            obs = row["observation"]
            if _is_observation_only(obs):
                continue
            pool_id = (obs.get("pool") or {}).get("id")
            eff_basis = (
                (a_entry if pool_id == "A" else dip_entry if pool_id in ("B", "W", "S") else "report_close")
                if basis == "auto"
                else basis
            )
            if eff_basis in ("intraday_5m_confirm", "intraday_dip_5m") or (
                eff_basis == "tail_1430" and _slot_1430_for(days[1]) is None
            ):
                need_minutes_by_day[days[1]].add(row["symbol"])

        if need_minutes_by_day:
            repo = _get_repo()
            for d_str, syms_set in need_minutes_by_day.items():
                m_frame = repo.get_minute_batch(sorted(syms_set), date.fromisoformat(d_str), adjust=False)
                if not m_frame.is_empty() and {"symbol", "datetime"} <= set(m_frame.columns):
                    for (sym,), sub in m_frame.partition_by("symbol", as_dict=True).items():
                        minute_map[(sym, d_str)] = sub

        for row, days, group, published_at, preset in month:
            buy_day = days[1] if len(days) > 1 else None
            obs = row["observation"]
            pool_id = (obs.get("pool") or {}).get("id")
            eff_basis = (
                "tail_1430"
                if preset is not None
                else (
                    "report_close"
                    if _is_observation_only(obs)
                    else (a_entry if pool_id == "A" else dip_entry if pool_id in ("B", "W", "S") else "report_close")
                    if basis == "auto"
                    else basis
                )
            )
            use_slot_1430 = eff_basis == "tail_1430" and preset is None and buy_day is not None
            m_frame_for_sample = minute_map.get((row["symbol"], buy_day)) if buy_day else None
            result = evaluate_sample(
                row,
                days,
                prices,
                halts,
                basis=basis,
                support=support,
                gap_min=gap_min,
                gap_max=gap_max,
                as_of=as_of.isoformat(),
                published_at=published_at,
                stop_exit=stop_exit,
                a_entry=a_entry,
                dip_entry=dip_entry,
                stop_slippage_bps=stop_slippage_bps,
                minute_frame=m_frame_for_sample,
                slot_1430=_slot_1430_for(buy_day) if use_slot_1430 else None,
                minute_basis="raw" if is_raw_min else "auto",
                preset_entry=preset,
            )
            samples.append(
                {
                    "day": days[0],
                    "symbol": row["symbol"],
                    "name": row.get("name"),
                    "group": group,
                    "track": pool_id,
                    "strategy_track": obs.get("track") or "mainline",
                    "attack_grade": (obs.get("attack") or {}).get("grade"),
                    "slow_climb_grade": (obs.get("slow_climb") or {}).get("grade"),
                    "observation_only": _is_observation_only(obs),
                    **result,
                }
            )
    include_observations = dimension == "pool" or basis == "report_close"
    grouped_samples = samples if include_observations else [s for s in samples if not s["observation_only"]]
    return {
        "pool": pool,
        "notice": NOTICE if pool == "sandbox" else "",
        "as_of": as_of.isoformat(),
        "reports": coverage,
        "concept_coverage": {
            "exact_pit_days": exact_pit_days,
            "lagged_pit_days": lagged_pit_days,
            "fallback_days": fallback_days,
            "first_pit_date": min(pit_dates) if pit_dates else None,
        },
        "diagnostics": diagnostics,
        "sessions": len(selected),
        "samples": samples,
        "groups": summarize(grouped_samples),
    }
