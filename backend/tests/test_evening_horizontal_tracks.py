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


def _consolidation_rows(
    days: list[str],
    symbol: str,
    *,
    board: str = "main",
    anchor_offset: int = 5,
    anchor_return: float = 0.08,
    breakout_today: bool = False,
    missing_ma5_today: bool = False,
) -> list[dict]:
    """生成从 D-anchor_offset 启动阳线后缩量横盘（可选当日放量突破）的完整日线。"""
    n = len(days)
    a_idx = n - 1 - anchor_offset
    base_price = 10.0
    anchor_close = base_price * (1.0 + anchor_return)
    amt_base = 5.0e8 if board == "chinext" else 3.5e8
    rows = []
    for i, d in enumerate(days):
        if i < a_idx:
            c, o, h, lo, vol, amt = base_price, base_price * 0.995, base_price * 1.01, base_price * 0.99, 1_000_000.0, amt_base
            bbl, ma5 = base_price * 0.97, base_price * 0.99
        elif i == a_idx:
            c, o = anchor_close, base_price * 1.01
            h, lo = anchor_close * 1.01, o * 0.995
            vol, amt = 2_000_000.0, amt_base * 1.5
            bbl, ma5 = anchor_close * 0.94, anchor_close * 0.96
        elif breakout_today and i == n - 1:
            c = anchor_close * 1.07
            o, h, lo = anchor_close * 1.01, c * 1.01, anchor_close * 1.005
            vol, amt = 1_800_000.0, amt_base * 1.6
            bbl, ma5 = anchor_close * 0.96, anchor_close * 0.99
        else:
            step = i - a_idx
            c = anchor_close * (1.01 if step % 2 == 1 else 0.995)
            o, h, lo = c * 0.995, c * 1.01, c * 0.985
            vol, amt = 1_200_000.0, amt_base
            bbl, ma5 = anchor_close * 0.95, anchor_close * 0.98
        if missing_ma5_today and i == n - 1:
            ma5 = None
        rows.append({
            "symbol": symbol, "date": d, "close": c, "open": o, "high": h, "low": lo,
            "raw_close": c, "raw_open": o, "raw_high": h, "raw_low": lo,
            "ma5": ma5, "ma10": bbl, "ma20": base_price * 0.95, "bull_bear_line": bbl,
            "atr_14": 0.2, "high_60d": max(c, anchor_close) * 1.05, "amount": amt, "volume": vol,
            "formal": True, "signal_limit_up": False, "signal_limit_down": False, "consecutive_limit_ups": 0,
        })
    return rows


def test_consolidation_watch_independent_when_five_pools_empty_and_no_open():
    days = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(40)]
    prices = [
        *_consolidation_rows(days, "600888.SH", board="main", anchor_offset=5, anchor_return=0.08),
        *_consolidation_rows(days, "300888.SZ", board="chinext", anchor_offset=6, anchor_return=0.12, breakout_today=True),
    ]
    meta = [
        {"symbol": "600888.SH", "name": "整理主板", "board": "main", "in_scope": True,
         "trading_normal": True, "regime": "10%", "qualification_pause": False},
        {"symbol": "300888.SZ", "name": "突破创业", "board": "chinext", "in_scope": True,
         "trading_normal": True, "regime": "20%", "qualification_pause": False},
    ]
    memberships = [
        {"symbol": "600888.SH", "source": "concept", "sector_id": "minor_1", "sector_name": "边缘概念1"},
        {"symbol": "300888.SZ", "source": "concept", "sector_id": "minor_2", "sector_name": "边缘概念2"},
    ]
    inputs = EveningInputs(
        trade_date=days[-1],
        next_trade_date="2026-07-13",
        calendar=days,
        prices=pl.DataFrame(prices),
        metadata=pl.DataFrame(meta),
        memberships=pl.DataFrame(memberships),
        market={"phase": "ice", "state": "weak"},
    )
    report = build_report(inputs)
    assert report["regime_route"]["no_open"] is True
    assert report["selected"] == []
    assert report["records"] == []
    assert report["statistics"]["selected_count"] == 0
    assert all(count == 0 for count in report["statistics"]["pool_counts"].values())

    watch = report["consolidation_watch"]
    assert watch["rule_version"] == "consolidation-v1"
    assert watch["summary"] == {
        "total_count": 2,
        "watch_count": 1,
        "breakout_count": 1,
        "new_count": 0,
        "overlap_count": 0,
    }
    assert [it["symbol"] for it in watch["items"]] == ["300888.SZ", "600888.SH"]
    breakout, watching = watch["items"]
    assert breakout["state"] == "breakout" and breakout["grade"] is None
    assert breakout["breakout_volume_ratio"] >= 1.20
    assert breakout["selected_pool"] is None and breakout["primary_branch"] is None
    assert watching["state"] == "watch" and watching["grade"] == "strong" and watching["held_ma5"] is True
    assert watching["selected_pool"] is None and watching["primary_branch"] is None
    assert all("next_day_plan" not in it for it in watch["items"])

    rules = desired_rules(report)
    rule_symbols = {s for r in rules for s in r.get("symbols", [])}
    assert "600888.SH" not in rule_symbols and "300888.SZ" not in rule_symbols


def _consistent_bars(
    days: list[str],
    symbol: str,
    overrides: dict[int, dict],
    *,
    base_close: float = 10.0,
    base_vol: float = 1_000_000.0,
    base_amt: float = 4.0e8,
) -> list[dict]:
    """按真实价格序列计算 EMA10 多空线与 MA5，并严格按涨停涨幅标注连板，保证全部字段物理自洽。"""
    rows: list[dict] = []
    closes: list[float] = []
    ema_bbl: float | None = None
    alpha = 2.0 / 11.0
    consec = 0
    for i, d in enumerate(days):
        spec = overrides.get(i, {})
        c = float(spec.get("close", base_close))
        o = float(spec.get("open", c * 0.995))
        h = float(spec.get("high", max(c, o) * 1.005))
        lo = float(spec.get("low", min(c, o) * 0.995))
        vol = float(spec.get("volume", base_vol))
        amt = float(spec.get("amount", base_amt))
        prev_c = closes[-1] if closes else base_close
        is_lu = (c / prev_c - 1.0) >= 0.099
        consec = (consec + 1) if is_lu else 0
        closes.append(c)
        typical = (h + lo + c) / 3.0
        ema_bbl = typical if ema_bbl is None else (alpha * typical + (1.0 - alpha) * ema_bbl)
        ma5 = sum(closes[-5:]) / min(len(closes), 5)
        ma10 = sum(closes[-10:]) / min(len(closes), 10)
        ma20 = sum(closes[-20:]) / min(len(closes), 20)
        rows.append({
            "symbol": symbol, "date": d, "close": c, "open": o, "high": h, "low": lo,
            "raw_close": c, "raw_open": o, "raw_high": h, "raw_low": lo,
            "ma5": ma5, "ma10": ma10, "ma20": ma20, "bull_bear_line": ema_bbl,
            "atr_14": c * 0.02, "high_60d": max(closes[-60:]), "amount": amt, "volume": vol,
            "formal": True, "signal_limit_up": is_lu, "signal_limit_down": False,
            "consecutive_limit_ups": consec,
        })
    return rows


def test_consolidation_watch_overlap_with_mainline_c_pool_and_five_pools_unchanged():
    base_inputs = _build_fixture({"phase": "rally", "state": "strong"})
    baseline = build_report(base_inputs)
    days = base_inputs.calendar

    # 1) 新增一只跨题材 P 池股票，五池 selected / records / statistics 逐项不变（仅 scope_count/eligible_count 因新增证券+1）
    extra_prices = _consolidation_rows(days, "600888.SH", board="main", anchor_offset=5, anchor_return=0.08)
    extra_meta = pl.DataFrame([{
        "symbol": "600888.SH", "name": "跨题材整理", "board": "main", "in_scope": True,
        "trading_normal": True, "regime": "10%", "qualification_pause": False,
    }])
    extra_mem = pl.DataFrame([{
        "symbol": "600888.SH", "source": "concept", "sector_id": "edge_p", "sector_name": "独立题材",
    }])
    with_p = EveningInputs(
        trade_date=base_inputs.trade_date,
        next_trade_date=base_inputs.next_trade_date,
        calendar=days,
        prices=pl.concat([base_inputs.prices, pl.DataFrame(extra_prices, schema=base_inputs.prices.schema)]),
        metadata=pl.concat([base_inputs.metadata, extra_meta]),
        memberships=pl.concat([base_inputs.memberships, extra_mem]),
        market=base_inputs.market,
    )
    report_with_p = build_report(with_p)
    assert report_with_p["selected"] == baseline["selected"]
    assert report_with_p["records"] == baseline["records"]
    for key in ("branch_count", "liquidity_passed", "selected_count", "quota_excluded",
                "niche_counts", "pool_counts", "track_counts", "zero_selection_reasons"):
        assert report_with_p["statistics"][key] == baseline["statistics"][key]
    assert [it["symbol"] for it in report_with_p["consolidation_watch"]["items"]] == ["600888.SH"]
    assert report_with_p["consolidation_watch"]["summary"]["overlap_count"] == 0

    # 2) 物理自洽重合：002173.SZ 在 D-6 真实 +10% 涨停启动、D-5..D-1 缩量横盘 2.28% 守多空线、
    #    D 日真实 +10.04% 放量突破涨停，既以持续主线补涨入主线 C 池，又命中 P 池放量突破；全程零伪造涨停标记
    n = len(days)
    main_prices = [
        *_consistent_bars(days, "002173.SZ", {
            n - 7: {"open": 10.10, "close": 11.00, "high": 11.00, "low": 10.05, "volume": 3_000_000.0, "amount": 6.0e8},
            n - 6: {"open": 11.05, "close": 11.20, "high": 11.30, "low": 10.95, "volume": 1_800_000.0, "amount": 4.5e8},
            n - 5: {"open": 11.15, "close": 10.95, "high": 11.20, "low": 10.85, "volume": 1_500_000.0, "amount": 4.2e8},
            n - 4: {"open": 10.95, "close": 11.10, "high": 11.20, "low": 10.90, "volume": 1_600_000.0, "amount": 4.5e8},
            n - 3: {"open": 11.10, "close": 11.05, "high": 11.18, "low": 10.95, "volume": 1_400_000.0, "amount": 4.0e8},
            n - 2: {"open": 11.02, "close": 11.15, "high": 11.22, "low": 10.98, "volume": 1_500_000.0, "amount": 4.2e8},
            n - 1: {"open": 11.30, "close": 12.27, "high": 12.27, "low": 11.25, "volume": 3_600_000.0, "amount": 8.0e8},
        }),
        *_consistent_bars(days, "002174.SZ", {
            n - 3: {"open": 10.20, "close": 11.00, "high": 11.00, "low": 10.10, "volume": 2_000_000.0, "amount": 5.0e8},
            n - 2: {"open": 11.20, "close": 12.10, "high": 12.10, "low": 11.10, "volume": 2_400_000.0, "amount": 6.0e8},
            n - 1: {"open": 12.30, "close": 13.31, "high": 13.31, "low": 12.20, "volume": 2_800_000.0, "amount": 7.0e8},
        }),
        *_consistent_bars(days, "002175.SZ", {}),
        *_consistent_bars(days, "002176.SZ", {}),
    ]
    main_meta = [
        {"symbol": sym, "name": f"主线股{sym[:6]}", "board": "main", "in_scope": True,
         "trading_normal": True, "regime": "10%", "qualification_pause": False}
        for sym in ("002173.SZ", "002174.SZ", "002175.SZ", "002176.SZ")
    ]
    main_mem = [
        {"symbol": sym, "source": "concept", "sector_id": "main_theme", "sector_name": "核心主线"}
        for sym in ("002173.SZ", "002174.SZ", "002175.SZ", "002176.SZ")
    ]
    main_only = EveningInputs(
        trade_date=days[-1],
        next_trade_date=base_inputs.next_trade_date,
        calendar=days,
        prices=pl.DataFrame(main_prices),
        metadata=pl.DataFrame(main_meta),
        memberships=pl.DataFrame(main_mem),
        market={"phase": "rally", "state": "strong"},
    )
    main_plus_p = EveningInputs(
        trade_date=days[-1],
        next_trade_date=base_inputs.next_trade_date,
        calendar=days,
        prices=pl.concat([main_only.prices, pl.DataFrame(extra_prices, schema=main_only.prices.schema)]),
        metadata=pl.concat([main_only.metadata, extra_meta]),
        memberships=pl.concat([main_only.memberships, extra_mem]),
        market={"phase": "rally", "state": "strong"},
    )
    rep_main = build_report(main_only)
    rep_ov = build_report(main_plus_p)
    assert rep_ov["selected"] == rep_main["selected"]
    assert rep_ov["records"] == rep_main["records"]
    for key in ("branch_count", "liquidity_passed", "selected_count", "quota_excluded",
                "niche_counts", "pool_counts", "track_counts", "zero_selection_reasons"):
        assert rep_ov["statistics"][key] == rep_main["statistics"][key]

    rec_by_sym = {r["symbol"]: r for r in rep_ov["records"] if r["selected"]}
    assert rec_by_sym["002173.SZ"]["observation"]["pool"]["id"] == "C"
    assert rec_by_sym["002173.SZ"]["observation"]["niche"]["id"] == "catch_up"

    watch_by_sym = {it["symbol"]: it for it in rep_ov["consolidation_watch"]["items"]}
    assert set(watch_by_sym) == {"002173.SZ", "600888.SH"}
    assert watch_by_sym["002173.SZ"]["state"] == "breakout"
    assert watch_by_sym["002173.SZ"]["selected_pool"] == "C"
    assert watch_by_sym["002173.SZ"]["primary_branch"]["id"] == "main_theme"
    assert watch_by_sym["600888.SH"]["state"] == "watch"
    assert watch_by_sym["600888.SH"]["selected_pool"] is None
    assert watch_by_sym["600888.SH"]["primary_branch"] is None
    assert rep_ov["consolidation_watch"]["summary"]["total_count"] == 2
    assert rep_ov["consolidation_watch"]["summary"]["overlap_count"] == 1


def test_consolidation_watch_financial_risk_screen_and_missing_ma5_and_dump_seats():
    days = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(40)]
    prices = [
        *_consolidation_rows(days, "600801.SH", board="main", anchor_offset=5, anchor_return=0.08),
        *_consolidation_rows(days, "600802.SH", board="main", anchor_offset=5, anchor_return=0.08, missing_ma5_today=True),
        *_consolidation_rows(days, "600803.SH", board="main", anchor_offset=5, anchor_return=0.08),
    ]
    meta = [
        {"symbol": sym, "name": f"标的{sym[:6]}", "board": "main", "in_scope": True,
         "trading_normal": True, "regime": "10%", "qualification_pause": False}
        for sym in ("600801.SH", "600802.SH", "600803.SH")
    ]
    memberships = [
        {"symbol": sym, "source": "concept", "sector_id": "non_main", "sector_name": "非主线"}
        for sym in ("600801.SH", "600802.SH", "600803.SH")
    ]
    financial_risks = {
        "600801.SH": {
            "status": "excluded", "excluded": True,
            "reason": "最新可用财报每股净资产为负", "risk_note": "最新可用财报每股净资产为负",
        },
        "600802.SH": {
            "status": "unverified", "excluded": False,
            "reason": None, "risk_note": "财务待核验",
        },
        "600803.SH": {
            "status": "passed", "excluded": False,
            "reason": None, "risk_note": None,
        },
    }
    inputs = EveningInputs(
        trade_date=days[-1],
        next_trade_date="2026-07-13",
        calendar=days,
        prices=pl.DataFrame(prices, infer_schema_length=None),
        metadata=pl.DataFrame(meta),
        memberships=pl.DataFrame(memberships),
        market={"phase": "rally", "state": "strong"},
        financial_risks=financial_risks,
        high_dump_seats_today={"600802.SH": ["某拉萨席位"]},
    )
    report = build_report(inputs)
    watch = report["consolidation_watch"]
    by_sym = {it["symbol"]: it for it in watch["items"]}
    # 已确认财务硬风险剔除
    assert "600801.SH" not in by_sym
    assert set(by_sym) == {"600802.SH", "600803.SH"}
    assert watch["summary"]["total_count"] == 2
    assert watch["summary"]["watch_count"] == 2

    # 600803 强势横盘排在缺失 MA5 待核验的 600802 前面
    assert [it["symbol"] for it in watch["items"]] == ["600803.SH", "600802.SH"]
    assert by_sym["600803.SH"]["grade"] == "strong"
    assert by_sym["600803.SH"]["financial_risk"]["status"] == "passed"
    assert by_sym["600803.SH"]["risks"] == []

    unverified = by_sym["600802.SH"]
    assert unverified["grade"] is None
    assert unverified["ma5"] is None
    assert unverified["financial_risk"]["status"] == "unverified"
    assert "财务待核验" in unverified["risks"]
    assert "缺失MA5，形态强度待核验" in unverified["risks"]
    assert any("某拉萨席位" in r for r in unverified["risks"])


def test_abnormal_risk_notes_include_severe_and_bool_guard():
    """验证 abnormal_risk_notes 的 include_severe 开关与 bool 排除与主线/P 池行为等价。"""
    from app.services.abnormal_moves import abnormal_risk_notes

    severe_move = {
        "status": "severe_triggered",
        "key_monitoring": {"active": True},
        "windows": {"10d": {"closeness": 0.85}},
        "next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.03},
    }
    assert abnormal_risk_notes(severe_move, "main") == [
        "严重异动", "重点监控期间", "严重异动接近", "严重异动空间受限",
    ]
    assert abnormal_risk_notes(severe_move, "main", include_severe=False) == [
        "严重异动接近", "严重异动空间受限",
    ]

    # bool 不得作为 int 参与 severe_headroom_pct < half_limit 判断
    bool_hd_move = {
        "status": "ordinary_triggered",
        "windows": {},
        "next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": False},
    }
    assert abnormal_risk_notes(bool_hd_move, "main", include_severe=False) == ["一般异动"]
