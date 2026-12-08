"""唯一分支归属、生态位竞争与配额。"""
from collections import defaultdict

import polars as pl

from app.services.evening_report_rules import all_of, any_of, compare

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


def competition_facts(branches, calendar):
    ids = [b["id"] for b in branches["top"]]
    members = branches["members"].filter(pl.col("sector_id").is_in(ids))
    meta = branches["metadata"].select(
        "symbol",
        pl.col("board").cast(pl.String),
        pl.col("in_scope").cast(pl.Boolean),
    )
    frame = members.join(meta, on="symbol", how="left").join(
        branches["history"].filter(pl.col("date").is_in(calendar[-14:])), on="symbol").join(
        branches["facts"].select("sector_id", "date", "branch_change", "branch_return_10d", "max_boards"),
        on=["sector_id", "date"])
    day = pl.col("date")
    dragon = (((pl.col("consecutive_limit_ups") >= 3) & (pl.col("consecutive_limit_ups") == pl.col("max_boards"))) |
              ((pl.col("return_20d") >= .45) & (pl.col("identity_score") >= 45) & (pl.col("high_proximity") >= .85)))
    scoped = pl.col("in_scope") & pl.col("board").is_in(list(LIQUIDITY))
    threshold = (pl.when(pl.col("board") == "main").then(LIQUIDITY["main"])
                 .when(pl.col("board") == "chinext").then(LIQUIDITY["chinext"]))
    excess = (pl.col("change_pct") - pl.col("branch_change")).filter(pl.col("branch_change") < 0)
    frame = frame.sort("sector_id", "symbol", "date").with_columns(
        dragon.alias("dragon_raw"), scoped.alias("in_scope_ok"), threshold.alias("liquidity_threshold"))

    def standings(sessions):
        return frame.filter(day.is_in(sessions[-10:])).group_by("sector_id", "symbol").agg(
            pl.when(excess.count() >= 3).then(excess.mean()).alias("divergence"),
            day.filter(day.is_in(sessions[-6:]) & (pl.col("signal_limit_up") | pl.col("breakout_20d_close"))).min().alias("first"),
            pl.col("identity_score", "high_proximity", "dragon_raw", "max_boards")
            .filter(day == sessions[-1]).first(),
            (pl.col("return_10d") - pl.col("branch_return_10d")).filter(day == sessions[-1]).first().alias("excess"),
            pl.col("amount").cast(pl.Float64).filter(day.is_in(sessions[-5:])).max().alias("a_base"),
            pl.first("in_scope_ok"),
            pl.first("liquidity_threshold"),
        ).with_columns(
            (pl.col("in_scope_ok") & (pl.col("a_base") >= pl.col("liquidity_threshold")) & pl.col("dragon_raw"))
            .alias("dragon_candidate")
        )

    # 每个历史日只用当时的排序证据，保留各分支按①②选出的唯一胜者。
    keys = SORT["dragon"]
    history = []
    for offset in (4, 3, 2, 1):
        daily = standings(calendar[:-offset]).sort(
            ["sector_id", *keys, "symbol"], descending=[False, True, False, True, True, False], nulls_last=True)
        winner = pl.col("symbol").filter(pl.col("dragon_candidate")).first().over("sector_id")
        history.append(daily.select("sector_id", "symbol",
            pl.when(pl.col("dragon_candidate").is_not_null())
            .then((pl.col("symbol") == winner).fill_null(False)).alias("won")))
    previous = pl.concat(history).group_by("sector_id", "symbol").agg(
        pl.when(pl.col("won").any()).then(True).when(pl.col("won").count() == 4).then(False).alias("previous_dragon"))
    grouped = standings(calendar).rename({"max_boards": "branch_height"}).join(previous, on=["sector_id", "symbol"])
    return {(r["sector_id"], r["symbol"]): r for r in grouped.to_dicts()}


def criteria_for(obs, branch, facts, tier):
    v, board = obs["values"], obs["board"]

    def test(key, threshold, op="ge"):
        return compare(v.get(key), threshold, op)

    boards = v["consecutive_limit_ups"]
    cap = maximum(v.get("amount_day"), v.get("amount_mean_5d"))
    switch = tier == "defensive_converge" and not branch["is_persistent"]
    height = facts.get("branch_height")
    dragon = {
        "highest": all_of(test("consecutive_limit_ups", 3), boards == height if height is not None else None),
        "trend": all_of(test("return_20d", .45), test("identity_score", 45), test("high_proximity", .85)),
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
                      "divergence": facts.get("divergence"), "first": facts.get("first"), "excess": facts.get("excess")}


SORT = {
    "dragon": ("divergence", "first", "identity_score", "high_proximity"),
    "core_cap": ("divergence", "excess", "capacity_amount"),
    "catch_up": ("amount_ratio_20d", "return_20d_prior"),
    "chinext_elastic": ("divergence", "identity_score"),
}


def sort_keys(niche, record, evidence):
    values = record["observation"]["values"]
    keys = []
    for key in SORT["dragon" if niche == "relay" else niche]:
        value = evidence.get(key, values.get(key))
        keys.append((value is None, value if value is None or key in ("first", "return_20d_prior") else -value))
    return (*keys, record["symbol"])


def allocate(records, branches, calendar, route):
    facts = competition_facts(branches, calendar)
    memberships = defaultdict(list)
    for sector, symbol in branches["members"].select("sector_id", "symbol").iter_rows():
        memberships[sector].append(symbol)
    selected = []
    for b in branches["top"]:
        ref = {k: b[k] for k in ("id", "name", "rank", "score", "is_persistent")}
        if "intraday_climax_divergence" in b:
            ref["intraday_climax_divergence"] = b["intraday_climax_divergence"]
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
            if obs["eligibility"]["value"] is True:
                obs["liquidity"] = liquidity_check(obs["values"], obs["board"])
                if obs["liquidity"]["passed"] is True:
                    criteria, evidence = criteria_for(obs, b, facts.get((b["id"], symbol), {}), route["tier"])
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
