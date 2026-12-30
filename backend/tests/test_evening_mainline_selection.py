from dataclasses import replace
from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.services.evening_report_branch import rank_branches
from app.services.evening_report_dip import dip_labels
from app.services.evening_report_engine import EveningInputs
from app.services.evening_report_mindset import mindset_from_market as route
from app.services.evening_report_niche import SLOTS, allocate, criteria_for, liquidity_check
from app.services.evening_report_tracks import assign_pools, attack_grade
from app.services.evening_report_values import stock_values, values_frame


@pytest.mark.parametrize(("phase", "state", "sentiment", "tier"), [
    ("rally", "strong", "cold", "no_open"), ("ice", None, None, "no_open"),
    ("unclassified", "range", None, "active_rotation"), ("unclassified", "weak", None, "defensive_converge"),
    ("repair", None, None, "ignite_repair"), ("ignite", "strong", "hot_fragile", "defensive_converge"),
    ("unclassified", "unavailable", None, "conservative"), ("unknown", "strong", None, "conservative"),
])
def test_regime(phase, state, sentiment, tier):
    market = {"state": state, "sentiment": {"classification": {"phase": phase, "sentiment_state": sentiment}}}
    result = route(market)
    assert result["tier"] == tier
    allowed_a = {"active_rotation": ["dragon", "relay", "chinext_elastic", "second_wave", "dragon_turnover"],
                 "ignite_repair": ["dragon", "relay", "second_wave"],
                 "conservative": ["dragon", "relay", "second_wave", "dragon_turnover"]}
    core = ["dragon", "core_cap"]
    assert result["pools"]["A"] == allowed_a.get(tier, [])
    assert result["pools"]["B"] == ([] if tier == "no_open" else core if tier == "defensive_converge"
                                     else [*core, "relay", "chinext_elastic", "catch_up"])


@pytest.fixture
def inputs():
    cal = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(80)]
    symbols = [f"60000{i}.SH" for i in range(8)]
    bars = []
    for i, day in enumerate(cal):
        for j, sym in enumerate(symbols):
            close = 10. + i * (.02 if j == 0 else .001)
            height = (3 if j == 1 else 2) if j in (1, 2, 3, 4) and i == 78 else 0
            bars.append(dict(symbol=sym, date=day, close=close, high=close, raw_high=close, raw_close=close,
                             low=close-.2, open=close-.1, raw_low=close-.2, formal=True, ma10=close,
                             ma20=close-.05, bull_bear_line=close-.2, volume=1e6,
                             amount=3e9 if j == 0 else 4e8, signal_limit_up=height > 0, consecutive_limit_ups=height))
    members = [(s, sector, sector, "concept") for sector in ("B", "A") for s in symbols]
    return EveningInputs(cal[-2], cal[:-1], pl.DataFrame(bars),
        pl.DataFrame({"symbol": symbols, "board": ["main"]*8, "name": symbols, "in_scope": [True]*8,
                      "trading_normal": [True]*8, "qualification_pause": [False]*8, "regime": ["10%"]*8}),
        pl.DataFrame(members, schema=["symbol", "sector_id", "sector_name", "source"], orient="row"))


def test_values_align_to_market_calendar_and_report_basis(inputs):
    cal = inputs.calendar
    sym = inputs.metadata["symbol"][0]
    p = inputs.prices.filter(pl.col("symbol") == sym)
    rows = {r["date"]: r for r in p.to_dicts()}
    halt = {cal[-3]}
    vals = stock_values(rows, cal, halt, regime="10%")
    historical = values_frame(p, cal, cal[-5:], {sym: halt}).to_dicts()
    for k in ("return_20d", "high_proximity", "identity_score"):
        assert historical[-1][k] == vals[k]
        assert historical[-3][k] is None
    assert vals["amount_mean_5d"] == vals["amount_median_20d_prior"] == 3e9
    assert vals["breakout_20d_close"] and vals["amount_ratio_20d"] == 1
    rows[cal[-2]].update(close=10, raw_close=20)
    rows[cal[-1]].update(close=10.6, raw_close=10.6, raw_high=11)
    assert stock_values(rows, cal, halt, regime="10%")["touched_limit_up"]
    assert not stock_values(rows, cal, halt, regime="no_limit")["touched_limit_up"]


def test_branch_niche_and_quota_ignore_future(inputs):
    cal = inputs.calendar
    b = rank_branches(inputs, cal, {})
    truncated = replace(inputs, prices=inputs.prices.filter(pl.col("date") <= cal[-1]))
    assert b["top"] == rank_branches(truncated, cal, {})["top"]
    assert [r["id"] for r in b["top"]] == ["A", "B"]
    assert b["top"][0]["dims"]["W"] == 4
    assert b["top"][0]["pct"]["W"] == 50
    records = {}
    for (s,), frame in inputs.prices.partition_by("symbol", as_dict=True).items():
        vals = stock_values({r["date"]: r for r in frame.to_dicts()}, cal, set(), regime="10%")
        records[s] = {"symbol": s, "selected": False, "observation": {"values": vals, "board": "main",
                      "eligibility": {"value": True}}}
    assert SLOTS["core_cap"] == 1
    cap = records["600000.SH"]["observation"]
    def is_cap():
        return criteria_for(cap, b["top"][0], {"excess": .01}, "active_rotation")[0]["core_cap"]
    assert not is_cap()
    cap["values"]["return_10d"] = .08
    assert is_cap()
    selected = allocate(records, b, cal, route({"phase": "rally"}))
    assert [records[s]["observation"]["niche"]["id"] for s in selected] == ["dragon", "core_cap", "relay", "relay"]
    assert {r["observation"]["primary_branch"]["id"] for r in records.values()} == {"A"}
    assert any(r["observation"].get("quota", {}).get("decision") == "slot_full" for r in records.values())
    assert liquidity_check({"amount_day": 1.2e8, "amount_max_5d": 6e8}, "main")["passed"]


def test_pool_gate_minute_and_stop(inputs):
    day = inputs.trade_date
    values = dict(close=10., raw_close=10., raw_high=10.1, raw_low=8., low=8., signal_limit_up=False,
                  breakout_20d_close=True, prior_highest_close=9.8, amount_ratio_20d=2., close_position=.9,
                  upper_shadow=.01, bull_bear_line=8., previous_high=9.)
    def row():
        return {"symbol": "600000.SH", "observation": {"board": "main", "niche": {"id": "dragon"}, "values": values}}
    def load(symbols, report_day):
        assert symbols == ["600000.SH"] and report_day == day
        # D+1 数据不满足当天的分钟覆盖。
        return pl.DataFrame({"symbol": symbols, "datetime": [datetime.fromisoformat(day) + timedelta(days=1)],
                             "open": [10.], "close": [11.], "high":[11.], "volume":[1.], "amount":[11.]})
    record = row()
    assign_pools([record], route({"phase":"rally"}), load, day)
    obs = record["observation"]
    assert (obs["pool"]["id"], obs["attack"]["grade"], obs["attack"]["minute_coverage"]["bars"]) == ("A", "A2", 0)
    assert obs["next_day_plan"]["stop_price"] == pytest.approx(9.8 * 0.985)
    record = row()
    record["observation"]["abnormal_move"] = {"key_monitoring": {"active": True}}
    assign_pools([record], route({"phase":"rally"}), lambda *_: pytest.fail("unexpected minute read"), day)
    assert record["observation"]["pool"]["reason_code"] == "abnormal_restricted"
    wave = {"first_pullback_active": False, "first_pullback_low": {"price": 15.}, "current_wave_index": 4}
    values.update(pullback_10d=.04, distance_bull_bear=.05, volume_ratio_5d=.99, low_vs_previous=-.02,
                  close_position=.50, low_5d=9.8, ma10=10.)
    for niche in ("core_cap", "catch_up", "dragon"):
        record = row()
        obs = record["observation"]
        obs.update(niche={"id": niche}, wave=wave, dip=dip_labels(wave, values, day=day, cutoff=day))
        assign_pools([record], route({"phase": "rally"}), None, day)
        assert obs["dip"]["status"] == "full" and obs["pool"]["id"] == "B"
        assert obs["next_day_plan"]["stop_price"] == 9.8
    values.update(volume_ratio_5d=1., breakout_20d_close=False)
    assert dip_labels(wave, values, day=day, cutoff=day)["status"] == "partial"
    values.update(change_pct=.10, amount_ratio_20d=6., close_position=.7, upper_shadow=.04)
    record = row()
    obs = record["observation"]
    obs.update(board="chinext", niche={"id": "chinext_elastic"})
    assign_pools([record], route({"phase": "rally"}), None, day)
    assert obs["attack"]["position"] == "elastic_attack" and obs["pool"]["id"] == "A"
    assert obs["next_day_plan"]["reference_prices"]["reference"] == 9.


@pytest.mark.parametrize(("board", "amount", "shadow", "sealed", "grade"), [
    ("main", 3.8, .025, False, "A1"), ("main", 5., .025, False, "A2"), ("main", 5.01, 0, False, None),
    ("chinext", 6., .04, False, "A1"), ("chinext", 8., .04, False, "A2"),
    ("chinext", 1.3, .06, False, "A2"), ("chinext", 1.3, .061, False, None),
    ("chinext", 8.01, 0, False, None), ("main", 12., 0, True, "A1"),
    ("chinext", 1.1, 0, True, "A2"), ("main", 1.09, 0, True, None),
])
def test_attack_grades_by_board(board, amount, shadow, sealed, grade):
    v = dict(amount_ratio_20d=amount, close_position=.7, upper_shadow=shadow, signal_limit_up=sealed)
    assert attack_grade(v, {"status": "pass"}, board)["grade"] == grade


def test_repository_minute_coverage_and_anchor_exclude_future_session():
    from app.services.evening_report_tracks import minute_checks

    day = "2026-11-03"
    times = [datetime.fromisoformat(f"{day}T{hour}") + timedelta(minutes=i)
             for hour in ("09:31", "13:01") for i in range(120)]
    rows = [{"datetime": t, "open": 10., "close": 10.2 if i >= 50 else 10.01, "high": 10.3,
             "amount": 500., "volume": 500. if 48 <= i <= 52 else 50.} for i, t in enumerate(times)]
    df = pl.DataFrame(rows)
    tomorrow = df.with_columns(pl.col("datetime") + timedelta(days=1))
    assert minute_checks(pl.concat([df, tomorrow]), day, "breakout", 10.1) == minute_checks(df, day, "breakout", 10.1)
    assert minute_checks(df, day, "breakout", 10.1)["status"] == "pass"
    assert minute_checks(df.head(215), day, "breakout", 10.1)["status"] == "unavailable"


def test_managed_rules_rotate_after_publication_and_preserve_manual_disable(tmp_path, private_owner, monkeypatch):
    from types import SimpleNamespace

    from app.services import evening_report_monitor as monitor
    from app.strategy import custom_signals, monitor_rules

    symbol = "600001.SH"
    plan = {"support_price": 10., "stop_price": 9.3}
    def report(pool, day="2026-12-03"):
        return {"version": "test", "trade_date": day, "next_trade_date": "2026-12-04",
                "records": [{"selected": True, "symbol": symbol, "observation": {
                    "pool": {"id": pool}, "next_day_plan": plan}}]}

    monkeypatch.setattr(monitor.auth, "get_store", lambda root: SimpleNamespace(
        list_active_users=lambda: [{"id": private_owner.id, "role": "admin"}]))
    monitor.sync_after_publication(tmp_path, report("C"))
    paused = monitor_rules.load_one(tmp_path, "evening_a_attack")
    assert not paused["enabled"] and paused["symbols"] == [] and paused["paused_reason"]
    monitor.sync_after_publication(tmp_path, report("A"))
    rules = {r["id"]: r for r in monitor_rules.load_all(tmp_path)}
    attack = rules["evening_a_attack"]
    assert attack["enabled"] and attack["symbols"] == [symbol]
    assert attack["conditions"][0]["field"] == "csgi_evening_attack_5m"
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import signals
    from app.api.monitor_rules import router as rules_router

    app = FastAPI()
    app.include_router(signals.router)
    app.include_router(rules_router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    client = TestClient(app)
    signal = client.get("/api/custom-signals").json()["signals"][0]
    assert signal["timeframe"] == "intraday" and signal["conditions"][0]["right"] == "2"
    # 旧定稿的数字右值也能经管理页保存，托管标识由服务端继承。
    signal["conditions"][0]["right"] = 2
    signal.pop("managed_by")
    saved = client.post("/api/custom-signals", json={**signal, "enabled": False})
    assert saved.status_code == 200 and saved.json()["signal"]["managed_by"] == "evening_report"
    assert monitor.active_on(attack, tmp_path, "2026-12-04")
    assert not monitor.active_on(attack, tmp_path, "2026-12-07")
    monitor.sync_after_publication(tmp_path, report("B"))
    paused = monitor_rules.load_one(tmp_path, "evening_a_attack")
    assert not paused["enabled"] and paused["symbols"] == []
    assert client.post("/api/monitor-rules", json={**paused, "enabled": True}).status_code == 400
    assert custom_signals.load_all(tmp_path)[0]["enabled"] is False
    dip = monitor_rules.load_one(tmp_path, "evening_b_600001_sh")
    assert dip["type"] == "signal"
    assert dip["conditions"] == [{"field": monitor.DIP_SIGNAL_FIELD, "op": "truth"}]
    assert dip["source"]["support_price"] == pytest.approx(10.0)
    assert dip["source"]["stop_price"] == pytest.approx(9.3)
    monitor.sync_after_publication(tmp_path, report("A"))
    restored = monitor_rules.load_one(tmp_path, "evening_a_attack")
    assert restored["enabled"] and not monitor_rules.load_one(tmp_path, dip["id"])
    monitor_rules.save_one(tmp_path, {**restored, "enabled": False})
    monitor.sync_after_publication(tmp_path, report("C"))
    manual = monitor_rules.load_one(tmp_path, "evening_a_attack")
    assert manual["symbols"] == [] and not manual.get("paused_reason")
    monitor.sync_after_publication(tmp_path, report("A"))
    assert not monitor_rules.load_one(tmp_path, "evening_a_attack")["enabled"]


def test_tracking_migration_preserves_existing_database(tmp_path):
    import sqlite3

    from app.services import evening_report_tracking as tracking

    path = tracking._shared_path(tmp_path)
    path.parent.mkdir()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE history(value TEXT)")
        db.execute("INSERT INTO history VALUES('保留')")
    raw = path.read_bytes()
    with tracking._database(path) as unread:
        assert unread is None
    tracking._prepare_tracking(path)
    retained = path.with_name("tracking.legacy.sqlite3")
    assert retained.read_bytes() == raw
    with tracking._database(path, write=True) as db:
        tracking._schema(db)
    tracking._prepare_tracking(path)
    with tracking._database(path) as db:
        assert tracking._current_db(db)
    assert retained.read_bytes() == raw


@pytest.mark.parametrize(("override", "expected"), [
    ({"distance_ma20": -.03}, "partial"), ({"distance_ma10": .04}, "partial"),
    ({"close_vs_open": 0}, "partial"), ({"close_position": .50}, "full"),
    ({"close_position": None, "distance_ma20": 0., "close_vs_open": 0, "rising_lows_3d": True}, "partial"),
    ({"close_position": .34, "close_vs_open": .01}, "partial"),
    ({"rising_lows_3d": True}, "partial"), ({"distance_ma20": -.031}, "partial"),
    ({"distance_bull_bear": -.021, "close_position": .8}, "none"),
    ({"pullback_10d": None, "first_wave_pullback": .05, "close_position": .8}, "full"),
    ({"pullback_10d": None}, "none"), ({"volume_ratio_5d": None}, "partial"),
])
def test_multiphase_dip_boundaries(override, expected):
    wave = {"current_wave_index": 5, "first_pullback_active": False}
    values = dict(pullback_10d=.04, distance_bull_bear=.06, volume_ratio_5d=.9,
                  distance_ma20=.05, distance_ma10=-.04, close_vs_open=-.01, close_position=.49,
                  rising_lows_3d=False)
    values.update(override)
    result = dip_labels(wave, values, day="2026-10-09", cutoff="2026-10-09")
    assert result["status"] == expected
    if values["close_position"] is None:
        assert result["support_evidence"] == {"near_line": True, "steady": None, "rising_lows": True}
        assert result["primary_reason_code"] == "support_unknown"
    elif values["close_position"] < .50:
        assert "support_not_met" in result["reason_codes"]


def test_ignite_dragon_high_board_and_defensive_switch():
    values = dict(close=10., raw_close=10., raw_high=10., raw_low=9., signal_limit_up=True,
                  consecutive_limit_ups=4, amount_ratio_20d=12., limit_up_price=10., previous_high=9.5)
    for phase, niche, pool in [("ignite", "dragon", "A"), ("ignite", "relay", "C"),
                               ("repair", "chinext_elastic", "C"), ("climax", "catch_up", "C")]:
        obs = {"board": "main", "values": values, "niche": {"id": niche, "evidence": {"switch": True}},
               "wave": {"second_wave_start": {"date": "2026-10-09"}}}
        assign_pools([{"observation": obs, "symbol": "600001.SH"}], route({"phase": phase}), None, "2026-10-09")
        assert obs["pool"]["id"] == pool


def test_tracking_archives_v1_alongside_older_database(tmp_path):
    import sqlite3

    from app.services import evening_report_tracking as tracking

    path = tracking._shared_path(tmp_path)
    path.parent.mkdir()
    legacy = path.with_name("tracking.legacy.sqlite3")
    legacy.write_bytes(b"older database")
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE meta(key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES('selection_policy','mainline-track-v1')")
    previous = path.read_bytes()
    tracking._prepare_tracking(path)
    assert path.with_name("tracking.mainline-track-v1.sqlite3").read_bytes() == previous
    assert legacy.read_bytes() == b"older database"


def test_previous_dragon_is_unique_per_branch_on_the_historical_day(inputs):
    from app.services.evening_report_niche import competition_facts

    days = inputs.calendar
    b = rank_branches(inputs, days, {})
    syms = inputs.metadata["symbol"][:2].to_list()
    past = pl.col("date") == days[-5]
    b["history"] = b["history"].with_columns(
        pl.when(past & pl.col("symbol").is_in(syms)).then(3).otherwise(0).alias("consecutive_limit_ups"),
        pl.when(past & (pl.col("symbol") == syms[1])).then(3).otherwise(0).alias("seals"),
        pl.when(past & (pl.col("symbol") == syms[1])).then(90).otherwise(0).alias("identity_score"),
        pl.lit(False).alias("signal_limit_up"), pl.lit(False).alias("breakout_20d_close"),
        pl.lit(0.).alias("change_pct"))
    b["facts"] = b["facts"].with_columns(pl.when(past).then(3).otherwise(0).alias("max_boards"))
    # B 分支只有第一只竞争，A 的两股同时达标，只有当日辨识度更高者胜出。
    b["members"] = b["members"].filter(~((pl.col("sector_id") == "B") & (pl.col("symbol") == syms[1])))
    facts = competition_facts(b, days)
    assert facts["A", syms[0]]["previous_dragon"] is False
    assert facts["A", syms[1]]["previous_dragon"] is True
    assert facts["B", syms[0]]["previous_dragon"] is True


@pytest.mark.parametrize(("phase", "extras", "wave", "expected"), [
    ("rally", {}, {}, "dragon_turnover"), ("ignite", {}, {}, None),
    ("repair", {"signal_limit_up": True, "consecutive_limit_ups": 3}, {}, "promotion"),
    ("ignite", {"breakout_20d_close": True}, {}, "breakout"),
    ("ignite", {}, {"second_wave_start": {"date": "2026-12-03"}}, "second_wave"),
])
def test_dragon_turnover_route_falls_through(phase, extras, wave, expected):
    from app.services.evening_report_tracks import attack_position

    values = {"raw_high": 10., "raw_low": 9., "prev_one_word_limit_up": True, "amount_ratio_20d": 2., **extras}
    assert attack_position(values, wave, "dragon", "2026-12-03", route({"phase": phase})["pools"]["A"]) == expected


def test_missing_adjusted_close_isolates_unplannable_promotion():
    from app.services.evening_report_monitor import desired_rules

    values = dict(close=10., raw_close=10., raw_high=10., raw_low=9., amount_ratio_20d=2.,
                  signal_limit_up=True, consecutive_limit_ups=3, limit_up_price=10.)
    rows = [{"symbol": sym, "selected": True, "observation": {
        "board": "main", "values": dict(values, close=close), "niche": {"id": "dragon"}}}
        for sym, close in (("600001.SH", None), ("600002.SH", 10.))]
    assign_pools(rows, route({"phase": "rally"}), None, "2026-12-03")
    assert [r["observation"]["pool"]["id"] for r in rows] == ["C", "A"]
    assert all(r["symbols"] == ["600002.SH"] for r in desired_rules({"records": rows}))


def test_stop_cooldown_is_per_publication_and_conditions(monkeypatch):
    from app.strategy import monitor

    engine = monitor.MonitorRuleEngine()
    frame = pl.DataFrame({"symbol": ["600001.SH"], "close": [8.]})
    rule = {"id": "evening_stop_600001_sh", "name": "止损", "type": "price", "scope": "symbols",
            "symbols": ["600001.SH"], "cooldown_seconds": 86400, "managed_by": "evening_report",
            "conditions": [{"field": "close", "op": "<", "value": 9.}],
            "source": {"next_trade_date": "2026-12-03", "version": "v1"}}
    for day, threshold, expected in [("2026-12-03", 9., 1), ("2026-12-03", 9., 0),
                                     ("2026-12-04", 9., 1), ("2026-12-04", 9.5, 1)]:
        monkeypatch.setattr(monitor, "cn_today", lambda day=day: date.fromisoformat(day))
        rule = {**rule, "source": {"next_trade_date": day, "version": day},
                "conditions": [{"field": "close", "op": "<", "value": threshold}]}
        engine.set_rules([rule])
        assert len(engine.evaluate(frame)) == expected


def test_historical_dragon_filters_illiquid_and_out_of_scope_candidates():
    from app.services.evening_report_engine import build_report
    from app.services.evening_report_niche import competition_facts

    cal = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(80)]
    symbols = [f"60000{i}.SH" for i in range(6)]
    day1_idx, day2_idx = 78, 79
    bars = []
    for i, day in enumerate(cal):
        for j, sym in enumerate(symbols):
            close = 10. + i * .001
            # 首日两只主板股同为三板；600000.SH 成交 1 亿但排序键（历史涨停次数与代码）原本靠前，
            # 600001.SH 成交 4 亿；次日两股均断板，由 600002.SH 首板维持分支入围。
            if j == 0 and i in (day1_idx - 4, day1_idx - 3, day1_idx - 2, day1_idx - 1, day1_idx):
                height = i - (day1_idx - 2) + 1 if i >= day1_idx - 2 else 1
            elif j == 1 and i in (day1_idx - 2, day1_idx - 1, day1_idx):
                height = i - (day1_idx - 2) + 1
            elif j == 2 and i == day2_idx:
                height = 1
            else:
                height = 0
            bars.append(dict(
                symbol=sym, date=day, close=close, high=close, raw_high=close, raw_close=close,
                low=close - .2, open=close - .1, raw_low=close - .2, formal=True,
                ma5=close, ma10=close, ma20=close - .05, bull_bear_line=close - .05,
                volume=1e6, amount=1e8 if j == 0 else 4e8,
                signal_limit_up=height > 0, consecutive_limit_ups=height,
            ))
    meta = pl.DataFrame({
        "symbol": symbols, "board": ["main"] * 6, "name": symbols,
        "in_scope": [True] * 6, "trading_normal": [True] * 6,
        "qualification_pause": [False] * 6, "regime": ["10%"] * 6,
    })
    members = pl.DataFrame(
        [(s, "A", "概念A", "concept") for s in symbols],
        schema=["symbol", "sector_id", "sector_name", "source"], orient="row",
    )
    market = {"phase": "rally", "state": "strong"}
    prices_df = pl.DataFrame(bars)
    day1_report = build_report(EveningInputs(
        cal[day1_idx], cal[:day1_idx + 1], prices_df.filter(pl.col("date") <= cal[day1_idx]),
        meta, members, market=market,
    ))
    day1_by_sym = {r["symbol"]: r for r in day1_report["records"]}
    assert day1_by_sym["600001.SH"]["observation"]["niche"]["id"] == "dragon"
    assert "600000.SH" not in day1_by_sym

    day2_inputs = EveningInputs(cal[day2_idx], cal, prices_df, meta, members, market=market)
    day2_report = build_report(day2_inputs)
    day2_by_sym = {r["symbol"]: r for r in day2_report["records"]}
    dragon_obs = day2_by_sym["600001.SH"]["observation"]
    assert dragon_obs["niche"]["id"] == "dragon"
    assert dragon_obs["niche"]["evidence"]["dragon"] == {"highest": False, "trend": False, "recent": True}
    assert "600000.SH" not in day2_by_sym

    # 校验三态：流动性已知不达标与非研究范围均判 False（不误判未知、不抢占 winner），
    # 满足条件但近 5 日成交额缺失时判 None 且不抢占 winner。
    b = rank_branches(day2_inputs, cal, {})
    facts = competition_facts(b, cal)
    assert facts["A", "600000.SH"]["previous_dragon"] is False
    assert facts["A", "600001.SH"]["previous_dragon"] is True

    b_unknown = dict(b, history=b["history"].with_columns(
        pl.when(pl.col("symbol") == "600000.SH").then(None).otherwise(pl.col("amount")).alias("amount"),
    ))
    unknown_facts = competition_facts(b_unknown, cal)
    assert unknown_facts["A", "600000.SH"]["previous_dragon"] is None
    assert unknown_facts["A", "600001.SH"]["previous_dragon"] is True

    b_out_scope = dict(
        b,
        history=b["history"].with_columns(pl.lit(5e8).alias("amount")),
        metadata=b["metadata"].with_columns(
            pl.when(pl.col("symbol") == "600000.SH").then(False).otherwise(pl.col("in_scope")).alias("in_scope"),
        ),
    )
    out_scope_facts = competition_facts(b_out_scope, cal)
    assert out_scope_facts["A", "600000.SH"]["previous_dragon"] is False
    assert out_scope_facts["A", "600001.SH"]["previous_dragon"] is True


def test_stale_monitor_page_toggle_cannot_overwrite_or_recreate_managed_rules(tmp_path, private_owner, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.monitor_rules import router as rules_router
    from app.services import evening_report_monitor as monitor
    from app.strategy import monitor_rules

    symbol = "600001.SH"

    def make_report(pool: str, stop_price: float = 9.6, version: str = "v1"):
        return {
            "version": version, "trade_date": "2026-12-03", "next_trade_date": "2026-12-04",
            "records": [{"selected": True, "symbol": symbol, "observation": {
                "pool": {"id": pool},
                "next_day_plan": {"support_price": 10.0, "stop_price": stop_price},
            }}],
        }

    monkeypatch.setattr(monitor.auth, "get_store", lambda root: SimpleNamespace(
        list_active_users=lambda: [{"id": private_owner.id, "role": "admin"}]))

    app = FastAPI()
    app.include_router(rules_router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.state.user_runtimes = SimpleNamespace(get=lambda _u: SimpleNamespace(monitor_engine=None))
    client = TestClient(app)

    # 1. 新定稿清空 A 池后，旧页面带昨日 symbols 点启用必须返回 400 且不恢复旧标的；
    #    旧页面点停用也不得抹除 paused_reason，避免被误记为永久手动停用。
    monitor.sync_after_publication(tmp_path, make_report("A", stop_price=9.6, version="v1"))
    stale_attack = monitor_rules.load_one(tmp_path, "evening_a_attack")
    stale_stop = monitor_rules.load_one(tmp_path, "evening_stop_600001_sh")
    assert stale_attack["symbols"] == [symbol]

    monitor.sync_after_publication(tmp_path, make_report("C", stop_price=9.6, version="v2"))
    paused = monitor_rules.load_one(tmp_path, "evening_a_attack")
    assert paused["symbols"] == [] and paused["enabled"] is False and paused.get("paused_reason")

    res_enable = client.post("/api/monitor-rules", json={**stale_attack, "enabled": True})
    assert res_enable.status_code == 400
    after_enable = monitor_rules.load_one(tmp_path, "evening_a_attack")
    assert after_enable["symbols"] == [] and after_enable["enabled"] is False and after_enable.get("paused_reason")

    res_disable = client.post("/api/monitor-rules", json={**stale_attack, "enabled": False})
    assert res_disable.status_code == 200
    after_disable = monitor_rules.load_one(tmp_path, "evening_a_attack")
    assert after_disable["symbols"] == [] and after_disable["enabled"] is False and after_disable.get("paused_reason")

    # 2. 止损价更新后，旧页面携带旧止损价 9.60 切换开关，只能改 enabled，必须保留新止损价 9.40。
    monitor.sync_after_publication(tmp_path, make_report("B", stop_price=9.4, version="v3"))
    stale_b = monitor_rules.load_one(tmp_path, "evening_b_600001_sh")
    res_toggle_off = client.post("/api/monitor-rules", json={**stale_stop, "enabled": False})
    assert res_toggle_off.status_code == 200
    updated_stop = monitor_rules.load_one(tmp_path, "evening_stop_600001_sh")
    assert updated_stop["enabled"] is False
    assert updated_stop["conditions"][0]["value"] == pytest.approx(9.4)

    res_toggle_on = client.post("/api/monitor-rules", json={**stale_stop, "enabled": True})
    assert res_toggle_on.status_code == 200
    re_enabled_stop = monitor_rules.load_one(tmp_path, "evening_stop_600001_sh")
    assert re_enabled_stop["enabled"] is True
    assert re_enabled_stop["conditions"][0]["value"] == pytest.approx(9.4)

    # 3. 已被新定稿移除的托管规则，旧页面切开关必须返回 409 且不被重建为个人规则。
    monitor.sync_after_publication(tmp_path, make_report("C", stop_price=9.4, version="v4"))
    assert monitor_rules.load_one(tmp_path, "evening_b_600001_sh") is None
    assert monitor_rules.load_one(tmp_path, "evening_stop_600001_sh") is None

    stale_b_without_tag = {k: v for k, v in stale_b.items() if k != "managed_by"}
    assert client.post("/api/monitor-rules", json={**stale_b_without_tag, "enabled": False}).status_code == 409
    assert client.post("/api/monitor-rules", json={**stale_stop, "enabled": False}).status_code == 409
    assert monitor_rules.load_one(tmp_path, "evening_b_600001_sh") is None
    assert monitor_rules.load_one(tmp_path, "evening_stop_600001_sh") is None

    # 后续该股再次入选晚报 B 池，托管刷新不会因残留个人规则 ID 冲突而失败。
    monitor.sync_after_publication(tmp_path, make_report("B", stop_price=9.2, version="v5"))
    recreated = monitor_rules.load_one(tmp_path, "evening_stop_600001_sh")
    assert recreated is not None and recreated["managed_by"] == "evening_report"
    assert recreated["conditions"][0]["value"] == pytest.approx(9.2)


def test_expired_managed_rules_excluded_from_intraday_pool_and_quota(tmp_path, private_owner, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import monitor_rules as rules_api
    from app.services import evening_report_monitor as em
    from app.services import ordinary_minute
    from app.strategy import monitor as monitor_mod
    from app.strategy import monitor_rules

    report = {
        "version": "v1", "trade_date": "2026-12-03", "next_trade_date": "2026-12-04",
        "records": [{"selected": True, "symbol": "600001.SH", "observation": {
            "pool": {"id": "A"}, "next_day_plan": {"support_price": 10.0, "stop_price": 9.3},
        }}],
    }
    admins = [{"id": private_owner.id, "role": "admin"}]
    monkeypatch.setattr(em.auth, "get_store", lambda _root=None: SimpleNamespace(list_active_users=lambda: admins))
    monkeypatch.setattr("app.services.auth.get_store", lambda _root=None: SimpleNamespace(list_active_users=lambda: admins))
    monkeypatch.setattr("app.services.etf_flow.enabled_symbols", lambda _root: [])
    monkeypatch.setattr("app.services.kline_sync.intraday_monitor_support", lambda _cap: {"available": True, "max_symbols": 1, "reason": ""})

    assert em.sync_after_publication(tmp_path, report) is True
    assert em.sync_after_publication(tmp_path, report) is False

    engine = monitor_mod.MonitorRuleEngine()
    engine.set_data_dir(tmp_path)
    engine.set_rules(monitor_rules.load_all(tmp_path))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), resolve_asset_type=lambda _s: "stock")

    app = FastAPI()
    app.include_router(rules_api.router)
    app.state.repo = repo
    app.state.capabilities = None
    app.state.user_runtimes = SimpleNamespace(get=lambda _u: SimpleNamespace(monitor_engine=None))
    client = TestClient(app)
    personal = {
        "id": "my_intraday", "name": "个人分时", "type": "signal", "scope": "symbols",
        "symbols": ["600002.SH"], "enabled": True,
        "conditions": [{"field": "csgi_evening_attack_5m", "op": "truth"}],
    }

    # D 日盘后（next_trade_date > today）：不进入当日盘中计算/采集，但 API 限额已生效。
    for mod in (monitor_mod, ordinary_minute, rules_api):
        monkeypatch.setattr(mod, "cn_today", lambda: date(2026, 12, 3))
    assert engine.intraday_signal_symbols("stock") == set()
    assert "600001.SH" not in ordinary_minute.collection_pool(repo)["stock"]
    assert client.post("/api/monitor-rules", json=personal).status_code == 400

    # D+1 生效日（next_trade_date == today）：进入盘中特征、普通分钟采集与限额统计。
    for mod in (monitor_mod, ordinary_minute, rules_api):
        monkeypatch.setattr(mod, "cn_today", lambda: date(2026, 12, 4))
    assert engine.intraday_signal_symbols("stock") == {"600001.SH"}
    assert "600001.SH" in ordinary_minute.collection_pool(repo)["stock"]
    assert client.post("/api/monitor-rules", json=personal).status_code == 400

    # D+2 过期日（next_trade_date < today）：三处均排除过期托管规则，不再阻塞个人分时保存或报过期警告。
    for mod in (monitor_mod, ordinary_minute, rules_api):
        monkeypatch.setattr(mod, "cn_today", lambda: date(2026, 12, 5))
    assert engine.intraday_signal_symbols("stock") == set()
    assert "600001.SH" not in ordinary_minute.collection_pool(repo)["stock"]
    assert client.post("/api/monitor-rules", json=personal).status_code == 200
    monkeypatch.setattr("app.services.kline_sync.intraday_monitor_support", lambda _cap: {"available": False, "max_symbols": 0, "reason": "无分时能力"})
    listed = {r["id"]: r for r in client.get("/api/monitor-rules").json()["rules"]}
    assert "runtime_warning" not in listed["evening_a_attack"]
    assert listed["my_intraday"].get("runtime_warning") == "无分时能力"


def test_publication_syncs_monitor_before_sse_and_notifies_on_retry_recovery(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.services import evening_report_jobs as jobs
    from app.services.evening_report_rules import SELECTION_POLICY_VERSION

    day = date(2026, 12, 3)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    payload = {
        "trade_date": "2026-12-03", "selection_policy_version": SELECTION_POLICY_VERSION,
        "records": [], "audit": {},
    }

    events: list[str] = []
    sync_outcomes = iter([RuntimeError("boom"), True, False])

    def fake_sync(_root, _report):
        events.append("sync")
        outcome = next(sync_outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(jobs, "require_ready", lambda _d, _day: {"stock_generation": "g1", "cutoff": "c1"})
    monkeypatch.setattr(jobs, "load_inputs", lambda *_a, **_kw: SimpleNamespace())
    monkeypatch.setattr("app.services.evening_report_engine.build_report", lambda *_a, **_kw: payload)
    monkeypatch.setattr("app.services.evening_report_monitor.sync_after_publication", fake_sync)
    monkeypatch.setattr("app.services.shared_runtime.publish_data_update", lambda _d, ds: events.append(f"sse:{','.join(ds)}"))

    # 1. 首次定稿同步失败：仍按先 sync 后 sse 顺序执行（写入 notified_version）。
    jobs.generate(repo, day, progress=lambda *_a, **_kw: None)
    assert events == ["sync", "sse:evening_report"]

    # 2. 重试补刷成功（changed=True）：先 sync 再补发 sse:evening_report。
    events.clear()
    jobs.generate(repo, day, progress=lambda *_a, **_kw: None)
    assert events == ["sync", "sse:evening_report"]

    # 3. 再次调用无实际变更（changed=False）：不再重复广播 sse。
    events.clear()
    jobs.generate(repo, day, progress=lambda *_a, **_kw: None)
    assert events == ["sync"]


def test_rank_branches_lhb_strictly_causal_ignores_future_day_file(tmp_path):
    import json

    from test_evening_report_observation import observation_inputs

    from app.services.evening_report_branch import (
        branch_scores,
        load_dragon_tiger_net_buys,
        member_facts,
    )

    inputs = observation_inputs()
    cal = inputs.calendar
    day = inputs.trade_date
    prev_day = cal[-2]
    # 让 D-1 同样存在活跃涨停分支，以便同时验证 D-1 分支评分、previous_top_ids 与 is_persistent
    inputs.prices = inputs.prices.with_columns(
        pl.when((pl.col("date") == prev_day) & ~pl.col("symbol").str.starts_with("300"))
        .then(True)
        .otherwise(pl.col("signal_limit_up"))
        .alias("signal_limit_up"),
    )
    dt_dir = tmp_path / "dragon_tiger"
    dt_dir.mkdir(parents=True)

    days = cal[-27:]
    members = inputs.memberships.filter(pl.col("source") == "concept").select("sector_id", "sector_name", "symbol")
    facts = member_facts(values_frame(inputs.prices, cal, days, {}), members, inputs.metadata, days)

    # 1) 仅有 D 日缓存时，D-1 仍保持无龙虎榜重归一（50%/50%），绝不可受未来 date=D.json 影响
    lhb_none = load_dragon_tiger_net_buys(tmp_path, cal[-11:])
    inputs.lhb_net_buy_symbols = lhb_none
    base_res = rank_branches(inputs, cal, {})
    base_prev_scores = branch_scores(facts, prev_day, cal, members=members, lhb_net_buy_symbols=lhb_none)

    (dt_dir / f"date={day}.json").write_text(json.dumps({"boards": {"all": {"stock_items": [
        {"thscode": f"000{8 + i:03d}.SZ", "net_value": 5e7} for i in range(4)
    ]}}}))
    lhb_only_d = load_dragon_tiger_net_buys(tmp_path, cal[-11:])
    inputs.lhb_net_buy_symbols = lhb_only_d
    after_only_d = rank_branches(inputs, cal, {})
    prev_scores_only_d = branch_scores(facts, prev_day, cal, members=members, lhb_net_buy_symbols=lhb_only_d)
    assert prev_scores_only_d == base_prev_scores
    assert all(r["dims"]["lhb_net_buy_count"] is None for r in prev_scores_only_d)
    assert after_only_d["previous_top_ids"] == base_res["previous_top_ids"]

    # 2) 补入 D-10 与 D-1 缓存，再修改 D 日缓存：D-1 纳入 D-10..D-1（2只净买），且修改 D 日不改变 D-1 评分/previous_top_ids/is_persistent
    (dt_dir / f"date={cal[-11]}.json").write_text(json.dumps({"boards": {"all": {"stock_items": [
        {"thscode": "000004.SZ", "net_value": 1e7},
    ]}}}))
    (dt_dir / f"date={prev_day}.json").write_text(json.dumps({"boards": {"all": {"stock_items": [
        {"thscode": "000005.SZ", "net_value": 1e7},
    ]}}}))
    lhb_before = load_dragon_tiger_net_buys(tmp_path, cal[-11:])
    inputs.lhb_net_buy_symbols = lhb_before
    res_before = rank_branches(inputs, cal, {})
    prev_before = branch_scores(facts, prev_day, cal, members=members, lhb_net_buy_symbols=lhb_before)

    (dt_dir / f"date={day}.json").write_text(json.dumps({"boards": {"all": {"stock_items": [
        {"thscode": f"000{12 + i:03d}.SZ", "net_value": 9e7} for i in range(4)
    ]}}}))
    lhb_after = load_dragon_tiger_net_buys(tmp_path, cal[-11:])
    inputs.lhb_net_buy_symbols = lhb_after
    res_after = rank_branches(inputs, cal, {})
    prev_after = branch_scores(facts, prev_day, cal, members=members, lhb_net_buy_symbols=lhb_after)

    assert prev_after == prev_before
    assert {r["id"]: r["dims"]["lhb_net_buy_count"] for r in prev_after}["t1"] == 2.0
    assert res_after["previous_top_ids"] == res_before["previous_top_ids"]
    assert all(
        r["is_persistent"] == (r["c_top10"] >= 2 or r["id"] in res_before["previous_top_ids"])
        for r in res_after["top"]
    )


def test_v4_version_constants_values_frame_and_member_facts_compat(inputs):
    from app.services.evening_report_branch import member_facts
    from app.services.evening_report_rules import RULE_VERSION, SELECTION_POLICY_VERSION
    from app.services.evening_report_tracks import VERSION as TRACK_VERSION

    assert RULE_VERSION == "evening-v5"
    assert SELECTION_POLICY_VERSION == "mainline-track-v5"
    assert TRACK_VERSION == "attack-rule-v4"

    cal = inputs.calendar
    sym = inputs.metadata["symbol"][0]
    p = inputs.prices.filter(pl.col("symbol") == sym).with_columns(
        pl.when(pl.col("date") == cal[-2]).then(0.0).otherwise(pl.col("open")).alias("open")
    )
    vf = values_frame(p, cal, cal[-3:], {})
    assert {"open", "close", "high", "seals"} <= set(vf.columns)
    rows = {r["date"]: r for r in vf.to_dicts()}
    assert rows[cal[-2]]["open"] is None
    assert rows[cal[-1]]["open"] > 0 and rows[cal[-1]]["close"] > 0 and rows[cal[-1]]["high"] > 0
    assert rows[cal[-1]]["seals"] == 0

    # member_facts 缺 return_20d 列时（兼容 market_eye.py）不抛异常且置 branch_return_20d=None
    members = inputs.memberships.filter(pl.col("sector_id") == "A").select("sector_id", "sector_name", "symbol")
    hist_full = values_frame(inputs.prices, cal, cal[-3:], {})
    facts_with = member_facts(hist_full, members, inputs.metadata, cal[-3:])
    facts_without = member_facts(hist_full.drop("return_20d"), members, inputs.metadata, cal[-3:])
    assert facts_with.filter(pl.col("date") == cal[-1])["branch_return_20d"][0] is not None
    assert facts_without.filter(pl.col("date") == cal[-1])["branch_return_20d"][0] is None


def test_branch_mid_health_and_rotation_degraded_hard_drop():
    from app.services.evening_report_branch import compute_branch_mid_health
    from app.services.evening_report_tracks import REASONS

    day, prev_day = "2026-06-10", "2026-06-09"
    members = pl.DataFrame(
        [
            # S1: 中位样本仅 1 只（剔除 prev_dragon 600001 后只剩 600002），即使大面 -10% 也不降级
            ("S1", "600001.SH"), ("S1", "600002.SH"),
            # S2: 中位样本 2 只（600003 跌 -8% 触发大面、600004 冲高回落 14% 触发大面）-> 降级
            ("S2", "600001.SH"), ("S2", "600003.SH"), ("S2", "600004.SH"),
            # S3: 中位样本 2 只，大面率 0% 但均收益 -0.045 <= -0.04 -> 降级
            ("S3", "600005.SH"), ("S3", "600006.SH"),
            # S4: 中位样本 2 只健康 -> 不降级
            ("S4", "600007.SH"), ("S4", "600008.SH"),
        ],
        schema=["sector_id", "symbol"], orient="row",
    )
    hist = pl.DataFrame([
        # prev_day
        {"symbol": "600001.SH", "date": prev_day, "halted": False, "amount": 9e8, "consecutive_limit_ups": 4, "change_pct": 0.10, "close": 10.0, "high": 10.0},
        {"symbol": "600002.SH", "date": prev_day, "halted": False, "amount": 5e8, "consecutive_limit_ups": 2, "change_pct": 0.10, "close": 10.0, "high": 10.0},
        {"symbol": "600003.SH", "date": prev_day, "halted": False, "amount": 6e8, "consecutive_limit_ups": 3, "change_pct": 0.10, "close": 10.0, "high": 10.0},
        {"symbol": "600004.SH", "date": prev_day, "halted": False, "amount": 5e8, "consecutive_limit_ups": 0, "change_pct": 0.05, "close": 10.0, "high": 10.0},
        {"symbol": "600005.SH", "date": prev_day, "halted": False, "amount": 5e8, "consecutive_limit_ups": 2, "change_pct": 0.10, "close": 10.0, "high": 10.0},
        {"symbol": "600006.SH", "date": prev_day, "halted": False, "amount": 4e8, "consecutive_limit_ups": 0, "change_pct": 0.03, "close": 10.0, "high": 10.0},
        {"symbol": "600007.SH", "date": prev_day, "halted": False, "amount": 5e8, "consecutive_limit_ups": 2, "change_pct": 0.10, "close": 10.0, "high": 10.0},
        {"symbol": "600008.SH", "date": prev_day, "halted": False, "amount": 4e8, "consecutive_limit_ups": 0, "change_pct": 0.04, "close": 10.0, "high": 10.0},
        # day
        {"symbol": "600001.SH", "date": day, "halted": False, "amount": 8e8, "consecutive_limit_ups": 0, "change_pct": -0.09, "close": 9.1, "high": 10.0},
        {"symbol": "600002.SH", "date": day, "halted": False, "amount": 4e8, "consecutive_limit_ups": 0, "change_pct": -0.10, "close": 9.0, "high": 10.0},
        {"symbol": "600003.SH", "date": day, "halted": False, "amount": 5e8, "consecutive_limit_ups": 0, "change_pct": -0.08, "close": 9.2, "high": 9.8},
        {"symbol": "600004.SH", "date": day, "halted": False, "amount": 4e8, "consecutive_limit_ups": 0, "change_pct": -0.02, "close": 9.8, "high": 11.4},
        {"symbol": "600005.SH", "date": day, "halted": False, "amount": 4e8, "consecutive_limit_ups": 0, "change_pct": -0.05, "close": 9.5, "high": 10.0},
        {"symbol": "600006.SH", "date": day, "halted": False, "amount": 3e8, "consecutive_limit_ups": 0, "change_pct": -0.04, "close": 9.6, "high": 10.0},
        {"symbol": "600007.SH", "date": day, "halted": False, "amount": 4e8, "consecutive_limit_ups": 0, "change_pct": 0.03, "close": 10.3, "high": 10.5},
        {"symbol": "600008.SH", "date": day, "halted": False, "amount": 3e8, "consecutive_limit_ups": 0, "change_pct": 0.01, "close": 10.1, "high": 10.2},
    ])
    health = compute_branch_mid_health(
        hist, members, ["S1", "S2", "S3", "S4"],
        {"S1": {"600001.SH"}, "S2": {"600001.SH"}, "S3": set(), "S4": set()},
        day, prev_day,
    )
    assert health["S1"]["mid_sample_count"] == 1 and health["S1"]["rotation_degraded"] is False
    assert health["S2"]["mid_sample_count"] == 2 and health["S2"]["mid_big_loss_rate"] == 1.0 and health["S2"]["rotation_degraded"] is True
    assert health["S3"]["mid_sample_count"] == 2 and health["S3"]["mid_big_loss_rate"] == 0.0 and health["S3"]["rotation_degraded"] is True
    assert health["S4"]["mid_sample_count"] == 2 and health["S4"]["rotation_degraded"] is False

    # assign_pools: rotation_degraded 对 relay/catch_up 硬降 C 池留痕（跳过 B 回退），不伤 dragon/core_cap；one_word/headroom_tight 优先
    assert "branch_mid_collapse" in REASONS
    base_v = dict(
        close=10.0, raw_close=10.0, raw_high=10.1, raw_low=9.0, low=9.0, low_5d=9.5, ma10=10.0,
        signal_limit_up=False, breakout_20d_close=True, prior_highest_close=9.8,
        amount_ratio_20d=2.0, close_position=0.9, upper_shadow=0.01, bull_bear_line=8.5, previous_high=9.5,
    )
    degraded_ref = {"id": "S2", "rotation_degraded": True, "is_persistent": True}
    rows = [
        {"symbol": "600010.SH", "observation": {"board": "main", "niche": {"id": "relay"}, "values": dict(base_v), "primary_branch": degraded_ref, "dip": {"status": "full"}}},
        {"symbol": "600011.SH", "observation": {"board": "main", "niche": {"id": "catch_up"}, "values": dict(base_v), "primary_branch": degraded_ref, "dip": {"status": "full"}}},
        {"symbol": "600012.SH", "observation": {"board": "main", "niche": {"id": "dragon"}, "values": dict(base_v), "primary_branch": degraded_ref}},
        {"symbol": "600013.SH", "observation": {"board": "main", "niche": {"id": "relay"}, "values": dict(base_v, one_word_limit_up=True), "primary_branch": degraded_ref}},
        {"symbol": "600014.SH", "observation": {"board": "main", "niche": {"id": "relay"}, "values": dict(base_v), "primary_branch": degraded_ref, "dip": {"status": "full"},
         "abnormal_move": {"next_day_headroom": {"status": "known", "d1_limit_triggers_severe": True}}}},
    ]
    assign_pools(rows, route({"phase": "rally"}), None, day)
    by_sym = {r["symbol"]: r["observation"]["pool"] for r in rows}
    assert by_sym["600010.SH"]["id"] == "C" and by_sym["600010.SH"]["reason_code"] == "branch_mid_collapse"
    assert by_sym["600011.SH"]["id"] == "C" and by_sym["600011.SH"]["reason_code"] == "branch_mid_collapse"
    assert by_sym["600012.SH"]["id"] == "A"
    assert by_sym["600013.SH"]["id"] == "C" and by_sym["600013.SH"]["reason_code"] == "one_word_no_turnover"
    assert by_sym["600014.SH"]["id"] == "C" and by_sym["600014.SH"]["reason_code"] == "abnormal_headroom_tight"


def test_effective_identity_score_big_yang_top3_and_dragon_trend_relativization():
    from app.services.evening_report_niche import SORT, competition_facts, sort_keys

    assert "effective_identity_score" in SORT["dragon"]
    assert "effective_identity_score" in SORT["chinext_elastic"]
    # sort_keys 缺 effective_identity_score 时回退 identity_score
    k_fallback = sort_keys("chinext_elastic", {"symbol": "300001.SZ", "observation": {"values": {"identity_score": 36}}}, {})
    assert k_fallback[1] == (False, -36)

    cal = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(80)]
    # 0: 流动性不达标高涨幅(1e8, +80%), 1: 合法流动性领涨(+38%, 2涨停+1大阳前3 -> eff=45), 2: 合法次高(+32%),
    # 3..7: 低涨幅成员压低 branch_return_20d（同时在 D 日有涨停使分支入围）
    symbols = [f"60000{i}.SH" for i in range(8)]
    bars = []
    for i, day in enumerate(cal):
        for j, sym in enumerate(symbols):
            base = 10.0
            if j == 0:
                close = base * (1.45 if i >= 78 else 1.0)
                open_p, amt, lu, h = close * 0.99, 1e8, False, 0
            elif j == 1:
                if i == 70:
                    close, open_p, lu, h = 11.0, 10.2, True, 1
                elif i == 72:
                    close, open_p, lu, h = 12.1, 11.1, True, 1
                elif i == 75:
                    # 未涨停大阳(+8%)且成交额分支前3 -> big_yang_top3 +1 -> (2+0.5)*18 = 45
                    close, open_p, lu, h = 13.068, 12.1, False, 0
                elif i == 76:
                    close, open_p, lu, h = 13.65, 13.3, False, 0
                elif i >= 77:
                    close, open_p, lu, h = 14.2, 13.9, False, 0
                else:
                    close, open_p, lu, h = (12.1 if i > 72 else 11.0 if i > 70 else 10.0), 10.0, False, 0
                amt = 6e8
            elif j == 2:
                close = 13.2 if i >= 78 else 10.0
                open_p, amt, lu, h = close * 0.99, 5e8, False, 0
            else:
                close = 10.0 + (0.01 if i == 79 and j == 3 else 0.0)
                lu = i == 79 and j in (3, 4)
                h = 1 if lu else 0
                open_p, amt = close * 0.99, 4e8 if j == 3 else 2e8
            bars.append(dict(
                symbol=sym, date=day, close=close, open=open_p, high=close, low=min(open_p, close) - 0.1,
                raw_close=close, raw_open=open_p, raw_high=close, raw_low=min(open_p, close) - 0.1,
                formal=True, ma5=close, ma10=close, ma20=close - 0.05, bull_bear_line=close - 0.1,
                volume=1e6, amount=amt, signal_limit_up=lu, consecutive_limit_ups=h,
            ))
    meta = pl.DataFrame({
        "symbol": symbols, "board": ["main"] * 8, "name": symbols,
        "in_scope": [True] * 8, "trading_normal": [True] * 8,
        "qualification_pause": [False] * 8, "regime": ["10%"] * 8,
    })
    members = pl.DataFrame(
        [(s, "A", "概念A", "concept") for s in symbols],
        schema=["symbol", "sector_id", "sector_name", "source"], orient="row",
    )
    inp = EveningInputs(cal[-1], cal, pl.DataFrame(bars), meta, members)
    b = rank_branches(inp, cal, {})
    facts, prev_dragons = competition_facts(b, cal, return_prev_dragons=True)
    # 600001.SH：2次涨停 + 1次未涨停大阳前3（涨停日与大阳互斥不重复计）=> eff = 45.0；
    # 600000.SH 流动性 1亿不阻挡 600001.SH 成为超额居首；D-1 同步走 trend 口径当选唯一总龙
    assert facts["A", "600001.SH"]["effective_identity_score"] == pytest.approx(45.0)
    assert facts["A", "600001.SH"]["is_top_excess_20d"] is True
    assert facts["A", "600002.SH"]["is_top_excess_20d"] is False
    assert facts["A", "600000.SH"]["is_top_excess_20d"] is False
    assert prev_dragons["A"] == {"600001.SH"}
    assert facts["A", "600001.SH"]["previous_dragon"] is True

    records = {}
    for (s,), frame in inp.prices.partition_by("symbol", as_dict=True).items():
        vals = stock_values({r["date"]: r for r in frame.to_dicts()}, cal, set(), regime="10%")
        records[s] = {"symbol": s, "selected": False, "observation": {
            "values": vals, "board": "main", "eligibility": {"value": s != "600007.SH"},
        }}
    orig_persistent = b["top"][0]["is_persistent"]
    selected = allocate(records, b, cal, route({"phase": "rally"}))
    assert b["top"][0]["is_persistent"] is orig_persistent
    assert "mid_health" in b["top"][0] and "rotation_degraded" in b["top"][0]
    # Top 5 分支全部成员（含不具备资格的 600007.SH）均回填 effective_identity_score
    assert records["600001.SH"]["observation"]["values"]["effective_identity_score"] == pytest.approx(45.0)
    assert "effective_identity_score" in records["600007.SH"]["observation"]["values"]
    assert "600001.SH" in selected
    assert records["600001.SH"]["observation"]["niche"]["id"] == "dragon"
    assert records["600001.SH"]["observation"]["niche"]["evidence"]["dragon"]["trend"] is True
    assert records["600001.SH"]["observation"]["primary_branch"]["rotation_degraded"] is False


def test_attack_v4_amount_residency_linkage_and_atr_adaptive_shadow():
    # 1) 量比上限与收盘驻留联动：pass_max < r <= edge_max 且 close_position >= 0.75 升级 pass
    main_up = attack_grade(dict(amount_ratio_20d=4.5, close_position=0.75, upper_shadow=0.02, signal_limit_up=False), {"status": "pass"}, "main")
    assert main_up["checks"]["amount_ratio"] == "pass" and main_up["grade"] == "A1"
    main_edge = attack_grade(dict(amount_ratio_20d=4.5, close_position=0.74, upper_shadow=0.02, signal_limit_up=False), {"status": "pass"}, "main")
    assert main_edge["checks"]["amount_ratio"] == "edge" and main_edge["grade"] == "A2"
    main_fail = attack_grade(dict(amount_ratio_20d=5.01, close_position=0.99, upper_shadow=0.0, signal_limit_up=False), {"status": "pass"}, "main")
    assert main_fail["checks"]["amount_ratio"] == "fail" and main_fail["grade"] is None
    gem_up = attack_grade(dict(amount_ratio_20d=7.5, close_position=0.80, upper_shadow=0.03, signal_limit_up=False), {"status": "pass"}, "chinext")
    assert gem_up["checks"]["amount_ratio"] == "pass" and gem_up["grade"] == "A1"

    # 2) 上影容忍度自适应 atr14_pct（None 回退固定下限）
    main_atr = attack_grade(dict(amount_ratio_20d=2.0, close_position=0.72, upper_shadow=0.038, atr14_pct=0.08, signal_limit_up=False), {"status": "pass"}, "main")
    assert main_atr["checks"]["residency"] == "pass" and main_atr["grade"] == "A1"
    main_no_atr = attack_grade(dict(amount_ratio_20d=2.0, close_position=0.72, upper_shadow=0.038, atr14_pct=None, signal_limit_up=False), {"status": "pass"}, "main")
    assert main_no_atr["checks"]["residency"] == "edge" and main_no_atr["grade"] == "A2"
    gem_atr = attack_grade(dict(amount_ratio_20d=2.0, close_position=0.72, upper_shadow=0.058, atr14_pct=0.12, signal_limit_up=False), {"status": "pass"}, "chinext")
    assert gem_atr["checks"]["residency"] == "pass" and gem_atr["grade"] == "A1"


def test_minute_checks_vwap_qfq_ex_rights_zero_vol_and_short_tail():
    from app.services.evening_report_tracks import minute_checks

    day = "2026-11-03"
    times = [datetime.fromisoformat(f"{day}T{hour}") + timedelta(minutes=i)
             for hour in ("09:31", "13:01") for i in range(120)]

    # 1) 含除权因子（QFQ close~5.x, 原始 amount 为 2x 价格口径）+ 前 3 分钟零成交量（除零保护且不入分母）
    # 故意使 close < open（阳线成交占比 positive_amount_ratio < 0.55），但全程站上 vwap_qfq 且 5m 放量 >= 2.0 -> pass
    rows = []
    for i, t in enumerate(times):
        if i < 3:
            rows.append({"datetime": t, "open": 5.0, "close": 5.0, "high": 5.0, "volume": 0.0, "amount": 0.0})
        elif i < 50:
            rows.append({"datetime": t, "open": 5.05, "close": 5.00, "high": 5.06, "volume": 50.0, "amount": 50.0 * 100 * 10.0})
        else:
            vol = 500.0 if 48 <= i <= 52 else 50.0
            rows.append({"datetime": t, "open": 5.25, "close": 5.20, "high": 5.26, "volume": vol, "amount": vol * 100 * 10.4})
    res = minute_checks(pl.DataFrame(rows), day, "breakout", 5.10)
    assert res["status"] == "pass"
    assert res["positive_amount_ratio"] < 0.55
    assert res["vwap_hold_ratio"] == pytest.approx(1.0)
    assert res["volume_ratio_5m"] >= 2.0

    # 2) 尾盘最后 4 根才突破（len(frame[idx0:]) == 4 < 5）-> unavailable 且保留审计值
    late_rows = [
        {"datetime": t, "open": 10.0, "close": 10.3 if i >= 236 else 10.0, "high": 10.3 if i >= 236 else 10.05,
         "volume": 500.0 if i >= 234 else 50.0, "amount": 5000.0}
        for i, t in enumerate(times)
    ]
    late = minute_checks(pl.DataFrame(late_rows), day, "breakout", 10.1)
    assert late["status"] == "unavailable"
    assert late["vwap_hold_ratio"] == pytest.approx(1.0)
    assert late["volume_ratio_5m"] >= 2.0

    # 3) 跌破分时均价（vwap_hold_ratio < 0.60）即使 positive_amount_ratio >= 0.55 也判 fail
    weak_rows = [
        {"datetime": t, "open": 10.0, "close": 10.5 if i == 50 else (9.5 if i > 50 else 10.05), "high": 10.6,
         "volume": 500.0 if 48 <= i <= 52 else 50.0, "amount": 1000.0 if i <= 50 else 10.0}
        for i, t in enumerate(times)
    ]
    weak = minute_checks(pl.DataFrame(weak_rows), day, "breakout", 10.1)
    assert weak["status"] == "fail" and weak["vwap_hold_ratio"] < 0.60

    # 4) 无突破 -> fail 且 vwap_hold_ratio=None
    no_hit = minute_checks(pl.DataFrame(rows), day, "breakout", 99.0)
    assert no_hit["status"] == "fail" and no_hit["vwap_hold_ratio"] is None and no_hit["volume_ratio_5m"] == 0.0


def test_assign_pools_multi_wave_tolerant_dragon_headroom_exemption():
    day = "2026-11-03"
    times = [datetime.fromisoformat(f"{day}T{hour}") + timedelta(minutes=i)
             for hour in ("09:31", "13:01") for i in range(120)]
    min_df = pl.DataFrame([
        {"symbol": "600001.SH", "datetime": t, "open": 10.0, "close": 10.2 if i >= 50 else 10.0, "high": 10.3,
         "volume": 500.0 if 48 <= i <= 52 else 50.0, "amount": 500.0}
        for i, t in enumerate(times)
    ])
    v_a1 = dict(
        close=10.2, raw_close=10.2, raw_open=9.9, raw_high=10.25, raw_low=9.8, low=9.8, low_5d=9.7, ma10=10.0,
        signal_limit_up=False, breakout_20d_close=True, prior_highest_close=10.1,
        amount_ratio_20d=2.0, close_position=0.9, upper_shadow=0.005, bull_bear_line=9.0, previous_high=9.9,
    )
    tight_abn = {"status": "none", "next_day_headroom": {"status": "known", "d1_limit_triggers_severe": True}}

    def make_row(niche="dragon", v=None, abn=None, dip=None):
        return {"symbol": "600001.SH", "observation": {
            "board": "main", "niche": {"id": niche}, "values": dict(v or v_a1),
            "abnormal_move": abn if abn is not None else tight_abn, **({"dip": dip} if dip else {}),
        }}

    # 1) multi_wave_tolerant + 总龙 + headroom_tight：active_rotation 放行 A 池但原始 A1 封顶 A2
    rec = make_row()
    assign_pools([rec], route({"phase": "rally"}), lambda *_: min_df, day, abnormal_ecology={"regime": "multi_wave_tolerant"})
    assert rec["observation"]["pool"]["id"] == "A"
    assert rec["observation"]["attack"]["grade"] == "A2"

    # 2) conservative (a_min_grade == A1)：因封顶 A2 被拒走 fallback，reason_code 记 abnormal_headroom_tight
    rec_cons = make_row()
    assign_pools([rec_cons], route({"phase": "unknown", "state": "strong"}), lambda *_: min_df, day, abnormal_ecology={"regime": "multi_wave_tolerant"})
    assert rec_cons["observation"]["pool"]["id"] == "C"
    assert rec_cons["observation"]["pool"]["reason_code"] == "abnormal_headroom_tight"

    # 3) 攻击本身未达标（grade is None）走 fallback 也记 abnormal_headroom_tight
    rec_fail = make_row(v={**v_a1, "amount_ratio_20d": 0.5})
    assign_pools([rec_fail], route({"phase": "rally"}), lambda *_: min_df, day, abnormal_ecology={"regime": "multi_wave_tolerant"})
    assert rec_fail["observation"]["pool"]["id"] == "C"
    assert rec_fail["observation"]["pool"]["reason_code"] == "abnormal_headroom_tight"

    # 4) severe_triggered / key_monitoring 仍硬拦截 abnormal_restricted
    rec_res = make_row(abn={"status": "severe_triggered", "next_day_headroom": {"status": "known", "d1_limit_triggers_severe": True}})
    assign_pools([rec_res], route({"phase": "rally"}), lambda *_: min_df, day, abnormal_ecology={"regime": "multi_wave_tolerant"})
    assert rec_res["observation"]["pool"]["id"] == "C" and rec_res["observation"]["pool"]["reason_code"] == "abnormal_restricted"

    # 5) 非总龙（relay）或非 multi_wave_tolerant 体制（strict / None）均不豁免
    rec_relay = make_row(niche="relay")
    assign_pools([rec_relay], route({"phase": "rally"}), lambda *_: min_df, day, abnormal_ecology={"regime": "multi_wave_tolerant"})
    assert rec_relay["observation"]["pool"]["id"] == "C" and rec_relay["observation"]["pool"]["reason_code"] == "abnormal_headroom_tight"

    rec_strict = make_row()
    assign_pools([rec_strict], route({"phase": "rally"}), lambda *_: min_df, day, abnormal_ecology={"regime": "strict"})
    assert rec_strict["observation"]["pool"]["id"] == "C" and rec_strict["observation"]["pool"]["reason_code"] == "abnormal_headroom_tight"


def test_chinext_big_yang_threshold_and_excess_20d_tie_break():
    from app.services.evening_report_niche import competition_facts

    cal = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(80)]
    # 300001 与 300002 在 D 日完全相同的 return_20d (+40%) 且均满足创业板流动性 (>=4.5亿)，
    # 但 300002 在 D-5 有一根 +11.5% 未涨停大阳(>=11%) 计入 big_yang_top3 (+9分)，
    # 300001 在 D-5 仅 +10.5% (<11%) 不计入 -> 并列 excess_20d 由 SORT["dragon"] 决出 300002 唯一胜出。
    symbols = [f"30000{i}.SZ" for i in range(6)]
    bars = []
    for i, day in enumerate(cal):
        for j, sym in enumerate(symbols):
            lu, h = False, 0
            if j in (1, 2):
                if i == 70:
                    close, open_p, lu, h = 12.0, 10.5, True, 1
                elif i == 72:
                    close, open_p, lu, h = 14.4, 12.2, True, 1
                elif i == 74:
                    close = 14.4 * (1.105 if j == 1 else 1.115)
                    open_p = 14.5
                elif i >= 75:
                    close, open_p = 14.0, 13.8
                else:
                    close = 14.4 if i > 72 else (12.0 if i > 70 else 10.0)
                    open_p = close * 0.99
                amt = 6e8
            else:
                close = 10.0
                lu = i == 79 and j in (3, 4)
                h = 1 if lu else 0
                open_p, amt = 9.9, 5e8 if j == 3 else 2e8
            bars.append(dict(
                symbol=sym, date=day, close=close, open=open_p, high=max(close, open_p), low=min(close, open_p) - 0.1,
                raw_close=close, raw_open=open_p, raw_high=max(close, open_p), raw_low=min(close, open_p) - 0.1,
                formal=True, ma5=close, ma10=close, ma20=close - 0.05, bull_bear_line=close - 0.1,
                volume=1e6, amount=amt, signal_limit_up=lu, consecutive_limit_ups=h,
            ))
    meta = pl.DataFrame({
        "symbol": symbols, "board": ["chinext"] * 6, "name": symbols,
        "in_scope": [True] * 6, "trading_normal": [True] * 6,
        "qualification_pause": [False] * 6, "regime": ["20%"] * 6,
    })
    members = pl.DataFrame(
        [(s, "G", "创业板概念", "concept") for s in symbols],
        schema=["symbol", "sector_id", "sector_name", "source"], orient="row",
    )
    b = rank_branches(EveningInputs(cal[-1], cal, pl.DataFrame(bars), meta, members), cal, {})
    facts = competition_facts(b, cal)
    assert facts["G", "300001.SZ"]["effective_identity_score"] == pytest.approx(36.0)
    assert facts["G", "300002.SZ"]["effective_identity_score"] == pytest.approx(45.0)
    assert facts["G", "300002.SZ"]["is_top_excess_20d"] is True
    assert facts["G", "300001.SZ"]["is_top_excess_20d"] is False

    # 绝对涨幅 50% 但分支涨幅 30%（超额 20% < 25%）不通过 trend
    obs = {"board": "main", "values": {
        "consecutive_limit_ups": 0, "return_20d": 0.50, "effective_identity_score": 60.0,
        "high_proximity": 0.95, "distance_bull_bear": 0.05, "signal_limit_up": False,
        "touched_limit_up": False, "breakout_20d_close": False,
    }}
    crit, _ = criteria_for(obs, {"is_persistent": True}, {
        "branch_height": 3, "branch_return_20d": 0.30, "excess_20d": 0.20,
        "is_top_excess_20d": True, "previous_dragon": False,
    }, "active_rotation")
    assert crit["dragon"] is False
