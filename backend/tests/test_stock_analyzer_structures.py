"""个股分析器 Stage F 确定性结构注入、30 行截断与客观持仓测试。"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl

from app.services import stock_analyzer


def _make_df(days: int = 260, *, name: str | None = None) -> pl.DataFrame:
    start = date(2025, 1, 2)
    rows = []
    for i in range(days):
        d = start + timedelta(days=i)
        # 构造一个上升波 + 跳空缺口
        base = 10.0 + (i % 40) * 0.12
        if i in (240, 245, 250, 255):
            base += 0.6
        row = {
            "date": d,
            "open": base,
            "high": base + 0.25,
            "low": base - 0.15,
            "close": base + 0.1,
            "raw_close": (base + 0.1) * 2.0,
            "raw_high": (base + 0.25) * 2.0,
            "raw_low": (base - 0.15) * 2.0,
            "volume": 1_000_000.0 + i * 1000.0,
            "amount": 20_000_000.0,
            "change_pct": 0.01,
            "ma5": base,
            "ma10": base - 0.05,
            "ma20": base - 0.1,
            "ma60": base - 0.2,
            "quote_ts": None,
        }
        if name is not None:
            row["name"] = name
        rows.append(row)
    return pl.DataFrame(rows)


class _FakeRepo:
    def __init__(self, data_dir, df: pl.DataFrame, asset_type: str = "stock") -> None:
        self.store = SimpleNamespace(data_dir=data_dir)
        self._df = df
        self._asset_type = asset_type
        self.windows: list[tuple[date, date]] = []

    def resolve_asset_type(self, symbol: str) -> str:
        return self._asset_type

    def get_daily_asset(self, asset_type, symbol, start, end, columns=None) -> pl.DataFrame:
        self.windows.append((start, end))
        return self._df


def test_load_kline_expands_window_to_250_trading_days(tmp_path):
    df_280 = _make_df(280)
    repo = _FakeRepo(tmp_path, df_280)
    loaded = stock_analyzer._load_kline(repo, "600519.SH")
    assert loaded.height == 250
    start, end = repo.windows[0]
    assert (end - start).days >= 450


def _stub_five_modules(monkeypatch, tmp_path, *, fail_box=False, fail_earnings=False):
    calls: list[str] = []

    def fake_box(repo, symbol, start, end, period="daily", **kwargs):
        calls.append("box")
        if fail_box:
            raise RuntimeError("box boom")
        return {
            "status": "ready",
            "active_box_ids": ["b1"],
            "boxes": [{
                "id": "b1",
                "lower": 10.5,
                "upper": 13.8,
                "status": "confirmed",
                "confirmed_date": "2025-08-01",
                "start_date": "2025-07-01",
                "end_date": "2025-09-01",
                "activity": {"state": "active"},
                "breakout": {"status": "none", "direction": None},
            }],
        }

    def fake_eb(repo, symbol, start, end, live_row=None, *, include_latest=False):
        calls.append(f"earnings:{include_latest}")
        if fail_earnings:
            raise RuntimeError("earnings boom")
        return {
            "status": "ready",
            "latest_event": {
                "date": "2025-08-20",
                "gap_lower": 11.0,
                "gap_upper": 11.6,
                "gap_breached": False,
                "breached_date": None,
                "markers": [{"date": "2025-08-28", "icon": 9, "event_date": "2025-08-20"}],
            },
        }

    def fake_wave(symbol, rows_by_date, calendar, halted, *, listing_date=None):
        calls.append(f"wave:{len(rows_by_date)}")
        return (
            {
                "data_status": "known",
                "as_of": calendar[-1],
                "current_wave_index": 1,
                "completed_wave_count": 1,
                "pullback_phase_at_time": "pullback_ge_5pct",
                "first_pullback_active": True,
                "second_wave_started": False,
                "first_impulse_return": 0.28,
                "retrace_pct": 0.35,
                "first_wave_start": {"extreme_date": "2025-07-01", "price": 10.0, "confirmed_at": "2025-07-05"},
                "first_wave_high": {"extreme_date": "2025-08-10", "price": 12.8, "confirmed_at": "2025-08-14"},
                "first_pullback_low": {"extreme_date": "2025-08-25", "price": 11.8, "confirmed_at": "2025-08-29"},
            },
            None,
        )

    class _FakeState:
        bases = ((10.0, 3000.0),)
        prev_stock = 12.0

    def fake_daily_states(root, calendar, securities, *, background=False):
        calls.append("abnormal_daily")
        sym = securities[0][0]
        return {
            sym: (
                _FakeState(),
                {
                    "status": "edge",
                    "as_of": calendar[-1],
                    "windows": {"10d": {"value": 0.72, "threshold": 1.0, "closeness": 0.72}},
                    "key_monitoring": {"active": True, "remaining_sessions": 4, "triggered_on": "2025-09-01"},
                },
            )
        }

    def fake_headroom(state, next_day, qfq_close, raw_close, *args, **kwargs):
        calls.append("abnormal_headroom")
        return {
            "status": "known",
            "severe_headroom_pct": 0.085,
            "d1_limit_triggers_severe": True,
            "severe_trigger_price": 26.1,
            "binding_window": "10d",
        }

    import app.indicators.abnormal_rules as ab_rules
    import app.services.abnormal_moves as ab_moves
    import app.services.box_oscillation as box_svc
    import app.services.earnings_breakout as eb_svc
    import app.services.evening_report_wave as wave_svc
    import app.services.trading_day as td_svc

    monkeypatch.setattr(box_svc, "get_box_oscillation", fake_box)
    monkeypatch.setattr(eb_svc, "get_earnings_breakout", fake_eb)
    monkeypatch.setattr(wave_svc, "compute_wave", fake_wave)
    monkeypatch.setattr(ab_moves, "daily_states", fake_daily_states)
    monkeypatch.setattr(ab_rules, "project_next_day_headroom", fake_headroom)
    all_days = [(date(2025, 1, 2) + timedelta(days=i)).isoformat() for i in range(270)]
    monkeypatch.setattr(td_svc, "calendar_status", lambda _d: {"days": all_days})
    return calls


def test_build_deterministic_structures_normal_stock_all_five(tmp_path, monkeypatch):
    calls = _stub_five_modules(monkeypatch, tmp_path)
    df = _make_df(250)
    repo = _FakeRepo(tmp_path, df, asset_type="stock")

    out = stock_analyzer._build_deterministic_structures(repo, tmp_path, "600519.SH", df)
    assert set(out) == {
        "box_oscillation",
        "price_gaps",
        "earnings_breakout",
        "evening_report_wave",
        "abnormal_rules",
    }
    assert out["box_oscillation"]["lower"] == 10.5
    assert out["box_oscillation"]["upper"] == 13.8
    assert out["box_oscillation"]["activity"]["state"] == "active"
    assert len(out["price_gaps"]) <= 3
    assert out["earnings_breakout"]["anchor_date"] == "2025-08-20"
    assert out["earnings_breakout"]["pullback_triggers"] == [{"date": "2025-08-28", "icon": 9}]
    assert out["evening_report_wave"]["L0"]["price"] == 10.0
    assert out["evening_report_wave"]["H1"]["price"] == 12.8
    assert out["evening_report_wave"]["L1"]["price"] == 11.8
    assert out["abnormal_rules"]["key_monitoring"]["active"] is True
    assert out["abnormal_rules"]["next_day_headroom"]["severe_headroom_pct"] == 0.085
    assert "earnings:True" in calls
    assert "wave:250" in calls


def test_build_deterministic_structures_etf_and_index_only_box_and_gaps(tmp_path, monkeypatch):
    df = _make_df(120)
    for asset_type, sym in (("etf", "510300.SH"), ("index", "000001.SH")):
        calls = _stub_five_modules(monkeypatch, tmp_path)
        repo = _FakeRepo(tmp_path, df, asset_type=asset_type)
        out = stock_analyzer._build_deterministic_structures(repo, tmp_path, sym, df)
        assert set(out) == {"box_oscillation", "price_gaps"}
        assert calls == ["box"]


def test_build_deterministic_structures_skips_abnormal_for_star_bse_st(tmp_path, monkeypatch):
    for sym, stock_name in (
        ("688001.SH", "科创样例"),
        ("830799.BJ", "北交样例"),
        ("600000.SH", "*ST样例"),
    ):
        calls = _stub_five_modules(monkeypatch, tmp_path)
        df = _make_df(120, name=stock_name)
        repo = _FakeRepo(tmp_path, df, asset_type="stock")
        out = stock_analyzer._build_deterministic_structures(repo, tmp_path, sym, df)
        assert "abnormal_rules" not in out
        assert "abnormal_daily" not in calls
        assert {"box_oscillation", "price_gaps", "earnings_breakout", "evening_report_wave"} <= set(out)


def test_build_deterministic_structures_isolates_module_exceptions(tmp_path, monkeypatch):
    _stub_five_modules(monkeypatch, tmp_path, fail_box=True, fail_earnings=True)
    df = _make_df(250)
    repo = _FakeRepo(tmp_path, df, asset_type="stock")
    out = stock_analyzer._build_deterministic_structures(repo, tmp_path, "600519.SH", df)
    assert "box_oscillation" not in out
    assert "earnings_breakout" not in out
    assert {"price_gaps", "evening_report_wave", "abnormal_rules"} == set(out)


def test_analyze_stock_stream_uses_30_rows_structures_and_sell_capacity(tmp_path, monkeypatch):
    _stub_five_modules(monkeypatch, tmp_path)
    df = _make_df(260)
    repo = _FakeRepo(tmp_path, df, asset_type="stock")

    captured_messages: list[list[dict]] = []

    async def fake_stream(messages, **kwargs):
        captured_messages.append(messages)
        yield "客观分析正文"

    import app.services.ai_provider as ai_prov
    import app.strategy.paper as paper_mod

    monkeypatch.setattr(ai_prov, "stream_ai_text", fake_stream)
    monkeypatch.setattr(stock_analyzer, "_load_financials", lambda _d, _s: {"metrics": [], "income": []})
    monkeypatch.setattr(paper_mod, "list_account_ids", lambda _d: ["acc1"])
    # 模拟静态 positions.json 中 available_qty=0 过期, 而动态 sell_capacity 返回 (500, 100) -> 400 可卖
    monkeypatch.setattr(
        paper_mod,
        "load_positions",
        lambda _d, account_id="default": {
            "600519.SH": {"qty": 500, "available_qty": 0, "avg_cost": 20.0}
        },
    )
    monkeypatch.setattr(
        paper_mod,
        "sell_capacity",
        lambda _d, symbol, account_id="default": (500, 100),
    )

    async def _collect():
        return [
            json.loads(ev)
            async for ev in stock_analyzer.analyze_stock_stream(repo, tmp_path, "600519.SH")
        ]

    events = asyncio.run(_collect())
    assert [e["type"] for e in events] == ["meta", "delta", "done"]
    assert len(captured_messages) == 1

    sys_prompt = captured_messages[0][0]["content"]
    user_prompt = captured_messages[0][1]["content"]
    assert "box_oscillation" in sys_prompt
    assert "肉眼臆测" in sys_prompt

    blocks = [json.loads(b) for b in re.findall(r"```json\n(.*?)\n```", user_prompt, re.DOTALL)]
    assert len(blocks) == 2
    structures_block, kline_block = blocks
    assert set(structures_block) == {
        "box_oscillation",
        "price_gaps",
        "earnings_breakout",
        "evening_report_wave",
        "abnormal_rules",
    }
    assert len(kline_block["rows"]) == 30
    # 动态 sell_capacity = 500 - 100 = 400 (不是静态 available_qty=0)
    assert "T+1当前可卖 400 股" in user_prompt
    assert "持仓 500 股" in user_prompt
    for forbidden in ("持有/减仓/加仓", "可执行参考"):
        assert forbidden not in user_prompt
