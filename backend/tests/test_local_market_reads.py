"""浏览只能消费后台结果；冷缓存和残缺分钟均不能触发供应商请求。"""
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import indices, kline
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet


class Repo:
    def __init__(self, data_dir):
        self.store = SimpleNamespace(data_dir=data_dir)
        self.rows = pl.DataFrame({
            "symbol": ["600000.SH", "000001.SH", "000001.SH"], "asset": ["stock", "index", "index"],
            "datetime": [datetime(2026, 10, 9, 10)] * 2 + [datetime(2026, 10, 8, 10)],
            "close": [10.5, 3120.0, 3100.0],
        })

    def resolve_asset_type(self, symbol):
        return "index" if symbol == "000001.SH" else "stock"

    def get_instruments(self):
        return pl.DataFrame()

    def get_index_instruments(self):
        return pl.DataFrame({"symbol": ["000001.SH"], "name": ["上证指数"]})

    def get_daily_asset(self, *args, **kwargs):
        return pl.DataFrame()

    get_index_daily = get_daily_asset

    def get_minute(self, symbol, day, *, asset_type):
        return self.get_minute_batch([symbol], day, asset_type=asset_type)

    def latest_minute_date(self, symbol, *, asset_type):
        return self.rows.filter(pl.col("symbol") == symbol, pl.col("asset") == asset_type)["datetime"].dt.date().max()

    def latest_minute_date_global(self, *, asset_type):
        return self.rows.filter(pl.col("asset") == asset_type)["datetime"].dt.date().max()

    def get_minute_batch(self, symbols, day, *, asset_type):
        return self.rows.filter(
            pl.col("symbol").is_in(symbols),
            pl.col("datetime").dt.date() == day,
            pl.col("asset") == asset_type,
        ).drop("asset")

    def get_etf_symbol_set(self):
        return {"510300.SH"}

    def get_index_symbol_set(self):
        return {"000001.SH"}


@pytest.fixture
def local_client(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(kline.router)
    app.include_router(indices.router)
    app.state.repo = Repo(tmp_path)
    app.state.capabilities = CapabilitySet({Cap.KLINE_MINUTE_BATCH: CapabilityLimits()})
    forbidden = Mock(side_effect=AssertionError("浏览不得调用供应商"))
    for name in ("sync_daily_batch", "sync_minute_batch", "get_client"):
        monkeypatch.setattr(kline.kline_sync, name, forbidden)
    monkeypatch.setattr(kline, "cn_today", lambda: date(2026, 10, 9))
    monkeypatch.setattr(indices, "cn_today", lambda: date(2026, 10, 9))
    return TestClient(app), app.state.repo, forbidden


@pytest.mark.parametrize("path", ["/api/kline/daily", "/api/index/daily"])
def test_empty_daily_does_not_fetch(local_client, path):
    client, _, forbidden = local_client
    for _ in range(2):
        response = client.get(path, params={"symbol": "000001.SH", "start_date": "2026-10-01", "end_date": "2026-10-09"})
        assert response.status_code == 200
        assert response.json()["rows"] == []
    forbidden.assert_not_called()


@pytest.mark.parametrize("path,symbol,day,close", [
    ("/api/kline/minute", "600000.SH", "2026-10-09", 10.5),
    ("/api/index/minute", "000001.SH", "2026-10-09", 3120.0),
    ("/api/index/minute", "000001.SH", "2026-10-08", 3100.0),
])
def test_partial_minute_stays_local_even_live(local_client, path, symbol, day, close):
    client, _, forbidden = local_client
    for _ in range(2):
        response = client.get(path, params={"symbol": symbol, "date": day, "live": True})
        assert response.status_code == 200
        body = response.json()
        assert [row["close"] for row in body["rows"]] == [close]
        assert body["source"] == "local" and body["date"] == day
        if path == "/api/index/minute":
            assert body["name"] == "上证指数"
    forbidden.assert_not_called()


@pytest.mark.parametrize("path,symbol", [("/api/kline/minute", "600000.SH"), ("/api/index/minute", "000001.SH")])
def test_empty_minute_does_not_trigger_collection(local_client, path, symbol):
    client, repo, forbidden = local_client
    repo.rows = repo.rows.clear()
    response = client.get(path, params={"symbol": symbol, "date": "2026-10-09", "live": True})
    assert response.status_code == 200
    assert response.json()["rows"] == []
    assert response.json()["source"] == "none"
    forbidden.assert_not_called()


@pytest.mark.parametrize("trading,explicit,expected", [
    (False, False, "2026-09-30"), (None, False, "2026-09-30"),
    (True, False, "2026-10-01"), (False, True, "2026-10-01"),
])
def test_stock_and_watchlist_choose_same_session(local_client, monkeypatch, trading, explicit, expected):
    client, repo, forbidden = local_client
    symbol = "600000.SH"
    monkeypatch.setattr(kline, "cn_today", lambda: date(2026, 10, 1))
    monkeypatch.setattr(kline.trading_day, "is_trading_day", lambda: trading)
    repo.rows = pl.DataFrame({
        "symbol": [symbol], "asset": ["stock"], "datetime": [datetime(2026, 9, 30, 15)], "close": [10.5],
    })
    query = {"date": "2026-10-01"} if explicit else {}
    single = client.get("/api/kline/minute", params={"symbol": symbol, **query}).json()
    batch = client.post("/api/kline/minute-batch", json={"symbols": [symbol], **query}).json()
    assert single["date"] == expected
    expected_prices = [10.5] if expected == "2026-09-30" else []
    assert [row["close"] for row in single["rows"]] == expected_prices
    assert [row["close"] for row in batch["data"].get(symbol, [])] == expected_prices
    forbidden.assert_not_called()


def test_explicit_minute_fetch_requires_collection_capability(local_client, monkeypatch):
    client, _, forbidden = local_client
    # 仅有单标的监控权限，不能提交走批量采集接口的任务。
    client.app.state.capabilities = CapabilitySet({Cap.KLINE_MINUTE_BY_SYMBOL: CapabilityLimits()})
    monkeypatch.setattr(kline.kline_sync.preferences, "get_minute_data_provider", lambda: "tickflow")
    response = client.post("/api/kline/minute/fetch", json={"symbol": "600000.SH", "date": "2026-10-09"})
    assert response.status_code == 403
    forbidden.assert_not_called()


def test_batch_returns_only_saved_asset_bars_and_filters_since(local_client):
    client, repo, forbidden = local_client
    stock, etf, index = "600000.SH", "510300.SH", "000001.SH"
    # 开头、中间及尾部均有缺口。ETF、指数必须走各自的本地分区。
    repo.rows = pl.DataFrame({
        "symbol": [stock, stock, etf, index], "asset": ["stock", "stock", "etf", "index"],
        "datetime": [datetime(2026, 10, 9, 10, minute) for minute in (0, 2, 0, 0)],
        "close": [10.5, 10.6, 4.2, 3120.0],
    })
    query = {"symbols": [stock, etf, index, "600001.SH"], "date": "2026-10-09"}
    url = "/api/kline/minute-batch"
    full = client.post(url, json=query).json()
    assert full["full_minute_local"] and not full["incremental"]
    assert {symbol: [r["close"] for r in rows] for symbol, rows in full["data"].items()} == {
        stock: [10.5, 10.6], etf: [4.2], index: [3120.0],
    }
    for since in ("2026-10-09T10:02:00", "2026-10-09T02:02:00Z"):
        response = client.post(url, json={**query, "since": since, "prefer_local": True})
        assert response.status_code == 200
        result = response.json()
        assert result["incremental"]
        assert result["data"] == {stock: [full["data"][stock][-1]]}
    forbidden.assert_not_called()
