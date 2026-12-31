"""Slice 5 盘中时点槽（09:25 盘前网关 + 14:30 尾盘窗口）与模拟盘晚报跟单测试。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import evening_report as evening_report_api
from app.api import paper as paper_api
from app.config import settings
from app.market_time import CN_TZ
from app.parquet import ENRICHED_STORAGE_SCHEMA
from app.services import (
    auction_board,
    auction_quotes,
    auth,
    evening_report_intraday,
    evening_report_monitor,
    market_eye,
)
from app.services.evening_report_store import EveningReportStore, atomic_json
from app.services.user_context import UserContext, user_scope
from app.strategy import monitor_rules, paper, paper_auto
from app.tickflow.repository import DataStore, KlineRepository


def _seed_calendar(root: Path, days: list[str] | None = None) -> list[str]:
    cal_days = days or ["2026-11-02", "2026-11-03", "2026-11-04"]
    atomic_json(
        root / "calendar" / "trading_days.json",
        {"start": cal_days[0], "end": cal_days[-1], "days": cal_days},
    )
    return cal_days


def _write_enriched_partitions(root: Path, rows_by_day: dict[str, list[dict]]) -> KlineRepository:
    for day_str, rows in rows_by_day.items():
        day_d = date.fromisoformat(day_str)
        norm = []
        for r in rows:
            c = float(r.get("close", r.get("raw_close", 10.0)))
            rc = float(r.get("raw_close", c))
            rh = float(r.get("raw_high", rc))
            rl = float(r.get("raw_low", rc))
            norm.append({
                "symbol": r["symbol"],
                "date": day_d,
                "open": float(r.get("open", c)),
                "high": float(r.get("high", c)),
                "low": float(r.get("low", c)),
                "close": c,
                "volume": float(r.get("volume", 1_000_000.0)),
                "amount": float(r.get("amount", 1.5e8)),
                "raw_close": rc,
                "raw_high": rh,
                "raw_low": rl,
                "turnover_rate": float(r.get("turnover_rate", 5.0)),
                "consecutive_limit_ups": int(r.get("consecutive_limit_ups", 0)),
                "consecutive_limit_downs": int(r.get("consecutive_limit_downs", 0)),
                "quote_ts": r.get("quote_ts"),
            })
        part = root / "kline_daily_enriched" / f"date={day_str}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(norm, schema=ENRICHED_STORAGE_SCHEMA).write_parquet(part)
    return KlineRepository(DataStore(root))


def _write_instruments(root: Path, rows: list[dict]) -> None:
    part = root / "instruments" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(part)


def _sample_report() -> dict:
    return {
        "trade_date": "2026-11-02",
        "next_trade_date": "2026-11-03",
        "version": "a" * 32,
        "mindset_decision": {"pre_ok": True, "position_cap": 0.6, "no_open": False, "cycle_tier": "ignite_repair"},
        "records": [
            {
                "symbol": "000001.SZ", "name": "龙一", "selected": True,
                "observation": {
                    "pool": {"id": "A"},
                    "primary_branch": {"name": "算力"},
                    "next_day_plan": {"support_price": 10.0, "stop_price": 9.6},
                },
            },
            {
                "symbol": "000002.SZ", "name": "中军", "selected": True,
                "observation": {
                    "pool": {"id": "B"},
                    "primary_branch": {"name": "算力"},
                    "next_day_plan": {"support_price": 20.0, "stop_price": 19.0},
                },
            },
            {
                "symbol": "300001.SZ", "name": "慢爬T0", "selected": True,
                "observation": {
                    "pool": {"id": "S"},
                    "slow_climb": {"grade": "T0"},
                    "next_day_plan": {"support_price": 30.0, "stop_price": 28.5},
                },
            },
            {
                "symbol": "300002.SZ", "name": "慢爬T1", "selected": True,
                "observation": {
                    "pool": {"id": "S"},
                    "slow_climb": {"grade": "T1"},
                    "next_day_plan": {"support_price": 15.0, "stop_price": 14.0},
                },
            },
        ],
    }


def test_0925_pre_ok_false_suspends_attack_preserves_stops_and_manual_off(tmp_path: Path):
    prev_lu_syms = [f"6000{i:02d}.SH" for i in range(12)]
    enriched_rows = [
        {"symbol": sym, "raw_close": 10.0, "consecutive_limit_ups": 1}
        for sym in prev_lu_syms
    ] + [{"symbol": "600099.SH", "raw_close": 10.0, "consecutive_limit_ups": 1}]  # ST 应被剔除
    inst_rows = [
        {"symbol": sym, "name": f"涨停{i}", "is_st": False} for i, sym in enumerate(prev_lu_syms)
    ] + [{"symbol": "600099.SH", "name": "*ST退市", "is_st": True}]
    auction_rows = [
        {"symbol": sym, "name": f"涨停{i}", "prev_close": 10.0,
         "auction_price": 9.0 if i < 5 else 9.4, "open_gap_pct": -0.10 if i < 5 else -0.06, "auction_vol_ratio": 1.2}
        for i, sym in enumerate(prev_lu_syms)
    ] + [
        {"symbol": "600099.SH", "name": "*ST退市", "prev_close": 10.0, "auction_price": 9.5, "open_gap_pct": -0.05, "auction_vol_ratio": 1.0},
        {"symbol": "000001.SZ", "name": "龙一", "prev_close": 10.0, "auction_price": 10.1, "open_gap_pct": 0.01, "auction_vol_ratio": 1.5},
        {"symbol": "000002.SZ", "name": "中军", "prev_close": 20.0, "auction_price": 21.0, "open_gap_pct": 0.05, "auction_vol_ratio": 2.0},
        {"symbol": "300001.SZ", "name": "慢爬T0", "prev_close": 30.0, "auction_price": 28.0, "open_gap_pct": -0.0667, "auction_vol_ratio": 1.0},
    ]

    # 使用真实 AuthStore（隔离 root_a / root_b），不猴补 auth.get_store 避免污染 user_deletion
    root_a, root_b = tmp_path / "admin_a", tmp_path / "admin_b"
    admin_a = auth.AuthStore(root_a).bootstrap("admin_a", "password12345")
    admin_b = auth.AuthStore(root_b).bootstrap("admin_b", "password12345")
    report = _sample_report()

    for root in (root_a, root_b):
        _seed_calendar(root)
        _write_instruments(root, inst_rows)
        _write_enriched_partitions(root, {"2026-11-02": enriched_rows})
        assert evening_report_monitor.sync_after_publication(root, report)

    with user_scope(UserContext(admin_b["id"], "admin", root_b)):
        rules_b = {r["id"]: r for r in monitor_rules.load_all(root_b)}
        manual_rule = monitor_rules.normalize({**rules_b["evening_a_attack"], "enabled": False})
        manual_rule.pop("paused_reason", None)
        monitor_rules.save_one(root_b, manual_rule)

    doc = evening_report_intraday.build_0925_slot(
        KlineRepository(DataStore(root_a)), date(2026, 11, 3), pl.DataFrame(auction_rows),
        index_quotes={"sh_gap": -0.02, "cyb_gap": -0.025}, report=report, send_brief=False,
    )
    evening_report_intraday.build_0925_slot(
        KlineRepository(DataStore(root_b)), date(2026, 11, 3), pl.DataFrame(auction_rows),
        index_quotes={"sh_gap": -0.02, "cyb_gap": -0.025}, report=report, send_brief=False,
    )

    assert doc["market_eye"]["sentiment"]["prev_lu_valid"] == 12
    assert doc["decision"]["pre_ok"] is False
    assert doc["decision"]["position_cap"] == 0.0
    assert doc["payload"]["monitor_suspended"] is True
    assert market_eye.load_snapshot(root_a, "2026-11-03", "0925") is not None
    assert evening_report_intraday.load_intraday_slot(root_a, "2026-11-03", "0925") is not None
    grades = {item["symbol"]: item["action"] for item in doc["payload"]["items"]}
    assert grades == {"000001.SZ": "qualified", "000002.SZ": "chase_guard", "300001.SZ": "abandon"}

    with user_scope(UserContext(admin_a["id"], "admin", root_a)):
        rules_a = {r["id"]: r for r in monitor_rules.load_all(root_a)}
        assert rules_a["evening_a_attack"]["enabled"] is False
        assert "熔断" in (rules_a["evening_a_attack"].get("paused_reason") or "")
        stop_rules = [r for rid, r in rules_a.items() if rid.startswith("evening_stop_")]
        assert len(stop_rules) == 3 and all(r["enabled"] is True for r in stop_rules)

    with user_scope(UserContext(admin_b["id"], "admin", root_b)):
        rules_b_after = {r["id"]: r for r in monitor_rules.load_all(root_b)}
        assert rules_b_after["evening_a_attack"]["enabled"] is False
        assert not rules_b_after["evening_a_attack"].get("paused_reason")


def _trade_days_ending(end_day: str, count: int) -> list[str]:
    cur = date.fromisoformat(end_day)
    out: list[str] = []
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur -= timedelta(days=1)
    return list(reversed(out))


def test_1430_slot_physical_isolation_and_readonly_api(tmp_path: Path):
    cal_days = _trade_days_ending("2026-11-03", 25)
    _seed_calendar(tmp_path, cal_days)
    prev_day = cal_days[-2]
    market_eye.save_snapshot(tmp_path, {
        "version": market_eye.VERSION, "trade_date": prev_day, "slot": "close",
        "breadth": {"state": "strong"},
        "sentiment": {"phase": "rally", "loss_effect_trend": "stable"},
        "index_waves": {},
    })

    syms = ["300010.SZ", *[f"6001{i:02d}.SH" for i in range(10)]]
    _write_instruments(tmp_path, [{"symbol": s, "name": "创首板" if i == 0 else f"主涨停{i}", "is_st": False} for i, s in enumerate(syms)])
    rows_by_day: dict[str, list[dict]] = {}
    for d in cal_days[:-2]:
        rows_by_day[d] = [
            {"symbol": s, "close": 10.0, "raw_close": 10.0, "raw_high": 10.2, "raw_low": 9.8,
             "volume": 1_000_000.0, "amount": 1.6e8, "consecutive_limit_ups": 0}
            for s in syms
        ]
    rows_by_day[prev_day] = [
        {"symbol": "300010.SZ", "close": 12.0, "raw_close": 12.0, "raw_high": 12.0, "raw_low": 10.8,
         "volume": 3_000_000.0, "amount": 4.0e8, "consecutive_limit_ups": 1},
        *[{"symbol": f"6001{i:02d}.SH", "close": 11.0, "raw_close": 11.0, "raw_high": 11.0, "raw_low": 10.2,
           "volume": 1_500_000.0, "amount": 2.0e8, "consecutive_limit_ups": 1}
          for i in range(10)],
    ]
    repo = _write_enriched_partitions(tmp_path, rows_by_day)

    app = FastAPI()
    app.include_router(evening_report_api.router)
    app.state.repo = repo
    client = TestClient(app)

    # 落盘前：只读接口返回 waiting，且不会创建任何文件
    resp_wait = client.get("/api/evening-report/intraday-slot", params={"date": "2026-11-03", "slot": "1430"})
    assert resp_wait.status_code == 200
    assert resp_wait.json()["status"] == "waiting"
    assert not evening_report_intraday.intraday_slot_path(tmp_path, "2026-11-03", "1430").exists()

    # 真实 enriched_today 无 vwap 列：通过 amount(元) / (volume(手) * 100) 计算实时 VWAP
    live_rows = [
        {
            "symbol": "300010.SZ", "prev_close": 12.0,
            "raw_close": 12.2, "close": 12.2, "raw_high": 12.5, "high": 12.5,
            "raw_low": 11.9, "low": 11.9, "ma5": 11.95, "ma20": 11.0,
            "volume": 2_000_000.0, "amount": 12.15 * 2_000_000.0 * 100.0,
        },
        {
            "symbol": "000002.SZ", "prev_close": 20.0,
            "raw_close": 20.1, "close": 20.1, "raw_high": 20.3, "high": 20.3,
            "raw_low": 19.6, "low": 19.6, "ma5": 20.0, "ma20": 19.0,
            "volume": 500_000.0, "amount": 20.0 * 500_000.0 * 100.0,
        },
        {
            "symbol": "300001.SZ", "prev_close": 30.0,
            "raw_close": 30.2, "close": 30.2, "raw_high": 30.5, "high": 30.5,
            "raw_low": 29.5, "low": 29.5, "ma5": 30.0, "ma20": 28.0,
            "volume": 400_000.0, "amount": 30.1 * 400_000.0 * 100.0,
        },
    ] + [
        {
            "symbol": f"6001{i:02d}.SH", "prev_close": 11.0,
            "raw_close": 11.2, "close": 11.2, "raw_high": 11.4, "high": 11.4,
            "raw_low": 10.9, "low": 10.9, "ma5": 10.5, "ma20": 10.0,
            "volume": 1_000_000.0, "amount": 11.1 * 1_000_000.0 * 100.0,
        }
        for i in range(10)
    ]
    doc = evening_report_intraday.build_1430_slot(
        repo, None, date(2026, 11, 3), live_frame=pl.DataFrame(live_rows), report=_sample_report(), send_brief=False,
    )
    assert doc is not None and doc["payload"]["open_allowed"] is True
    gem = doc["payload"]["gem_washout_candidates"]
    assert [c["symbol"] for c in gem] == ["300010.SZ"]
    assert gem[0]["name"] == "创首板" and gem[0]["vwap_checked"] is True and gem[0]["vwap"] == 12.15
    assert {c["symbol"] for c in doc["payload"]["pullback_candidates"]} == {"000002.SZ", "300001.SZ"}

    assert EveningReportStore(tmp_path).has_original("2026-11-03") is False
    assert not (tmp_path / "evening_report" / "reports").exists()
    body = client.get("/api/evening-report/intraday-slot", params={"date": "2026-11-03", "slot": "1430"}).json()
    assert body["status"] == "ready" and body["market_eye"]["slot"] == "1430" and body["payload"]["summary"]["gem_washout_count"] == 1


def test_paper_auto_evening_plan_cap_and_pre_ok_gate(tmp_path: Path):
    _seed_calendar(tmp_path)
    owner = UserContext("c" * 32, "admin", tmp_path)
    with user_scope(owner):
        paper.create_account(tmp_path, initial_cash=100_000.0, account_id="ev_acc", name="晚报跟单")
        rule = paper_auto.create_auto_rule(
            tmp_path,
            {
                "name": "晚报自动跟单",
                "match_kind": "evening_plan",
                "match_id": "all",
                "side": "auto",
                "size_mode": "evening_cap",
                "size_value": 15.0,
                "order_type": "next_open",
                "cooldown_days": 1,
            },
            account_id="ev_acc",
        )
        report = _sample_report()
        prices = {"000001.SZ": 10.0, "000002.SZ": 20.0, "300001.SZ": 30.0, "300002.SZ": 15.0}
        # 构造 5m 触发特征帧：A 池弱转强 + B / S(T0) 5m 右侧企稳
        am_dt = [datetime(2026, 11, 3, 9, 30) + timedelta(minutes=i) for i in range(6)]
        attack_feats = pl.DataFrame({
            "symbol": ["000001.SZ"] * 6, "datetime": am_dt,
            "price": [10.0] * 6, "vwap": [9.95] * 6,
            "vol_ratio_5m_today": [1.0, 1.0, 1.0, 1.0, 2.5, 2.5],
            "pct_vs_prev_close": [0.01] * 6,
        })
        dip_b_feats = pl.DataFrame({
            "symbol": ["000002.SZ"] * 6, "datetime": am_dt,
            "price": [20.0] * 6, "vwap": [19.9] * 6, "day_low": [19.8] * 6, "ret_5m": [0.005] * 6,
        })
        dip_s_feats = pl.DataFrame({
            "symbol": ["300001.SZ"] * 6, "datetime": am_dt,
            "price": [30.0] * 6, "vwap": [29.9] * 6, "day_low": [29.8] * 6, "ret_5m": [0.004] * 6,
        })
        frames = {"000001.SZ": attack_feats, "000002.SZ": dip_b_feats, "300001.SZ": dip_s_feats}
        morning_now = datetime(2026, 11, 3, 9, 36, tzinfo=CN_TZ)

        # 1. pre_ok=False 熔断时必须 0 下单
        blocked = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path,
            date(2026, 11, 3),
            prices,
            feature_frames=frames,
            now=morning_now,
            slot_0925={"previous_trade_date": "2026-11-02", "decision": {"pre_ok": False, "position_cap": 0.0, "no_open": True}},
            report=report,
            account_ids=["ev_acc"],
        )
        assert blocked == []

        # 2. pre_ok=True, position_cap=0.40, 3 只可交易标的（自动跳过 S(T1)）
        # 单票上限 = min(100000*0.15, 100000*0.40/3) = 13333.33 -> 100 股向下取整，且强制 market 单并当轮撮合
        evs = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path,
            date(2026, 11, 3),
            prices,
            feature_frames=frames,
            now=morning_now,
            slot_0925={"previous_trade_date": "2026-11-02", "decision": {"pre_ok": True, "position_cap": 0.40, "no_open": False}, "payload": {"items": []}},
            report=report,
            account_ids=["ev_acc"],
        )
        orders = paper.load_orders(tmp_path, "ev_acc")
        by_sym = {o["symbol"]: o["qty"] for o in orders}
        assert set(by_sym) == {"000001.SZ", "000002.SZ", "300001.SZ"}  # 300002.SZ (S T1) 不参与跟单
        assert by_sym["000001.SZ"] == 1300  # floor(13333.33 / 10 / 100) * 100
        assert by_sym["000002.SZ"] == 600   # floor(13333.33 / 20 / 100) * 100
        assert by_sym["300001.SZ"] == 400   # floor(13333.33 / 30 / 100) * 100
        assert all(o["order_type"] == "market" and o["status"] == "filled" for o in orders)
        assert all(o["source"] == f"auto:{rule['id']}" for o in orders)
        assert any(e["type"] == "fill" for e in evs)

        # 3. 当日买入受 T+1 冻结不可卖：现价破止损仍不产生卖单
        same_day_stop = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path,
            date(2026, 11, 3),
            {**prices, "000001.SZ": 9.5},
            feature_frames=frames,
            now=datetime(2026, 11, 3, 10, 30, tzinfo=CN_TZ),
            slot_0925={"previous_trade_date": "2026-11-02", "decision": {"pre_ok": False, "position_cap": 0.0, "no_open": True}},
            report=report,
            account_ids=["ev_acc"],
        )
        assert same_day_stop == []

        # 4. 次日（T+1 解冻）跌破 evening_stop_price=9.60 且未封跌停：自动全平 market 卖单并当轮立即成交
        next_day_stop = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path,
            date(2026, 11, 4),
            {"000001.SZ": 9.5},
            now=datetime(2026, 11, 4, 10, 0, tzinfo=CN_TZ),
            slot_0925={"previous_trade_date": "2026-11-03", "decision": {"pre_ok": False, "position_cap": 0.0, "no_open": True}},
            report={"records": []},
            prev_close_map={"000001.SZ": 10.0},
            account_ids=["ev_acc"],
        )
        sell_orders = [o for o in paper.load_orders(tmp_path, "ev_acc") if o["side"] == "sell"]
        assert len(sell_orders) == 1
        assert sell_orders[0]["qty"] == 1300
        assert sell_orders[0]["order_type"] == "market"
        assert sell_orders[0]["status"] == "filled"
        assert any(e["type"] == "fill" and e["side"] == "sell" for e in next_day_stop)
        pos_after = paper.load_positions(tmp_path, "ev_acc")["000001.SZ"]
        assert pos_after["qty"] == 0 and pos_after["evening_stop_price"] is None


def test_0925_auction_reads_next_day_headroom_contract():
    row = {
        "symbol": "603232.SH",
        "name": "格尔软件",
        "selected": True,
        "observation": {
            "board": "main",
            "pool": {"id": "A"},
            "next_day_plan": {"support_price": 21.0, "stop_price": 20.4},
            "abnormal_move": {
                "next_day_headroom": {
                    "status": "known",
                    "d1_limit_triggers_severe": False,
                    "severe_headroom_pct": 0.045,
                    "binding_window": "10d",
                },
            },
        },
    }
    # 竞价高开 +2.8%，吃掉剩余异动空间（0.045 - 0.028 = 0.017 <= 0.02），应触发异动预警
    graded = evening_report_intraday._grade_plan_auction(
        row,
        {"auction_price": 21.9, "open_gap_pct": 0.028, "auction_vol_ratio": 1.6},
        date(2026, 12, 8),
    )
    assert graded["action"] == "caution"
    assert graded["grade"] == "竞价触碰异动预警"


def test_regime_detect_stale_backfills_missing_tail_sentiment(tmp_path: Path):
    from app.services import regime_builder

    # 新 schema 下仅首日尾险字段为空、次日完整：应仅回填首日而不重复重算次日
    old = pl.DataFrame({
        "date": [date(2026, 12, 3), date(2026, 12, 4)],
        "method_version": [regime_builder.VERSION, regime_builder.VERSION],
        "exclude_st": [True, True],
        "is_complete_day": [True, True],
        "previous_limit_up_valid": [30, 35],
        "prev_lu_red_rate": [None, 0.6],
        "prev_lu_big_loss_rate": [None, 0.1],
        "nuclear_button_count": [None, 1],
        "nuclear_ge3_ratio": [None, 0.5],
        "low_board_seal_rate": [None, 0.8],
        "low_board_touched_count": [None, 8],
    })
    p = regime_builder.regime_path(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    old.write_parquet(p)
    (tmp_path / "kline_daily_enriched").mkdir(parents=True, exist_ok=True)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    stale = regime_builder.detect_stale_dates(tmp_path, repo)
    assert date(2026, 12, 3) in stale
    assert date(2026, 12, 4) not in stale


def test_regime_detect_stale_marks_legacy_schema_without_high_low_switch_cols(tmp_path: Path):
    from app.services import regime_builder

    # 缺少 nuclear_ge3_ratio / low_board_seal_rate / low_board_touched_count 的旧 schema 必须整体判过期回填
    legacy = pl.DataFrame({
        "date": [date(2026, 12, 3), date(2026, 12, 4)],
        "method_version": [regime_builder.VERSION, regime_builder.VERSION],
        "exclude_st": [True, True],
        "is_complete_day": [True, True],
        "previous_limit_up_valid": [30, 35],
        "prev_lu_red_rate": [0.5, 0.6],
        "prev_lu_big_loss_rate": [0.15, 0.1],
        "nuclear_button_count": [0, 1],
    })
    p = regime_builder.regime_path(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_parquet(p)
    (tmp_path / "kline_daily_enriched").mkdir(parents=True, exist_ok=True)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    stale = regime_builder.detect_stale_dates(tmp_path, repo)
    assert stale == [date(2026, 12, 3), date(2026, 12, 4)]


def test_no_open_pool_reason_preserves_specific_circuit_breaker():
    from app.services import evening_report_tracks

    rec = {
        "symbol": "603232.SH",
        "name": "格尔软件",
        "observation": {
            "board": "main",
            "niche": {"id": "dragon"},
            "values": {"raw_close": 21.3, "close": 21.3, "raw_high": 22.0, "raw_low": 20.5},
            "abnormal_move": {},
        },
    }
    route = {
        "tier": "no_open",
        "no_open": True,
        "reason": "核按钮扩散触发熔断",
        "pools": {"A": [], "B": [], "C": True},
        "a_min_grade": "A2",
    }
    evening_report_tracks.assign_pools([rec], route, None, "2026-12-07")
    assert rec["observation"]["pool"]["id"] == "C"
    assert rec["observation"]["pool"]["reason_code"] == "regime_no_open"
    assert rec["observation"]["pool"]["reason"] == "核按钮扩散触发熔断"


def test_a_pool_t_board_stop_price_keeps_buffer():
    from app.services import evening_report_tracks

    # T字涨停板：raw_open == raw_close == 22.36，且多空线位于 19.0（低于 4% 兜底）
    rec_t = {
        "symbol": "000158.SZ",
        "observation": {
            "board": "main",
            "pool": {"id": "A"},
            "attack": {"position": "promotion"},
            "values": {
                "raw_open": 22.36, "raw_close": 22.36, "close": 22.36,
                "limit_up_price": 22.36, "bull_bear_line": 19.0,
            },
        },
    }
    plan_t = evening_report_tracks.next_day_plan(rec_t)
    assert plan_t is not None
    assert plan_t["stop_price"] <= 22.36 * 0.985
    assert abs(plan_t["stop_price"] - 22.36 * 0.96) < 1e-6
    assert plan_t["stop_basis"] == "4%兜底"

    # 正常大阳线（实体开收差 > 1%）：仍保留突破阳线实体中位止损
    rec_norm = {
        "symbol": "002642.SZ",
        "observation": {
            "board": "main",
            "pool": {"id": "A"},
            "attack": {"position": "promotion"},
            "values": {
                "raw_open": 12.00, "raw_close": 12.60, "close": 12.60,
                "limit_up_price": 12.60, "bull_bear_line": 10.5,
            },
        },
    }
    plan_norm = evening_report_tracks.next_day_plan(rec_norm)
    assert plan_norm is not None
    assert abs(plan_norm["stop_price"] - 12.30) < 1e-6
    assert plan_norm["stop_basis"] == "突破阳线实体中位"


def test_0925_circuit_breakers_and_auction_board_index_collection(tmp_path: Path, monkeypatch):
    from app.services import preferences

    cal_days = _trade_days_ending("2026-11-04", 5)
    d_m3, d_m2, d_m1, day_str = cal_days[1], cal_days[2], cal_days[3], cal_days[4]
    day = date.fromisoformat(day_str)
    prev_syms = [f"6002{i:02d}.SH" for i in range(10)]
    inst_rows = [{"symbol": s, "name": f"标的{i}", "is_st": False} for i, s in enumerate([*prev_syms, "600999.SH", "300999.SZ"])]

    # 1) 条件①：D-1 10只涨停(2只跌停) + D-3 二板未在D-1涨停的600999.SH 跌停(共3? 改3只D-1+1只D-3=4核按钮)
    # 同时验证 300999.SZ(D-2二板) 竞价-10% 不误算核按钮（创业板20%跌停）
    rows_by_day = {
        d_m3: [{"symbol": "600999.SH", "raw_close": 12.0, "consecutive_limit_ups": 2}],
        d_m2: [{"symbol": "300999.SZ", "raw_close": 14.0, "consecutive_limit_ups": 2}],
        d_m1: [{"symbol": s, "raw_close": 10.0, "consecutive_limit_ups": 1} for s in prev_syms],
    }
    root1 = tmp_path / "cond1"
    _seed_calendar(root1, cal_days)
    _write_instruments(root1, inst_rows)
    repo1 = _write_enriched_partitions(root1, rows_by_day)
    auc1 = [
        {"symbol": s, "prev_close": 10.0, "auction_price": 9.0 if i < 3 else 10.1,
         "open_gap_pct": -0.10 if i < 3 else 0.01}
        for i, s in enumerate(prev_syms)
    ] + [
        {"symbol": "600999.SH", "prev_close": 12.0, "auction_price": 10.8, "open_gap_pct": -0.10},
        {"symbol": "300999.SZ", "prev_close": 14.0, "auction_price": 12.6, "open_gap_pct": -0.10},
    ]
    doc1 = evening_report_intraday.build_0925_slot(
        repo1, day, pl.DataFrame(auc1), index_quotes={"sh_gap": 0.002, "cyb_gap": 0.003}, report={"records": []}, send_brief=False,
    )
    assert doc1["market_eye"]["sentiment"]["nuclear_button_count"] == 4
    assert doc1["market_eye"]["sentiment"]["limit_down"] == 4
    # v5: 核按钮改连续扣仓（不再硬熔断 pre_ok），且 r>=10% 时降 A 池至 A1、关接力、低于15%防碎仓归零仍保 pre_ok=True
    assert doc1["decision"]["pre_ok"] is True
    assert doc1["decision"]["a_min_grade"] == "A1"
    assert "relay" not in doc1["decision"]["open_tracks"]["mainline_A"]
    assert doc1["decision"]["position_cap"] == 0.0
    assert doc1["decision"]["no_open"] is True

    # 2) 条件②：0个核按钮但红盘率 < 0.35 且大面率 >= 0.25
    root2 = tmp_path / "cond2"
    _seed_calendar(root2, cal_days)
    _write_instruments(root2, inst_rows)
    repo2 = _write_enriched_partitions(root2, {d_m1: rows_by_day[d_m1]})
    auc2 = [
        {"symbol": s, "prev_close": 10.0, "auction_price": 9.2 if i < 3 else (9.8 if i < 8 else 10.1),
         "open_gap_pct": -0.08 if i < 3 else (-0.02 if i < 8 else 0.01)}
        for i, s in enumerate(prev_syms)
    ]
    doc2 = evening_report_intraday.build_0925_slot(
        repo2, day, pl.DataFrame(auc2), index_quotes={"sh_gap": 0.001, "cyb_gap": 0.002}, report={"records": []}, send_brief=False,
    )
    assert doc2["market_eye"]["sentiment"]["nuclear_button_count"] == 0
    assert doc2["decision"]["pre_ok"] is False
    assert "昨涨停低红盘且高大面触发熔断" in doc2["decision"]["pre_ok_reasons"]

    # 3) 条件③：通过 auction_board.collect(repo) 端到端采集指数竞价并传入 build_0925_slot (tickflow + custom + 失败降级)
    now_dt = datetime.combine(day, time(9, 26), tzinfo=CN_TZ)
    ts_ms = int(now_dt.timestamp() * 1000)
    monkeypatch.setattr(auction_board, "cn_now", lambda: now_dt)
    monkeypatch.setattr(evening_report_intraday, "cn_now", lambda: now_dt)
    stock_quotes = [
        {"symbol": s, "open": 9.85, "prev_close": 10.0, "volume": 100, "amount": 98500.0, "timestamp": ts_ms}
        for s in prev_syms
    ]
    idx_quotes = [
        {"symbol": "000001.SH", "open": 2940.0, "prev_close": 3000.0, "timestamp": ts_ms},  # -2.0%
        {"symbol": "399006.SZ", "open": 1960.0, "prev_close": 2000.0, "timestamp": ts_ms},  # -2.0%
    ]
    for mode, src in (("tickflow", "tickflow"), ("custom", "fuyao")):
        r_i = tmp_path / f"collect_{mode}"
        _seed_calendar(r_i, cal_days)
        _write_instruments(r_i, inst_rows)
        repo_i = _write_enriched_partitions(r_i, {d_m1: rows_by_day[d_m1]})
        monkeypatch.setattr(preferences, "_path", lambda p=r_i: p / "preferences.json")
        preferences._invalidate_cache()
        monkeypatch.setattr(auction_quotes, "realtime_route", lambda s=src: (s, True))
        monkeypatch.setattr(auction_quotes, "fetch_quotes", lambda _s: stock_quotes)
        if mode == "tickflow":
            monkeypatch.setattr(auction_quotes, "get_provider", lambda _s: SimpleNamespace(get_realtime=lambda symbols=None: pl.DataFrame(idx_quotes)))
        else:
            monkeypatch.setattr(auction_quotes.custom, "is_custom_provider", lambda s: s == "fuyao")
            monkeypatch.setattr(auction_quotes.custom, "get_provider", lambda _s: SimpleNamespace(get_realtime_indices=lambda _syms: idx_quotes))
        auction_board.collect(repo_i)
        slot_doc = evening_report_intraday.load_intraday_slot(r_i, day_str, "0925")
        assert slot_doc is not None and slot_doc["decision"]["pre_ok"] is False
        assert slot_doc["market_eye"]["auction"]["sh_gap"] == pytest.approx(-0.02)
        assert slot_doc["market_eye"]["auction"]["cyb_gap"] == pytest.approx(-0.02)
        assert "09:25 双指数深幅低开且昨涨停负溢价熔断" in slot_doc["decision"]["pre_ok_reasons"]

    # 指数补拉失败时优雅降级为 None，不阻断竞价板落盘
    r_fail = tmp_path / "collect_fail"
    _seed_calendar(r_fail, cal_days)
    _write_instruments(r_fail, inst_rows)
    repo_f = _write_enriched_partitions(r_fail, {d_m1: rows_by_day[d_m1]})
    monkeypatch.setattr(preferences, "_path", lambda: r_fail / "preferences.json")
    preferences._invalidate_cache()
    monkeypatch.setattr(auction_quotes, "realtime_route", lambda: ("fuyao", True))
    monkeypatch.setattr(auction_quotes, "fetch_quotes", lambda _s: stock_quotes)
    monkeypatch.setattr(auction_quotes.custom, "is_custom_provider", lambda _s: True)
    monkeypatch.setattr(auction_quotes.custom, "get_provider", lambda _s: SimpleNamespace(get_realtime_indices=lambda _syms: None))
    auction_board.collect(repo_f)
    slot_fail = evening_report_intraday.load_intraday_slot(r_fail, day_str, "0925")
    assert slot_fail is not None and slot_fail["market_eye"]["auction"]["sh_gap"] is None
    assert (r_fail / "auction_snapshots" / f"date={day_str}" / "data.parquet").exists()
    preferences._invalidate_cache()


def test_1430_live_stats_and_gem_washout_constraints(tmp_path: Path):
    from app.services import dragon_tiger_seats, limit_up_micro

    cal_days = _trade_days_ending("2026-11-04", 25)
    prev_day, day_str = cal_days[-2], cal_days[-1]
    day = date.fromisoformat(day_str)

    # 1) 验证 _live_market_stats：-7% 与 1-close/high>=12% 大面、D-3 二板按板宽跌停计核按钮
    stats_live = pl.DataFrame([
        {"symbol": "600001.SH", "prev_close": 10.0, "raw_close": 9.4, "close": 9.4, "raw_high": 9.6, "high": 9.6},
        {"symbol": "600002.SH", "prev_close": 10.0, "raw_close": 9.25, "close": 9.25, "raw_high": 9.8, "high": 9.8},
        {"symbol": "600003.SH", "prev_close": 10.0, "raw_close": 10.0, "close": 10.0, "raw_high": 11.4, "high": 11.4},
        {"symbol": "600004.SH", "prev_close": 10.0, "raw_close": 10.2, "close": 10.2, "raw_high": 10.3, "high": 10.3},
        {"symbol": "600999.SH", "prev_close": 10.0, "raw_close": 9.0, "close": 9.0, "raw_high": 9.8, "high": 9.8},
        {"symbol": "300998.SZ", "prev_close": 10.0, "raw_close": 9.0, "close": 9.0, "raw_high": 9.8, "high": 9.8},
        {"symbol": "300999.SZ", "prev_close": 10.0, "raw_close": 8.0, "close": 8.0, "raw_high": 9.5, "high": 9.5},
    ])
    prev_lu = {"600001.SH", "600002.SH", "600003.SH", "600004.SH"}
    _, sent = evening_report_intraday._live_market_stats(
        stats_live, prev_lu, day, nuclear_watch=prev_lu | {"600999.SH", "300998.SZ", "300999.SZ"},
    )
    assert sent["prev_lu_valid"] == 4
    assert sent["prev_lu_red_rate"] == pytest.approx(0.25)
    assert sent["prev_lu_big_loss_rate"] == pytest.approx(0.5)
    assert sent["nuclear_button_count"] == 2  # 600999.SH(-10%跌停) + 300999.SZ(-20%跌停)，不含300998.SZ(-10%)

    # 2) 验证 14:30 W 轨完整约束与真实 amount/volume VWAP
    root = tmp_path / "gem1430"
    _seed_calendar(root, cal_days)
    market_eye.save_snapshot(root, {
        "version": market_eye.VERSION, "trade_date": prev_day, "slot": "close",
        "breadth": {"state": "strong"}, "sentiment": {"phase": "rally", "loss_effect_trend": "stable"}, "index_waves": {},
    })
    gem_syms = [f"30001{i}.SZ" for i in range(10)]
    main_syms = [f"6001{i:02d}.SH" for i in range(10)]
    _write_instruments(root, [
        *[{"symbol": s, "name": f"创{i}", "is_st": (s == "300019.SZ")} for i, s in enumerate(gem_syms)],
        *[{"symbol": s, "name": f"主板{i}", "is_st": False} for i, s in enumerate(main_syms)],
    ])
    rows_by_day: dict[str, list[dict]] = {}
    for idx, d in enumerate(cal_days[:-2]):
        rows_by_day[d] = [
            {"symbol": s, "close": 8.0 if (s == "300013.SZ" and idx <= 2) else 10.0,
             "raw_close": 8.0 if (s == "300013.SZ" and idx <= 2) else 10.0,
             "volume": 1_000_000.0, "amount": 1.6e8, "consecutive_limit_ups": 0}
            for s in [*gem_syms, *main_syms]
        ]
    rows_by_day[prev_day] = [
        {"symbol": s, "close": 12.0, "raw_close": 12.0,
         "raw_high": 12.0, "raw_low": 12.0 if s == "300012.SZ" else 10.8,
         "volume": 3_000_000.0,
         "amount": 6.4e8 if s == "300014.SZ" else 4.0e8,
         "consecutive_limit_ups": 2 if s == "300011.SZ" else 1}
        for s in gem_syms
    ] + [
        {"symbol": s, "close": 11.0, "raw_close": 11.0, "raw_high": 11.0, "raw_low": 10.2,
         "volume": 1_500_000.0, "amount": 2.0e8, "consecutive_limit_ups": 1}
        for s in main_syms
    ]
    repo = _write_enriched_partitions(root, rows_by_day)

    micro_df = pl.DataFrame([
        {"symbol": s, "trade_date": prev_day,
         "first_seal_time": "14:15" if s == "300015.SZ" else "10:05",
         "last_seal_time": "14:30", "open_board_count": 1, "seal_minutes": 60,
         "seal_order_amount": 1e7, "bars": 240, "coverage": 1.0}
        for s in gem_syms
    ])
    mp = limit_up_micro.micro_path(root, prev_day)
    mp.parent.mkdir(parents=True, exist_ok=True)
    micro_df.write_parquet(mp)

    sp = dragon_tiger_seats.seat_profiles_path(root)
    sp.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame([{
        "seat_name": "拉萨砸盘", "as_of": prev_day, "sample_count": 10,
        "next_open_premium_median": -0.02, "intraday_dump_rate": 0.8,
        "open_to_close_median": -0.04, "is_high_dump_seat": True,
    }], schema=dragon_tiger_seats.PROFILE_SCHEMA).write_parquet(sp)
    atomic_json(root / "dragon_tiger" / f"date={prev_day}.json", {
        "hot_money": {"hot_money_items": [{"name": "拉萨砸盘", "rows": [{"symbol": "300016.SZ", "net_value": 5e7}]}]}
    })

    live_rows = []
    for s in gem_syms:
        rc = 14.4 if s == "300017.SZ" else 12.2
        vol = 3_000_000.0 if s == "300014.SZ" else 2_000_000.0
        vwap_px = 12.50 if s == "300018.SZ" else 12.15
        live_rows.append({
            "symbol": s, "prev_close": 12.0, "raw_close": rc, "close": rc,
            "raw_high": max(rc, 12.5), "high": max(rc, 12.5), "raw_low": 11.9, "low": 11.9,
            "ma5": 11.95, "ma20": 11.0, "volume": vol, "amount": vwap_px * vol * 100.0,
        })
    live_rows.extend([
        {"symbol": s, "prev_close": 11.0, "raw_close": 11.2, "close": 11.2, "raw_high": 11.4, "high": 11.4,
         "raw_low": 10.9, "low": 10.9, "ma5": 10.5, "ma20": 10.0,
         "volume": 1_000_000.0, "amount": 11.1 * 1_000_000.0 * 100.0}
        for s in main_syms
    ])
    doc = evening_report_intraday.build_1430_slot(
        repo, None, day, live_frame=pl.DataFrame(live_rows), report={"records": []}, send_brief=False,
    )
    assert doc is not None and doc["payload"]["open_allowed"] is True
    assert [c["symbol"] for c in doc["payload"]["gem_washout_candidates"]] == ["300010.SZ"]
    assert doc["payload"]["gem_washout_candidates"][0]["vwap_checked"] is True


def test_paper_auto_rejects_invalid_evening_plan_combinations(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    owner = UserContext("d" * 32, "admin", tmp_path)
    with user_scope(owner):
        with pytest.raises(ValueError, match="evening_plan"):
            paper_auto.create_auto_rule(tmp_path, {
                "name": "非法卖出晚报规则", "match_kind": "evening_plan", "match_id": "all",
                "side": "sell", "size_mode": "evening_cap", "size_value": 15.0,
            })
        with pytest.raises(ValueError, match="evening_cap"):
            paper_auto.create_auto_rule(tmp_path, {
                "name": "非法仓位模式", "match_kind": "rule", "match_id": "r1",
                "side": "buy", "size_mode": "evening_cap", "size_value": 15.0,
            })

    app = FastAPI()
    app.include_router(paper_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(paper_api, "_acc", lambda _req, acc="default": acc)
    with user_scope(owner), TestClient(app) as client:
        resp = client.post("/api/paper/auto_rules", json={
            "name": "非法卖出晚报规则", "match_kind": "evening_plan", "match_id": "all",
            "side": "sell", "size_mode": "evening_cap", "size_value": 15.0,
        })
        assert resp.status_code == 400
        assert "evening_plan" in resp.json()["detail"]


def test_c_pool_dragon_watch_tag_for_headroom_ctrl_and_break_hold():
    from app.services import evening_report_tracks

    # 1. 控异动总龙（次日涨停即触发严重异动 + 站稳 MA5）
    rec_ctrl = {
        "symbol": "002197.SZ",
        "observation": {
            "board": "main",
            "niche": {"id": "dragon"},
            "pool": {"id": "C", "reason_code": "regime_no_open"},
            "values": {
                "raw_close": 10.89, "close": 10.89, "ma5": 10.09,
                "raw_high": 11.10, "raw_low": 9.22,
                "consecutive_limit_ups": 0, "return_5d": 0.40,
            },
            "abnormal_move": {"next_day_headroom": {"status": "known", "d1_limit_triggers_severe": True, "severe_headroom_pct": 0.0799}},
        },
    }
    watch_ctrl = evening_report_tracks.dragon_watch(rec_ctrl)
    assert watch_ctrl == {"tag": "控异动总龙", "ma5": 10.09, "low_ref": 9.22, "headroom_pct": 0.0799}

    # 2. 总龙深水关注（非控异动 + 断板 + return_5d >= 0.15 含浮点边界 + 站稳 MA5）
    rec_hold = {
        "symbol": "002198.SZ",
        "observation": {
            "board": "main",
            "niche": {"id": "dragon"},
            "pool": {"id": "C", "reason_code": "dip_not_full"},
            "values": {
                "raw_close": 11.50, "close": 11.50, "ma5": 11.50,
                "raw_high": 11.80, "raw_low": 10.90,
                "consecutive_limit_ups": 0, "return_5d": 1.15 - 1.0,
            },
            "abnormal_move": {"next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.12}},
        },
    }
    assert evening_report_tracks.dragon_watch(rec_hold) == {
        "tag": "总龙深水关注", "ma5": 11.50, "low_ref": 10.90, "headroom_pct": 0.12,
    }
    # 跌破 MA5 或不足 15%（且非控异动）不打标签
    assert evening_report_tracks.dragon_watch({
        "symbol": "002198.SZ",
        "observation": {**rec_hold["observation"], "values": {**rec_hold["observation"]["values"], "close": 11.49, "raw_close": 11.49}},
    }) is None
    assert evening_report_tracks.dragon_watch({
        "symbol": "002198.SZ",
        "observation": {**rec_hold["observation"], "values": {**rec_hold["observation"]["values"], "return_5d": 0.1499}},
    }) is None

    # 3. 财务硬排雷 / 非总龙 不打标签
    rec_excl = {
        "symbol": "002197.SZ",
        "observation": {
            **rec_ctrl["observation"],
            "pool": {"id": "C", "reason_code": "financial_risk_excluded"},
        },
    }
    assert evening_report_tracks.dragon_watch(rec_excl) is None
    rec_non_dragon = {
        "symbol": "000002.SZ",
        "observation": {**rec_ctrl["observation"], "niche": {"id": "relay"}},
    }
    assert evening_report_tracks.dragon_watch(rec_non_dragon) is None


def test_assign_pools_dragon_watch_exclusions_across_no_open_and_open_days():
    from app.services import evening_report_tracks

    def make_dragon(symbol: str, *, values_patch=None, abnormal_patch=None, fin_risk=None, dip_status="none"):
        values = {
            "raw_close": 11.50, "close": 11.50, "ma5": 10.80,
            "raw_high": 11.90, "raw_low": 10.60,
            "consecutive_limit_ups": 0, "return_5d": 0.25,
            "one_word_limit_up": False, "signal_limit_up": False,
            **(values_patch or {}),
        }
        abnormal = {
            "status": "normal",
            "key_monitoring": {"active": False},
            "next_day_headroom": {"status": "known", "d1_limit_triggers_severe": True, "severe_headroom_pct": 0.04},
            **(abnormal_patch or {}),
        }
        obs = {
            "board": "main",
            "niche": {"id": "dragon"},
            "values": values,
            "abnormal_move": abnormal,
            "dip": {"status": dip_status},
        }
        if fin_risk is not None:
            obs["financial_risk"] = fin_risk
        return {"symbol": symbol, "observation": obs}

    route_no_open = {"tier": "no_open", "no_open": True, "reason": "周期禁止开仓", "pools": {"A": [], "B": [], "C": True}, "a_min_grade": "A2"}
    no_open_rows = [
        make_dragon("000001.SZ"),
        make_dragon("000002.SZ", abnormal_patch={"next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.12}}),
        make_dragon("000003.SZ", fin_risk={"excluded": True}),
        make_dragon("000004.SZ", abnormal_patch={"status": "severe_triggered"}),
        make_dragon("000005.SZ", abnormal_patch={"status": "ordinary_triggered", "key_monitoring": {"active": True, "day_count": 3, "total_days": 10}}),
        make_dragon("000006.SZ", values_patch={"one_word_limit_up": True, "signal_limit_up": True, "raw_high": 12.65, "raw_low": 12.65}),
        make_dragon("000007.SZ", values_patch={"one_word_limit_up": False, "raw_high": 11.50, "raw_low": 11.50}),
    ]
    evening_report_tracks.assign_pools(no_open_rows, route_no_open, None, "2026-12-07")
    assert [r["observation"]["pool"]["reason_code"] for r in no_open_rows] == ["regime_no_open"] * len(no_open_rows)
    assert no_open_rows[0]["observation"]["dragon_watch"]["tag"] == "控异动总龙"
    assert no_open_rows[1]["observation"]["dragon_watch"]["tag"] == "总龙深水关注"
    for blocked in no_open_rows[2:]:
        assert "dragon_watch" not in blocked["observation"]

    route_open = {"tier": "active_rotation", "no_open": False, "reason": "活跃轮动", "pools": {"A": ["dragon"], "B": ["dragon"], "C": True}, "a_min_grade": "A2"}
    open_rows = [
        make_dragon("000010.SZ", values_patch={"raw_high": 11.50, "raw_low": 11.50},
                    abnormal_patch={"next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.12}},
                    dip_status="none"),
        make_dragon("000011.SZ", values_patch={"raw_high": 11.50, "raw_low": 11.50},
                    abnormal_patch={"next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.12}},
                    dip_status="partial"),
        make_dragon("000012.SZ", values_patch={"raw_high": 11.50, "raw_low": 11.50}, dip_status="none"),
        make_dragon("000013.SZ", abnormal_patch={"next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.12}},
                    dip_status="partial"),
    ]
    evening_report_tracks.assign_pools(open_rows, route_open, None, "2026-12-07")
    assert [r["observation"]["pool"]["reason_code"] for r in open_rows[:3]] == [
        "position_not_ready", "dip_not_full", "abnormal_headroom_tight",
    ]
    for blocked in open_rows[:3]:
        assert "dragon_watch" not in blocked["observation"]
    assert open_rows[3]["observation"]["pool"]["reason_code"] == "dip_not_full"
    assert open_rows[3]["observation"]["dragon_watch"]["tag"] == "总龙深水关注"


def test_1430_gem_washout_uses_qfq_d1_low_on_ex_rights_day(tmp_path: Path):
    """回归 [P2 #17]: 除权日 14:30 W 轨止损价必须使用前复权 low，不得回落到未复权 raw_low。"""
    cal_days = _trade_days_ending("2026-11-03", 25)
    _seed_calendar(tmp_path, cal_days)
    prev_day = cal_days[-2]
    market_eye.save_snapshot(tmp_path, {
        "version": market_eye.VERSION, "trade_date": prev_day, "slot": "close",
        "breadth": {"state": "strong"},
        "sentiment": {"phase": "rally", "loss_effect_trend": "stable"},
        "index_waves": {},
    })

    syms = ["300010.SZ", *[f"6001{i:02d}.SH" for i in range(10)]]
    _write_instruments(tmp_path, [{"symbol": s, "name": "除权创首板" if i == 0 else f"主涨停{i}", "is_st": False} for i, s in enumerate(syms)])
    rows_by_day: dict[str, list[dict]] = {}
    for d in cal_days[:-2]:
        rows_by_day[d] = [
            {"symbol": s, "close": 10.0, "low": 9.8, "raw_close": 20.0, "raw_high": 20.4, "raw_low": 19.6,
             "volume": 1_000_000.0, "amount": 1.6e8, "consecutive_limit_ups": 0}
            for s in syms
        ]
    # 模拟 10 送 10 除权：D-1 原始价为前复权价的 2 倍（qfq low=11.82 vs raw_low=23.64）
    rows_by_day[prev_day] = [
        {"symbol": "300010.SZ", "close": 12.0, "low": 11.82, "raw_close": 24.0, "raw_high": 24.0, "raw_low": 23.64,
         "volume": 3_000_000.0, "amount": 4.0e8, "consecutive_limit_ups": 1},
        *[{"symbol": f"6001{i:02d}.SH", "close": 11.0, "low": 10.2, "raw_close": 11.0, "raw_high": 11.0, "raw_low": 10.2,
           "volume": 1_500_000.0, "amount": 2.0e8, "consecutive_limit_ups": 1}
          for i in range(10)],
    ]
    repo = _write_enriched_partitions(tmp_path, rows_by_day)

    # D 日除权后：raw_close == close == 12.2, ma5 == 11.95 (factor = 1.0)
    # 7% 兜底为 11.1135；MA5下方3%=11.5915；D日最低价下方1%=11.781；上限为 11.95 * 0.995 = 11.89025。
    # 若正确读取前复权 low=11.82 → stop_price = 11.82；
    # 若漏读 low 而混用 raw_low=23.64 → 23.64 > 上限会退回 11.78。
    live_rows = [
        {
            "symbol": "300010.SZ", "prev_close": 12.0,
            "raw_close": 12.2, "close": 12.2, "raw_high": 12.5, "high": 12.5,
            "raw_low": 11.9, "low": 11.9, "ma5": 11.95, "ma20": 11.0,
            "volume": 2_000_000.0, "amount": 12.15 * 2_000_000.0 * 100.0,
        },
        *[
            {
                "symbol": f"6001{i:02d}.SH", "prev_close": 11.0,
                "raw_close": 11.2, "close": 11.2, "raw_high": 11.4, "high": 11.4,
                "raw_low": 10.9, "low": 10.9, "ma5": 10.5, "ma20": 10.0,
                "volume": 1_000_000.0, "amount": 11.1 * 1_000_000.0 * 100.0,
            }
            for i in range(10)
        ],
    ]
    doc = evening_report_intraday.build_1430_slot(
        repo, None, date(2026, 11, 3), live_frame=pl.DataFrame(live_rows), report=_sample_report(), send_brief=False,
    )
    gem = doc["payload"]["gem_washout_candidates"]
    assert len(gem) == 1 and gem[0]["symbol"] == "300010.SZ"
    assert gem[0]["support_price"] == pytest.approx(11.95)
    assert gem[0]["stop_price"] == pytest.approx(11.82)
