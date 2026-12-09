"""回归测试：模拟盘、监控引擎、规则 API 与通知/OCR/搜索安全加固。"""
from __future__ import annotations

import io
import ssl
import time
from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import HTTPException
from PIL import Image

from app.api import monitor_rules as monitor_rules_api
from app.services import alert_store, email_adapter, security_search
from app.services.watchlist_ocr import provider as ocr_provider
from app.strategy import custom_signals, paper, paper_auto
from app.strategy.monitor import MonitorRuleEngine

pytestmark = pytest.mark.usefixtures("private_owner")


def test_paper_limit_check_uses_raw_price_and_clamps_slippage(tmp_path):
    paper.create_account(tmp_path, 100_000.0, slippage_bps=50.0)
    # 写入昨日日线分区: prev_close = 10.00 -> 主板涨停 11.00, 跌停 9.00
    part = tmp_path / "kline_daily" / "date=2025-05-01" / "part.parquet"
    part.parent.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600001.SH"],
        "date": [date(2025, 5, 1)],
        "open": [10.0], "high": [10.0], "low": [10.0], "close": [10.0],
        "volume": [1000.0], "amount": [10000.0],
    }).write_parquet(part)

    # raw_price = 10.98 (< 11.00 未涨停), 叠加 50bps 滑点后 = 11.0349 (> 11.00):
    # 应当允许成交并把成交价钳制在 11.00, 而不是误拒!
    order, err = paper.create_order(tmp_path, "600001.SH", "buy", qty=100, order_type="market", ref_price=10.98)
    assert err is None and order is not None
    events = paper.evaluate_intraday(tmp_path, {"600001.SH": 10.98})
    assert len(events) == 1
    assert events[0]["price"] == 11.0
    assert events[0]["change_pct"] is None
    # _fill_order 不再私自写 alert_store
    assert alert_store.list_recent(tmp_path) == []
    # day_fill_events 排除盘中已通过 evaluate_intraday 返回的成交, 避免盘后重复落盘
    today_iso = paper.cn_today().isoformat()
    assert paper.day_fill_events(tmp_path, today_iso) == []


def test_paper_round_trips_applies_corp_action_factor(tmp_path):
    paper.create_account(tmp_path, 100_000.0)
    paper._append_fill(tmp_path, {
        "seq": 1, "ts": "2025-01-02T10:00:00+08:00", "date": "2025-01-02",
        "order_id": "o1", "symbol": "600001.SH", "asset_type": "stock",
        "side": "buy", "qty": 100, "price": 20.0, "fee": 0.0, "kind": "fill",
    })
    paper._append_fill(tmp_path, {
        "seq": 2, "ts": "2025-01-03T15:00:00+08:00", "date": "2025-01-03",
        "order_id": None, "symbol": "600001.SH", "asset_type": "stock",
        "side": "corp_action", "kind": "corp_action", "factor": 2.0,
    })
    paper._append_fill(tmp_path, {
        "seq": 3, "ts": "2025-01-06T10:00:00+08:00", "date": "2025-01-06",
        "order_id": "o2", "symbol": "600001.SH", "asset_type": "stock",
        "side": "sell", "qty": 200, "price": 12.0, "fee": 0.0, "kind": "fill",
    })
    rounds = paper.round_trips(tmp_path)
    assert len(rounds) == 1
    assert rounds[0]["qty"] == 200
    assert rounds[0]["pnl"] == 400.0
    assert rounds[0]["pnl_pct"] == 20.0


def test_paper_create_account_validation_and_auto_rules_safety(tmp_path):
    # 非有限 / 越界费率必须拒绝
    for kwargs in (
        {"initial_cash": float("nan")},
        {"initial_cash": 100_000.0, "commission_pct": -0.001},
        {"initial_cash": 100_000.0, "commission_pct": float("inf")},
        {"initial_cash": 100_000.0, "slippage_bps": 500.0},
    ):
        with pytest.raises(ValueError):
            paper.create_account(tmp_path, **kwargs)

    paper.create_account(tmp_path, 100_000.0)
    # 路径穿越 rule_id 必须经 identifier() 拒绝
    with pytest.raises(ValueError):
        paper_auto.delete_auto_rule(tmp_path, "../account")
    with pytest.raises(ValueError):
        paper_auto.set_enabled(tmp_path, "../account", False)

    # 冷却期必须忽略 cancelled/expired 订单
    rule = paper_auto.create_auto_rule(tmp_path, {
        "name": "测试买单", "match_kind": "rule", "match_id": "r1",
        "side": "buy", "size_mode": "fixed_amount", "size_value": 10000.0,
        "order_type": "next_open", "cooldown_days": 5, "enabled": True,
    })
    order, err = paper.create_order(
        tmp_path, "600001.SH", "buy", qty=100, order_type="next_open",
        ref_price=10.0, source=f"auto:{rule['id']}",
    )
    assert err is None and order is not None
    assert paper_auto._in_cooldown(tmp_path, rule, "600001.SH", 5, paper.DEFAULT_ACCOUNT_ID) is True
    paper.cancel_order(tmp_path, order["id"])
    assert paper_auto._in_cooldown(tmp_path, rule, "600001.SH", 5, paper.DEFAULT_ACCOUNT_ID) is False

    # auto 卖出遵守 T+1: 当日买入锁定仓位不得触发 auto 卖出下单
    today_iso = paper.cn_today().isoformat()
    paper._append_fill(tmp_path, {
        "seq": 10, "ts": f"{today_iso}T10:00:00+08:00", "date": today_iso,
        "order_id": "o_t0", "symbol": "600001.SH", "asset_type": "stock",
        "side": "buy", "qty": 200, "price": 10.0, "fee": 5.0, "kind": "fill",
    })
    paper._materialize(tmp_path)
    paper_auto.create_auto_rule(tmp_path, {
        "name": "跟策略自动卖", "match_kind": "strategy", "match_id": "s1",
        "side": "auto", "size_mode": "fixed_amount", "size_value": 10000.0,
        "order_type": "market", "cooldown_days": 0, "enabled": True,
    })
    created = paper_auto.on_rule_events(
        tmp_path, [],
        strategy_events=[{"source": "strategy", "strategy_id": "s1", "type": "sell_signal", "symbol": "600001.SH", "price": 10.5}],
    )
    assert created == []


def test_monitor_rules_api_seed_options_and_ladder_neutral_gating(tmp_path, monkeypatch):
    # 1. seed_demo_rules 不再因 7/8 元组解包报 ValueError 500
    custom_signals.save_one(tmp_path, {
        "id": "sig_intra", "name": "盘中自定义", "timeframe": "intraday",
        "logic": "and", "conditions": [{"field": "close", "op": ">", "value": 10.0}],
    })
    custom_signals.save_one(tmp_path, {
        "id": "sig_daily", "name": "日线自定义", "timeframe": "1d",
        "logic": "and", "conditions": [{"field": "close", "op": ">", "value": 10.0}],
    })
    engine = MonitorRuleEngine()
    runtime = SimpleNamespace(monitor_engine=engine, sector_monitor_service=None, strategy_engine=None)
    state = SimpleNamespace(
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
        capabilities=None,
        user_runtimes=SimpleNamespace(get=lambda _owner: runtime),
    )
    req = SimpleNamespace(app=SimpleNamespace(state=state))

    seeded = monitor_rules_api.seed_demo_rules(req)
    assert seeded["ok"] is True and seeded["generated"] == 10

    # 2. get_options 按 timeframe 生成 csgi_ / csg_
    opts = monitor_rules_api.get_options(req)
    keys = {item["key"] for item in opts["custom_signals"]}
    assert "csgi_sig_intra" in keys
    assert "csg_sig_daily" in keys

    # 3. save_rule ladder 走能力矩阵 depth5.usable 并返回中立数据源配置提示
    monkeypatch.setattr(
        "app.data_providers.capabilities.build_capability_matrix",
        lambda *_a, **_kw: {"capabilities": [{"id": "depth5", "usable": False}]},
    )
    with pytest.raises(HTTPException) as exc:
        monitor_rules_api.save_rule(
            monitor_rules_api.RuleModel(
                id="ladder_1", name="封单", type="ladder", scope="all",
                metric="sealed_vol", threshold=1000, direction="up",
            ),
            req,
        )
    assert exc.value.status_code == 403
    assert "Pro+" not in exc.value.detail
    assert "数据源" in exc.value.detail


def test_monitor_engine_volume_delta_fail_closed_and_alert_handler():
    handled: list[dict] = []
    engine = MonitorRuleEngine(alert_handler=handled.append)
    # 1. metric=amount 缺 _volume_delta_amount 列必须 fail-closed 返回空
    df_no_amt = pl.DataFrame({
        "symbol": ["600001.SH"], "close": [10.0], "change_pct": [0.02], "_volume_delta": [50000.0],
    })
    rule_amt = {
        "id": "vd_amt", "name": "放量额", "type": "volume_delta", "scope": "all",
        "metric": "amount", "threshold_amount": 1000.0, "enabled": True, "cooldown_seconds": 0,
    }
    engine.add_rule(rule_amt)
    assert engine.evaluate(df_no_amt) == []

    # 2. 有 _volume_delta_amount 时正常命中并触发 _alert_handler
    df_amt = df_no_amt.with_columns(pl.lit(5_000_000.0).alias("_volume_delta_amount"))
    ev_amt = engine.evaluate(df_amt)
    assert len(ev_amt) == 1 and len(handled) == 1

    # 3. ladder 命中同样触发 _alert_handler
    rule_lad = {
        "id": "lad_1", "name": "封单", "type": "ladder", "scope": "all",
        "metric": "sealed_vol", "threshold": 5000, "direction": "up", "enabled": True, "cooldown_seconds": 0,
    }
    engine.add_rule(rule_lad)
    df_lad = pl.DataFrame({"symbol": ["600001.SH"], "close": [11.0], "change_pct": [0.1], "_sealed_vol": [1000.0]})
    ev_lad = engine.evaluate(df_lad)
    assert len(ev_lad) == 1 and len(handled) == 2

    # 4. remove_rule 清理 _abnormal_condition_state
    engine._abnormal_condition_state[("lad_1", "600001.SH")] = {"10d": True}
    engine.remove_rule("lad_1")
    assert ("lad_1", "600001.SH") not in engine._abnormal_condition_state


def test_security_hardening_smtp_ocr_alert_store_pinyin(tmp_path, monkeypatch):
    # 1. SMTP 显式传入 ssl.SSLContext
    seen_contexts: list[object] = []

    class _FakeSMTPSSL:
        def __init__(self, host, port, timeout=10, context=None):
            seen_contexts.append(context)

        def login(self, u, p):
            pass

        def send_message(self, msg):
            pass

        def quit(self):
            pass

    monkeypatch.setattr(email_adapter.smtplib, "SMTP_SSL", _FakeSMTPSSL)
    ok = email_adapter.send_email(
        {
            "host": "smtp.example.com", "port": 465, "security": "ssl",
            "username": "a@example.com", "from_address": "a@example.com",
            "to_addresses": ["b@example.com"],
        },
        "secret", "hi", "body", max_attempts=1,
    )
    assert ok is True
    assert len(seen_contexts) == 1 and isinstance(seen_contexts[0], ssl.SSLContext)

    # 2. OCR 窄长图放大约束总像素与高度上限 (防 OOM)
    buf = io.BytesIO()
    Image.new("RGB", (100, 50000), color=(0, 0, 0)).save(buf, format="PNG")
    out_img = ocr_provider.preprocess_for_ocr(buf.getvalue())
    assert out_img.width * out_img.height <= ocr_provider._MAX_PIXELS
    assert out_img.height <= ocr_provider._MAX_RESIZED_HEIGHT

    # 3. alert_store delete_one 原子重写不丢其余记录
    now_ms = int(time.time() * 1000)
    alert_store.append_many(tmp_path, [
        {"ts": now_ms - 1000, "source": "signal", "type": "t", "message": "m1"},
        {"ts": now_ms, "source": "signal", "type": "t", "message": "m2"},
    ])
    assert alert_store.delete_one(tmp_path, now_ms - 1000) is True
    rem = alert_store.list_recent(tmp_path)
    assert len(rem) == 1 and rem[0]["ts"] == now_ms

    # 4. security_search 多音字组合上限防指数膨胀
    long_polyphone = "重庆长安长春长沙长城长江银行重重长长" * 2
    keys = security_search._name_pinyin_keys(long_polyphone)
    assert 1 <= len(keys) <= security_search._MAX_PINYIN_KEYS
