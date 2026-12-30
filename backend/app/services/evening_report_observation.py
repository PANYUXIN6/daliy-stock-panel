"""盘后主线选股编排。"""
from collections import defaultdict
from dataclasses import replace
from itertools import chain

import polars as pl

from app.price_limits import parse_listing_date
from app.services.abnormal_moves import abnormal_risk_notes
from app.services.evening_report_audit import annotate_audit
from app.services.evening_report_branch import rank_branches
from app.services.evening_report_consolidation import (
    extract_hot_concept_symbols,
    finalize_consolidation_watch,
    select_consolidation_watch,
)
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
from app.services.evening_report_tracks import assign_pools, headroom_tight
from app.services.evening_report_values import stock_values
from app.services.evening_report_wave import VERSION as WAVE_VERSION
from app.services.evening_report_wave import compute_wave

VERSION = SELECTION_POLICY_VERSION
WAVE_VALUE_FIELDS = {
    "current_wave_index", "completed_wave_count", "first_impulse_return", "first_wave_pullback",
    "retrace_pct", "first_pullback_active", "pullback_volume_ratio", "impulse_volume_mean", "pullback_volume_mean",
}


def compute_bypass_stalled(
    prev_dodged: bool | None,
    prev_headroom_tight: bool | None,
    curr_headroom_tight: bool | None,
    change_pct: float | None,
    close_position: float | None,
) -> bool | None:
    """((D-1 命中 dodge_* 或 D-1 headroom_tight == True) and (D headroom_tight == False)) and (D change_pct < 0.02) and (D close_position < 0.50)."""
    if curr_headroom_tight is None or not finite(change_pct) or not finite(close_position):
        return None
    if prev_dodged is True or prev_headroom_tight is True:
        prev_pressure = True
    elif prev_dodged is False and prev_headroom_tight is False:
        prev_pressure = False
    else:
        return None
    return bool(
        (prev_pressure and (curr_headroom_tight is False))
        and (float(change_pct) < 0.02 - 1e-12)
        and (float(close_position) < 0.50 - 1e-12)
    )


def compute_asymmetric_beta(
    stock_changes: dict[str, float | None],
    branch_changes: dict[str, float | None],
    window_days: list[str],
) -> tuple[float | None, float | None, bool | None]:
    """近 10 交易日相对主分支日收益计算 beta_pos / beta_neg / asymmetric_weakness。"""
    pos_pairs: list[tuple[float, float]] = []
    neg_pairs: list[tuple[float, float]] = []
    for d in window_days:
        ri, rb = stock_changes.get(d), branch_changes.get(d)
        if not (finite(ri) and finite(rb)):
            continue
        ri_f, rb_f = float(ri), float(rb)
        if rb_f > 0:
            pos_pairs.append((ri_f, rb_f))
        elif rb_f < 0:
            neg_pairs.append((ri_f, rb_f))
    if len(pos_pairs) < 3 or len(neg_pairs) < 3:
        return None, None, None
    mean_rb_pos = sum(rb for _, rb in pos_pairs) / len(pos_pairs)
    mean_rb_neg = sum(rb for _, rb in neg_pairs) / len(neg_pairs)
    if mean_rb_pos < 0.005 - 1e-12 or abs(mean_rb_neg) < 0.005 - 1e-12:
        return None, None, None
    beta_pos = (sum(ri for ri, _ in pos_pairs) / len(pos_pairs)) / mean_rb_pos
    beta_neg = (sum(ri for ri, _ in neg_pairs) / len(neg_pairs)) / mean_rb_neg
    weak = bool(beta_neg >= 1.2 - 1e-12 and beta_pos <= 0.5 + 1e-12)
    return beta_pos, beta_neg, weak


def variable_definitions(keys, inputs) -> dict:
    formulas = {
        "change_pct": "当日收盘 / 上一实际交易日收盘 − 1（仅跨已确认停牌日）",
        "identity_score": "min(100, 20日涨停次数×18 + 当前连板数×14)",
        "effective_identity_score": "min(100, (20日涨停次数 + 0.5×20日未涨停分支前3大阳次数)×18 + 当前连板数×14)",
        "bypass_stalled": "((D-1命中dodge_*或D-1异动空间受限)且D无空间受限)且D涨幅<2%且收盘位置<0.50",
        "beta_pos": "近10交易日主分支上涨日(>=3日且均值>=0.5%)个股均涨幅 / 分支均涨幅",
        "beta_neg": "近10交易日主分支下跌日(>=3日且绝对均值>=0.5%)个股均跌幅 / 分支均跌幅",
        "asymmetric_weakness": "beta_neg >= 1.2 且 beta_pos <= 0.5",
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
    flags = {
        "rising_lows_3d", "first_pullback_active", "touched_limit_up", "one_word_limit_up",
        "prev_one_word_limit_up", "breakout_20d_close", "signal_limit_up",
        "bypass_stalled", "asymmetric_weakness",
    }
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
    regime = route(
        norm_inputs.market,
        index_waves=getattr(norm_inputs, "index_waves", None),
        style_spread=getattr(norm_inputs, "style_spread", None),
        index_context=getattr(norm_inputs, "index_context", None),
        limit_up_median_20d=getattr(norm_inputs, "limit_up_median_20d", None),
    )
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
    beta_window = calendar[-10:]
    branch_changes_map: dict[str, dict[str, float | None]] = defaultdict(dict)
    for r in branches["facts"].filter(pl.col("date").is_in(beta_window)).select("sector_id", "date", "branch_change").to_dicts():
        branch_changes_map[r["sector_id"]][str(r["date"])] = r["branch_change"]
    stock_changes_map: dict[str, dict[str, float | None]] = defaultdict(dict)
    for r in branches["history"].filter(pl.col("date").is_in(beta_window)).select("symbol", "date", "change_pct").to_dicts():
        stock_changes_map[r["symbol"]][str(r["date"])] = r["change_pct"]
    for sym, row in records.items():
        obs = row["observation"]
        pb = obs.get("primary_branch")
        if pb:
            b_pos, b_neg, asym = compute_asymmetric_beta(
                stock_changes_map.get(sym, {}),
                branch_changes_map.get(pb["id"], {}),
                beta_window,
            )
            obs["values"].update(
                beta_pos=b_pos,
                beta_neg=b_neg,
                asymmetric_weakness=asym,
                bypass_stalled=None,
            )
    chosen = [records[s] for s in selected]
    cancel()
    indices, listings = _position_details(norm_inputs, chosen, calendar, groups=groups)
    for sym, row in records.items():
        obs = row["observation"]
        if not row["selected"] and obs.get("niche"):
            move = _compute_symbol_abnormal(
                sym, row["name"], listings.get(sym), groups.get((sym,)), calendar,
                indices, halts[sym], inputs.next_trade_date, obs["values"], board=obs.get("board"),
            )
            if move is not None:
                obs["abnormal_move"] = move
    for row in chosen:
        obs = row["observation"]
        if obs["niche"]["id"] in regime["pools"]["B"]:
            obs["dip"] = dip_labels(obs["wave"], obs["values"], day=day, cutoff=inputs.cutoff)
    cancel()
    assign_pools(
        chosen, regime, inputs.minute_loader, day,
        abnormal_ecology=getattr(norm_inputs, "abnormal_ecology", None),
    )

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
    consolidation_watch = _build_consolidation_watch(
        norm_inputs,
        str_prices,
        calendar,
        halts,
        branches=branches,
        groups=groups,
        records=records,
        all_rows=rows,
        indices=indices,
        listings=listings,
        fin_risks=fin_risks,
        dump_today=dump_today,
        cancel=cancel,
    )
    return {"records": rows, "selected": selected, "branches": branches["top"], "route": regime, "audit": audit,
            "scope_count": scope_count, "eligible_count": eligible_count, "wave_starts": starts,
            "consolidation_watch": consolidation_watch}


def _build_consolidation_watch(
    inputs,
    str_prices: pl.DataFrame,
    calendar: list[str],
    halts,
    *,
    branches: dict,
    groups,
    records: dict[str, dict],
    all_rows: list[dict],
    indices: dict,
    listings: dict,
    fin_risks: dict[str, dict],
    dump_today: dict[str, list[str]],
    cancel,
) -> dict:
    hot_concept_symbols = extract_hot_concept_symbols(
        branches.get("facts"), branches.get("members"), calendar, inputs.trade_date,
    )
    identity_scores: dict[str, float | None] = {}
    history_df = branches.get("history")
    if history_df is not None and not history_df.is_empty() and "identity_score" in history_df.columns:
        hist_today = ensure_str_date(history_df).filter(pl.col("date") == inputs.trade_date)
        for sym, score in hist_today.select("symbol", "identity_score").iter_rows():
            if finite(score):
                identity_scores[str(sym)] = float(score)
    for sym, rec in records.items():
        obs = rec["observation"]
        if obs.get("primary_branch") is None:
            continue
        vals = obs.get("values") or {}
        eff = vals.get("effective_identity_score")
        identity_scores[sym] = float(eff) if finite(eff) else None
    raw_watch = select_consolidation_watch(
        str_prices,
        inputs.metadata,
        calendar,
        halts,
        trade_date=inputs.trade_date,
        groups=groups,
        hot_concept_symbols=hot_concept_symbols,
        identity_scores=identity_scores,
        cancel_check=cancel,
    )
    selected_pool_map = {
        r["symbol"]: r["observation"]["pool"]["id"]
        for r in all_rows
        if r.get("selected") and (r["observation"].get("pool") or {}).get("id")
    }
    primary_branch_map = {
        sym: pb
        for sym, rec in records.items()
        if (pb := rec["observation"].get("primary_branch")) is not None
    }
    existing_moves = {
        r["symbol"]: r["observation"]["abnormal_move"]
        for r in all_rows
        if r["observation"].get("abnormal_move") is not None
    }
    abnormal_moves: dict[str, dict] = {}
    extra_risks: dict[str, list[str]] = {}
    for item in raw_watch.get("items") or []:
        sym = item["symbol"]
        if (fin_risks.get(sym) or {}).get("excluded") is True:
            continue
        cancel()
        move = existing_moves.get(sym)
        if move is None:
            move = _compute_symbol_abnormal(
                sym,
                item["name"],
                listings.get(sym),
                groups.get((sym,)),
                calendar,
                indices,
                halts[sym],
                inputs.next_trade_date,
                {
                    "close": item["close"],
                    "raw_close": item.get("raw_close"),
                    "change_pct": item.get("change_pct"),
                    "close_position": None,
                },
                board=item.get("board"),
            )
        sym_risks: list[str] = []
        if move is not None:
            abnormal_moves[sym] = move
            sym_risks.extend(abnormal_risk_notes(move, item.get("board")))
        if sym in dump_today:
            sym_risks.append(f"高砸盘一日游席位参与（{'、'.join(dump_today[sym])}）")
        if item.get("state") == "watch" and item.get("grade") is None:
            sym_risks.append("缺失MA5，形态强度待核验")
        elif item.get("held_ma5") is None:
            sym_risks.append("整理期部分交易日缺失MA5，持续守线待核验")
        if sym_risks:
            extra_risks[sym] = sym_risks
    return finalize_consolidation_watch(
        raw_watch,
        selected_pool_map=selected_pool_map,
        primary_branch_map=primary_branch_map,
        financial_risks=fin_risks,
        abnormal_moves=abnormal_moves,
        extra_risks=extra_risks,
        exclude_confirmed_financial_risk=True,
    )


def _compute_symbol_abnormal(
    symbol, name, listing, bars, calendar, indices, halted_days, next_trade_date, values, *, board=None,
):
    from app.indicators.abnormal_rules import (
        BENCHMARKS,
        benchmark_key,
        classify_abnormal_badges,
        project_headroom,
        project_next_day_headroom,
        replay_recent,
    )

    key = benchmark_key(symbol, name)
    if not key:
        return None
    formal_rows = (
        {str(r["date"]): r for r in bars.iter_rows(named=True) if r.get("formal") is True}
        if bars is not None
        else {}
    )
    stock = {d: (r["close"], r.get("turnover_rate")) for d, r in formal_rows.items()}
    idx_closes = indices.get(BENCHMARKS[key], {})
    state, move, traces = replay_recent(
        symbol, calendar, stock, idx_closes, halted_days, listing, trace_days=2
    )
    if move is None:
        return None
    resolved_board = board or ("chinext" if symbol.startswith(("300", "301", "302")) else "main")
    next_hd = project_next_day_headroom(
        state, next_trade_date, values.get("close"), values.get("raw_close"), symbol=symbol
    )
    move["next_day_headroom"] = next_hd
    trace_by_day = {t_day: (prev_st, post_st, t_res) for t_day, prev_st, post_st, t_res in traces}

    def _day_badges_and_today_hd(t_day: str, prev_day_key: str | None, next_day_hd: dict | None):
        entry = trace_by_day.get(t_day)
        if not entry:
            return [], None
        prev_st, _post_st, t_res = entry
        row_t = formal_rows.get(t_day) or {}
        row_p = formal_rows.get(prev_day_key) if prev_day_key else None
        qfq_p = row_p.get("close") if row_p else prev_st.prev_stock
        raw_p = (row_p.get("raw_close") or qfq_p) if row_p else qfq_p
        cur_qfq = row_t.get("close")
        today_hd = project_headroom(
            prev_st, t_day, qfq_p, raw_p, symbol=symbol,
            est_index=idx_closes.get(t_day), current_qfq=cur_qfq, mode="today",
        )
        close_pct = (cur_qfq / qfq_p - 1.0) if finite(cur_qfq, positive=True) and finite(qfq_p, positive=True) else None
        high_t = row_t.get("high")
        high_pct = (high_t / qfq_p - 1.0) if finite(high_t, positive=True) and finite(qfq_p, positive=True) else None
        badges = classify_abnormal_badges(
            t_res, today_headroom=today_hd, next_day_headroom=next_day_hd,
            is_limit_up=bool(row_t.get("signal_limit_up")),
            close_pct=close_pct, high_pct=high_pct,
        )
        return badges, today_hd

    today = calendar[-1] if calendar else None
    prev_day = calendar[-2] if len(calendar) >= 2 else None
    prev2_day = calendar[-3] if len(calendar) >= 3 else None

    d_badges, _ = _day_badges_and_today_hd(today, prev_day, next_hd) if today else ([], None)
    move["badges"] = d_badges

    prev_badges: list[dict] = []
    prev_dodged: bool | None = None
    prev_tight: bool | None = None
    if prev_day and prev_day in trace_by_day:
        _p_prev_st, p_post_st, _p_res = trace_by_day[prev_day]
        p_row = formal_rows.get(prev_day) or {}
        d1_next_hd = project_next_day_headroom(
            p_post_st, today, p_row.get("close"), p_row.get("raw_close") or p_row.get("close"), symbol=symbol
        )
        if d1_next_hd.get("status") == "known":
            prev_tight = headroom_tight({"next_day_headroom": d1_next_hd}, resolved_board)
        prev_badges, d1_today_hd = _day_badges_and_today_hd(prev_day, prev2_day, d1_next_hd)
        if d1_today_hd and d1_today_hd.get("status") == "known":
            prev_dodged = any(str(b.get("code", "")).startswith("dodge_") for b in prev_badges)
    move["prev_day_badges"] = prev_badges

    curr_tight = headroom_tight({"next_day_headroom": next_hd}, resolved_board) if next_hd.get("status") == "known" else None
    if isinstance(values, dict):
        values["bypass_stalled"] = compute_bypass_stalled(
            prev_dodged, prev_tight, curr_tight, values.get("change_pct"), values.get("close_position"),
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
            indices, halted[symbol], inputs.next_trade_date, values, board=obs.get("board"),
        )
        if move is not None:
            obs["abnormal_move"] = move
            risks.extend(abnormal_risk_notes(move, obs.get("board"), include_severe=False))
    return indices, listings
