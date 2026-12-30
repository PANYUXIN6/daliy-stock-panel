import pytest

from app.services.evening_report_backtest import evaluate_sample, summarize

DAYS = [
    "2026-10-16",
    "2026-10-19",
    "2026-10-20",
    "2026-10-21",
    "2026-10-22",
    "2026-10-23",
    "2026-10-26",
]
SYM = "600001.SH"
RECORD = {
    "symbol": SYM,
    "observation": {
        "values": {
            "ma10": 98,
            "distance_ma10": 100 / 98 - 1,
            "bull_bear_line": 96,
            "distance_bull_bear": 100 / 96 - 1,
        },
        "wave": {"first_pullback_low": {"price": 96}},
    },
}


def market():
    # Split between archive and evaluation. All evaluation OHLC use the same adjusted basis.
    return {
        (SYM, d): {
            "open": 50.0,
            "close": c,
            "low": 48.0,
            "high": h,
            "raw_high": h,
            "raw_low": 48.0,
            "signal_limit_up": False,
        }
        for d, c, h in zip(
            DAYS,
            [50.0, 52.0, 50.0, 47.0, 53.0, 55.0, 57.0],
            [50.0, 59.0, 51.0, 52.5, 54.0, 56.0, 58.0],
            strict=True,
        )
    }


def evaluate(prices=None, basis="next_open", halts=(), support="ma10", as_of=DAYS[-1]):
    return evaluate_sample(
        RECORD,
        DAYS,
        market() if prices is None else prices,
        set(halts),
        basis=basis,
        support=support,
        gap_min=-0.04,
        gap_max=0.02,
        as_of=as_of,
    )


def test_t1_to_t5_sellable_dates_fee_and_peak_excluding_entry_day():
    sample = evaluate()
    assert sample["entry_date"] == DAYS[1]
    assert [w["date"] for w in sample["windows"]] == DAYS[2:]
    assert [w["hit"] for w in sample["windows"]] == [False, True, True, True, True]
    window = sample["windows"][0]
    assert window["net"] == pytest.approx(0.99875 / 1.00075 - 1)
    assert sample["windows"][1]["broken"] is True
    assert sample["windows"][-1]["net"] == pytest.approx(57 * 0.99875 / (50 * 1.00075) - 1)
    assert evaluate(basis="report_close")["entry_date"] == DAYS[0]
    assert evaluate(as_of=DAYS[3])["windows"][2]["status"] == "未到期"


def test_support_price_touch_denominator_and_gap_open():
    p = market()
    assert evaluate(p, "support_touch")["entry"] == pytest.approx(49.0)
    assert evaluate(p, "support_touch", support="either")["entry"] == pytest.approx(49.0)
    assert evaluate(p, "support_touch", support="bull_bear_line")["entry"] == pytest.approx(48.0)
    p[SYM, DAYS[1]].update(open=48.5)
    first = evaluate(p, "support_touch")
    assert first["entry"] == 48.5
    p[SYM, DAYS[1]].update(open=51.0, low=50.0)
    miss = evaluate(p, "support_touch")
    halted = evaluate(p, "support_touch", halts=[(SYM, DAYS[1])])
    group = summarize([dict(s, group="支撑") for s in (first, miss, halted)])[0]
    assert group["touch"] == 0.5 and group["touch_count"] == 2
    assert group["windows"][0]["evaluated"] == 1


def test_unbuyable_not_conflated_with_missing_and_open_filter():
    p = market()
    p[SYM, DAYS[1]].update(raw_high=55.0, raw_low=55.0, signal_limit_up=True)
    for basis in ("next_open", "support_touch"):
        sample = evaluate(p, basis)
        assert sample["access"] == "一字涨停" and sample["entry"] is None
    observation = evaluate(p, "report_close")
    assert observation["access"] == "一字涨停" and observation["entry"] == 50.0
    del p[SYM, DAYS[1]]
    assert evaluate(p)["access"] == "行情待核实"
    assert evaluate(p, halts=[(SYM, DAYS[1])])["access"] == "停牌"
    p = market()
    p[SYM, DAYS[1]]["open"] = 52.0
    assert evaluate(p)["status"] == "开盘过滤"
    del p[SYM, DAYS[2]]
    p[SYM, DAYS[3]]["high"] = 51.0
    w = evaluate(p, "report_close")["windows"]
    assert w[0]["net"] is None and w[1]["net"] is not None
    assert w[1]["hit"] is None and w[2]["hit"] is True


def test_api_isolates_pools_and_revalues_archived_support_on_split(
    private_owner, tmp_path, monkeypatch
):
    from datetime import date, datetime
    from types import SimpleNamespace

    import polars as pl
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.evening_report import router
    from app.services.evening_report_sandbox import sandbox_path
    from app.services.evening_report_store import EveningReportStore, atomic_json

    root = tmp_path
    row = {
        **RECORD,
        "name": "入选股",
        "regime": "10%",
        "selected": True,
        "observation": {
            **RECORD["observation"],
            "board": "main",
            "pool": {"id": "B"}, "niche": {"id": "dragon", "label": "总龙"}, "eligibility": {"inputs": {}}, "data_completeness": {"missing_fields": []},
            "decision": {
                "all_reason_codes": [],
                "steps": [],
                "comparison_eligible": True,
                "comparison_group": None,
                "rank_global_role": 1,
                "rank_within_niche": 1,
            },
        },
    }
    report = {
        "trade_date": DAYS[0],
        "market": {"phase": "repair"},
        "audit": {},
        "selected": [SYM],
        "records": [row],
    }
    store = EveningReportStore(root)
    monkeypatch.setattr(
        "app.services.evening_report_store.cn_now",
        lambda: datetime.fromisoformat(DAYS[0] + "T17:00:00+08:00"),
    )
    store.save(DAYS[0], report, {})
    atomic_json(
        sandbox_path(root, DAYS[1]),
        {
            **report,
            "trade_date": DAYS[1],
            "records": [row, {**row, "symbol": "600002.SH", "observation": {
                **row["observation"], "pool": {"id": "C"}, "attack": {"grade": "A2"}}}],
            "mode": "sandbox", "selection_policy_version": "mainline-track-v4",
            "status": "complete",
            "coverage": {"missing": 0},
        },
    )
    atomic_json(root / "calendar/trading_days.json", {"days": DAYS})
    for i, d in enumerate(DAYS):
        price = 100.0 if i == 0 else 50.0
        frame = pl.DataFrame(
            {
                "symbol": [SYM],
                "date": [date.fromisoformat(d)],
                "open": [price],
                "high": [price + 2],
                "low": [price - 2],
                "close": [price],
                "volume": [1000.0],
                "amount": [50000.0],
            }
        )
        target = root / "kline_daily" / f"date={d}" / "prices.parquet"
        target.parent.mkdir(parents=True)
        pl.concat([frame, frame.with_columns(pl.lit("600002.SH").alias("symbol"))]).write_parquet(target)
    factor = root / "adj_factor" / "all.parquet"
    factor.parent.mkdir()
    pl.DataFrame(
        {"symbol": [SYM], "trade_date": [date.fromisoformat(DAYS[1])], "ex_factor": [2.0]}
    ).write_parquet(factor)
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=root))
    with TestClient(app) as client:
        params = dict(start=DAYS[0], end=DAYS[-1], basis="support_touch", dimension="niche")
        url = "/api/evening-report/backtest"
        live = client.get(url, params=params).json()
        assert live["samples"][0]["entry"] == pytest.approx(49.0)
        assert [s["day"] for s in live["samples"]] == [DAYS[0]]
        assert live["groups"][0]["windows"][0]["win"] == 1.0
        assert live["samples"][0]["group"] == "总龙"
        sandbox = client.get(url, params={**params, "pool": "sandbox"}).json()
        assert [s["day"] for s in sandbox["samples"]] == [DAYS[1], DAYS[1]]
        assert [s["track"] for s in sandbox["samples"]] == ["B", "C"]
        for dimension, basis, count in [("wave", "auto", 1), ("pool", "auto", 2), ("wave", "report_close", 2)]:
            result = client.get(url, params={**params, "pool": "sandbox", "basis": basis, "dimension": dimension}).json()
            assert sum(g["count"] for g in result["groups"]) == count
            assert result["samples"][1]["windows"][0]["net"] is not None
            evaluated = sum(g["windows"][0]["evaluated"] for g in result["groups"])
            assert evaluated == sum(s["windows"][0]["net"] is not None for s in result["samples"][:count])
        assert "当前概念快照" in sandbox["notice"]
        assert client.get(url, params={**params, "gap_min": 0.1, "gap_max": 0}).status_code == 422


def test_sandbox_refuses_redirect_to_formal_archive(tmp_path):
    from app.services.evening_report_sandbox import sandbox_path

    archive = tmp_path / "evening_report" / "archive"
    archive.mkdir(parents=True)
    (archive.parent / "backtest_sandbox").symlink_to(archive, target_is_directory=True)
    with pytest.raises(ValueError, match="符号链接"):
        sandbox_path(tmp_path, DAYS[0])


def test_report_released_after_next_open_only_contributes_to_observation():
    p = market()
    options = dict(
        support="either",
        gap_min=-0.04,
        gap_max=0.02,
        as_of=DAYS[-1],
        published_at=DAYS[1] + "T09:31:00+08:00",
    )
    for basis in ("next_open", "support_touch"):
        sample = evaluate_sample(RECORD, DAYS, p, set(), basis=basis, **options)
        assert sample["entry"] is None and sample["status"] == "开盘时尚未定稿"
    assert evaluate_sample(RECORD, DAYS, p, set(), basis="report_close", **options)["entry"] == 50.0


def test_raw_locked_limit_does_not_require_adjusted_prices():
    prices = market()
    prices[SYM, DAYS[0]]["close"] = None
    prices[SYM, DAYS[1]].update(close=None, raw_low=4.09, raw_high=4.09, signal_limit_up=True)
    row = evaluate(prices)
    assert row["access"] == "一字涨停" and row["entry"] is None


def test_dip_groups_ignore_legacy_event_paths():
    from app.services.evening_report_backtest import sample_group

    for status, label in (("full", "完全符合"), ("partial", "部分符合"), ("none", "无低吸点")):
        dip = {"status": status, "e1": {"event_applicable": True}}
        assert sample_group("dip", {"observation": {"dip": dip}}, {}, "", "") == label


@pytest.mark.parametrize(("basis", "support", "fill"), [
    ("auto", "ma10", 48.5), ("support_touch", "either", 48.5),
    ("support_touch", "ma10", 49.), ("support_touch", "bull_bear_line", 48.),
])
def test_selected_support_overrides_plan_only_for_explicit_line(basis, support, fill):
    record = {**RECORD, "observation": {**RECORD["observation"], "pool": {"id": "B"},
                                        "next_day_plan": {"support_price": 97., "basis_close": 100.}}}
    result = evaluate_sample(record, DAYS, market(), set(), basis=basis, support=support,
                             gap_min=-.04, gap_max=.02, as_of=DAYS[-1], dip_entry="support_touch")
    assert result["entry"] == pytest.approx(fill)


def test_support_touch_rejects_gap_below_adj_stop_and_limit_down():
    # D日收盘100、止损95，除权后回测基准D日收盘50，因此 adj_stop = 47.5
    record = {
        **RECORD,
        "observation": {
            **RECORD["observation"],
            "pool": {"id": "B"},
            "next_day_plan": {"support_price": 98.0, "stop_price": 95.0, "basis_close": 100.0},
        },
    }
    p = market()
    p[SYM, DAYS[1]].update(open=47.0, low=46.5, close=48.0)
    res = evaluate_sample(record, DAYS, p, set(), basis="support_touch", support="either",
                          gap_min=-0.04, gap_max=0.02, as_of=DAYS[-1])
    assert res["entry"] is None and res["status"] == "低开破止损过滤"

    p2 = market()
    p2[SYM, DAYS[1]].update(open=48.0, low=48.0, high=48.0, raw_high=48.0, raw_low=48.0, signal_limit_down=True)
    res2 = evaluate_sample(record, DAYS, p2, set(), basis="support_touch", support="either",
                           gap_min=-0.04, gap_max=0.02, as_of=DAYS[-1])
    assert res2["entry"] is None and res2["status"] == "一字跌停过滤"


def test_stop_exit_obeys_t1_and_locks_subsequent_windows():
    # 除权后 adj_stop = 50 * (94 / 100) = 47.0
    record = {
        **RECORD,
        "observation": {
            **RECORD["observation"],
            "pool": {"id": "A"},
            "next_day_plan": {"stop_price": 94.0, "basis_close": 100.0},
        },
    }
    p = market()
    # D+1 买入日低点跌破 47.0，但 T+1 规则下当日不可卖出
    p[SYM, DAYS[1]].update(open=50.0, low=46.0, close=49.0)
    # T+1 (DAYS[2]) 盘中未破止损且冲高至 53.0（触发 +5% 给肉）
    p[SYM, DAYS[2]].update(open=49.0, high=53.0, low=47.5, close=51.0)
    # T+2 (DAYS[3]) 开盘 46.5 < adj_stop 47.0，按 min(open, adj_stop) = 46.5 止损离场
    p[SYM, DAYS[3]].update(open=46.5, high=55.0, low=46.0, close=54.0)
    res = evaluate_sample(record, DAYS, p, set(), basis="auto", support="either",
                          gap_min=-0.04, gap_max=0.02, as_of=DAYS[-1], stop_exit=True)
    assert res["entry"] == pytest.approx(50.0)
    assert res["stopped_on"] == DAYS[3]
    assert res["windows"][0]["status"] == "可评价"
    assert res["windows"][0]["hit"] is True
    expected_stop_net = (46.5 * (1 - 0.0025) * (1 - 0.00025 - 0.0005)) / (50.0 * 1.00075) - 1
    assert res["windows"][1]["status"] == "止损离场"
    assert res["windows"][1]["net"] == pytest.approx(expected_stop_net)
    assert res["windows"][2]["status"] == "已止损"
    assert res["windows"][2]["net"] == pytest.approx(expected_stop_net)
    assert res["windows"][-1]["net"] == pytest.approx(expected_stop_net)


def test_a_entry_intraday_5m_confirm_and_track_auto_basis():
    from datetime import datetime, timedelta

    import polars as pl

    record = {**RECORD, "observation": {**RECORD["observation"], "pool": {"id": "A"}, "track": "mainline"}}
    p = market()
    # 构造 240 根完整 1m K 线，在第 12 根触发 5m 放量 >= 2x + 站上 VWAP + 红盘
    base_am = datetime.fromisoformat(DAYS[1] + "T09:30:00")
    base_pm = datetime.fromisoformat(DAYS[1] + "T13:00:00")
    times = [base_am + timedelta(minutes=i) for i in range(120)] + [base_pm + timedelta(minutes=i) for i in range(120)]
    rows = []
    for idx, dt in enumerate(times):
        close = 49.8 if idx < 11 else (51.0 if idx == 11 else 52.0)
        vol = 100.0 if idx < 11 else (600.0 if idx == 11 else 100.0)
        rows.append({
            "symbol": SYM, "datetime": dt,
            "open": close, "high": close, "low": close, "close": close,
            "volume": vol, "amount": close * vol * 100.0,
        })
    m_df = pl.DataFrame(rows)
    res = evaluate_sample(
        record, DAYS, p, set(), basis="auto", support="either",
        gap_min=-0.04, gap_max=0.02, as_of=DAYS[-1],
        a_entry="intraday_5m_confirm", minute_frame=m_df,
    )
    assert res["entry_basis"] == "intraday_5m_confirm"
    assert res["status"] == "已成交" and res["entry"] == pytest.approx(51.0)

    # 覆盖不足 90% 时报分钟数据不足
    short_res = evaluate_sample(
        record, DAYS, p, set(), basis="auto", support="either",
        gap_min=-0.04, gap_max=0.02, as_of=DAYS[-1],
        a_entry="intraday_5m_confirm", minute_frame=m_df.head(100),
    )
    assert short_res["entry"] is None and short_res["status"] == "分钟数据不足"

    # W / S(T0) 自动默认走 intraday_dip_5m，显式 dip_entry="support_touch" 走 support_touch，S(T1) 走 report_close 观察
    s_t0 = {**RECORD, "observation": {**RECORD["observation"], "track": "slow_climb",
                                      "pool": {"id": "S"}, "slow_climb": {"grade": "T0"}}}
    s_t1 = {**RECORD, "observation": {**RECORD["observation"], "track": "slow_climb",
                                      "pool": {"id": "S"}, "slow_climb": {"grade": "T1"}}}
    assert evaluate_sample(s_t0, DAYS, p, set(), basis="auto", support="either",
                           gap_min=-0.04, gap_max=0.02, as_of=DAYS[-1])["entry_basis"] == "intraday_dip_5m"
    assert evaluate_sample(s_t0, DAYS, p, set(), basis="auto", support="either",
                           gap_min=-0.04, gap_max=0.02, as_of=DAYS[-1], dip_entry="support_touch")["entry_basis"] == "support_touch"
    assert evaluate_sample(s_t1, DAYS, p, set(), basis="auto", support="either",
                           gap_min=-0.04, gap_max=0.02, as_of=DAYS[-1])["entry_basis"] == "report_close"


def test_track_excludes_observations_and_pool_splits_slow_climb_grades(private_owner, tmp_path):
    from datetime import date

    import polars as pl

    from app.services.evening_report_backtest import analyze
    from app.services.evening_report_sandbox import sandbox_path
    from app.services.evening_report_store import atomic_json

    atomic_json(tmp_path / "calendar/trading_days.json", {"days": DAYS})
    syms = [("600001.SH", "B", "mainline", None), ("600002.SH", "C", "mainline", None),
            ("600003.SH", "S", "slow_climb", "T0"), ("600004.SH", "S", "slow_climb", "T1"),
            ("300001.SZ", "W", "gem_washout", None)]
    for i, d in enumerate(DAYS):
        price = 10.0 + i * 0.2
        df = pl.DataFrame([
            {"symbol": s, "date": date.fromisoformat(d), "open": price, "high": price + 0.5,
             "low": price - 0.5, "close": price, "volume": 1000.0, "amount": 10000.0}
            for s, *_ in syms
        ])
        target = tmp_path / "kline_daily" / f"date={d}" / "prices.parquet"
        target.parent.mkdir(parents=True, exist_ok=True)
        df.write_parquet(target)

    recs = []
    for sym, pool_id, track_id, sc_grade in syms:
        obs = {
            "board": "chinext" if sym.startswith("300") else "main",
            "track": track_id, "pool": {"id": pool_id},
            "values": {"ma10": 10.0, "bull_bear_line": 9.8},
            "wave": {},
            **({"slow_climb": {"grade": sc_grade}} if sc_grade else {}),
            **({"next_day_plan": {"support_price": 10.2, "stop_price": 9.5, "basis_close": 10.0}}
               if pool_id in ("B", "W") or sc_grade == "T0" else {}),
        }
        recs.append({"symbol": sym, "name": sym, "regime": "10%", "selected": True, "observation": obs})

    atomic_json(sandbox_path(tmp_path, DAYS[0]), {
        "trade_date": DAYS[0], "market": {"phase": "repair"}, "audit": {},
        "selected": [s for s, *_ in syms], "records": recs,
        "mode": "sandbox", "selection_policy_version": "mainline-track-v4",
        "status": "complete", "coverage": {"missing": 0},
    })

    kw = dict(start=DAYS[0], end=DAYS[-1], pool="sandbox", support="either",
              gap_min=-0.04, gap_max=0.02, benchmark="auto", mode="causal")
    track_auto = analyze(tmp_path, **kw, basis="auto", dimension="track")
    assert len(track_auto["samples"]) == 5
    assert {g["group"]: g["count"] for g in track_auto["groups"]} == {
        "主线生态位轨": 1, "趋势慢爬轨": 1, "创业板首板洗盘轨": 1,
    }

    track_close = analyze(tmp_path, **kw, basis="report_close", dimension="track")
    assert {g["group"]: g["count"] for g in track_close["groups"]} == {
        "主线生态位轨": 2, "趋势慢爬轨": 2, "创业板首板洗盘轨": 1,
    }

    pool_auto = analyze(tmp_path, **kw, basis="auto", dimension="pool")
    assert {g["group"]: g["count"] for g in pool_auto["groups"]} == {
        "B 低吸": 1, "C 观察": 1, "S 趋势慢爬(T0)": 1, "S 观察(T1/T2)": 1, "W 创业板洗盘": 1,
    }


def test_sandbox_causal_v4_backfill_and_zero_future_leak(tmp_path, monkeypatch):
    from datetime import date, timedelta
    from types import SimpleNamespace

    import polars as pl

    from app.indicators.pipeline import ENRICHED_STORAGE_COLS
    from app.services import evening_report_inputs, regulatory_stance
    from app.services.evening_report_sandbox import _causal_limit_up_median_20d

    cal = [(date(2026, 7, 1) + timedelta(days=i)).isoformat() for i in range(30)]
    # 写入 25 日 enriched parquet：前 20 日每日 2 只非 ST 涨停（外加 1 只 ST 涨停和 1 只盘中脏行 quote_ts!=None）；
    # 第 25 日（未来日）写 10 只涨停，验证因果补算绝不泄漏未来日
    for i, day_s in enumerate(cal):
        d_obj = date.fromisoformat(day_s)
        rows = []
        lu_cnt = 10 if i >= 22 else 2
        for k in range(lu_cnt):
            rows.append({
                "symbol": f"600{k:03d}.SH", "date": d_obj, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
                "volume": 1e6, "amount": 1e8, "raw_close": 10.0, "raw_high": 10.0, "raw_low": 10.0,
                "turnover_rate": 4.0, "consecutive_limit_ups": 1, "consecutive_limit_downs": 0, "quote_ts": None,
            })
        # ST 股与盘中脏行
        rows.append({
            "symbol": "600999.SH", "date": d_obj, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
            "volume": 1e6, "amount": 1e8, "raw_close": 10.0, "raw_high": 10.0, "raw_low": 10.0,
            "turnover_rate": 4.0, "consecutive_limit_ups": 1, "consecutive_limit_downs": 0, "quote_ts": None,
        })
        rows.append({
            "symbol": "600888.SH", "date": d_obj, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
            "volume": 1e6, "amount": 1e8, "raw_close": 10.0, "raw_high": 10.0, "raw_low": 10.0,
            "turnover_rate": 4.0, "consecutive_limit_ups": 1, "consecutive_limit_downs": 0, "quote_ts": 1700000000,
        })
        df = pl.DataFrame(rows).with_columns(
            pl.col("consecutive_limit_ups").cast(pl.UInt32),
            pl.col("consecutive_limit_downs").cast(pl.UInt32),
            pl.col("quote_ts").cast(pl.Int64),
        ).select(ENRICHED_STORAGE_COLS)
        p = tmp_path / "kline_daily_enriched" / f"date={day_s}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        df.write_parquet(p)

    non_st = {f"600{k:03d}.SH" for k in range(12)} | {"600888.SH"}
    cache: dict[str, float | None] = {}
    # pos=5 (<10 有效前日) -> None；pos=22 (D-20..D-1 每日仅 2 只非 ST 正式涨停，不含未来 10 只) -> 2.0
    assert _causal_limit_up_median_20d(tmp_path, cal, 5, {}, cache, non_st) is None
    assert _causal_limit_up_median_20d(tmp_path, cal, 22, {}, cache, non_st) == pytest.approx(2.0)

    # 验证 load_inputs(..., replay=True) 强制传 live_as_of_frame=None 给 get_regulatory_stance_for_dir
    recorded_calls = []

    def spy_stance(data_dir, as_of, *, window=25, live_as_of_frame=None):
        recorded_calls.append((as_of, window, live_as_of_frame))
        return {"abnormal_ecology": {"regime": "neutral", "stance_10d": "neutral"}}

    monkeypatch.setattr(regulatory_stance, "get_regulatory_stance_for_dir", spy_stance)
    monkeypatch.setattr(
        evening_report_inputs, "_history",
        lambda *_a, **_kw: (pl.DataFrame({
            "symbol": ["600000.SH"], "date": [date.fromisoformat(cal[20])], "close": [10.0],
            "change_pct": [0.01], "consecutive_limit_ups": [0], "amount": [5e8], "formal": [True],
        }), []),
    )
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_minute_by_dates=lambda *_a, **_kw: pl.DataFrame())
    old_evidence = {
        "date": cal[20], "cutoff": cal[20] + "T16:00:00+08:00", "calendar": {"days": cal},
        "market": {"phase": "rally", "state": "strong"}, "industry_status": "missing",
        "classifications": [{"kind": "concept", "source": "concept", "memberships": [
            {"symbol": "600000.SH", "sector_id": "S1", "sector_name": "S1", "source": "concept"}
        ]}],
        "classification_comparisons": [], "stock_generation": "g1",
        "metadata": [{"symbol": "600000.SH", "name": "股0", "type": "stock", "exchange": "SH",
                      "board": "main", "security_type": "a_share", "is_st": False, "is_current": True}],
        "active_symbols": ["600000.SH"], "halted_symbols": [], "halted_evidence": [],
        # 故意写入脏旧 readiness 的 abnormal_ecology，replay=True 必须忽略并重算且 live_as_of_frame=None
        "abnormal_ecology": {"regime": "stale_from_readiness"},
    }
    inp = evening_report_inputs.load_inputs(repo, date.fromisoformat(cal[20]), old_evidence, replay=True)
    assert recorded_calls == [(date.fromisoformat(cal[20]), 25, None)]
    assert inp.abnormal_ecology == {"regime": "neutral", "stance_10d": "neutral"}


def test_sandbox_high_low_switch_prefers_regime_history_and_preserves_zero_denom_none(tmp_path):
    from datetime import date

    import polars as pl

    from app.indicators.pipeline import ENRICHED_STORAGE_COLS
    from app.services import regime_builder
    from app.services.evening_report_sandbox import _backfill_high_low_switch_fields

    days = ["2026-10-15", "2026-10-16"]
    d_prev, d_curr = date.fromisoformat(days[0]), date.fromisoformat(days[1])
    members = [
        {"symbol": "600001.SH", "name": "股1", "is_st": False},
        {"symbol": "600002.SH", "name": "股2", "is_st": False},
    ]

    # 写入 D-1/D 正式行情：0 核按钮、0 低位触板，并混入一条盘中脏行（quote_ts!=None）验证被严格过滤
    for d_obj, day_s in ((d_prev, days[0]), (d_curr, days[1])):
        rows = [
            {
                "symbol": s, "date": d_obj, "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1,
                "volume": 1e6, "amount": 1e8, "raw_close": 10.1, "raw_high": 10.2, "raw_low": 9.9,
                "turnover_rate": 2.0, "consecutive_limit_ups": 0, "consecutive_limit_downs": 0, "quote_ts": None,
            }
            for s in ("600001.SH", "600002.SH")
        ]
        if d_obj == d_curr:
            rows.append({
                "symbol": "600001.SH", "date": d_obj, "open": 11.0, "high": 11.11, "low": 10.0, "close": 11.11,
                "volume": 1e6, "amount": 1e8, "raw_close": 11.11, "raw_high": 11.11, "raw_low": 10.0,
                "turnover_rate": 2.0, "consecutive_limit_ups": 1, "consecutive_limit_downs": 0, "quote_ts": 1700000000,
            })
        df = pl.DataFrame(rows).with_columns(
            pl.col("consecutive_limit_ups").cast(pl.UInt32),
            pl.col("consecutive_limit_downs").cast(pl.UInt32),
            pl.col("quote_ts").cast(pl.Int64),
        ).select(ENRICHED_STORAGE_COLS)
        p = tmp_path / "kline_daily_enriched" / f"date={day_s}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        df.write_parquet(p)

    # 1) 旧版 readiness.market 缺三字段时，优先使用同日同口径已重算 regime_history 并同步刷新 evidence
    legacy_market = {
        "phase": "rally", "state": "strong", "method_version": regime_builder.VERSION, "exclude_st": True,
        "nuclear_button_count": 4,
        "sentiment": {"classification": {"evidence": {"nuclear_button_count": 4}}},
    }
    recomputed_reg = {
        days[1]: {
            "date": d_curr, "is_complete_day": True, "method_version": regime_builder.VERSION, "exclude_st": True,
            "nuclear_button_count": 4, "nuclear_ge3_ratio": 0.90,
            "low_board_touched_count": 7, "low_board_seal_rate": 0.85,
        }
    }
    filled_reg = _backfill_high_low_switch_fields(tmp_path, days, 1, legacy_market, recomputed_reg, members)
    assert filled_reg["nuclear_ge3_ratio"] == pytest.approx(0.90)
    assert filled_reg["low_board_touched_count"] == 7
    assert filled_reg["low_board_seal_rate"] == pytest.approx(0.85)
    ev = filled_reg["sentiment"]["classification"]["evidence"]
    assert ev["nuclear_ge3_ratio"] == pytest.approx(0.90)
    assert ev["low_board_touched_count"] == 7
    assert ev["low_board_seal_rate"] == pytest.approx(0.85)
    assert "nuclear_ge3_ratio" not in legacy_market

    # 2) regime_history 处于非完整日或旧口径时必须拒绝，回退 D-1/D 正式行情且严格保留零分母合法 None
    for bad_reg in (
        {days[1]: {**recomputed_reg[days[1]], "is_complete_day": False}},
        {days[1]: {**recomputed_reg[days[1]], "method_version": "legacy-v0"}},
    ):
        filled_fb = _backfill_high_low_switch_fields(tmp_path, days, 1, legacy_market, bad_reg, members)
        assert filled_fb["low_board_touched_count"] == 0
        assert "low_board_seal_rate" in filled_fb and filled_fb["low_board_seal_rate"] is None
        assert "nuclear_ge3_ratio" in filled_fb and filled_fb["nuclear_ge3_ratio"] is None
        ev_fb = filled_fb["sentiment"]["classification"]["evidence"]
        assert ev_fb["low_board_touched_count"] == 0
        assert ev_fb["low_board_seal_rate"] is None and ev_fb["nuclear_ge3_ratio"] is None

    # 3) 已存在的零分母合法 None（nuclear_button_count==0 / low_board_touched_count==0）原样保留且不触发回填覆盖
    zero_valid_market = {
        "phase": "rally", "state": "strong", "method_version": regime_builder.VERSION, "exclude_st": True,
        "nuclear_button_count": 0, "nuclear_ge3_ratio": None,
        "low_board_touched_count": 0, "low_board_seal_rate": None,
    }
    preserved = _backfill_high_low_switch_fields(tmp_path, days, 1, zero_valid_market, recomputed_reg, members)
    assert preserved is zero_valid_market
    assert preserved["nuclear_ge3_ratio"] is None and preserved["low_board_seal_rate"] is None
    assert preserved["low_board_touched_count"] == 0


def test_sandbox_replay_backfills_high_low_switch_keeps_core_cap_in_b_pool(tmp_path, monkeypatch):
    from datetime import date, timedelta
    from types import SimpleNamespace

    import polars as pl

    from app.indicators.pipeline import ENRICHED_STORAGE_COLS
    from app.services import evening_report_sandbox, regime_builder
    from app.services.evening_report_mindset import mindset_from_market
    from app.services.evening_report_store import EveningReportStore, atomic_json, read_json

    n_days = 65
    cal = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(n_days)]
    day_s = cal[-1]
    day_obj = date.fromisoformat(day_s)
    atomic_json(tmp_path / "calendar/trading_days.json", {"days": cal, "start": cal[0], "end": day_s})

    nuc_syms = [f"60000{i}.SH" for i in range(1, 5)]
    low_syms = [f"60001{i}.SH" for i in range(6)]
    core_sym = "600100.SH"
    all_syms = [*nuc_syms, *low_syms, core_sym]
    meta_rows = [
        {"symbol": s, "name": f"股{idx}", "type": "stock", "exchange": "SH", "board": "main",
         "security_type": "a_share", "is_st": False, "is_current": True, "listing_date": "2020-01-01", "as_of": day_s}
        for idx, s in enumerate(all_syms)
    ]
    inst_p = tmp_path / "instruments/instruments.parquet"
    inst_p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(meta_rows).write_parquet(inst_p)

    core_curve = [10.0] * (n_days - 10) + [10.4, 10.8, 11.3, 11.8, 12.4, 13.0, 13.6, 13.3, 13.0, 12.9]
    for i, d_str in enumerate(cal):
        d_obj = date.fromisoformat(d_str)
        raw_rows, enr_rows = [], []
        for s in all_syms:
            o = h = lo = c = 10.0
            vol, amt, lu, ld = 1e6, 2e8, 0, 0
            if s == core_sym:
                c = core_curve[i]
                if i == n_days - 1:
                    o, lo, h, vol, amt = 12.75, 12.65, 13.0, 1.0e6, 2.5e9
                else:
                    o, lo, h, vol, amt = c, c - 0.1, c + 0.1, (2.5e6 if i >= n_days - 10 else 2.0e6), 3.0e9
            elif s in nuc_syms:
                if i == n_days - 4:
                    o = h = lo = c = 11.0
                    lu = 1
                elif i == n_days - 3:
                    o = h = lo = c = 12.1
                    lu = 2
                elif i == n_days - 2:
                    o = h = lo = c = 13.31
                    lu = 3
                elif i == n_days - 1:
                    o, h, lo, c, ld = 12.5, 12.5, 11.98, 11.98, 1
            elif s in low_syms and i == n_days - 1:
                if s == low_syms[-1]:
                    o, lo, h, c, lu = 10.2, 10.1, 11.0, 10.5, 0  # 低位炸板
                else:
                    o, lo, h, c, lu = 10.5, 10.4, 11.0, 11.0, 1  # 低位封板
            raw_rows.append({"symbol": s, "date": d_obj, "open": o, "high": h, "low": lo, "close": c,
                             "volume": vol, "amount": amt, "quote_ts": None})
            enr_rows.append({"symbol": s, "date": d_obj, "open": o, "high": h, "low": lo, "close": c,
                             "volume": vol, "amount": amt, "raw_close": c, "raw_high": h, "raw_low": lo,
                             "turnover_rate": 3.0, "consecutive_limit_ups": lu, "consecutive_limit_downs": ld,
                             "quote_ts": None})
        p_raw = tmp_path / "kline_daily" / f"date={d_str}" / "part.parquet"
        p_raw.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(raw_rows).with_columns(pl.col("quote_ts").cast(pl.Int64)).write_parquet(p_raw)
        p_enr = tmp_path / "kline_daily_enriched" / f"date={d_str}" / "part.parquet"
        p_enr.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(enr_rows).with_columns(
            pl.col("consecutive_limit_ups").cast(pl.UInt32),
            pl.col("consecutive_limit_downs").cast(pl.UInt32),
            pl.col("quote_ts").cast(pl.Int64),
        ).select(ENRICHED_STORAGE_COLS).write_parquet(p_enr)
        p_idx = tmp_path / "kline_index_daily" / f"date={d_str}" / "part.parquet"
        p_idx.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame([
            {"symbol": code, "date": d_obj, "open": 3000.0, "high": 3010.0, "low": 2990.0,
             "close": 3000.0, "volume": 1e9, "amount": 1e11, "quote_ts": None}
            for code in ("000001.SH", "000002.SH", "399006.SZ")
        ]).with_columns(pl.col("quote_ts").cast(pl.Int64)).write_parquet(p_idx)

    # 写入旧版 readiness.market：触发核按钮熔断但缺少高低切三字段（未补齐时心法会被错降为 no_open）
    legacy_market = {
        "phase": "rally", "state": "strong", "method_version": regime_builder.VERSION, "exclude_st": True,
        "limit_up": 55, "limit_down": 5, "previous_limit_up_valid": 20,
        "prev_lu_red_rate": 0.55, "prev_lu_big_loss_rate": 0.15, "nuclear_button_count": 4,
        "sentiment": {"classification": {
            "phase": "rally", "sentiment_state": "warm",
            "evidence": {
                "limit_up": 55, "limit_down": 5, "prev_lu_red_rate": 0.55, "prev_lu_big_loss_rate": 0.15,
                "nuclear_button_count": 4, "previous_limit_up_premium": {"valid": 20},
            },
        }},
    }
    assert mindset_from_market(legacy_market)["tier"] == "no_open"
    EveningReportStore(tmp_path).save_readiness(day_s, {
        "date": day_s, "complete": True, "market": legacy_market, "metadata": meta_rows,
        "active_symbols": all_syms, "halted_symbols": [], "halted_evidence": [],
    })
    classifications = [{"kind": "concept", "source": "concept", "memberships": [
        *[{"symbol": s, "sector_id": "S1", "sector_name": "主线低位", "source": "concept"} for s in [*low_syms, core_sym]],
        *[{"symbol": s, "sector_id": "S2", "sector_name": "高位核按钮", "source": "concept"} for s in nuc_syms],
    ]}]
    monkeypatch.setattr(evening_report_sandbox, "_classifications", lambda _reader: classifications)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_minute_by_dates=lambda *_a, **_kw: pl.DataFrame())
    res = evening_report_sandbox.replay(repo, day_obj, day_obj, lambda *_a, **_kw: None)
    assert res["days"] == 1
    snap = read_json(evening_report_sandbox.sandbox_path(tmp_path, day_s))
    assert snap is not None and snap["status"] == "complete"
    assert snap["regime_route"]["tier"] == "defensive_converge"
    assert snap["regime_route"]["flags"]["high_low_switch_tolerate"] is True
    core_rec = next(r for r in snap["records"] if r["symbol"] == core_sym)
    assert core_rec["observation"]["niche"]["id"] == "core_cap"
    assert core_rec["observation"]["pool"]["id"] == "B"


def test_sandbox_replay_d3_d2_ge2_nuclear_blocks_false_high_low_switch(tmp_path, monkeypatch):
    """P2-2 回归：D-3/D-2 曾二板今日跌停股必须计入核按钮分母(3/4=75%<85%)，防止误放行高低切。"""
    from datetime import date, timedelta
    from types import SimpleNamespace

    import polars as pl

    from app.indicators.pipeline import ENRICHED_STORAGE_COLS
    from app.services import evening_report_sandbox, regime_builder
    from app.services.evening_report_store import EveningReportStore, atomic_json, read_json

    n_days = 65
    cal = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(n_days)]
    day_s = cal[-1]
    day_obj = date.fromisoformat(day_s)
    atomic_json(tmp_path / "calendar/trading_days.json", {"days": cal, "start": cal[0], "end": day_s})

    ge3_syms = [f"60000{i}.SH" for i in range(1, 4)]  # 3 只 D-1 三板、D 日跌停
    d2_ge2_sym = "600004.SH"  # D-2 二板、D-1 非涨停、D 日跌停 -> 真实分母为 4、ratio=3/4=75%
    low_syms = [f"60001{i}.SH" for i in range(6)]
    core_sym = "600100.SH"
    all_syms = [*ge3_syms, d2_ge2_sym, *low_syms, core_sym]
    meta_rows = [
        {"symbol": s, "name": f"股{idx}", "type": "stock", "exchange": "SH", "board": "main",
         "security_type": "a_share", "is_st": False, "is_current": True, "listing_date": "2020-01-01", "as_of": day_s}
        for idx, s in enumerate(all_syms)
    ]
    inst_p = tmp_path / "instruments/instruments.parquet"
    inst_p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(meta_rows).write_parquet(inst_p)

    core_curve = [10.0] * (n_days - 10) + [10.4, 10.8, 11.3, 11.8, 12.4, 13.0, 13.6, 13.3, 13.0, 12.9]
    for i, d_str in enumerate(cal):
        d_obj = date.fromisoformat(d_str)
        raw_rows, enr_rows = [], []
        for s in all_syms:
            o = h = lo = c = 10.0
            vol, amt, lu, ld = 1e6, 2e8, 0, 0
            if s == core_sym:
                c = core_curve[i]
                if i == n_days - 1:
                    o, lo, h, vol, amt = 12.75, 12.65, 13.0, 1.0e6, 2.5e9
                else:
                    o, lo, h, vol, amt = c, c - 0.1, c + 0.1, (2.5e6 if i >= n_days - 10 else 2.0e6), 3.0e9
            elif s in ge3_syms:
                if i == n_days - 4:
                    o = h = lo = c = 11.0
                    lu = 1
                elif i == n_days - 3:
                    o = h = lo = c = 12.1
                    lu = 2
                elif i == n_days - 2:
                    o = h = lo = c = 13.31
                    lu = 3
                elif i == n_days - 1:
                    o, h, lo, c, ld = 12.5, 12.5, 11.98, 11.98, 1
            elif s == d2_ge2_sym:
                if i == n_days - 4:
                    o = h = lo = c = 11.0
                    lu = 1
                elif i == n_days - 3:
                    o = h = lo = c = 12.1
                    lu = 2
                elif i == n_days - 2:
                    o, h, lo, c = 12.0, 12.2, 11.8, 11.9  # D-1 未涨停
                elif i == n_days - 1:
                    o, h, lo, c, ld = 11.2, 11.2, 10.71, 10.71, 1
            elif s in low_syms and i == n_days - 1:
                if s == low_syms[-1]:
                    o, lo, h, c, lu = 10.2, 10.1, 11.0, 10.5, 0
                else:
                    o, lo, h, c, lu = 10.5, 10.4, 11.0, 11.0, 1
            raw_rows.append({"symbol": s, "date": d_obj, "open": o, "high": h, "low": lo, "close": c,
                             "volume": vol, "amount": amt, "quote_ts": None})
            enr_rows.append({"symbol": s, "date": d_obj, "open": o, "high": h, "low": lo, "close": c,
                             "volume": vol, "amount": amt, "raw_close": c, "raw_high": h, "raw_low": lo,
                             "turnover_rate": 3.0, "consecutive_limit_ups": lu, "consecutive_limit_downs": ld,
                             "quote_ts": None})
        for table, rows, is_enr in (("kline_daily", raw_rows, False), ("kline_daily_enriched", enr_rows, True)):
            p = tmp_path / table / f"date={d_str}" / "part.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            df = pl.DataFrame(rows).with_columns(pl.col("quote_ts").cast(pl.Int64))
            if is_enr:
                df = df.with_columns(
                    pl.col("consecutive_limit_ups").cast(pl.UInt32),
                    pl.col("consecutive_limit_downs").cast(pl.UInt32),
                ).select(ENRICHED_STORAGE_COLS)
            df.write_parquet(p)
        p_idx = tmp_path / "kline_index_daily" / f"date={d_str}" / "part.parquet"
        p_idx.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame([
            {"symbol": code, "date": d_obj, "open": 3000.0, "high": 3010.0, "low": 2990.0,
             "close": 3000.0, "volume": 1e9, "amount": 1e11, "quote_ts": None}
            for code in ("000001.SH", "000002.SH", "399006.SZ")
        ]).with_columns(pl.col("quote_ts").cast(pl.Int64)).write_parquet(p_idx)

    legacy_market = {
        "phase": "rally", "state": "strong", "method_version": regime_builder.VERSION, "exclude_st": True,
        "limit_up": 55, "limit_down": 5, "previous_limit_up_valid": 20,
        "prev_lu_red_rate": 0.55, "prev_lu_big_loss_rate": 0.15, "nuclear_button_count": 4,
        "sentiment": {"classification": {
            "phase": "rally", "sentiment_state": "warm",
            "evidence": {
                "limit_up": 55, "limit_down": 5, "prev_lu_red_rate": 0.55, "prev_lu_big_loss_rate": 0.15,
                "nuclear_button_count": 4, "previous_limit_up_premium": {"valid": 20},
            },
        }},
    }
    EveningReportStore(tmp_path).save_readiness(day_s, {
        "date": day_s, "complete": True, "market": legacy_market, "metadata": meta_rows,
        "active_symbols": all_syms, "halted_symbols": [], "halted_evidence": [],
    })
    classifications = [{"kind": "concept", "source": "concept", "memberships": [
        *[{"symbol": s, "sector_id": "S1", "sector_name": "主线低位", "source": "concept"} for s in [*low_syms, core_sym]],
        *[{"symbol": s, "sector_id": "S2", "sector_name": "高位核按钮", "source": "concept"} for s in [*ge3_syms, d2_ge2_sym]],
    ]}]
    monkeypatch.setattr(evening_report_sandbox, "_classifications", lambda _reader: classifications)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_minute_by_dates=lambda *_a, **_kw: pl.DataFrame())
    res = evening_report_sandbox.replay(repo, day_obj, day_obj, lambda *_a, **_kw: None)
    assert res["days"] == 1
    snap = read_json(evening_report_sandbox.sandbox_path(tmp_path, day_s))
    assert snap is not None and snap["status"] == "complete"
    assert snap["regime_route"]["tier"] == "no_open"
    assert snap["regime_route"]["flags"].get("high_low_switch_tolerate") is not True
    core_rec = next(r for r in snap["records"] if r["symbol"] == core_sym)
    assert core_rec["observation"]["niche"]["id"] == "core_cap"
    assert core_rec["observation"]["pool"]["id"] == "C"
    assert (core_rec["observation"].get("dip") or {}).get("status") in (None, "none")
    assert not core_rec["observation"].get("next_day_plan")


def test_backfill_high_low_switch_uses_frozen_nuclear_count_and_keeps_d3_symbol(tmp_path):
    """核实已冻结 nuclear_button_count 路径（零分母、缺 D-3..D-2 兜底、不合法分母拒用）与 D-3 标的保留。"""
    from datetime import date

    import polars as pl

    from app.indicators.pipeline import ENRICHED_STORAGE_COLS
    from app.services import regime_builder
    from app.services.evening_report_sandbox import _backfill_high_low_switch_fields

    days = ["2026-10-13", "2026-10-14", "2026-10-15", "2026-10-16"]
    members = [{"symbol": f"60000{i}.SH", "name": f"股{i}", "is_st": False} for i in range(1, 5)]

    def _write_day(day_s: str, rows: list[dict]) -> None:
        df = pl.DataFrame(rows).with_columns(
            pl.col("consecutive_limit_ups").cast(pl.UInt32),
            pl.col("consecutive_limit_downs").cast(pl.UInt32),
            pl.col("quote_ts").cast(pl.Int64),
        ).select(ENRICHED_STORAGE_COLS)
        p = tmp_path / "kline_daily_enriched" / f"date={day_s}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        df.write_parquet(p)

    # 先只写 D-1 和 D（缺失 D-3/D-2）：3 只三板股次日跌停
    for d_s, lu, ld, c in ((days[2], 3, 0, 13.31), (days[3], 0, 1, 11.98)):
        d_obj = date.fromisoformat(d_s)
        _write_day(d_s, [
            {"symbol": f"60000{i}.SH", "date": d_obj, "open": c, "high": c, "low": c, "close": c,
             "volume": 1e6, "amount": 1e8, "raw_close": c, "raw_high": c, "raw_low": c,
             "turnover_rate": 3.0, "consecutive_limit_ups": lu, "consecutive_limit_downs": ld, "quote_ts": None}
            for i in range(1, 4)
        ])

    # 1) 冻结 nuclear_button_count == 0：直接确定 nuclear_ge3_ratio = None（即使 low_board 已存在也不需扫盘）
    m_zero = {
        "method_version": regime_builder.VERSION, "exclude_st": True,
        "nuclear_button_count": 0, "low_board_touched_count": 5, "low_board_seal_rate": 0.8,
        "sentiment": {"classification": {"evidence": {"nuclear_button_count": 0}}},
    }
    res_zero = _backfill_high_low_switch_fields(tmp_path, days, 3, m_zero, {}, members)
    assert "nuclear_ge3_ratio" in res_zero and res_zero["nuclear_ge3_ratio"] is None
    assert res_zero["sentiment"]["classification"]["evidence"]["nuclear_ge3_ratio"] is None

    # 2) D-3..D-2 缺失但 D-1/D 完整：冻结 nuclear_button_count == 4 (>= ge3=3) -> ratio = 3/4 = 0.75
    m_frozen_4 = {
        "method_version": regime_builder.VERSION, "exclude_st": True, "nuclear_button_count": 4,
        "sentiment": {"classification": {"evidence": {"nuclear_button_count": 4}}},
    }
    res_f4 = _backfill_high_low_switch_fields(tmp_path, days, 3, m_frozen_4, {}, members)
    assert res_f4["nuclear_ge3_ratio"] == pytest.approx(0.75)
    assert res_f4["low_board_touched_count"] == 0 and res_f4["low_board_seal_rate"] is None

    # 3) 冻结分母 < ge3 分子（2 < 3）：拒绝合成非法比例 >1，保持缺失（fail-closed）
    m_frozen_bad = {"method_version": regime_builder.VERSION, "exclude_st": True, "nuclear_button_count": 2}
    res_bad = _backfill_high_low_switch_fields(tmp_path, days, 3, m_frozen_bad, {}, members)
    assert "nuclear_ge3_ratio" not in res_bad

    # 4) 补齐 D-3/D-2：600004.SH 在 D-3 二板、D-1 缺行（停牌未入 prev_frame）、D 日跌停 -> D-3..D 完整重算得 3/4 = 0.75
    for idx_d, d_s in ((0, days[0]), (1, days[1])):
        d_obj = date.fromisoformat(d_s)
        rows = [
            {"symbol": f"60000{i}.SH", "date": d_obj, "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0,
             "volume": 1e6, "amount": 1e8, "raw_close": 11.0, "raw_high": 11.0, "raw_low": 11.0,
             "turnover_rate": 3.0, "consecutive_limit_ups": idx_d + 1, "consecutive_limit_downs": 0, "quote_ts": None}
            for i in range(1, 4)
        ]
        if idx_d == 0:
            rows.append({
                "symbol": "600004.SH", "date": d_obj, "open": 12.1, "high": 12.1, "low": 12.1, "close": 12.1,
                "volume": 1e6, "amount": 1e8, "raw_close": 12.1, "raw_high": 12.1, "raw_low": 12.1,
                "turnover_rate": 3.0, "consecutive_limit_ups": 2, "consecutive_limit_downs": 0, "quote_ts": None,
            })
        _write_day(d_s, rows)
    # 给 D 日追加 600004.SH 跌停行（D-1 无此股）
    d_curr_obj = date.fromisoformat(days[3])
    _write_day(days[3], [
        *[
            {"symbol": f"60000{i}.SH", "date": d_curr_obj, "open": 11.98, "high": 11.98, "low": 11.98, "close": 11.98,
             "volume": 1e6, "amount": 1e8, "raw_close": 11.98, "raw_high": 11.98, "raw_low": 11.98,
             "turnover_rate": 3.0, "consecutive_limit_ups": 0, "consecutive_limit_downs": 1, "quote_ts": None}
            for i in range(1, 4)
        ],
        {"symbol": "600004.SH", "date": d_curr_obj, "open": 10.89, "high": 10.89, "low": 10.89, "close": 10.89,
         "volume": 1e6, "amount": 1e8, "raw_close": 10.89, "raw_high": 10.89, "raw_low": 10.89,
         "turnover_rate": 3.0, "consecutive_limit_ups": 0, "consecutive_limit_downs": 1, "quote_ts": None},
    ])
    m_no_frozen = {"method_version": regime_builder.VERSION, "exclude_st": True}
    res_d3 = _backfill_high_low_switch_fields(tmp_path, days, 3, m_no_frozen, {}, members)
    assert res_d3["nuclear_ge3_ratio"] == pytest.approx(0.75)
