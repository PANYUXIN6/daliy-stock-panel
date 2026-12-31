"""F1 SSE header and F3 shared index fallback reader tests."""
from __future__ import annotations

import os
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import intraday
from app.services import index_quotes_fallback as iqf


def _write_part(root, day: date, rows: list[dict], filename: str = "part.parquet") -> None:
    part_dir = root / "kline_index_daily" / f"date={day.isoformat()}"
    part_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).with_columns(
        pl.col("date").cast(pl.Date),
        pl.col("close").cast(pl.Float64),
    ).write_parquet(part_dir / filename)


def test_progressive_scan_expands_until_every_symbol_has_two_finite_closes(tmp_path, monkeypatch):
    iqf.invalidate_index_fallback_cache()
    base = date(2026, 1, 1)
    for i in range(25):
        day = base + timedelta(days=i)
        rows = [{"symbol": "000001.SH", "date": day, "close": 3000.0 + i}]
        if i <= 10:
            rows.append({"symbol": "399006.SZ", "date": day, "close": 2000.0 + i})
        if i == 24:
            # Partial/corrupt NaN close on newest partition for 399001.SZ
            rows.append({"symbol": "399001.SZ", "date": day, "close": float("nan")})
        elif i >= 20:
            rows.append({"symbol": "399001.SZ", "date": day, "close": 10000.0 + i})
        _write_part(tmp_path, day, rows)

    batches_scanned: list[int] = []
    real_scan = iqf._scan_close_rows

    def _spy(files, **kwargs):
        batches_scanned.append(len(files))
        return real_scan(files, **kwargs)

    monkeypatch.setattr(iqf, "_scan_close_rows", _spy)

    # Fast path: only 000001.SH needs 1 initial window (8 partitions, not all 25)
    fast = iqf.read_fallback_index_quotes(tmp_path, symbols=["000001.SH"])
    assert len(batches_scanned) == 1
    assert batches_scanned[0] == iqf._INITIAL_PARTITION_WINDOW
    assert len(fast) == 1
    assert fast[0]["last_price"] == 3024.0
    assert fast[0]["prev_close"] == 3023.0
    assert fast[0]["change_amount"] == pytest.approx(1.0)
    assert fast[0]["change_pct"] == pytest.approx(1.0 / 3023.0 * 100)

    # Progressive expansion: 399006.SZ is absent from recent 14 partitions; 399001.SZ has NaN on day 24
    batches_scanned.clear()
    rows = {
        r["symbol"]: r
        for r in iqf.read_fallback_index_quotes(
            tmp_path, symbols=["000001.SH", "399001.SZ", "399006.SZ"]
        )
    }
    assert len(batches_scanned) == 2  # initial 8 + expanded 16 = 24 covers day 10 & day 9
    assert rows["399001.SZ"]["date"] == (base + timedelta(days=23)).isoformat()
    assert rows["399001.SZ"]["last_price"] == 10023.0
    assert rows["399001.SZ"]["prev_close"] == 10022.0
    assert rows["399006.SZ"]["date"] == (base + timedelta(days=10)).isoformat()
    assert rows["399006.SZ"]["last_price"] == 2010.0
    assert rows["399006.SZ"]["prev_close"] == 2009.0


def test_as_of_cutoff_and_legacy_flat_parquet_fallback(tmp_path):
    iqf.invalidate_index_fallback_cache()
    idx_dir = tmp_path / "kline_index_daily"
    idx_dir.mkdir(parents=True, exist_ok=True)
    # Legacy flat parquet layout (with string date column)
    pl.DataFrame([
        {"symbol": "000001.SH", "date": "2026-03-01", "close": 3100.0},
        {"symbol": "000001.SH", "date": "2026-03-02", "close": 3131.0},
        {"symbol": "000001.SH", "date": "2026-03-03", "close": 3200.0},
        {"symbol": "000300.SH", "date": "2026-03-02", "close": 4000.0},
    ]).write_parquet(idx_dir / "legacy.parquet")

    cut = iqf.read_fallback_index_quotes(
        tmp_path, symbols=["000001.SH"], as_of=date(2026, 3, 2)
    )
    assert len(cut) == 1
    assert cut[0]["date"] == "2026-03-02"
    assert cut[0]["last_price"] == 3131.0
    assert cut[0]["prev_close"] == 3100.0
    assert cut[0]["change_pct"] == pytest.approx(1.0)

    all_rows = {r["symbol"]: r for r in iqf.read_fallback_index_quotes(tmp_path, symbols=None)}
    assert set(all_rows) == {"000001.SH", "000300.SH"}
    assert all_rows["000001.SH"]["last_price"] == 3200.0
    assert all_rows["000300.SH"]["prev_close"] is None
    assert all_rows["000300.SH"]["change_pct"] is None


def test_all_indices_cache_hits_and_invalidates_on_file_update_or_hook(tmp_path, monkeypatch):
    iqf.invalidate_index_fallback_cache()
    _write_part(tmp_path, date(2026, 4, 1), [{"symbol": "000001.SH", "date": date(2026, 4, 1), "close": 3000.0}])
    _write_part(tmp_path, date(2026, 4, 2), [{"symbol": "000001.SH", "date": date(2026, 4, 2), "close": 3030.0}])

    scan_count = 0
    real_scan = iqf._scan_close_rows

    def _spy(*args, **kwargs):
        nonlocal scan_count
        scan_count += 1
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(iqf, "_scan_close_rows", _spy)

    first = iqf.read_fallback_index_quotes(tmp_path, symbols=None)
    second = iqf.read_fallback_index_quotes(tmp_path, symbols=None)
    assert scan_count == 1
    assert first == second
    # Returned dicts must not mutate cached copy
    first[0]["last_price"] = -1.0
    assert iqf.read_fallback_index_quotes(tmp_path, symbols=None)[0]["last_price"] == 3030.0

    # Updating latest partition parquet changes fingerprint -> automatic cache miss
    _write_part(tmp_path, date(2026, 4, 2), [{"symbol": "000001.SH", "date": date(2026, 4, 2), "close": 3060.0}])
    latest_file = tmp_path / "kline_index_daily" / "date=2026-04-02" / "part.parquet"
    st = os.stat(latest_file)
    os.utime(latest_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    third = iqf.read_fallback_index_quotes(tmp_path, symbols=None)
    assert scan_count == 2
    assert third[0]["last_price"] == 3060.0

    # Explicit invalidation hook clears cache
    iqf.invalidate_index_fallback_cache()
    iqf.read_fallback_index_quotes(tmp_path, symbols=None)
    assert scan_count == 3


def test_intraday_indices_and_sse_cache_control_header(tmp_path, monkeypatch):
    iqf.invalidate_index_fallback_cache()
    _write_part(tmp_path, date(2026, 5, 1), [{"symbol": "000001.SH", "date": date(2026, 5, 1), "close": 3100.0}])
    _write_part(tmp_path, date(2026, 5, 2), [{"symbol": "000001.SH", "date": date(2026, 5, 2), "close": 3162.0}])

    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.state.quote_service = None
    app.include_router(intraday.router)

    # /api/intraday/indices uses shared fallback
    with TestClient(app) as client:
        resp = client.get("/api/intraday/indices")
        assert resp.status_code == 200
        body = resp.json()
        assert body["source"] == "index_daily"
        assert body["count"] == 1
        assert body["rows"][0]["change_pct"] == pytest.approx(2.0)

        # /api/intraday/stream sets Cache-Control: no-cache, no-transform
        monkeypatch.setattr(
            "app.services.user_context.current_user",
            lambda: SimpleNamespace(id="u1", session_token="tok", data_dir=tmp_path),
        )
        monkeypatch.setattr(intraday, "_session_valid", lambda *_a, **_kw: False)
        with client.stream("GET", "/api/intraday/stream") as sse_resp:
            assert sse_resp.status_code == 200
            cc = sse_resp.headers.get("cache-control", "")
            assert "no-cache" in cc
            assert "no-transform" in cc
