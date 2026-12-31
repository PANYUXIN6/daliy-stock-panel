"""单标的磁盘历史有界 LRU 缓存、实时拼接与不原地修改、失效边界及个股分析复用测试。"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.api import kline, stock_analysis
from app.market_time import CN_TZ
from app.services import box_oscillation, price_gaps, stock_analyzer
from app.tickflow import repository
from app.tickflow.repository import DataStore, KlineRepository

SYMBOL = "600000.SH"
ETF_SYMBOL = "510300.SH"
INDEX_SYMBOL = "000001.SH"


def _make_daily(symbol: str, days: list[date], *, base: float = 10.0) -> pl.DataFrame:
    rows = []
    for idx, day in enumerate(days):
        close = base + (idx % 7) * 0.25 + idx * 0.01
        rows.append({
            "symbol": symbol,
            "date": day,
            "open": close - 0.1,
            "high": close + 0.3,
            "low": close - 0.3,
            "close": close,
            "raw_close": close,
            "raw_high": close + 0.3,
            "raw_low": close - 0.3,
            "volume": 10_000.0 + idx * 100.0,
            "amount": close * 10_000.0,
            "quote_ts": None,
        })
    return pl.DataFrame(rows)


def _trading_days(start: date, count: int) -> list[date]:
    out: list[date] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def test_single_stock_lru_hit_across_boxes_gaps_daily_levels_and_scans_outside_lock(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    try:
        days = _trading_days(date(2025, 1, 2), 90)
        repo.append_enriched(_make_daily(SYMBOL, days))
        end = days[-1]

        scan_calls = 0
        lock_held_during_scan: list[bool] = []
        real_scan = repo._scan_daily_symbol

        def tracking_scan(symbol, start, end_d, columns):
            nonlocal scan_calls
            scan_calls += 1
            # 确认磁盘 Parquet 扫描发生在单股缓存锁之外
            acquired = repo._single_stock_cache_lock.acquire(blocking=False)
            if acquired:
                repo._single_stock_cache_lock.release()
            lock_held_during_scan.append(not acquired)
            return real_scan(symbol, start, end_d, columns)

        monkeypatch.setattr(repo, "_scan_daily_symbol", tracking_scan)

        now = datetime.combine(end, datetime.min.time(), tzinfo=CN_TZ) + timedelta(hours=16)
        # 1. boxes 首次读取全量磁盘历史并预热单股基础 LRU
        box_report = box_oscillation.get_box_oscillation(
            repo, SYMBOL, days[-30], end, "daily", now=now, include_rows=False,
        )
        assert box_report["rows"] == []
        assert scan_calls == 1
        assert lock_held_during_scan == [False]

        # 2. price_gaps 命中同一基础帧，零额外磁盘扫描
        gaps = price_gaps.get_price_gaps(repo, SYMBOL, end)
        assert gaps["status"] == "ready"
        assert scan_calls == 1

        # 3. get_daily 与 stock_analysis.get_levels 命中同一基础帧，零额外磁盘扫描
        daily_df = repo.get_daily(SYMBOL, days[-30], end)
        assert not daily_df.is_empty() and "ma20" in daily_df.columns
        assert scan_calls == 1

        monkeypatch.setattr(stock_analysis, "cn_today", lambda: end)
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
        levels_resp = stock_analysis.get_levels(req, symbol=SYMBOL, days=30)
        assert levels_resp["close"] is not None
        assert scan_calls == 1
    finally:
        repo.db.close()


def test_live_row_dynamic_splice_and_non_mutation_copy_safety(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    try:
        days = _trading_days(date(2026, 1, 2), 25)
        hist_days, today = days[:-1], days[-1]
        repo.append_enriched(_make_daily(SYMBOL, hist_days))

        scan_calls = 0
        real_scan = repo._scan_daily_symbol

        def counting_scan(*args, **kwargs):
            nonlocal scan_calls
            scan_calls += 1
            return real_scan(*args, **kwargs)

        monkeypatch.setattr(repo, "_scan_daily_symbol", counting_scan)

        live_1 = _make_daily(SYMBOL, [today], base=20.0)
        repo.install_shared_snapshot({"_enriched_cache": live_1}, {"_enriched_cache_date": today.isoformat()})
        first = repo.get_daily(SYMBOL, hist_days[0], today, columns=["date", "close"])
        assert first.filter(pl.col("date") == today)["close"].to_list() == [20.0]
        assert scan_calls == 1

        # 实时快照价格变动后，不重扫磁盘即动态拼接最新当日行
        live_2 = _make_daily(SYMBOL, [today], base=21.5)
        repo.install_shared_snapshot({"_enriched_cache": live_2}, {"_enriched_cache_date": today.isoformat()})
        second = repo.get_daily(SYMBOL, hist_days[0], today, columns=["date", "close"])
        assert second.filter(pl.col("date") == today)["close"].to_list() == [21.5]
        assert scan_calls == 1

        # _maybe_inject_live_candle 不得原地修改传入 rows 或其中 dict
        original_rows = [{"date": today.isoformat(), "close": 20.0, "volume": 100.0}]
        row_ref = original_rows[0]
        monkeypatch.setattr(
            kline,
            "_latest_live_candle",
            lambda *a, **k: {"date": today.isoformat(), "close": 22.0, "is_live": True},
        )
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo, quote_service=None)))
        merged = kline._maybe_inject_live_candle(req, SYMBOL, original_rows, "stock", start=hist_days[0], end=today)
        assert merged is not original_rows
        assert merged[0] is not row_ref
        assert merged[0]["close"] == 22.0 and merged[0]["is_live"] is True
        assert row_ref == {"date": today.isoformat(), "close": 20.0, "volume": 100.0}
    finally:
        repo.db.close()


def test_stock_etf_generation_and_invalidate_enriched_asset_invalidation(tmp_path, monkeypatch):
    from app.enriched_generation import bump_enriched_generation

    repo = KlineRepository(DataStore(tmp_path))
    try:
        days = _trading_days(date(2026, 3, 2), 10)
        repo.append_enriched(_make_daily(SYMBOL, days, base=10.0))
        repo.append_etf_enriched(_make_daily(ETF_SYMBOL, days, base=3.0))

        stock_scans = 0
        etf_scans = 0
        real_stock_scan = repo._scan_daily_symbol
        real_etf_scan = repo._scan_etf_daily_symbol

        def count_stock(*args, **kwargs):
            nonlocal stock_scans
            stock_scans += 1
            return real_stock_scan(*args, **kwargs)

        def count_etf(*args, **kwargs):
            nonlocal etf_scans
            etf_scans += 1
            return real_etf_scan(*args, **kwargs)

        monkeypatch.setattr(repo, "_scan_daily_symbol", count_stock)
        monkeypatch.setattr(repo, "_scan_etf_daily_symbol", count_etf)

        assert repo.get_daily(SYMBOL, days[0], days[-1], columns=["date", "close"]).height == len(days)
        assert repo.get_daily(SYMBOL, days[0], days[-1], columns=["date", "close"]).height == len(days)
        assert stock_scans == 1

        assert repo.get_etf_daily(ETF_SYMBOL, days[0], days[-1], columns=["date", "close"]).height == len(days)
        assert repo.get_etf_daily(ETF_SYMBOL, days[0], days[-1], columns=["date", "close"]).height == len(days)
        assert etf_scans == 1

        # 外部进程换代（matrix_generation 变化）触发重读
        bump_enriched_generation(tmp_path, "stock")
        bump_enriched_generation(tmp_path, "etf")
        repo.get_daily(SYMBOL, days[0], days[-1], columns=["date", "close"])
        repo.get_etf_daily(ETF_SYMBOL, days[0], days[-1], columns=["date", "close"])
        assert stock_scans == 2 and etf_scans == 2

        # invalidate_enriched_asset 必须同步清空对应资产的单股 LRU
        repo.invalidate_enriched_asset("stock")
        assert ("stock", SYMBOL) not in repo._single_stock_base_cache
        assert ("etf", ETF_SYMBOL) in repo._single_stock_base_cache
        repo.get_daily(SYMBOL, days[0], days[-1], columns=["date", "close"])
        assert stock_scans == 3 and etf_scans == 2
    finally:
        repo.db.close()


def test_index_lru_invalidation_on_dir_mtime_and_latest_partition_fingerprint(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    try:
        days = _trading_days(date(2026, 4, 1), 6)
        hist_days, extra_day = days[:-1], days[-1]
        repo.append_index_enriched(_make_daily(INDEX_SYMBOL, hist_days, base=3000.0))
        assert not (tmp_path / ".matrix_generation_index.json").exists()

        index_scans = 0
        real_scan = repo._scan_index_daily_symbol

        def count_index(*args, **kwargs):
            nonlocal index_scans
            index_scans += 1
            return real_scan(*args, **kwargs)

        monkeypatch.setattr(repo, "_scan_index_daily_symbol", count_index)

        df1 = repo.get_index_daily(INDEX_SYMBOL, hist_days[0], extra_day, columns=["date", "close"])
        df2 = repo.get_index_daily(INDEX_SYMBOL, hist_days[0], extra_day, columns=["date", "close"])
        assert df1.height == len(hist_days) and df2.height == len(hist_days)
        assert index_scans == 1

        # 外部覆写最新分区文件（不经当前 repo 实例），仅改变最新分区文件 mtime/size 即刻失效
        latest_part = tmp_path / "kline_index_enriched" / f"date={hist_days[-1]}" / "part.parquet"
        _make_daily(INDEX_SYMBOL, [hist_days[-1]], base=3200.0).write_parquet(latest_part)
        st = latest_part.stat()
        os.utime(latest_part, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))
        df3 = repo.get_index_daily(INDEX_SYMBOL, hist_days[0], extra_day, columns=["date", "close"])
        assert df3.filter(pl.col("date") == hist_days[-1])["close"].to_list() == [3200.0]
        assert index_scans == 2

        # 外部新增日期分区目录（改变目录 mtime 与最新分区名）即刻失效
        new_part_dir = tmp_path / "kline_index_enriched" / f"date={extra_day}"
        new_part_dir.mkdir(parents=True, exist_ok=True)
        _make_daily(INDEX_SYMBOL, [extra_day], base=3300.0).write_parquet(new_part_dir / "part.parquet")
        root = tmp_path / "kline_index_enriched"
        rst = root.stat()
        os.utime(root, ns=(rst.st_atime_ns, rst.st_mtime_ns + 2_000_000))
        df4 = repo.get_index_daily(INDEX_SYMBOL, hist_days[0], extra_day, columns=["date", "close"])
        assert df4.height == len(days)
        assert df4.filter(pl.col("date") == extra_day)["close"].to_list() == [3300.0]
        assert index_scans == 3
    finally:
        repo.db.close()


def test_single_stock_lru_bounded_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr(repository, "_SINGLE_STOCK_BASE_CACHE_MAXSIZE", 2)
    repo = KlineRepository(DataStore(tmp_path))
    try:
        days = _trading_days(date(2026, 5, 4), 5)
        syms = ["600001.SH", "600002.SH", "600003.SH"]
        repo.append_enriched(pl.concat([_make_daily(s, days) for s in syms]))

        for sym in syms:
            repo.get_daily(sym, days[0], days[-1], columns=["date", "close"])
        assert len(repo._single_stock_base_cache) == 2
        assert ("stock", "600001.SH") not in repo._single_stock_base_cache
        assert ("stock", "600002.SH") in repo._single_stock_base_cache
        assert ("stock", "600003.SH") in repo._single_stock_base_cache
    finally:
        repo.db.close()


def test_stock_analyzer_single_scan_reuse(tmp_path, monkeypatch):
    repo = KlineRepository(DataStore(tmp_path))
    try:
        days = _trading_days(date(2025, 1, 2), 120)
        end = days[-1]
        repo.append_enriched(_make_daily(SYMBOL, days, base=10.0))

        cal_path = tmp_path / "calendar" / "trading_days.json"
        cal_path.parent.mkdir(parents=True, exist_ok=True)
        cal_path.write_text(
            json.dumps({
                "start": days[0].isoformat(),
                "end": end.isoformat(),
                "days": [d.isoformat() for d in days],
            }),
            encoding="utf-8",
        )

        scan_calls = 0
        real_scan = repo._scan_daily_symbol

        def counting_scan(*args, **kwargs):
            nonlocal scan_calls
            scan_calls += 1
            return real_scan(*args, **kwargs)

        monkeypatch.setattr(repo, "_scan_daily_symbol", counting_scan)
        monkeypatch.setattr(stock_analyzer, "cn_today", lambda: end)
        monkeypatch.setattr(stock_analyzer, "_load_financials", lambda _d, _s: {"metrics": [], "income": []})
        monkeypatch.setattr(
            box_oscillation,
            "compute_indicators",
            lambda *a, **k: pytest.fail("stock_analyzer 调用箱体结构不应再执行 compute_indicators"),
        )

        async def fake_stream(messages, **kwargs):
            yield "单次扫描复用分析结果"

        import app.services.ai_provider as ai_prov

        monkeypatch.setattr(ai_prov, "stream_ai_text", fake_stream)

        async def _run():
            return [
                json.loads(ev)
                async for ev in stock_analyzer.analyze_stock_stream(repo, tmp_path, SYMBOL)
            ]

        events = asyncio.run(_run())
        assert [e["type"] for e in events] == ["meta", "delta", "done"]
        # 整条 AI 个股分析链路（_load_kline + box_oscillation + price_gaps + earnings_breakout）只扫盘一次
        assert scan_calls == 1
    finally:
        repo.db.close()
