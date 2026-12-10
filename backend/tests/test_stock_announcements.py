from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import stock_analysis
from app.config import settings
from app.data_providers import cninfo_announcements as source
from app.market_time import CN_TZ
from app.services import stock_announcements as service
from app.services.auth import AuthStore
from app.services.auth_access import install_auth_middleware
from app.services.collector_proxy import collector_owns


@pytest.fixture
def now(monkeypatch):
    clock = [datetime(2026, 11, 27, 19, 30, tzinfo=CN_TZ)]
    monkeypatch.setattr(service, "cn_now", lambda: clock[0])
    return clock


@pytest.mark.parametrize(("symbol", "column", "plate"), [
    ("600519.SH", "szse", "sh"), ("000001.SZ", "szse", "sz"), ("920001.BJ", "bj", "bj"),
])
def test_official_query_window_dates_and_links(tmp_path, symbol, column, plate, now, monkeypatch):
    code = symbol[:6]
    org = "990000123"
    def get(url, **kwargs):
        return httpx.Response(200, json={"stockList": [{"code": code, "orgId": org}]}, request=httpx.Request("GET", url))

    def post(url, *, data, **kwargs):
        assert (data["column"], data["plate"], data["stock"]) == (column, plate, f"{code},{org}")
        assert data["seDate"] == "2026-11-13~2026-11-30"
        row = {"secCode": code, "announcementTitle": "<em>公司</em>公告", "announcementId": "123",
               "announcementTime": int(datetime(2026, 11, 28, 19, 10, tzinfo=CN_TZ).timestamp() * 1000),
               "adjunctUrl": "https://other.test/copy.pdf"}
        monday = {**row, "announcementId": "124", "adjunctUrl": "finalpage/2026-11-30/124.PDF",
                  "announcementTime": int(datetime(2026, 11, 30, tzinfo=CN_TZ).timestamp() * 1000)}
        return httpx.Response(200, json={"announcements": [row, monday]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(source.httpx, "get", get)
    monkeypatch.setattr(source.httpx, "post", post)
    snapshot = service.refresh(tmp_path, symbol, lambda: None)
    first, second = snapshot["items"]
    assert snapshot["window"] == {"start": "2026-11-13", "end": "2026-11-30"}
    assert first == {"id": "124", "title": "公司公告", "published_date": "2026-11-30", "published_at": None,
                     "pdf_url": "https://static.cninfo.com.cn/finalpage/2026-11-30/124.PDF"}
    assert second["published_at"] == "2026-11-28 19:10"
    assert second["pdf_url"] is None
    assert service.read_snapshot(tmp_path, symbol) == snapshot


def test_org_mapping_missing_symbol_ttl_and_stale_fallback(tmp_path, now, monkeypatch):
    mapping = Mock(return_value={"600519": "first"})
    monkeypatch.setattr(source, "fetch_org_map", mapping)
    items = Mock(return_value=[])
    monkeypatch.setattr(source, "fetch_items", items)
    service.refresh(tmp_path, "600519.SH", lambda: None)
    now[0] += timedelta(minutes=9)
    service.refresh(tmp_path, "600519.SH", lambda: None)
    with pytest.raises(source.AnnouncementSourceError, match="暂未找到"):
        service.refresh(tmp_path, "000001.SZ", lambda: None)
    assert mapping.call_count == 1
    now[0] += timedelta(minutes=2)
    mapping.return_value = {"600519": "first", "000001": "new"}
    service.refresh(tmp_path, "000001.SZ", lambda: None)
    assert mapping.call_count == 2
    assert items.call_args.args[1] == "new"
    now[0] += timedelta(hours=25)
    mapping.side_effect = source.AnnouncementSourceError("暂不可用")
    service.refresh(tmp_path, "600519.SH", lambda: None)
    assert items.call_args.args[1] == "first"
    assert mapping.call_count == 3


def test_concurrent_calls_share_the_upstream_snapshot(tmp_path, now, monkeypatch):
    monkeypatch.setattr(source, "fetch_org_map", lambda: {"600519": "first"})
    started, release = Event(), Event()

    def read(*_):
        started.set()
        assert release.wait(3)
        return []

    items = Mock(side_effect=read)
    monkeypatch.setattr(source, "fetch_items", items)
    with ThreadPoolExecutor(2) as executor:
        first = executor.submit(service.refresh, tmp_path, "600519.SH", lambda: None)
        assert started.wait(3)
        second = executor.submit(service.refresh, tmp_path, "600519.SH", lambda: None)
        assert service.read_snapshot(tmp_path, "600519.SH")["fetched_at"] is None
        release.set()
        assert first.result() == second.result()
    assert items.call_count == 1


def test_api_read_refresh_roles_and_failure_preserves_old_snapshot(tmp_path, now, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    store = AuthStore(tmp_path)
    store.bootstrap("admin", "initial-password")
    store.create_user("guest", "temporary-password")
    token, _ = store.login("guest", "temporary-password", "", "")
    store.change_password(token, "temporary-password", "new-guest-password")
    guest_token, _ = store.login("guest", "new-guest-password", "", "")
    admin_token, _ = store.login("admin", "initial-password", "", "")
    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.include_router(stock_analysis.router)
    install_auth_middleware(app)

    org_map = Mock(return_value={"600519": "first"})
    monkeypatch.setattr(source, "fetch_org_map", org_map)
    post = Mock()
    monkeypatch.setattr(source.httpx, "post", post)
    upstream = httpx.Request("POST", "https://www.cninfo.com.cn/")
    post.return_value = httpx.Response(200, request=upstream, json={"announcements": None, "totalAnnouncement": 0})
    url = "/api/stock-analysis/announcements"
    assert not collector_owns("GET", url)
    assert collector_owns("POST", url + "/refresh")
    with TestClient(app) as client:
        body = {"symbol": "600519.SH"}
        assert client.post(url + "/refresh", json=body).status_code == 401
        client.cookies.set("tf_session", guest_token)
        assert client.get(url, params=body).json() == {**body, "fetched_at": None, "window": None, "items": []}
        assert client.post(url + "/refresh", json=body).status_code == 403
        org_map.assert_not_called()
        post.assert_not_called()
        client.cookies.set("tf_session", admin_token)
        for bad in ["000001.SH", "510300.SH", "../600519.SH"]:
            assert client.get(url, params={"symbol": bad}).status_code == 400
            assert client.post(url + "/refresh", json={"symbol": bad}).status_code == 400
        org_map.assert_not_called()
        post.assert_not_called()
        response = client.post(url + "/refresh", json=body)
        assert response.status_code == 200
        assert response.json()["fetched_at"] and response.json()["items"] == []
        client.cookies.set("tf_session", guest_token)
        assert client.get(url, params=body).json() == response.json()
        client.cookies.set("tf_session", admin_token)
        now[0] += timedelta(seconds=3)
        for invalid in [httpx.Response(500, request=upstream), httpx.Response(200, request=upstream, json={})]:
            post.return_value = invalid
            assert client.post(url + "/refresh", json=body).status_code == 502
            assert client.get(url, params=body).json() == response.json()
        post.side_effect = httpx.ReadTimeout("timeout")
        assert client.post(url + "/refresh", json=body).status_code == 502
        assert client.get(url, params=body).json() == response.json()
