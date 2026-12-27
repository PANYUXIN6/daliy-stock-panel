"""晚报强势整理观察池（P 池）纯识别引擎与边界单元测试。"""
from __future__ import annotations

import math
from datetime import date, timedelta

import polars as pl
import pytest

from app.services.evening_report_consolidation import (
    RULE_VERSION,
    evaluate_symbol_consolidation,
    finalize_consolidation_watch,
    select_consolidation_watch,
    sort_consolidation_items,
)


def _calendar(start: str, count: int) -> list[str]:
    d = date.fromisoformat(start)
    out: list[str] = []
    while len(out) < count:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _bar(
    day: str,
    *,
    open_: float,
    high: float | None = None,
    low: float | None = None,
    close: float,
    raw_close: float | None = None,
    volume: float = 1000.0,
    amount: float = 5e8,
    ma5: float | None = None,
    bull_bear_line: float | None = None,
    formal: bool = True,
    symbol: str = "300508.SZ",
) -> dict:
    hi = high if high is not None else max(open_, close)
    lo = low if low is not None else min(open_, close)
    return {
        "symbol": symbol,
        "date": day,
        "open": open_,
        "high": hi,
        "low": lo,
        "close": close,
        "raw_close": close if raw_close is None else raw_close,
        "volume": volume,
        "amount": amount,
        "ma5": ma5,
        "bull_bear_line": bull_bear_line,
        "formal": formal,
    }


def _meta(
    symbol: str,
    *,
    name: str | None = None,
    board: str = "chinext",
    in_scope: bool = True,
    trading_normal: bool = True,
    qualification_pause: bool = False,
) -> dict:
    return {
        "symbol": symbol,
        "name": name or symbol,
        "board": board,
        "in_scope": in_scope,
        "trading_normal": trading_normal,
        "qualification_pause": qualification_pause,
    }


def _weihong_success_rows() -> tuple[list[str], dict[str, dict]]:
    """构造设计文档第 1 节维宏股份 300508.SZ 2026-12-15 至 2026-12-25 日线。"""
    cal = [
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-24",
        "2026-12-25",
    ]
    va = 2036.0
    rows = {
        "2026-12-15": _bar("2026-12-15", open_=45.0, close=45.80, volume=1100.0, amount=5e8, ma5=45.20, bull_bear_line=44.80),
        "2026-12-16": _bar("2026-12-16", open_=47.00, high=54.96, low=46.80, close=54.96, volume=va, amount=11e8, ma5=47.50, bull_bear_line=46.20),
        "2026-12-17": _bar("2026-12-17", open_=55.50, high=58.00, low=54.90, close=57.10, volume=va * 1.07, amount=12e8, ma5=49.05, bull_bear_line=47.53),
        "2026-12-18": _bar("2026-12-18", open_=56.80, high=57.00, low=54.00, close=54.50, volume=va * 0.69, amount=7.6e8, ma5=51.47, bull_bear_line=48.99),
        "2026-12-21": _bar("2026-12-21", open_=54.60, high=55.60, low=54.10, close=54.85, volume=va * 0.59, amount=6.6e8, ma5=53.44, bull_bear_line=50.07),
        "2026-12-22": _bar("2026-12-22", open_=55.00, high=56.90, low=54.70, close=56.34, volume=va * 0.70, amount=8.0e8, ma5=55.55, bull_bear_line=51.44),
        "2026-12-23": _bar("2026-12-23", open_=56.20, high=57.50, low=55.83, close=57.01, volume=va * 0.68, amount=7.9e8, ma5=55.96, bull_bear_line=52.64),
        "2026-12-24": _bar("2026-12-24", open_=57.20, high=65.00, low=57.10, close=64.00, volume=va * 0.87, amount=11e8, ma5=57.34, bull_bear_line=54.44),
        "2026-12-25": _bar("2026-12-25", open_=64.50, high=66.00, low=63.00, close=65.00, volume=va * 0.80, amount=10e8, ma5=59.44, bull_bear_line=56.30),
    }
    return cal, rows


def test_weihong_success_timeline_and_no_lookahead():
    cal, rows = _weihong_success_rows()

    # 12-18（k=2）：未满三天，不入池
    r_18 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date="2026-12-18", name="维宏股份")
    assert r_18["item"] is None

    # 12-21（k=3）：首次强势横盘
    r_21 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date="2026-12-21", name="维宏股份")
    item_21 = r_21["item"]
    assert item_21 is not None
    assert item_21["anchor_date"] == "2026-12-16"
    assert item_21["first_signal_date"] == "2026-12-21"
    assert item_21["sessions_since_anchor"] == 3
    assert item_21["is_new"] is True
    assert item_21["state"] == "watch"
    assert item_21["grade"] == "strong"
    assert item_21["held_ma5"] is True
    assert math.isclose(item_21["anchor_return"], 54.96 / 45.80 - 1.0, abs_tol=1e-12)
    assert math.isclose(item_21["prior_upper_close"], 57.10, abs_tol=1e-12)
    assert math.isclose(item_21["range_pct"], 57.10 / 54.50 - 1.0, abs_tol=1e-12)
    assert math.isclose(item_21["volume_vs_anchor"], 0.59, abs_tol=1e-12)
    assert math.isclose(item_21["anchor_body_mid"], (47.00 + 54.96) / 2.0, abs_tol=1e-12)
    assert item_21["breakout_volume_ratio"] is None

    # 12-22（k=4）：继续强势横盘
    r_22 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date="2026-12-22", name="维宏股份")
    item_22 = r_22["item"]
    assert item_22 is not None
    assert item_22["state"] == "watch"
    assert item_22["grade"] == "strong"
    assert item_22["held_ma5"] is True
    assert item_22["is_new"] is False
    assert item_22["first_signal_date"] == "2026-12-21"

    # 12-23（k=5）：盘中最低 55.83 低于 MA5 55.96，但收盘 57.01 仍守住两条线
    r_23 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date="2026-12-23", name="维宏股份")
    item_23 = r_23["item"]
    assert item_23 is not None
    assert item_23["state"] == "watch"
    assert item_23["grade"] == "strong"
    assert item_23["held_ma5"] is True
    assert item_23["sessions_since_anchor"] == 5
    assert math.isclose(item_23["distance_to_upper_close"], 57.01 / 57.10 - 1.0, abs_tol=1e-12)

    # 12-24（k=6）：放量突破，先确认突破而非平台过宽
    r_24 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date="2026-12-24", name="维宏股份")
    item_24 = r_24["item"]
    assert item_24 is not None
    assert item_24["state"] == "breakout"
    assert item_24["grade"] is None
    assert item_24["is_new"] is False
    assert item_24["prior_upper_close"] == 57.10
    assert math.isclose(item_24["range_pct"], 57.10 / 54.50 - 1.0, abs_tol=1e-12)
    expected_bvr = 0.87 / ((0.59 + 0.70 + 0.68) / 3.0)
    assert math.isclose(item_24["breakout_volume_ratio"], expected_bvr, abs_tol=1e-12)

    # 12-25（k=7）：突破次日该轮不再出现
    r_25 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date="2026-12-25", name="维宏股份")
    assert r_25["item"] is None
    by_anchor = {o["anchor_date"]: o for o in r_25["outcomes"]}
    assert by_anchor["2026-12-16"]["reason"] == "prior_breakout_completed"

    # 追加未来剧烈行情后重算历史旧日结果严格不变（无未来函数）
    extended_cal = [*cal, "2026-12-28", "2026-12-29"]
    extended_rows = {
        **rows,
        "2026-12-28": _bar("2026-12-28", open_=60.0, close=30.0, volume=9999.0, amount=1e8, ma5=50.0, bull_bear_line=52.0),
        "2026-12-29": _bar("2026-12-29", open_=30.0, close=25.0, volume=9999.0, amount=1e8, ma5=40.0, bull_bear_line=48.0),
    }
    for check_day, prev_item in (("2026-12-21", item_21), ("2026-12-23", item_23), ("2026-12-24", item_24)):
        rerun = evaluate_symbol_consolidation(
            "300508.SZ", extended_rows, extended_cal, board="chinext", trade_date=check_day, name="维宏股份",
        )
        assert rerun["item"] == prev_item


def test_weihong_counterexample_break_bull_bear_no_revival():
    """11-10 启动、11-13 强势横盘、11-16 跌破多空线立即退出，后续重新站回也不复活。"""
    cal = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18"]
    va = 1800.0
    rows = {
        "2026-11-09": _bar("2026-11-09", open_=41.0, close=42.00, volume=900.0, amount=4e8, ma5=41.50, bull_bear_line=41.00),
        "2026-11-10": _bar("2026-11-10", open_=43.0, close=48.50, volume=va, amount=9e8, ma5=44.00, bull_bear_line=43.50),
        "2026-11-11": _bar("2026-11-11", open_=48.6, close=49.80, volume=va * 0.90, amount=8e8, ma5=46.00, bull_bear_line=45.00),
        "2026-11-12": _bar("2026-11-12", open_=49.5, close=49.10, volume=va * 0.85, amount=7e8, ma5=47.50, bull_bear_line=46.00),
        "2026-11-13": _bar("2026-11-13", open_=49.2, close=49.55, volume=va * 0.65, amount=6e8, ma5=48.59, bull_bear_line=46.72),
        "2026-11-16": _bar("2026-11-16", open_=49.0, close=45.20, volume=va * 0.70, amount=6e8, ma5=48.43, bull_bear_line=46.68),
        # 假设 11-17/11-18 重新拉回多空线之上，同一启动日仍不得复活
        "2026-11-17": _bar("2026-11-17", open_=45.5, close=49.00, volume=va * 0.60, amount=6e8, ma5=48.50, bull_bear_line=46.80),
        "2026-11-18": _bar("2026-11-18", open_=49.0, close=49.50, volume=va * 0.55, amount=6e8, ma5=48.50, bull_bear_line=47.00),
    }

    r_13 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date="2026-11-13")
    assert r_13["item"] is not None
    assert r_13["item"]["state"] == "watch"
    assert r_13["item"]["grade"] == "strong"

    r_16 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date="2026-11-16")
    assert r_16["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_16["outcomes"]}["2026-11-10"] == "broke_bull_bear"

    r_17 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date="2026-11-17")
    assert r_17["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_17["outcomes"]}["2026-11-10"] == "broke_bull_bear"


def test_ma5_dip_and_recovery_and_bull_bear_priority():
    cal = _calendar("2026-10-05", 7)
    rows = {
        cal[0]: _bar(cal[0], open_=9.8, close=10.0, volume=1000.0, amount=4e8, ma5=9.9, bull_bear_line=9.8),
        cal[1]: _bar(cal[1], open_=10.1, close=11.0, volume=2000.0, amount=6e8, ma5=10.2, bull_bear_line=10.0),
        cal[2]: _bar(cal[2], open_=11.0, close=11.2, volume=1800.0, amount=6e8, ma5=10.6, bull_bear_line=10.4),
        cal[3]: _bar(cal[3], open_=11.1, close=11.1, volume=1700.0, amount=5e8, ma5=10.9, bull_bear_line=10.6),
        # 第 3 天：守住多空线 10.70，但收在 MA5(11.05) 下方
        cal[4]: _bar(cal[4], open_=11.0, close=10.90, volume=1200.0, amount=5e8, ma5=11.05, bull_bear_line=10.70),
        # 第 4 天：收回 MA5(11.10) 上方
        cal[5]: _bar(cal[5], open_=10.95, close=11.15, volume=1400.0, amount=5e8, ma5=11.10, bull_bear_line=10.80),
        # 第 5 天：MA5(10.80) 低于多空线(11.00)，收盘 10.90 虽站上 MA5 但跌破多空线 -> 先执行多空线规则退出
        cal[6]: _bar(cal[6], open_=11.10, close=10.90, volume=1200.0, amount=5e8, ma5=10.80, bull_bear_line=11.00),
    }

    r3 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date=cal[4])
    assert r3["item"] is not None
    assert r3["item"]["grade"] == "normal"
    assert r3["item"]["held_ma5"] is False
    assert r3["item"]["first_signal_date"] == cal[4]
    assert r3["item"]["is_new"] is True

    r4 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date=cal[5])
    assert r4["item"] is not None
    assert r4["item"]["grade"] == "strong"
    assert r4["item"]["held_ma5"] is False
    assert r4["item"]["first_signal_date"] == cal[4]
    assert r4["item"]["is_new"] is False

    r5 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date=cal[6])
    assert r5["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r5["outcomes"]}[cal[1]] == "broke_bull_bear"


def test_bull_bear_line_boundaries():
    """收盘等于多空线、盘中跌破后收回均保留；收盘低于多空线退出且不再复活。"""
    cal = _calendar("2026-10-12", 7)
    base = {
        cal[0]: _bar(cal[0], open_=9.8, close=10.0, volume=1000.0, amount=5e8, ma5=9.9, bull_bear_line=9.8),
        cal[1]: _bar(cal[1], open_=10.2, close=11.0, volume=2000.0, amount=6e8, ma5=10.3, bull_bear_line=10.1),
        # 第 1 天：盘中最低 9.50 跌破多空线 10.50，但收盘 11.10 收回
        cal[2]: _bar(cal[2], open_=11.0, high=11.2, low=9.50, close=11.10, volume=1800.0, amount=6e8, ma5=10.7, bull_bear_line=10.50),
        # 第 2 天：收盘恰等于多空线 10.80
        cal[3]: _bar(cal[3], open_=11.0, high=11.1, low=10.20, close=10.80, volume=1700.0, amount=5e8, ma5=10.8, bull_bear_line=10.80),
        # 第 3 天：收盘恰等于多空线 10.90
        cal[4]: _bar(cal[4], open_=10.8, high=11.0, low=10.10, close=10.90, volume=1400.0, amount=5e8, ma5=10.9, bull_bear_line=10.90),
    }
    res_ok = evaluate_symbol_consolidation("300508.SZ", base, cal, board="chinext", trade_date=cal[4])
    assert res_ok["item"] is not None
    assert res_ok["item"]["state"] == "watch"
    assert res_ok["item"]["grade"] == "strong"

    # 第 4 天收盘略低于多空线，第 5 天站回 -> 退出且不可复活
    broken = {
        **base,
        cal[5]: _bar(cal[5], open_=10.90, close=10.89, volume=1200.0, amount=5e8, ma5=10.85, bull_bear_line=10.90),
        cal[6]: _bar(cal[6], open_=10.90, close=11.05, volume=1200.0, amount=5e8, ma5=10.90, bull_bear_line=10.90),
    }
    assert evaluate_symbol_consolidation("300508.SZ", broken, cal, board="chinext", trade_date=cal[5])["item"] is None
    r6 = evaluate_symbol_consolidation("300508.SZ", broken, cal, board="chinext", trade_date=cal[6])
    assert r6["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r6["outcomes"]}[cal[1]] == "broke_bull_bear"


def test_range_shrink_and_first_signal_window_boundaries():
    """宽度恰为 6%、量比恰为 80% 均通过；第 5 天可首入，第 6 天无首入信号不能入池；续留期不复检缩量。"""
    cal = _calendar("2026-10-19", 9)
    # 恰 6% 宽度：min=10.0, max=10.6 -> 10.6/10.0 - 1 == 0.06；恰 80% 量比：1600 / 2000 == 0.80
    exact_rows = {
        cal[0]: _bar(cal[0], open_=8.9, close=9.0, volume=1000.0, amount=5e8, ma5=8.9, bull_bear_line=8.8),
        cal[1]: _bar(cal[1], open_=9.2, close=10.0, volume=2000.0, amount=6e8, ma5=9.3, bull_bear_line=9.2),
        cal[2]: _bar(cal[2], open_=10.1, close=10.6, volume=1900.0, amount=6e8, ma5=9.8, bull_bear_line=9.6),
        cal[3]: _bar(cal[3], open_=10.5, close=10.2, volume=1800.0, amount=5e8, ma5=10.0, bull_bear_line=9.8),
        cal[4]: _bar(cal[4], open_=10.2, close=10.3, volume=1600.0, amount=5e8, ma5=10.2, bull_bear_line=9.9),
        # 第 4 天续留期恢复放量（V/VA = 0.95 > 0.80），未突破且宽度 <= 6%，仍续留
        cal[5]: _bar(cal[5], open_=10.3, close=10.4, volume=1900.0, amount=5e8, ma5=10.3, bull_bear_line=10.0),
    }
    res_eq = evaluate_symbol_consolidation("300508.SZ", exact_rows, cal, board="chinext", trade_date=cal[4])
    assert res_eq["item"] is not None
    assert math.isclose(res_eq["item"]["range_pct"], 0.06, abs_tol=1e-12)
    assert math.isclose(res_eq["item"]["volume_vs_anchor"], 0.80, abs_tol=1e-12)

    res_keep = evaluate_symbol_consolidation("300508.SZ", exact_rows, cal, board="chinext", trade_date=cal[5])
    assert res_keep["item"] is not None
    assert res_keep["item"]["state"] == "watch"
    assert res_keep["item"]["volume_vs_anchor"] > 0.80

    # 宽度略超 6%（10.61/10.0 - 1 = 0.061）不通过
    too_wide = {**exact_rows, cal[2]: _bar(cal[2], open_=10.1, close=10.61, volume=1900.0, amount=6e8, ma5=9.8, bull_bear_line=9.6)}
    assert evaluate_symbol_consolidation("300508.SZ", too_wide, cal, board="chinext", trade_date=cal[4])["item"] is None

    # 首次达标在第 5 天 vs 第 6 天
    day5_rows = {
        cal[0]: _bar(cal[0], open_=8.9, close=9.0, volume=1000.0, amount=5e8, ma5=8.9, bull_bear_line=8.8),
        cal[1]: _bar(cal[1], open_=9.2, close=10.0, volume=2000.0, amount=6e8, ma5=9.3, bull_bear_line=9.2),
        cal[2]: _bar(cal[2], open_=10.0, close=10.2, volume=1900.0, amount=6e8, ma5=9.8, bull_bear_line=9.6),
        cal[3]: _bar(cal[3], open_=10.2, close=10.1, volume=1800.0, amount=5e8, ma5=10.0, bull_bear_line=9.8),
        cal[4]: _bar(cal[4], open_=10.1, close=10.2, volume=1800.0, amount=5e8, ma5=10.1, bull_bear_line=9.9),  # k=3 未缩量
        cal[5]: _bar(cal[5], open_=10.2, close=10.3, volume=1700.0, amount=5e8, ma5=10.2, bull_bear_line=10.0),  # k=4 未缩量
        cal[6]: _bar(cal[6], open_=10.3, close=10.2, volume=1600.0, amount=5e8, ma5=10.2, bull_bear_line=10.0),  # k=5 恰 80% 首次达标
        cal[7]: _bar(cal[7], open_=10.2, close=10.3, volume=1200.0, amount=5e8, ma5=10.2, bull_bear_line=10.0),  # k=6
    }
    r_d5 = evaluate_symbol_consolidation("300508.SZ", day5_rows, cal, board="chinext", trade_date=cal[6])
    assert r_d5["item"] is not None
    assert r_d5["item"]["first_signal_date"] == cal[6]
    assert r_d5["item"]["sessions_since_anchor"] == 5

    # 第 5 天仍未缩量（1650/2000=0.825），第 6 天才缩量（1200/2000=0.60） -> 不能入池
    day6_only = {**day5_rows, cal[6]: _bar(cal[6], open_=10.3, close=10.2, volume=1650.0, amount=5e8, ma5=10.2, bull_bear_line=10.0)}
    r_d6 = evaluate_symbol_consolidation("300508.SZ", day6_only, cal, board="chinext", trade_date=cal[7])
    assert r_d6["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_d6["outcomes"]}[cal[1]] == "no_first_signal"

    # 续留期未突破但宽度超 6%：区分向上扩张 range_expanded_up 与向下破坏 range_broken_down
    expand_up = {
        **exact_rows,
        cal[5]: _bar(cal[5], open_=10.3, close=10.70, volume=1000.0, amount=5e8, ma5=10.3, bull_bear_line=10.0),
    }
    r_up = evaluate_symbol_consolidation("300508.SZ", expand_up, cal, board="chinext", trade_date=cal[5])
    assert r_up["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_up["outcomes"]}[cal[1]] == "range_expanded_up"

    break_down = {
        **exact_rows,
        cal[5]: _bar(cal[5], open_=10.2, close=9.95, volume=1000.0, amount=5e8, ma5=10.2, bull_bear_line=9.90),
    }
    r_dn = evaluate_symbol_consolidation("300508.SZ", break_down, cal, board="chinext", trade_date=cal[5])
    assert r_dn["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_dn["outcomes"]}[cal[1]] == "range_broken_down"


def test_breakout_boundaries_and_prior_upper_update():
    """等于前上沿不算突破；无量微创新高更新上沿；超上沿且量比恰 1.20 且总宽超 6% 仍先确认突破；突破次日结束。"""
    cal = _calendar("2026-10-26", 8)
    base = {
        cal[0]: _bar(cal[0], open_=9.0, close=9.0, volume=1000.0, amount=5e8, ma5=9.0, bull_bear_line=8.9),
        cal[1]: _bar(cal[1], open_=9.2, close=10.0, volume=2000.0, amount=6e8, ma5=9.3, bull_bear_line=9.2),
        cal[2]: _bar(cal[2], open_=10.0, close=10.40, volume=1500.0, amount=5e8, ma5=9.8, bull_bear_line=9.6),
        cal[3]: _bar(cal[3], open_=10.3, close=10.10, volume=1200.0, amount=5e8, ma5=10.0, bull_bear_line=9.8),
        cal[4]: _bar(cal[4], open_=10.1, close=10.20, volume=1200.0, amount=5e8, ma5=10.1, bull_bear_line=9.9),  # F 日，前3日均量=(1500+1200+1200)/3=1300
    }

    # 收盘恰等于前上沿 10.40，且量比 >= 1.20 -> 不算突破，仍为 watch
    equal_upper = {
        **base,
        cal[5]: _bar(cal[5], open_=10.2, close=10.40, volume=2000.0, amount=6e8, ma5=10.2, bull_bear_line=10.0),
    }
    r_eq = evaluate_symbol_consolidation("300508.SZ", equal_upper, cal, board="chinext", trade_date=cal[5])
    assert r_eq["item"] is not None
    assert r_eq["item"]["state"] == "watch"
    assert r_eq["item"]["breakout_volume_ratio"] is None

    # 无量微创新高（10.45 > 10.40，量比 1000/1300 < 1.20，宽度 4.5% <= 6%）-> 仍 watch，次日上沿更新为 10.45
    quiet_high = {
        **base,
        cal[5]: _bar(cal[5], open_=10.2, close=10.45, volume=1000.0, amount=5e8, ma5=10.2, bull_bear_line=10.0),
        cal[6]: _bar(cal[6], open_=10.4, close=10.44, volume=1000.0, amount=5e8, ma5=10.3, bull_bear_line=10.1),
    }
    r_q5 = evaluate_symbol_consolidation("300508.SZ", quiet_high, cal, board="chinext", trade_date=cal[5])
    assert r_q5["item"] is not None and r_q5["item"]["state"] == "watch"
    assert r_q5["item"]["prior_upper_close"] == 10.40
    r_q6 = evaluate_symbol_consolidation("300508.SZ", quiet_high, cal, board="chinext", trade_date=cal[6])
    assert r_q6["item"] is not None and r_q6["item"]["state"] == "watch"
    assert r_q6["item"]["prior_upper_close"] == 10.45

    # 超过前上沿（11.50 > 10.40，当日总宽 15% > 6%）且量比恰为 1.20（1560 / 1300 == 1.20）-> 先确认突破
    exact_bo = {
        **base,
        cal[5]: _bar(cal[5], open_=10.3, close=11.50, volume=1560.0, amount=7e8, ma5=10.5, bull_bear_line=10.2),
        cal[6]: _bar(cal[6], open_=11.5, close=11.60, volume=1400.0, amount=7e8, ma5=10.8, bull_bear_line=10.5),
    }
    r_bo = evaluate_symbol_consolidation("300508.SZ", exact_bo, cal, board="chinext", trade_date=cal[5])
    assert r_bo["item"] is not None
    assert r_bo["item"]["state"] == "breakout"
    assert r_bo["item"]["grade"] is None
    assert r_bo["item"]["prior_upper_close"] == 10.40
    assert math.isclose(r_bo["item"]["range_pct"], 10.40 / 10.0 - 1.0, abs_tol=1e-12)
    assert math.isclose(r_bo["item"]["breakout_volume_ratio"], 1.20, abs_tol=1e-12)

    # 突破次日不再出现
    r_after = evaluate_symbol_consolidation("300508.SZ", exact_bo, cal, board="chinext", trade_date=cal[6])
    assert r_after["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_after["outcomes"]}[cal[1]] == "prior_breakout_completed"


def test_day8_valid_and_day9_expired():
    """第 8 天仍有效（可 watch 或 breakout），第 9 天移出窗口自动过期。"""
    cal = _calendar("2026-11-02", 12)
    rows = {
        cal[0]: _bar(cal[0], open_=9.0, close=9.0, volume=1000.0, amount=5e8, ma5=9.0, bull_bear_line=8.9),
        cal[1]: _bar(cal[1], open_=9.2, close=10.0, volume=2000.0, amount=6e8, ma5=9.4, bull_bear_line=9.2),
    }
    for i in range(2, 11):
        rows[cal[i]] = _bar(
            cal[i], open_=10.1, close=10.2, volume=1200.0, amount=5e8, ma5=10.1, bull_bear_line=9.9,
        )

    # cal[9] -> k = 9 - 1 = 8 仍有效
    r8 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date=cal[9])
    assert r8["item"] is not None
    assert r8["item"]["sessions_since_anchor"] == 8
    assert r8["item"]["state"] == "watch"

    # cal[10] -> k = 10 - 1 = 9 过期不再展示
    r9 = evaluate_symbol_consolidation("300508.SZ", rows, cal, board="chinext", trade_date=cal[10])
    assert r9["item"] is None


def test_missing_data_suspension_and_ma5_degradation():
    """停牌/缺日线/非正式/成交量非正/缺多空线/缺当日raw_close 跳过并记录原因；缺 MA5 降级待核验。"""
    cal = _calendar("2026-11-02", 6)
    base = {
        cal[0]: _bar(cal[0], open_=9.0, close=9.0, volume=1000.0, amount=5e8, ma5=9.0, bull_bear_line=8.9),
        cal[1]: _bar(cal[1], open_=9.2, close=10.0, volume=2000.0, amount=6e8, ma5=9.4, bull_bear_line=9.2),
        cal[2]: _bar(cal[2], open_=10.1, close=10.2, volume=1600.0, amount=5e8, ma5=9.8, bull_bear_line=9.6),
        cal[3]: _bar(cal[3], open_=10.2, close=10.1, volume=1400.0, amount=5e8, ma5=10.0, bull_bear_line=9.8),
        cal[4]: _bar(cal[4], open_=10.1, close=10.2, volume=1200.0, amount=5e8, ma5=10.1, bull_bear_line=9.9),
    }

    # 1) 中途停牌 -> 不拼接，跳过并记 window_halted
    r_halt = evaluate_symbol_consolidation("300508.SZ", base, cal[:5], halted_days={cal[3]}, board="chinext", trade_date=cal[4])
    assert r_halt["item"] is None
    assert r_halt["has_affected_missing_skip"] is True
    assert {o["anchor_date"]: o["reason"] for o in r_halt["outcomes"]}[cal[1]] == "window_halted"

    # 2) 中途缺行 -> 不拼接，记 window_missing_formal_bar
    missing_row = {k: v for k, v in base.items() if k != cal[3]}
    r_miss = evaluate_symbol_consolidation("300508.SZ", missing_row, cal[:5], board="chinext", trade_date=cal[4])
    assert r_miss["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_miss["outcomes"]}[cal[1]] == "window_missing_formal_bar"

    # 3) 当日 formal=False -> 跳过
    non_formal = {**base, cal[4]: {**base[cal[4]], "formal": False}}
    r_nf = evaluate_symbol_consolidation("300508.SZ", non_formal, cal[:5], board="chinext", trade_date=cal[4])
    assert r_nf["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_nf["outcomes"]}[cal[1]] == "window_missing_formal_bar"

    # 4) 成交量为 0（不得算缩量）-> 跳过并记 window_invalid_ohlcv
    zero_vol = {**base, cal[4]: {**base[cal[4]], "volume": 0.0}}
    r_zv = evaluate_symbol_consolidation("300508.SZ", zero_vol, cal[:5], board="chinext", trade_date=cal[4])
    assert r_zv["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_zv["outcomes"]}[cal[1]] == "window_invalid_ohlcv"

    # 5) 缺 bull_bear_line（不得算破位）-> 跳过并记 window_missing_bull_bear_line
    no_bbl = {**base, cal[3]: {**base[cal[3]], "bull_bear_line": None}}
    r_bbl = evaluate_symbol_consolidation("300508.SZ", no_bbl, cal[:5], board="chinext", trade_date=cal[4])
    assert r_bbl["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_bbl["outcomes"]}[cal[1]] == "window_missing_bull_bear_line"

    # 6) 当日缺 raw_close -> 跳过并记 window_invalid_raw_close
    no_raw = {**base, cal[4]: {**base[cal[4]], "raw_close": 0.0}}
    r_raw = evaluate_symbol_consolidation("300508.SZ", no_raw, cal[:5], board="chinext", trade_date=cal[4])
    assert r_raw["item"] is None
    assert {o["anchor_date"]: o["reason"] for o in r_raw["outcomes"]}[cal[1]] == "window_invalid_raw_close"

    # 7) 仅缺失 MA5：仍可判断多空线，grade=None；未破过 MA5 -> held_ma5=None；曾破过 MA5 -> held_ma5=False
    no_ma5 = {**base, cal[4]: {**base[cal[4]], "ma5": None}}
    r_ma5_none = evaluate_symbol_consolidation("300508.SZ", no_ma5, cal[:5], board="chinext", trade_date=cal[4])
    assert r_ma5_none["item"] is not None
    assert r_ma5_none["item"]["grade"] is None
    assert r_ma5_none["item"]["held_ma5"] is None

    no_ma5_broken = {
        **no_ma5,
        cal[3]: {**base[cal[3]], "ma5": 10.50},  # C[cal[3]]=10.1 < 10.50，已确认破过 MA5
    }
    r_ma5_false = evaluate_symbol_consolidation("300508.SZ", no_ma5_broken, cal[:5], board="chinext", trade_date=cal[4])
    assert r_ma5_false["item"] is not None
    assert r_ma5_false["item"]["grade"] is None
    assert r_ma5_false["item"]["held_ma5"] is False


@pytest.mark.parametrize(
    ("board", "open_a", "close_a", "amount", "expected_hit"),
    [
        # 一字板 C == O，即便涨 20% 也不满足
        ("chinext", 12.0, 12.0, 5e8, False),
        # 主板启动阳线恰 7%、流动性恰 3 亿 -> 通过
        ("main", 10.1, 10.7, 3e8, True),
        # 主板 6.99% -> 不通过
        ("main", 10.1, 10.699, 3e8, False),
        # 主板流动性 2.99 亿 -> 不通过
        ("main", 10.1, 10.7, 2.99e8, False),
        # 创业板恰 10%、流动性恰 4.5 亿 -> 通过
        ("chinext", 10.1, 11.0, 4.5e8, True),
        # 创业板 9.99% -> 不通过
        ("chinext", 10.1, 10.999, 4.5e8, False),
        # 创业板流动性 4.49 亿 -> 不通过
        ("chinext", 10.1, 11.0, 4.49e8, False),
    ],
)
def test_one_word_and_board_thresholds(board, open_a, close_a, amount, expected_hit):
    cal = _calendar("2026-11-09", 5)
    sym = "300508.SZ" if board == "chinext" else "600519.SH"
    rows = {
        cal[0]: _bar(cal[0], open_=9.9, close=10.0, volume=1000.0, amount=amount, ma5=9.9, bull_bear_line=9.8, symbol=sym),
        cal[1]: _bar(cal[1], open_=open_a, close=close_a, volume=2000.0, amount=amount, ma5=10.2, bull_bear_line=10.0, symbol=sym),
        cal[2]: _bar(cal[2], open_=close_a, close=close_a, volume=1500.0, amount=amount, ma5=10.4, bull_bear_line=10.1, symbol=sym),
        cal[3]: _bar(cal[3], open_=close_a, close=close_a, volume=1400.0, amount=amount, ma5=10.5, bull_bear_line=10.2, symbol=sym),
        cal[4]: _bar(cal[4], open_=close_a, close=close_a, volume=1200.0, amount=amount, ma5=10.6, bull_bear_line=10.3, symbol=sym),
    }
    res = evaluate_symbol_consolidation(sym, rows, cal, board=board, trade_date=cal[4])
    assert (res["item"] is not None) is expected_hit


def test_multiple_anchor_dates_priority_and_idempotency():
    """同股多启动日：独立判断，优先 breakout，否则取最近有效 watch，每只股票最多一行且幂等。"""
    cal = _calendar("2026-11-16", 10)
    # 主板：cal[1] 收 10.70 (+7% 启动 A1)，cal[2] 回踩到 10.10（未破多空线，10.70/10.10-1=5.94%<=6%），
    # cal[3] 再收大阳 10.85 (+7.43% 启动 A2) -> 此时 cal[3] 超过 10.70 但 A1 尚未到达 F(最早 cal[4])，
    # 等到 cal[4] A1 的宽度 10.85/10.10-1 = 7.43% > 6% 淘汰。为了构造两个同时有效的启动日：
    # 用创业板：A1=cal[1](10.0->11.0, +10%), cal[2]=10.50 (范围 11.0/10.5-1=4.76%),
    # 主板更容易同时满足：A1=cal[1](10.0->10.70, +7%), cal[2]=10.30, A2=cal[3] 需要 +7% -> 11.021，
    # 11.021/10.30-1=7.0% > 6% —— 注意：如果 A2 在 A1 的 [A1+1..D] 之内涨 >=7%，A1 的宽度必然 >=7% > 6%！
    # 唯一的例外是：A1 已经在 A2 当天确认 breakout（或 A2 发生在 A1 的 F 之后且当天突破！）
    # 场景 A：A1=cal[1] 在 cal[4] 找到 F1，cal[5] 回调至 10.40，cal[6] 放量收 11.15（+7.21% 主板启动 A2，同时对 A1 是 breakout！）
    # 到了 cal[6]：A1 状态为 breakout（A2 k=0 还未满 3 天）。
    # 场景 B（验证同日双 breakout/watch 裁决）：
    # A1=cal[1] (+7%: 10.0 -> 10.70)，cal[2]=10.50，cal[3]=10.55，cal[4]=10.60 (F1, k=3)；
    # 在 cal[1]..cal[5] 横盘期间没有新阳线，但如果 A1 在 cal[4] 确认 F1，A2=cal[2] 恰也满足 +7%：
    # 即 cal[0]=9.40 -> cal[1]=10.10 (+7.45%, A1) -> cal[2]=10.81 (+7.03%, A2) -> cal[3]=10.65 -> cal[4]=10.68 -> cal[5]=10.66
    # 核对 A1 在 cal[5]：区间 [10.10, 10.81] 宽 7.03% > 6%（不通过），所以双 watch 需用宽容或不可能在 6% 内嵌套两根 7% 阳线！
    # 而 A1 突破 + A2 watch 呢？若 A1 已经突破（例如 cal[5] A1 突破 11.20，同时 cal[5] 相对 cal[4]=10.45 涨 7.18% 成为 A2），
    # 到 cal[8] A1 已结束（prior_breakout_completed），A2 恰为 k=3 成为新的 watch！
    rows = {
        cal[0]: _bar(cal[0], open_=9.9, close=10.00, volume=1000.0, amount=4e8, ma5=9.9, bull_bear_line=9.8, symbol="600001.SH"),
        cal[1]: _bar(cal[1], open_=10.1, close=10.70, volume=2000.0, amount=5e8, ma5=10.2, bull_bear_line=10.0, symbol="600001.SH"),
        cal[2]: _bar(cal[2], open_=10.7, close=10.80, volume=1600.0, amount=4e8, ma5=10.4, bull_bear_line=10.2, symbol="600001.SH"),
        cal[3]: _bar(cal[3], open_=10.8, close=10.60, volume=1400.0, amount=4e8, ma5=10.5, bull_bear_line=10.3, symbol="600001.SH"),
        cal[4]: _bar(cal[4], open_=10.6, close=10.45, volume=1200.0, amount=4e8, ma5=10.5, bull_bear_line=10.3, symbol="600001.SH"),  # F1(A1)
        # cal[5]: 相对 cal[4]=10.45 涨 +7.18% 到 11.20 -> 同时触发 A1 放量突破，并成为新启动阳线 A2！
        cal[5]: _bar(cal[5], open_=10.5, close=11.20, volume=2200.0, amount=6e8, ma5=10.7, bull_bear_line=10.5, symbol="600001.SH"),
        cal[6]: _bar(cal[6], open_=11.2, close=11.30, volume=1800.0, amount=5e8, ma5=10.9, bull_bear_line=10.6, symbol="600001.SH"),
        cal[7]: _bar(cal[7], open_=11.3, close=11.15, volume=1600.0, amount=5e8, ma5=11.0, bull_bear_line=10.7, symbol="600001.SH"),
        cal[8]: _bar(cal[8], open_=11.1, close=11.25, volume=1500.0, amount=5e8, ma5=11.1, bull_bear_line=10.8, symbol="600001.SH"),  # F2(A2)
    }
    r5 = evaluate_symbol_consolidation("600001.SH", rows, cal, board="main", trade_date=cal[5])
    assert r5["item"] is not None
    assert r5["item"]["anchor_date"] == cal[1]
    assert r5["item"]["state"] == "breakout"

    r8 = evaluate_symbol_consolidation("600001.SH", rows, cal, board="main", trade_date=cal[8])
    assert r8["item"] is not None
    assert r8["item"]["anchor_date"] == cal[5]
    assert r8["item"]["state"] == "watch"
    assert r8["item"]["first_signal_date"] == cal[8]
    # 同一天重复运行严格幂等
    assert evaluate_symbol_consolidation("600001.SH", rows, cal, board="main", trade_date=cal[8]) == r8


def test_sort_consolidation_items_order():
    """验证排序：突破在前（量比降序/代码升序），观察在后（grade/held_ma5/range_pct/vol_vs_anchor/symbol），未知值靠后。"""
    items = [
        {"symbol": "300009.SZ", "state": "watch", "grade": None, "held_ma5": None, "range_pct": 0.02, "volume_vs_anchor": 0.50},
        {"symbol": "300005.SZ", "state": "watch", "grade": "normal", "held_ma5": True, "range_pct": 0.03, "volume_vs_anchor": 0.60},
        {"symbol": "300004.SZ", "state": "watch", "grade": "strong", "held_ma5": False, "range_pct": 0.01, "volume_vs_anchor": 0.40},
        {"symbol": "300003.SZ", "state": "watch", "grade": "strong", "held_ma5": True, "range_pct": 0.04, "volume_vs_anchor": 0.50},
        {"symbol": "300002.SZ", "state": "watch", "grade": "strong", "held_ma5": True, "range_pct": 0.03, "volume_vs_anchor": 0.70},
        {"symbol": "300001.SZ", "state": "watch", "grade": "strong", "held_ma5": True, "range_pct": 0.03, "volume_vs_anchor": 0.55},
        {"symbol": "300000.SZ", "state": "watch", "grade": "strong", "held_ma5": True, "range_pct": 0.03, "volume_vs_anchor": 0.55},
        {"symbol": "300008.SZ", "state": "watch", "grade": "strong", "held_ma5": None, "range_pct": 0.01, "volume_vs_anchor": 0.30},
        {"symbol": "600002.SH", "state": "breakout", "grade": None, "breakout_volume_ratio": 1.35},
        {"symbol": "600001.SH", "state": "breakout", "grade": None, "breakout_volume_ratio": 1.80},
        {"symbol": "600003.SH", "state": "breakout", "grade": None, "breakout_volume_ratio": 1.35},
        {"symbol": "600004.SH", "state": "breakout", "grade": None, "breakout_volume_ratio": None},
    ]
    ordered = [it["symbol"] for it in sort_consolidation_items(items)]
    assert ordered == [
        "600001.SH",
        "600002.SH",
        "600003.SH",
        "600004.SH",
        "300000.SZ",
        "300001.SZ",
        "300002.SZ",
        "300003.SZ",
        "300004.SZ",
        "300008.SZ",
        "300005.SZ",
        "300009.SZ",
    ]


def test_select_and_finalize_consolidation_watch_batch():
    """验证批量入口基础池过滤、缺数计数、五池重合统计与财务硬排雷过滤。"""
    cal = _calendar("2026-12-01", 6)

    def make_series(sym: str, *, amount: float = 5e8, drop_day: str | None = None, close_a: float = 11.0):
        seq = [
            _bar(cal[0], open_=9.9, close=10.0, volume=1000.0, amount=amount, ma5=9.9, bull_bear_line=9.8, symbol=sym),
            _bar(cal[1], open_=10.1, close=close_a, volume=2000.0, amount=amount, ma5=10.3, bull_bear_line=10.1, symbol=sym),
            _bar(cal[2], open_=close_a, close=close_a + 0.1, volume=1600.0, amount=amount, ma5=10.5, bull_bear_line=10.2, symbol=sym),
            _bar(cal[3], open_=close_a, close=close_a, volume=1500.0, amount=amount, ma5=10.6, bull_bear_line=10.3, symbol=sym),
            _bar(cal[4], open_=close_a, close=close_a + 0.05, volume=1200.0, amount=amount, ma5=10.7, bull_bear_line=10.4, symbol=sym),
        ]
        return [r for r in seq if r["date"] != drop_day]

    all_rows = [
        *make_series("300508.SZ"),                  # 正常命中（后续关联到五池 W）
        *make_series("600519.SH", close_a=10.8),    # 正常命中（独立展示）
        *make_series("300600.SZ"),                  # 正常命中但财务硬风险 excluded -> 应被过滤
        *make_series("300700.SZ", drop_day=cal[3]), # 窗口缺行 -> 计入 skipped_missing_count
        *make_series("688001.SH"),                  # 非基础池（in_scope=False）-> 过滤
        *make_series("300800.SZ"),                  # qualification_pause=True -> 过滤
    ]
    prices = pl.DataFrame(all_rows)
    metadata = pl.DataFrame([
        _meta("300508.SZ", name="维宏股份", board="chinext"),
        _meta("600519.SH", name="主板样例", board="main"),
        _meta("300600.SZ", name="风险样例", board="chinext"),
        _meta("300700.SZ", name="缺数样例", board="chinext"),
        _meta("688001.SH", name="科创样例", board="star", in_scope=False),
        _meta("300800.SZ", name="暂停样例", board="chinext", qualification_pause=True),
    ])

    raw_watch = select_consolidation_watch(prices, metadata, cal[:5], trade_date=cal[4])
    assert raw_watch["rule_version"] == RULE_VERSION
    assert raw_watch["summary"] == {
        "total_count": 3,
        "watch_count": 3,
        "breakout_count": 0,
        "new_count": 3,
        "overlap_count": 0,
        "standalone_count": 3,
        "skipped_missing_count": 1,
        "unverified_anchor_missing_count": 0,
    }
    assert {it["symbol"] for it in raw_watch["items"]} == {"300508.SZ", "600519.SH", "300600.SZ"}

    final_watch = finalize_consolidation_watch(
        raw_watch,
        selected_pool_map={"300508.SZ": "W"},
        primary_branch_map={"300508.SZ": {"id": "sec1", "name": "工业软件", "rank": 1}},
        financial_risks={
            "300508.SZ": {"status": "passed", "excluded": False, "reason": None, "risk_note": None},
            "600519.SH": {"status": "unverified", "excluded": False, "reason": None, "risk_note": "财务待核验"},
            "300600.SZ": {"status": "excluded", "excluded": True, "reason": "资不抵债", "risk_note": "资不抵债"},
        },
        extra_risks={"600519.SH": ["禁止开仓"]},
    )
    assert final_watch["summary"] == {
        "total_count": 2,
        "watch_count": 2,
        "breakout_count": 0,
        "new_count": 2,
        "overlap_count": 1,
        "standalone_count": 1,
        "skipped_missing_count": 1,
        "unverified_anchor_missing_count": 0,
    }
    by_sym = {it["symbol"]: it for it in final_watch["items"]}
    assert set(by_sym) == {"300508.SZ", "600519.SH"}
    assert by_sym["300508.SZ"]["selected_pool"] == "W"
    assert by_sym["300508.SZ"]["primary_branch"]["name"] == "工业软件"
    assert by_sym["600519.SH"]["selected_pool"] is None
    assert by_sym["600519.SH"]["risks"] == ["财务待核验", "禁止开仓"]

    # 同时验证复用预分组 groups 参数结果严格一致
    groups = prices.partition_by("symbol", as_dict=True)
    via_groups = select_consolidation_watch(
        prices,
        metadata,
        cal[:5],
        trade_date=cal[4],
        groups=groups,
        selected_pool_map={"300508.SZ": "W"},
        primary_branch_map={"300508.SZ": {"id": "sec1", "name": "工业软件", "rank": 1}},
        financial_risks={
            "300508.SZ": {"status": "passed", "excluded": False, "reason": None, "risk_note": None},
            "600519.SH": {"status": "unverified", "excluded": False, "reason": None, "risk_note": "财务待核验"},
            "300600.SZ": {"status": "excluded", "excluded": True, "reason": "资不抵债", "risk_note": "资不抵债"},
        },
        extra_risks={"600519.SH": ["禁止开仓"]},
    )
    assert via_groups == final_watch


def test_winning_candidate_tiebreak_and_liquidity_point_in_time_and_date_dtype():
    """验证多启动日裁决优先级、流动性推进日点时窗口（无未来额回填）及 pl.Date 列兼容。"""
    from app.services.evening_report_consolidation import _select_winning_candidate

    # 1) 同股多启动日裁决：breakout 优先于更近的 watch；同状态取 anchor_date 最近
    old_bo = {"symbol": "300508.SZ", "anchor_date": "2026-12-10", "state": "breakout"}
    new_bo = {"symbol": "300508.SZ", "anchor_date": "2026-12-12", "state": "breakout"}
    old_w = {"symbol": "300508.SZ", "anchor_date": "2026-12-11", "state": "watch"}
    new_w = {"symbol": "300508.SZ", "anchor_date": "2026-12-14", "state": "watch"}
    assert _select_winning_candidate([old_bo, new_w]) == old_bo
    assert _select_winning_candidate([old_bo, new_bo, new_w]) == new_bo
    assert _select_winning_candidate([old_w, new_w]) == new_w

    # 2) 流动性：F 日当日额不足 3 亿但近 5 日最大额达标 -> 通过；F+1 的大额绝不能回填 F
    cal = _calendar("2026-12-07", 7)
    # cal[1] 启动额仅 2 亿，cal[2..4] 均 2 亿（cal[4] k=3 时近 5 日最大 2 亿 < 3 亿，不达标）；
    # cal[5] (k=4) 成交额 3.2 亿（仍缩量 <= 80%），此时 F 必须记为 cal[5]，绝不能回填 cal[4]！
    rows_pit = {
        cal[0]: _bar(cal[0], open_=9.9, close=10.0, volume=1000.0, amount=2e8, ma5=9.9, bull_bear_line=9.8, symbol="600519.SH"),
        cal[1]: _bar(cal[1], open_=10.1, close=10.8, volume=2000.0, amount=2e8, ma5=10.2, bull_bear_line=10.0, symbol="600519.SH"),
        cal[2]: _bar(cal[2], open_=10.8, close=10.8, volume=1600.0, amount=2e8, ma5=10.4, bull_bear_line=10.1, symbol="600519.SH"),
        cal[3]: _bar(cal[3], open_=10.8, close=10.8, volume=1500.0, amount=2e8, ma5=10.6, bull_bear_line=10.2, symbol="600519.SH"),
        cal[4]: _bar(cal[4], open_=10.8, close=10.8, volume=1200.0, amount=2e8, ma5=10.7, bull_bear_line=10.3, symbol="600519.SH"),
        cal[5]: _bar(cal[5], open_=10.8, close=10.8, volume=1500.0, amount=3.2e8, ma5=10.8, bull_bear_line=10.4, symbol="600519.SH"),
    }
    assert evaluate_symbol_consolidation("600519.SH", rows_pit, cal, board="main", trade_date=cal[4])["item"] is None
    r5 = evaluate_symbol_consolidation("600519.SH", rows_pit, cal, board="main", trade_date=cal[5])
    assert r5["item"] is not None
    assert r5["item"]["first_signal_date"] == cal[5]
    assert r5["item"]["is_new"] is True

    # 当日额 2 亿但启动日额 3.5 亿 -> 近 5 日最大额 3.5 亿 >= 3 亿，在 cal[4] 即达标
    rows_max5 = {**rows_pit, cal[1]: {**rows_pit[cal[1]], "amount": 3.5e8}}
    r4_max5 = evaluate_symbol_consolidation("600519.SH", rows_max5, cal, board="main", trade_date=cal[4])
    assert r4_max5["item"] is not None
    assert r4_max5["item"]["first_signal_date"] == cal[4]

    # 3) prices.date 为 pl.Date 类型时 select_consolidation_watch 正常兼容
    df_date = pl.DataFrame(list(rows_max5.values())).with_columns(pl.col("date").str.to_date())
    watch = select_consolidation_watch(df_date, [_meta("600519.SH", name="主板样例", board="main")], cal[:5], trade_date=cal[4])
    assert watch["summary"]["total_count"] == 1
    assert watch["items"][0]["symbol"] == "600519.SH"


def test_missing_skip_classification_prior_halt_vs_missing_vs_post_anchor():
    """P3-02 回归：区分启动前无关停牌、启动前非停牌缺行与启动后窗口缺数，互不误计。"""
    cal = _calendar("2026-12-01", 10)  # D = cal[9]，候选启动日 A ∈ [cal[1], cal[6]]

    def build_series(sym: str, *, break_after: bool = False):
        seq = [
            _bar(cal[i], open_=9.9, close=10.0, volume=1000.0, amount=5e8, ma5=9.9, bull_bear_line=9.8, symbol=sym)
            for i in range(6)
        ]
        # 真实启动阳线在 cal[6]（k=3）
        seq.append(_bar(cal[6], open_=10.1, close=11.1, volume=2000.0, amount=6e8, ma5=10.2, bull_bear_line=10.0, symbol=sym))
        seq.append(_bar(cal[7], open_=11.1, close=11.2, volume=1600.0, amount=5e8, ma5=10.5, bull_bear_line=10.2, symbol=sym))
        seq.append(_bar(cal[8], open_=11.2, close=10.0 if break_after else 11.1, volume=1400.0, amount=5e8, ma5=10.7, bull_bear_line=10.4, symbol=sym))
        seq.append(_bar(cal[9], open_=11.1, close=11.15, volume=1200.0, amount=5e8, ma5=10.8, bull_bear_line=10.5, symbol=sym))
        return seq

    # 1) 真实启动日前（cal[3]）存在无关确认停牌日：两项缺数统计均为 0，选股结果不变；离线诊断仍保留 anchor_halted
    meta_a = [_meta("300508.SZ", name="正常命中", board="chinext"), _meta("300509.SZ", name="破位淘汰", board="chinext")]
    df_halt = pl.DataFrame([*build_series("300508.SZ"), *build_series("300509.SZ", break_after=True)])
    halts_prior = {"300508.SZ": {cal[3]}, "300509.SZ": {cal[3]}}
    w_halt = select_consolidation_watch(df_halt, meta_a, cal, halts=halts_prior, trade_date=cal[9])
    assert [it["symbol"] for it in w_halt["items"]] == ["300508.SZ"]
    assert w_halt["summary"]["skipped_missing_count"] == 0
    assert w_halt["summary"]["unverified_anchor_missing_count"] == 0

    single_halt = evaluate_symbol_consolidation(
        "300508.SZ",
        {r["date"]: r for r in build_series("300508.SZ")},
        cal,
        halted_days={cal[3]},
        board="chinext",
        trade_date=cal[9],
    )
    assert {o["anchor_date"]: o["reason"] for o in single_halt["skipped_reasons"]}[cal[3]] == "anchor_halted"
    assert single_halt["has_affected_missing_skip"] is False
    assert single_halt["has_unverified_anchor_missing"] is False

    # 2) 真实启动日前（cal[3]）存在无关非停牌缺正式行情日：skipped_missing_count == 0，unverified_anchor_missing_count == 1
    rows_prior_miss = [r for r in build_series("300508.SZ") if r["date"] != cal[3]]
    w_unverified = select_consolidation_watch(
        pl.DataFrame(rows_prior_miss), [_meta("300508.SZ", name="前缺行", board="chinext")], cal, trade_date=cal[9],
    )
    assert [it["symbol"] for it in w_unverified["items"]] == ["300508.SZ"]
    assert w_unverified["summary"]["skipped_missing_count"] == 0
    assert w_unverified["summary"]["unverified_anchor_missing_count"] == 1
    # finalize_consolidation_watch 透传 unverified_anchor_missing_count
    final_unverified = finalize_consolidation_watch(w_unverified, selected_pool_map={"300508.SZ": "W"})
    assert final_unverified["summary"]["unverified_anchor_missing_count"] == 1
    assert final_unverified["summary"]["skipped_missing_count"] == 0
    assert final_unverified["summary"]["overlap_count"] == 1

    # 3) 真实启动阳线确认后，在 [A+1..D]（cal[8]）出现停牌或缺数：skipped_missing_count == 1，unverified == 0
    w_post_halt = select_consolidation_watch(
        pl.DataFrame(build_series("300508.SZ")),
        [_meta("300508.SZ", name="窗内停牌", board="chinext")],
        cal,
        halts={"300508.SZ": {cal[8]}},
        trade_date=cal[9],
    )
    assert w_post_halt["items"] == []
    assert w_post_halt["summary"]["skipped_missing_count"] == 1
    assert w_post_halt["summary"]["unverified_anchor_missing_count"] == 0

    rows_post_miss = [r for r in build_series("300508.SZ") if r["date"] != cal[8]]
    w_post_miss = select_consolidation_watch(
        pl.DataFrame(rows_post_miss), [_meta("300508.SZ", name="窗内缺行", board="chinext")], cal, trade_date=cal[9],
    )
    assert w_post_miss["items"] == []
    assert w_post_miss["summary"]["skipped_missing_count"] == 1
    assert w_post_miss["summary"]["unverified_anchor_missing_count"] == 0


def test_finalize_five_pool_overlap_mapping_and_anchor_prev_missing():
    """显式验证 finalize_consolidation_watch 对 A/B/C/W/S 五池映射与 overlap_count，以及 A-1 缺行归类。"""
    # 1) 纯函数层五池（A/B/C/W/S）映射与独立项统计
    raw_items = [
        {"symbol": f"30000{i}.SZ", "state": "watch", "grade": "strong", "held_ma5": True,
         "range_pct": 0.03, "volume_vs_anchor": 0.60, "is_new": True, "selected_pool": None, "risks": []}
        for i in range(1, 7)
    ]
    raw_watch = {
        "rule_version": RULE_VERSION,
        "summary": {
            "total_count": 6, "watch_count": 6, "breakout_count": 0, "new_count": 6,
            "overlap_count": 0, "standalone_count": 6, "skipped_missing_count": 2,
            "unverified_anchor_missing_count": 3,
        },
        "items": raw_items,
    }
    pool_map = {
        "300001.SZ": "A",
        "300002.SZ": "B",
        "300003.SZ": "C",
        "300004.SZ": "W",
        "300005.SZ": "S",
    }
    finalized = finalize_consolidation_watch(raw_watch, selected_pool_map=pool_map)
    by_sym = {it["symbol"]: it for it in finalized["items"]}
    for sym, pool_id in pool_map.items():
        assert by_sym[sym]["selected_pool"] == pool_id
    assert by_sym["300006.SZ"]["selected_pool"] is None
    assert finalized["summary"] == {
        "total_count": 6,
        "watch_count": 6,
        "breakout_count": 0,
        "new_count": 6,
        "overlap_count": 5,
        "standalone_count": 1,
        "skipped_missing_count": 2,
        "unverified_anchor_missing_count": 3,
    }
    # 确认原 watch 未被原地变异
    assert all(it["selected_pool"] is None for it in raw_items)

    # 2) A 有效大阳线（change_pct >= threshold）但 A-1 缺行 -> 计入 skipped_missing_count == 1
    cal = _calendar("2026-12-01", 5)
    rows_missing_prev = [
        {**_bar(cal[1], open_=10.1, close=11.1, volume=2000.0, amount=6e8, ma5=10.3, bull_bear_line=10.1, symbol="300508.SZ"), "change_pct": 0.11},
        {**_bar(cal[2], open_=11.1, close=11.2, volume=1600.0, amount=5e8, ma5=10.5, bull_bear_line=10.2, symbol="300508.SZ"), "change_pct": 0.009},
        {**_bar(cal[3], open_=11.2, close=11.1, volume=1400.0, amount=5e8, ma5=10.6, bull_bear_line=10.3, symbol="300508.SZ"), "change_pct": -0.009},
        {**_bar(cal[4], open_=11.1, close=11.15, volume=1200.0, amount=5e8, ma5=10.7, bull_bear_line=10.4, symbol="300508.SZ"), "change_pct": 0.0045},
    ]
    w_prev_miss = select_consolidation_watch(
        pl.DataFrame(rows_missing_prev), [_meta("300508.SZ", name="缺前收样例", board="chinext")], cal, trade_date=cal[4],
    )
    assert w_prev_miss["items"] == []
    assert w_prev_miss["summary"]["skipped_missing_count"] == 1
    assert w_prev_miss["summary"]["unverified_anchor_missing_count"] == 0


def test_unverified_anchor_missing_count_includes_non_candidate_symbols_and_matches_single():
    """P3-06 回归：全量基础池向量化统计未确认启动日缺数，与单股评估严格等价且不漏计非候选股。"""
    cal = _calendar("2026-12-01", 10)  # D = cal[9]，anchor_days = cal[1..6]

    def flat_series(sym: str, *, drop_days: set[str] | None = None):
        return [
            _bar(cal[i], open_=10.0, close=10.05, volume=1000.0, amount=4e8, ma5=10.0, bull_bear_line=9.9, symbol=sym)
            for i in range(10)
            if cal[i] not in (drop_days or set())
        ]

    # 1) 无任何启动阳线（candidate_symbols 为空）但 000698.SZ 在 cal[4] 缺行 -> unverified == 1
    meta_only_flat = [_meta("000698.SZ", name="平盘缺行", board="main")]
    df_only_flat = pl.DataFrame(flat_series("000698.SZ", drop_days={cal[4]}))
    w_empty_cand = select_consolidation_watch(df_only_flat, meta_only_flat, cal, trade_date=cal[9])
    assert w_empty_cand["items"] == []
    assert w_empty_cand["summary"]["skipped_missing_count"] == 0
    assert w_empty_cand["summary"]["unverified_anchor_missing_count"] == 1

    # 2) 同场景若 cal[4] 有确认停牌标记 -> unverified == 0
    w_halted = select_consolidation_watch(
        df_only_flat, meta_only_flat, cal, halts={"000698.SZ": {cal[4]}}, trade_date=cal[9],
    )
    assert w_halted["summary"]["unverified_anchor_missing_count"] == 0

    # 3) 同一股票多个缺失候选日（缺行 + formal=False + volume=0）按 symbol 去重只计 1
    multi_bad = flat_series("000698.SZ", drop_days={cal[2]})
    for r in multi_bad:
        if r["date"] == cal[4]:
            r["formal"] = False
        elif r["date"] == cal[5]:
            r["volume"] = 0.0
    w_multi = select_consolidation_watch(pl.DataFrame(multi_bad), meta_only_flat, cal, trade_date=cal[9])
    assert w_multi["summary"]["unverified_anchor_missing_count"] == 1

    # 4) 空 prices 表（非全停牌）仍准确计数
    empty_prices = pl.DataFrame(schema=df_only_flat.schema)
    w_empty_df = select_consolidation_watch(empty_prices, meta_only_flat, cal, trade_date=cal[9])
    assert w_empty_df["summary"]["unverified_anchor_missing_count"] == 1

    # 5) 混合场景：批量统计与逐股 evaluate_symbol_consolidation 完全一致（含重复行 keep="last"、非基础池排除）
    dup_bad = flat_series("000699.SZ")
    dup_bad.append({**dup_bad[3], "formal": False})  # cal[3] 最新一条非正式 -> 应计 1
    hit_series = [
        *[_bar(cal[i], open_=9.9, close=10.0, volume=1000.0, amount=5e8, ma5=9.9, bull_bear_line=9.8, symbol="300508.SZ") for i in range(6)],
        _bar(cal[6], open_=10.1, close=11.1, volume=2000.0, amount=6e8, ma5=10.2, bull_bear_line=10.0, symbol="300508.SZ"),
        _bar(cal[7], open_=11.1, close=11.2, volume=1600.0, amount=5e8, ma5=10.5, bull_bear_line=10.2, symbol="300508.SZ"),
        _bar(cal[8], open_=11.2, close=11.1, volume=1400.0, amount=5e8, ma5=10.7, bull_bear_line=10.4, symbol="300508.SZ"),
        _bar(cal[9], open_=11.1, close=11.15, volume=1200.0, amount=5e8, ma5=10.8, bull_bear_line=10.5, symbol="300508.SZ"),
    ]
    mixed_rows = [
        *hit_series,                                          # 命中股，全完整 -> 0
        *flat_series("000698.SZ", drop_days={cal[4]}),        # 无启动阳线缺行 -> 1
        *dup_bad,                                             # 重复行最新无效 -> 1
        *flat_series("000700.SZ", drop_days={cal[3]}),        # 确认停牌 -> 0
        *flat_series("688001.SH", drop_days={cal[4]}),        # 非基础池 -> 不计
    ]
    mixed_meta = [
        _meta("300508.SZ", name="命中股", board="chinext"),
        _meta("000698.SZ", name="缺行股", board="main"),
        _meta("000699.SZ", name="重复无效股", board="main"),
        _meta("000700.SZ", name="停牌股", board="main"),
        _meta("688001.SH", name="科创排除", board="star", in_scope=False),
    ]
    mixed_halts = {"000700.SZ": {cal[3]}}
    mixed_df = pl.DataFrame(mixed_rows)
    w_mixed = select_consolidation_watch(mixed_df, mixed_meta, cal, halts=mixed_halts, trade_date=cal[9])
    assert [it["symbol"] for it in w_mixed["items"]] == ["300508.SZ"]
    assert w_mixed["summary"]["skipped_missing_count"] == 0
    assert w_mixed["summary"]["unverified_anchor_missing_count"] == 2

    # 逐股核对口径 100% 一致
    single_count = 0
    for m in mixed_meta:
        if m["in_scope"] is not True:
            continue
        sym = m["symbol"]
        rows_map = {r["date"]: r for r in mixed_rows if r["symbol"] == sym}
        res = evaluate_symbol_consolidation(
            sym, rows_map, cal, halted_days=mixed_halts.get(sym), board=m["board"], trade_date=cal[9],
        )
        single_count += int(res["has_unverified_anchor_missing"])
    assert w_mixed["summary"]["unverified_anchor_missing_count"] == single_count
