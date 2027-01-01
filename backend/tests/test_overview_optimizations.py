"""F5 market overview optimization tests: date_range, persisted short-circuit, ext cache, TTL & exclude_st."""
from __future__ import annotations

import json
import os
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app.api import overview
from app.services import market_overview_builder as mob
from app.services import preferences, regime_builder, snapshot_cache
from app.services.quote_service import QuoteService


def _write_concept_ext(tmp_path, mapping: dict[str, str]) -> None:
    cfg_dir = tmp_path / "ext_data" / "concept_tbl"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir.joinpath("config.json").write_text(
        json.dumps(
            {
                "id": "concept_tbl",
                "label": "概念表",
                "mode": "snapshot",
                "fields": [{"name": "所属概念", "dtype": "string", "label": "所属概念"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pl.DataFrame(
        {"symbol": list(mapping.keys()), "所属概念": list(mapping.values())}
    ).write_parquet(cfg_dir / "part.parquet")


def test_enriched_date_range_dir_scan_and_empty_overview(tmp_path):
    assert mob._enriched_date_range(tmp_path) == {"earliest_date": None, "latest_date": None}

    for name in ("date=2026-01-05", "date=2026-03-18", "date=2025-11-02", "date=bad", "tmp"):
        (tmp_path / "kline_daily_enriched" / name).mkdir(parents=True, exist_ok=True)
    assert mob._enriched_date_range(tmp_path) == {
        "earliest_date": "2025-11-02",
        "latest_date": "2026-03-18",
    }

    # Empty latest_date still includes date_range field
    empty_repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        enriched_latest_date=lambda: None,
        get_enriched_latest=lambda: (pl.DataFrame(), None),
    )
    res = mob.build_market_overview(empty_repo)
    assert res["as_of"] is None
    assert res["date_range"] == {"earliest_date": "2025-11-02", "latest_date": "2026-03-18"}


def test_persisted_regime_skips_daily_computation_with_zero_field_diff(tmp_path, monkeypatch):
    day = date(2026, 6, 10)
    (tmp_path / "kline_daily_enriched" / f"date={day.isoformat()}").mkdir(parents=True)
    enriched = pl.DataFrame([
        {
            "symbol": "000001.SZ",
            "name": "平安",
            "close": 12.0,
            "change_pct": 0.05,
            "amount": 1e9,
            "turnover_rate": 3.0,
            "volume": 1e7,
            "vol_ratio_5d": 1.6,
            "consecutive_limit_ups": 0,
            "signal_limit_up": False,
            "signal_broken_limit_up": False,
            "signal_limit_down": False,
            "ma5": 11.0,
            "ma20": 10.5,
            "ma60": 10.0,
            "high_60d": 12.0,
            "low_60d": 9.0,
            "signal_n_day_high": True,
            "signal_n_day_low": False,
        }
    ])
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_index_daily=lambda *a, **kw: pl.DataFrame(),
    )
    monkeypatch.setattr(mob.ScreenerService, "_load_enriched_for_date", lambda self, d: enriched)
    monkeypatch.setattr(preferences, "get_sentiment_exclude_st", lambda: True)
    monkeypatch.setattr(mob, "_index_quotes", lambda *a, **kw: [])

    # First compute persisted row using the exact same helpers
    daily = regime_builder._aggregate_daily(enriched.with_columns(pl.lit(day).alias("date")), {})
    daily = regime_builder._attach_daily_context(daily, repo, True)
    persisted_df = daily.with_columns(
        pl.lit(regime_builder.VERSION).alias("method_version"),
        pl.lit(True).alias("is_complete_day"),
    )

    # Baseline: simulate legacy path by returning empty history first, then persisted
    monkeypatch.setattr(regime_builder, "load_regime_history", lambda _d: persisted_df)
    baseline = mob.build_market_overview(repo, as_of=day)

    # Now assert daily computation helpers are NOT called when persisted hits
    forbidden = Mock(side_effect=AssertionError("persisted hit must skip daily computation"))
    monkeypatch.setattr(regime_builder, "_load_index_pct", forbidden)
    monkeypatch.setattr(regime_builder, "_aggregate_daily", forbidden)
    monkeypatch.setattr(regime_builder, "_attach_daily_context", forbidden)

    fast = mob.build_market_overview(repo, as_of=day)
    forbidden.assert_not_called()
    assert fast == baseline
    assert fast["date_range"] == {"earliest_date": "2026-06-10", "latest_date": "2026-06-10"}


def test_ext_parsed_cache_avoids_repeated_regex_splitting_and_invalidates_on_change(tmp_path, monkeypatch):
    _write_concept_ext(tmp_path, {"000001.SZ": "人工智能;算力", "000002.SZ": "算力"})
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    rows_a = [
        {"symbol": "000001.SZ", "name": "甲", "change_pct": 0.04, "amount": 1e8},
        {"symbol": "000002.SZ", "name": "乙", "change_pct": 0.02, "amount": 2e8},
    ]
    rows_b = [
        {"symbol": "000001.SZ", "name": "甲", "change_pct": -0.02, "amount": 1e8},
        {"symbol": "000002.SZ", "name": "乙", "change_pct": 0.06, "amount": 2e8},
    ]

    split_calls = 0
    real_dim_vals = mob._dimension_values

    def _spy_dim_vals(raw):
        nonlocal split_calls
        split_calls += 1
        return real_dim_vals(raw)

    monkeypatch.setattr(mob, "_dimension_values", _spy_dim_vals)

    res_a = mob._dimension_rank(rows_a, repo, "concept")
    assert split_calls == 2
    assert {x["name"]: x["avg_pct"] for x in res_a["leading"]}["算力"] == pytest.approx(0.03)

    # Second call reuses pre-parsed cache -> 0 regex splits, fresh quote aggregation
    res_b = mob._dimension_rank(rows_b, repo, "concept")
    assert split_calls == 2
    assert {x["name"]: x["avg_pct"] for x in res_b["leading"]}["算力"] == pytest.approx(0.02)

    # Modify ext parquet -> cache misses & re-parses
    _write_concept_ext(tmp_path, {"000001.SZ": "机器人", "000002.SZ": "算力"})
    part = tmp_path / "ext_data" / "concept_tbl" / "part.parquet"
    st = os.stat(part)
    os.utime(part, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    res_c = mob._dimension_rank(rows_b, repo, "concept")
    assert split_calls == 4
    assert any(x["name"] == "机器人" for x in res_c["lagging"])


def test_overview_cache_key_includes_exclude_st_ttl_and_fresh_quote_status(tmp_path, monkeypatch):
    overview.invalidate_overview_cache()
    clock = [0.0]
    monkeypatch.setattr(snapshot_cache.time, "monotonic", lambda: clock[0])

    exclude_flag = [True]
    monkeypatch.setattr(preferences, "get_sentiment_exclude_st", lambda: exclude_flag[0])

    qs_state = {"is_trading_hours": False, "quote_age_ms": 100}
    qs = SimpleNamespace(status=lambda: dict(qs_state))
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
                quote_service=qs,
            )
        )
    )
    build = Mock(side_effect=lambda req, day: {
        "as_of": str(day) if day else "2026-06-10",
        "exclude_st": exclude_flag[0],
        "quote_status": dict(qs_state),
    })
    monkeypatch.setattr(overview, "_build_overview", build)

    # 1. Non-trading hours: 300s TTL + live quote_status overwrite on hit
    r1 = overview.market_overview(request, None)
    assert r1["quote_status"]["quote_age_ms"] == 100
    clock[0] = 200.0
    qs_state["quote_age_ms"] = 200_100
    r2 = overview.market_overview(request, None)
    assert build.call_count == 1
    assert r2["quote_status"]["quote_age_ms"] == 200_100

    # 2. Toggling exclude_st misses cache and stores separate entry
    exclude_flag[0] = False
    r3 = overview.market_overview(request, None)
    assert build.call_count == 2
    assert r3["exclude_st"] is False

    # 3. After 300s from t=200 (i.e. t=501), non-trading cache expires (at t=301 still hits!)
    clock[0] = 301.0
    overview.market_overview(request, None)
    assert build.call_count == 2
    clock[0] = 501.0
    overview.market_overview(request, None)
    assert build.call_count == 3

    # 4. Trading hours intraday latest uses 5s TTL + fresh quote_status
    qs_state["is_trading_hours"] = True
    qs_state["quote_age_ms"] = 50
    overview.market_overview(request, None)
    assert build.call_count == 4
    clock[0] = 504.0
    qs_state["quote_age_ms"] = 3050
    r_hit = overview.market_overview(request, None)
    assert build.call_count == 4
    assert r_hit["quote_status"]["quote_age_ms"] == 3050
    clock[0] = 507.0
    overview.market_overview(request, None)
    assert build.call_count == 5

    # 5. Historical date stays on 300s cache even during trading hours
    overview.market_overview(request, date(2026, 6, 1))
    assert build.call_count == 6
    clock[0] = 600.0
    overview.market_overview(request, date(2026, 6, 1))
    assert build.call_count == 6


def test_depth_updated_invalidates_overview_cache(monkeypatch):
    called = []
    monkeypatch.setattr(overview, "invalidate_overview_cache", lambda: called.append(True))
    qs = QuoteService()
    qs.notify_depth_updated()
    assert called == [True]
