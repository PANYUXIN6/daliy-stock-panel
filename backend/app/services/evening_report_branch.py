"""在同一概念成员集合上计算分支截面与历史强度。"""
from __future__ import annotations

import polars as pl

from app.services.evening_report_classification import exclusion
from app.services.evening_report_values import values_frame

WEIGHTS = {"W": .30, "H": .25, "P6": .25, "V": .20}


def concept_members(memberships):
    members = memberships.filter(pl.col("source") == "concept").unique(subset=["sector_id", "symbol"])
    labels = members.group_by("sector_id").agg(pl.first("sector_name"), pl.len().alias("size"))
    ids = [row["sector_id"] for row in labels.filter(pl.col("size").is_between(4, 120)).to_dicts()
           if not exclusion(row["sector_name"]) and not exclusion(row["sector_id"])]
    return members.filter(pl.col("sector_id").is_in(ids)).select("sector_id", "sector_name", "symbol")


def member_facts(history, members, metadata, days):
    grid = members.join(pl.DataFrame({"date": days}), how="cross").join(history, on=["date", "symbol"], how="left")
    grid = grid.join(metadata.select("symbol", "board"), on="symbol", how="left")
    sealed, change, height = pl.col("signal_limit_up"), pl.col("change_pct"), pl.col("consecutive_limit_ups")
    known = (sealed | (~sealed & change.is_not_null())).fill_null(False)
    capacity = pl.when(pl.col("board") == "main").then(1e9).when(pl.col("board") == "chinext").then(1.5e9)
    cap_hit = (change > 0) & (pl.col("amount") >= capacity)
    top_returns = pl.col("return_10d").drop_nulls().sort(descending=True)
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


def branch_scores(facts, day, calendar):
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
    ).with_columns(
        pl.when(pl.col("vol_ratio").is_not_null() | pl.col("n_cap").is_not_null())
        .then((_percentile("vol_ratio") + _percentile("n_cap")) / 2).alias("V")
    ).with_columns(_percentile(key).alias("pct_" + key) for key in WEIGHTS).with_columns(
        sum(pl.col("pct_" + key) * weight for key, weight in WEIGHTS.items()).alias("score")
    ).sort(["score", "W", "P6", "n_cap", "sector_id"], descending=[True, True, True, True, False], nulls_last=True)
    return [
        {"id": row["sector_id"], "name": row["name"], "rank": rank, "score": row["score"],
         "member_count": row["member_count"], "missing_count": row["missing_count"], "c_top10": row["c_top10"],
         "dims": {key: row[key] for key in (*WEIGHTS, "vol_ratio", "n_cap")},
         "pct": {key: row["pct_" + key] for key in WEIGHTS},
         "dimension_unknown": [key for key in WEIGHTS if row[key] is None]}
        for rank, row in enumerate(ranked.to_dicts(), 1)
    ]


def rank_branches(inputs, calendar, halts):
    days = calendar[-27:]
    members = concept_members(inputs.memberships)
    history = values_frame(inputs.prices, calendar, days, halts)
    facts = member_facts(history, members, inputs.metadata, days)
    previous = branch_scores(facts, days[-2], calendar)
    previous_ids = {r["id"] for r in previous[:5]}
    ranked = branch_scores(facts, days[-1], calendar)
    prior_facts = facts.filter((pl.col("date") == days[-2]) & (pl.col("valid") > 0))
    for r in ranked[:5]:
        r.update(is_persistent=r["c_top10"] >= 2 or r["id"] in previous_ids,
                 persistence_partial=prior_facts.is_empty(), selected_count=0)
    return {"top": ranked[:5], "all": ranked, "previous_top_ids": previous_ids,
            "members": members, "history": history, "facts": facts,
            "metadata": inputs.metadata.select("symbol", "board", "in_scope")}
