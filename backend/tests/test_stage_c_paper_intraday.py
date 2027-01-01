"""Stage C（盘中右侧、托管监控、全用户 paper_auto 对齐）与 Wave-1 桥接确定性验收测试。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import paper as paper_api
from app.market_time import CN_TZ
from app.parquet import ENRICHED_STORAGE_SCHEMA
from app.services import (
    auth,
    evening_report_intraday,
    evening_report_monitor,
    market_eye,
    ordinary_minute,
    recap_pipeline,
)
from app.services.evening_report_rules import SELECTION_POLICY_VERSION
from app.services.evening_report_store import EveningReportStore, atomic_json
from app.services.user_context import UserContext, user_scope
from app.services.user_runtime import UserRuntimeRegistry
from app.strategy import monitor_rules, paper, paper_auto
from app.tickflow.repository import DataStore, KlineRepository


def _seed_calendar(root: Path, days: list[str]) -> None:
    atomic_json(
        root / "calendar" / "trading_days.json",
        {"start": days[0], "end": days[-1], "days": days},
    )


def _write_enriched(root: Path, day_str: str, rows: list[dict]) -> None:
    day_d = date.fromisoformat(day_str)
    norm = []
    for r in rows:
        c = float(r.get("close", r.get("raw_close", 10.0)))
        rc = float(r.get("raw_close", c))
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
            "raw_high": float(r.get("raw_high", rc)),
            "raw_low": float(r.get("raw_low", rc)),
            "turnover_rate": float(r.get("turnover_rate", 5.0)),
            "consecutive_limit_ups": int(r.get("consecutive_limit_ups", 0)),
            "consecutive_limit_downs": int(r.get("consecutive_limit_downs", 0)),
            "quote_ts": r.get("quote_ts"),
        })
    p = root / "kline_daily_enriched" / f"date={day_str}" / "part.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(norm, schema=ENRICHED_STORAGE_SCHEMA).write_parquet(p)


def _write_instruments(root: Path, rows: list[dict]) -> None:
    p = root / "instruments" / "part.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(p)


def _report_record(symbol: str, pool_id: str, **extra_obs) -> dict:
    return {
        "symbol": symbol,
        "name": symbol,
        "selected": True,
        "observation": {
            "pool": {"id": pool_id},
            "decision": {
                "all_reason_codes": [],
                "steps": [],
                "comparison_eligible": True,
                "comparison_group": None,
                "rank_within_niche": 1,
            },
            "eligibility": {"inputs": {}},
            "data_completeness": {"missing_fields": []},
            **extra_obs,
        },
    }


def _make_minute_bars(
    symbol: str,
    day_str: str,
    closes: list[float],
    *,
    opens: list[float] | None = None,
    lows: list[float] | None = None,
    vols: list[float] | None = None,
) -> pl.DataFrame:
    base = datetime.fromisoformat(f"{day_str}T09:30:00")
    n = len(closes)
    o = opens or closes
    lo = lows or [min(oi, ci) for oi, ci in zip(o, closes, strict=True)]
    hi = [max(oi, ci) for oi, ci in zip(o, closes, strict=True)]
    v = vols or [100.0] * n
    return pl.DataFrame({
        "symbol": [symbol] * n,
        "datetime": [base + timedelta(minutes=i) for i in range(n)],
        "open": [float(x) for x in o],
        "high": [float(x) for x in hi],
        "low": [float(x) for x in lo],
        "close": [float(x) for x in closes],
        "volume": [float(x) for x in v],
        "amount": [float(ci * vi * 100.0) for ci, vi in zip(closes, v, strict=True)],
    })


def test_ordinary_minute_collection_pool_includes_v5_d1_gem_and_all_user_paper_stops(
    tmp_path: Path, monkeypatch,
):
    days = ["2026-11-02", "2026-11-03", "2026-11-04"]
    _seed_calendar(tmp_path, days)
    monkeypatch.setattr(ordinary_minute, "cn_today", lambda: date(2026, 11, 3))
    monkeypatch.setattr("app.services.evening_report_store.cn_today", lambda: date(2026, 11, 2))
    monkeypatch.setattr(
        "app.services.evening_report_store.cn_now",
        lambda: datetime(2026, 11, 2, 17, 0, tzinfo=CN_TZ),
    )

    # 1) 最新 v5 晚报（next_trade_date 留空，需经 _next_session 推算为 2026-11-03）
    EveningReportStore(tmp_path).save("2026-11-02", {
        "trade_date": "2026-11-02",
        "next_trade_date": None,
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "market": {"phase": "rally"},
        "audit": {},
        "selected": ["000001.SZ", "000002.SZ", "300001.SZ", "600010.SH", "600011.SH", "600012.SH"],
        "records": [
            _report_record("000001.SZ", "A"),
            _report_record("000002.SZ", "B"),
            _report_record("300001.SZ", "W"),
            _report_record("600010.SH", "S", slow_climb={"grade": "T0"}),
            _report_record("600011.SH", "S", slow_climb={"grade": "T1"}),
            _report_record("600012.SH", "C"),
        ],
    }, {})

    # 2) D-1 正式 enriched 中非 ST 300/301 首板（剔除 ST 与 2 板与主板）
    _write_instruments(tmp_path, [
        {"symbol": "300100.SZ", "name": "创首板A", "is_st": False},
        {"symbol": "301200.SZ", "name": "创首板B", "is_st": False},
        {"symbol": "300101.SZ", "name": "*ST创", "is_st": True},
        {"symbol": "300102.SZ", "name": "创二板", "is_st": False},
        {"symbol": "600100.SH", "name": "主首板", "is_st": False},
    ])
    _write_enriched(tmp_path, "2026-11-02", [
        {"symbol": "300100.SZ", "raw_close": 12.0, "consecutive_limit_ups": 1},
        {"symbol": "301200.SZ", "raw_close": 15.0, "consecutive_limit_ups": 1},
        {"symbol": "300101.SZ", "raw_close": 8.0, "consecutive_limit_ups": 1},
        {"symbol": "300102.SZ", "raw_close": 20.0, "consecutive_limit_ups": 2},
        {"symbol": "600100.SH", "raw_close": 10.0, "consecutive_limit_ups": 1},
    ])

    # 3) 多用户：普通非管理员活跃用户持仓带 evening_stop_price 纳入；无止损价及停用/待删用户剔除
    store = auth.AuthStore(tmp_path)
    admin = store.bootstrap("adm", "password12345")
    guest = store.create_user("guest_u", "password12345", role="guest", actor_id=admin["id"])
    inactive = store.create_user("dead_u", "password12345", role="guest", actor_id=admin["id"])
    store.update_user(inactive["id"], {"is_active": False}, actor_id=admin["id"])

    with user_scope(UserContext(guest["id"], "guest", tmp_path)):
        paper.create_account(tmp_path, 100_000.0, account_id="g1")
        paper._append_fill(tmp_path, {
            "seq": 1, "ts": "2026-11-02T10:00:00+08:00", "date": "2026-11-02",
            "order_id": "o1", "symbol": "002500.SZ", "asset_type": "stock",
            "side": "buy", "qty": 100, "price": 10.0, "fee": 5.0,
            "kind": "fill", "evening_stop_price": 9.5,
        }, account_id="g1")
        paper._append_fill(tmp_path, {
            "seq": 2, "ts": "2026-11-02T10:01:00+08:00", "date": "2026-11-02",
            "order_id": "o2", "symbol": "002501.SZ", "asset_type": "stock",
            "side": "buy", "qty": 100, "price": 10.0, "fee": 5.0,
            "kind": "fill",
        }, account_id="g1")
        paper._materialize(tmp_path, "g1")

    with user_scope(UserContext(inactive["id"], "guest", tmp_path)):
        paper.create_account(tmp_path, 100_000.0, account_id="d1")
        paper._append_fill(tmp_path, {
            "seq": 3, "ts": "2026-11-02T10:00:00+08:00", "date": "2026-11-02",
            "order_id": "o3", "symbol": "002599.SZ", "asset_type": "stock",
            "side": "buy", "qty": 100, "price": 10.0, "fee": 5.0,
            "kind": "fill", "evening_stop_price": 9.5,
        }, account_id="d1")
        paper._materialize(tmp_path, "d1")

    repo = KlineRepository(DataStore(tmp_path))
    pool = ordinary_minute.collection_pool(repo)
    stocks = set(pool["stock"])
    assert {"000001.SZ", "000002.SZ", "300001.SZ", "600010.SH"} <= stocks
    assert "600011.SH" not in stocks and "600012.SH" not in stocks
    assert {"300100.SZ", "301200.SZ"} <= stocks
    assert "300101.SZ" not in stocks and "300102.SZ" not in stocks and "600100.SH" not in stocks
    assert "002500.SZ" in stocks
    assert "002501.SZ" not in stocks and "002599.SZ" not in stocks


def test_0925_live_limit_down_and_recap_risk_polarity_and_branch_rules(tmp_path: Path):
    days = ["2026-11-02", "2026-11-03"]
    _seed_calendar(tmp_path, days)
    # 昨日收盘跌停 35 家（旧逻辑会错拷导致次日竞价修复被误熔断）
    market_eye.save_snapshot(tmp_path, {
        "version": market_eye.VERSION, "trade_date": "2026-11-02", "slot": "close",
        "breadth": {"state": "strong", "active_non_st": 4500},
        "sentiment": {"phase": "rally", "limit_down": 35, "loss_effect_trend": "stable"},
        "index_waves": {},
    })
    prev_lu = [f"6000{i:02d}.SH" for i in range(10)]
    _write_instruments(tmp_path, [{"symbol": s, "name": f"股{i}", "is_st": False} for i, s in enumerate(prev_lu)])
    _write_enriched(tmp_path, "2026-11-02", [
        {"symbol": s, "raw_close": 10.0, "consecutive_limit_ups": 1} for s in prev_lu
    ])

    # 前日四步复盘归档：S3 含正/负分支，S4 含 positive_karwei、negative_warning 及缺 polarity 的旧预警
    atomic_json(recap_pipeline.archive_path(tmp_path, "2026-11-02"), {
        "version": "recap-pipeline-v2",
        "as_of": "2026-11-02",
        "status": "completed",
        "stages": {
            "branch_verdict": {
                "status": "done",
                "output": {
                    "branch_verdicts": [
                        {"sector_id": "SEC_BAD", "sector_name": "伪概念", "tag": "主线证伪降级轮动", "reason": "x"},
                        {"sector_id": "SEC_WAVE", "sector_name": "一波流", "tag": "一波流套利", "reason": "x"},
                        {"sector_id": "SEC_GOOD", "sector_name": "真主线", "tag": "真主线扩张", "reason": "x"},
                    ],
                },
            },
            "core_expectation": {
                "status": "done",
                "output": {
                    "stock_warnings": [
                        {"symbol": "000001.SZ", "name": "卡位股", "polarity": "positive_karwei", "tag": "弱转强卡位", "reason": "x"},
                        {"symbol": "000002.SZ", "name": "预警股", "polarity": "negative_warning", "tag": "只跟跌不跟涨", "reason": "x"},
                        {"symbol": "000003.SZ", "name": "旧预警股", "tag": "跟风承压", "reason": "x"},
                    ],
                },
            },
        },
    })

    report = {
        "trade_date": "2026-11-02",
        "next_trade_date": "2026-11-03",
        "records": [
            {
                "symbol": "000001.SZ", "name": "卡位股", "selected": True,
                "observation": {"pool": {"id": "A"}, "primary_branch": {"id": "SEC_GOOD", "name": "真主线"},
                                "next_day_plan": {"support_price": 10.0, "stop_price": 9.5}},
            },
            {
                "symbol": "000002.SZ", "name": "预警股", "selected": True,
                "observation": {"pool": {"id": "B"}, "primary_branch": {"id": "SEC_BAD", "name": "伪概念"},
                                "next_day_plan": {"support_price": 10.0, "stop_price": 9.5}},
            },
            {
                "symbol": "000003.SZ", "name": "旧预警股", "selected": True,
                "observation": {"pool": {"id": "B"}, "primary_branch": {"name": "一波流"},
                                "next_day_plan": {"support_price": 10.0, "stop_price": 9.5}},
            },
            {
                "symbol": "300001.SZ", "name": "独立W全负", "selected": True,
                "observation": {"pool": {"id": "W"}, "concepts": ["伪概念", "一波流"],
                                "next_day_plan": {"support_price": 20.0, "stop_price": 19.0}},
            },
            {
                "symbol": "300002.SZ", "name": "独立W混合", "selected": True,
                "observation": {"pool": {"id": "W"}, "concepts": ["伪概念", "真主线"],
                                "next_day_plan": {"support_price": 20.0, "stop_price": 19.0}},
            },
        ],
    }
    auc = pl.DataFrame([
        *[{"symbol": s, "prev_close": 10.0, "auction_price": 10.1, "open_gap_pct": 0.01} for s in prev_lu],
        *[{"symbol": r["symbol"], "prev_close": 10.0, "auction_price": 10.05, "open_gap_pct": 0.005}
          for r in report["records"]],
    ])
    doc = evening_report_intraday.build_0925_slot(
        KlineRepository(DataStore(tmp_path)), date(2026, 11, 3), auc,
        index_quotes={"sh_gap": 0.002, "cyb_gap": 0.003}, report=report, send_brief=False,
    )
    # 实时竞价 0 家跌停，不再被昨日 35 家跌停误熔断
    assert doc["market_eye"]["sentiment"]["limit_down"] == 0
    assert doc["market_eye"]["breadth"]["active_non_st"] == 4500
    assert doc["decision"]["pre_ok"] is True

    by_sym = {it["symbol"]: it["recap_risk"] for it in doc["payload"]["items"]}
    assert by_sym["000001.SZ"] == {"branch_falsified": False, "stock_warned": False, "tags": []}
    assert by_sym["000002.SZ"]["branch_falsified"] is True and by_sym["000002.SZ"]["stock_warned"] is True
    assert "主线证伪降级轮动" in by_sym["000002.SZ"]["tags"] and "stock_negative_warning" in by_sym["000002.SZ"]["tags"]
    assert by_sym["000003.SZ"]["branch_falsified"] is True and by_sym["000003.SZ"]["stock_warned"] is True
    assert by_sym["300001.SZ"]["branch_falsified"] is True and by_sym["300001.SZ"]["stock_warned"] is False
    assert by_sym["300002.SZ"]["branch_falsified"] is False and by_sym["300002.SZ"]["stock_warned"] is False


def test_monitor_0925_single_stock_filter_and_5m_right_side_dip_alert(tmp_path: Path):
    _seed_calendar(tmp_path, ["2026-11-02", "2026-11-03"])
    store = auth.AuthStore(tmp_path)
    admin = store.bootstrap("adm", "password12345")
    report = {
        "trade_date": "2026-11-02",
        "next_trade_date": "2026-11-03",
        "version": "b" * 32,
        "records": [
            {"symbol": "000001.SZ", "selected": True,
             "observation": {"pool": {"id": "A"}, "next_day_plan": {"support_price": 10.0, "stop_price": 9.5}}},
            {"symbol": "000002.SZ", "selected": True,
             "observation": {"pool": {"id": "A"}, "next_day_plan": {"support_price": 10.0, "stop_price": 9.5}}},
            {"symbol": "000003.SZ", "selected": True,
             "observation": {"pool": {"id": "B"}, "next_day_plan": {"support_price": 20.0, "stop_price": 19.0}}},
            {"symbol": "300001.SZ", "selected": True,
             "observation": {"pool": {"id": "W"}, "next_day_plan": {"support_price": 30.0, "stop_price": 28.5}}},
        ],
    }
    assert evening_report_monitor.sync_after_publication(tmp_path, report)

    # 1) 单股 09:25 负向拦截：000001.SZ(chase_guard) 移出 A 池、000003.SZ(caution) 暂停，其余买入与全部止损保持运行
    evening_report_monitor.apply_0925_gate(
        tmp_path,
        "2026-11-03",
        {"pre_ok": True, "no_open": False},
        [
            {"symbol": "000001.SZ", "action": "chase_guard"},
            {"symbol": "000002.SZ", "action": "qualified"},
            {"symbol": "000003.SZ", "action": "caution"},
            {"symbol": "300001.SZ", "action": "qualified"},
        ],
    )
    with user_scope(UserContext(admin["id"], "admin", tmp_path)):
        rules = {r["id"]: r for r in monitor_rules.load_all(tmp_path)}
        assert rules["evening_a_attack"]["enabled"] is True
        assert rules["evening_a_attack"]["symbols"] == ["000002.SZ"]
        assert rules["evening_b_000003_sz"]["enabled"] is False
        assert "caution" in (rules["evening_b_000003_sz"].get("paused_reason") or "")
        assert rules["evening_dip_300001_sz"]["enabled"] is True
        assert rules["evening_dip_300001_sz"]["type"] == "signal"
        assert rules["evening_dip_300001_sz"]["conditions"] == [
            {"field": evening_report_monitor.DIP_SIGNAL_FIELD, "op": "truth"}
        ]
        assert all(rules[f"evening_stop_{k}"]["enabled"] is True
                   for k in ("000001_sz", "000002_sz", "000003_sz", "300001_sz"))

        # 2) 5m 右侧低吸提醒：瀑布连跌不触发，5m 阳线站回 min(vwap, support) 才触发
        now_0936 = datetime(2026, 11, 3, 9, 36, tzinfo=CN_TZ)
        waterfall = _make_minute_bars("300001.SZ", "2026-11-03", [30.5, 30.2, 29.9, 29.6, 29.3, 29.1])
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules.values(), {"300001.SZ": waterfall}, tmp_path, "2026-11-03",
            prices={"300001.SZ": 29.1}, now=now_0936,
        ) == set()
        rebound = _make_minute_bars(
            "300001.SZ", "2026-11-03",
            closes=[30.0, 29.7, 29.6, 29.7, 29.9, 30.2],
            opens=[30.0, 29.9, 29.7, 29.6, 29.7, 29.9],
            lows=[29.8, 29.6, 29.5, 29.55, 29.65, 29.85],
        )
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules.values(), {"300001.SZ": rebound}, tmp_path, "2026-11-03",
            prices={"300001.SZ": 30.2}, now=now_0936,
        ) == {"300001.SZ"}


def test_paper_evening_stop_price_replay_corp_action_and_odd_lot_liquidation(tmp_path: Path):
    owner = UserContext("e" * 32, "guest", tmp_path)
    with user_scope(owner):
        paper.create_account(tmp_path, 100_000.0, account_id="acc1")
        # 1) 晚报自动买单写入 evening_stop_price；手工买单与后续加仓均不覆盖原止损价
        o_ev, err = paper.create_order(
            tmp_path, "000001.SZ", "buy", account_id="acc1", qty=100,
            order_type="market", ref_price=10.0, source="auto:arule_1",
            evening_stop_price=9.6, trade_date="2026-11-02",
        )
        assert err is None and o_ev["evening_stop_price"] == pytest.approx(9.6)
        paper.evaluate_intraday(tmp_path, {"000001.SZ": 10.0}, account_id="acc1", today="2026-11-02")

        o_man, err = paper.create_order(
            tmp_path, "000002.SZ", "buy", account_id="acc1", qty=100,
            order_type="market", ref_price=20.0, source="manual", trade_date="2026-11-02",
        )
        assert err is None and "evening_stop_price" not in o_man
        paper.evaluate_intraday(tmp_path, {"000002.SZ": 20.0}, account_id="acc1", today="2026-11-02")

        # 持仓期间再次买入（即便带新 stop_price）绝不覆盖开仓 S_0=9.6
        _o_add, err = paper.create_order(
            tmp_path, "000001.SZ", "buy", account_id="acc1", qty=100,
            order_type="market", ref_price=10.5, source="auto:arule_1",
            evening_stop_price=10.1, trade_date="2026-11-03",
        )
        assert err is None
        paper.evaluate_intraday(tmp_path, {"000001.SZ": 10.5}, account_id="acc1", today="2026-11-03")
        fills = paper.load_fills(tmp_path, "acc1")
        assert fills[0]["evening_stop_price"] == pytest.approx(9.6)
        assert "evening_stop_price" not in fills[1]
        pos_map, _ = paper.replay_positions(tmp_path, account_id="acc1")
        assert pos_map["000001.SZ"]["evening_stop_price"] == pytest.approx(9.6)
        assert pos_map["000002.SZ"]["evening_stop_price"] is None

        # 2) 10 送 3 除权（factor=1.3）：200 -> 260 股，stop=9.6/1.3，随后碎股 260 股一次性全平并清空止损价
        paper._append_fill(tmp_path, {
            "seq": 999999, "ts": "2026-11-04T15:30:00+08:00", "date": "2026-11-04",
            "order_id": None, "symbol": "000001.SZ", "asset_type": "stock",
            "side": "corp_action", "kind": "corp_action", "factor": 1.3,
        }, account_id="acc1")
        paper._materialize(tmp_path, "acc1")
        pos_split = paper.load_positions(tmp_path, "acc1")["000001.SZ"]
        assert pos_split["qty"] == pytest.approx(260.0)
        assert pos_split["evening_stop_price"] == pytest.approx(round(9.6 / 1.3, 6))

        # 普通不允许碎股卖出仍拒绝；allow_odd_lot_sell=True 全平 260 股成功并清空 evening_stop_price
        _, rej = paper.create_order(
            tmp_path, "000001.SZ", "sell", account_id="acc1", qty=260,
            order_type="market", ref_price=7.0, trade_date="2026-11-05",
        )
        assert rej is not None
        o_sell, err = paper.create_order(
            tmp_path, "000001.SZ", "sell", account_id="acc1", qty=260,
            order_type="market", ref_price=7.0, source="auto:arule_1",
            allow_odd_lot_sell=True, trade_date="2026-11-05",
        )
        assert err is None and o_sell["qty"] == 260
        paper.evaluate_intraday(tmp_path, {"000001.SZ": 7.0}, account_id="acc1", today="2026-11-05")
        pos_end = paper.load_positions(tmp_path, "acc1")["000001.SZ"]
        assert pos_end["qty"] == 0 and pos_end["evening_stop_price"] is None


def test_paper_auto_non_admin_end_to_end_locked_limit_down_and_recap_isolation(
    tmp_path: Path, monkeypatch,
):
    from app.services.quote_service import QuoteService

    days = ["2026-11-02", "2026-11-03", "2026-11-04"]
    _seed_calendar(tmp_path, days)
    monkeypatch.setattr("app.services.evening_report_store.cn_today", lambda: date(2026, 11, 2))
    monkeypatch.setattr(
        "app.services.evening_report_store.cn_now",
        lambda: datetime(2026, 11, 2, 17, 0, tzinfo=CN_TZ),
    )

    # 发布 D=2026-11-02 v5 晚报：A 池卡位股 + B 池预警股（不含管理员任何 custom_signals）
    EveningReportStore(tmp_path).save("2026-11-02", {
        "trade_date": "2026-11-02",
        "next_trade_date": "2026-11-03",
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "market": {"phase": "rally"},
        "audit": {},
        "selected": ["000001.SZ", "000002.SZ"],
        "records": [
            _report_record("000001.SZ", "A", next_day_plan={"support_price": 10.0, "stop_price": 9.5}),
            _report_record("000002.SZ", "B", next_day_plan={"support_price": 20.0, "stop_price": 19.0}),
        ],
    }, {})

    # 写入 2026-11-03 09:25 槽：000001.SZ 为 positive_karwei（stock_warned=False），000002.SZ 为 stock_warned=True
    evening_report_intraday.save_intraday_slot(tmp_path, "2026-11-03", "0925", {
        "version": evening_report_intraday.INTRADAY_VERSION,
        "date": "2026-11-03",
        "slot": "0925",
        "previous_trade_date": "2026-11-02",
        "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.6},
        "payload": {
            "items": [
                {"symbol": "000001.SZ", "action": "qualified",
                 "recap_risk": {"branch_falsified": False, "stock_warned": False, "tags": []}},
                {"symbol": "000002.SZ", "action": "qualified",
                 "recap_risk": {"branch_falsified": False, "stock_warned": True, "tags": ["stock_negative_warning"]}},
            ],
        },
    })

    # 创建非管理员普通用户（两个账户：strict_recap 开启 respect_recap_warnings，normal_acc 关闭）
    store = auth.AuthStore(tmp_path)
    admin = store.bootstrap("adm", "password12345")
    guest = store.create_user("guest_trader", "password12345", role="guest", actor_id=admin["id"])
    with user_scope(UserContext(guest["id"], "guest", tmp_path)):
        paper.create_account(tmp_path, 100_000.0, account_id="strict_recap")
        paper.create_account(tmp_path, 100_000.0, account_id="normal_acc")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "晚报严格过滤", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "next_open",
            "cooldown_days": 1, "respect_recap_warnings": True,
        }, account_id="strict_recap")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "晚报默认全跟", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "next_open",
            "cooldown_days": 1, "respect_recap_warnings": False,
        }, account_id="normal_acc")

    # 准备 2026-11-03 1m 分钟线（09:30..09:39，均对 09:40 新鲜）：000001.SZ 放量突破 + 000002.SZ 5m 右侧企稳
    m_a = _make_minute_bars(
        "000001.SZ", "2026-11-03",
        closes=[10.0, 10.0, 10.0, 10.0, 10.0, 10.05, 10.08, 10.10, 10.12, 10.20],
        vols=[100, 100, 100, 100, 100, 300, 300, 300, 300, 400],
    )
    m_b = _make_minute_bars(
        "000002.SZ", "2026-11-03",
        closes=[20.0, 20.0, 20.0, 20.0, 20.0, 19.7, 19.6, 19.7, 19.9, 20.2],
        opens=[20.0, 20.0, 20.0, 20.0, 20.0, 19.9, 19.7, 19.6, 19.7, 19.9],
        lows=[19.9, 19.9, 19.9, 19.9, 19.8, 19.6, 19.5, 19.55, 19.65, 19.85],
    )
    minute_all = pl.concat([m_a, m_b])

    class FakeRepo:
        def __init__(self, root: Path):
            self.store = SimpleNamespace(data_dir=root)

        def get_minute_batch(self, symbols, trade_date, asset_type="stock", *, adjust=True):
            return minute_all.filter(pl.col("symbol").is_in(symbols))

        def get_name_map(self):
            return {"000001.SZ": "正卡位A", "000002.SZ": "负预警B"}

    fake_repo = FakeRepo(tmp_path)
    app_state = SimpleNamespace(repo=fake_repo)
    registry = UserRuntimeRegistry(app_state)
    app_state.user_runtimes = registry

    qs = QuoteService()
    qs.set_repo(fake_repo)
    qs.set_app_state(app_state)
    now_0940 = datetime(2026, 11, 3, 9, 40, tzinfo=CN_TZ)
    monkeypatch.setattr("app.services.quote_service.cn_now", lambda: now_0940)
    monkeypatch.setattr("app.services.quote_service.cn_today", lambda: date(2026, 11, 3))
    monkeypatch.setattr(qs, "_is_continuous_trading", lambda: True)
    monkeypatch.setattr(qs, "_broadcast_alerts", lambda _alerts: None)
    monkeypatch.setattr(qs, "_maybe_send_paper_webhook", lambda _evs: None)

    enriched = pl.DataFrame([
        {"symbol": "000001.SZ", "close": 10.2, "raw_close": 10.2, "prev_close": 10.0, "change_pct": 0.02},
        {"symbol": "000002.SZ", "close": 20.2, "raw_close": 20.2, "prev_close": 20.0, "change_pct": 0.01},
    ])
    monkeypatch.setattr(qs, "get_enriched_today", lambda: (enriched, date(2026, 11, 3)))

    qs._evaluate_monitors(enriched, None)

    # 验证：普通非管理员用户在无管理员 custom_signals 下完成即时 market 买单撮合，且多账户 respect_recap_warnings 严格隔离
    with user_scope(UserContext(guest["id"], "guest", tmp_path)):
        strict_orders = paper.load_orders(tmp_path, "strict_recap")
        normal_orders = paper.load_orders(tmp_path, "normal_acc")
        assert [o["symbol"] for o in strict_orders] == ["000001.SZ"]
        assert strict_orders[0]["order_type"] == "market" and strict_orders[0]["status"] == "filled"
        assert {o["symbol"] for o in normal_orders} == {"000001.SZ", "000002.SZ"}
        assert all(o["order_type"] == "market" and o["status"] == "filled" for o in normal_orders)

        # 次日 2026-11-04：000001.SZ 封死跌停（9.18 <= limit_down 9.18）-> 静默待机、零 expired 废单
        evs_locked = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 4), {"000001.SZ": 9.18},
            now=datetime(2026, 11, 4, 10, 0, tzinfo=CN_TZ),
            slot_0925={"previous_trade_date": "2026-11-03", "decision": {"pre_ok": False, "no_open": True, "position_cap": 0.0}},
            report={"records": []},
            prev_close_map={"000001.SZ": 10.20},
            account_ids=["strict_recap"],
        )
        assert evs_locked == []
        assert [o for o in paper.load_orders(tmp_path, "strict_recap") if o["status"] == "expired"] == []

        # 同日随后翘板（9.30 > 9.18 且 < evening_stop_price=9.50）-> 立即全平 market 卖出并成交
        evs_unsealed = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 4), {"000001.SZ": 9.30},
            now=datetime(2026, 11, 4, 10, 10, tzinfo=CN_TZ),
            slot_0925={"previous_trade_date": "2026-11-03", "decision": {"pre_ok": False, "no_open": True, "position_cap": 0.0}},
            report={"records": []},
            prev_close_map={"000001.SZ": 10.20},
            account_ids=["strict_recap"],
        )
        assert any(e["type"] == "fill" and e["side"] == "sell" for e in evs_unsealed)
        pos_after = paper.load_positions(tmp_path, "strict_recap")["000001.SZ"]
        assert pos_after["qty"] == 0 and pos_after["evening_stop_price"] is None


def test_paper_auto_1430_live_gate_recovery_w_dedup_and_same_day_locks(tmp_path: Path):
    owner = UserContext("f" * 32, "guest", tmp_path)
    with user_scope(owner):
        paper.create_account(tmp_path, 100_000.0, account_id="tail_acc")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "尾盘全池", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "market",
            "cooldown_days": 0,
        }, account_id="tail_acc")

        # 1) 早盘 09:25 熔断，但 14:30 实时修复 open_allowed=True -> 14:30 允许买入当日 W 轨 300010.SZ
        slot_0925_closed = {
            "previous_trade_date": "2026-11-02",
            "decision": {"pre_ok": False, "no_open": True, "position_cap": 0.0},
            "payload": {"items": []},
        }
        slot_1430_open = {
            "previous_trade_date": "2026-11-02",
            "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.40},
            "payload": {
                "open_allowed": True,
                "gem_washout_candidates": [
                    {"symbol": "300010.SZ", "price": 12.0, "support_price": 11.9, "stop_price": 11.4},
                ],
                "pullback_candidates": [],
            },
        }
        evs_d = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"300010.SZ": 12.0},
            now=datetime(2026, 11, 3, 14, 30, 5, tzinfo=CN_TZ),
            slot_0925=slot_0925_closed, slot_1430=slot_1430_open,
            report={"records": []}, account_ids=["tail_acc"],
        )
        assert any(e["type"] == "fill" and e["symbol"] == "300010.SZ" for e in evs_d)
        assert paper.load_positions(tmp_path, "tail_acc")["300010.SZ"]["qty"] > 0

        # 2) 次日 D+1 晚报里也出现同一 W 股 300010.SZ：跨日持仓去重必须跳过不双买
        w_report_d1 = {
            "trade_date": "2026-11-03",
            "records": [{
                "symbol": "300010.SZ", "selected": True,
                "observation": {"pool": {"id": "W"}, "next_day_plan": {"support_price": 12.0, "stop_price": 11.4}},
            }],
        }
        rebound_w = _make_minute_bars(
            "300010.SZ", "2026-11-04",
            closes=[12.0, 11.8, 11.7, 11.8, 11.9, 12.1],
            opens=[12.0, 11.9, 11.8, 11.7, 11.8, 11.9],
            lows=[11.9, 11.7, 11.6, 11.7, 11.8, 11.9],
        )
        evs_dup = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 4), {"300010.SZ": 12.1},
            feature_frames={"300010.SZ": rebound_w},
            now=datetime(2026, 11, 4, 10, 5, tzinfo=CN_TZ),
            slot_0925={"previous_trade_date": "2026-11-03", "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.6}, "payload": {"items": []}},
            report=w_report_d1, account_ids=["tail_acc"],
        )
        assert evs_dup == []

        # 3) D+1 破止损 11.4 卖出后，同日剩余时段（含 14:30 尾盘）禁止再买回 300010.SZ
        evs_stop = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 4), {"300010.SZ": 11.2},
            feature_frames={"300010.SZ": rebound_w},
            now=datetime(2026, 11, 4, 10, 20, tzinfo=CN_TZ),
            slot_0925={"previous_trade_date": "2026-11-03", "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.6}, "payload": {"items": []}},
            report=w_report_d1, prev_close_map={"300010.SZ": 12.0}, account_ids=["tail_acc"],
        )
        assert any(e["type"] == "fill" and e["side"] == "sell" for e in evs_stop)
        assert paper.load_positions(tmp_path, "tail_acc")["300010.SZ"]["qty"] == 0

        evs_rebuy = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 4), {"300010.SZ": 12.1},
            feature_frames={"300010.SZ": rebound_w},
            now=datetime(2026, 11, 4, 14, 30, 5, tzinfo=CN_TZ),
            slot_0925={"previous_trade_date": "2026-11-03", "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.6}, "payload": {"items": []}},
            slot_1430={
                "previous_trade_date": "2026-11-03",
                "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.6},
                "payload": {
                    "open_allowed": True,
                    "gem_washout_candidates": [{"symbol": "300010.SZ", "price": 12.1, "stop_price": 11.4}],
                    "pullback_candidates": [],
                },
            },
            report=w_report_d1, account_ids=["tail_acc"],
        )
        assert evs_rebuy == []


def test_paper_api_auto_rules_evening_plan_crud_and_export_baseline_v5(tmp_path: Path, monkeypatch):
    owner = UserContext("1" * 32, "guest", tmp_path)
    app = FastAPI()
    app.include_router(paper_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    with user_scope(owner), TestClient(app) as client:
        paper.create_account(tmp_path, 100_000.0, account_id="default")
        create_resp = client.post("/api/paper/auto_rules", json={
            "name": "晚报v5跟单",
            "match_kind": "evening_plan",
            "match_id": "A,B,W",
            "side": "auto",
            "size_mode": "evening_cap",
            "order_type": "market",
            "cooldown_days": 1,
            "max_positions": 5,
            "respect_recap_warnings": True,
        })
        assert create_resp.status_code == 200
        created = create_resp.json()["rule"]
        assert created["respect_recap_warnings"] is True
        assert created["match_kind"] == "evening_plan"
        assert created["size_mode"] == "evening_cap"

        upd_resp = client.put(f"/api/paper/auto_rules/{created['id']}", json={
            "name": "晚报v5全池",
            "match_kind": "evening_plan",
            "match_id": "all",
            "side": "auto",
            "size_mode": "evening_cap",
            "order_type": "market",
            "cooldown_days": 0,
            "max_positions": 8,
            "respect_recap_warnings": False,
        })
        assert upd_resp.status_code == 200
        updated = upd_resp.json()["rule"]
        assert updated["id"] == created["id"]
        assert updated["created_at"] == created["created_at"]
        assert updated["match_id"] == "all"
        assert updated["respect_recap_warnings"] is False

        listed = client.get("/api/paper/auto_rules").json()["rules"]
        assert len(listed) == 1 and listed[0]["respect_recap_warnings"] is False
        assert client.put("/api/paper/auto_rules/arule_missing", json={
            "name": "x", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "market",
        }).status_code == 404

    # 校验 export_evening_baseline.py 已包含 mainline-track-v5 白名单
    baseline_script = Path(__file__).resolve().parents[1] / "scripts" / "export_evening_baseline.py"
    assert '"mainline-track-v5"' in baseline_script.read_text(encoding="utf-8")


def test_1430_slot_recomputes_live_decision_and_excludes_0925_negative_actions(tmp_path: Path):
    days = ["2026-10-28", "2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03"]
    _seed_calendar(tmp_path, days)
    market_eye.save_snapshot(tmp_path, {
        "version": market_eye.VERSION, "trade_date": "2026-11-02", "slot": "close",
        "breadth": {"state": "strong", "active_non_st": 4500},
        "sentiment": {"phase": "ignite", "loss_effect_trend": "stable"},
        "index_waves": {"000001.SH": {"regime": "下杀", "pattern": "锯齿"}},
    })
    # 写入最近 4 个正式交易日指数日线，验证 14:30 零网络现算 sh_above_ma5 / cyb_above_ma5
    for d_str in days[:-1]:
        p_idx = tmp_path / "kline_index_daily" / f"date={d_str}" / "part.parquet"
        p_idx.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame([
            {"symbol": "000001.SH", "date": date.fromisoformat(d_str), "open": 3000.0, "high": 3010.0, "low": 2990.0, "close": 3000.0, "volume": 1e9, "amount": 1e11, "quote_ts": None},
            {"symbol": "399006.SZ", "date": date.fromisoformat(d_str), "open": 2000.0, "high": 2010.0, "low": 1990.0, "close": 2000.0, "volume": 1e9, "amount": 1e11, "quote_ts": None},
        ]).with_columns(pl.col("quote_ts").cast(pl.Int64)).write_parquet(p_idx)

    # 写入 09:25 槽：000002.SZ 被 chase_guard 拦截，000003.SZ 达标
    evening_report_intraday.save_intraday_slot(tmp_path, "2026-11-03", "0925", {
        "version": evening_report_intraday.INTRADAY_VERSION,
        "date": "2026-11-03",
        "slot": "0925",
        "previous_trade_date": "2026-11-02",
        "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.6},
        "payload": {
            "items": [
                {"symbol": "000002.SZ", "action": "chase_guard"},
                {"symbol": "000003.SZ", "action": "qualified"},
                {"symbol": "000004.SZ", "action": "qualified"},
            ],
        },
    })
    report = {
        "trade_date": "2026-11-02",
        "records": [
            {"symbol": "000002.SZ", "name": "被拦B", "selected": True,
             "observation": {"pool": {"id": "B"}, "niche": {"id": "dragon"}, "next_day_plan": {"support_price": 20.0, "stop_price": 19.0}}},
            {"symbol": "000003.SZ", "name": "达标B", "selected": True,
             "observation": {"pool": {"id": "B"}, "niche": {"id": "dragon"}, "next_day_plan": {"support_price": 20.0, "stop_price": 19.0}}},
            {"symbol": "000004.SZ", "name": "低于VWAP", "selected": True,
             "observation": {"pool": {"id": "B"}, "niche": {"id": "dragon"}, "next_day_plan": {"support_price": 20.0, "stop_price": 19.0}}},
        ],
    }
    live_rows = [
        {"symbol": "000002.SZ", "prev_close": 20.0, "raw_close": 20.1, "close": 20.1, "raw_high": 20.3, "high": 20.3,
         "raw_low": 19.6, "low": 19.6, "volume": 500_000.0, "amount": 20.0 * 500_000.0 * 100.0},
        {"symbol": "000003.SZ", "prev_close": 20.0, "raw_close": 20.1, "close": 20.1, "raw_high": 20.3, "high": 20.3,
         "raw_low": 19.6, "low": 19.6, "volume": 500_000.0, "amount": 20.0 * 500_000.0 * 100.0},
        # 000004.SZ 现价 19.5 < 0.99 * vwap(20.0) = 19.8，应被 confirm_tail_1430_pullback_entry 过滤
        {"symbol": "000004.SZ", "prev_close": 20.0, "raw_close": 19.5, "close": 19.5, "raw_high": 19.8, "high": 19.8,
         "raw_low": 19.1, "low": 19.1, "volume": 500_000.0, "amount": 20.0 * 500_000.0 * 100.0},
    ]
    fake_qs = SimpleNamespace(
        get_index_quotes=lambda _syms: pl.DataFrame([
            {"symbol": "000001.SH", "close": 3050.0},
            {"symbol": "399006.SZ", "close": 2060.0},
        ]),
    )
    doc = evening_report_intraday.build_1430_slot(
        KlineRepository(DataStore(tmp_path)),
        fake_qs,
        date(2026, 11, 3),
        live_frame=pl.DataFrame(live_rows),
        report=report,
        send_brief=False,
    )
    assert doc is not None
    assert doc["market_eye"]["breadth"]["active_non_st"] == 3
    assert doc["market_eye"]["index_context"]["sh_above_ma5"] is True
    assert doc["market_eye"]["index_context"]["cyb_above_ma5"] is True
    # ignite_repair + 双指数站上 MA5 + strong 宽度 -> 触发反转波浪滞后豁免，不扣 0.2
    assert doc["decision"]["flags"]["reversal_wave_lag_exempt"] is True
    assert doc["decision"]["position_cap"] == pytest.approx(0.6)
    assert [c["symbol"] for c in doc["payload"]["pullback_candidates"]] == ["000003.SZ"]


def test_0925_recap_risk_falls_back_to_ext_gn_ths_timeseries_without_readiness(tmp_path: Path):
    """回归：无 readiness(prev_day) 时，无 primary_branch 的独立 W/S 股从 ext_gn_ths/timeseries 解析展示概念。"""
    from app.services import ext_presets

    _seed_calendar(tmp_path, ["2026-11-02", "2026-11-03"])
    preset = ext_presets.get_preset("ext_gn_ths")
    prepared = ext_presets.PreparedPreset(
        preset,
        [
            {"股票代码": "300010.SZ", "股票简称": "独立全负", "所属概念": "伪概念;一波流", "symbol": "300010.SZ", "code": "300010"},
            {"股票代码": "300011.SZ", "股票简称": "独立混合", "所属概念": "伪概念;真主线", "symbol": "300011.SZ", "code": "300011"},
        ],
    )
    ext_presets.commit_prepared_preset(prepared, tmp_path, target_day=date(2026, 11, 2))
    assert EveningReportStore(tmp_path).readiness("2026-11-02") is None

    atomic_json(recap_pipeline.archive_path(tmp_path, "2026-11-02"), {
        "version": "recap-pipeline-v2",
        "as_of": "2026-11-02",
        "status": "completed",
        "stages": {
            "branch_verdict": {
                "status": "done",
                "output": {
                    "branch_verdicts": [
                        {"sector_id": "伪概念", "sector_name": "伪概念", "tag": "主线证伪降级轮动", "reason": "x"},
                        {"sector_id": "一波流", "sector_name": "一波流", "tag": "一波流套利", "reason": "x"},
                        {"sector_id": "真主线", "sector_name": "真主线", "tag": "真主线扩张", "reason": "x"},
                    ],
                },
            },
            "core_expectation": {"status": "done", "output": {"stock_warnings": []}},
        },
    })
    report = {
        "trade_date": "2026-11-02",
        "next_trade_date": "2026-11-03",
        "records": [
            {"symbol": "300010.SZ", "name": "独立全负", "selected": True,
             "observation": {"pool": {"id": "W"}, "next_day_plan": {"support_price": 20.0, "stop_price": 19.0}}},
            {"symbol": "300011.SZ", "name": "独立混合", "selected": True,
             "observation": {"pool": {"id": "W"}, "next_day_plan": {"support_price": 20.0, "stop_price": 19.0}}},
        ],
    }
    auc = pl.DataFrame([
        {"symbol": "300010.SZ", "prev_close": 20.0, "auction_price": 20.1, "open_gap_pct": 0.005},
        {"symbol": "300011.SZ", "prev_close": 20.0, "auction_price": 20.1, "open_gap_pct": 0.005},
    ])
    doc = evening_report_intraday.build_0925_slot(
        KlineRepository(DataStore(tmp_path)), date(2026, 11, 3), auc,
        index_quotes={"sh_gap": 0.002, "cyb_gap": 0.002}, report=report, send_brief=False,
    )
    risks = {it["symbol"]: it["recap_risk"] for it in doc["payload"]["items"]}
    assert risks["300010.SZ"]["branch_falsified"] is True
    assert set(risks["300010.SZ"]["tags"]) == {"主线证伪降级轮动", "一波流套利"}
    assert risks["300011.SZ"]["branch_falsified"] is False
    assert risks["300011.SZ"]["tags"] == []


def test_paper_auto_rejected_buy_attempted_at_most_once_same_day(tmp_path: Path, monkeypatch):
    """回归：paper.create_order 拒单后同日仅试 1 次，后续行情轮询不得重复刷单。"""
    owner = UserContext("2" * 32, "guest", tmp_path)
    with user_scope(owner):
        # 权益 100000（已有持仓 90000 + 现金 10000），单票上限 15000，买 100 股*100 元=10000 元+佣金滑点触发资金不足拒单
        paper.create_account(tmp_path, 100_000.0, account_id="tight_cash")
        paper._append_fill(tmp_path, {
            "seq": 1, "ts": "2026-11-02T10:00:00+08:00", "date": "2026-11-02",
            "order_id": "o_exist", "symbol": "600001.SH", "asset_type": "stock",
            "side": "buy", "qty": 900, "price": 100.0, "fee": 0.0, "kind": "fill",
        }, account_id="tight_cash")
        positions, cash = paper.replay_positions(tmp_path, account_id="tight_cash")
        acc = paper.get_account(tmp_path, "tight_cash")
        acc["cash"] = cash
        paper.save_account(tmp_path, acc, "tight_cash")
        paper._write_positions(tmp_path, positions, "tight_cash")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "晚报紧资金", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "fixed_amount", "size_value": 10_000.0,
            "order_type": "market", "cooldown_days": 0,
        }, account_id="tight_cash")

        orig_create = paper.create_order
        calls = {"n": 0}

        def tracked_create(*args, **kwargs):
            calls["n"] += 1
            return orig_create(*args, **kwargs)

        monkeypatch.setattr(paper, "create_order", tracked_create)
        slot_0925 = {
            "previous_trade_date": "2026-11-02",
            "decision": {"pre_ok": True, "no_open": False, "position_cap": 1.0},
            "payload": {"items": []},
        }
        slot_1430 = {
            "previous_trade_date": "2026-11-02",
            "decision": {"pre_ok": True, "no_open": False, "position_cap": 1.0},
            "payload": {
                "open_allowed": True,
                "gem_washout_candidates": [{"symbol": "300020.SZ", "price": 100.0, "stop_price": 95.0}],
                "pullback_candidates": [],
            },
        }
        for minute in (30, 31, 32):
            evs = paper_auto.evaluate_evening_intraday_for_user(
                tmp_path, date(2026, 11, 3), {"600001.SH": 100.0, "300020.SZ": 100.0},
                now=datetime(2026, 11, 3, 14, minute, 5, tzinfo=CN_TZ),
                slot_0925=slot_0925, slot_1430=slot_1430,
                report={"records": []}, account_ids=["tight_cash"],
            )
            assert evs == []
        assert calls["n"] == 1


def test_p1_1_concurrent_1430_slot_and_quote_poll_no_double_buy_over_cap(
    tmp_path: Path, monkeypatch,
):
    """回归 P1 #1：14:30 主动触发与行情轮询并发碰撞时，账户级锁保证最多创建并成交 1 单且不破 15k 上限。"""
    import threading
    import time

    _seed_calendar(tmp_path, ["2026-11-02", "2026-11-03"])
    store = auth.AuthStore(tmp_path)
    admin = store.bootstrap("adm_race", "password12345")
    user = UserContext(admin["id"], "admin", tmp_path)
    with user_scope(user):
        paper.create_account(tmp_path, 100_000.0, account_id="race_acc")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "并发1430测试", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "market",
            "cooldown_days": 0,
        }, account_id="race_acc")

    slot_0925 = {
        "previous_trade_date": "2026-11-02",
        "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.40},
        "payload": {"items": []},
    }
    slot_1430 = {
        "previous_trade_date": "2026-11-02",
        "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.40},
        "payload": {
            "open_allowed": True,
            "gem_washout_candidates": [
                {"symbol": "300010.SZ", "price": 12.0, "vwap": 12.0, "support_price": 11.9, "stop_price": 11.4},
            ],
            "pullback_candidates": [],
        },
    }
    prices = {"300010.SZ": 12.0}
    orig_create = paper.create_order
    orig_eval = paper.evaluate_intraday
    eval_lock_states: list[bool] = []

    def slow_create(*args, **kwargs):
        time.sleep(0.03)
        return orig_create(*args, **kwargs)

    def tracked_eval(*args, **kwargs):
        # PAPER_LOCK 为 RLock：另一线程在超时内能拿到锁，即可严格证明当前线程调用 evaluate_intraday 时未持锁。
        eval_lock_states.append(_paper_lock_not_owned_by_current_thread())
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(paper, "create_order", slow_create)
    monkeypatch.setattr(paper, "evaluate_intraday", tracked_eval)

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker_1430():
        try:
            barrier.wait(timeout=5)
            paper_auto.execute_evening_1430_for_all_accounts(
                tmp_path, date(2026, 11, 3), prices,
                slot_1430=slot_1430, slot_0925=slot_0925, report={"records": []},
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def worker_poll():
        try:
            with user_scope(user):
                barrier.wait(timeout=5)
                paper_auto.evaluate_evening_intraday_for_user(
                    tmp_path, date(2026, 11, 3), prices,
                    now=datetime(2026, 11, 3, 14, 30, 5, tzinfo=CN_TZ),
                    slot_0925=slot_0925, slot_1430=slot_1430,
                    report={"records": []}, account_ids=["race_acc"],
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=worker_1430)
    t2 = threading.Thread(target=worker_poll)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert errors == []

    with user_scope(user):
        orders = paper.load_orders(tmp_path, "race_acc")
        pos = paper.load_positions(tmp_path, "race_acc")["300010.SZ"]
        assert len(orders) == 1
        assert orders[0]["status"] == "filled"
        assert orders[0]["qty"] == 1200
        assert pos["qty"] == 1200
        assert pos["qty"] * 12.0 <= 15_000.0
    assert eval_lock_states and all(acquired is True for acquired in eval_lock_states)


def test_p1_2_no_stale_0935_signal_replay_or_below_stop_buy_and_monitor_alert(tmp_path: Path):
    """回归 P1 #2a：09:35 曾确认但 09:41 跌破止损（11.2056 < 11.40）时，实盘不买单且托管监控不告警；历史首触发函数保持不变。"""
    from app.strategy.intraday_features import confirm_intraday_dip_5m_entry

    _seed_calendar(tmp_path, ["2026-11-02", "2026-11-03"])
    store = auth.AuthStore(tmp_path)
    admin = store.bootstrap("adm_p12a", "password12345")
    report = {
        "trade_date": "2026-11-02",
        "next_trade_date": "2026-11-03",
        "version": "c" * 32,
        "records": [
            _report_record("000001.SZ", "A", next_day_plan={"support_price": 12.0, "stop_price": 11.40}),
            _report_record("000002.SZ", "B", next_day_plan={"support_price": 12.0, "stop_price": 11.40}),
        ],
    }
    assert evening_report_monitor.sync_after_publication(tmp_path, report)

    # 09:30..09:35 触发 5m 右侧低吸（idx=5: close=12.05 > support=12.0, ret_5m>0），随后 09:36..09:41 破位至 11.2056 < 11.40
    dip_bars_0935 = _make_minute_bars(
        "000002.SZ", "2026-11-03",
        closes=[12.00, 11.90, 11.80, 11.85, 11.95, 12.05],
        opens=[12.00, 11.95, 11.90, 11.80, 11.85, 11.95],
        lows=[11.92, 11.85, 11.75, 11.78, 11.84, 11.94],
    )
    dip_bars_0941 = _make_minute_bars(
        "000002.SZ", "2026-11-03",
        closes=[12.00, 11.90, 11.80, 11.85, 11.95, 12.05, 11.90, 11.75, 11.60, 11.48, 11.35, 11.2056],
        opens=[12.00, 11.95, 11.90, 11.80, 11.85, 11.95, 12.05, 11.90, 11.75, 11.60, 11.48, 11.35],
        lows=[11.92, 11.85, 11.75, 11.78, 11.84, 11.94, 11.88, 11.70, 11.55, 11.45, 11.30, 11.2056],
    )
    # 确认回测历史首触发函数仍保持不变（命中 09:35）
    hist_hit = confirm_intraday_dip_5m_entry(dip_bars_0941, 12.0, 11.40)
    assert hist_hit is not None and hist_hit["idx"] == 5

    # A 池：09:35 曾放量突破，随后 09:41 跌破止损 11.40
    attack_0941 = pl.DataFrame({
        "symbol": ["000001.SZ"] * 12,
        "datetime": [datetime(2026, 11, 3, 9, 30) + timedelta(minutes=i) for i in range(12)],
        "price": [11.9, 11.95, 12.0, 12.02, 12.05, 12.20, 12.0, 11.8, 11.6, 11.5, 11.35, 11.2056],
        "vwap": [11.95] * 12,
        "vol_ratio_5m_today": [1.0, 1.0, 1.0, 1.0, 1.5, 3.0, 1.2, 1.0, 0.9, 0.8, 0.8, 0.7],
        "pct_vs_prev_close": [0.01, 0.01, 0.01, 0.01, 0.01, 0.02, 0.01, 0.0, -0.01, -0.02, -0.03, -0.05],
    })
    assert paper_auto.confirm_evening_attack_5m_entry(attack_0941) is not None

    slot_0925 = {
        "previous_trade_date": "2026-11-02",
        "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.60},
        "payload": {"items": []},
    }
    user = UserContext(admin["id"], "admin", tmp_path)
    with user_scope(user):
        paper.create_account(tmp_path, 100_000.0, account_id="live_acc")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "早盘实时校验", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "market", "cooldown_days": 0,
        }, account_id="live_acc")
        rules = monitor_rules.load_all(tmp_path)

        # 1) 09:41 破位后：paper_auto 不买单，托管低吸监控也不告警
        now_0942 = datetime(2026, 11, 3, 9, 42, tzinfo=CN_TZ)
        now_0936 = datetime(2026, 11, 3, 9, 36, tzinfo=CN_TZ)
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules, {"000002.SZ": dip_bars_0941}, tmp_path, "2026-11-03", now=now_0942,
        ) == set()
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules, {"000002.SZ": dip_bars_0941}, tmp_path, "2026-11-03",
            prices={"000002.SZ": 11.2056}, now=now_0942,
        ) == set()
        evs_stale = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"000001.SZ": 11.2056, "000002.SZ": 11.2056},
            feature_frames={"000001.SZ": attack_0941, "000002.SZ": dip_bars_0941},
            now=now_0942,
            slot_0925=slot_0925, report=report, account_ids=["live_acc"],
        )
        assert evs_stale == []

        # 2) 即便最新完成 bar 仍是 09:35 确认，但现价已破止损 11.2056 < 11.40：不买且不告警
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules, {"000002.SZ": dip_bars_0935}, tmp_path, "2026-11-03",
            prices={"000002.SZ": 11.2056}, now=now_0936,
        ) == set()
        evs_live_break = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"000002.SZ": 11.2056},
            feature_frames={"000002.SZ": dip_bars_0935},
            now=now_0936,
            slot_0925=slot_0925, report=report, account_ids=["live_acc"],
        )
        assert evs_live_break == []
        assert paper.load_orders(tmp_path, "live_acc") == []

        # 3) 正向用例：09:35 最新 bar 确认且现价 12.05 >= stop(11.40) -> 托管告警与买单均成功
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules, {"000002.SZ": dip_bars_0935}, tmp_path, "2026-11-03",
            prices={"000002.SZ": 12.05}, now=now_0936,
        ) == {"000002.SZ"}
        evs_ok = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"000002.SZ": 12.05},
            feature_frames={"000002.SZ": dip_bars_0935},
            now=now_0936,
            slot_0925=slot_0925, report=report, account_ids=["live_acc"],
        )
        assert any(e["type"] == "fill" and e["symbol"] == "000002.SZ" for e in evs_ok)


def test_p1_2_tail_1430_window_and_live_price_revalidation_keep_stop_running(tmp_path: Path):
    """回归 P1 #2b：14:30 尾盘买单仅限 14:30..14:35 窗口且下单前复核现价（止损/VWAP/支撑上界），14:50 止损仍持续生效。"""
    owner = UserContext("7" * 32, "guest", tmp_path)
    with user_scope(owner):
        paper.create_account(tmp_path, 100_000.0, account_id="tail_win")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "尾盘窗口校验", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "market", "cooldown_days": 0,
        }, account_id="tail_win")
        # 预置跨日持仓 600500.SH（evening_stop_price=15.0），用于验证 14:50 止损仍持续生效
        paper._append_fill(tmp_path, {
            "seq": 1, "ts": "2026-11-02T14:30:05+08:00", "date": "2026-11-02",
            "order_id": "o_prev", "symbol": "600500.SH", "asset_type": "stock",
            "side": "buy", "qty": 200, "price": 15.5, "fee": 5.0,
            "kind": "fill", "evening_stop_price": 15.0,
        }, account_id="tail_win")
        paper._materialize(tmp_path, "tail_win")

        slot_1430 = {
            "previous_trade_date": "2026-11-02",
            "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.60},
            "payload": {
                "open_allowed": True,
                "gem_washout_candidates": [
                    {"symbol": "300010.SZ", "price": 12.0, "vwap": 12.0, "support_price": 11.9, "stop_price": 11.40},
                ],
                "pullback_candidates": [
                    {"symbol": "000002.SZ", "pool": "B", "price": 20.0, "vwap": 20.0, "support_price": 20.0, "stop_price": 19.0},
                ],
            },
        }
        slot_0925 = {
            "previous_trade_date": "2026-11-02",
            "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.60},
            "payload": {"items": []},
        }

        # 1) 14:50（超出 14:30..14:35 窗口）：即便 300010.SZ 价格正常或破止损均不买；同时 600500.SH 破止损 14.5 < 15.0 立即卖出
        evs_1450 = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3),
            {"300010.SZ": 11.1055, "000002.SZ": 20.0, "600500.SH": 14.5},
            now=datetime(2026, 11, 3, 14, 50, tzinfo=CN_TZ),
            slot_0925=slot_0925, slot_1430=slot_1430,
            report={"records": []}, prev_close_map={"600500.SH": 15.5}, account_ids=["tail_win"],
        )
        assert [e["symbol"] for e in evs_1450 if e["type"] == "fill" and e["side"] == "sell"] == ["600500.SH"]
        assert [o for o in paper.load_orders(tmp_path, "tail_win") if o["side"] == "buy"] == []

        # 2) 14:32 窗口内但现价破止损（11.1055 < 11.40）或 pullback 追高（20.5 > 20.0*1.02）均拒绝买入
        evs_bad_px = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"300010.SZ": 11.1055, "000002.SZ": 20.50},
            now=datetime(2026, 11, 3, 14, 32, tzinfo=CN_TZ),
            slot_0925=slot_0925, slot_1430=slot_1430,
            report={"records": []}, account_ids=["tail_win"],
        )
        assert evs_bad_px == []

        # 3) 14:32 窗口内但现价低于 0.99 * vwap（11.80 < 11.88）同样拒绝买入
        evs_below_vwap = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"300010.SZ": 11.80, "000002.SZ": 19.70},
            now=datetime(2026, 11, 3, 14, 32, tzinfo=CN_TZ),
            slot_0925=slot_0925, slot_1430=slot_1430,
            report={"records": []}, account_ids=["tail_win"],
        )
        assert evs_below_vwap == []

        # 4) 正向用例：14:32 窗口内且现价合规（300010.SZ=12.0 >= 11.4 & >= 11.88；000002.SZ=20.2 <= 20.4）-> 双双成交
        evs_valid = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"300010.SZ": 12.0, "000002.SZ": 20.2},
            now=datetime(2026, 11, 3, 14, 32, tzinfo=CN_TZ),
            slot_0925=slot_0925, slot_1430=slot_1430,
            report={"records": []}, account_ids=["tail_win"],
        )
        bought = {e["symbol"] for e in evs_valid if e["type"] == "fill" and e["side"] == "buy"}
        assert bought == {"300010.SZ", "000002.SZ"}


def test_p1_3_missing_0925_slot_fail_closed_morning_keeps_stop_and_1430_recap_gate(tmp_path: Path):
    """回归 P1 #3：缺失 09:25 槽时早盘新买 fail-closed（不回退昨日心法）、跨日止损照常运行，14:30 独立门控并仍执行复盘风险拦截。"""
    days = ["2026-10-28", "2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03"]
    _seed_calendar(tmp_path, days)
    market_eye.save_snapshot(tmp_path, {
        "version": market_eye.VERSION, "trade_date": "2026-11-02", "slot": "close",
        "breadth": {"state": "strong", "active_non_st": 4500},
        "sentiment": {"phase": "rally", "loss_effect_trend": "stable"},
        "index_waves": {},
    })
    # 前一日复盘归档：000002.SZ 与 300011.SZ 为负向个股预警，000001.SZ 与 000003.SZ 无风险
    atomic_json(recap_pipeline.archive_path(tmp_path, "2026-11-02"), {
        "version": "recap-pipeline-v2",
        "as_of": "2026-11-02",
        "status": "completed",
        "stages": {
            "branch_verdict": {"status": "done", "output": {"branch_verdicts": []}},
            "core_expectation": {
                "status": "done",
                "output": {
                    "stock_warnings": [
                        {"symbol": "000002.SZ", "name": "预警B", "polarity": "negative_warning", "tag": "只跟跌不跟涨", "reason": "x"},
                        {"symbol": "300011.SZ", "name": "预警W", "polarity": "negative_warning", "tag": "跟风承压", "reason": "x"},
                    ],
                },
            },
        },
    })
    report = {
        "trade_date": "2026-11-02",
        "next_trade_date": "2026-11-03",
        # 昨日收盘心法为可开仓，缺失今日 09:25 槽时绝不允许回退使用它
        "mindset_decision": {"pre_ok": True, "no_open": False, "position_cap": 0.60},
        "records": [
            _report_record("000001.SZ", "A", niche={"id": "dragon"}, next_day_plan={"support_price": 10.0, "stop_price": 9.5}),
            _report_record("000002.SZ", "B", niche={"id": "dragon"}, next_day_plan={"support_price": 20.0, "stop_price": 19.0}),
            _report_record("000003.SZ", "B", niche={"id": "dragon"}, next_day_plan={"support_price": 20.0, "stop_price": 19.0}),
        ],
    }

    store = auth.AuthStore(tmp_path)
    admin = store.bootstrap("adm_p13", "password12345")
    user = UserContext(admin["id"], "admin", tmp_path)
    with user_scope(user):
        paper.create_account(tmp_path, 100_000.0, account_id="strict_acc")
        paper.create_account(tmp_path, 100_000.0, account_id="loose_acc")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "严格防复盘预警", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "market",
            "cooldown_days": 0, "respect_recap_warnings": True,
        }, account_id="strict_acc")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "不拦复盘预警", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "market",
            "cooldown_days": 0, "respect_recap_warnings": False,
        }, account_id="loose_acc")
        # 跨日持仓 600500.SH，验证缺失 09:25 槽时止损照常触发
        paper._append_fill(tmp_path, {
            "seq": 1, "ts": "2026-11-02T10:00:00+08:00", "date": "2026-11-02",
            "order_id": "o_hold", "symbol": "600500.SH", "asset_type": "stock",
            "side": "buy", "qty": 200, "price": 16.0, "fee": 5.0,
            "kind": "fill", "evening_stop_price": 15.0,
        }, account_id="strict_acc")
        paper._materialize(tmp_path, "strict_acc")

        # 确认磁盘上无今日 09:25 槽
        assert evening_report_intraday.load_intraday_slot(tmp_path, "2026-11-03", "0925") is None

        am_dt = [datetime(2026, 11, 3, 9, 30) + timedelta(minutes=i) for i in range(6)]
        frames = {
            "000001.SZ": pl.DataFrame({
                "symbol": ["000001.SZ"] * 6, "datetime": am_dt,
                "price": [10.2] * 6, "vwap": [10.0] * 6,
                "vol_ratio_5m_today": [1.0, 1.0, 1.0, 1.0, 2.5, 2.5],
                "pct_vs_prev_close": [0.02] * 6,
            }),
            "000002.SZ": _make_minute_bars(
                "000002.SZ", "2026-11-03",
                closes=[20.0, 19.7, 19.6, 19.7, 19.9, 20.2],
                opens=[20.0, 19.9, 19.7, 19.6, 19.7, 19.9],
                lows=[19.8, 19.6, 19.5, 19.55, 19.65, 19.85],
            ),
            "000003.SZ": _make_minute_bars(
                "000003.SZ", "2026-11-03",
                closes=[20.0, 19.7, 19.6, 19.7, 19.9, 20.2],
                opens=[20.0, 19.9, 19.7, 19.6, 19.7, 19.9],
                lows=[19.8, 19.6, 19.5, 19.55, 19.65, 19.85],
            ),
        }

        # 1) 早盘 10:05 缺失 09:25 槽：无论预警股还是干净股均禁止新买，但跨日止损 600500.SH 正常卖出成交
        evs_am = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3),
            {"000001.SZ": 10.2, "000002.SZ": 20.2, "000003.SZ": 20.2, "600500.SH": 14.5},
            feature_frames=frames,
            now=datetime(2026, 11, 3, 10, 5, tzinfo=CN_TZ),
            slot_0925=None, report=report,
            prev_close_map={"600500.SH": 16.0},
            account_ids=["strict_acc", "loose_acc"],
        )
        assert [e["symbol"] for e in evs_am if e["type"] == "fill" and e["side"] == "sell"] == ["600500.SH"]
        assert [o for o in paper.load_orders(tmp_path, "strict_acc") if o["side"] == "buy"] == []
        assert [o for o in paper.load_orders(tmp_path, "loose_acc") if o["side"] == "buy"] == []

    # 2) 14:30 build_1430_slot 在 09:25 槽仍缺失时独立运行，直接解析前日复盘归档并隔离账户开关
    live_1430 = pl.DataFrame([
        {"symbol": "000002.SZ", "prev_close": 20.0, "raw_close": 20.1, "close": 20.1,
         "raw_high": 20.3, "high": 20.3, "raw_low": 19.6, "low": 19.6,
         "volume": 500_000.0, "amount": 20.0 * 500_000.0 * 100.0},
        {"symbol": "000003.SZ", "prev_close": 20.0, "raw_close": 20.1, "close": 20.1,
         "raw_high": 20.3, "high": 20.3, "raw_low": 19.6, "low": 19.6,
         "volume": 500_000.0, "amount": 20.0 * 500_000.0 * 100.0},
    ])
    doc_1430 = evening_report_intraday.build_1430_slot(
        KlineRepository(DataStore(tmp_path)), None, date(2026, 11, 3),
        live_frame=live_1430, report=report, send_brief=False,
    )
    assert doc_1430 is not None and doc_1430["payload"]["open_allowed"] is True
    pb_risks = {c["symbol"]: c["recap_risk"] for c in doc_1430["payload"]["pullback_candidates"]}
    assert pb_risks["000002.SZ"]["stock_warned"] is True
    assert pb_risks["000003.SZ"]["stock_warned"] is False

    with user_scope(user):
        strict_buys = {o["symbol"] for o in paper.load_orders(tmp_path, "strict_acc") if o["side"] == "buy"}
        loose_buys = {o["symbol"] for o in paper.load_orders(tmp_path, "loose_acc") if o["side"] == "buy"}
        assert strict_buys == {"000003.SZ"}
        assert loose_buys == {"000002.SZ", "000003.SZ"}

        # 3) 若 14:30 候选未携带内联 recap_risk 且 09:25 槽缺失，评估器仍直读前日复盘归档拦下 300011.SZ
        slot_1430_no_inline_risk = {
            "previous_trade_date": "2026-11-02",
            "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.60},
            "payload": {
                "open_allowed": True,
                "gem_washout_candidates": [
                    {"symbol": "300011.SZ", "price": 12.0, "vwap": 12.0, "stop_price": 11.4},
                ],
                "pullback_candidates": [],
            },
        }
        evs_w = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"300011.SZ": 12.0},
            now=datetime(2026, 11, 3, 14, 31, tzinfo=CN_TZ),
            slot_0925=None, slot_1430=slot_1430_no_inline_risk,
            report=report, account_ids=["strict_acc"],
        )
        assert evs_w == []


def _paper_lock_not_owned_by_current_thread() -> bool:
    """若当前线程正持有 PAPER_LOCK（RLock），子线程在当前线程 join 等待期间必然无法获取锁。"""
    import threading

    acquired = False

    def _probe():
        nonlocal acquired
        if paper.PAPER_LOCK.acquire(timeout=2.0):
            acquired = True
            paper.PAPER_LOCK.release()

    t = threading.Thread(target=_probe)
    t.start()
    t.join(timeout=3.0)
    return acquired


def _seed_100k_account_with_20k_holding(tmp_path: Path, account_id: str) -> None:
    paper.create_account(tmp_path, 100_000.0, account_id=account_id)
    paper._append_fill(tmp_path, {
        "seq": 1, "ts": "2026-11-02T10:00:00+08:00", "date": "2026-11-02",
        "order_id": "o_base", "symbol": "600001.SH", "asset_type": "stock",
        "side": "buy", "qty": 1000, "price": 20.0, "fee": 0.0, "kind": "fill",
    }, account_id=account_id)
    positions, cash = paper.replay_positions(tmp_path, account_id=account_id)
    acc = paper.get_account(tmp_path, account_id)
    acc["cash"] = cash
    paper.save_account(tmp_path, acc, account_id)
    paper._write_positions(tmp_path, positions, account_id)
    paper_auto.create_auto_rule(tmp_path, {
        "name": "双W并发总仓位上限", "match_kind": "evening_plan", "match_id": "all",
        "side": "auto", "size_mode": "evening_cap", "order_type": "market", "cooldown_days": 0,
    }, account_id=account_id)


def test_p1_1_concurrent_match_and_order_creation_respects_account_position_cap(
    tmp_path: Path, monkeypatch,
):
    """回归 P1-1（确定性交错 + 真实多线程并发）：Stock 1 撮合与 Stock 2 建单共享 PAPER_LOCK，总仓位不破 40% 上限且撮合在锁外。"""
    import threading

    _seed_calendar(tmp_path, ["2026-11-02", "2026-11-03"])
    store = auth.AuthStore(tmp_path)
    admin = store.bootstrap("adm_cap_race", "password12345")
    user = UserContext(admin["id"], "admin", tmp_path)

    prices = {"600001.SH": 20.0, "300010.SZ": 12.0, "300011.SZ": 12.0}
    slot_0925 = {
        "previous_trade_date": "2026-11-02",
        "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.40},
        "payload": {"items": []},
    }
    slot_1430 = {
        "previous_trade_date": "2026-11-02",
        "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.40},
        "payload": {
            "open_allowed": True,
            "gem_washout_candidates": [
                {"symbol": "300010.SZ", "price": 12.0, "vwap": 12.0, "support_price": 11.9, "stop_price": 11.4},
                {"symbol": "300011.SZ", "price": 12.0, "vwap": 12.0, "support_price": 11.9, "stop_price": 11.4},
            ],
            "pullback_candidates": [],
        },
    }

    # --- 1) 确定性交错：Stock 1 已把 order 标为 filled 但尚未写 positions.json 时，Stock 2 尝试建单必须被 PAPER_LOCK 阻塞 ---
    with user_scope(user):
        _seed_100k_account_with_20k_holding(tmp_path, "det_cap")
        rule = paper_auto.load_auto_rules(tmp_path, "det_cap", enabled_only=True)[0]
        acc = paper.get_account(tmp_path, "det_cap")
        ev_sources = {f"auto:{rule['id']}"}
        order1, exhausted1 = paper_auto._try_create_evening_buy_order(
            tmp_path, date(2026, 11, 3), "2026-11-03", prices, "det_cap", acc, rule, ev_sources,
            sym="300010.SZ", px=12.0, stop_price=11.4, position_cap=0.40, n_eligible=2,
        )
        assert not exhausted1 and order1 is not None and order1["qty"] == 1200

    in_fill_window = threading.Event()
    release_fill = threading.Event()
    stock2_finished = threading.Event()
    orig_save_order = paper.save_order
    orig_eval = paper.evaluate_intraday
    det_eval_free: list[bool] = []
    det_errors: list[BaseException] = []
    stock2_result: list[dict | None] = []

    def hooked_save_order(data_dir, order, account_id=paper.DEFAULT_ACCOUNT_ID):
        orig_save_order(data_dir, order, account_id)
        if account_id == "det_cap" and order.get("symbol") == "300010.SZ" and order.get("status") == "filled":
            in_fill_window.set()
            assert release_fill.wait(timeout=5.0)

    def tracked_det_eval(*args, **kwargs):
        det_eval_free.append(_paper_lock_not_owned_by_current_thread())
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(paper, "save_order", hooked_save_order)
    monkeypatch.setattr(paper, "evaluate_intraday", tracked_det_eval)

    def t_match_stock1():
        try:
            with user_scope(user):
                paper.evaluate_intraday(tmp_path, {"300010.SZ": 12.0}, account_id="det_cap", today="2026-11-03")
        except BaseException as exc:  # noqa: BLE001
            det_errors.append(exc)

    def t_create_stock2():
        try:
            assert in_fill_window.wait(timeout=5.0)
            with user_scope(user):
                o2, _ = paper_auto._try_create_evening_buy_order(
                    tmp_path, date(2026, 11, 3), "2026-11-03", prices, "det_cap", acc, rule, ev_sources,
                    sym="300011.SZ", px=12.0, stop_price=11.4, position_cap=0.40, n_eligible=2,
                )
                stock2_result.append(o2)
                stock2_finished.set()
        except BaseException as exc:  # noqa: BLE001
            det_errors.append(exc)

    tm = threading.Thread(target=t_match_stock1)
    tc = threading.Thread(target=t_create_stock2)
    tm.start()
    tc.start()
    assert in_fill_window.wait(timeout=5.0)
    # Stock 1 持 PAPER_LOCK 期间，Stock 2 绝不能越过锁完成建单
    assert not stock2_finished.wait(timeout=0.05)
    release_fill.set()
    tm.join(timeout=5.0)
    tc.join(timeout=5.0)
    assert det_errors == []
    assert det_eval_free == [True]
    assert len(stock2_result) == 1 and stock2_result[0] is not None and stock2_result[0]["qty"] == 400
    with user_scope(user):
        paper.evaluate_intraday(tmp_path, {"300011.SZ": 12.0}, account_id="det_cap", today="2026-11-03")
        pos_det = paper.load_positions(tmp_path, "det_cap")
        assert pos_det["300010.SZ"]["qty"] == 1200
        assert pos_det["300011.SZ"]["qty"] == 400
        held_mv = sum(p["qty"] * prices[s] for s, p in pos_det.items() if p["qty"] > 0)
        pending_mv = paper_auto._pending_buy_notional(paper.load_orders(tmp_path, "det_cap"), prices)
        assert held_mv + pending_mv == pytest.approx(39_200.0)
        assert held_mv + pending_mv <= 40_000.0

    # --- 2) 真实多线程并发：两条线程同时竞跑两个 W 候选 ---
    monkeypatch.setattr(paper, "save_order", orig_save_order)
    mt_eval_free: list[bool] = []

    def tracked_mt_eval(*args, **kwargs):
        mt_eval_free.append(_paper_lock_not_owned_by_current_thread())
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(paper, "evaluate_intraday", tracked_mt_eval)

    with user_scope(user):
        _seed_100k_account_with_20k_holding(tmp_path, "mt_cap")

    barrier = threading.Barrier(2)
    mt_errors: list[BaseException] = []

    def worker_a():
        try:
            barrier.wait(timeout=5.0)
            paper_auto.execute_evening_1430_for_all_accounts(
                tmp_path, date(2026, 11, 3), prices,
                slot_1430=slot_1430, slot_0925=slot_0925, report={"records": []},
            )
        except BaseException as exc:  # noqa: BLE001
            mt_errors.append(exc)

    def worker_b():
        try:
            with user_scope(user):
                barrier.wait(timeout=5.0)
                paper_auto.evaluate_evening_intraday_for_user(
                    tmp_path, date(2026, 11, 3), prices,
                    now=datetime(2026, 11, 3, 14, 30, 5, tzinfo=CN_TZ),
                    slot_0925=slot_0925, slot_1430=slot_1430,
                    report={"records": []}, account_ids=["mt_cap"],
                )
        except BaseException as exc:  # noqa: BLE001
            mt_errors.append(exc)

    ta = threading.Thread(target=worker_a)
    tb = threading.Thread(target=worker_b)
    ta.start()
    tb.start()
    ta.join(timeout=10.0)
    tb.join(timeout=10.0)
    assert mt_errors == []
    assert mt_eval_free and all(mt_eval_free)

    with user_scope(user):
        orders_mt = paper.load_orders(tmp_path, "mt_cap")
        pos_mt = paper.load_positions(tmp_path, "mt_cap")
        assert len(orders_mt) == 2
        assert pos_mt["300010.SZ"]["qty"] == 1200
        assert pos_mt["300011.SZ"]["qty"] == 400
        held_mv_mt = sum(p["qty"] * prices[s] for s, p in pos_mt.items() if p["qty"] > 0)
        pending_mv_mt = paper_auto._pending_buy_notional(orders_mt, prices)
        assert held_mv_mt + pending_mv_mt == pytest.approx(39_200.0)
        assert held_mv_mt + pending_mv_mt <= 40_000.0


def _make_minute_bars_from(
    symbol: str,
    start_dt: datetime,
    closes: list[float],
    *,
    opens: list[float] | None = None,
    lows: list[float] | None = None,
    vols: list[float] | None = None,
) -> pl.DataFrame:
    n = len(closes)
    o = opens or closes
    lo = lows or [min(oi, ci) for oi, ci in zip(o, closes, strict=True)]
    hi = [max(oi, ci) for oi, ci in zip(o, closes, strict=True)]
    v = vols or [100.0] * n
    return pl.DataFrame({
        "symbol": [symbol] * n,
        "datetime": [start_dt + timedelta(minutes=i) for i in range(n)],
        "open": [float(x) for x in o],
        "high": [float(x) for x in hi],
        "low": [float(x) for x in lo],
        "close": [float(x) for x in closes],
        "volume": [float(x) for x in v],
        "amount": [float(ci * vi * 100.0) for ci, vi in zip(closes, v, strict=True)],
    })


def test_p1_2_live_bar_freshness_half_session_and_strict_live_quote_required(tmp_path: Path):
    """回归 P1-2：过期/跨半场分钟 bar 零买单零告警；缺失目标实时价不回退分钟/尾盘价且不烧当日额度；新鲜同半场+有效实时价正常成交。"""
    _seed_calendar(tmp_path, ["2026-11-02", "2026-11-03"])
    store = auth.AuthStore(tmp_path)
    admin = store.bootstrap("adm_p12_fresh", "password12345")
    report = {
        "trade_date": "2026-11-02",
        "next_trade_date": "2026-11-03",
        "version": "d" * 32,
        "records": [
            _report_record("000002.SZ", "B", next_day_plan={"support_price": 12.0, "stop_price": 11.40}),
            _report_record("300010.SZ", "W", next_day_plan={"support_price": 12.0, "stop_price": 11.40}),
        ],
    }
    assert evening_report_monitor.sync_after_publication(tmp_path, report)

    dip_0935 = _make_minute_bars_from(
        "000002.SZ", datetime(2026, 11, 3, 9, 30),
        closes=[12.00, 11.90, 11.80, 11.85, 11.95, 12.05],
        opens=[12.00, 11.95, 11.90, 11.80, 11.85, 11.95],
        lows=[11.92, 11.85, 11.75, 11.78, 11.84, 11.94],
    )
    dip_1129 = _make_minute_bars_from(
        "000002.SZ", datetime(2026, 11, 3, 11, 24),
        closes=[12.00, 11.90, 11.80, 11.85, 11.95, 12.05],
        opens=[12.00, 11.95, 11.90, 11.80, 11.85, 11.95],
        lows=[11.92, 11.85, 11.75, 11.78, 11.84, 11.94],
    )
    dip_1305 = _make_minute_bars_from(
        "300010.SZ", datetime(2026, 11, 3, 13, 0),
        closes=[12.00, 11.90, 11.80, 11.85, 11.95, 12.05],
        opens=[12.00, 11.95, 11.90, 11.80, 11.85, 11.95],
        lows=[11.92, 11.85, 11.75, 11.78, 11.84, 11.94],
    )
    slot_0925 = {
        "previous_trade_date": "2026-11-02",
        "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.60},
        "payload": {"items": []},
    }
    slot_1430 = {
        "previous_trade_date": "2026-11-02",
        "decision": {"pre_ok": True, "no_open": False, "position_cap": 0.60},
        "payload": {
            "open_allowed": True,
            "gem_washout_candidates": [
                {"symbol": "300010.SZ", "price": 12.00, "vwap": 12.00, "support_price": 11.9, "stop_price": 11.40},
            ],
            "pullback_candidates": [],
        },
    }

    user = UserContext(admin["id"], "admin", tmp_path)
    with user_scope(user):
        paper.create_account(tmp_path, 100_000.0, account_id="fresh_acc")
        paper_auto.create_auto_rule(tmp_path, {
            "name": "实时新鲜度与报价门控", "match_kind": "evening_plan", "match_id": "all",
            "side": "auto", "size_mode": "evening_cap", "order_type": "market", "cooldown_days": 0,
        }, account_id="fresh_acc")
        rules = monitor_rules.load_all(tmp_path)

        # 1) 09:35 确认后分钟采集停止，13:10 启用评估 -> 0 买单 & 0 监控告警
        now_1310 = datetime(2026, 11, 3, 13, 10, tzinfo=CN_TZ)
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules, {"000002.SZ": dip_0935}, tmp_path, "2026-11-03",
            prices={"000002.SZ": 12.05}, now=now_1310,
        ) == set()
        assert paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"000002.SZ": 12.05},
            feature_frames={"000002.SZ": dip_0935}, now=now_1310,
            slot_0925=slot_0925, report=report, account_ids=["fresh_acc"],
        ) == []

        # 2) 13:00 午盘开盘仅剩早盘 11:29 确认 -> 0 买单 & 0 监控告警
        now_1300 = datetime(2026, 11, 3, 13, 0, tzinfo=CN_TZ)
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules, {"000002.SZ": dip_1129}, tmp_path, "2026-11-03",
            prices={"000002.SZ": 12.05}, now=now_1300,
        ) == set()
        assert paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"000002.SZ": 12.05},
            feature_frames={"000002.SZ": dip_1129}, now=now_1300,
            slot_0925=slot_0925, report=report, account_ids=["fresh_acc"],
        ) == []

        # 3) 09:36 仅其他股票有实时报价、目标股 000002.SZ 缺席 prices -> 0 买单 & 0 告警，且不烧当日额度（09:37 补齐实时价后成交）
        now_0936 = datetime(2026, 11, 3, 9, 36, tzinfo=CN_TZ)
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules, {"000002.SZ": dip_0935}, tmp_path, "2026-11-03",
            prices={"600000.SH": 10.0}, now=now_0936,
        ) == set()
        assert paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"600000.SH": 10.0},
            feature_frames={"000002.SZ": dip_0935}, now=now_0936,
            slot_0925=slot_0925, report=report, account_ids=["fresh_acc"],
        ) == []
        assert paper.load_orders(tmp_path, "fresh_acc") == []

        now_0937 = datetime(2026, 11, 3, 9, 37, tzinfo=CN_TZ)
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules, {"000002.SZ": dip_0935}, tmp_path, "2026-11-03",
            prices={"000002.SZ": 12.05}, now=now_0937,
        ) == {"000002.SZ"}
        evs_am_ok = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"000002.SZ": 12.05},
            feature_frames={"000002.SZ": dip_0935}, now=now_0937,
            slot_0925=slot_0925, report=report, account_ids=["fresh_acc"],
        )
        assert any(e["type"] == "fill" and e["symbol"] == "000002.SZ" for e in evs_am_ok)

        # 4) 14:31 目标股 300010.SZ 缺席 prices -> 0 买单（不回退尾盘槽价 12.00），不烧当日额度（14:32 补齐实时价后成交）
        assert paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"600000.SH": 10.0},
            now=datetime(2026, 11, 3, 14, 31, tzinfo=CN_TZ),
            slot_0925=slot_0925, slot_1430=slot_1430, report=report, account_ids=["fresh_acc"],
        ) == []
        assert [o for o in paper.load_orders(tmp_path, "fresh_acc") if o["symbol"] == "300010.SZ"] == []

        evs_tail_ok = paper_auto.evaluate_evening_intraday_for_user(
            tmp_path, date(2026, 11, 3), {"600000.SH": 10.0, "300010.SZ": 12.00},
            now=datetime(2026, 11, 3, 14, 32, tzinfo=CN_TZ),
            slot_0925=slot_0925, slot_1430=slot_1430, report=report, account_ids=["fresh_acc"],
        )
        assert any(e["type"] == "fill" and e["symbol"] == "300010.SZ" for e in evs_tail_ok)

        # 5) 午盘同半场新鲜 bar（13:05 对 13:06）+ 有效实时价 -> 监控告警与新鲜度校验正常通过
        now_1306 = datetime(2026, 11, 3, 13, 6, tzinfo=CN_TZ)
        assert paper_auto.is_live_minute_bar_fresh(datetime(2026, 11, 3, 13, 5), now_1306) is True
        assert paper_auto.is_live_minute_bar_fresh(datetime(2026, 11, 3, 11, 29), now_1300) is False
        assert paper_auto.is_live_minute_bar_fresh(datetime(2026, 11, 3, 9, 35), now_1310) is False
        assert evening_report_monitor.evaluate_dip_5m_rules(
            rules, {"300010.SZ": dip_1305}, tmp_path, "2026-11-03",
            prices={"300010.SZ": 12.05}, now=now_1306,
        ) == {"300010.SZ"}


def test_p1_2_quote_service_inject_evening_dip_passes_now_and_prices(
    tmp_path: Path, monkeypatch,
):
    """回归 P1-2：quote_service._inject_evening_dip_signals 透传 now 与 prices，拦下过期 bar 与缺实时价标的。"""
    from app.services.quote_service import QuoteService

    _seed_calendar(tmp_path, ["2026-11-02", "2026-11-03"])
    store = auth.AuthStore(tmp_path)
    admin = store.bootstrap("adm_qs_dip", "password12345")
    report = {
        "trade_date": "2026-11-02",
        "next_trade_date": "2026-11-03",
        "version": "e" * 32,
        "records": [
            _report_record("000002.SZ", "B", next_day_plan={"support_price": 12.0, "stop_price": 11.40}),
        ],
    }
    assert evening_report_monitor.sync_after_publication(tmp_path, report)

    dip_0935 = _make_minute_bars_from(
        "000002.SZ", datetime(2026, 11, 3, 9, 30),
        closes=[12.00, 11.90, 11.80, 11.85, 11.95, 12.05],
        opens=[12.00, 11.95, 11.90, 11.80, 11.85, 11.95],
        lows=[11.92, 11.85, 11.75, 11.78, 11.84, 11.94],
    )

    class FakeRepo:
        def __init__(self, root: Path):
            self.store = SimpleNamespace(data_dir=root)

        def get_minute_batch(self, symbols, trade_date, asset_type="stock", *, adjust=True):
            return dip_0935.filter(pl.col("symbol").is_in(symbols))

    fake_repo = FakeRepo(tmp_path)
    qs = QuoteService()
    qs.set_repo(fake_repo)
    qs.set_app_state(SimpleNamespace(repo=fake_repo))
    monkeypatch.setattr("app.services.quote_service.cn_today", lambda: date(2026, 11, 3))

    with user_scope(UserContext(admin["id"], "admin", tmp_path)):
        engine = SimpleNamespace(rules={r["id"]: r for r in monitor_rules.load_all(tmp_path)})
        field = evening_report_monitor.DIP_SIGNAL_FIELD

        # 1) 13:10 面对 09:35 过期 bar -> False
        monkeypatch.setattr(
            "app.services.quote_service.cn_now",
            lambda: datetime(2026, 11, 3, 13, 10, tzinfo=CN_TZ),
        )
        enr_quoted = pl.DataFrame([{"symbol": "000002.SZ", "raw_close": 12.05, "prev_close": 12.0}])
        out_stale = qs._inject_evening_dip_signals(enr_quoted, engine, {})
        assert out_stale[field].to_list() == [False]

        # 2) 09:36 但 000002.SZ 无有效实时价（raw_close=None） -> False
        monkeypatch.setattr(
            "app.services.quote_service.cn_now",
            lambda: datetime(2026, 11, 3, 9, 36, tzinfo=CN_TZ),
        )
        enr_missing = pl.DataFrame(
            {"symbol": ["000002.SZ", "600000.SH"], "raw_close": [None, 10.0], "prev_close": [12.0, 10.0]},
        )
        out_missing = qs._inject_evening_dip_signals(enr_missing, engine, {})
        assert out_missing.filter(pl.col("symbol") == "000002.SZ")[field].to_list() == [False]

        # 3) 09:36 + 有效实时价 12.05 -> True
        out_fresh = qs._inject_evening_dip_signals(enr_quoted, engine, {})
        assert out_fresh[field].to_list() == [True]
