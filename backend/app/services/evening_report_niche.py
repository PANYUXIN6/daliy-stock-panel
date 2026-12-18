"""唯一分支归属、生态位竞争与配额。"""
from collections import defaultdict

import polars as pl

from app.services.evening_report_branch import compute_branch_mid_health
from app.services.evening_report_rules import all_of, any_of, compare, finite

LIQUIDITY = {"main": 3e8, "chinext": 4.5e8}
CORE_CAP = {"main": 20e8, "chinext": 25e8}
SLOTS = {"dragon": 1, "core_cap": 1, "relay": 2, "catch_up": 1, "chinext_elastic": 1}
LABELS = {"dragon": "总龙", "core_cap": "容量中军", "relay": "接力", "catch_up": "补涨", "chinext_elastic": "20cm 情绪"}
BRANCH_LIMIT = {1: 5, 2: 5, 3: 3, 4: 3, 5: 3}
GLOBAL_LIMIT = 15


def maximum(*values):
    return max((v for v in values if v is not None), default=None)


def liquidity_check(v, board):
    amount = maximum(v.get("amount_day"), v.get("amount_max_5d"), v.get("amount_mean_5d"))
    threshold = LIQUIDITY[board]
    return {"a_base": amount, "threshold": threshold, "passed": compare(amount, threshold)}


def competition_facts(branches, calendar, *, return_prev_dragons: bool = False):
    ids = [b["id"] for b in branches["top"]]
    prev_dragon_by_sector: dict[str, set[str]] = {sid: set() for sid in ids}
    if not ids:
        return ({}, prev_dragon_by_sector) if return_prev_dragons else {}
    members = branches["members"].filter(pl.col("sector_id").is_in(ids)).select("sector_id", "symbol").unique()
    meta = branches["metadata"].select(
        "symbol",
        pl.col("board").cast(pl.String),
        pl.col("in_scope").cast(pl.Boolean),
    )
    win_days = calendar[-24:]
    dates_df = pl.DataFrame({"date": win_days}, schema={"date": pl.String})
    hist_src = branches["history"].filter(pl.col("date").is_in(win_days))
    has_seals = "seals" in hist_src.columns
    if "open" not in hist_src.columns:
        hist_src = hist_src.with_columns(pl.lit(None, dtype=pl.Float64).alias("open"))
    if "close" not in hist_src.columns:
        hist_src = hist_src.with_columns(pl.lit(None, dtype=pl.Float64).alias("close"))
    facts_cols = ["sector_id", "date", "branch_change", "branch_return_10d", "max_boards"]
    if "branch_return_20d" in branches["facts"].columns:
        facts_src = branches["facts"].select(*facts_cols, "branch_return_20d")
    else:
        facts_src = branches["facts"].select(*facts_cols).with_columns(
            pl.lit(None, dtype=pl.Float64).alias("branch_return_20d")
        )
    frame = (
        members.join(dates_df, how="cross")
        .join(meta, on="symbol", how="left")
        .join(hist_src, on=["symbol", "date"], how="left")
        .join(facts_src, on=["sector_id", "date"], how="left")
    )
    valid_amt = pl.when(pl.col("amount").is_finite() & (pl.col("amount") > 0)).then(pl.col("amount").cast(pl.Float64))
    big_yang_thresh = (
        pl.when(pl.col("board") == "main").then(0.07)
        .when(pl.col("board") == "chinext").then(0.11)
    )
    frame = frame.sort("sector_id", "symbol", "date").with_columns(
        valid_amt.rank("min", descending=True).over(["sector_id", "date"]).alias("branch_amount_rank"),
    ).with_columns(
        (
            pl.col("signal_limit_up").eq(False)
            & pl.col("close").is_finite()
            & pl.col("open").is_finite()
            & (pl.col("close") > pl.col("open"))
            & (pl.col("change_pct") >= big_yang_thresh - 1e-12)
            & (pl.col("branch_amount_rank") <= 3)
        ).fill_null(False).cast(pl.Int32).alias("big_yang_top3")
    ).with_columns(
        pl.col("big_yang_top3").rolling_sum(20, min_samples=1).over(["sector_id", "symbol"]).alias("big_yang_top3_20d")
    )
    eff_expr = (
        ((pl.col("seals").cast(pl.Float64) + 0.5 * pl.col("big_yang_top3_20d").cast(pl.Float64)) * 18.0
         + pl.col("consecutive_limit_ups").cast(pl.Float64) * 14.0)
        .clip(upper_bound=100.0)
        if has_seals
        else pl.col("identity_score").cast(pl.Float64)
    )
    scoped = pl.col("in_scope") & pl.col("board").is_in(list(LIQUIDITY))
    threshold = (pl.when(pl.col("board") == "main").then(LIQUIDITY["main"])
                 .when(pl.col("board") == "chinext").then(LIQUIDITY["chinext"]))
    day = pl.col("date")
    excess = (pl.col("change_pct") - pl.col("branch_change")).filter(pl.col("branch_change") < 0)
    frame = frame.with_columns(
        eff_expr.alias("effective_identity_score"),
        scoped.alias("in_scope_ok"),
        threshold.alias("liquidity_threshold"),
    ).filter(day.is_in(calendar[-14:]))

    keys = SORT["dragon"]

    def standings(sessions):
        target = sessions[-1]
        daily = frame.filter(day.is_in(sessions[-10:])).group_by("sector_id", "symbol").agg(
            pl.when(excess.count() >= 3).then(excess.mean()).alias("divergence"),
            day.filter(day.is_in(sessions[-6:]) & (pl.col("signal_limit_up") | pl.col("breakout_20d_close"))).min().alias("first"),
            pl.col(
                "identity_score", "effective_identity_score", "high_proximity",
                "max_boards", "consecutive_limit_ups", "return_20d", "branch_return_20d",
            ).filter(day == target).first(),
            (pl.col("return_10d") - pl.col("branch_return_10d")).filter(day == target).first().alias("excess"),
            ((pl.col("return_20d") - pl.col("branch_return_20d")).round(12)).filter(day == target).first().alias("excess_20d"),
            pl.col("amount").cast(pl.Float64).filter(day.is_in(sessions[-5:])).max().alias("a_base"),
            pl.first("in_scope_ok"),
            pl.first("liquidity_threshold"),
        ).with_columns(
            (pl.col("in_scope_ok") & (pl.col("a_base") >= pl.col("liquidity_threshold"))).alias("eligible_cand"),
        ).sort(
            ["sector_id", "excess_20d", *keys, "symbol"],
            descending=[False, True, True, False, True, True, False],
            nulls_last=True,
        )
        top_excess_winner = (
            pl.col("symbol")
            .filter(pl.col("eligible_cand").eq(True) & pl.col("excess_20d").is_not_null())
            .first()
            .over("sector_id")
        )
        daily = daily.with_columns(
            pl.when(pl.col("excess_20d").is_null())
            .then(None)
            .when(pl.col("eligible_cand").eq(True))
            .then((pl.col("symbol") == top_excess_winner).fill_null(False))
            .when(pl.col("eligible_cand").eq(False))
            .then(False)
            .otherwise(None)
            .alias("is_top_excess_20d")
        )
        highest_expr = (
            (pl.col("consecutive_limit_ups") >= 3)
            & (pl.col("consecutive_limit_ups") == pl.col("max_boards"))
        )
        trend_expr = (
            (pl.col("return_20d") >= 0.30 - 1e-12)
            & (pl.col("excess_20d") >= 0.25 - 1e-12)
            & pl.col("is_top_excess_20d")
            & (pl.col("effective_identity_score") >= 45.0 - 1e-12)
            & (pl.col("high_proximity") >= 0.85 - 1e-12)
        )
        return daily.with_columns(
            (highest_expr | trend_expr).alias("dragon_raw"),
        ).with_columns(
            (pl.col("eligible_cand") & pl.col("dragon_raw")).alias("dragon_candidate"),
        )

    # 每个历史日只用当时的排序证据，保留各分支按①②选出的唯一胜者。
    history = []
    for offset in (4, 3, 2, 1):
        daily = standings(calendar[:-offset]).sort(
            ["sector_id", *keys, "symbol"], descending=[False, True, False, True, True, False], nulls_last=True)
        winner = pl.col("symbol").filter(pl.col("dragon_candidate")).first().over("sector_id")
        step = daily.select("sector_id", "symbol",
            pl.when(pl.col("dragon_candidate").is_not_null())
            .then((pl.col("symbol") == winner).fill_null(False)).alias("won"))
        if offset == 1:
            for r in step.filter(pl.col("won").eq(True)).select("sector_id", "symbol").to_dicts():
                prev_dragon_by_sector[r["sector_id"]].add(r["symbol"])
        history.append(step)
    previous = pl.concat(history).group_by("sector_id", "symbol").agg(
        pl.when(pl.col("won").any()).then(True).when(pl.col("won").count() == 4).then(False).alias("previous_dragon"))
    grouped = standings(calendar).rename({"max_boards": "branch_height"}).join(previous, on=["sector_id", "symbol"])
    result = {(r["sector_id"], r["symbol"]): r for r in grouped.to_dicts()}
    if return_prev_dragons:
        return result, prev_dragon_by_sector
    return result


def _effective_identity(values, facts):
    if "effective_identity_score" in values:
        return values["effective_identity_score"]
    if "effective_identity_score" in facts:
        return facts["effective_identity_score"]
    return values.get("identity_score")


def criteria_for(obs, branch, facts, tier):
    v, board = obs["values"], obs["board"]

    def test(key, threshold, op="ge"):
        return compare(v.get(key), threshold, op)

    boards = v["consecutive_limit_ups"]
    cap = maximum(v.get("amount_day"), v.get("amount_mean_5d"))
    switch = tier == "defensive_converge" and not branch["is_persistent"]
    height = facts.get("branch_height")
    eff_id = _effective_identity(v, facts)
    excess_20d = facts.get("excess_20d")
    if excess_20d is None and finite(v.get("return_20d")) and finite(facts.get("branch_return_20d")):
        excess_20d = round(v["return_20d"] - facts["branch_return_20d"], 12)
    is_top_excess_20d = facts.get("is_top_excess_20d")
    dragon = {
        "highest": all_of(test("consecutive_limit_ups", 3), boards == height if height is not None else None),
        "trend": all_of(
            test("return_20d", .30),
            compare(excess_20d, .25),
            is_top_excess_20d,
            compare(eff_id, 45),
            test("high_proximity", .85),
        ),
        "recent": all_of(facts.get("previous_dragon"), test("distance_bull_bear", -.03)),
    }
    criteria = {
        "dragon": any_of(*dragon.values()),
        "core_cap": all_of(compare(cap, CORE_CAP[board]), any_of(test("return_20d", .15), test("return_10d", .08)), any_of(test("distance_ma20", 0, "gt"),
                           test("distance_bull_bear", 0, "gt")), test("high_proximity", .8), compare(facts.get("excess"), 0, "gt")),
        "relay": any_of(boards == 2 if boards is not None else None, all_of(test("limit_up_count_5d", 2),
                           any_of(v["signal_limit_up"], all_of(test("change_pct", 0, "gt"), v["touched_limit_up"])))),
        "catch_up": all_of(branch["is_persistent"] or switch, test("return_20d_prior", .25, "lt"),
                           any_of(all_of(v["signal_limit_up"], boards == 1 if boards is not None else None),
                                  all_of(test("change_pct", .07), v["breakout_20d_close"], test("amount_ratio_20d", 1.3)))),
        "chinext_elastic": all_of(board == "chinext", any_of(test("change_pct", .10), all_of(
            test("return_5d", .15), test("acceleration_5_20", .45), test("return_20d", .60, "lt")))),
    }
    return criteria, {"dragon": dragon, "switch": switch, "capacity_amount": cap,
                      "divergence": facts.get("divergence"), "first": facts.get("first"), "excess": facts.get("excess"),
                      "effective_identity_score": eff_id, "excess_20d": excess_20d,
                      "branch_return_20d": facts.get("branch_return_20d"), "is_top_excess_20d": is_top_excess_20d}


SORT = {
    "dragon": ("divergence", "first", "effective_identity_score", "high_proximity"),
    "core_cap": ("divergence", "excess", "capacity_amount"),
    "catch_up": ("amount_ratio_20d", "return_20d_prior"),
    "chinext_elastic": ("divergence", "effective_identity_score"),
}


def sort_keys(niche, record, evidence):
    values = record["observation"]["values"]
    keys = []
    for key in SORT["dragon" if niche == "relay" else niche]:
        value = evidence.get(key)
        if value is None:
            value = values.get(key)
        if value is None and key == "effective_identity_score":
            value = evidence.get("identity_score", values.get("identity_score"))
        keys.append((value is None, value if value is None or key in ("first", "return_20d_prior") else -value))
    return (*keys, record["symbol"])


def allocate(records, branches, calendar, route):
    facts, prev_dragon_by_sector = competition_facts(branches, calendar, return_prev_dragons=True)
    top_ids = [b["id"] for b in branches["top"]]
    mid_health_map = compute_branch_mid_health(
        branches["history"],
        branches["members"],
        top_ids,
        prev_dragon_by_sector,
        calendar[-1],
        calendar[-2] if len(calendar) >= 2 else "",
    )
    for b in branches["top"]:
        health = mid_health_map.get(b["id"]) or {
            "mid_sample_count": 0,
            "mid_big_loss_rate": None,
            "mid_avg_change": None,
            "rotation_degraded": False,
        }
        b["mid_health"] = health
        b["rotation_degraded"] = bool(health["rotation_degraded"])
    memberships = defaultdict(list)
    for sector, symbol in branches["members"].select("sector_id", "symbol").iter_rows():
        memberships[sector].append(symbol)
    selected = []
    for b in branches["top"]:
        ref = {k: b[k] for k in ("id", "name", "rank", "score", "is_persistent")}
        if "intraday_climax_divergence" in b:
            ref["intraday_climax_divergence"] = b["intraday_climax_divergence"]
        ref["mid_health"] = b["mid_health"]
        ref["rotation_degraded"] = b["rotation_degraded"]
        candidates = []
        for symbol in memberships[b["id"]]:
            if symbol not in records:
                continue
            row = records[symbol]
            obs = row["observation"]
            if obs.get("primary_branch"):
                obs["related_branches"].append(ref)
                continue
            obs.update(primary_branch=ref, related_branches=[])
            member_fact = facts.get((b["id"], symbol), {})
            obs["values"]["effective_identity_score"] = member_fact.get("effective_identity_score")
            if obs["eligibility"]["value"] is True:
                obs["liquidity"] = liquidity_check(obs["values"], obs["board"])
                if obs["liquidity"]["passed"] is True:
                    criteria, evidence = criteria_for(obs, b, member_fact, route["tier"])
                    candidates.append((row, criteria, evidence))
        filled = set()
        for niche, slot in SLOTS.items():
            ranked = sorted((r for r in candidates if r[1][niche] is True and r[0]["symbol"] not in filled),
                            key=lambda r: sort_keys(niche, r[0], r[2]))
            if niche == "dragon":
                ranked = ranked[:1]
            for rank, (row, criteria, evidence) in enumerate(ranked, 1):
                filled.add(row["symbol"])
                obs = row["observation"]
                obs["niche"] = {"id": niche, "label": LABELS[niche], "rank": rank,
                                "evidence": {**evidence, "criteria": criteria},
                                "sort_keys": [list(key) if isinstance(key, tuple) else key for key in sort_keys(niche, row, evidence)]}
                limit = BRANCH_LIMIT[b["rank"]]
                decision = "selected"
                if rank > slot:
                    decision = "slot_full"
                elif b["selected_count"] >= limit:
                    decision = "branch_full"
                elif len(selected) >= GLOBAL_LIMIT:
                    decision = "global_full"
                obs["quota"] = {"decision": decision, "slot_limit": slot, "branch_limit": limit}
                if decision == "selected":
                    row["selected"] = True
                    selected.append(row["symbol"])
                    b["selected_count"] += 1
    return selected
