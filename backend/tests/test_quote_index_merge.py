"""回归测试: 实时指数 merge 不截断盘后管道写入的全量分区 (PR #46 问题 3)。"""
from datetime import date

import polars as pl

from app.tickflow.repository import DataStore, KlineRepository


def _enriched_row(symbol: str, close: float, dt: date) -> dict:
    return {
        "symbol": symbol, "date": dt,
        "open": close, "high": close, "low": close, "close": close,
        "volume": 1000, "amount": 10000.0,
        "quote_ts": 1753700400000,
    }


def test_merge_live_enriched_preserves_full_index_partition(tmp_path):
    """盘后管道 flush 写入全量指数后, 实时 merge 部分指数不丢已有数据。"""
    repo = KlineRepository(DataStore(tmp_path))
    dt = date(2026, 7, 28)

    # 模拟盘后管道: flush 写入全量 3 只指数
    full_df = pl.DataFrame([
        _enriched_row("000001.SH", 3000.0, dt),
        _enriched_row("399001.SZ", 10000.0, dt),
        _enriched_row("399006.SZ", 2000.0, dt),
    ])
    repo.flush_live_enriched_asset("index", full_df)

    # 模拟实时刷新: 只 merge 核心指数 1 只 (价格更新)
    partial_df = pl.DataFrame([
        _enriched_row("000001.SH", 3001.0, dt),
    ])
    repo.merge_live_enriched_asset("index", partial_df)

    # 验证: 分区文件仍有 3 只指数, 000001.SH 价格已更新, 其他指数未丢失
    out = tmp_path / "kline_index_enriched" / f"date={dt.isoformat()}" / "part.parquet"
    result = pl.read_parquet(out)
    assert len(result) == 3, f"merge 后分区应有 3 只指数, 实际 {len(result)}"

    sh = result.filter(pl.col("symbol") == "000001.SH")
    assert sh["close"][0] == 3001.0, "merge 应更新 000001.SH 价格"

    sz = result.filter(pl.col("symbol") == "399001.SZ")
    assert sz["close"][0] == 10000.0, "399001.SZ 不应被 merge 覆盖"

    cyb = result.filter(pl.col("symbol") == "399006.SZ")
    assert cyb["close"][0] == 2000.0, "399006.SZ 不应被 merge 覆盖"


def test_merge_live_daily_preserves_full_index_partition(tmp_path):
    """日K merge 同样不截断全量分区。"""
    repo = KlineRepository(DataStore(tmp_path))
    dt = date(2026, 7, 28)

    # 盘后管道 flush 写入全量 3 只指数日K
    full_df = pl.DataFrame([
        {"symbol": "000001.SH", "date": dt, "open": 3000.0, "high": 3010.0,
         "low": 2990.0, "close": 3000.0, "volume": 1000, "amount": 10000.0},
        {"symbol": "399001.SZ", "date": dt, "open": 10000.0, "high": 10010.0,
         "low": 9990.0, "close": 10000.0, "volume": 2000, "amount": 20000.0},
        {"symbol": "399006.SZ", "date": dt, "open": 2000.0, "high": 2010.0,
         "low": 1990.0, "close": 2000.0, "volume": 3000, "amount": 30000.0},
    ])
    repo.flush_live_daily_asset("index", full_df)

    # 实时 merge 部分指数
    partial_df = pl.DataFrame([
        {"symbol": "000001.SH", "date": dt, "open": 3000.0, "high": 3010.0,
         "low": 2990.0, "close": 3001.0, "volume": 1000, "amount": 10000.0},
    ])
    repo.merge_live_daily_asset("index", partial_df)

    out = tmp_path / "kline_index_daily" / f"date={dt.isoformat()}" / "part.parquet"
    result = pl.read_parquet(out)
    assert len(result) == 3, f"merge 后分区应有 3 只指数, 实际 {len(result)}"
    assert result.filter(pl.col("symbol") == "000001.SH")["close"][0] == 3001.0


def test_index_live_write_without_monitor_rules(monkeypatch) -> None:
    """默认配置无指数监控规则时, 核心指数仍 merge/flush live enriched。

    核心四只每轮已显式拉取, 写盘不得再门控 has_asset_rules("index"),
    否则盘中 kline_index_enriched 停在上一交易日, 读侧无法注入当日K。
    """
    from datetime import datetime
    from datetime import time as dt_time
    from types import SimpleNamespace

    import app.services.quote_service as qs_module
    from app.market_time import CN_TZ, cn_today
    from app.services.quote_service import QuoteService

    class _Engine:
        def has_asset_rules(self, asset_type: str) -> bool:
            return False

    class _Repo:
        def __init__(self) -> None:
            self.merge_calls: list[tuple[str, list[str]]] = []

        def get_index_symbol_set(self) -> set:
            return set()

        def get_etf_instruments(self):
            return pl.DataFrame()

        def flush_live_daily(self, df) -> None:
            return None

        def flush_live_daily_asset(self, asset_type: str, df) -> None:
            return None

        def merge_live_daily_asset(self, asset_type: str, df) -> None:
            self.merge_calls.append((asset_type, df["symbol"].to_list()))

    qs = QuoteService()
    repo = _Repo()
    qs._repo = repo
    qs._app_state = SimpleNamespace(monitor_engine=_Engine())
    flush_calls: list[tuple[str, bool, list[str]]] = []
    monkeypatch.setattr(qs_module, "_persist_last_fetch", lambda ms: None)
    monkeypatch.setattr(qs, "_update_volume_delta", lambda *a, **k: None)
    monkeypatch.setattr(qs, "_evaluate_monitors", lambda *a, **k: None)
    monkeypatch.setattr(qs, "_broadcast_quote_updated", lambda: None)
    monkeypatch.setattr(
        qs,
        "_flush_live_enriched",
        lambda df, extra=None, asset_type="stock", merge=False: flush_calls.append(
            (asset_type, merge, df["symbol"].to_list())
        ),
    )

    ts = int(datetime.combine(cn_today(), dt_time(10, 0), tzinfo=CN_TZ).timestamp() * 1000)
    qs._process_full_market_records(
        [{
            "symbol": "000001.SH",
            "last_price": 3001.0,
            "open": 3000.0,
            "high": 3010.0,
            "low": 2990.0,
            "volume": 1000,
            "amount": 10000.0,
            "timestamp": ts,
        }],
        t0=0.0,
        now_ts=0.0,
    )

    assert repo.merge_calls == [("index", ["000001.SH"])]
    assert ("index", True, ["000001.SH"]) in flush_calls


def test_mixed_batch_computes_index_change_fields_when_stock_has_them(monkeypatch) -> None:
    """单批构帧中股票携带 change_pct/change_amount 而指数缺失时，指数仍按 last_price/prev_close 补算。"""
    from datetime import datetime
    from datetime import time as dt_time

    import pytest

    import app.services.quote_service as qs_module
    from app.market_time import CN_TZ, cn_today
    from app.services.quote_service import QuoteService

    qs = QuoteService()
    monkeypatch.setattr(qs_module, "_persist_last_fetch", lambda ms: None)
    monkeypatch.setattr(qs, "_update_volume_delta", lambda *a, **k: None)
    monkeypatch.setattr(qs, "_broadcast_quote_updated", lambda: None)

    ts = int(datetime.combine(cn_today(), dt_time(10, 0), tzinfo=CN_TZ).timestamp() * 1000)
    records = [
        # 自定义源股票自带 change_pct/change_amount
        {
            "symbol": "600000.SH", "last_price": 10.5, "prev_close": 10.0,
            "open": 10.1, "high": 10.6, "low": 10.0, "volume": 1000.0, "amount": 10500.0,
            "change_pct": 0.05, "change_amount": 0.5, "timestamp": ts,
        },
        # 自定义源指数缺失 change_pct/change_amount，在单批构帧后会继承 null 列
        {
            "symbol": "000001.SH", "last_price": 3030.0, "prev_close": 3000.0,
            "open": 3005.0, "high": 3040.0, "low": 2995.0, "volume": 50000.0, "amount": 1.5e8,
            "timestamp": ts,
        },
        # 自带值指数应保留原始字段口径（小数 -> 百分数）
        {
            "symbol": "399001.SZ", "last_price": 10200.0, "prev_close": 10000.0,
            "open": 10050.0, "high": 10250.0, "low": 10000.0, "volume": 40000.0, "amount": 1.2e8,
            "change_pct": 0.025, "change_amount": 250.0, "timestamp": ts,
        },
        # prev_close == 0 不产生 inf
        {
            "symbol": "399006.SZ", "last_price": 2000.0, "prev_close": 0.0,
            "open": 2000.0, "high": 2000.0, "low": 2000.0, "volume": 100.0, "amount": 2e5,
            "timestamp": ts,
        },
    ]

    qs._process_full_market_records(records, t0=0.0, now_ts=0.0)
    cached = qs._index_quotes_cache
    assert cached is not None and cached.height == 3

    sh = cached.filter(pl.col("symbol") == "000001.SH")
    assert sh["change_pct"][0] == pytest.approx(1.0)
    assert sh["change_amount"][0] == pytest.approx(30.0)

    sz = cached.filter(pl.col("symbol") == "399001.SZ")
    assert sz["change_pct"][0] == pytest.approx(2.5)
    assert sz["change_amount"][0] == pytest.approx(250.0)

    cyb = cached.filter(pl.col("symbol") == "399006.SZ")
    assert cyb["change_pct"][0] is None
    assert cyb["change_amount"][0] == pytest.approx(2000.0)
