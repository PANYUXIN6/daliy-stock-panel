"""以晚报推荐日 D 为锚点的交易日回看，所有收益均为小数制。"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time
from itertools import groupby, pairwise
from math import isfinite
from statistics import median

import polars as pl

from app.market_time import CN_TZ

FEE = 0.0005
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
    return value if isinstance(value, (float, int)) and isfinite(value) and value > 0 else None


def _is_observation_only(obs: dict) -> bool:
    pool_id = (obs.get("pool") or {}).get("id")
    if pool_id == "C":
        return True
    if pool_id == "S":
        return (obs.get("slow_climb") or {}).get("grade") != "P1"
    return False


def confirm_intraday_5m_entry(
    minute_frame: pl.DataFrame | None,
    symbol: str,
    buy_day: str,
    day_close: float,
    buy_close: float | None,
) -> tuple[str, float | None]:
    """按 evening_attack_5m 契约在 D+1 分钟K 中匹配首次 5 分钟弱转强触发价。"""
    from app.strategy.intraday_features import build_feature_frame

    required = {"datetime", "open", "high", "low", "close", "volume", "amount"}
    if minute_frame is None or minute_frame.is_empty() or not required <= set(minute_frame.columns):
        return "分钟数据不足", None
    dt = pl.col("datetime")
    if minute_frame.schema["datetime"].time_zone:
        dt = dt.dt.convert_time_zone("Asia/Shanghai").dt.replace_time_zone(None)
    frame = minute_frame.with_columns(dt.alias("datetime"))
    clock = pl.col("datetime").dt.time()
    session = clock.is_between(time(9, 30), time(11, 30)) | clock.is_between(time(13, 0), time(15, 0))
    frame = frame.filter(
        (pl.col("datetime").dt.date().cast(pl.String) == buy_day)
        & session
        & pl.all_horizontal(
            pl.col(c).is_finite() & (pl.col(c) >= (0 if c in ("amount", "volume") else 1e-6))
            for c in required - {"datetime"}
        )
    ).unique("datetime").sort("datetime")
    if len(frame) < 216:
        return "分钟数据不足", None
    last_min_close = frame["close"][-1]
    scale = (buy_close / last_min_close) if (buy_close and last_min_close and last_min_close > 0) else 1.0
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
    minute_frame=None,
):
    """days[0] is D. Missing bars never advance the target or substitute another fill."""
    obs = record.get("observation") or {}
    values = obs.get("values") or {}
    wave = obs.get("wave") or {}
    pool_id = (obs.get("pool") or {}).get("id")
    observation_only = _is_observation_only(obs)
    use_plan_support = basis == "auto" or support == "either"
    if observation_only or basis == "auto":
        if observation_only:
            basis = "report_close"
        elif pool_id == "A":
            basis = a_entry
        elif pool_id in ("B", "W", "S"):
            basis = "support_touch"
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
    # 从开盘向下先触及较高的可用支撑，已低于该线则按开盘成交。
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

    if basis == "report_close":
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
            status, fill = confirm_intraday_5m_entry(minute_frame, symbol, buy_day, day_close, price(buy, "close"))
        else:
            status = "开盘过滤"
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

    outcomes = []
    peak = None
    missing_high = False
    stopped_net = None
    stopped_on = None
    use_stop_exit = bool(stop_exit and fill and adj_stop is not None and basis != "report_close")
    for n in range(1, 6):
        idx = n + 1
        target = days[idx] if idx < len(days) else None
        bar = bars[idx] if idx < len(bars) else {}
        close, high = price(bar, "close"), price(bar, "high")
        bar_open, bar_low = price(bar, "open"), price(bar, "low")
        halted = (symbol, target) in halts
        net = hit = broken = None
        state = "未到期"
        if stopped_net is not None:
            if fill and target and target <= as_of:
                state = "已止损"
                net = stopped_net
                if peak and peak >= fill * 1.05 - 1e-10:
                    hit = True
                elif not missing_high:
                    hit = False
        else:
            triggered_stop = (
                use_stop_exit
                and target
                and target <= as_of
                and not halted
                and bar_open is not None
                and bar_low is not None
                and bar_low < adj_stop - 1e-10
            )
            if triggered_stop:
                exit_price = min(bar_open, adj_stop)
                stopped_net = exit_price * (1 - FEE) / (fill * (1 + FEE)) - 1
                stopped_on = target
                state = "止损离场"
                net = stopped_net
                broken = exit_price < defense if defense else None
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
                            net = close * (1 - FEE) / (fill * (1 + FEE)) - 1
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
        "entry_date": days[0] if basis == "report_close" else buy_day,
        "entry": fill,
        "access": access,
        "status": status,
        "gap": gap,
        "touch": touched,
        "stopped_on": stopped_on,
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


def sample_group(dimension, record, market, state, appearance, star):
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
            return "S 趋势慢爬(P1)" if (obs.get("slow_climb") or {}).get("grade") == "P1" else "S 观察(P2/P3)"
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
    return "事前星标" if star is True else "未星标" if star is False else "星标时点未知"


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
    track="all",
):
    from app.services.evening_report_inputs import load_evaluation_inputs
    from app.services.evening_report_sandbox import NOTICE, sandbox_path
    from app.services.evening_report_start_study import is_live_original
    from app.services.evening_report_store import EveningReportStore, read_json
    from app.services.evening_report_tracking import preopen_stars
    from app.services.index_wave_regime import closed_through, index_history
    from app.services.trading_day import calendar_status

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
    next_days = dict(pairwise(calendar))
    stars = (
        preopen_stars(root, start, end, next_days) if dimension == "star" and pool == "live" else {}
    )
    prev = None
    if selected and positions[selected[0]]:
        prev = report(calendar[positions[selected[0]] - 1])
    candidates = []
    coverage = 0
    diagnostics = []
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
        if item:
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
                row_track = (row.get("observation") or {}).get("track") or "mainline"
                if track != "all" and row_track != track:
                    continue
                symbol = row["symbol"]
                label = benchmark_label(
                    indexed, benchmark, day, (row.get("observation") or {}).get("board")
                )
                if label is None:
                    continue
                appearance = (
                    "前期缺报" if seen is None else "连续上榜" if symbol in seen else "本轮首次上榜"
                )
                group = sample_group(
                    dimension,
                    row,
                    item.get("market") or {},
                    label,
                    appearance,
                    stars.get((day, symbol)),
                )
                days = calendar[positions[day] : positions[day] + 7]
                candidates.append((compact_sample(row), days, group, published_at))
        prev = item
    samples = []
    # Bound the securities × dates scan even for multi-year report intervals.
    for _, batch in groupby(candidates, key=lambda x: x[1][0][:7]):
        month = list(batch)
        dates = {day for _, sessions, _, _ in month for day in sessions}
        market = load_evaluation_inputs(
            root,
            as_of,
            days=dates,
            symbols={row["symbol"] for row, _, _, _ in month},
            include_constraints=True,
        )
        prices = {
            (r["symbol"], str(r["date"])): r
            for r in market.prices.iter_rows(named=True)
            if r["formal"]
        }
        halts = {(r["symbol"], str(r["date"])) for r in market.provenance["suspensions"]}
        minute_map: dict[tuple[str, str], pl.DataFrame] = {}
        need_minutes = [
            (row["symbol"], days[1])
            for row, days, _, _ in month
            if len(days) > 1
            and days[1] <= as_of.isoformat()
            and (
                basis == "intraday_5m_confirm"
                or (basis == "auto" and a_entry == "intraday_5m_confirm" and (row["observation"].get("pool") or {}).get("id") == "A")
            )
        ]
        if need_minutes:
            from app.tickflow.repository import DataStore, KlineRepository

            repo = KlineRepository(DataStore(root))
            m_symbols = sorted({s for s, _ in need_minutes})
            m_dates = sorted({date.fromisoformat(d) for _, d in need_minutes})
            m_frame = repo.get_minute_by_dates(m_symbols, m_dates)
            if not m_frame.is_empty() and {"symbol", "datetime"} <= set(m_frame.columns):
                with_day = m_frame.with_columns(pl.col("datetime").dt.date().cast(pl.String).alias("_day"))
                for (sym, d_str), sub in with_day.partition_by(["symbol", "_day"], as_dict=True).items():
                    minute_map[(sym, d_str)] = sub.drop("_day")
        for row, days, group, published_at in month:
            buy_day = days[1] if len(days) > 1 else None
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
                minute_frame=minute_map.get((row["symbol"], buy_day)) if buy_day else None,
            )
            obs = row["observation"]
            samples.append(
                {
                    "day": days[0],
                    "symbol": row["symbol"],
                    "name": row.get("name"),
                    "group": group,
                    "track": (obs.get("pool") or {}).get("id"),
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
        "diagnostics": diagnostics,
        "sessions": len(selected),
        "samples": samples,
        "groups": summarize(grouped_samples),
    }
