"""evening-ai 组修复与性能优化回归测试。"""
from __future__ import annotations

import json
from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest

from app.market_time import CN_TZ


def test_dip_tracks_stop_strictly_below_support():
    """W/S/B 三条低吸轨止损价必须严格低于支撑价（<= support * 0.995），无合格候选回退 7% 兜底。"""
    from app.services.evening_report_gem_washout import washout_plan
    from app.services.evening_report_slow_climb import _slow_climb_plan
    from app.services.evening_report_tracks import next_day_plan

    # W 轨：D-1 最低价 11.00 > MA5(10.68) 时不得倒挂，应回退 7% 兜底
    w_plan = washout_plan({"close": 11.4, "raw_close": 11.4, "ma5": 10.68}, prev_low=11.0)
    assert w_plan is not None
    assert w_plan["stop_price"] < w_plan["support_price"]
    assert w_plan["stop_price"] == pytest.approx(10.68 * 0.93)
    assert w_plan["floor_applied"] is True

    # S 轨：MA20(10.5) > MA10(10.0) 且 多空线*0.97(10.2) > MA10(10.0) 时不得倒挂
    s_plan = _slow_climb_plan({"close": 10.1, "raw_close": 10.1, "ma10": 10.0, "ma20": 10.5, "bull_bear_line": 10.52})
    assert s_plan is not None
    assert s_plan["stop_price"] < s_plan["support_price"]
    assert s_plan["stop_price"] == pytest.approx(10.0 * 0.93)
    assert s_plan["floor_applied"] is True

    # B 轨：close(11.0) > support(10.0) 且 low_5d(10.5) 落在 (support, close] 时不得倒挂
    b_rec = {
        "symbol": "600001.SH",
        "observation": {
            "board": "main",
            "pool": {"id": "B"},
            "values": {
                "close": 11.0, "raw_close": 11.0, "ma10": 10.0,
                "bull_bear_line": 9.0, "low_5d": 10.5, "low": 10.4,
            },
            "wave": {},
        },
    }
    b_plan = next_day_plan(b_rec)
    assert b_plan is not None
    assert b_plan["support_price"] == pytest.approx(10.0)
    assert b_plan["stop_price"] < b_plan["support_price"]
    assert b_plan["stop_price"] == pytest.approx(10.0 * 0.93)
    assert b_plan["floor_applied"] is True


def test_evening_report_store_get_does_not_swallow_refresh_errors(tmp_path, monkeypatch):
    """EveningReportStore.get 不应把 refresh_report_moves 内部代码异常误判为归档损坏。"""
    from app.services import abnormal_moves
    from app.services.evening_report_store import EveningReportStore

    store = EveningReportStore(tmp_path)
    day = "2026-10-12"
    store.save(day, {"audit": {}, "records": []}, {})

    def boom(*_args, **_kwargs):
        raise KeyError("unexpected internal bug")

    monkeypatch.setattr(abnormal_moves, "refresh_report_moves", boom)
    with pytest.raises(KeyError, match="unexpected internal bug"):
        store.get(day, view=True)


def test_get_evening_report_view_preserves_wave_starts(tmp_path, monkeypatch):
    """回归 [P2 #16]: report_view 白名单保留 wave_starts，AI 助手 get_evening_report(view=True) 不丢波次起点。"""
    from app.custom.assistant.catalog import evening_report as catalog_evening
    from app.services.evening_report_store import EveningReportStore

    store = EveningReportStore(tmp_path)
    day = "2026-10-12"
    wave_starts = [{"symbol": "000001.SZ", "name": "龙头", "start_date": "2026-10-08", "gain_pct": 0.25}]
    store.save(
        day,
        {
            "summary": {"total": 1},
            "market": {"regime": "strong"},
            "wave_starts": wave_starts,
            "audit": {},
            "records": [{
                "symbol": "000001.SZ", "name": "龙头", "selected": True,
                "observation": {
                    "decision": {"steps": [], "comparison_eligible": False},
                    "eligibility": {"inputs": {}},
                    "data_completeness": {"missing_fields": []},
                },
            }],
        },
        {},
    )
    monkeypatch.setattr(catalog_evening, "cn_today", lambda: date(2026, 10, 12))
    viewed = store.get(day, view=True)
    assert viewed is not None and viewed["wave_starts"] == wave_starts

    ctx = SimpleNamespace(data_dir=tmp_path, report_date=day)
    result = catalog_evening.get_evening_report({"date": day}, ctx)
    assert result["status"] == "published"
    assert result["wave_starts"] == wave_starts


@pytest.mark.asyncio
async def test_archive_analysis_closes_upstream_on_auth_error_and_throttles_session(tmp_path, monkeypatch):
    """archive_analysis 遇到会话失效早退时必须立即关闭上游流，且常规 delta 不逐 chunk 同步查 SQLite。"""
    from app.services import auth
    from app.services.analysis_archive import archive_analysis

    closed = False
    checks = 0

    def fake_require():
        nonlocal checks
        checks += 1
        if checks == 1:
            raise auth.AuthError("会话已过期", status=401, code="SESSION_INVALID")
        return {"role": "admin"}

    monkeypatch.setattr(auth, "require_current_session", fake_require)

    async def upstream():
        nonlocal closed
        try:
            yield json.dumps({"type": "delta", "content": "chunk-1"})
            yield json.dumps({"type": "delta", "content": "chunk-2"})
        finally:
            closed = True

    events = [json.loads(e) async for e in archive_analysis(upstream(), lambda r: {"id": "1"}, tmp_path, "review", {})]
    assert closed is True
    assert any(e.get("code") == "SESSION_INVALID" for e in events)

    # 正常多 delta 场景：3s 节流只查首块 + done 前，不逐 delta 查 10 次
    checks = 0
    monkeypatch.setattr(auth, "require_current_session", lambda: (checks_list.append(1) or {"role": "admin"}))
    checks_list: list[int] = []
    monkeypatch.setattr("app.services.shared_runtime.publish_data_update", lambda *a, **k: None)

    async def many_deltas():
        for i in range(10):
            yield json.dumps({"type": "delta", "content": f"d{i}"})
        yield json.dumps({"type": "done"})

    out = [json.loads(e) async for e in archive_analysis(many_deltas(), lambda r: {"id": "ok"}, tmp_path, "review", {})]
    assert out[-1]["archived"] is True
    assert len(checks_list) == 2  # 首 chunk + done 前各一次


def test_ai_provider_budget_error_prints_output_reserve(monkeypatch):
    """max_tokens=None 超预算报错应打印实际 output_reserve 而非 None tokens。"""
    from app.services import ai_provider

    monkeypatch.setattr(ai_provider, "current_ai_context_window", lambda: 1000)
    monkeypatch.setattr(ai_provider, "current_ai_max_output_tokens", lambda: 800)
    with pytest.raises(ValueError) as exc_info:
        ai_provider._check_input_budget([{"role": "user", "content": "测" * 400}], max_tokens=None)
    msg = str(exc_info.value)
    assert "None tokens" not in msg
    assert "800 tokens" in msg


@pytest.mark.asyncio
async def test_assistant_streaming_masks_secret_and_html_errors(monkeypatch):
    """assistant/streaming 复用 ai_provider._format_openai_error 脱敏密钥并清洗 HTML。"""
    import httpx

    from app import secrets_store
    from app.custom.assistant import streaming
    from app.services import ai_provider

    monkeypatch.setattr(secrets_store, "get_ai_key", lambda: "sk-super-secret-token")
    monkeypatch.setattr(ai_provider, "metering_active", lambda: False)
    monkeypatch.setattr(ai_provider, "prepare_metered_call", lambda **kwargs: None)

    class _FakeCompletions:
        async def create(self, **_kwargs):
            req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
            resp = httpx.Response(
                502,
                headers={"content-type": "text/html"},
                text="<html><body>Bad Gateway sk-super-secret-token</body></html>",
                request=req,
            )
            raise httpx.HTTPStatusError("err sk-super-secret-token", request=req, response=resp)

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    monkeypatch.setattr(ai_provider, "_openai_client", lambda *a, **k: fake_client)

    with pytest.raises(RuntimeError) as exc_info:
        async for _ in streaming.stream_openai_round([{"role": "user", "content": "hi"}], []):
            pass
    msg = str(exc_info.value)
    assert "sk-super-secret-token" not in msg
    assert "<html>" not in msg
    assert "502" in msg


def test_assistant_evening_report_exposes_v3_fields_and_refreshes_once(tmp_path, monkeypatch):
    """助手晚报工具透出 mainline-track-v3 的 W/S 轨与心法/风控字段，且仅触发一次异动刷新。"""
    from app.custom.assistant.catalog import evening_report as er_tool
    from app.custom.assistant.catalog.base import ToolContext
    from app.services import abnormal_moves, evening_report_jobs
    from app.services.evening_report_store import EveningReportStore

    day = "2026-10-15"
    store = EveningReportStore(tmp_path)
    base_audit = {
        "decision": {"steps": [], "comparison_eligible": False},
        "eligibility": {"inputs": {}},
        "data_completeness": {"missing_fields": []},
    }
    store.save(day, {
        "trade_date": day,
        "audit": {},
        "mindset_decision": {"tier": "active_rotation", "pre_ok": True, "position_cap": 1.0},
        "branches": [],
        "selected": ["300100.SZ", "600200.SH", "000001.SZ"],
        "records": [
            {
                "symbol": "300100.SZ", "name": "洗盘股", "selected": True,
                "observation": {
                    **base_audit,
                    "track": "gem_washout", "pool": {"id": "W"},
                    "gem_washout": {"purity_score": 0.8},
                    "financial_risk": {"status": "passed", "excluded": False},
                    "abnormal_move": {"status": "normal"},
                    "next_day_plan": {"support_price": 11.5, "stop_price": 10.7},
                },
            },
            {
                "symbol": "600200.SH", "name": "慢爬股", "selected": True,
                "observation": {
                    **base_audit,
                    "track": "slow_climb", "pool": {"id": "S"},
                    "slow_climb": {"grade": "T0", "r2": 0.92},
                },
            },
            {
                "symbol": "000001.SZ", "name": "总龙", "selected": True,
                "observation": {
                    **base_audit,
                    "track": "mainline", "pool": {"id": "C"},
                    "dragon_watch": {"tag": "控异动总龙", "ma5": 15.0},
                },
            },
        ],
    }, {})

    refresh_calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        abnormal_moves, "refresh_report_moves",
        lambda _root, d, recs: refresh_calls.append((d, len(recs))),
    )
    monkeypatch.setattr(er_tool, "cn_today", lambda: date(2026, 10, 15))
    monkeypatch.setattr(evening_report_jobs, "status", lambda _root, _d: {"status": "published"})

    res = er_tool.get_evening_report({"date": day}, ToolContext(data_dir=tmp_path))
    assert len(refresh_calls) == 1
    assert res["mindset_decision"]["tier"] == "active_rotation"
    by_sym = {r["symbol"]: r for r in res["records"]}
    assert by_sym["300100.SZ"]["track"] == "gem_washout"
    assert by_sym["300100.SZ"]["gem_washout"]["purity_score"] == 0.8
    assert by_sym["300100.SZ"]["financial_risk"]["status"] == "passed"
    assert by_sym["300100.SZ"]["abnormal_move"]["status"] == "normal"
    assert by_sym["600200.SH"]["slow_climb"]["grade"] == "T0"
    assert by_sym["000001.SZ"]["dragon_watch"]["tag"] == "控异动总龙"


@pytest.mark.asyncio
async def test_market_recap_passes_as_of_to_dragon_tiger_and_auction_benchmark(tmp_path, monkeypatch):
    """历史日复盘必须将 as_of 透传至龙虎榜与盘前风向标，严禁误读 cn_today() 未来数据。"""
    from app.services import auction_benchmark, dragon_tiger, market_recap

    monkeypatch.setattr(market_recap, "build_market_overview", lambda *a, **k: {"as_of": "2026-08-27"})
    monkeypatch.setattr(dragon_tiger, "cn_today", lambda: date(2026, 8, 28))
    monkeypatch.setattr(auction_benchmark, "cn_today", lambda: date(2026, 8, 28))
    (tmp_path / "dragon_tiger").mkdir(parents=True, exist_ok=True)
    (tmp_path / "dragon_tiger" / "date=2026-08-27.json").write_text(json.dumps({
        "state": "ok", "trade_date": "2026-08-27",
        "all": {"stock_items": [{"thscode": "600001.SH", "name": "历史龙头", "net_value": 2e8, "change": 0.1}]},
        "org": {"stock_items": []}, "hot_money": {"hot_money_items": []},
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "dragon_tiger" / "date=2026-08-28.json").write_text(json.dumps({
        "state": "ok", "trade_date": "2026-08-28",
        "all": {"stock_items": [{"thscode": "600999.SH", "name": "未来泄露股", "net_value": 9e8, "change": 0.1}]},
        "org": {"stock_items": []}, "hot_money": {"hot_money_items": []},
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "auction_benchmark").mkdir(parents=True, exist_ok=True)
    (tmp_path / "auction_benchmark" / "date=2026-08-27.json").write_text(json.dumps({
        "state": "ok", "trade_date": "2026-08-27", "count": 1,
        "raw_items": [{"thscode": "600001.SH", "name": "历史风向标", "auction_pct": 2.0, "tags": ["主线"]}],
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "auction_benchmark" / "date=2026-08-28.json").write_text(json.dumps({
        "state": "ok", "trade_date": "2026-08-28", "count": 1,
        "raw_items": [{"thscode": "600999.SH", "name": "未来风向标", "auction_pct": 5.0, "tags": ["泄露"]}],
    }, ensure_ascii=False), encoding="utf-8")

    captured: list[str] = []

    async def fake_stream(messages, **_kwargs):
        captured.append(messages[1]["content"])
        yield "ok"

    monkeypatch.setattr("app.services.ai_provider.stream_ai_text", fake_stream)
    monkeypatch.setattr("app.services.recap_prompt.snapshot", lambda: {"text": "sys", "source": "default", "sha256": "x"})
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    _ = [e async for e in market_recap.recap_market_stream(repo, as_of=date(2026, 8, 27))]
    prompt = captured[0]
    assert "历史龙头" in prompt and "历史风向标" in prompt
    assert "未来泄露股" not in prompt and "未来风向标" not in prompt


def test_auction_benchmark_enrich_uses_qfq_and_filters_intraday_and_halted(tmp_path):
    """盘前风向标 _enrich 必须用前复权价格算跨日收益，并过滤盘中 quote_ts 与停牌零量行。"""
    from app.services import auction_benchmark as ab

    # 构造除权日(2026-08-27 10送10)：前复权价每日涨 5%，未复权价在除权日腰斩
    def write_enriched(day: str, rows: list[dict]):
        p = tmp_path / "kline_daily_enriched" / f"date={day}"
        p.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(rows, schema_overrides={"quote_ts": pl.Int64}).write_parquet(p / "part.parquet")

    write_enriched("2026-08-26", [
        {"symbol": "600519.SH", "open": 10.0, "close": 10.0, "volume": 1000.0, "quote_ts": None},
        {"symbol": "000858.SZ", "open": 20.0, "close": 20.0, "volume": 1000.0, "quote_ts": None},
    ])
    write_enriched("2026-08-27", [
        {"symbol": "600519.SH", "open": 10.2, "close": 10.5, "volume": 1200.0, "quote_ts": None},
        # 停牌零量行应被过滤
        {"symbol": "000858.SZ", "open": 20.0, "close": 20.0, "volume": 0.0, "quote_ts": None},
    ])
    write_enriched("2026-08-28", [
        # 盘中快照行(quote_ts 非空)应被过滤，避免污染 T+1 收益
        {"symbol": "600519.SH", "open": 10.6, "close": 11.5, "volume": 500.0, "quote_ts": 1700000000},
    ])

    items = [
        {"thscode": "600519.SH", "ticker": "600519", "name": "除权股", "auction_pct": 2.0, "tags": []},
        {"thscode": "000858.SZ", "ticker": "000858", "name": "停牌股", "auction_pct": 0.0, "tags": []},
    ]
    enriched = {r["thscode"]: r for r in ab._enrich(tmp_path, date(2026, 8, 27), items)}
    assert enriched["600519.SH"]["day0_pct"] == pytest.approx(10.5 / 10.0 - 1.0)
    assert enriched["600519.SH"]["day0_oc"] == pytest.approx(10.5 / 10.2 - 1.0)
    assert enriched["600519.SH"]["d1_pct"] is None  # 盘中快照已过滤
    assert enriched["000858.SZ"]["day0_pct"] is None  # 停牌零量行已过滤


def test_sector_monitor_reset_uses_beijing_timezone_and_mainline_st_cache_isolates_dirs(tmp_path):
    """sector_monitor 跨日重置必须按北京时间；market_mainline ST 缓存按目录与 mtime 隔离失效。"""
    from collections import deque

    from app.services import market_mainline
    from app.services.sector_monitor import SectorMonitorService

    svc = SectorMonitorService(SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))
    # 北京时间 2026-10-10 00:05 (= UTC 2026-10-09 16:05) 与 2026-10-10 08:05 (= UTC 2026-10-10 00:05) 属同一北京交易日
    t1 = datetime(2026, 10, 10, 0, 5, tzinfo=CN_TZ).timestamp()
    t2 = datetime(2026, 10, 10, 8, 5, tzinfo=CN_TZ).timestamp()
    svc._reset_history_for_day(t1)
    svc._history["idx:test"] = deque([(t1, 1.0)])
    svc._reset_history_for_day(t2)
    assert svc._history_day == "2026-10-10"
    assert len(svc._history["idx:test"]) == 1  # 不应在 UTC 跨日(北京 08:00)被误清空

    # market_mainline ST 缓存按目录隔离且随 instruments 更新失效
    dir_a, dir_b = tmp_path / "a", tmp_path / "b"
    (dir_a / "instruments").mkdir(parents=True)
    (dir_b / "instruments").mkdir(parents=True)
    p_a = dir_a / "instruments" / "instruments.parquet"
    p_b = dir_b / "instruments" / "instruments.parquet"
    pl.DataFrame({"symbol": ["000001.SZ"], "name": ["*ST甲"]}).write_parquet(p_a)
    pl.DataFrame({"symbol": ["000002.SZ"], "name": ["正常乙"]}).write_parquet(p_b)
    assert market_mainline.load_risk_warning_symbols(dir_a) == frozenset({"000001.SZ"})
    assert market_mainline.load_risk_warning_symbols(dir_b) == frozenset()
    # 摘帽更新后立即失效
    import os
    pl.DataFrame({"symbol": ["000001.SZ"], "name": ["摘帽甲"]}).write_parquet(p_a)
    st = p_a.stat()
    os.utime(p_a, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    assert market_mainline.load_risk_warning_symbols(dir_a) == frozenset()
