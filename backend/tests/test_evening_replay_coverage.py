from datetime import date

import polars as pl

from app.services.evening_report_replay_coverage import (
    history_price_gaps,
    valid_prices,
)


def test_theme_ranking_includes_unranked_missing_members_and_ignores_exclusions():
    from test_evening_report_observation import observation_inputs

    from app.services.evening_report_engine import build_report

    inputs = observation_inputs()
    symbol = "688888.SH"
    inputs.memberships = pl.concat(
        [
            inputs.memberships,
            pl.DataFrame(
                [
                    {
                        "symbol": symbol,
                        "sector_id": group,
                        "sector_name": group,
                        "source": "concept",
                    }
                    for group in ["未入围的独立题材", "融资融券"]
                ]
            ),
        ],
        how="diagonal",
    )
    report = build_report(inputs)
    assert "未入围的独立题材" not in {b["id"] for b in report["branches"]}
    # 未达到分支最小成分数的概念不进入成员覆盖分母。
    assert report["audit"]["branch_coverage"]["theme_count"] == 5
    inputs.memberships = pl.concat([inputs.memberships, pl.DataFrame([
        {"symbol": symbol, "sector_id": "t0", "sector_name": "产业0", "source": "concept"}]).select(inputs.memberships.columns)])
    assert build_report(inputs)["audit"]["branch_coverage"]["missing_member_days"] == 27


def test_sparse_history_rechecks_expected_symbols_halts_and_listing_dates():
    days = ["2026-10-26", "2026-10-27", "2026-10-28"]
    members = [
        {
            "symbol": s,
            "exchange": "SH",
            "board": "main",
            "type": "stock",
            "security_type": "a_share",
            "is_st": False,
            "listing_date": days[2] if s == "new" else "2025-01-01",
        }
        for s in ("a", "b", "new")
    ]
    quotes = pl.DataFrame(
        [
            {
                "symbol": s,
                "date": date.fromisoformat(d),
                "formal": True,
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "signal_limit_up": False,
                "signal_limit_down": False,
            }
            for d in days
            for s in (("a",) if d == days[0] else ("a", "b", "new"))
        ]
    )
    valid = valid_prices(quotes)
    assert history_price_gaps(days, valid, members, [], {}) == [days[0]]
    assert history_price_gaps(
        days,
        valid,
        members,
        [],
        {
            days[0]: {"a", "b"},
            days[2]: {"a", "b", "new"},
        },
    ) == [days[0]]
    assert (
        history_price_gaps(
            days, valid, members, [{"date": days[0], "symbol": "b", "confirmed": True}], {}
        )
        == []
    )
