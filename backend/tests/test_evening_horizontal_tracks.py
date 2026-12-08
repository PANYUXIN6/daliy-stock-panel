"""Slice 3 验收测试：创业板首板洗盘轨（W）与无主线期趋势慢爬轨（S · T0/T1/T2）及下游集成。"""
from __future__ import annotations

import math
from datetime import date, timedelta

import polars as pl
import pytest

from app.services.evening_report_archive import split_report
from app.services.evening_report_engine import EveningInputs, build_report
from app.services.evening_report_monitor import desired_rules


def _build_fixture(market: dict):
    days = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(70)]
    prices, meta, memberships = [], [], []

    # 1) 4 只创业板 300 首板洗盘候选（300100~300103，缩量程度不同，验证最多保留 3 只 + 确定性排序）
    for k in range(4):
        sym = f"30010{k}.SZ"
        meta.append({"symbol": sym, "name": f"洗盘股{k}", "board": "chinext", "in_scope": True,
                     "trading_normal": True, "regime": "20%", "qualification_pause": False})
        memberships.append({"symbol": sym, "source": "concept", "sector_id": "non_main", "sector_name": "边缘概念"})
        for i, d in enumerate(days):
            if i < 68:
                c, o, h, lo, vol, amt = 10.0, 10.0, 14.0 if i == 10 else 10.2, 9.8, 1_000_000.0, 2e8
                lu, consec = False, 0
            elif i == 68:
                # D-1 首板涨停，非一字，放量 2.5 倍、成交额 5 亿
                c, o, h, lo, vol, amt = 12.0, 10.5, 12.0, 10.4, 2_500_000.0, 5e8
                lu, consec = True, 1
            else:
                # D 日缩量回踩守 MA5（k 越大缩量越明显：vol_ratio = 0.75, 0.65, 0.55, 0.45）
                c, o, h, lo = 11.7, 11.6, 11.9, 11.45
                vol = 2_500_000.0 * (0.75 - 0.10 * k)
                amt = 3.5e8
                lu, consec = False, 0
            ma5 = 11.5 if i == 69 else c
            prices.append({
                "symbol": sym, "date": d, "close": c, "open": o, "high": h, "low": lo,
                "raw_close": c, "raw_open": o, "raw_high": h, "raw_low": lo,
                "ma5": ma5, "ma10": 11.0, "ma20": 10.5, "bull_bear_line": 11.0,
                "atr_14": 0.3, "high_60d": 14.0, "amount": amt, "volume": vol, "formal": True,
                "signal_limit_up": lu, "signal_limit_down": False, "consecutive_limit_ups": consec,
            })

    # 2) 3 只趋势慢爬候选：600200(T0 贴MA10缩量), 600201(T1 行进观察), 600202(T2 上沿超6%预警)
    slow_specs = [
        ("600200.SH", "慢爬T0", 0.010, 0.01, 0.7),   # 距 MA10 +1%, 缩量 0.7 -> T0
        ("600201.SH", "慢爬T1", 0.011, 0.04, 1.1),   # 距 MA10 +4%, 略放量 -> T1
        ("600202.SH", "慢爬T2", 0.012, 0.08, 1.0),   # 距 MA10 +8% > 6% -> T2
    ]
    for sym, name, slope, dist10, vratio in slow_specs:
        meta.append({"symbol": sym, "name": name, "board": "main", "in_scope": True,
                     "trading_normal": True, "regime": "10%", "qualification_pause": False})
        memberships.append({"symbol": sym, "source": "concept", "sector_id": "slow_theme", "sector_name": "稳健趋势"})
        for i, d in enumerate(days):
            t = max(0, i - 50)
            c = 10.0 * math.exp(slope * t)
            ma10 = c / (1.0 + dist10) if i == 69 else c * 0.98
            ma20 = c * 0.94 if i >= 59 else c * 0.90
            vol = 1_000_000.0 * (vratio if i == 69 else 1.0)
            prices.append({
                "symbol": sym, "date": d, "close": c, "open": c * 0.995, "high": c * 1.005, "low": c * 0.99,
                "raw_close": c, "raw_open": c * 0.995, "raw_high": c * 1.005, "raw_low": c * 0.99,
                "ma5": c * 0.99, "ma10": ma10, "ma20": ma20, "bull_bear_line": ma10,
                "atr_14": c * 0.01, "high_60d": c * 1.01, "amount": 4e8, "volume": vol, "formal": True,
                "signal_limit_up": False, "signal_limit_down": False, "consecutive_limit_ups": 0,
            })

    return EveningInputs(
        trade_date=days[-1],
        next_trade_date="2026-08-10",
        calendar=days,
        prices=pl.DataFrame(prices),
        metadata=pl.DataFrame(meta),
        memberships=pl.DataFrame(memberships),
        market=market,
    )


def test_active_rotation_selects_gem_washout_and_slow_climb_and_wires_downstream():
    inputs = _build_fixture({"phase": "rally", "state": "strong"})
    report = build_report(inputs)
    w_rows = [r for r in report["records"] if r["observation"]["pool"]["id"] == "W"]
    s_rows = [r for r in report["records"] if r["observation"]["pool"]["id"] == "S"]
    # 创业板洗盘最多 3 只，按缩量程度升序取 300103, 300102, 300101
    assert [r["symbol"] for r in w_rows] == ["300103.SZ", "300102.SZ", "300101.SZ"]
    assert w_rows[0]["observation"]["track"] == "gem_washout"
    assert w_rows[0]["observation"]["next_day_plan"]["support_price"] == pytest.approx(11.5)
    assert w_rows[0]["observation"]["next_day_plan"]["stop_price"] == pytest.approx(11.5 * 0.93)

    # 趋势慢爬同时选出 T0/T1/T2，但只有 T0 生成次日预案
    s_by_sym = {r["symbol"]: r for r in s_rows}
    assert set(s_by_sym) == {"600200.SH", "600201.SH", "600202.SH"}
    assert s_by_sym["600200.SH"]["observation"]["slow_climb"]["grade"] == "T0"
    assert s_by_sym["600200.SH"]["observation"].get("next_day_plan") is not None
    assert s_by_sym["600201.SH"]["observation"]["slow_climb"]["grade"] == "T1"
    assert s_by_sym["600201.SH"]["observation"].get("next_day_plan") is None
    assert s_by_sym["600202.SH"]["observation"]["slow_climb"]["grade"] == "T2"
    assert s_by_sym["600202.SH"]["observation"].get("next_day_plan") is None

    # 归档拆分与托管监控零故障复用
    permanent, audit, _ = split_report({**report, "version": "a" * 32, "date": report["trade_date"]})
    assert len(permanent["records"]) == 6
    assert len(audit["records"]) >= 6
    rules = {r["id"]: r for r in desired_rules(report)}
    assert "evening_dip_300103_sz" in rules
    assert "evening_stop_300103_sz" in rules
    assert "evening_dip_600200_sh" in rules
    assert "evening_dip_600201_sh" not in rules
    assert "evening_dip_600202_sh" not in rules


def test_mindset_gate_controls_horizontal_tracks_across_tiers():
    # trend_divergence：关闭 gem_washout，开放 slow_climb (T0/T1/T2)
    td = build_report(_build_fixture({"phase": "ebb", "state": "strong", "limit_down": 5}))
    assert td["mindset_decision"]["tier"] == "trend_divergence"
    assert td["statistics"]["pool_counts"]["W"] == 0
    assert td["statistics"]["pool_counts"]["S"] == 3

    # defensive_converge + expanding：关闭 gem_washout，slow_climb 仅放行 T0
    dc = build_report(_build_fixture({"phase": "climax", "state": "range", "loss_effect_trend": "expanding"}))
    assert dc["mindset_decision"]["tier"] == "defensive_converge"
    assert dc["statistics"]["pool_counts"]["W"] == 0
    assert [r["symbol"] for r in dc["records"] if r["observation"]["pool"]["id"] == "S"] == ["600200.SH"]

    # no_open (ice)：全部关闭
    ice = build_report(_build_fixture({"phase": "ice", "state": "weak"}))
    assert ice["statistics"]["pool_counts"]["W"] == 0
    assert ice["statistics"]["pool_counts"]["S"] == 0


def test_gem_washout_segmented_volume_caps_and_a_pool_tight_stop():
    from app.services.evening_report_tracks import next_day_plan

    # 1) 验证 W 轨三档 d1_ratio 分段量能门槛：
    #    - 缩量快速封板 d1_ratio=1.8 (<2.2)：允许 vol_ratio=1.45 且 cpos>=0.50 通过；cpos=0.46 被拒
    #    - 正常放量首板 d1_ratio=2.8 (2.2~3.5)：vol_ratio=1.10 通过，1.20 被拒
    #    - 爆量首板 d1_ratio=4.2 (>3.5)：vol_ratio=0.88 通过，0.95 被拒
    inputs = _build_fixture({"phase": "rally", "state": "strong"})
    day, prev_day = inputs.calendar[-1], inputs.calendar[-2]
    df = inputs.prices
    # 调整 300100(d1_ratio=1.8, vol_ratio=1.45, cpos=0.56 -> 过), 300101(d1_ratio=1.8, vol_ratio=1.45, cpos=0.45 -> 拒)
    # 300102(d1_ratio=2.8, vol_ratio=1.10 -> 过), 300103(d1_ratio=4.2, vol_ratio=0.95 -> 拒)
    edits = {
        "300100.SZ": (3.6e8, 1.45, 11.7, 11.45, 11.9),   # cpos=(11.7-11.45)/0.45=0.556 >= 0.50 -> pass
        "300101.SZ": (3.6e8, 1.45, 11.65, 11.45, 11.9),  # cpos=(11.65-11.45)/0.45=0.444 < 0.50 -> fail
        "300102.SZ": (5.6e8, 1.10, 11.7, 11.45, 11.9),   # d1_ratio=2.8, vol=1.10 <= 1.15 -> pass
        "300103.SZ": (8.4e8, 0.95, 11.7, 11.45, 11.9),   # d1_ratio=4.2, vol=0.95 > 0.90 -> fail
    }
    rows = []
    for r in df.to_dicts():
        sym = r["symbol"]
        if sym in edits:
            d1_amt, vr, c, lo, hi = edits[sym]
            if r["date"] == prev_day:
                r["amount"] = d1_amt
            elif r["date"] == day:
                r["volume"] = 2_500_000.0 * vr
                r["close"] = r["raw_close"] = c
                r["low"] = r["raw_low"] = lo
                r["high"] = r["raw_high"] = hi
        rows.append(r)
    inputs.prices = pl.DataFrame(rows)
    report = build_report(inputs)
    w_syms = [r["symbol"] for r in report["records"] if r["observation"]["pool"]["id"] == "W"]
    assert set(w_syms) == {"300100.SZ", "300102.SZ"}
    w_by_sym = {r["symbol"]: r["observation"]["gem_washout"] for r in report["records"] if r["observation"]["pool"]["id"] == "W"}
    assert w_by_sym["300100.SZ"]["vol_ratio_cap"] == 1.60
    assert w_by_sym["300102.SZ"]["vol_ratio_cap"] == 1.15

    # 2) 验证 A 池收紧止损：实体中位、颈线*0.985、promotion 不把涨停价作颈线、主板4%/创业板4.5%兜底
    promo_main = {
        "symbol": "600001.SH",
        "observation": {
            "board": "main", "pool": {"id": "A"}, "attack": {"position": "promotion"},
            "values": {"close": 11.0, "raw_close": 11.0, "raw_open": 10.2, "raw_low": 10.0,
                       "limit_up_price": 11.0, "bull_bear_line": 9.8},
        },
    }
    p_plan = next_day_plan(promo_main)
    assert p_plan["stop_basis"] == "突破阳线实体中位"
    assert p_plan["stop_price"] == pytest.approx(10.6)

    floor_gem = {
        "symbol": "300001.SZ",
        "observation": {
            "board": "chinext", "pool": {"id": "A"}, "attack": {"position": "promotion"},
            "values": {"close": 12.0, "raw_close": 12.0, "raw_open": 10.0, "raw_low": 10.0,
                       "limit_up_price": 12.0, "bull_bear_line": 10.5},
        },
    }
    g_plan = next_day_plan(floor_gem)
    assert g_plan["stop_basis"] == "4.5%兜底"
    assert g_plan["stop_price"] == pytest.approx(12.0 * 0.955)
