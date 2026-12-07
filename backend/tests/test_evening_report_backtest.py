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
    assert window["net"] == pytest.approx(0.9995 / 1.0005 - 1)
    assert sample["windows"][1]["broken"] is True
    assert sample["windows"][-1]["net"] == pytest.approx(57 * 0.9995 / (50 * 1.0005) - 1)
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
            "mode": "sandbox", "selection_policy_version": "mainline-track-v2",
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
        assert (
            client.get(url, params={**params, "pool": "sandbox", "dimension": "star"}).status_code
            == 422
        )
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
        assert sample_group("dip", {"observation": {"dip": dip}}, {}, "", "", None) == label


@pytest.mark.parametrize(("basis", "support", "fill"), [
    ("auto", "ma10", 48.5), ("support_touch", "either", 48.5),
    ("support_touch", "ma10", 49.), ("support_touch", "bull_bear_line", 48.),
])
def test_selected_support_overrides_plan_only_for_explicit_line(basis, support, fill):
    record = {**RECORD, "observation": {**RECORD["observation"], "pool": {"id": "B"},
                                        "next_day_plan": {"support_price": 97., "basis_close": 100.}}}
    result = evaluate_sample(record, DAYS, market(), set(), basis=basis, support=support,
                             gap_min=-.04, gap_max=.02, as_of=DAYS[-1])
    assert result["entry"] == pytest.approx(fill)
