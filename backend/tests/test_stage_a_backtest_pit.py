"""Stage A 确定性验收测试：点时概念归档/回填/回放、盘中特征与低吸纯函数、跌停锁死追索与三种正交低吸基准。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.parquet import ENRICHED_STORAGE_SCHEMA
from app.services import evening_report_intraday, evening_report_sandbox, ext_presets
from app.services.evening_report_backtest import (
    COMMISSION_PCT,
    NORMAL_SLIPPAGE_BPS,
    STAMP_TAX_PCT,
    analyze,
    evaluate_sample,
    summarize,
)
from app.services.evening_report_store import EveningReportStore, atomic_json
from app.services.ext_data import clone_ext_config
from app.strategy import paper
from app.strategy.intraday_features import (
    INTRADAY_FEATURES,
    build_feature_frame,
    confirm_intraday_dip_5m_entry,
    confirm_tail_1430_pullback_entry,
)
from app.tickflow.repository import DataStore, KlineRepository
from app.tickflow.sector_review_reader import SectorReviewReader


def _make_minute_bars(
    day_str: str,
    prices: list[float],
    *,
    symbol: str = "600001.SH",
    volumes: list[float] | None = None,
    opens: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> pl.DataFrame:
    base_am = datetime.fromisoformat(f"{day_str}T09:30:00")
    base_pm = datetime.fromisoformat(f"{day_str}T13:00:00")
    times = [
        (base_am + timedelta(minutes=i)) if i < 120 else (base_pm + timedelta(minutes=i - 120))
        for i in range(len(prices))
    ]
    vols = volumes or [100.0] * len(prices)
    op = opens or prices
    hi = highs or prices
    lo = lows or prices
    return pl.DataFrame({
        "symbol": [symbol] * len(prices),
        "datetime": times,
        "open": [float(x) for x in op],
        "high": [float(x) for x in hi],
        "low": [float(x) for x in lo],
        "close": [float(x) for x in prices],
        "volume": [float(v) for v in vols],
        "amount": [float(p) * float(v) * 100.0 for p, v in zip(prices, vols, strict=True)],
    })


def test_commit_prepared_preset_midnight_binding_and_rollback(tmp_path: Path, monkeypatch):
    """步骤 7 显式 target_day 跨零点落盘仍绑定 T；顶层失败从 .bak 原子回滚或清理新建分区。"""
    t_day = date(2026, 10, 16)
    next_day = date(2026, 10, 17)
    monkeypatch.setattr(ext_presets, "cn_today", lambda: next_day)

    cfg = ext_presets.get_preset("ext_gn_ths")
    rows_v1 = [{"股票代码": "600001.SH", "股票简称": "股甲", "所属概念": "算力", "symbol": "600001.SH", "code": "600001"}]
    rows_v2 = [{"股票代码": "600001.SH", "股票简称": "股甲", "所属概念": "机器人", "symbol": "600001.SH", "code": "600001"}]
    prep_v1 = ext_presets.PreparedPreset(cfg, rows_v1)
    prep_v2 = ext_presets.PreparedPreset(cfg, rows_v2)

    assert ext_presets.commit_prepared_preset(prep_v1, tmp_path, target_day=t_day) == 1
    ts_path = tmp_path / "ext_data" / "ext_gn_ths" / "timeseries" / f"date={t_day}" / "part.parquet"
    top_path = tmp_path / "ext_data" / "ext_gn_ths" / "part.parquet"
    assert ts_path.is_file() and top_path.is_file()
    assert not (tmp_path / "ext_data" / "ext_gn_ths" / "timeseries" / f"date={next_day}").exists()
    ts_df = pl.read_parquet(ts_path)
    assert ts_df["所属概念"][0] == "算力" and ts_df["date"][0] == t_day
    v1_bytes = ts_path.read_bytes()

    # 顶层快照写入失败：已有同日分区必须从 .bak 原子回滚
    monkeypatch.setattr(ext_presets, "rows_to_parquet", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        ext_presets.commit_prepared_preset(prep_v2, tmp_path, target_day=t_day)
    assert ts_path.read_bytes() == v1_bytes
    assert not ts_path.with_name("part.parquet.bak").exists()

    # 顶层快照写入失败：新交易日原本无分区，必须清理新建文件及空目录
    t_new = date(2026, 10, 19)
    with pytest.raises(OSError, match="disk full"):
        ext_presets.commit_prepared_preset(prep_v2, tmp_path, target_day=t_new)
    assert not (tmp_path / "ext_data" / "ext_gn_ths" / "timeseries" / f"date={t_new}").exists()


def test_manual_fetch_preset_uses_latest_trade_day_and_backfill_from_readiness(tmp_path: Path, monkeypatch):
    """无 target_day 时截断 <= cn_today() 最近交易日；readiness 回填幂等且跳过损坏文件。"""
    atomic_json(tmp_path / "calendar" / "trading_days.json", {"days": ["2026-10-15", "2026-10-16", "2026-10-19"]})
    # 周六 2026-10-17 手动提交 -> 落盘至最近交易日 2026-10-16
    monkeypatch.setattr(ext_presets, "cn_today", lambda: date(2026, 10, 17))
    cfg = ext_presets.get_preset("ext_gn_ths")
    prep = ext_presets.PreparedPreset(
        cfg,
        [{"股票代码": "600001.SH", "股票简称": "股甲", "所属概念": "芯片", "symbol": "600001.SH", "code": "600001"}],
    )
    ext_presets.commit_prepared_preset(prep, tmp_path)
    assert (tmp_path / "ext_data/ext_gn_ths/timeseries/date=2026-10-16/part.parquet").is_file()

    # 准备 2026-10-15 完整 readiness、2026-10-14 未完成 readiness、2026-10-13 损坏 JSON
    store = EveningReportStore(tmp_path)
    store.save_readiness("2026-10-15", {
        "complete": True,
        "metadata": [{"symbol": "600001.SH", "name": "股甲"}, {"symbol": "600002.SH", "name": "股乙"}],
        "classifications": [{
            "kind": "concept",
            "complete": True,
            "symbols": ["600001.SH", "600002.SH"],
            "memberships": [
                {"symbol": "600001.SH", "sector_id": "算力", "sector_name": "算力", "source": "concept"},
                {"symbol": "600001.SH", "sector_id": "光模块", "sector_name": "光模块", "source": "concept"},
            ],
        }],
    })
    store.save_readiness("2026-10-14", {"complete": False, "classifications": []})
    bad_ready = tmp_path / "evening_report" / "ready" / "2026-10-13.json"
    bad_ready.write_text("{corrupt json", encoding="utf-8")

    first = ext_presets.backfill_timeseries_from_readiness(tmp_path)
    assert first == {"ext_gn_ths": 1, "ext_hy_ths": 0}
    backfilled = pl.read_parquet(tmp_path / "ext_data/ext_gn_ths/timeseries/date=2026-10-15/part.parquet").sort("symbol")
    assert backfilled["symbol"].to_list() == ["600001.SH", "600002.SH"]
    assert backfilled["所属概念"].to_list() == ["光模块;算力", ""]
    assert backfilled["date"][0] == date(2026, 10, 15)
    # 幂等重跑不再重复写盘
    assert ext_presets.backfill_timeseries_from_readiness(tmp_path) == {"ext_gn_ths": 0, "ext_hy_ths": 0}


def test_pit_three_tier_lookup_and_analyze_pit_only_coverage(private_owner, tmp_path: Path):
    """三层点时优先级 + concept_coverage 精确区分 exact/lagged/fallback + pit_only 过滤。"""
    cfg = ext_presets.get_preset("ext_gn_ths")
    cloned = clone_ext_config(cfg, mode="timeseries")
    assert cloned.mode == "timeseries" and cfg.mode == "snapshot"

    d0, d1, d2, d3 = date(2026, 10, 15), date(2026, 10, 16), date(2026, 10, 19), date(2026, 10, 20)
    p1 = ext_presets.PreparedPreset(
        cfg, [{"股票代码": "600001.SH", "股票简称": "股甲", "所属概念": "旧概念", "symbol": "600001.SH", "code": "600001"}],
    )
    p3 = ext_presets.PreparedPreset(
        cfg, [{"股票代码": "600001.SH", "股票简称": "股甲", "所属概念": "新概念", "symbol": "600001.SH", "code": "600001"}],
    )
    ext_presets.commit_prepared_preset(p1, tmp_path, target_day=d1)
    ext_presets.commit_prepared_preset(p3, tmp_path, target_day=d3)

    reader = SectorReviewReader(tmp_path)
    df1, matched1 = reader.classification_with_date(cloned, "所属概念", d1)
    assert matched1 == d1 and df1["所属概念"][0] == "旧概念"
    df2, matched2 = reader.classification_with_date(cloned, "所属概念", d2)
    assert matched2 == d1 and df2["所属概念"][0] == "旧概念"

    # Tier 3: d0 早于最早分区 -> current_fallback（顶层快照已是新概念）
    cls0, src0, snap0 = evening_report_sandbox._classifications_for_day(reader, d0)
    assert src0 == "current_fallback" and snap0 is None
    assert cls0[0]["memberships"][0]["sector_name"] == "新概念"
    # Tier 1: d1 精确命中 -> point_in_time
    cls1, src1, snap1 = evening_report_sandbox._classifications_for_day(reader, d1)
    assert src1 == "point_in_time" and snap1 == d1.isoformat()
    assert cls1[0]["memberships"][0]["sector_name"] == "旧概念"
    # Tier 2: d2 滞后命中 d1 -> point_in_time_lagged
    cls2, src2, snap2 = evening_report_sandbox._classifications_for_day(reader, d2)
    assert src2 == "point_in_time_lagged" and snap2 == d1.isoformat()
    assert cls2[0]["memberships"][0]["sector_name"] == "旧概念"

    # analyze(..., pit_only=True/False) 验证 concept_coverage 与过滤
    cal = [d0.isoformat(), d1.isoformat(), d2.isoformat(), d3.isoformat(), "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"]
    atomic_json(tmp_path / "calendar" / "trading_days.json", {"days": cal})
    for d in cal:
        p = tmp_path / "kline_daily" / f"date={d}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": ["600001.SH"], "date": [date.fromisoformat(d)],
            "open": [10.0], "high": [10.5], "low": [9.8], "close": [10.2],
            "volume": [1000.0], "amount": [10000.0],
        }).write_parquet(p)
    rec = {
        "symbol": "600001.SH", "name": "股甲", "regime": "10%", "selected": True,
        "observation": {
            "board": "main", "track": "mainline", "pool": {"id": "A"},
            "values": {"ma10": 9.8, "distance_ma10": 0.02}, "wave": {},
        },
    }
    for d_str, c_src, c_snap in [
        (d0.isoformat(), "current_fallback", None),
        (d1.isoformat(), "point_in_time", d1.isoformat()),
        (d2.isoformat(), "point_in_time_lagged", d1.isoformat()),
    ]:
        atomic_json(evening_report_sandbox.sandbox_path(tmp_path, d_str), {
            "trade_date": d_str, "mode": "sandbox", "status": "complete",
            "selection_policy_version": "mainline-track-v5",
            "concept_source": c_src, "concept_snapshot_date": c_snap,
            "coverage": {"missing": 0}, "market": {"phase": "rally"},
            "records": [rec],
        })

    kw = dict(start=d0.isoformat(), end=d2.isoformat(), pool="sandbox", basis="next_open",
              support="either", gap_min=-0.04, gap_max=0.04, dimension="wave", benchmark="auto", mode="causal")
    all_res = analyze(tmp_path, **kw, pit_only=False)
    assert all_res["concept_coverage"] == {
        "exact_pit_days": 1, "lagged_pit_days": 1, "fallback_days": 1, "first_pit_date": d1.isoformat(),
    }
    assert [s["day"] for s in all_res["samples"]] == [d0.isoformat(), d1.isoformat(), d2.isoformat()]

    pit_res = analyze(tmp_path, **kw, pit_only=True)
    assert pit_res["concept_coverage"] == all_res["concept_coverage"]
    assert [s["day"] for s in pit_res["samples"]] == [d1.isoformat(), d2.isoformat()]


def test_paper_default_stamp_tax_is_5bps_for_new_accounts(private_owner, tmp_path: Path):
    default_tax = paper.DEFAULT_STAMP_TAX_PCT
    assert default_tax == pytest.approx(0.0005)
    acc = paper.create_account(tmp_path, initial_cash=100_000.0, account_id="tax5")
    assert acc["stamp_tax_pct"] == pytest.approx(0.0005)


def test_intraday_features_new_four_and_no_lunch_crossing():
    assert {"day_low", "day_high", "intraday_pos", "ret_5m"}.issubset(INTRADAY_FEATURES)
    am_prices = [10.0, 10.2, 9.8, 9.9, 10.4, 10.6]
    pm_prices = [10.5, 10.6, 10.7, 10.8, 11.0]
    am = _make_minute_bars("2026-10-19", am_prices, highs=[p + 0.1 for p in am_prices], lows=[p - 0.1 for p in am_prices])
    pm = _make_minute_bars("2026-10-19", pm_prices, highs=[p + 0.1 for p in pm_prices], lows=[p - 0.1 for p in pm_prices])
    # 将 pm 时间平移到 13:00 起
    pm = pm.with_columns(
        pl.Series("datetime", [datetime(2026, 10, 19, 13, 0) + timedelta(minutes=i) for i in range(len(pm_prices))])
    )
    feats = build_feature_frame(pl.concat([am, pm]))
    assert feats["day_low"][2] == pytest.approx(9.7)
    assert feats["day_high"][4] == pytest.approx(10.5)
    assert feats["intraday_pos"][4] == pytest.approx((10.4 - 9.7) / (10.5 - 9.7))
    # ret_5m: 上午前 4 根为 null，idx4 = close[4]/open[0]-1；下午前 4 根(idx6..9)全为 null 不跨午休
    assert all(feats["ret_5m"][i] is None for i in range(4))
    assert feats["ret_5m"][4] == pytest.approx(10.4 / 10.0 - 1.0)
    assert all(feats["ret_5m"][i] is None for i in range(6, 10))
    assert feats["ret_5m"][10] == pytest.approx(11.0 / 10.5 - 1.0)

    # 平盘无波幅时 intraday_pos = 0.50；缺 high/low 时回退 close
    flat = _make_minute_bars("2026-10-19", [10.0, 10.0]).drop(["high", "low"])
    flat_f = build_feature_frame(flat)
    assert flat_f["day_low"][0] == pytest.approx(10.0)
    assert flat_f["day_high"][0] == pytest.approx(10.0)
    assert flat_f["intraday_pos"][0] == pytest.approx(0.50)


def test_confirm_intraday_dip_5m_and_tail_1430_pure_predicates():
    # 1. 瀑布单边下跌：始终 ret_5m <= 0，严禁误触发
    waterfall = _make_minute_bars("2026-10-19", [10.2 - 0.05 * i for i in range(20)])
    assert confirm_intraday_dip_5m_entry(build_feature_frame(waterfall), support_price=10.0, stop_price=9.4) is None

    # 2. 先回踩触及 support*1.01(=10.1)，后 5m 收阳且站回 min(vwap, support) 且 >= stop
    prices = [10.2, 10.0, 9.9, 9.85, 9.9, 9.95, 10.05, 10.1]
    rebound = _make_minute_bars("2026-10-19", prices)
    hit = confirm_intraday_dip_5m_entry(build_feature_frame(rebound), support_price=10.0, stop_price=9.5)
    assert hit is not None and hit["idx"] == 6 and hit["price"] == pytest.approx(10.05) and hit["ret_5m"] > 0.0

    # 3. 14:30 尾盘先手谓词
    assert confirm_tail_1430_pullback_entry(10.05, 10.2, 9.8, 10.1, 10.0, 9.5) is True
    assert confirm_tail_1430_pullback_entry(10.05, 10.2, 9.8, None, 10.0, 9.5) is True
    assert confirm_tail_1430_pullback_entry(9.4, 10.2, 9.3, 10.0, 10.0, 9.5) is False      # < stop
    assert confirm_tail_1430_pullback_entry(10.25, 10.3, 9.8, 10.0, 10.0, 9.5) is False    # > support*1.02
    assert confirm_tail_1430_pullback_entry(9.85, 10.2, 9.8, 10.0, 10.0, 9.5) is False     # < vwap*0.99
    assert confirm_tail_1430_pullback_entry(9.95, 10.5, 9.8, 9.9, 10.0, 9.5) is False      # cpos < 0.50


def test_select_gem_washout_1430_scales_240_210_and_checks_headroom(tmp_path: Path, monkeypatch):
    """公开 select_gem_washout_1430 校验 240/210 等效量比、low_1430 止损与严异空间拦截。"""
    days = [(date(2026, 9, 1) + timedelta(days=i)).isoformat() for i in range(35) if (date(2026, 9, 1) + timedelta(days=i)).weekday() < 5]
    prior_days = days[:23]
    day = date.fromisoformat(days[23])
    prev_day = prior_days[-1]
    atomic_json(tmp_path / "calendar/trading_days.json", {"days": days})

    sym = "300010.SZ"
    for d in prior_days[:-1]:
        p = tmp_path / "kline_daily_enriched" / f"date={d}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame([{
            "symbol": sym, "date": date.fromisoformat(d), "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0,
            "volume": 1_000_000.0, "amount": 1.6e8, "raw_close": 10.0, "raw_high": 10.2, "raw_low": 9.8,
            "turnover_rate": 4.0, "consecutive_limit_ups": 0, "consecutive_limit_downs": 0, "quote_ts": None,
        }], schema=ENRICHED_STORAGE_SCHEMA).write_parquet(p)
    d1_row = {
        "symbol": sym, "date": date.fromisoformat(prev_day), "open": 10.8, "high": 12.0, "low": 10.8, "close": 12.0,
        "volume": 3_000_000.0, "amount": 4.0e8, "raw_close": 12.0, "raw_high": 12.0, "raw_low": 10.8,
        "turnover_rate": 10.0, "consecutive_limit_ups": 1, "consecutive_limit_downs": 0, "quote_ts": None,
    }
    p_prev = tmp_path / "kline_daily_enriched" / f"date={prev_day}" / "part.parquet"
    p_prev.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame([d1_row], schema=ENRICHED_STORAGE_SCHEMA).write_parquet(p_prev)
    repo = KlineRepository(DataStore(tmp_path))

    # d1_ratio = 4.0 / 1.6 = 2.5 -> vol_cap = 1.15。
    # 原始量比 3.15M / 3.0M = 1.05 <= 1.15，但按 240/210 折算 = 1.20 > 1.15 -> 必须被拒！
    live_over = {
        sym: {
            "symbol": sym, "name": "创首板", "prev_close": 12.0,
            "raw_close": 12.2, "close": 12.2, "raw_high": 12.5, "high": 12.5,
            "raw_low": 11.9, "low": 11.9, "ma5": 11.95,
            "volume": 3_150_000.0, "amount": 12.15 * 3_150_000.0 * 100.0,
        }
    }
    kw = dict(prev_lu={sym}, mainline_excluded=set(), day=day, repo=repo,
              prior_days=prior_days, d1_rows={sym: d1_row}, st_symbols=set(), name_map={sym: "创首板"})
    assert evening_report_intraday.select_gem_washout_1430(live_over, **kw) == []

    # 降量至 2.4M -> 等效量比 = 2.4*240/210/3.0 = 0.9143 <= 1.15 -> 命中，且包含 low_1430 与 1% 止损
    live_ok = {sym: {**live_over[sym], "volume": 2_400_000.0, "amount": 12.15 * 2_400_000.0 * 100.0}}
    hits = evening_report_intraday.select_gem_washout_1430(live_ok, **kw)
    assert len(hits) == 1 and hits[0]["low_1430"] == pytest.approx(11.9)
    assert hits[0]["vol_ratio_d1"] == pytest.approx(2_400_000.0 * 240.0 / 210.0 / 3_000_000.0, abs=1e-3)
    assert hits[0]["stop_price"] == pytest.approx(round(11.9 * 0.99, 2))

    # 前瞻严异拦截生效：project_next_day_headroom 返回触发严重异动时必须过滤
    dummy_state = SimpleNamespace(prev_index=3000.0)
    monkeypatch.setattr(evening_report_intraday.abnormal_moves, "daily_states", lambda *a, **k: {sym: (dummy_state, {"status": "normal"})})
    monkeypatch.setattr(evening_report_intraday, "_advance_abnormal", lambda *a, **k: {"status": "normal"})
    monkeypatch.setattr(
        evening_report_intraday,
        "project_next_day_headroom",
        lambda *a, **k: {"status": "known", "d1_limit_triggers_severe": True, "severe_headroom_pct": 0.02},
    )
    assert evening_report_intraday.select_gem_washout_1430(live_ok, **kw) == []


def test_stop_deferral_locked_limit_down_floor_and_unresolved_in_denominator():
    """D+2/D+3 连续一字跌停 -> D+4 开板按真实开盘扣替代式滑点与万五印花税；未开板纳入 evaluated 分母。"""
    days = [(date(2026, 10, 1) + timedelta(days=i)).isoformat() for i in range(25) if (date(2026, 10, 1) + timedelta(days=i)).weekday() < 5][:16]
    sym = "600001.SH"
    rec = {
        "symbol": sym,
        "observation": {
            "pool": {"id": "A"},
            "next_day_plan": {"stop_price": 9.5, "basis_close": 10.0},
            "values": {},
            "wave": {},
        },
    }
    prices = {}
    for d in days:
        prices[(sym, d)] = {
            "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0,
            "raw_close": 10.0, "raw_high": 10.2, "raw_low": 9.8,
            "signal_limit_up": False, "signal_limit_down": False,
        }
    # D+2, D+3 连续一字跌停 (10.0 -> 9.0 -> 8.1)
    prices[(sym, days[2])].update(open=9.0, high=9.0, low=9.0, close=9.0, raw_close=9.0, raw_high=9.0, raw_low=9.0, signal_limit_down=True)
    prices[(sym, days[3])].update(open=8.1, high=8.1, low=8.1, close=8.1, raw_close=8.1, raw_high=8.1, raw_low=8.1, signal_limit_down=True)
    # D+4 开板：开盘 7.80，盘中拉升至 8.50，收盘 8.40（非一字跌停）
    prices[(sym, days[4])].update(open=7.80, high=8.50, low=7.50, close=8.40, raw_close=8.40, raw_high=8.50, raw_low=7.50, signal_limit_down=False)

    res = evaluate_sample(
        rec, days, prices, set(), basis="auto", support="either",
        gap_min=-0.04, gap_max=0.04, as_of=days[-1], stop_exit=True, stop_slippage_bps=25.0,
    )
    assert res["stopped_on"] == days[4]
    assert res["stop_deferred_days"] == 2
    buy_mult = 1.0 + COMMISSION_PCT + NORMAL_SLIPPAGE_BPS / 10000.0
    slipped = 7.80 * (1.0 - 25.0 / 10000.0)
    expected_net = slipped * (1.0 - COMMISSION_PCT - STAMP_TAX_PCT) / (10.0 * buy_mult) - 1.0
    assert res["windows"][0]["status"] == "止损离场"
    assert res["windows"][0]["net"] == pytest.approx(expected_net)
    assert res["windows"][1]["status"] == "已止损" and res["windows"][1]["net"] == pytest.approx(expected_net)

    # stop_slippage_bps=0 仍受 max(0, 5.0) 约束；且跌停价下限钳制生效（开盘即跌停价 7.29 时不再滑穿 7.29）
    prices_floor = {k: dict(v) for k, v in prices.items()}
    prices_floor[(sym, days[4])].update(open=7.29, high=7.60, low=7.29, close=7.50, raw_close=7.50, raw_high=7.60, raw_low=7.29)
    res_floor = evaluate_sample(
        rec, days, prices_floor, set(), basis="auto", support="either",
        gap_min=-0.04, gap_max=0.04, as_of=days[-1], stop_exit=True, stop_slippage_bps=0.0,
    )
    expected_floor_net = 7.29 * (1.0 - COMMISSION_PCT - STAMP_TAX_PCT) / (10.0 * buy_mult) - 1.0
    assert res_floor["windows"][0]["net"] == pytest.approx(expected_floor_net)

    # 停牌顺延至 D+10（超出旧 D+6 窗，在 D+16 内真实出逃）
    halts = {(sym, days[i]) for i in range(4, 10)}
    prices_halt = {k: dict(v) for k, v in prices.items()}
    prices_halt[(sym, days[10])].update(open=9.60, high=9.80, low=9.40, close=9.70, raw_close=9.70, raw_high=9.80, raw_low=9.40)
    res_halt = evaluate_sample(
        rec, days, prices_halt, halts, basis="auto", support="either",
        gap_min=-0.04, gap_max=0.04, as_of=days[-1], stop_exit=True, stop_slippage_bps=25.0,
    )
    assert res_halt["stopped_on"] == days[10]
    # 顺延后即使高开于 adj_stop(9.5) 之上，亦按真实开盘价 9.60 计价
    expected_halt_net = (9.60 * (1.0 - 25.0 / 10000.0) * (1.0 - COMMISSION_PCT - STAMP_TAX_PCT)) / (10.0 * buy_mult) - 1.0
    assert res_halt["windows"][0]["net"] == pytest.approx(expected_halt_net)

    # 截至 as_of=days[3] 仍一字跌停未开板 -> 标 "跌停锁死未开板" 且暂计浮亏纳入 evaluated 与大面率
    res_locked = evaluate_sample(
        rec, days, prices, set(), basis="auto", support="either",
        gap_min=-0.04, gap_max=0.04, as_of=days[3], stop_exit=True,
    )
    assert res_locked["stopped_on"] is None
    assert res_locked["windows"][0]["status"] == "跌停锁死未开板"
    assert res_locked["windows"][1]["status"] == "跌停锁死未开板"
    assert res_locked["windows"][2]["status"] == "未到期"
    tentative_net = 8.1 * (1.0 - COMMISSION_PCT - STAMP_TAX_PCT) / (10.0 * buy_mult) - 1.0
    assert res_locked["windows"][0]["net"] == pytest.approx(tentative_net)
    grp = summarize([dict(res_locked, group="G")])[0]
    assert grp["windows"][0]["evaluated"] == 1
    assert grp["windows"][0]["loss"] == 1.0
    assert grp["windows"][0]["locked_limit_down_count"] == 1


def test_intraday_dip_5m_backtest_filters_waterfall_gap_and_missing_minutes():
    days = ["2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"]
    sym = "600001.SH"
    rec = {
        "symbol": sym,
        "observation": {
            "pool": {"id": "B"},
            "next_day_plan": {"support_price": 10.0, "stop_price": 9.5, "basis_close": 10.0},
            "values": {},
            "wave": {},
        },
    }
    prices = {
        (sym, d): {
            "open": 10.1, "high": 10.4, "low": 9.8, "close": 10.2,
            "raw_close": 10.2, "raw_high": 10.4, "raw_low": 9.8,
            "signal_limit_up": False, "signal_limit_down": False,
        }
        for d in days
    }
    prices[(sym, days[0])]["close"] = 10.0

    # 1. 大幅高开 > +3% 直接拦截
    p_gap = {k: dict(v) for k, v in prices.items()}
    p_gap[(sym, days[1])]["open"] = 10.35
    res_gap = evaluate_sample(rec, days, p_gap, set(), basis="auto", support="either",
                              gap_min=-0.04, gap_max=0.02, as_of=days[-1], dip_entry="intraday_dip_5m")
    assert res_gap["entry"] is None and res_gap["status"] == "大幅高开防追高过滤"

    # 2. 缺分钟线 (< 216) -> "分钟数据不足"
    res_short = evaluate_sample(rec, days, prices, set(), basis="auto", support="either",
                                gap_min=-0.04, gap_max=0.02, as_of=days[-1], dip_entry="intraday_dip_5m",
                                minute_frame=_make_minute_bars(days[1], [10.0] * 100, symbol=sym))
    assert res_short["entry"] is None and res_short["status"] == "分钟数据不足"

    # 3. 瀑布单边下跌 240 根 -> 不误买
    wf_prices = [10.2 - 0.002 * i for i in range(240)]
    p_wf = {k: dict(v) for k, v in prices.items()}
    p_wf[(sym, days[1])]["close"] = wf_prices[-1]
    res_wf = evaluate_sample(rec, days, p_wf, set(), basis="auto", support="either",
                             gap_min=-0.04, gap_max=0.02, as_of=days[-1], dip_entry="intraday_dip_5m",
                             minute_frame=_make_minute_bars(days[1], wf_prices, symbol=sym))
    assert res_wf["entry"] is None and res_wf["status"] == "盘中低吸未确认"

    # 4. 回踩支撑后 5m 阳线站回 min(vwap, support) -> 按首次触发价成交
    rb_prices = [10.1, 10.0, 9.9, 9.85, 9.9, 9.95, 10.05] + [10.2] * 233
    res_ok = evaluate_sample(rec, days, prices, set(), basis="auto", support="either",
                             gap_min=-0.04, gap_max=0.02, as_of=days[-1], dip_entry="intraday_dip_5m",
                             minute_frame=_make_minute_bars(days[1], rb_prices, symbol=sym))
    assert res_ok["status"] == "已成交" and res_ok["entry"] == pytest.approx(10.05)


def test_tail_1430_w_dropoff_qfq_and_b_zero_leakage_and_api_params(private_owner, tmp_path: Path):
    """tail_1430: W 轨独立按 D 14:30 点时快照入样（含 15:00 脱榜股、前复权折算与 D+1..D+5 评价）；
    B 轨 D+1 14:30 严禁泄漏 14:31..15:00；API 暴露新参数并校验范围。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.evening_report import router

    days = ["2026-10-15", "2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"]
    atomic_json(tmp_path / "calendar/trading_days.json", {"days": days})

    # 300010.SZ 在 D=days[1] 14:30 入选，但 D 15:00 脱榜；D+1 除权 2x（D 原始价 20 -> as_of 前复权 10）
    w_sym, b_sym = "300010.SZ", "600001.SH"
    for i, d in enumerate(days):
        w_raw = 20.0 if i <= 1 else (9.0 if i == 2 else 11.0)
        b_raw = 10.0 if i <= 1 else 10.5
        df = pl.DataFrame([
            {"symbol": w_sym, "date": date.fromisoformat(d), "open": w_raw, "high": w_raw + 0.5, "low": w_raw - 0.5,
             "close": w_raw, "volume": 1000.0, "amount": w_raw * 1e5},
            {"symbol": b_sym, "date": date.fromisoformat(d), "open": b_raw, "high": b_raw + 0.5, "low": b_raw - 0.5,
             "close": b_raw, "volume": 1000.0, "amount": b_raw * 1e5},
        ])
        p = tmp_path / "kline_daily" / f"date={d}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        df.write_parquet(p)
    adj_p = tmp_path / "adj_factor" / "all.parquet"
    adj_p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": [w_sym], "trade_date": [date.fromisoformat(days[2])], "ex_factor": [2.0]}).write_parquet(adj_p)

    # D-1 与 D 沙盒快照：D 15:00 仅保留 b_sym（w_sym 已脱榜），D-1 情绪为 repair
    atomic_json(evening_report_sandbox.sandbox_path(tmp_path, days[0]), {
        "trade_date": days[0], "mode": "sandbox", "status": "complete",
        "selection_policy_version": "mainline-track-v5", "concept_source": "point_in_time",
        "concept_snapshot_date": days[0], "coverage": {"missing": 0},
        "market": {"phase": "repair"}, "records": [],
    })
    b_rec = {
        "symbol": b_sym, "name": "低吸甲", "regime": "10%", "selected": True,
        "observation": {
            "board": "main", "track": "mainline", "pool": {"id": "B"},
            "next_day_plan": {"support_price": 10.0, "stop_price": 9.5, "basis_close": 10.0},
            "values": {}, "wave": {},
        },
    }
    atomic_json(evening_report_sandbox.sandbox_path(tmp_path, days[1]), {
        "trade_date": days[1], "mode": "sandbox", "status": "complete",
        "selection_policy_version": "mainline-track-v5", "concept_source": "point_in_time",
        "concept_snapshot_date": days[1], "coverage": {"missing": 0},
        "market": {"phase": "climax"}, "records": [b_rec],
    })
    # D=days[1] 14:30 点时快照命中脱榜的 w_sym（原始价 20.0, 止损 19.0）
    evening_report_intraday.save_intraday_slot(tmp_path, days[1], "1430", {
        "date": days[1], "slot": "1430",
        "payload": {
            "open_allowed": True,
            "gem_washout_candidates": [{
                "symbol": w_sym, "name": "创首板脱榜", "track": "gem_washout",
                "price": 20.0, "support_price": 19.8, "stop_price": 19.0,
                "purity_score": 0.7, "vol_ratio_d1": 0.85,
            }],
            "pullback_candidates": [],
        },
    })
    # D+1=days[2] 写 b_sym 分钟K：<=14:30 稳定在 10.10（满足 confirm_tail_1430_pullback_entry），
    # 14:31..15:00 崩盘至 8.00（验证零穿越：绝不看 14:31 后价格！）
    b_min_prices = [9.95] * 50 + [10.10] * 161 + [8.00] * 29
    b_min = _make_minute_bars(days[2], b_min_prices, symbol=b_sym, highs=[max(p, 10.15) if idx <= 210 else p for idx, p in enumerate(b_min_prices)],
                              lows=[min(p, 9.90) if idx <= 210 else p for idx, p in enumerate(b_min_prices)])
    min_path = tmp_path / "kline_minute" / f"date={days[2]}" / "part.parquet"
    min_path.parent.mkdir(parents=True, exist_ok=True)
    b_min.write_parquet(min_path)

    res = analyze(
        tmp_path, days[1], days[1], pool="sandbox", basis="auto", support="either",
        gap_min=-0.04, gap_max=0.02, dimension="appearance", benchmark="auto", mode="causal",
        stop_exit=True, dip_entry="tail_1430", stop_slippage_bps=25.0,
    )
    by_sym = {s["symbol"]: s for s in res["samples"]}
    assert set(by_sym) == {w_sym, b_sym}
    # W 轨 14:30 脱榜股：原价 20 乘除权比 0.5 -> 前复权 10.0；评价窗口 D+1..D+5 = days[2..6]；缺波次标 "14:30点时 · 波次待定"
    w_s = by_sym[w_sym]
    assert w_s["entry_date"] == days[1] and w_s["entry"] == pytest.approx(10.0)
    assert [w["date"] for w in w_s["windows"]] == days[2:7]
    assert w_s["group"] == "14:30点时 · 波次待定"
    assert w_s["stopped_on"] == days[2]  # D+1 低点 8.5 < adj_stop 9.5 -> T+1 止损生效

    # B 轨 D+1 14:30 零穿越成交价 = 10.10，评价窗口 D+2..D+6 = days[3..7]
    b_s = by_sym[b_sym]
    assert b_s["entry_date"] == days[2] and b_s["entry"] == pytest.approx(10.10)
    assert [w["date"] for w in b_s["windows"]] == days[3:8]

    # emotion 分组下 15:00 脱榜 W 股因果取 D-1 阶段（repair），而非 D 15:00 的 climax
    res_emo = analyze(
        tmp_path, days[1], days[1], pool="sandbox", basis="auto", support="either",
        gap_min=-0.04, gap_max=0.02, dimension="emotion", benchmark="auto", mode="causal",
        dip_entry="tail_1430", track="gem_washout",
    )
    assert "修复" in res_emo["samples"][0]["group"]

    # FastAPI 接口透传 dip_entry / stop_slippage_bps / pit_only 并校验边界
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    with TestClient(app) as client:
        r_ok = client.get("/api/evening-report/backtest", params={
            "start": days[1], "end": days[1], "pool": "sandbox",
            "dip_entry": "tail_1430", "stop_slippage_bps": 25.0, "pit_only": True,
        })
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["concept_coverage"]["exact_pit_days"] == 1
        assert len(body["samples"]) == 2
        r_bad = client.get("/api/evening-report/backtest", params={
            "start": days[1], "end": days[1], "stop_slippage_bps": 250.0,
        })
        assert r_bad.status_code == 422


def test_tail_1430_w_minute_fallback_causal_gate_and_missing_minutes(private_owner, tmp_path: Path):
    """无 {D}_1430.json.gz 时，W 轨因果读 0925/D-1 门控（绝不借用 D 15:00），有<=14:30 分钟走 select_gem_washout_1430，缺分钟记分钟数据不足。"""
    days = [(date(2026, 9, 1) + timedelta(days=i)).isoformat() for i in range(45) if (date(2026, 9, 1) + timedelta(days=i)).weekday() < 5][:30]
    d_idx = 23
    day_d, prev_day = days[d_idx], days[d_idx - 1]
    atomic_json(tmp_path / "calendar/trading_days.json", {"days": days})
    adj_p = tmp_path / "adj_factor/all.parquet"
    adj_p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64}).write_parquet(adj_p)

    sym_ok, sym_miss = "300010.SZ", "300011.SZ"
    inst_p = tmp_path / "instruments/part.parquet"
    inst_p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame([
        {"symbol": sym_ok, "name": "创有分钟", "is_st": False},
        {"symbol": sym_miss, "name": "创缺分钟", "is_st": False},
    ]).write_parquet(inst_p)

    for i, d in enumerate(days):
        d_obj = date.fromisoformat(d)
        is_prev = i == d_idx - 1
        c_val = 12.0 if is_prev else (12.2 if i >= d_idx else 10.0)
        lo_val = 10.8 if is_prev else (11.9 if i >= d_idx else 9.8)
        hi_val = 12.0 if is_prev else (12.5 if i >= d_idx else 10.2)
        vol_val = 3_000_000.0 if is_prev else 1_000_000.0
        amt_val = 4.0e8 if is_prev else 1.6e8
        enr_rows = [
            {"symbol": s, "date": d_obj, "open": lo_val, "high": hi_val, "low": lo_val, "close": c_val,
             "volume": vol_val, "amount": amt_val, "raw_close": c_val, "raw_high": hi_val, "raw_low": lo_val,
             "turnover_rate": 5.0, "consecutive_limit_ups": 1 if is_prev else 0, "consecutive_limit_downs": 0, "quote_ts": None}
            for s in (sym_ok, sym_miss)
        ]
        p_enr = tmp_path / "kline_daily_enriched" / f"date={d}" / "part.parquet"
        p_enr.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(enr_rows, schema=ENRICHED_STORAGE_SCHEMA).write_parquet(p_enr)
        p_raw = tmp_path / "kline_daily" / f"date={d}" / "part.parquet"
        p_raw.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame([
            {"symbol": s, "date": d_obj, "open": lo_val, "high": hi_val, "low": lo_val, "close": c_val,
             "volume": vol_val, "amount": amt_val}
            for s in (sym_ok, sym_miss)
        ]).write_parquet(p_raw)

    # D-1 心法开放 gem_washout；D 15:00 心法关闭 gem_washout -> 因果门控应按 D-1 放行！
    atomic_json(evening_report_sandbox.sandbox_path(tmp_path, prev_day), {
        "trade_date": prev_day, "mode": "sandbox", "status": "complete",
        "selection_policy_version": "mainline-track-v5", "concept_source": "point_in_time",
        "concept_snapshot_date": prev_day, "coverage": {"missing": 0},
        "market": {"phase": "rally"},
        "regime_route": {"pre_ok": True, "no_open": False, "open_tracks": {"gem_washout": True}},
        "records": [],
    })
    atomic_json(evening_report_sandbox.sandbox_path(tmp_path, day_d), {
        "trade_date": day_d, "mode": "sandbox", "status": "complete",
        "selection_policy_version": "mainline-track-v5", "concept_source": "point_in_time",
        "concept_snapshot_date": day_d, "coverage": {"missing": 0},
        "market": {"phase": "ebb"},
        "regime_route": {"pre_ok": False, "no_open": True, "open_tracks": {"gem_washout": False}},
        "records": [],
    })

    # 只为 sym_ok 写 D 日 211 根分钟K (09:30..14:30)，sym_miss 无分钟
    vols = [2_000_000.0 / 211.0] * 211
    m_ok = _make_minute_bars(day_d, [12.2] * 211, symbol=sym_ok, volumes=vols, highs=[12.5] * 211, lows=[11.9] * 211)
    min_p = tmp_path / "kline_minute" / f"date={day_d}" / "part.parquet"
    min_p.parent.mkdir(parents=True, exist_ok=True)
    m_ok.write_parquet(min_p)

    res = analyze(
        tmp_path, day_d, day_d, pool="sandbox", basis="auto", support="either",
        gap_min=-0.04, gap_max=0.02, dimension="pool", benchmark="auto", mode="causal",
        dip_entry="tail_1430", track="gem_washout",
    )
    by_sym = {s["symbol"]: s for s in res["samples"]}
    assert by_sym[sym_ok]["status"] == "已成交" and by_sym[sym_ok]["entry"] == pytest.approx(12.2)
    assert by_sym[sym_miss]["status"] == "分钟数据不足" and by_sym[sym_miss]["entry"] is None


def test_stop_exit_limit_down_floor_uses_ex_adjusted_prev_close_on_split_day():
    """除权日止损离场：跌停下限必须按除权后参考前收（~9.0）而非除权前原始价（18.0）钳制，防止假盈利。"""
    days = ["2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"]
    sym = "600001.SH"
    rec = {
        "symbol": sym,
        "observation": {
            "pool": {"id": "A"},
            "next_day_plan": {"stop_price": 19.0, "basis_close": 20.0},  # 除权后 adj_stop = 9.5
            "values": {},
            "wave": {},
        },
    }
    prices = {
        # D, D+1 为除权前：原始价 20.0，as_of 前复权 10.0
        (sym, days[0]): {
            "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0,
            "raw_close": 20.0, "raw_high": 20.4, "raw_low": 19.6,
            "signal_limit_up": False, "signal_limit_down": False,
        },
        (sym, days[1]): {
            "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0,
            "raw_close": 20.0, "raw_high": 20.4, "raw_low": 19.6,
            "signal_limit_up": False, "signal_limit_down": False,
        },
        # D+2 10 送 10 除权日：除权参考前收 = 10.0，真实跌停价 = 9.0；开盘 9.40 破 adj_stop 9.50
        (sym, days[2]): {
            "open": 9.40, "high": 9.50, "low": 9.10, "close": 9.20,
            "raw_close": 9.20, "raw_high": 9.50, "raw_low": 9.10,
            "signal_limit_up": False, "signal_limit_down": False,
        },
    }
    for d in days[3:]:
        prices[(sym, d)] = {
            "open": 9.20, "high": 9.40, "low": 9.00, "close": 9.30,
            "raw_close": 9.30, "raw_high": 9.40, "raw_low": 9.00,
            "signal_limit_up": False, "signal_limit_down": False,
        }

    res = evaluate_sample(
        rec, days, prices, set(), basis="auto", support="either",
        gap_min=-0.04, gap_max=0.04, as_of=days[-1], stop_exit=True, stop_slippage_bps=25.0,
    )
    buy_mult = 1.0 + COMMISSION_PCT + NORMAL_SLIPPAGE_BPS / 10000.0
    slipped = 9.40 * (1.0 - 25.0 / 10000.0)
    assert slipped > 9.0
    expected_net = slipped * (1.0 - COMMISSION_PCT - STAMP_TAX_PCT) / (10.0 * buy_mult) - 1.0
    assert res["stopped_on"] == days[2]
    assert res["windows"][0]["net"] == pytest.approx(expected_net)
    assert res["windows"][0]["net"] < 0.0

    # 若除权日开盘在跌停价 9.00，钳制到 9.00 而非滑穿至 8.9775，也绝不钳制至除权前 18.00
    prices[(sym, days[2])].update(open=9.00, low=9.00)
    res_ld = evaluate_sample(
        rec, days, prices, set(), basis="auto", support="either",
        gap_min=-0.04, gap_max=0.04, as_of=days[-1], stop_exit=True, stop_slippage_bps=25.0,
    )
    expected_ld_net = 9.00 * (1.0 - COMMISSION_PCT - STAMP_TAX_PCT) / (10.0 * buy_mult) - 1.0
    assert res_ld["windows"][0]["net"] == pytest.approx(expected_ld_net)


def test_intraday_dip_5m_and_attack_5m_no_1500_close_lookahead():
    """P1 #4 回归：固定前 239 根分钟K/复权因子/开盘/支撑，仅改 15:00 官方收盘价（10.20 vs 10.21），早盘执行与成交价必须 100% 一致。"""
    days = ["2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"]
    sym = "600001.SH"
    rec_dip = {
        "symbol": sym,
        "observation": {
            "pool": {"id": "B"},
            "next_day_plan": {"support_price": 10.00, "stop_price": 9.50, "basis_close": 10.00},
            "values": {},
            "wave": {},
        },
    }
    # 前 239 根分钟K（缺 15:00 尾根）：早盘刚好触及 support*1.01=10.100 后 5m 收阳于 10.110，14:59 收 10.20
    # 旧实现用 buy_close/last_min_close，10.21/10.20 会把 support_m*1.01 压到 10.0901 导致早盘从成交翻转为未成交
    dip_239 = [10.105, 10.102, 10.100, 10.100, 10.102, 10.110] + [10.20] * 233
    m_dip = _make_minute_bars(days[1], dip_239, symbol=sym)

    base_prices = {
        (sym, d): {
            "open": 10.105, "high": 10.30, "low": 10.10, "close": 10.20,
            "raw_close": 10.20, "raw_high": 10.30, "raw_low": 10.10,
            "signal_limit_up": False, "signal_limit_down": False,
        }
        for d in days
    }
    base_prices[(sym, days[0])].update(close=10.00, raw_close=10.00)

    # 1) 无除权 (adj_ratio=1.0)：15:00 官方收盘 10.20 vs 10.21（raw_close 同步变动 0.01）
    p_1020 = {k: dict(v) for k, v in base_prices.items()}
    p_1021 = {k: dict(v) for k, v in base_prices.items()}
    p_1021[(sym, days[1])].update(close=10.21, raw_close=10.21)
    r_1020 = evaluate_sample(rec_dip, days, p_1020, set(), basis="auto", support="either",
                             gap_min=-0.04, gap_max=0.02, as_of=days[-1], dip_entry="intraday_dip_5m",
                             minute_frame=m_dip)
    r_1021 = evaluate_sample(rec_dip, days, p_1021, set(), basis="auto", support="either",
                             gap_min=-0.04, gap_max=0.02, as_of=days[-1], dip_entry="intraday_dip_5m",
                             minute_frame=m_dip)
    assert r_1020["status"] == "已成交" and r_1021["status"] == "已成交"
    assert r_1020["entry"] == pytest.approx(10.11)
    assert r_1021["entry"] == pytest.approx(r_1020["entry"])

    # 2) 买日后发生 2x 除权 (adj_ratio=0.5)：原始分钟价 2x，15:00 官方收盘 10.20(raw=20.40) vs 10.21(raw=20.42)
    m_dip_raw = _make_minute_bars(days[1], [x * 2.0 for x in dip_239], symbol=sym)
    for minute_basis in ("raw", "auto"):
        p_sp0 = {k: dict(v) for k, v in base_prices.items()}
        p_sp0[(sym, days[1])].update(close=10.20, raw_close=20.40, raw_high=20.60, raw_low=20.20)
        p_sp1 = {k: dict(v) for k, v in base_prices.items()}
        p_sp1[(sym, days[1])].update(close=10.21, raw_close=20.42, raw_high=20.60, raw_low=20.20)
        rs0 = evaluate_sample(rec_dip, days, p_sp0, set(), basis="auto", support="either",
                              gap_min=-0.04, gap_max=0.02, as_of=days[-1], dip_entry="intraday_dip_5m",
                              minute_frame=m_dip_raw, minute_basis=minute_basis)
        rs1 = evaluate_sample(rec_dip, days, p_sp1, set(), basis="auto", support="either",
                              gap_min=-0.04, gap_max=0.02, as_of=days[-1], dip_entry="intraday_dip_5m",
                              minute_frame=m_dip_raw, minute_basis=minute_basis)
        assert rs0["status"] == "已成交" and rs1["status"] == "已成交"
        assert rs0["entry"] == pytest.approx(10.11)
        assert rs1["entry"] == pytest.approx(rs0["entry"])

    # 3) A 池 intraday_5m_confirm 同样消除 buy_close/last_min_close 前视
    rec_a = {"symbol": sym, "observation": {"pool": {"id": "A"}, "values": {}, "wave": {}}}
    atk_239 = [9.98] * 11 + [10.005] + [10.20] * 227
    vols_239 = [100.0] * 11 + [600.0] + [100.0] * 227
    m_atk = _make_minute_bars(days[1], atk_239, symbol=sym, volumes=vols_239)
    p_a19 = {k: dict(v) for k, v in base_prices.items()}
    p_a19[(sym, days[1])].update(open=9.98, close=10.19, raw_close=10.19)
    p_a20 = {k: dict(v) for k, v in base_prices.items()}
    p_a20[(sym, days[1])].update(open=9.98, close=10.20, raw_close=10.20)
    p_a21 = {k: dict(v) for k, v in base_prices.items()}
    p_a21[(sym, days[1])].update(open=9.98, close=10.21, raw_close=10.21)
    ra_results = [
        evaluate_sample(rec_a, days, p_x, set(), basis="auto", support="either",
                        gap_min=-0.04, gap_max=0.02, as_of=days[-1], a_entry="intraday_5m_confirm",
                        minute_frame=m_atk)
        for p_x in (p_a19, p_a20, p_a21)
    ]
    assert all(r["status"] == "已成交" and r["entry"] == pytest.approx(10.005) for r in ra_results)


def test_minute_scaling_fail_closed_and_analyze_raw_basis_end_to_end(private_owner, tmp_path: Path):
    """缺复权因子/原始价基准或分钟口径无法确定时 fail-closed；端到端 analyze(.raw_basis) 零前视。"""
    from app.services.minute_adjust import mark_minute_basis_raw

    days = ["2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"]
    sym = "600001.SH"
    rec_dip = {
        "symbol": sym,
        "observation": {
            "pool": {"id": "B"},
            "next_day_plan": {"support_price": 10.00, "stop_price": 9.50, "basis_close": 10.00},
            "values": {},
            "wave": {},
        },
    }
    rec_a = {"symbol": sym, "observation": {"pool": {"id": "A"}, "values": {}, "wave": {}}}
    dip_239 = [10.105, 10.102, 10.100, 10.100, 10.102, 10.110] + [10.20] * 233
    m_dip = _make_minute_bars(days[1], dip_239, symbol=sym)
    base_prices = {
        (sym, d): {
            "open": 10.105, "high": 10.30, "low": 10.10, "close": 10.20,
            "raw_close": 10.20, "raw_high": 10.30, "raw_low": 10.10,
            "signal_limit_up": False, "signal_limit_down": False,
        }
        for d in days
    }
    base_prices[(sym, days[0])].update(close=10.00, raw_close=10.00)

    # 1) 缺 raw_close / 非法 adj_ratio / 仅剩 raw_high&raw_low 而无 qfq high&low -> 全模式 fail-closed
    bad_variants = [
        {"raw_close": None},
        {"raw_close": 0.0},
        {"adj_ratio": None},
        {"adj_ratio": -0.5},
        {"adj_factor": 0.0},
        {"high": None, "low": None},  # 同时删除 raw_close 见下方
    ]
    for idx, patch in enumerate(bad_variants):
        p_bad = {k: dict(v) for k, v in base_prices.items()}
        p_bad[(sym, days[1])].update(patch)
        if idx == len(bad_variants) - 1:
            p_bad[(sym, days[1])].pop("raw_close", None)
        for rec_cur, kw in (
            (rec_dip, {"dip_entry": "intraday_dip_5m"}),
            (rec_dip, {"dip_entry": "tail_1430"}),
            (rec_a, {"a_entry": "intraday_5m_confirm"}),
        ):
            r_bad = evaluate_sample(rec_cur, days, p_bad, set(), basis="auto", support="either",
                                    gap_min=-0.04, gap_max=0.02, as_of=days[-1],
                                    minute_frame=m_dip, **kw)
            assert r_bad["entry"] is None and r_bad["status"] == "分钟价格基准未知"

    # 2) auto 模式下存在除权(0.5)但分钟开盘价既不匹配 qfq(10.105) 也不匹配 raw(20.21) -> fail-closed
    p_amb = {k: dict(v) for k, v in base_prices.items()}
    p_amb[(sym, days[1])].update(adj_ratio=0.5, raw_close=20.40, raw_high=20.60, raw_low=20.20)
    m_amb = _make_minute_bars(days[1], [15.0] * 239, symbol=sym)
    r_amb = evaluate_sample(rec_dip, days, p_amb, set(), basis="auto", support="either",
                            gap_min=-0.04, gap_max=0.02, as_of=days[-1],
                            dip_entry="intraday_dip_5m", minute_frame=m_amb, minute_basis="auto")
    assert r_amb["entry"] is None and r_amb["status"] == "分钟价格基准未知"

    # 3) 端到端 analyze()：.raw_basis + 买日后 2x 除权 + 前 239 根原始分钟K，改 15:00 收盘(20.40 vs 20.42)结果完全一致
    m_dip_raw = _make_minute_bars(days[1], [x * 2.0 for x in dip_239], symbol=sym)
    rec_snap = {
        "symbol": sym, "name": "股甲", "regime": "10%", "selected": True,
        "observation": {
            "board": "main", "track": "mainline", "pool": {"id": "B"},
            "next_day_plan": {"support_price": 20.00, "stop_price": 19.00, "basis_close": 20.00},
            "values": {}, "wave": {},
        },
    }
    fills = []
    for close_raw in (20.40, 20.42):
        sub_root = tmp_path / f"run_{close_raw:.2f}"
        mark_minute_basis_raw(sub_root)
        atomic_json(sub_root / "calendar/trading_days.json", {"days": days})
        for i, d in enumerate(days):
            if i == 0:
                o, h, lo, c = 20.0, 20.4, 19.6, 20.0
            elif i == 1:
                o, h, lo, c = 20.21, 20.60, 20.20, close_raw
            else:
                o, h, lo, c = 10.2, 10.5, 10.0, 10.3
            p_daily = sub_root / "kline_daily" / f"date={d}" / "part.parquet"
            p_daily.parent.mkdir(parents=True, exist_ok=True)
            pl.DataFrame({
                "symbol": [sym], "date": [date.fromisoformat(d)],
                "open": [o], "high": [h], "low": [lo], "close": [c],
                "volume": [1000.0], "amount": [c * 1e5],
            }).write_parquet(p_daily)
        adj_p = sub_root / "adj_factor" / "all.parquet"
        adj_p.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({"symbol": [sym], "trade_date": [date.fromisoformat(days[2])], "ex_factor": [2.0]}).write_parquet(adj_p)
        min_p = sub_root / "kline_minute" / f"date={days[1]}" / "part.parquet"
        min_p.parent.mkdir(parents=True, exist_ok=True)
        m_dip_raw.write_parquet(min_p)
        atomic_json(evening_report_sandbox.sandbox_path(sub_root, days[0]), {
            "trade_date": days[0], "mode": "sandbox", "status": "complete",
            "selection_policy_version": "mainline-track-v5", "concept_source": "point_in_time",
            "concept_snapshot_date": days[0], "coverage": {"missing": 0},
            "market": {"phase": "rally"}, "records": [rec_snap],
        })
        res = analyze(
            sub_root, days[0], days[0], pool="sandbox", basis="auto", support="either",
            gap_min=-0.04, gap_max=0.02, dimension="pool", benchmark="auto", mode="causal",
            dip_entry="intraday_dip_5m",
        )
        assert len(res["samples"]) == 1
        fills.append((res["samples"][0]["status"], res["samples"][0]["entry"]))
    assert fills[0][0] == "已成交" and fills[1][0] == "已成交"
    assert fills[0][1] == pytest.approx(10.11)
    assert fills[1][1] == pytest.approx(fills[0][1])


def _make_end_labeled_minute_bars(
    day_str: str,
    prices: list[float],
    *,
    symbol: str = "600001.SH",
    volumes: list[float] | None = None,
) -> pl.DataFrame:
    base_am = datetime.fromisoformat(f"{day_str}T09:31:00")
    base_pm = datetime.fromisoformat(f"{day_str}T13:01:00")
    times = [
        (base_am + timedelta(minutes=i)) if i < 120 else (base_pm + timedelta(minutes=i - 120))
        for i in range(len(prices))
    ]
    vols = volumes or [100.0] * len(prices)
    return pl.DataFrame({
        "symbol": [symbol] * len(prices),
        "datetime": times,
        "open": [float(x) for x in prices],
        "high": [float(x) for x in prices],
        "low": [float(x) for x in prices],
        "close": [float(x) for x in prices],
        "volume": [float(v) for v in vols],
        "amount": [float(p) * float(v) * 100.0 for p, v in zip(prices, vols, strict=True)],
    })


def test_auto_minute_basis_requires_verified_opening_bar_regression(private_owner, tmp_path: Path):
    """P1-3 回归：缺开盘分钟（09:34 起 237 根，open=9.80，raw_open=10.0，adj_ratio=0.98）不得误判为 qfq。"""
    from app.services.minute_adjust import mark_minute_basis_raw

    days = ["2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"]
    sym = "600001.SH"
    raw_240 = [10.00, 9.95, 9.85, 9.80, 9.78, 9.76, 9.79, 9.85] + [9.90] * 232
    m_end_full = _make_end_labeled_minute_bars(days[1], raw_240, symbol=sym)
    m_start_full = _make_minute_bars(days[1], raw_240, symbol=sym)
    m_missing_open_237 = m_end_full.slice(3)  # 09:34..11:30, 13:01..15:00 共 237 根，首根 open=9.80
    assert len(m_missing_open_237) == 237
    assert m_missing_open_237["datetime"][0] == datetime.fromisoformat(f"{days[1]}T09:34:00")
    assert m_missing_open_237["open"][0] == pytest.approx(9.80)

    rec = {
        "symbol": sym, "name": "股甲", "regime": "10%", "selected": True,
        "observation": {
            "board": "main", "track": "mainline", "pool": {"id": "B"},
            "next_day_plan": {"support_price": 9.95, "stop_price": 9.30, "basis_close": 10.00},
            "values": {}, "wave": {},
        },
    }
    expected_entry = 9.85 * 0.98  # 9.653
    buy_mult = 1.0 + COMMISSION_PCT + NORMAL_SLIPPAGE_BPS / 10000.0
    sell_mult = 1.0 - COMMISSION_PCT - STAMP_TAX_PCT - NORMAL_SLIPPAGE_BPS / 10000.0
    expected_net = 9.70 * sell_mult / (expected_entry * buy_mult) - 1.0  # +0.286%

    def _run_e2e(tag: str, minute_df: pl.DataFrame, *, raw_marker: bool) -> dict:
        sub_root = tmp_path / tag
        if raw_marker:
            mark_minute_basis_raw(sub_root)
        atomic_json(sub_root / "calendar/trading_days.json", {"days": days})
        for i, d in enumerate(days):
            if i == 0:
                o, h, lo, c = 10.00, 10.10, 9.90, 10.00
            elif i == 1:
                o, h, lo, c = 10.00, 10.10, 9.70, 9.90
            else:
                o, h, lo, c = 9.70, 9.80, 9.60, 9.70
            p_daily = sub_root / "kline_daily" / f"date={d}" / "part.parquet"
            p_daily.parent.mkdir(parents=True, exist_ok=True)
            pl.DataFrame({
                "symbol": [sym], "date": [date.fromisoformat(d)],
                "open": [o], "high": [h], "low": [lo], "close": [c],
                "volume": [1000.0], "amount": [c * 1e5],
            }).write_parquet(p_daily)
        adj_p = sub_root / "adj_factor" / "all.parquet"
        adj_p.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": [sym], "trade_date": [date.fromisoformat(days[2])], "ex_factor": [1.0 / 0.98],
        }).write_parquet(adj_p)
        min_p = sub_root / "kline_minute" / f"date={days[1]}" / "part.parquet"
        min_p.parent.mkdir(parents=True, exist_ok=True)
        minute_df.write_parquet(min_p)
        atomic_json(evening_report_sandbox.sandbox_path(sub_root, days[0]), {
            "trade_date": days[0], "mode": "sandbox", "status": "complete",
            "selection_policy_version": "mainline-track-v5", "concept_source": "point_in_time",
            "concept_snapshot_date": days[0], "coverage": {"missing": 0},
            "market": {"phase": "rally"}, "records": [rec],
        })
        res = analyze(
            sub_root, days[0], days[0], pool="sandbox", basis="auto", support="either",
            gap_min=-0.04, gap_max=0.02, dimension="pool", benchmark="auto", mode="causal",
            dip_entry="intraday_dip_5m",
        )
        assert len(res["samples"]) == 1
        return res["samples"][0]

    # 1) 有 .raw_basis（minute_basis="raw"），缺前 3 根仍按 qfq_ratio=0.98 精确成交于 9.653 (+0.286%)
    s_raw = _run_e2e("raw_237", m_missing_open_237, raw_marker=True)
    assert s_raw["status"] == "已成交"
    assert s_raw["entry"] == pytest.approx(expected_entry)
    assert s_raw["windows"][0]["net"] == pytest.approx(expected_net) and s_raw["windows"][0]["net"] > 0

    # 2) 无 .raw_basis（minute_basis="auto"），缺前 3 根（09:34 起）必须 fail-closed，绝不误判为 qfq 成交于 9.850 (-1.720%)
    s_auto_missing = _run_e2e("auto_237", m_missing_open_237, raw_marker=False)
    assert s_auto_missing["status"] == "分钟价格基准未知"
    assert s_auto_missing["entry"] is None

    # 3) 无 .raw_basis（minute_basis="auto"），开盘根完整（09:30 起点标签 / 09:31 终点标签均 @10.00）准确识别 raw 并成交于 9.653
    for tag, m_intact in (("auto_start_0930", m_start_full), ("auto_end_0931", m_end_full)):
        s_ok = _run_e2e(tag, m_intact, raw_marker=False)
        assert s_ok["status"] == "已成交"
        assert s_ok["entry"] == pytest.approx(expected_entry)
        assert s_ok["windows"][0]["net"] == pytest.approx(expected_net)


def test_auto_minute_basis_fail_closed_across_callers_and_edge_cases():
    """校验全部调用入口、起点标签缺 09:30、adj_ratio==1.0 缺开盘根及缺 datetime 列均 fail-closed。"""
    from app.services.evening_report_backtest import _resolve_minute_scale

    days = ["2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"]
    sym = "600001.SH"
    rec_a = {"symbol": sym, "observation": {"pool": {"id": "A"}, "values": {}, "wave": {}}}
    rec_b = {
        "symbol": sym,
        "observation": {
            "pool": {"id": "B"},
            "next_day_plan": {"support_price": 9.95, "stop_price": 9.30, "basis_close": 10.00},
            "values": {}, "wave": {},
        },
    }
    raw_240 = [10.00, 9.95, 9.85, 9.80, 9.78, 9.76, 9.79, 9.85] + [9.90] * 232
    m_start_missing_0930 = _make_minute_bars(days[1], raw_240, symbol=sym).slice(1)  # 09:31..11:29, 13:00..14:59
    m_missing_open_237 = _make_end_labeled_minute_bars(days[1], raw_240, symbol=sym).slice(3)

    for adj_ratio in (0.98, 1.0):
        buy_open = 10.00 * adj_ratio
        prices = {
            (sym, d): {
                "open": buy_open, "high": 10.10 * adj_ratio, "low": 9.70 * adj_ratio, "close": 9.90 * adj_ratio,
                "raw_open": 10.00, "raw_close": 9.90, "raw_high": 10.10, "raw_low": 9.70,
                "adj_ratio": adj_ratio, "signal_limit_up": False, "signal_limit_down": False,
            }
            for d in days
        }
        prices[(sym, days[0])].update(close=10.00 * adj_ratio, raw_close=10.00)
        for m_bad in (m_missing_open_237, m_start_missing_0930):
            for rec_cur, kw in (
                (rec_b, {"dip_entry": "intraday_dip_5m"}),
                (rec_b, {"dip_entry": "tail_1430"}),
                (rec_a, {"a_entry": "intraday_5m_confirm"}),
            ):
                res = evaluate_sample(
                    rec_cur, days, prices, set(), basis="auto", support="either",
                    gap_min=-0.04, gap_max=0.02, as_of=days[-1],
                    minute_frame=m_bad, minute_basis="auto", **kw,
                )
                assert res["entry"] is None and res["status"] == "分钟价格基准未知"

    # 直接调用 _resolve_minute_scale 缺 datetime 列时 fail-closed
    no_dt = m_missing_open_237.drop("datetime")
    bar = {"open": 9.80, "raw_open": 10.00, "adj_ratio": 0.98}
    assert _resolve_minute_scale(no_dt, bar, "auto") is None
    assert _resolve_minute_scale(no_dt, bar, "raw") == pytest.approx(0.98)
