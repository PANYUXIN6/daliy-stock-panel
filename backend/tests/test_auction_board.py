from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auction_board as api
from app.api import auth
from app.market_time import CN_TZ
from app.services import auction_board as board
from app.services import auction_quotes, watchlist
from app.services.auth import AuthStore
from app.services.auth_access import install_auth_middleware
from app.services.collector_proxy import collector_owns
from app.services.user_context import UserContext, user_scope

NOW = datetime(2026, 12, 1, 9, 25, 20, tzinfo=CN_TZ)
DAY = NOW.date()
SYMBOL = "600519.SH"


@pytest.fixture
def market(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(board, "cn_now", lambda: NOW)
    folder = tmp_path / "calendar"
    folder.mkdir()
    days = [
        day.isoformat() for i in range(10) if (day := DAY - timedelta(days=9 - i)).weekday() < 5
    ]
    (folder / "trading_days.json").write_text(
        json.dumps({"days": days, "start": days[0], "end": days[-1]})
    )
    monkeypatch.setattr(auction_quotes, "realtime_route", lambda: ("demo", True))
    return SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_instruments=lambda: pl.DataFrame({"symbol": [SYMBOL], "name": ["股票甲"]}),
    )


def quote(symbol=SYMBOL, **fields):
    return {
        "symbol": symbol,
        "open": 10.5,
        "prev_close": 10,
        "last_price": 11,
        "volume": 20,
        **fields,
    }


def daily(root, day, rows):
    path = root / "kline_daily" / f"date={day}"
    path.mkdir(parents=True)
    pl.DataFrame(rows).with_columns(pl.lit(day).alias("date")).write_parquet(path / "part.parquet")


def test_collect_real_units_gate_and_archive_enrichment(
    market, tmp_path, monkeypatch, private_owner
):
    other = "920001.BJ"
    ts = int(NOW.timestamp() * 1000)
    rows = [
        quote(timestamp=ts, amount="--"),
        quote(other, open=0, amount=100.0),
        quote("000001.SH"),
        quote("510300.SH"),
        quote("899050.BJ"),
        quote("900900.SH"),
        quote("000001.SZ", timestamp=ts - 86400000),
        quote("688001.SH", timestamp=ts + 300000),
        quote("300000.SZ", timestamp="无效"),
        quote("301001.SZ", volume=0),
    ]
    fetch = Mock(return_value=rows)
    monkeypatch.setattr(auction_quotes, "fetch_quotes", fetch)
    # 近五个交易日中有停牌日，应继续取更早的有效样本；新股不足五日保留空量比。
    prior = [date(2026, 11, d) for d in (20, 23, 24, 25, 26, 27, 30)]
    for i, day in enumerate(prior):
        halted = day == prior[-2]
        active_rows = [
            {
                "symbol": SYMBOL,
                "open": 0.0 if halted else 10.0,
                "high": 0.0 if halted else 11.0,
                "volume": [8000.0, 90.0, 100.0, 110.0, 150.0, 0.0, 50.0][i],
                "amount": 10.0,
            }
        ]
        if i >= 3:
            active_rows.append({**active_rows[0], "symbol": other})
        daily(tmp_path, day, active_rows)
    board.collect(market)
    assert board.status(tmp_path)["last_count"] == 2
    fetch.assert_called_once_with("demo")
    path = tmp_path / "auction_snapshots" / f"date={DAY}" / "data.parquet"
    before = path.read_bytes()
    frame = pl.read_parquet(path)
    row, new = frame.sort("symbol").to_dicts()
    assert row["quote_ts"] == ts and row["auction_price"] == 10.5 and row["auction_volume"] == 20
    assert row["auction_amount"] == 21000 and row["open_gap_pct"] == pytest.approx(0.05)
    assert row["vol_ma5_prev"] == 100 and row["auction_vol_ratio"] == 48 and row["name"] == "股票甲"
    assert (
        new["auction_price"] == 11
        and new["auction_amount"] == 100
        and new["auction_vol_ratio"] is None
    )
    assert "day0_oc_pct" not in frame.columns
    response = board.overview(tmp_path, DAY)
    assert response["previous_trade_date"] == "2026-11-30"
    assert response["items"][0]["day0_oc_pct"] is None
    # 从盘中 / 盘后不复权日线补当日承接；Web GET 不触发行情源，不改历史归档。
    daily(tmp_path, DAY, [{"symbol": SYMBOL, "open": 10.5, "close": 12.0}])
    group = watchlist.create_group("我的观察池")[1]
    watchlist.add(SYMBOL, group_id=group["id"])
    from app.services.evening_report_store import EveningReportStore

    def published(_store, day, *, view=False):
        assert day == "2026-11-30" and view
        return {
            "records": [
                {
                    "symbol": SYMBOL,
                    "selected": True,
                    "observation": {
                        "primary_branch": {"name": "能源"}, "pool": {"id": "B"}, "niche": {"label":"总龙"},
                        "wave": {"pullback_phase_at_time": "window_closed"},
                        "dip": {"status": "full"},
                    },
                }
            ]
        }

    monkeypatch.setattr(EveningReportStore, "get", published)
    item = board.overview(tmp_path, DAY)["items"][0]
    assert item["day0_oc_pct"] == pytest.approx(12 / 10.5 - 1)
    assert item["day0_pct"] == pytest.approx(0.2)
    assert (
        item["evening_selected"] and item["branch_name"] == "能源" and item["dip_status"] == "full"
    )
    assert item["evening_pool"] == "B" and item["evening_niche"] == "总龙" and item["group_ids"] == [group["id"]]
    with user_scope(UserContext("b" * 32, "guest", tmp_path)):
        response = board.overview(tmp_path, DAY)
        assert not response["groups"] and not response["items"][0]["watchlisted"]
    assert before == path.read_bytes()
    bench = tmp_path / "auction_benchmark"
    bench.mkdir()
    (bench / "date=2026-11-30.json").write_text("{}")
    assert board.dates(tmp_path) == ["2026-12-01", "2026-11-30"]
    assert fetch.call_count == 1


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (NOW.replace(hour=9, minute=25, second=4), "waiting"),
        (NOW.replace(minute=30), "closed"),
        (NOW.replace(day=29, month=11), "non_trading"),
        (NOW + timedelta(days=1), "calendar_unknown"),
    ],
)
def test_no_fetch_outside_confirmed_window(market, tmp_path, monkeypatch, now, expected):
    monkeypatch.setattr(board, "cn_now", lambda: now)
    fetch = Mock()
    monkeypatch.setattr(auction_quotes, "fetch_quotes", fetch)
    assert board.status(tmp_path)["window"] == expected
    with pytest.raises(board.AuctionError) as err:
        board.collect(market)
    assert err.value.status_code == 409 and not fetch.called and not board.dates(tmp_path)


def test_source_failure_and_slow_response_preserve_snapshot(market, tmp_path, monkeypatch):
    monkeypatch.setattr(auction_quotes, "fetch_quotes", lambda name: [quote()])
    board.collect(market)
    archived = (tmp_path / "auction_snapshots" / f"date={DAY}" / "data.parquet").read_bytes()
    failed = Mock(side_effect=TimeoutError("private-source-url"))
    monkeypatch.setattr(auction_quotes, "fetch_quotes", failed)
    with pytest.raises(board.AuctionError) as err:
        board.collect(market)
    assert err.value.status_code == 502 and failed.call_count == 1
    assert "private-source-url" not in board.status(tmp_path)["last_error"]
    monkeypatch.setattr(auction_quotes, "realtime_route", lambda: ("demo", False))
    with pytest.raises(board.AuctionError) as err:
        board.collect(market)
    assert err.value.status_code == 503 and failed.call_count == 1
    monkeypatch.setattr(auction_quotes, "realtime_route", lambda: ("demo", True))
    monkeypatch.setattr(auction_quotes, "fetch_quotes", lambda name: [quote(volume=123456)])
    monkeypatch.setattr(board, "cn_now", Mock(side_effect=[NOW, NOW.replace(minute=30)]))
    with pytest.raises(board.AuctionError) as err:
        board.collect(market)
    assert err.value.status_code == 409
    assert (
        tmp_path / "auction_snapshots" / f"date={DAY}" / "data.parquet"
    ).read_bytes() == archived


def test_schedule_retries_once_and_respects_current_switch(market, tmp_path, monkeypatch):
    failed = Mock(side_effect=OSError("network"))
    monkeypatch.setattr(auction_quotes, "fetch_quotes", failed)
    scheduler = Mock()
    board.run_scheduled(market, scheduler)
    job = scheduler.add_job.call_args
    assert job.kwargs["run_date"] == NOW + timedelta(seconds=60)
    job.args[0](*job.kwargs["args"], **job.kwargs["kwargs"])
    assert failed.call_count == 2 and scheduler.add_job.call_count == 1
    board.set_schedule(tmp_path, False)
    board.run_scheduled(market, scheduler)
    assert failed.call_count == 2


def test_api_roles_and_process_ownership(market, tmp_path):
    for method, path, owner in [
        ("GET", "overview", False),
        ("GET", "dates", False),
        ("GET", "status", True),
        ("POST", "collect", True),
        ("PUT", "schedule", True),
    ]:
        assert collector_owns(method, "/api/auction-board/" + path) is owner
    app = FastAPI()
    app.state.repo = market
    store = app.state.auth_store = AuthStore(tmp_path)
    store.bootstrap("admin", "initial-secret")
    store.create_user("guest", "temporary-secret")
    token, _ = store.login("guest", "temporary-secret", "test", "")
    token, _ = store.change_password(token, "temporary-secret", "new-password")
    app.include_router(api.router)
    install_auth_middleware(app)
    with TestClient(app) as client:
        assert client.get("/api/auction-board/overview").status_code == 401
        client.cookies.set(auth.COOKIE_NAME, token)
        assert client.get("/api/auction-board/dates").json() == {"dates": []}
        assert client.get("/api/auction-board/status").json()["enabled"]
        assert client.post("/api/auction-board/collect").status_code == 403
        assert client.put("/api/auction-board/schedule", json={"enabled": False}).status_code == 403
        token, _ = store.login("admin", "initial-secret", "test", "")
        client.cookies.set(auth.COOKIE_NAME, token)
        assert (
            client.put("/api/auction-board/schedule", json={"enabled": False}).json()["enabled"]
            is False
        )


def test_auction_fetch_uses_effective_realtime_capability_only(monkeypatch):
    from app.data_providers import capabilities

    monkeypatch.setattr(auction_quotes, "base_tier_name", lambda: "free")
    monkeypatch.setattr(capabilities.custom_sources, "list_plugins", lambda: [])
    monkeypatch.setattr(
        capabilities.custom_sources,
        "list_sources",
        lambda: [{"name": "demo", "datasets": ["realtime"]}],
    )
    monkeypatch.setattr(auction_quotes.preferences, "get_realtime_data_provider", lambda: "demo")
    assert auction_quotes.realtime_route() == ("demo", True)
    custom = Mock()
    custom.get_realtime.return_value = [quote()]
    monkeypatch.setattr(auction_quotes.custom, "get_provider", lambda source: custom)
    assert auction_quotes.fetch_quotes("demo") == [quote()]
    monkeypatch.setattr(
        auction_quotes.preferences, "get_realtime_data_provider", lambda: "tickflow"
    )
    assert auction_quotes.realtime_route() == ("tickflow", False)
    monkeypatch.setattr(auction_quotes, "base_tier_name", lambda: "starter")
    assert auction_quotes.realtime_route() == ("tickflow", True)
    builtin = Mock()
    builtin.get_realtime.return_value = pl.DataFrame([quote()])
    monkeypatch.setattr(auction_quotes, "get_provider", lambda source: builtin)
    assert auction_quotes.fetch_quotes("tickflow") == [quote()]
    builtin.get_realtime.assert_called_once_with(universes=["CN_Equity_A"])
