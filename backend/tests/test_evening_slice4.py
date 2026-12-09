"""Slice 4 验收测试：涨停微观落盘、分支早封一致炸板分歧、龙虎榜席位因果画像与点时财报硬排雷。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.services.dragon_tiger_seats import build_seat_profiles, high_dump_symbols_for_day
from app.services.evening_report_engine import build_report
from app.services.evening_report_risk_screen import screen_financial_risks
from app.services.evening_report_tracks import assign_pools
from app.services.financial_versions import record_versions, version_path
from app.services.fs_utils import atomic_write_parquet
from app.services.limit_up_micro import extract_symbol_micro, load_limit_up_micro, micro_path


def _minute_day(day: str, symbol: str, limit_up: float, *, seal_at: int, reopen_at: tuple[int, ...] = ()):
    base_am = datetime.fromisoformat(day + "T09:30:00")
    base_pm = datetime.fromisoformat(day + "T13:00:00")
    times = [base_am + timedelta(minutes=i) for i in range(120)] + [base_pm + timedelta(minutes=i) for i in range(120)]
    rows = []
    for idx, dt in enumerate(times):
        if idx < seal_at:
            c, lo = limit_up * 0.96, limit_up * 0.95
        elif idx in reopen_at:
            c, lo = limit_up * 0.985, limit_up * 0.98
        else:
            c, lo = limit_up, limit_up
        rows.append({"symbol": symbol, "datetime": dt, "open": c, "high": limit_up, "low": lo, "close": c})
    return pl.DataFrame(rows)


def test_limit_up_micro_extract_and_climax_divergence_downgrades_non_dragon_a2(tmp_path):
    day = "2026-10-15"
    df = _minute_day(day, "600001.SH", 11.0, seal_at=12, reopen_at=(30, 55))
    res = extract_symbol_micro(df, "600001.SH", day, 11.0, seal_order_amount=5e7)
    assert res["first_seal_time"] == "09:42"
    assert res["last_seal_time"] == "10:26"
    assert res["open_board_count"] == 2
    assert res["seal_minutes"] == 240 - 12 - 2
    assert res["seal_order_amount"] == 5e7

    # 覆盖不足 90% 时三态返回 unavailable (first_seal_time=None)
    short = extract_symbol_micro(df.head(100), "600001.SH", day, 11.0)
    assert short["first_seal_time"] is None and short["open_board_count"] is None

    # 落盘与只读加载
    mp = micro_path(tmp_path, day)
    mp.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(pl.DataFrame([res]), mp)
    loaded = load_limit_up_micro(tmp_path, [day])
    assert ("600001.SH", day) in loaded and loaded[("600001.SH", day)]["first_seal_time"] == "09:42"

    # 前日一致秒板次日炸板分歧：非总龙 A2 降级 C(branch_climax_divergence)，总龙 A2 与非总龙 A1 放行
    route = {"tier": "active_rotation", "no_open": False, "a_min_grade": "A2",
             "pools": {"A": ["dragon", "relay"], "B": ["dragon", "relay"], "C": True}}
    base_v = {"close": 10.0, "raw_close": 10.0, "raw_open": 9.5, "raw_high": 10.1, "raw_low": 9.4, "low": 9.4,
              "bull_bear_line": 9.0, "prior_highest_close": 9.8, "breakout_20d_close": True,
              "amount_ratio_20d": 2.0, "close_position": 0.8, "upper_shadow": 0.01, "signal_limit_up": False}
    climax_branch = {"id": "S1", "name": "一致分支", "rank": 1, "score": 90.0, "is_persistent": True,
                     "intraday_climax_divergence": True}
    relay_a2 = {"symbol": "600001.SH", "selected": True,
                "observation": {"board": "main", "values": base_v, "niche": {"id": "relay"},
                                "primary_branch": climax_branch, "dip": {"status": "none"}, "wave": {}}}
    dragon_a2 = {"symbol": "600002.SH", "selected": True,
                 "observation": {"board": "main", "values": base_v, "niche": {"id": "dragon"},
                                 "primary_branch": climax_branch, "dip": {"status": "none"}, "wave": {}}}
    assign_pools([relay_a2, dragon_a2], route, None, day)
    assert relay_a2["observation"]["pool"]["id"] == "C"
    assert relay_a2["observation"]["pool"]["reason_code"] == "branch_climax_divergence"
    assert dragon_a2["observation"]["pool"]["id"] == "A"


def test_dragon_tiger_seat_profiles_strict_causality_and_rolling_window(tmp_path):
    days = [(date(2026, 7, 1) + timedelta(days=i)).isoformat() for i in range(75)]
    cal_path = tmp_path / "calendar" / "trading_days.json"
    cal_path.parent.mkdir(parents=True)
    cal_path.write_text(json.dumps({"days": days}))
    dt_dir = tmp_path / "dragon_tiger"
    dt_dir.mkdir(parents=True)
    # 写正式日线：每次上榜次日高开低走大砸盘 (O=10.5, C=9.8 -> C/O - 1 = -6.67% < -4%)
    for i, d in enumerate(days):
        is_dump_next = i in (2, 12, 22, 32, 42, 52, 62)
        rows = [{"symbol": "300001.SZ", "date": date.fromisoformat(d),
                 "open": 10.5 if is_dump_next else 10.0,
                 "high": 10.6 if is_dump_next else 10.2,
                 "low": 9.7 if is_dump_next else 9.9,
                 "close": 9.8 if is_dump_next else 10.0,
                 "volume": 1e6, "amount": 1e8, "quote_ts": None}]
        part = tmp_path / "kline_daily" / f"date={d}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(rows).write_parquet(part)
    # 写空复权因子文件
    adj_path = tmp_path / "adj_factor" / "all.parquet"
    adj_path.parent.mkdir(parents=True)
    pl.DataFrame(schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64}).write_parquet(adj_path)

    # 席位"一日游席位"在第 1, 11, 21, 31, 41, 51, 61 日净买 300001.SZ
    for idx in (1, 11, 21, 31, 41, 51, 61):
        payload = {"hot_money": {"hot_money_items": [
            {"name": "一日游席位", "buying": 5e7, "rows": [{"thscode": "300001.SZ", "hot_money_item_net_value": 5e7}]}
        ]}}
        (dt_dir / f"date={days[idx]}.json").write_text(json.dumps(payload, ensure_ascii=False))

    # 1) 在 days[41] 时刻，days[41] 的次日收益尚未揭晓，仅能看到前 4 次样本 (<5)，不得误判 high_dump_seat！
    p_before = build_seat_profiles(tmp_path, days[41], days)
    row_before = p_before.filter(pl.col("seat_name") == "一日游席位").to_dicts()[0]
    assert row_before["sample_count"] == 4
    assert row_before["is_high_dump_seat"] is False

    # 2) 到 days[42] 时第 5 次次日收益揭晓 -> 命中高砸盘席位
    p_after = build_seat_profiles(tmp_path, days[42], days)
    row_after = p_after.filter(pl.col("seat_name") == "一日游席位").to_dicts()[0]
    assert row_after["sample_count"] == 5
    assert row_after["intraday_dump_rate"] == 1.0
    assert row_after["is_high_dump_seat"] is True

    # 3) days[61] 上榜命中砸盘席位；且滚动 60 日窗口在 days[62] 已滑出 days[1]（剩余 6 笔）
    flagged, detail = high_dump_symbols_for_day(tmp_path, days[61], as_of=days[62], calendar=days)
    assert "300001.SZ" in flagged and detail["300001.SZ"] == ["一日游席位"]
    p_roll = build_seat_profiles(tmp_path, days[62], days)
    assert p_roll.filter(pl.col("seat_name") == "一日游席位")["sample_count"][0] == 6


def test_point_in_time_financial_risk_screen_blocks_future_and_degrades_gracefully(tmp_path):
    # 1) 600001.SH：净资产为负但 available_date == D(2026-10-15)，当日收盘选股严禁提前偷看！
    # 2) 600002.SH：净资产为负且 available_date == 2026-10-14 (< D)，必须硬剔除！
    # 3) 300001.SZ：创业板最近年报亏损且营收 0.8 亿 (<1 亿红线)，必须硬剔除！
    # 4) 600003.SH：本地无任何财务版本 -> 优雅降级 unverified + "财务待核验"，不剔除！
    vp_m = version_path(tmp_path, "metrics")
    vp_m.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(pl.DataFrame([
        {"symbol": "600001.SH", "source": "t", "period_end": "2026-06-30", "available_date": "2026-10-15",
         "observed_at": "2026-10-15T18:00:00", "disclosure_type": "formal", "bps": -1.5, "bps_basis": "report"},
        {"symbol": "600002.SH", "source": "t", "period_end": "2026-06-30", "available_date": "2026-10-14",
         "observed_at": "2026-10-14T18:00:00", "disclosure_type": "formal", "bps": -0.5, "bps_basis": "report"},
    ]), vp_m)
    vp_i = version_path(tmp_path, "income")
    vp_i.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(pl.DataFrame([
        {"symbol": "300001.SZ", "source": "t", "period_end": "2025-12-31", "available_date": "2026-04-20",
         "observed_at": "2026-04-20T18:00:00", "disclosure_type": "formal",
         "revenue": 8e7, "net_income_attributable": -2e7},
    ]), vp_i)
    res = screen_financial_risks(tmp_path, "2026-10-15", [
        {"symbol": "600001.SH", "name": "当日披露股", "board": "main"},
        {"symbol": "600002.SH", "name": "负净资产股", "board": "main"},
        {"symbol": "300001.SZ", "name": "创业板退市红线", "board": "chinext"},
        {"symbol": "600003.SH", "name": "无财报股", "board": "main"},
    ])
    assert res["600001.SH"]["status"] == "unverified" and res["600001.SH"]["excluded"] is False
    assert res["600002.SH"]["status"] == "excluded" and res["600002.SH"]["excluded"] is True
    assert res["300001.SZ"]["status"] == "excluded" and res["300001.SZ"]["excluded"] is True
    assert res["600003.SH"]["status"] == "unverified" and res["600003.SH"]["risk_note"] == "财务待核验"


def test_slice4_hooks_filter_gem_washout_and_slow_climb_end_to_end():
    from test_evening_horizontal_tracks import _build_fixture

    inputs = _build_fixture({"phase": "rally", "state": "strong"})
    prev_day = inputs.calendar[-2]
    # 300103 命中高砸盘一日游席位；300102 命中尾盘 14:20 烂板；300101 命中早封 09:45 0 炸板保留
    inputs.high_dump_symbols_d1 = {"300103.SZ"}
    inputs.limit_up_micro = {
        ("300102.SZ", prev_day): {"first_seal_time": "14:20", "open_board_count": 0},
        ("300101.SZ", prev_day): {"first_seal_time": "09:45", "open_board_count": 0},
        ("300100.SZ", prev_day): {"first_seal_time": "10:15", "open_board_count": 3},  # >2 炸板剔除
    }
    # 600200 命中财务硬排雷 -> 剔除出慢爬池；600201 无财报 -> 保留并标财务待核验
    inputs.financial_risks = {
        "600200.SH": {"status": "excluded", "excluded": True, "reason": "净资产为负", "risk_note": "净资产为负"},
        "600201.SH": {"status": "unverified", "excluded": False, "reason": None, "risk_note": "财务待核验"},
    }
    report = build_report(inputs)
    w_syms = [r["symbol"] for r in report["records"] if r["observation"]["pool"]["id"] == "W"]
    assert w_syms == ["300101.SZ"]
    s_by_sym = {r["symbol"]: r for r in report["records"] if r["observation"]["pool"]["id"] == "S"}
    assert "600200.SH" not in s_by_sym
    assert "财务待核验" in s_by_sym["600201.SH"]["observation"]["risks"]


def test_risk_screen_handles_cross_period_insolvency_unverified_and_table_prewarm(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.services import financial_demand
    from app.services.evening_report_risk_screen import prewarm_missing_financials

    vp_m = version_path(tmp_path, "metrics")
    vp_b = version_path(tmp_path, "balance_sheet")
    vp_i = version_path(tmp_path, "income")
    for p in (vp_m, vp_b, vp_i):
        p.parent.mkdir(parents=True, exist_ok=True)

    # 1) 600010.SH：income 到 Q3(2026-09-30)，balance_sheet 仅到 H1(2026-06-30) 且资不抵债 -> 必剔除
    # 2) 600011.SH：metrics 为 valuation_snapshot 且缺 balance_sheet -> 必标 unverified ("财务待核验")
    # 3) 600012.SH：metrics report(bps>0) 且缺年报(-12-31)仅有 Q3 income -> 必标 unverified
    # 4) 600013.SH：三表齐全且均未触发红线 -> passed
    # 5) 600014.SH：不同 source 不串表（source a 仅有年报，source b 仅有 metrics bps>0）-> 各自独立核验均缺表，必标 unverified
    atomic_write_parquet(pl.DataFrame([
        {"symbol": "600011.SH", "source": "t", "period_end": "2026-09-30", "available_date": "2026-10-10",
         "observed_at": "2026-10-10T18:00:00", "disclosure_type": "formal", "bps": -1.0, "bps_basis": "valuation_snapshot"},
        {"symbol": "600012.SH", "source": "t", "period_end": "2026-09-30", "available_date": "2026-10-10",
         "observed_at": "2026-10-10T18:00:00", "disclosure_type": "formal", "bps": 3.0, "bps_basis": "report"},
        {"symbol": "600013.SH", "source": "t", "period_end": "2026-09-30", "available_date": "2026-10-10",
         "observed_at": "2026-10-10T18:00:00", "disclosure_type": "formal", "bps": 3.5, "bps_basis": "report"},
        {"symbol": "600014.SH", "source": "b", "period_end": "2026-06-30", "available_date": "2026-08-20",
         "observed_at": "2026-08-20T18:00:00", "disclosure_type": "formal", "bps": 2.5, "bps_basis": "report"},
    ]), vp_m)
    atomic_write_parquet(pl.DataFrame([
        {"symbol": "600010.SH", "source": "t", "period_end": "2026-06-30", "available_date": "2026-08-20",
         "observed_at": "2026-08-20T18:00:00", "disclosure_type": "formal", "total_assets": 8e8, "total_liabilities": 1e9},
        {"symbol": "600013.SH", "source": "t", "period_end": "2026-09-30", "available_date": "2026-10-10",
         "observed_at": "2026-10-10T18:00:00", "disclosure_type": "formal", "total_assets": 2e9, "total_liabilities": 1e9},
    ]), vp_b)
    atomic_write_parquet(pl.DataFrame([
        {"symbol": "600010.SH", "source": "t", "period_end": "2026-09-30", "available_date": "2026-10-10",
         "observed_at": "2026-10-10T18:00:00", "disclosure_type": "formal", "revenue": 5e8, "net_income_attributable": 1e7},
        {"symbol": "600010.SH", "source": "t", "period_end": "2025-12-31", "available_date": "2026-04-20",
         "observed_at": "2026-04-20T18:00:00", "disclosure_type": "formal", "revenue": 5e8, "net_income_attributable": 1e7},
        {"symbol": "600011.SH", "source": "t", "period_end": "2025-12-31", "available_date": "2026-04-20",
         "observed_at": "2026-04-20T18:00:00", "disclosure_type": "formal", "revenue": 5e8, "net_income_attributable": 1e7},
        {"symbol": "600012.SH", "source": "t", "period_end": "2026-09-30", "available_date": "2026-10-10",
         "observed_at": "2026-10-10T18:00:00", "disclosure_type": "formal", "revenue": 5e8, "net_income_attributable": 1e7},
        {"symbol": "600013.SH", "source": "t", "period_end": "2025-12-31", "available_date": "2026-04-20",
         "observed_at": "2026-04-20T18:00:00", "disclosure_type": "formal", "revenue": 5e8, "net_income_attributable": 1e7},
        {"symbol": "600014.SH", "source": "a", "period_end": "2025-12-31", "available_date": "2026-04-20",
         "observed_at": "2026-04-20T18:00:00", "disclosure_type": "formal", "revenue": 5e8, "net_income_attributable": 1e7},
    ]), vp_i)

    res = screen_financial_risks(tmp_path, "2026-10-15", [
        {"symbol": s, "name": s, "board": "main"} for s in ("600010.SH", "600011.SH", "600012.SH", "600013.SH", "600014.SH")
    ])
    assert res["600010.SH"]["status"] == "excluded" and res["600010.SH"]["excluded"] is True
    assert res["600011.SH"]["status"] == "unverified" and res["600011.SH"]["risk_note"] == "财务待核验"
    assert res["600012.SH"]["status"] == "unverified" and res["600012.SH"]["risk_note"] == "财务待核验"
    assert res["600013.SH"]["status"] == "passed" and res["600013.SH"]["risk_note"] is None
    assert res["600014.SH"]["status"] == "unverified"

    # prewarm_missing_financials 仅按当前财务源检查核心排雷表（含年报 income / balance_sheet）
    from zoneinfo import ZoneInfo

    from app.services import preferences

    obs = datetime(2026, 9, 1, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    fetched: list[tuple[str, str]] = []
    monkeypatch.setattr(preferences, "get_financial_provider", lambda: "t")
    monkeypatch.setattr(financial_demand, "supported_tables", lambda _c: ["metrics", "income", "balance_sheet"])
    monkeypatch.setattr(
        financial_demand, "fetch_stock",
        lambda _d, _c, sym, tbl, **_kw: fetched.append((sym, tbl)) or {"rows": 1, "reused": False},
    )
    # 600015 只有旧源 akshare 的 income，当前源为 t 时仍需补拉 income + balance_sheet
    record_versions(tmp_path, "income", pl.DataFrame([{
        "symbol": "600015.SH", "period_end": "2025-12-31", "date_basis": "source_update",
        "source_update_date": "2026-04-20", "revenue": 1e9, "net_income_attributable": 1e8,
    }]), "akshare", obs)
    # 600016 同源 t 仅有季报（缺 -12-31 年报），仍需补拉 income
    record_versions(tmp_path, "income", pl.DataFrame([{
        "symbol": "600016.SH", "period_end": "2026-06-30", "date_basis": "source_update",
        "source_update_date": "2026-08-20", "revenue": 5e8, "net_income_attributable": 5e7,
    }]), "t", obs)
    record_versions(tmp_path, "balance_sheet", pl.DataFrame([{
        "symbol": "600016.SH", "period_end": "2026-06-30", "date_basis": "source_update",
        "source_update_date": "2026-08-20", "total_assets": 1e9, "total_liabilities": 4e8,
    }]), "t", obs)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    warm = prewarm_missing_financials(repo, object(), ["600010.SH", "600011.SH", "600013.SH", "600015.SH", "600016.SH"])
    assert warm["requested"] == 3 and warm["warmed"] == 3
    assert ("600011.SH", "balance_sheet") in fetched
    assert ("600015.SH", "income") in fetched and ("600015.SH", "balance_sheet") in fetched
    assert ("600016.SH", "income") in fetched and ("600016.SH", "balance_sheet") not in fetched
    assert all(sym not in ("600010.SH", "600013.SH") for sym, _ in fetched)


def _write_15col_slice4_fixture(tmp_path):
    from app.enriched_generation import bump_enriched_generation
    from app.indicators.pipeline import ENRICHED_STORAGE_COLS, compute_indicators
    from app.services.evening_report_store import atomic_json

    cal = [(date(2026, 9, 1) + timedelta(days=i)).isoformat() for i in range(35)]
    symbols = ["600001.SH", "600002.SH", "600003.SH", "600004.SH", "300001.SZ"]
    meta_rows = [
        {"symbol": s, "name": f"标的{i}", "type": "stock", "exchange": "SZ" if s.endswith(".SZ") else "SH",
         "board": "chinext" if s.startswith("300") else "main", "security_type": "a_share",
         "is_st": False, "is_current": True, "listing_date": "2020-01-01", "as_of": cal[-1]}
        for i, s in enumerate(symbols)
    ]
    inst_path = tmp_path / "instruments" / "instruments.parquet"
    inst_path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(meta_rows).write_parquet(inst_path)
    atomic_json(tmp_path / "calendar" / "trading_days.json", {"days": cal, "start": cal[0], "end": cal[-1]})
    bump_enriched_generation(tmp_path, "stock")

    raw_rows, enr_rows, idx_rows = [], [], []
    d_prev_idx = len(cal) - 2
    for i, day_s in enumerate(cal):
        d_obj = date.fromisoformat(day_s)
        idx_rows.append({"symbol": "000001.SH", "date": d_obj, "open": 3000.0, "high": 3010.0, "low": 2990.0,
                         "close": 3000.0, "volume": 1e9, "amount": 1e11, "quote_ts": None})
        for s in symbols:
            if i < d_prev_idx - 2:
                o, h, lo, c, amt, consec = 9.9, 10.1, 9.8, 10.0, 2e8, 0
            elif i == d_prev_idx - 2:
                if s == "600002.SH":
                    o, h, lo, c, amt, consec = 9.2, 10.0, 9.1, 10.0, 3e8, 1  # 5日内首板之一，满足 relay 接力资格
                else:
                    o, h, lo, c, amt, consec = 9.9, 10.1, 9.8, 10.0, 2e8, 0
            elif i == d_prev_idx - 1:
                if s == "600001.SH":
                    o, h, lo, c, amt, consec = 10.2, 11.0, 10.1, 11.0, 5e8, 1
                else:
                    o, h, lo, c, amt, consec = 9.9, 10.1, 9.8, 10.0, 2e8, 0
            elif i == d_prev_idx:
                if s == "600001.SH":
                    o, h, lo, c, amt, consec = 11.2, 12.1, 11.1, 12.1, 6e8, 2
                elif s in ("600002.SH", "600003.SH"):
                    o, h, lo, c, amt, consec = 10.2, 11.0, 10.1, 11.0, 6e8, 1
                else:
                    o, h, lo, c, amt, consec = 10.0, 10.2, 9.9, 10.0, 2e8, 0
            else:
                if s == "600001.SH":
                    o, h, lo, c, amt, consec = 12.2, 13.31, 12.1, 13.31, 8e8, 3  # 3板总龙
                elif s in ("600002.SH", "600003.SH"):
                    # 昨日收 11.0，今日涨停价 12.10；最高触及 12.10 后炸板收 11.95（A2承接但触发一致秒板炸板分歧降C）
                    o, h, lo, c, amt, consec = 11.6, 12.1, 11.5, 11.95, 5e8, 0
                elif s == "300001.SZ":
                    # 创业板 20cm：昨日收 10.0，今日涨停价 12.00，最高触及 12.00 后炸板收 11.10
                    o, h, lo, c, amt, consec = 10.2, 12.0, 10.1, 11.1, 5e8, 0
                else:
                    o, h, lo, c, amt, consec = 10.0, 10.1, 9.9, 10.0, 2e8, 0
            raw_rows.append({"symbol": s, "date": d_obj, "open": o, "high": h, "low": lo, "close": c,
                             "volume": amt / c, "amount": amt, "quote_ts": None})
            enr_rows.append({"symbol": s, "date": d_obj, "open": o, "high": h, "low": lo, "close": c,
                             "volume": amt / c, "amount": amt, "raw_close": c, "raw_high": h, "raw_low": lo,
                             "turnover_rate": 5.0, "consecutive_limit_ups": consec, "consecutive_limit_downs": 0, "quote_ts": None})
    raw_df = pl.DataFrame(raw_rows).with_columns(pl.col("quote_ts").cast(pl.Int64))
    enr_df = (
        pl.DataFrame(enr_rows)
        .with_columns(
            pl.col("consecutive_limit_ups").cast(pl.UInt32),
            pl.col("consecutive_limit_downs").cast(pl.UInt32),
            pl.col("quote_ts").cast(pl.Int64),
        )
        .select(ENRICHED_STORAGE_COLS)
    )
    assert "signal_limit_up" not in enr_df.columns and "signal_broken_limit_up" not in enr_df.columns
    for (d_val,), part in raw_df.partition_by("date", as_dict=True).items():
        p = tmp_path / "kline_daily" / f"date={d_val}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        part.write_parquet(p)
    for (d_val,), part in enr_df.partition_by("date", as_dict=True).items():
        p = tmp_path / "kline_daily_enriched" / f"date={d_val}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        part.write_parquet(p)
    for (d_val,), part in pl.DataFrame(idx_rows).partition_by("date", as_dict=True).items():
        p = tmp_path / "kline_index_daily" / f"date={d_val}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        part.write_parquet(p)
    cached = compute_indicators(enr_df.sort("symbol", "date"), needed={"ma5", "ma10", "ma20", "bull_bear_line", "atr_14", "high_60d", "change_pct", "vol_ratio_5d"})
    return cal, symbols, raw_df, cached


def test_15col_enriched_parquet_recovers_touched_prewarm_and_climax_divergence(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.services import financial_demand
    from app.services.daily_coverage import DailyCoverage
    from app.services.evening_report_branch import _branch_micro_rhythm
    from app.services.evening_report_inputs import load_inputs, save_ready
    from app.services.evening_report_risk_screen import prewarm_missing_financials
    from app.services.limit_up_micro import collect_daily_limit_up_micro, identify_touched_limit_up

    cal, symbols, raw_df, cached = _write_15col_slice4_fixture(tmp_path)
    d_prev, d_cur = cal[-2], cal[-1]
    d_prev_obj, d_cur_obj = date.fromisoformat(d_prev), date.fromisoformat(d_cur)
    minute_df = pl.concat([
        _minute_day(d_prev, "600001.SH", 12.1, seal_at=12),
        _minute_day(d_prev, "600002.SH", 11.0, seal_at=12),
        _minute_day(d_prev, "600003.SH", 11.0, seal_at=12),
    ])

    def _get_range(start, end, *, symbols=None, columns=None):
        sub = cached.filter(pl.col("date").is_between(start, end))
        if symbols is not None:
            sub = sub.filter(pl.col("symbol").is_in(symbols))
        if columns:
            sub = sub.select("symbol", "date", *[c for c in columns if c in sub.columns])
        return sub

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_enriched_history_span=lambda: (date.fromisoformat(cal[0]), d_cur_obj),
        get_enriched_range=_get_range,
        get_minute_by_dates=lambda syms, dates: (
            minute_df.filter(pl.col("symbol").is_in(syms) & pl.col("datetime").dt.date().is_in(dates))
            if d_prev_obj in dates else pl.DataFrame()
        ),
    )

    # 1) 15 列存储不含 signal_limit_up/signal_broken_limit_up 且 get_enriched_range 无信号列时，仍准确识别封板与炸板触板股并触发财报预热
    touched_cur = identify_touched_limit_up(repo, d_cur_obj)
    assert set(touched_cur["symbol"].to_list()) == {"600001.SH", "600002.SH", "600003.SH", "300001.SZ"}
    warmed_pairs: list[tuple[str, str]] = []
    monkeypatch.setattr(financial_demand, "supported_tables", lambda _c: ["metrics", "income", "balance_sheet"])
    monkeypatch.setattr(financial_demand, "fetch_stock", lambda _d, _c, sym, tbl, **_kw: warmed_pairs.append((sym, tbl)) or {})
    warm = prewarm_missing_financials(repo, object(), sorted(set(touched_cur["symbol"].to_list())), max_batch=50)
    assert warm["requested"] == 4
    assert {sym for sym, _ in warmed_pairs} == {"600001.SH", "600002.SH", "600003.SH", "300001.SZ"}
    micro_prev = collect_daily_limit_up_micro(repo, None, d_prev_obj)
    micro_cur = collect_daily_limit_up_micro(repo, None, d_cur_obj)
    assert micro_prev["count"] == 3 and micro_prev["sealed_micro"] == 3
    assert micro_cur["count"] == 4

    # 2) save_ready + load_inputs 还原 signal_broken_limit_up 并触发 branch_climax_divergence (非总龙 A2 -> C)
    cov = DailyCoverage(d_cur_obj)
    cov.observe(raw_df.filter(pl.col("date") == d_cur_obj))
    obs = [{"kind": "concept", "id": "c1", "source": "concept", "obtained_at": f"{d_cur}T16:00:00+08:00",
            "complete": True, "symbols": symbols,
            "memberships": [{"source": "concept", "symbol": s, "sector_id": "S1", "sector_name": "主线一致"} for s in symbols]}]
    evidence = save_ready(tmp_path, d_cur_obj, cov, obs, {"phase": "rally", "state": "strong"})
    inputs = load_inputs(repo, d_cur_obj, evidence)
    cur_flags = {
        r["symbol"]: (r["signal_limit_up"], r["signal_broken_limit_up"])
        for r in inputs.prices.filter(pl.col("date") == d_cur_obj).to_dicts()
    }
    assert cur_flags["600001.SH"] == (True, False)
    assert cur_flags["600002.SH"] == (False, True)
    assert cur_flags["300001.SZ"] == (False, True)
    assert cur_flags["600004.SH"] == (False, False)

    report = build_report(inputs)
    branch = report["branches"][0]
    assert branch["micro_status"] == "available"
    assert branch["broken_rate"] == 0.75  # 600002, 600003, 300001 三只炸板 / 四只触板
    assert branch["intraday_climax_divergence"] is True
    by_sym = {r["symbol"]: r["observation"]["pool"] for r in report["records"] if r["selected"]}
    assert by_sym["600001.SH"]["id"] == "A"
    assert by_sym["600002.SH"]["id"] == "C" and by_sym["600002.SH"]["reason_code"] == "branch_climax_divergence"

    # 3) 实际缺失 signal_broken_limit_up 列时不得把 broken_rate 伪算为 0.0
    no_broken_rhythm = _branch_micro_rhythm(
        pl.DataFrame([{"sector_id": "S1", "symbol": s} for s in symbols[:4]]),
        pl.DataFrame(),
        inputs.prices.drop("signal_broken_limit_up"),
        d_cur,
        d_prev,
        inputs.limit_up_micro,
    )
    assert no_broken_rhythm["S1"]["broken_rate"] is None
    assert no_broken_rhythm["S1"]["intraday_climax_divergence"] is None
    assert no_broken_rhythm["S1"]["micro_status"] == "unavailable"


def test_refresh_selected_financials_clears_unverified_excludes_insolvent_and_degrades_on_error(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from app.services import (
        evening_report_engine,
        evening_report_jobs,
        financial_demand,
        preferences,
    )
    from app.services.pipeline_jobs import JobCancelledError

    monkeypatch.setattr(preferences, "get_financial_provider", lambda: "fuyao")
    obs_ts = datetime(2026, 9, 1, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    # 600002.SH 在旧源 akshare 有健康利润表，但当前源 fuyao 缺失，必须补拉当前源 income 并查出退市红线
    record_versions(tmp_path, "income", pl.DataFrame([{
        "symbol": "600002.SH", "period_end": "2025-12-31", "date_basis": "source_update",
        "source_update_date": "2026-04-20", "revenue": 1e9, "net_income_attributable": 1e8,
    }]), "akshare", obs_ts)
    metadata = pl.DataFrame([
        {"symbol": "600001.SH", "name": "健康股", "board": "main", "in_scope": True},
        {"symbol": "600002.SH", "name": "雷股", "board": "main", "in_scope": True},
        {"symbol": "600003.SH", "name": "替补股", "board": "main", "in_scope": True},
        {"symbol": "600099.SH", "name": "未入选股", "board": "main", "in_scope": True},
    ])
    inputs = SimpleNamespace(
        trade_date="2026-10-20",
        metadata=metadata,
        financial_risks={
            s: {"status": "unverified", "excluded": False, "reason": None, "risk_note": "财务待核验"}
            for s in ("600001.SH", "600002.SH", "600003.SH", "600099.SH")
        },
    )
    build_calls = 0

    def fake_build(inp, cancel_check=None):
        nonlocal build_calls
        build_calls += 1
        pool = [s for s in ("600001.SH", "600002.SH", "600003.SH") if not (inp.financial_risks.get(s) or {}).get("excluded")]
        selected = pool[:2]
        return {
            "selected": selected,
            "records": [{"symbol": s, "selected": True, "financial_risk": inp.financial_risks.get(s)} for s in selected],
        }

    fetched: list[tuple[str, str]] = []

    def fake_fetch(data_dir, _cap, sym, tbl, **_kw):
        fetched.append((sym, tbl))
        if tbl == "income":
            rev, ni = (2e8, -5e7) if sym == "600002.SH" else (1e9, 1e8)
            record_versions(data_dir, "income", pl.DataFrame([{
                "symbol": sym, "period_end": "2025-12-31", "date_basis": "source_update",
                "source_update_date": "2026-04-20", "revenue": rev, "net_income_attributable": ni,
            }]), "fuyao", obs_ts)
        elif tbl == "balance_sheet":
            record_versions(data_dir, "balance_sheet", pl.DataFrame([{
                "symbol": sym, "period_end": "2026-06-30", "date_basis": "source_update",
                "source_update_date": "2026-08-25", "total_assets": 1e9, "total_liabilities": 4e8,
            }]), "fuyao", obs_ts)
        return {"rows": 1, "reused": False}

    monkeypatch.setattr(evening_report_engine, "build_report", fake_build)
    monkeypatch.setattr(financial_demand, "supported_tables", lambda _c: ["metrics", "income", "balance_sheet"])
    monkeypatch.setattr(financial_demand, "fetch_stock", fake_fetch)

    initial = fake_build(inputs)
    assert initial["selected"] == ["600001.SH", "600002.SH"]

    progress_events: list[tuple[str, int, str]] = []
    final = evening_report_jobs._refresh_selected_financials(
        repo, object(), inputs, initial,
        lambda stage, pct, msg, **_kw: progress_events.append((stage, pct, msg)),
        lambda: None,
    )
    # 1) 仅补拉入选股与替补股的当前源 income/balance_sheet，不拉未入选股和 metrics
    assert all(sym != "600099.SH" for sym, _ in fetched)
    assert ("600002.SH", "income") in fetched
    assert all(tbl in ("income", "balance_sheet") for _, tbl in fetched)
    assert final["selected"] == ["600001.SH", "600003.SH"]
    assert all(inputs.financial_risks[s]["status"] == "passed" and inputs.financial_risks[s]["risk_note"] is None for s in final["selected"])
    assert inputs.financial_risks["600002.SH"]["excluded"] is True
    # 2) 补拉进度提示保持 65%，不被 20% 覆盖
    assert progress_events and all(pct == 65 and "补采" in msg for _, pct, msg in progress_events)

    # 3) capset=None 直接跳过，不触发补拉或重算
    calls_before = build_calls
    skipped = evening_report_jobs._refresh_selected_financials(repo, None, inputs, final, lambda *_a, **_k: None, lambda: None)
    assert skipped is final and build_calls == calls_before

    # 4) fetch_stock 返回空行(rows=0)时 warmed=0，不触发冗余 build_report 重算；单表失败不阻断同批其他表
    empty_inputs = SimpleNamespace(
        trade_date="2026-10-20",
        metadata=pl.DataFrame([
            {"symbol": "600088.SH", "name": "无财报股", "board": "main", "in_scope": True},
            {"symbol": "600089.SH", "name": "单表报错股", "board": "main", "in_scope": True},
        ]),
        financial_risks={
            "600088.SH": {"status": "unverified", "excluded": False, "reason": None, "risk_note": "财务待核验"},
            "600089.SH": {"status": "unverified", "excluded": False, "reason": None, "risk_note": "财务待核验"},
        },
    )
    seen_empty: list[tuple[str, str]] = []

    def partial_empty(_d, _c, sym, tbl, **_kw):
        seen_empty.append((sym, tbl))
        if sym == "600089.SH" and tbl == "income":
            raise RuntimeError("single table timeout")
        return {"rows": 0, "reused": False}

    monkeypatch.setattr(financial_demand, "fetch_stock", partial_empty)
    calls_before = build_calls
    res_empty = evening_report_jobs._refresh_selected_financials(
        repo, object(), empty_inputs, {"selected": ["600088.SH", "600089.SH"], "records": []},
        lambda *_a, **_k: None, lambda: None,
    )
    assert res_empty["selected"] == ["600088.SH", "600089.SH"]
    assert ("600089.SH", "balance_sheet") in seen_empty
    assert build_calls == calls_before

    # 5) JobCancelledError 必须向上传播，不被降级吞掉
    def cancel_progress(*_a, **_k):
        raise JobCancelledError("cancelled")

    with pytest.raises(JobCancelledError):
        evening_report_jobs._refresh_selected_financials(
            repo, object(), empty_inputs, {"selected": ["600088.SH"], "records": []},
            cancel_progress, lambda: None,
        )

    # 6) 联网异常时软降级，原样返回不阻塞发布
    monkeypatch.setattr(financial_demand, "supported_tables", lambda _c: (_ for _ in ()).throw(RuntimeError("network down")))
    degraded = evening_report_jobs._refresh_selected_financials(
        repo, object(), empty_inputs, {"selected": ["600088.SH"], "records": []},
        lambda *_a, **_k: None, lambda: None,
    )
    assert degraded["selected"] == ["600088.SH"]
