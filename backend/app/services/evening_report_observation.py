"""盘后主线选股编排。"""
from collections import defaultdict
from dataclasses import replace
from itertools import chain

import polars as pl

from app.price_limits import parse_listing_date
from app.services.evening_report_audit import annotate_audit
from app.services.evening_report_branch import rank_branches
from app.services.evening_report_dip import dip_labels
from app.services.evening_report_gem_washout import select_gem_washout
from app.services.evening_report_mindset import mindset_from_market as route
from app.services.evening_report_niche import allocate
from app.services.evening_report_rules import (
    SELECTION_POLICY_VERSION,
    ensure_str_date,
    finite,
    judgement,
)
from app.services.evening_report_slow_climb import select_slow_climb
from app.services.evening_report_tracks import assign_pools
from app.services.evening_report_values import stock_values
from app.services.evening_report_wave import VERSION as WAVE_VERSION
from app.services.evening_report_wave import compute_wave

VERSION = SELECTION_POLICY_VERSION
WAVE_VALUE_FIELDS = {
    "current_wave_index", "completed_wave_count", "first_impulse_return", "first_wave_pullback",
    "retrace_pct", "first_pullback_active", "pullback_volume_ratio", "impulse_volume_mean", "pullback_volume_mean",
}


def variable_definitions(keys, inputs) -> dict:
    formulas = {
        "change_pct": "当日收盘 / 上一实际交易日收盘 − 1（仅跨已确认停牌日）",
        "identity_score": "min(100, 20日涨停次数×18 + 当前连板数×14)",
        "space_score": "min(100, 20日涨幅 / 0.8 × 100)",
        "high_proximity": "收盘 / 最近60个市场交易日最高价",
        "acceleration_5_20": "5日涨幅 / 20日涨幅（分母>0）",
        "daily_amplitude": "(最高−最低) / 上交易日收盘",
        "intraday_drawdown": "1−收盘/最高",
        "amount_median_20d": "最近20个市场交易日成交额中位数",
        "bull_bear_line": "EMA10((H+L+C)/3), alpha=2/11, adjust=False",
        "rising_lows_3d": "L(D)>L(D−1)>L(D−2)",
        "amount_mean_5d": "近5个交易日有效成交额均值", "amount_max_5d": "近5个交易日有效成交额峰值",
        "amount_median_20d_prior": "此前20个交易日成交额中位数，至少10个有效日",
        "amount_ratio_20d": "报告日成交额 / 此前20日成交额中位数",
        "return_20d_prior": "C(D−1)/C(D−21)−1", "upper_shadow": "(原始最高−原始收盘)/原始收盘",
        "close_position": "(原始收盘−原始最低)/(原始最高−原始最低)",
        "high_10d": "含D近10个市场交易日的前复权最高价，跳过确认停牌与上市前日期",
        "pullback_10d": "1−C(D)/近10日最高价",
        "low_5d": "含D近5个市场交易日的前复权最低价，跳过确认停牌与上市前日期",
        "volume_ratio_5d": "D日成交量 / 此前5个交易日有效成交量均值，至少3日",
        "amount_ratio_fallback_5d": "上市前10个交易日，长期中位数不足时，D日额 / 此前5日有效成交额均值，至少3日",
        "low_vs_previous": "L(D)/L(D−1)−1",
        "first_wave_pullback": "1−C(D)/H1",
        "retrace_pct": "(H1−回调低点)/(H1−L0)",
        "pullback_volume_ratio": "回调区间均量/上涨段均量",
        "first_impulse_return": "H1/L0−1",
        "close_vs_open": "C(D)/O(D)−1", "atr14_pct": "ATR14/C(D)",
    }
    result = {}
    prices = {"high_10d", "low_5d", "raw_open", "raw_close", "ma5", "ma10", "ma20", "bull_bear_line", "raw_low", "raw_high", "close", "low", "previous_high", "prior_highest_close", "limit_up_price"}
    counts = {"limit_up_count_20d", "limit_up_count_5d", "consecutive_limit_ups", "current_wave_index", "completed_wave_count"}
    flags = {"rising_lows_3d", "first_pullback_active", "touched_limit_up", "one_word_limit_up", "prev_one_word_limit_up", "breakout_20d_close", "signal_limit_up"}
    for key in sorted(set(keys) - {"price_gaps", "abnormal_move"}):
        unit = ("倍" if key in {"amount_ratio_20d", "amount_ratio_fallback_5d", "volume_ratio_5d"} else "元" if key.startswith("amount") or key in prices else "分" if key.endswith("score")
                else "次" if key in counts else "布尔" if key in flags
                else "标准化成交量" if key.endswith("_volume_mean") else "小数")
        formula = formulas.get(key, "当日正式事实")
        if key.startswith("return_") and key.endswith("d"):
            formula = f"C(D)/C(D−{key[7:-1]})−1"
        elif key.startswith("distance_"):
            formula = "C(D)/对应均线−1"
        result[key] = {"unit": unit, "formula": formula, "as_of": inputs.trade_date,
                       "rule_version": VERSION, "window": key}
        if key in WAVE_VALUE_FIELDS:
            result[key]["rule_version"] = WAVE_VERSION
        if key in {"raw_open", "raw_low", "raw_high", "raw_close", "limit_up_price", "close_position", "upper_shadow", "limit_up_count_20d", "consecutive_limit_ups"}:
            result[key]["price_basis"] = "原始价格"
        elif not (key.startswith("amount") or "volume" in key or key in flags):
            result[key]["price_basis"] = "报告日基准前复权"
    return result


def apply_observation(inputs, calendar, cancel):
    day = inputs.trade_date
    str_prices = ensure_str_date(inputs.prices)
    norm_inputs = replace(inputs, prices=str_prices) if str_prices is not inputs.prices else inputs
    frame = str_prices.filter(pl.col("date").is_in(calendar))
    groups = frame.partition_by("symbol", as_dict=True)
    halts = defaultdict(set)
    for item in norm_inputs.provenance.get("suspensions", []):
        if item.get("confirmed") is True:
            halts[item["symbol"]].add(str(item["date"]))
    regime = route(norm_inputs.market, index_waves=getattr(norm_inputs, "index_waves", None))
    cancel()
    branches = rank_branches(norm_inputs, calendar, halts)
    branch_ids = [b["id"] for b in branches["top"]]
    members = set(branches["members"].filter(pl.col("sector_id").is_in(branch_ids))["symbol"])
    records, starts = {}, []
    scope_count = eligible_count = 0
    unknown_members = sorted(members.difference(inputs.metadata["symbol"].to_list()))
    metadata = chain(inputs.metadata.iter_rows(named=True), ({"symbol": s} for s in unknown_members))
    for meta in metadata:
        cancel()
        symbol = meta["symbol"]
        in_scope = meta.get("in_scope")
        scope_count += in_scope is True
        if in_scope is not True and symbol not in members:
            continue
        bars = groups.get((symbol,))
        rows = {r["date"]: r for r in bars.iter_rows(named=True)} if bars is not None else {}
        today = rows.get(day, {})
        pause = meta.get("qualification_pause")
        eligible = judgement({"研究范围": in_scope, "正常交易": False if day in halts[symbol] else meta.get("trading_normal"),
                              "资格允许观察": not pause if pause is not None else None,
                              "当日正式价格": today.get("formal") and finite(today.get("raw_close"), positive=True)})
        ok = eligible["value"] is True
        eligible_count += ok
        wave = {}
        listing = parse_listing_date(meta.get("listing_date"))
        if ok:
            wave, start = compute_wave(symbol, rows, calendar, halts[symbol], listing_date=listing.isoformat() if listing else None)
            if start:
                starts.append(start)
        if symbol not in members:
            continue
        values = stock_values(rows, calendar, halts[symbol], regime=meta.get("regime"),
                              listing_date=listing.isoformat() if listing else None,
                              limit_up=meta.get("limit_up") if str(meta.get("as_of")) == day else None)
        values.update({key: wave.get(key) for key in WAVE_VALUE_FIELDS})
        for segment in ("pullback", "impulse"):
            values[f"{segment}_volume_mean"] = (wave.get(f"{segment}_volume") or {}).get("mean")
        obs = {"track": "mainline", "board": meta.get("board"), "regime": meta.get("regime"), "values": values,
               "eligibility": eligible, "wave": wave, "rule_version": VERSION}
        records[symbol] = {"symbol": symbol, "name": meta.get("name") or symbol, "regime": meta.get("regime"),
                           "selected": False, "observation": obs}
    cancel()
    selected = allocate(records, branches, calendar, regime)
    chosen = [records[s] for s in selected]
    cancel()
    indices, listings = _position_details(norm_inputs, chosen, calendar, groups=groups)
    for row in chosen:
        obs = row["observation"]
        if obs["niche"]["id"] in regime["pools"]["B"]:
            obs["dip"] = dip_labels(obs["wave"], obs["values"], day=day, cutoff=inputs.cutoff)
    cancel()
    assign_pools(chosen, regime, inputs.minute_loader, day)

    def _values_for_extra(rows_dict, cal, halted_set, meta_row):
        listing_d = parse_listing_date(meta_row.get("listing_date"))
        return stock_values(
            rows_dict, cal, halted_set, regime=meta_row.get("regime"),
            listing_date=listing_d.isoformat() if listing_d else None,
            limit_up=meta_row.get("limit_up") if str(meta_row.get("as_of")) == day else None,
        )

    def _abnormal_for_extra(sym, meta_row, bars_df, vals):
        return _compute_symbol_abnormal(
            sym, meta_row.get("name") or sym, listings.get(sym), bars_df, calendar,
            indices, halts[sym], inputs.next_trade_date, vals,
        )

    excluded = set(selected)
    fin_risks = getattr(inputs, "financial_risks", None) or {}
    washout_rows = select_gem_washout(
        norm_inputs, calendar, halts, regime, excluded_symbols=excluded,
        stock_values_fn=_values_for_extra, abnormal_fn=_abnormal_for_extra,
        limit_up_micro=getattr(norm_inputs, "limit_up_micro", None),
        high_dump_symbols=getattr(norm_inputs, "high_dump_symbols_d1", None),
        financial_risks=fin_risks,
        groups=groups,
    )
    excluded.update(r["symbol"] for r in washout_rows)
    slow_rows = select_slow_climb(
        norm_inputs, calendar, halts, regime, excluded_symbols=excluded,
        contrarian_by_sector=branches.get("contrarian_by_sector") or {},
        stock_values_fn=_values_for_extra, abnormal_fn=_abnormal_for_extra,
        financial_risks=fin_risks,
    )
    dump_today = getattr(inputs, "high_dump_seats_today", None) or {}
    for row in (*washout_rows, *slow_rows):
        if row["symbol"] in dump_today:
            row["observation"]["risks"].append(f"高砸盘一日游席位参与（{'、'.join(dump_today[row['symbol']])}）")
    extra_rows = [*washout_rows, *slow_rows]
    selected = [*selected, *(r["symbol"] for r in extra_rows)]
    rows = [*records.values(), *extra_rows]
    audit = annotate_audit(inputs, rows, branches)
    return {"records": rows, "selected": selected, "branches": branches["top"], "route": regime, "audit": audit,
            "scope_count": scope_count, "eligible_count": eligible_count, "wave_starts": starts}


def _compute_symbol_abnormal(symbol, name, listing, bars, calendar, indices, halted_days, next_trade_date, values):
    from app.indicators.abnormal_rules import (
        BENCHMARKS,
        benchmark_key,
        project_next_day_headroom,
        replay,
    )

    key = benchmark_key(symbol, name)
    if not key:
        return None
    stock = (
        {r["date"]: (r["close"], r.get("turnover_rate")) for r in bars.iter_rows(named=True) if r.get("formal") is True}
        if bars is not None
        else {}
    )
    state, move = replay(symbol, calendar, stock, indices.get(BENCHMARKS[key], {}), halted_days, listing)
    if move is not None:
        move["next_day_headroom"] = project_next_day_headroom(
            state, next_trade_date, values.get("close"), values.get("raw_close"), symbol=symbol
        )
    return move


def _position_details(inputs, records, calendar, *, groups=None):
    from app.indicators.price_gaps import compute_price_gaps

    selected = {r["symbol"] for r in records if r["selected"]}
    if groups is None:
        price_frame = ensure_str_date(inputs.prices).filter(
            pl.col("symbol").is_in(selected) & pl.col("date").is_in(calendar))
        sym_groups = {key[0]: group for key, group in price_frame.partition_by("symbol", as_dict=True).items()}
    else:
        sym_groups = {sym: grp for sym in selected if (grp := groups.get((sym,))) is not None}
    benchmarks = inputs.abnormal_benchmarks
    listings = dict(inputs.metadata.select("symbol", "listing_date").iter_rows()) if "listing_date" in inputs.metadata.columns else {}
    indices = {key[0]: {str(r["date"]): r["close"] for r in group.to_dicts() if r.get("formal") is True}
               for key, group in benchmarks.partition_by("symbol", as_dict=True).items()} if not benchmarks.is_empty() else {}
    halted = defaultdict(set)
    for row in inputs.provenance.get("suspensions", []):
        if row.get("confirmed") is True:
            halted[row["symbol"]].add(str(row["date"]))
    for record in records:
        if record["symbol"] not in selected:
            continue
        obs, symbol = record["observation"], record["symbol"]
        bars = sym_groups.get(symbol)
        values = obs["values"]
        risks = []
        if finite(values.get("distance_bull_bear")) and values["distance_bull_bear"] < -.03:
            risks.append("收盘低于多空线3%")
        fin = (getattr(inputs, "financial_risks", None) or {}).get(symbol)
        if fin:
            obs["financial_risk"] = fin
            if fin.get("risk_note"):
                risks.append(fin["risk_note"])
        dump_seats = (getattr(inputs, "high_dump_seats_today", None) or {}).get(symbol)
        if dump_seats:
            risks.append(f"高砸盘一日游席位参与（{'、'.join(dump_seats)}）")
        obs["risks"] = risks
        present = set(bars["date"].to_list()) if bars is not None else set()
        first_day = min(present, default=None)
        expected = {d for d in calendar if first_day is not None and d >= first_day}
        continuous = bool(present) and expected <= present | halted[symbol]
        gaps_available = continuous and {"high", "low", "volume", "amount"} <= set(bars.columns) and bars.select(
            (pl.col("formal").eq(True) & pl.all_horizontal(pl.col(c).is_finite() & pl.col(c).gt(0)
                                                         for c in ("high", "low"))).fill_null(False).all()).item()
        if gaps_available:
            _, gaps = compute_price_gaps(bars.with_columns(pl.col("date").str.to_date()))
            obs["price_gaps"] = {"status": "known", "as_of": inputs.trade_date, "window_start": min(present), "intervals": gaps}
        else:
            obs["price_gaps"] = {"status": "unknown", "as_of": inputs.trade_date, "intervals": [], "reason": "正式高低价序列或交易日窗口不完整"}
        move = _compute_symbol_abnormal(
            symbol, record["name"], listings.get(symbol), bars, calendar,
            indices, halted[symbol], inputs.next_trade_date, values,
        )
        if move is not None:
            obs["abnormal_move"] = move
            if move.get("status") == "ordinary_triggered":
                risks.append("一般异动")
            if any(.7 <= (move["windows"].get(k) or {}).get("closeness", 0) < 1 for k in ("10d", "30d", "same_dir_10d")):
                risks.append("严重异动接近")
            headroom = move.get("next_day_headroom") or {}
            if headroom.get("status") == "known":
                half_limit = .10 if obs.get("board") == "chinext" else .05
                if headroom.get("d1_limit_triggers_severe"):
                    risks.append("次日涨停触及严重异动")
                elif finite(headroom.get("severe_headroom_pct")) and headroom["severe_headroom_pct"] < half_limit:
                    risks.append("严重异动空间受限")
    return indices, listings
