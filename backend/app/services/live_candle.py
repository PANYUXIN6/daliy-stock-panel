"""按北京时间读取单股已缓存的实时日线。"""

import logging

logger = logging.getLogger(__name__)


def latest_live_candle(
    repo, quote_service, symbol, asset_type, today, *, refresh_asset=False, fields=()
):
    if asset_type == "stock":
        qs = quote_service
        if qs is None:
            return None
        df_today, enriched_date = qs.get_enriched_today()
    elif asset_type in {"etf", "index"}:
        df_today, enriched_date = repo.get_enriched_latest_asset(
            asset_type,
            refresh=refresh_asset,
        )
    else:
        return None
    if df_today.is_empty():
        return None

    # 非交易日(周末/假日)缓存日期 != 北京今天, 跳过注入避免产生重复蜡烛。
    # 必须用 cn_today(): 美洲时区主机整个 A 股交易时段本地日期落后北京一天,
    # 旧代码盘中直接丢K。UTC 主机盘中(UTC 1:30-7:00)本地日期与北京相同, 并不丢K;
    # UTC 的旧症状是北京 00:00-08:00 把昨日残留快照误当实时K注入。
    if not enriched_date or enriched_date != today:
        return None

    # 查找该 symbol 的实时 enriched 行
    import polars as pl

    try:
        q = df_today.filter(pl.col("symbol") == symbol).to_dicts()
        if not q:
            return None
        q = q[0]
    except Exception:
        logger.exception("live candle read failed: %s", symbol)
        return None

    close_price = q.get("close")
    if not close_price or close_price <= 0:
        return None

    # 沿用完整日K接口原有的实时行投影, 避免增量接口形成第二套字段契约。
    # API 在非交易时段可能返回 open/high/low=0, 用 close 填充避免异常蜡烛。
    raw_open = q.get("open")
    raw_high = q.get("high")
    raw_low = q.get("low")
    live_row = {
        "date": str(enriched_date),
        "symbol": symbol,
        "open": raw_open if raw_open and raw_open > 0 else close_price,
        "high": raw_high if raw_high and raw_high > 0 else close_price,
        "low": raw_low if raw_low and raw_low > 0 else close_price,
        "close": close_price,
        "volume": q.get("volume"),
        "amount": q.get("amount"),
        "change_pct": q.get("change_pct"),
        "is_live": True,
    }
    for key in (
        "ma5",
        "ma10",
        "ma20",
        "ma30",
        "ma60",
        "bull_bear_line",
        "macd_dif",
        "macd_dea",
        "macd_hist",
        "kdj_k",
        "kdj_d",
        "kdj_j",
        "boll_upper",
        "boll_lower",
        "rsi_6",
        "rsi_14",
        "rsi_24",
        "atr_14",
        "vol_ratio_5d",
        *fields,
    ):
        if key not in live_row and key in q and q[key] is not None:
            live_row[key] = q[key]
    return live_row
