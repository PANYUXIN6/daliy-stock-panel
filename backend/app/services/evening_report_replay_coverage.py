"""沙盒行情诊断：个股价格窗口与概念排名各自使用实际参与计算的范围。"""

from bisect import bisect_right
from datetime import date

import polars as pl

from app.price_limits import parse_listing_date
from app.services.evening_report_inputs import _scope


def theme_member_coverage(audit_themes):
    # 审计包含全部题材，含因缺行情而无强度、无法进入前五的题材。
    eligible = [theme for theme in audit_themes if not theme["exclusion_reason_codes"]]
    return {
        "theme_count": len(eligible),
        "affected_themes": sum(t["missing_count"] > 0 for t in eligible),
        "expected_member_days": sum(
            t["theme_member_count"] * t["strength_window_trade_days"] for t in eligible
        ),
        "missing_member_days": sum(t["missing_count"] for t in eligible),
    }


def valid_prices(prices):
    return prices.filter(
        pl.col("formal")
        & pl.all_horizontal(
            pl.col(c).is_finite() & (pl.col(c) > 0) for c in ("open", "close", "high", "low")
        )
        & pl.col("signal_limit_up").is_not_null()
        & pl.col("signal_limit_down").is_not_null()
    ).select("symbol", pl.col("date").cast(pl.Date))


def history_price_gaps(days, valid, metadata, suspensions, rechecked):
    """按当时已上市的晚报股票核对复权行情和获证停牌，同证券同日只计一次。"""
    listed = {
        row["symbol"]: parse_listing_date(row.get("listing_date")) or date.min
        for row in metadata
        if _scope(row) is True
    }
    listing_dates = sorted(listed.values())
    universe = pl.DataFrame(
        {"symbol": list(listed), "listed": list(listed.values())},
        schema={"symbol": pl.String, "listed": pl.Date},
    )
    # 先核对已复查的原始日线。交易过的每只股票都必须有复权价及涨跌停指标。
    required_days = [date.fromisoformat(d) for d in days if d in rechecked]
    priced = (
        {
            session.isoformat(): set(symbols)
            for session, symbols in valid.filter(pl.col("date").is_in(required_days))
            .group_by("date")
            .agg("symbol")
            .iter_rows()
        }
        if required_days
        else {}
    )
    halts = [
        (r["symbol"], date.fromisoformat(str(r["date"]))) for r in suspensions if r.get("confirmed")
    ]
    if halts:
        valid = valid.vstack(pl.DataFrame(halts, schema=valid.schema, orient="row"))
    counts = dict(
        valid.join(universe, on="symbol")
        .filter(pl.col("date") >= pl.col("listed"))
        .group_by("date")
        .agg(pl.col("symbol").n_unique())
        .iter_rows()
    )
    gaps = []
    for day in days:
        if day in rechecked:
            active = rechecked[day]
            if active is None or not active.issubset(priced.get(day, ())):
                gaps.append(day)
            continue
        session = date.fromisoformat(day)
        expected = bisect_right(listing_dates, session)
        if expected == 0 or counts.get(session, 0) < expected - expected // 100:
            gaps.append(day)
    return gaps
