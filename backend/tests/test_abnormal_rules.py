from copy import deepcopy
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.indicators.abnormal_rules import (
    LOOKBACK,
    DailyState,
    advance,
    benchmark_key,
    project_next_day_headroom,
    replay,
)
from app.market_time import CN_TZ
from app.services import abnormal_moves
from app.services.evening_report_rules import SELECTION_POLICY_VERSION
from app.services.evening_report_store import EveningReportStore, atomic_json, read_json

SH = "600000.SH"
INDEX = "000002.SH"


def trading_days(count):
    days = []
    day = date(2026, 8, 3)
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    return days


DAYS = trading_days(32)


def test_shortest_window_and_intraday_pullback_do_not_reset_anchors():
    state = DailyState(INDEX, prev_stock=100, prev_index=100)
    for d, c in zip(DAYS[:2], [97, 106.7], strict=True):
        advance(state, d, c, 100, 1.0)
    before = deepcopy(state)
    projected = advance(state, DAYS[2], 117.37, 100, 1.0, estimate=True)
    assert projected["status"] == "intraday_triggered"
    assert projected["recent_events"] == [] and state == before
    assert advance(state, DAYS[2], 108, 100, 1.0)["status"] != "ordinary_triggered"
    hit = advance(state, DAYS[3], 117.37, 100, 1.0)
    assert hit["status"] == "ordinary_triggered" and hit["windows"]["3d"]["span"] == 3
    assert advance(state, DAYS[4], 117.37, 100, 1.0)["windows"]["3d"]["span"] == 1

    state = DailyState(INDEX, prev_stock=100, prev_index=100)
    for d, c in zip(DAYS[:3], [97, 106.7, 117.37], strict=True):
        hit = advance(state, d, c, 100, 1.0)
    assert hit["windows"]["3d"]["span"] == 2


@pytest.mark.parametrize(
    ("close", "up", "reasons"), [(100, 0, ["turnover"]), (121, 1, ["price_deviation", "turnover"])]
)
def test_turnover_and_price_merge_and_only_price_counts(close, up, reasons):
    state = DailyState(INDEX, prev_stock=100, prev_index=100)
    for d in DAYS[:5]:
        advance(state, d, 100, 100, 0.5)
    advance(state, DAYS[5], None, 105, 0, halted=True)
    hit = advance(state, DAYS[6], close, 105, 20)
    assert hit["status"] == "ordinary_triggered"
    assert hit["windows"]["turnover_3d"]["ratio"] == 40
    assert hit["recent_events"][0]["reasons"] == reasons
    assert hit["windows"]["same_dir_10d"]["up"] == up
    assert state.ordinary_age == 0
    assert hit["windows"]["3d"]["value"] == pytest.approx(close / 100 - 1)


def test_new_listing_excludes_first_five_sessions_from_turnover_baseline():
    bars = {d: (100.0, 0.01 if i < 5 else 20.0 if i >= 9 else 0.5) for i, d in enumerate(DAYS)}
    index = dict.fromkeys(DAYS, 100.0)
    for i in range(5, 10):
        _, result = replay(SH, DAYS[: i + 1], bars, index, set(), DAYS[0])
        assert result["turnover_status"] == "not_applicable"
    bars[DAYS[9]] = (100.0, 0.5)
    _, hit = replay(SH, DAYS[:11], bars, index, set(), DAYS[0])
    assert hit["status"] == "ordinary_triggered" and hit["windows"]["turnover_3d"]["span"] == 1
    assert hit["history_complete"] is True


@pytest.mark.parametrize(
    ("symbol", "code", "count", "gain"), [(SH, INDEX, 4, 0.1), ("300001.SZ", "399102.SZ", 3, 0.15)]
)
def test_severe_same_direction_resets_and_ten_following_sessions(symbol, code, count, gain):
    state = DailyState(code, prev_stock=100, prev_index=100)
    price = 100.0
    # Offset the trend after each ordinary event; keep 10-day positive deviation below +100%.
    i = 0
    for n in range(count):
        for _ in range(2):
            price *= 1 + gain
            hit = advance(state, DAYS[i], price, 100, 1.0)
            i += 1
        if n < count - 1:
            price *= 0.93
            advance(state, DAYS[i], price, 100, 1.0)
            i += 1
    assert hit["status"] == "severe_triggered"
    assert hit["windows"]["same_dir_10d"]["up"] == count
    if symbol.startswith("30"):
        assert "turnover_3d" not in hit["windows"]
    for j in range(11):
        result = advance(state, DAYS[i + j], price, 100, 1.0)
        assert result["windows"]["same_dir_10d"]["up"] == 0
        if j < 10:
            assert result["key_monitoring"] == dict(
                active=True,
                triggered_on=DAYS[i - 1],
                monitoring_start=DAYS[i],
                day_count=j + 1,
                total_days=10,
            )
        else:
            assert result["key_monitoring"] is None


def test_halt_breaks_both_price_windows_and_negative_severe_threshold():
    state = DailyState(INDEX, prev_stock=100, prev_index=100)
    advance(state, DAYS[0], 110, 100, 0.5)
    advance(state, DAYS[1], None, 130, 0, halted=True)
    result = advance(state, DAYS[2], 121, 130, 0.5)
    assert result["windows"]["3d"]["value"] == pytest.approx(0.1)
    hit = advance(state, DAYS[3], 55.0, 130, 0.5)
    assert hit["windows"]["10d"]["threshold"] == 0.5 and hit["status"] == "severe_triggered"


def partition(root, table, day, rows):
    path = root / table / f"date={day}" / "part.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).with_columns(pl.lit(date.fromisoformat(day)).alias("date")).write_parquet(
        path
    )


@pytest.mark.parametrize("missing", ["benchmark", "stock", "turnover"])
def test_historical_view_replays_repaired_inputs_as_of_report_day(tmp_path, missing):
    days = DAYS[:9]
    for i, d in enumerate(days):
        stock = [
            {
                "symbol": SH,
                "close": (121.0 if i >= 6 else 110.0 if i == 5 else 100.0),
                "turnover_rate": 0.5,
            }
        ]
        if missing == "stock" and i == 5:
            stock[0]["symbol"] = "600001.SH"
        if missing == "turnover" and i == 3:
            stock[0]["turnover_rate"] = None
        partition(tmp_path, "kline_daily_enriched", d, stock)
        partition(
            tmp_path,
            "kline_index_daily",
            d,
            [{"symbol": "000001.SH" if missing == "benchmark" and i == 5 else INDEX, "close": 100.0}],
        )
    store = EveningReportStore(tmp_path)
    d = days[6]
    version = "ab" * 16
    entry = dict(version=version, generated_at=d, selection_policy_version=SELECTION_POLICY_VERSION)
    path = store._base(entry).with_suffix(".json.gz")
    atomic_json(store._path(d), {"versions": [entry]})
    atomic_json(
        path,
        {
            "date": d,
            "selected": [SH],
            "records": [
                {
                    "symbol": SH,
                    "selected": True,
                    "name": "浦发银行",
                    "observation": {
                        "dip": {"rule_version": "dip-rule-v5", "status": "none"},
                        "abnormal_move": {"status": "approximate", "as_of": d},
                    },
                }
            ],
        },
    )
    original = path.read_bytes()

    def obs():
        return store.get(d, view=True)["records"][0]["observation"]

    assert "abnormal_move" not in obs()
    atomic_json(tmp_path / "calendar/trading_days.json", {"days": days})
    move = obs()["abnormal_move"]
    expected = {"stock": "data_gap", "benchmark": "pending_benchmark", "turnover": "ordinary_triggered"}
    assert move["status"] == expected[missing]
    if missing == "turnover":
        assert move["turnover_status"] == "data_gap"
    # 按真实定稿保存当前规则的结果，重读时不能依靠版本失效碰巧触发补算。
    archived = read_json(path)
    archived["records"][0]["observation"]["abnormal_move"] = move
    atomic_json(path, archived)
    original = path.read_bytes()
    if missing == "benchmark":
        partition(tmp_path, "kline_index_daily", days[5], [{"symbol": INDEX, "close": 100.0}])
    else:
        n = 5 if missing == "stock" else 3
        partition(tmp_path, "kline_daily_enriched", days[n], [{
            "symbol": SH, "close": 110.0 if n == 5 else 100.0, "turnover_rate": 0.5,
        }])
    move = obs()["abnormal_move"]
    assert move["status"] == "ordinary_triggered" and move["as_of"] == d
    assert move["turnover_status"] == "available"
    assert [(e["date"], e["spans"]) for e in move["recent_events"]] == [(d, {"price_deviation": 2})]
    assert obs()["dip"]["rule_version"] == "dip-rule-v5" and path.read_bytes() == original


def test_replay_remembers_benchmark_gap_after_resumption_resets_price_windows():
    days = trading_days(LOOKBACK + 1)
    hit_day, halted_day = days[-4:-2]
    bars = {d: (121. if d >= hit_day else 110. if d == days[-5] else 100., 1.)
            for d in days if d != halted_day}
    indices = dict.fromkeys(days, 100.)
    del indices[hit_day]
    _, partial = replay(SH, days, bars, indices, {halted_day})
    assert partial["status"] == "normal" and partial["price_gap"] is None
    assert partial["history_complete"] is False and partial["recent_events"] == []

    indices[hit_day] = 100.
    _, complete = replay(SH, days, bars, indices, {halted_day})
    assert complete["history_complete"] is True and complete["status"] == "normal"
    assert [(e["date"], e["reasons"]) for e in complete["recent_events"]] == [(hit_day, ["price_deviation"])]


def test_report_recovers_recent_event_after_its_turnover_window_has_moved_on(tmp_path):
    days = trading_days(LOOKBACK + 1)
    day, hit_day = days[-1], days[-10]
    calendar_path = tmp_path / "calendar/trading_days.json"
    atomic_json(calendar_path, {"days": days})
    for d in days:
        partition(tmp_path, "kline_index_daily", d, [{"symbol": INDEX, "close": 100.}])
        partition(tmp_path, "kline_daily_enriched", d, [
            {"symbol": SH, "close": 100., "turnover_rate": None if d == hit_day else 0.5}
        ])
    rows = [{"symbol": SH, "observation": {"dip": {"status": "none"}}}]
    abnormal_moves.refresh_report_moves(tmp_path, day, rows)
    original = rows[0]["observation"]["abnormal_move"]
    assert (original["status"], original["turnover_status"], original["recent_events"]) == ("normal", "available", [])
    assert original["history_complete"] is False
    partition(tmp_path, "kline_daily_enriched", hit_day, [{"symbol": SH, "close": 100., "turnover_rate": 20.}])
    abnormal_moves.refresh_report_moves(tmp_path, day, rows)
    move = rows[0]["observation"]["abnormal_move"]
    assert move["status"] == "normal" and move["history_complete"]
    assert [(e["date"], e["reasons"]) for e in move["recent_events"]] == [(hit_day, ["turnover"])]

    # 早期定稿缺完整性标记。本地只留较短日历时，各日行情虽有效仍不能覆盖原触发记录。
    del move["history_complete"]
    rows[0]["selected"] = True
    store = EveningReportStore(tmp_path)
    entry = dict(version="ab" * 16, generated_at=day, selection_policy_version=SELECTION_POLICY_VERSION)
    path = store._base(entry).with_suffix(".json.gz")
    atomic_json(store._path(day), {"versions": [entry]})
    atomic_json(path, {"date": day, "records": rows, "selected": [SH]})
    published = path.read_bytes()
    partition(tmp_path, "kline_daily_enriched", hit_day, [{"symbol": SH, "close": 100., "turnover_rate": None}])
    assert store.get(day, view=True)["records"][0]["observation"]["abnormal_move"] == move
    atomic_json(calendar_path, {"days": days[-5:]})
    assert store.get(day, view=True)["records"][0]["observation"]["abnormal_move"] == move
    assert path.read_bytes() == published


def test_overview_uses_current_quotes_and_does_not_project_friday_on_weekend(tmp_path, monkeypatch):
    days = DAYS[:6]
    atomic_json(tmp_path / "calendar/trading_days.json", {"days": days})
    for i, d in enumerate(days):
        partition(
            tmp_path,
            "kline_daily_enriched",
            d,
            [{"symbol": SH, "close": 110.0 if i >= 4 else 100.0, "turnover_rate": 1.0}],
        )
        partition(tmp_path, "kline_index_daily", d, [{"symbol": INDEX, "close": 100.0}])
    day = date.fromisoformat(days[-1])
    ts = int(datetime.combine(day, datetime.min.time(), CN_TZ).timestamp() * 1000)
    df = pl.DataFrame(
        {
            "symbol": [SH, "688001.SH", "920001.BJ", "000002.SZ"],
            "name": ["浦发", "科创", "北交", "*ST测试"],
            "quote_ts": [ts] * 4,
            "change_pct": [0.10] * 4,
            "turnover_rate": [1.0] * 4,
        }
    )
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path), get_enriched_latest=lambda: (df, day)
    )
    quotes = SimpleNamespace(
        get_index_quotes=lambda: pl.DataFrame(
            {"symbol": [INDEX], "change_pct": [0.0], "timestamp": [ts]}
        )
    )
    monkeypatch.setattr(abnormal_moves, "cn_today", lambda: day)
    result = abnormal_moves.build_overview(repo, quotes)
    assert [(r["symbol"], r["status"]) for r in result["rows"]] == [(SH, "intraday_triggered")]
    assert result["rows"][0]["windows"]["3d"]["value"] == pytest.approx(0.21)
    quotes.get_index_quotes = lambda: pl.DataFrame(
        {"symbol": [INDEX], "timestamp": [ts - 86400000], "change_pct": [0.0]}
    )
    assert abnormal_moves.build_overview(repo, quotes)["counts"]["pending_benchmark"] == 1
    # A formal Friday print stays formal on Saturday.
    df = df.with_columns(pl.lit(None).alias("quote_ts"))
    monkeypatch.setattr(abnormal_moves, "cn_today", lambda: day + timedelta(days=5))
    row = abnormal_moves.build_overview(repo, quotes, min_closeness=0)["rows"][0]
    assert not row["is_intraday_estimate"] and row["windows"]["3d"]["value"] == pytest.approx(0.1)
    assert benchmark_key("000002.SZ", "*ST测试") is None


@pytest.mark.parametrize(("stock", "index", "status"), [
    (None, 100, "data_gap"), (100, None, "pending_benchmark"),
])
def test_price_windows_recover_independently_after_one_missing_close(stock, index, status):
    state = DailyState(INDEX, prev_stock=100, prev_index=100)
    assert advance(state, DAYS[0], stock, index, 1)["status"] == status
    # 第一天只补回期初收盘，次日起收益才完整。
    assert advance(state, DAYS[1], 100, 100, 1)["price_gap"] == status
    for span, day in enumerate(DAYS[2:], 1):
        close = 100 if span < 3 else 121
        row = advance(state, day, close, 100, 1)
        assert ("3d" in row["windows"]) == (span >= 3)
        assert ("10d" in row["windows"]) == (span >= 10)
        assert ("same_dir_10d" in row["windows"]) == (span >= 10)
        assert ("30d" in row["windows"]) == (span >= 30)
        if span == 3:
            assert row["status"] == "ordinary_triggered"
            assert row["recent_events"][-1]["reasons"] == ["price_deviation"]
        if span == 10:
            assert row["windows"]["same_dir_10d"]["up"] == 1
    assert row["status"] == "normal" and row["price_gap"] is None


def test_turnover_trigger_and_reset_when_benchmark_unavailable():
    state = DailyState(INDEX, prev_stock=100, prev_index=100)
    for day in DAYS[:5]:
        advance(state, day, 100, None, 0.5)
    before = deepcopy(state)
    estimate = advance(state, DAYS[5], 100, None, 20, estimate=True)
    assert estimate["status"] == "intraday_triggered" and state == before
    formal = advance(state, DAYS[5], 100, None, 20)
    assert formal["status"] == "ordinary_triggered" and state.ordinary_age == 0
    event, = formal["recent_events"]
    assert event["reasons"] == ["turnover"] and event["direction"] is None
    assert set(formal["windows"]) == {"turnover_3d"}
    for day in DAYS[6:17]:
        row = advance(state, day, 100, 100, 1)
    assert row["windows"]["same_dir_10d"]["up"] == row["windows"]["same_dir_10d"]["down"] == 0


def test_project_next_day_headroom_10d_30d_and_chain_upgrade():
    # 1) 10日累计接近 +100%：主板次日涨停即触发严重异动，且不修改 state
    state = DailyState(INDEX, prev_stock=10.0, prev_index=100.0)
    for d, c in zip(DAYS[:5], [11.0, 12.1, 13.31, 16.0, 19.2], strict=True):
        advance(state, d, c, 100.0, 1.0)
    before = deepcopy(state)
    headroom = project_next_day_headroom(state, DAYS[5], qfq_close=19.2, raw_close=19.2, symbol=SH)
    assert state == before
    assert headroom["status"] == "known"
    assert headroom["d1_limit_triggers_severe"] is True
    assert headroom["binding_window"] == "10d"
    assert headroom["severe_headroom_pct"] == pytest.approx(20.0 / 19.2 - 1.0)

    # 2) 30日累计接近 +200%（日均温和上涨，3日<20%、10日<100% 不触一般异动与10日严重异动）：精确绑定 30d 窗口
    state30 = DailyState(INDEX, prev_stock=10.0, prev_index=100.0)
    price30 = 10.0
    factor = (29.0 / 10.0) ** (1 / 25)
    for i in range(25):
        price30 *= factor
        advance(state30, DAYS[i], price30, 100.0, 1.0)
    h30 = project_next_day_headroom(state30, DAYS[25], qfq_close=price30, raw_close=price30, symbol=SH)
    assert h30["status"] == "known"
    assert h30["binding_window"] == "30d"
    assert h30["d1_limit_triggers_severe"] is True
    assert h30["severe_headroom_pct"] == pytest.approx(30.0 / price30 - 1.0)

    # 3) 创业板已累计 2 次向上一般异动，次日再触 30% 一般异动将连环升级 same_dir_10d 严重异动
    gem_state = DailyState("399102.SZ", prev_stock=10.0, prev_index=100.0)
    price = 10.0
    idx = 0
    for _ in range(2):
        for _ in range(2):
            price *= 1.15
            advance(gem_state, DAYS[idx], price, 100.0, 1.0)
            idx += 1
        price *= 0.90
        advance(gem_state, DAYS[idx], price, 100.0, 1.0)
        idx += 1
    # 再走 1 天 +15%，此时 2 日内距前低已有 +15%，次日再涨 13.04% 即触 +30% 连环升级
    base_before = price
    price *= 1.15
    advance(gem_state, DAYS[idx], price, 100.0, 1.0)
    h_chain = project_next_day_headroom(
        gem_state, DAYS[idx + 1], qfq_close=price, raw_close=price, symbol="300001.SZ"
    )
    assert h_chain["status"] == "known"
    assert h_chain["binding_window"] == "same_dir_10d"
    assert h_chain["d1_limit_triggers_severe"] is True
    assert h_chain["severe_headroom_pct"] == pytest.approx((base_before * 1.30) / price - 1.0)


def test_project_next_day_headroom_unknown_on_price_gap_and_scales_ex_dividend():
    # 存在未恢复的 30d 缺口时按三态返回 unknown
    state = DailyState(INDEX, prev_stock=10.0, prev_index=100.0)
    advance(state, DAYS[0], None, 100.0, 1.0)
    advance(state, DAYS[1], 10.0, 100.0, 1.0)
    advance(state, DAYS[2], 11.0, 100.0, 1.0)
    unknown = project_next_day_headroom(state, DAYS[3], qfq_close=11.0, raw_close=11.0, symbol=SH)
    assert unknown["status"] == "unknown" and unknown["d1_limit_triggers_severe"] is None

    # 复权基准与原始价成比例时正确换算涨停价
    clean = DailyState(INDEX, prev_stock=5.0, prev_index=100.0)
    advance(clean, DAYS[0], 9.6, 100.0, 1.0)
    scaled = project_next_day_headroom(clean, DAYS[1], qfq_close=9.6, raw_close=19.2, symbol=SH)
    assert scaled["status"] == "known"
    assert scaled["est_limit_up_price"] == pytest.approx(21.12)
    assert scaled["d1_limit_triggers_severe"] is True
    assert scaled["severe_headroom_pct"] == pytest.approx(10.0 / 9.6 - 1.0)


def test_assign_pools_blocks_tight_headroom_from_a_but_allows_b_dip():
    from app.services.evening_report_tracks import assign_pools

    route = {"tier": "active_rotation", "no_open": False, "a_min_grade": "A2",
             "pools": {"A": ["dragon", "relay"], "B": ["dragon", "relay"], "C": True}}
    base_values = {
        "close": 19.2, "raw_close": 19.2, "raw_high": 19.2, "raw_low": 17.5, "low": 17.5,
        "bull_bear_line": 18.0, "ma10": 18.2, "ma20": 17.0, "low_5d": 17.5,
        "amount_ratio_20d": 2.0, "close_position": 0.9, "upper_shadow": 0.0,
        "signal_limit_up": True, "consecutive_limit_ups": 3, "limit_up_price": 19.2,
    }
    tight = {"status": "known", "d1_limit_triggers_severe": True, "severe_headroom_pct": 0.04}
    a_blocked = {
        "symbol": "600001.SH", "selected": True,
        "observation": {
            "board": "main", "values": base_values, "niche": {"id": "dragon"},
            "dip": {"status": "none"}, "wave": {},
            "abnormal_move": {"status": "edge", "next_day_headroom": tight},
        },
    }
    b_allowed = {
        "symbol": "600002.SH", "selected": True,
        "observation": {
            "board": "main", "values": {**base_values, "signal_limit_up": False, "consecutive_limit_ups": 0},
            "niche": {"id": "dragon"}, "dip": {"status": "full"}, "wave": {},
            "abnormal_move": {"status": "edge", "next_day_headroom": tight},
        },
    }
    assign_pools([a_blocked, b_allowed], route, None, DAYS[5])
    assert a_blocked["observation"]["pool"]["id"] == "C"
    assert a_blocked["observation"]["pool"]["reason_code"] == "abnormal_headroom_tight"
    assert b_allowed["observation"]["pool"]["id"] == "B"
    assert b_allowed["observation"]["pool"]["reason_code"] == "dip_full"


def test_project_headroom_dual_level_and_intraday_remaining():
    from app.indicators.abnormal_rules import project_headroom

    # 2 连涨后: 基准 10 -> 10.6 -> 11.25 (2日累计 +12.5%)
    # 次日(第3日)一般异动 3d (+20%) 红线 = 12.0, 涨幅上限 = 12.0/11.25 - 1 = 6.6667%
    state = DailyState(INDEX, prev_stock=10.0, prev_index=100.0)
    advance(state, DAYS[0], 10.6, 100.0, 1.0)
    advance(state, DAYS[1], 11.25, 100.0, 1.0)
    before = deepcopy(state)

    # 盘后视角: 基准平盘
    post = project_headroom(state, DAYS[2], qfq_base=11.25, raw_base=22.5, symbol=SH, mode="next_day")
    assert state == before
    assert post["status"] == "known"
    assert post["mode"] == "next_day"
    assert post["ordinary_cap_pct"] == pytest.approx(12.0 / 11.25 - 1.0)
    assert post["ordinary_trigger_price"] == pytest.approx(24.0)
    assert post["limit_triggers_ordinary"] is True
    assert post["limit_triggers_severe"] is False
    assert post["severe_cap_pct"] == pytest.approx(20.0 / 11.25 - 1.0)
    assert post["severe_trigger_price"] == pytest.approx(40.0)

    # 盘中视角: 基准涨 +1% (101.0), 现价 11.8 (qfq)
    live = project_headroom(
        state, DAYS[2], qfq_base=11.25, raw_base=22.5, symbol=SH,
        est_index=101.0, current_qfq=11.8, mode="today",
    )
    assert live["mode"] == "today"
    # 3d 触线 qfq = 10.0 * (101/100 + 0.20) = 12.1
    assert live["ordinary_cap_pct"] == pytest.approx(12.1 / 11.25 - 1.0)
    assert live["ordinary_trigger_price"] == pytest.approx(24.2)
    assert live["remaining_ordinary_from_last_pct"] == pytest.approx(12.1 / 11.8 - 1.0)
    # 10d 触线 qfq = 10.0 * (101/100 + 1.0) = 20.1
    assert live["remaining_severe_from_last_pct"] == pytest.approx(20.1 / 11.8 - 1.0)


def test_classify_abnormal_badges_all_five_behaviors():
    from app.indicators.abnormal_rules import classify_abnormal_badges, project_headroom

    # 1) 绕一般异动: 3d 压线收 +6.28% < +6.67% (closeness ≈ 0.98)
    s_ord = DailyState(INDEX, prev_stock=10.0, prev_index=100.0)
    advance(s_ord, DAYS[0], 10.6, 100.0, 1.0)
    advance(s_ord, DAYS[1], 11.25, 100.0, 1.0)
    today_hr = project_headroom(s_ord, DAYS[2], 11.25, 11.25, symbol=SH, est_index=100.0, mode="today")
    res_ord = advance(s_ord, DAYS[2], 11.95, 100.0, 1.0)
    badges = classify_abnormal_badges(res_ord, today_headroom=today_hr, is_limit_up=False, close_pct=11.95 / 11.25 - 1)
    assert [b["code"] for b in badges] == ["dodge_ordinary"]

    # 2) 绕严异 + 明日触线预警: 10d 压在 99.5% 线下方
    s_sev = DailyState(INDEX, prev_stock=10.0, prev_index=100.0)
    for d, c in zip(DAYS[:4], [11.0, 12.1, 15.0, 19.0], strict=True):
        advance(s_sev, d, c, 100.0, 1.0)
    hr_today = project_headroom(s_sev, DAYS[4], 19.0, 19.0, symbol=SH, est_index=100.0, mode="today")
    res_dodge = advance(s_sev, DAYS[4], 19.95, 100.0, 1.0)
    hr_next = project_headroom(s_sev, DAYS[5], 19.95, 19.95, symbol=SH, mode="next_day")
    badges_dodge = classify_abnormal_badges(
        res_dodge, today_headroom=hr_today, next_day_headroom=hr_next,
        is_limit_up=False, close_pct=19.95 / 19.0 - 1, high_pct=20.2 / 19.0 - 1,
    )
    assert [b["code"] for b in badges_dodge] == ["dodge_severe", "next_day_warning"]

    # 3) 踩线触发 (非涨停却越过严异线) vs 无惧异动破局 (封板触发严异)
    s_base = DailyState(INDEX, prev_stock=10.0, prev_index=100.0)
    for d, c in zip(DAYS[:4], [11.0, 12.1, 15.0, 19.0], strict=True):
        advance(s_base, d, c, 100.0, 1.0)
    hr_t = project_headroom(s_base, DAYS[4], 19.0, 19.0, symbol=SH, est_index=100.0, mode="today")
    res_hit = advance(deepcopy(s_base), DAYS[4], 20.05, 100.0, 1.0)
    assert [b["code"] for b in classify_abnormal_badges(res_hit, today_headroom=hr_t, is_limit_up=False)] == ["tripped_severe"]
    assert [b["code"] for b in classify_abnormal_badges(res_hit, today_headroom=hr_t, is_limit_up=True)] == ["breakthrough"]


def test_negative_severe_and_monitoring_excluded_from_bullish_badges_and_headroom():
    from app.indicators.abnormal_rules import (
        classify_abnormal_badges,
        is_positive_key_monitoring,
        positive_severe_reasons,
        project_headroom,
    )

    # 1) 主板 7 连 -10% 跌停触 -50% 负向严重异动 + 第 8 日反弹涨停（处于负向重点监控期）
    s_main = DailyState(INDEX, prev_stock=10.0, prev_index=100.0)
    price = 10.0
    for i in range(7):
        prev_p = price
        price = round(price * 0.9, 4)
        hr_i = project_headroom(s_main, DAYS[i], prev_p, prev_p, symbol=SH, est_index=100.0, mode="today")
        res_i = advance(s_main, DAYS[i], price, 100.0, 1.0)
    assert res_i["status"] == "severe_triggered"
    assert res_i["recent_events"][-1]["direction"] == "down"
    assert positive_severe_reasons(res_i) == []
    assert classify_abnormal_badges(res_i, today_headroom=hr_i, is_limit_up=False) == []

    # 连续第 8 日若再跌后次日涨停仍低于 -50%，project_headroom 不得把负向 10d 误判为涨停触严异
    s_deep = deepcopy(s_main)
    deep_p = round(price * 0.9, 4)
    advance(s_deep, DAYS[7], deep_p, 100.0, 1.0)
    hr_deep = project_headroom(s_deep, DAYS[8], deep_p, deep_p, symbol=SH, mode="next_day")
    assert hr_deep["status"] == "known"
    assert hr_deep["d1_limit_triggers_severe"] is False

    # 第 8 日反弹涨停：处于负向重点监控期，不得贴 breakthrough 也不算正向监控
    hr_reb = project_headroom(s_main, DAYS[7], price, price, symbol=SH, est_index=100.0, mode="today")
    res_reb = advance(s_main, DAYS[7], round(price * 1.1, 4), 100.0, 1.0)
    assert res_reb["key_monitoring"]["active"] is True
    assert res_reb["key_monitoring_direction"] == "down"
    assert is_positive_key_monitoring(res_reb) is False
    assert classify_abnormal_badges(res_reb, today_headroom=hr_reb, is_limit_up=True) == []

    # 2) 创业板 4 连 -20% 跌停触负向 10d 严异 + 次日反弹 +20% 涨停
    s_gem = DailyState("399102.SZ", prev_stock=10.0, prev_index=100.0)
    gp = 10.0
    for i in range(4):
        prev_gp = gp
        gp = round(gp * 0.8, 4)
        hr_g = project_headroom(s_gem, DAYS[i], prev_gp, prev_gp, symbol="300001.SZ", est_index=100.0, mode="today")
        res_g = advance(s_gem, DAYS[i], gp, 100.0, 1.0)
    assert res_g["status"] == "severe_triggered"
    assert positive_severe_reasons(res_g) == []
    assert classify_abnormal_badges(res_g, today_headroom=hr_g, is_limit_up=False) == []
    res_g_reb = advance(s_gem, DAYS[4], round(gp * 1.2, 4), 100.0, 1.0)
    assert res_g_reb["key_monitoring"]["active"] is True
    assert is_positive_key_monitoring(res_g_reb) is False
    assert classify_abnormal_badges(res_g_reb, is_limit_up=True) == []

    # 3) 负向 same_dir_10d（创业板 3 次向下一般异动，10d 跌幅控制在 > -50%）
    s_sd = DailyState("399102.SZ", prev_stock=10.0, prev_index=100.0)
    sp = 10.0
    idx = 0
    for n in range(3):
        for _ in range(2):
            sp *= 0.82  # 2日累计 -32.76% <= -30%
            res_sd = advance(s_sd, DAYS[idx], sp, 100.0, 1.0)
            idx += 1
        if n < 2:
            sp *= 1.18  # 中途反弹，避免 10d 先触 -50%
            advance(s_sd, DAYS[idx], sp, 100.0, 1.0)
            idx += 1
    assert res_sd["status"] == "severe_triggered"
    assert res_sd["windows"]["same_dir_10d"]["down"] == 3
    assert positive_severe_reasons(res_sd) == []
    assert classify_abnormal_badges(res_sd, is_limit_up=False) == []

    # 4) 正向严重异动 + 正向重点监控期内涨停：仍正常贴 breakthrough
    s_bull = DailyState(INDEX, prev_stock=10.0, prev_index=100.0)
    for d, c in zip(DAYS[:5], [11.0, 12.1, 15.0, 19.0, 20.9], strict=True):
        res_b = advance(s_bull, d, c, 100.0, 1.0)
    assert positive_severe_reasons(res_b) == ["10d"]
    assert res_b["recent_events"][-1]["direction"] == "up"
    res_b_next = advance(s_bull, DAYS[5], 22.99, 100.0, 1.0)
    assert is_positive_key_monitoring(res_b_next) is True
    assert [b["code"] for b in classify_abnormal_badges(res_b_next, is_limit_up=True)] == ["breakthrough"]
