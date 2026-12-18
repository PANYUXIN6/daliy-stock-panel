"""在同一概念成员集合上计算分支截面与历史强度（题材主线三合一内核）。"""
from __future__ import annotations

import json
from pathlib import Path

import polars as pl

from app.services.evening_report_classification import exclusion
from app.services.evening_report_rules import compare, ensure_str_date, finite, minutes_since_open
from app.services.evening_report_values import values_frame

WEIGHTS = {"W": .30, "H": .25, "P6": .25, "V": .20}


def concept_members(memberships, *, min_members: int = 4, max_members: int = 120, apply_exclusion: bool = True):
    members = memberships.filter(pl.col("source") == "concept").unique(subset=["sector_id", "symbol"])
    labels = members.group_by("sector_id").agg(pl.first("sector_name"), pl.len().alias("size"))
    ids = [
        row["sector_id"]
        for row in labels.filter(pl.col("size").is_between(min_members, max_members)).to_dicts()
        if not apply_exclusion or (not exclusion(row["sector_name"]) and not exclusion(row["sector_id"]))
    ]
    return members.filter(pl.col("sector_id").is_in(ids)).select("sector_id", "sector_name", "symbol")


def benchmark_daily_returns(benchmarks: pl.DataFrame | None, calendar: list[str]) -> dict[str, float]:
    """从本地基准指数表计算交易日日收益（优先 000002.SH 上证A指，无未来函数）。"""
    if benchmarks is None or benchmarks.is_empty() or not {"symbol", "date", "close"} <= set(benchmarks.columns):
        return {}
    df = ensure_str_date(benchmarks)
    if "formal" in df.columns:
        df = df.filter(pl.col("formal").eq(True))
    symbols = df["symbol"].unique().to_list()
    if not symbols:
        return {}
    chosen = "000002.SH" if "000002.SH" in symbols else sorted(symbols)[0]
    closes = {
        r["date"]: float(r["close"])
        for r in df.filter(pl.col("symbol") == chosen).to_dicts()
        if isinstance(r.get("close"), (int, float)) and r["close"] > 0
    }
    returns: dict[str, float] = {}
    for i in range(1, len(calendar)):
        c_prev, c_cur = closes.get(calendar[i - 1]), closes.get(calendar[i])
        if c_prev and c_cur:
            returns[calendar[i]] = c_cur / c_prev - 1.0
    return returns


def load_dragon_tiger_net_buys(data_dir: Path | None, days: list[str]) -> dict[str, set[str]] | None:
    """只读扫描本地近 N 日龙虎榜缓存，按交易日返回净买入标的映射；无缓存文件返回 None 以触发权重重归一。"""
    if data_dir is None or not days:
        return None
    root = Path(data_dir) / "dragon_tiger"
    if not root.is_dir():
        return None
    by_day: dict[str, set[str]] = {}
    for day in days:
        path = root / f"date={day}.json"
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        day_buys: set[str] = set()
        boards = payload.get("boards") if isinstance(payload.get("boards"), dict) else payload
        all_board = boards.get("all") if isinstance(boards, dict) else None
        items = all_board.get("stock_items") if isinstance(all_board, dict) else []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            code = item.get("thscode") or item.get("symbol")
            net = item.get("net_value")
            if net is None:
                net = item.get("net_amount")
            if net is None and item.get("buy_value") is not None and item.get("sell_value") is not None:
                net = item["buy_value"] - item["sell_value"]
            if net is None and item.get("buy_amount") is not None and item.get("sell_amount") is not None:
                net = item["buy_amount"] - item["sell_amount"]
            if isinstance(code, str) and isinstance(net, (int, float)) and net > 0:
                day_buys.add(code.upper())
        by_day[day] = day_buys
    return by_day if by_day else None


def member_facts(history, members, metadata, days):
    grid = members.join(pl.DataFrame({"date": days}), how="cross").join(history, on=["date", "symbol"], how="left")
    grid = grid.join(metadata.select("symbol", "board"), on="symbol", how="left")
    sealed, change, height = pl.col("signal_limit_up"), pl.col("change_pct"), pl.col("consecutive_limit_ups")
    known = (sealed | (~sealed & change.is_not_null())).fill_null(False)
    capacity = pl.when(pl.col("board") == "main").then(1e9).when(pl.col("board") == "chinext").then(1.5e9)
    cap_hit = (change > 0) & (pl.col("amount") >= capacity)
    top_returns = pl.col("return_10d").drop_nulls().sort(descending=True)
    branch_return_20d = (
        pl.col("return_20d").cast(pl.Float64).mean().alias("branch_return_20d")
        if "return_20d" in history.columns
        else pl.lit(None, dtype=pl.Float64).alias("branch_return_20d")
    )
    aggregate = grid.group_by("sector_id", "date").agg(
        pl.first("sector_name").alias("name"), pl.len().alias("member_count"),
        (~known & ~pl.col("halted").fill_null(False)).sum().alias("missing_count"),
        known.sum().alias("valid"), sealed.sum().alias("U"), (~sealed & (change >= .07)).sum().alias("S"),
        height.max().alias("max_boards"), (height >= 2).sum().alias("ge2_count"),
        height.filter(height >= 2).n_unique().alias("rungs"),
        pl.when(pl.col("return_10d").count() >= 3).then(top_returns.head(2).mean())
        .otherwise(top_returns.first()).alias("r10"),
        pl.when(pl.col("amount").count() > 0).then(pl.col("amount").sum()).alias("amount"),
        pl.when(cap_hit.count() > 0).then(cap_hit.sum()).alias("n_cap"),
        change.mean().alias("branch_change"), pl.col("return_10d").mean().alias("branch_return_10d"),
        branch_return_20d,
    )
    return aggregate.sort("sector_id", "date").with_columns(
        pl.when(pl.col("valid") > 0).then(pl.col("U") + .5 * pl.col("S")).alias("W"),
        pl.max_horizontal(
            (pl.col("max_boards") * 15 + pl.col("ge2_count") * 10 + pl.col("rungs") * 8).clip(upper_bound=100),
            (pl.col("r10") / .60 * 100).clip(0, 100) * .8,
        ).alias("H"),
    )


def _percentile(key):
    value = pl.col(key)
    # 已知值按平均秩排序，缺数在截面底部、其自身百分位记零。
    return (pl.when(value.is_null()).then(0.).when(pl.len() == 1).then(100.)
            .otherwise(100 * (value.rank("average") + value.null_count() - 1) / (pl.len() - 1)))


def _resolve_lhb_symbols(
    lhb_net_buy_symbols: dict[str, set[str]] | set[str] | None,
    dates: list[str],
) -> set[str] | None:
    """按目标日截断最近 10 个交易日龙虎榜净买集合，严禁引入未来日期缓存。"""
    if lhb_net_buy_symbols is None:
        return None
    if isinstance(lhb_net_buy_symbols, dict):
        window = dates[-10:]
        present = [d for d in window if d in lhb_net_buy_symbols]
        if not present:
            return None
        return set().union(*(lhb_net_buy_symbols[d] for d in present))
    return set(lhb_net_buy_symbols)


def branch_scores(
    facts,
    day,
    calendar,
    *,
    benchmark_returns: dict[str, float] | None = None,
    members: pl.DataFrame | None = None,
    lhb_net_buy_symbols: dict[str, set[str]] | set[str] | None = None,
):
    dates = [d for d in calendar if d <= day]
    recent = facts.filter(pl.col("date").is_in(dates[-6:])).sort(
        ["date", "W", "sector_id"], descending=[False, True, False], nulls_last=True)
    weights = {d: 2 ** (-k / 2.5) for k, d in enumerate(reversed(dates[-6:]))}
    recent = recent.with_columns(
        ((pl.col("W") > 0) & (pl.col("W").rank("ordinal", descending=True).over("date") <= 10)).alias("in_top10"),
        (pl.col("W") * pl.col("date").replace_strict(weights, return_dtype=pl.Float64)).alias("weighted"),
    )
    persistence = recent.group_by("sector_id").agg(
        pl.col("in_top10").sum().alias("c_top10"), pl.col("weighted").sum().alias("width_sum"))
    baseline = facts.filter(pl.col("date").is_in(dates[-21:-1])).group_by("sector_id").agg(
        pl.when(pl.col("amount").count() >= 10).then(pl.col("amount").mean()).alias("baseline"))
    ranked = facts.filter((pl.col("date") == day) & (pl.col("W") >= 1)).join(
        persistence, on="sector_id").join(baseline, on="sector_id", how="left").with_columns(
        (pl.col("c_top10") * 12 + pl.col("width_sum")).alias("P6"),
        pl.when(pl.col("baseline") > 0).then((pl.col("amount") / pl.col("baseline")).clip(upper_bound=5.)).alias("vol_ratio"),
    )
    # P6_ext：近 10 日基准指数下跌日 >= 2 日时，并入 20% 调整逆势率百分位
    down_days = {
        d: r for d in dates[-10:]
        if (r := (benchmark_returns or {}).get(d)) is not None and r < 0
    }
    use_contrarian = len(down_days) >= 2
    if use_contrarian:
        down_df = pl.DataFrame(
            {"date": list(down_days.keys()), "_idx_ret": list(down_days.values())},
            schema={"date": pl.String, "_idx_ret": pl.Float64},
        )
        contrarian = (
            facts.filter(pl.col("date").is_in(list(down_days.keys())))
            .join(down_df, on="date", how="inner")
            .filter(pl.col("branch_change").is_not_null())
            .group_by("sector_id")
            .agg((pl.col("branch_change") > pl.col("_idx_ret")).cast(pl.Float64).mean().alias("contrarian_rate"))
        )
        ranked = ranked.join(contrarian, on="sector_id", how="left")
    else:
        ranked = ranked.with_columns(pl.lit(None, dtype=pl.Float64).alias("contrarian_rate"))

    # V_ext：存在本地近 10 日龙虎榜缓存时并入 20% 净买股数，否则自动重归一为 50%/50%
    day_lhb_syms = _resolve_lhb_symbols(lhb_net_buy_symbols, dates)
    use_lhb = day_lhb_syms is not None and members is not None
    if use_lhb:
        lhb_counts = (
            members.filter(pl.col("symbol").str.to_uppercase().is_in(sorted(day_lhb_syms)))
            .group_by("sector_id")
            .agg(pl.col("symbol").n_unique().cast(pl.Float64).alias("lhb_net_buy_count"))
        )
        ranked = ranked.join(lhb_counts, on="sector_id", how="left").with_columns(
            pl.col("lhb_net_buy_count").fill_null(0.0)
        )
        v_expr = 0.40 * _percentile("vol_ratio") + 0.40 * _percentile("n_cap") + 0.20 * _percentile("lhb_net_buy_count")
    else:
        ranked = ranked.with_columns(pl.lit(None, dtype=pl.Float64).alias("lhb_net_buy_count"))
        v_expr = (_percentile("vol_ratio") + _percentile("n_cap")) / 2.0

    ranked = ranked.with_columns(
        pl.when(pl.col("vol_ratio").is_not_null() | pl.col("n_cap").is_not_null())
        .then(v_expr).alias("V")
    ).with_columns(_percentile(key).alias("pct_" + key) for key in WEIGHTS)
    if use_contrarian:
        ranked = ranked.with_columns(
            (0.80 * pl.col("pct_P6") + 0.20 * _percentile("contrarian_rate")).alias("pct_P6")
        )
    ranked = ranked.with_columns(
        sum(pl.col("pct_" + key) * weight for key, weight in WEIGHTS.items()).alias("score")
    ).sort(["score", "W", "P6", "n_cap", "sector_id"], descending=[True, True, True, True, False], nulls_last=True)
    return [
        {"id": row["sector_id"], "name": row["name"], "rank": rank, "score": row["score"],
         "member_count": row["member_count"], "missing_count": row["missing_count"], "c_top10": row["c_top10"],
         "dims": {key: row[key] for key in (*WEIGHTS, "vol_ratio", "n_cap", "contrarian_rate", "lhb_net_buy_count")},
         "pct": {key: row["pct_" + key] for key in WEIGHTS},
         "dimension_unknown": [key for key in WEIGHTS if row[key] is None]}
        for rank, row in enumerate(ranked.to_dicts(), 1)
    ]


def _branch_micro_rhythm(members: pl.DataFrame, facts: pl.DataFrame, prices: pl.DataFrame, day: str, prev_day: str, micro: dict | None) -> dict[str, dict]:
    """按 limit_up_micro 计算分支早盘封板占比、封板错落度及 D-1一致秒板→D炸板分歧标记。"""
    if not micro:
        return {}
    from statistics import pstdev

    # 计算 D 日各股是否炸板（触板未封）；若缺失 signal_broken_limit_up 列则保持 unavailable
    today_df = ensure_str_date(prices).filter(pl.col("date") == day)
    broken_syms: set[str] = set()
    sealed_syms: set[str] = set()
    broken_known_syms: set[str] = set()
    broken_unknown_syms: set[str] = set()
    has_broken_evidence = (
        not today_df.is_empty()
        and {"signal_limit_up", "signal_broken_limit_up"} <= set(today_df.columns)
        and today_df["signal_broken_limit_up"].null_count() < today_df.height
    )
    if has_broken_evidence:
        for row in today_df.select("symbol", "signal_limit_up", "signal_broken_limit_up").to_dicts():
            sym = row["symbol"]
            if row.get("signal_limit_up"):
                sealed_syms.add(sym)
            elif row.get("signal_broken_limit_up") is True:
                broken_syms.add(sym)
                broken_known_syms.add(sym)
            elif row.get("signal_broken_limit_up") is False:
                broken_known_syms.add(sym)
            else:
                broken_unknown_syms.add(sym)

    sector_members: dict[str, list[str]] = {}
    for sec, sym in members.select("sector_id", "symbol").iter_rows():
        sector_members.setdefault(sec, []).append(sym)

    out: dict[str, dict] = {}
    for sec, syms in sector_members.items():
        d_times = [m["first_seal_time"] for s in syms if (m := micro.get((s, day))) and m.get("first_seal_time")]
        prev_times = [m["first_seal_time"] for s in syms if (m := micro.get((s, prev_day))) and m.get("first_seal_time")]
        early_d = sum(1 for t in d_times if t <= "10:00") / len(d_times) if d_times else None
        mins_d = [v for t in d_times if (v := minutes_since_open(t)) is not None]
        staggered = min(1.0, pstdev(mins_d) / 60.0) if len(mins_d) >= 2 else (0.0 if len(mins_d) == 1 else None)
        early_prev = sum(1 for t in prev_times if t <= "10:00") / len(prev_times) if prev_times else None
        if not has_broken_evidence:
            broken_rate = None
        else:
            sec_sealed = sum(1 for s in syms if s in sealed_syms)
            sec_broken = sum(1 for s in syms if s in broken_syms)
            sec_broken_known = sum(1 for s in syms if s in broken_known_syms)
            sec_broken_unknown = sum(1 for s in syms if s in broken_unknown_syms)
            if sec_broken == 0 and sec_broken_known == 0 and sec_broken_unknown > 0:
                broken_rate = None
            else:
                touched_n = sec_sealed + sec_broken
                broken_rate = (sec_broken / touched_n) if touched_n > 0 else None
        if prev_times and broken_rate is not None:
            climax_div = bool(len(prev_times) >= 3 and early_prev is not None and early_prev >= 0.75 and broken_rate >= 0.40)
            micro_status = "available"
        else:
            climax_div = None
            micro_status = "unavailable"
        out[sec] = {
            "early_seal_ratio": round(early_d, 6) if early_d is not None else None,
            "staggered_seal_score": round(staggered, 6) if staggered is not None else None,
            "prev_early_seal_ratio": round(early_prev, 6) if early_prev is not None else None,
            "broken_rate": round(broken_rate, 6) if broken_rate is not None else None,
            "intraday_climax_divergence": climax_div,
            "micro_status": micro_status,
        }
    return out


def compute_branch_mid_health(
    history: pl.DataFrame,
    members: pl.DataFrame,
    sector_ids: list[str],
    prev_dragon_by_sector: dict[str, set[str]],
    day: str,
    prev_day: str,
) -> dict[str, dict]:
    """计算目标分支中位组（D-1 连板 2..4 或成交额前 5 且非总龙）在 D 日的大面率与均收益。"""
    empty = {
        "mid_sample_count": 0,
        "mid_big_loss_rate": None,
        "mid_avg_change": None,
        "rotation_degraded": False,
    }
    if not sector_ids:
        return {}
    out = {sec: dict(empty) for sec in sector_ids}
    if history is None or history.is_empty() or not day or not prev_day:
        return out

    df = ensure_str_date(history)
    has_halted = "halted" in df.columns
    prev_cols = [c for c in ("symbol", "amount", "consecutive_limit_ups", "halted") if c in df.columns]
    today_cols = [c for c in ("symbol", "change_pct", "close", "high", "halted") if c in df.columns]

    prev_rows: dict[str, dict] = {}
    if "symbol" in prev_cols:
        for r in df.filter(pl.col("date") == prev_day).select(prev_cols).to_dicts():
            if has_halted and r.get("halted") is True:
                continue
            prev_rows[r["symbol"]] = r

    today_rows: dict[str, dict] = {}
    if "symbol" in today_cols and "change_pct" in today_cols:
        for r in df.filter(pl.col("date") == day).select(today_cols).to_dicts():
            if has_halted and r.get("halted") is True:
                continue
            if finite(r.get("change_pct")):
                today_rows[r["symbol"]] = r

    sector_members: dict[str, list[str]] = {}
    if members is not None and not members.is_empty():
        scoped = members.filter(pl.col("sector_id").is_in(sector_ids)).select("sector_id", "symbol").unique()
        for sec, sym in scoped.iter_rows():
            sector_members.setdefault(sec, []).append(sym)

    for sec in sector_ids:
        syms = sector_members.get(sec, [])
        if not syms:
            continue
        dragons = set(prev_dragon_by_sector.get(sec) or ())
        boards_2_4 = {
            s for s in syms
            if (r := prev_rows.get(s)) is not None
            and finite(r.get("consecutive_limit_ups"))
            and 2 <= r["consecutive_limit_ups"] <= 4
        }
        amt_ranked = sorted(
            (
                (float(r["amount"]), s)
                for s in syms
                if (r := prev_rows.get(s)) is not None and finite(r.get("amount"), positive=True)
            ),
            key=lambda item: (-item[0], item[1]),
        )
        top5_amt = {s for _, s in amt_ranked[:5]}
        mid_candidates = (boards_2_4 | top5_amt) - dragons
        valid = [today_rows[s] for s in sorted(mid_candidates) if s in today_rows]
        count = len(valid)
        if count == 0:
            continue
        big_losses = 0
        total_change = 0.0
        for r in valid:
            chg = float(r["change_pct"])
            total_change += chg
            close, high = r.get("close"), r.get("high")
            drawdown = (
                1.0 - float(close) / float(high)
                if finite(close, positive=True) and finite(high, positive=True)
                else None
            )
            if compare(chg, -0.07, "le") is True or (drawdown is not None and compare(drawdown, 0.12, "ge") is True):
                big_losses += 1
        big_loss_rate = big_losses / count
        avg_change = total_change / count
        degraded = count >= 2 and (
            compare(big_loss_rate, 0.50, "ge") is True
            or compare(avg_change, -0.04, "le") is True
        )
        out[sec] = {
            "mid_sample_count": count,
            "mid_big_loss_rate": big_loss_rate,
            "mid_avg_change": avg_change,
            "rotation_degraded": degraded,
        }
    return out


def rank_branches(inputs, calendar, halts):
    """计算晚报窄口径概念分支(4~120成员并排除宽基干扰词)的 D 与 D-1 排名。"""
    days = calendar[-27:]
    members = concept_members(inputs.memberships)
    history = values_frame(inputs.prices, calendar, days, halts)
    facts = member_facts(history, members, inputs.metadata, days)
    bench_rets = benchmark_daily_returns(getattr(inputs, "abnormal_benchmarks", None), calendar)
    lhb_raw = getattr(inputs, "lhb_net_buy_symbols", None)
    prev_lhb = lhb_raw if isinstance(lhb_raw, dict) else None
    previous = branch_scores(facts, days[-2], calendar, benchmark_returns=bench_rets, members=members, lhb_net_buy_symbols=prev_lhb)
    previous_ids = {r["id"] for r in previous[:5]}
    ranked = branch_scores(facts, days[-1], calendar, benchmark_returns=bench_rets, members=members, lhb_net_buy_symbols=lhb_raw)
    micro_rhythm = _branch_micro_rhythm(members, facts, inputs.prices, days[-1], days[-2], getattr(inputs, "limit_up_micro", None))
    prior_facts = facts.filter((pl.col("date") == days[-2]) & (pl.col("valid") > 0))
    for r in ranked[:5]:
        rhythm = micro_rhythm.get(r["id"]) or {
            "early_seal_ratio": None, "staggered_seal_score": None, "prev_early_seal_ratio": None,
            "broken_rate": None, "intraday_climax_divergence": None, "micro_status": "unavailable",
        }
        r.update(
            is_persistent=r["c_top10"] >= 2 or r["id"] in previous_ids,
            persistence_partial=prior_facts.is_empty(),
            selected_count=0,
            **rhythm,
        )
    contrarian_map = {r["id"]: r["dims"].get("contrarian_rate") for r in ranked if r["dims"].get("contrarian_rate") is not None}
    return {"top": ranked[:5], "all": ranked, "previous_top_ids": previous_ids,
            "members": members, "history": history, "facts": facts,
            "contrarian_by_sector": contrarian_map,
            "metadata": inputs.metadata.select("symbol", "board", "in_scope")}
