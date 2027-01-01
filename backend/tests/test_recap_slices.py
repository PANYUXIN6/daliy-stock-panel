"""四步白盒复盘客观切片提取器（recap_slices.py）单元测试。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.services import market_eye, recap_slices, regulatory_stance
from app.services.evening_report_rules import SELECTION_POLICY_VERSION
from app.services.evening_report_store import EveningReportStore, atomic_json
from app.services.market_mainline import mainline_path
from app.services.recap_slices import SliceDataUnavailableError


def _write_parquet(path: Path, df: pl.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(path)


def _setup_calendar(data_dir: Path, days: list[str]) -> None:
    atomic_json(
        data_dir / "calendar" / "trading_days.json",
        {"days": days, "start": days[0], "end": days[-1]},
    )


def _make_weekdays(end_day: date, count: int) -> list[str]:
    days: list[str] = []
    cur = end_day
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur -= timedelta(days=1)
    return list(reversed(days))


def test_slice_data_unavailable_when_all_three_sources_missing(tmp_path):
    with pytest.raises(SliceDataUnavailableError) as exc_info:
        recap_slices.check_slice_availability(tmp_path, "2026-10-20")
    assert exc_info.value.code == "SLICE_DATA_UNAVAILABLE"


def test_stage1_index_style_with_defensive_sectors_and_index_context(tmp_path):
    days = _make_weekdays(date(2026, 10, 20), 32)
    as_of = days[-1]
    prev_day = days[-2]
    _setup_calendar(tmp_path, days)

    # 写 32 日指数正式日线（含一条应被过滤的 quote_ts 非空盘中行）
    for idx, ds in enumerate(days):
        d = date.fromisoformat(ds)
        sh_close = 3000.0 + idx * 5.0
        cyb_close = 2200.0 - idx * 8.0
        rows = [
            {
                "symbol": "000001.SH", "date": d,
                "open": sh_close - 2.0, "high": sh_close + 5.0,
                "low": sh_close - 5.0, "close": sh_close,
                "volume": 1e8, "amount": 3e11, "quote_ts": None,
            },
            {
                "symbol": "399006.SZ", "date": d,
                "open": cyb_close + 2.0, "high": cyb_close + 6.0,
                "low": cyb_close - 4.0, "close": cyb_close,
                "volume": 8e7, "amount": 2e11, "quote_ts": None,
            },
        ]
        if ds == as_of:
            rows.append({
                "symbol": "000001.SH", "date": d,
                "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0,
                "volume": 1.0, "amount": 1.0, "quote_ts": 1760940000,
            })
        _write_parquet(
            tmp_path / "kline_index_daily" / f"date={ds}" / "part.parquet",
            pl.DataFrame(rows, schema={
                "symbol": pl.String, "date": pl.Date,
                "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
                "volume": pl.Float64, "amount": pl.Float64, "quote_ts": pl.Int64,
            }),
        )

    # 写 ext_hy_ths（含多行业 ';' 和二级 '-' 路径 + ST 股剔除验证）
    _write_parquet(
        tmp_path / "ext_data" / "ext_hy_ths" / "part.parquet",
        pl.DataFrame({
            "symbol": ["600000.SH", "600001.SH", "601088.SH", "000002.SZ"],
            "所属同花顺行业": [
                "银行-股份制银行;金融-银行",
                "银行-城商行",
                "煤炭-煤炭开采",
                "电子-半导体",
            ],
        }),
    )
    _write_parquet(
        tmp_path / "instruments" / "instruments.parquet",
        pl.DataFrame({
            "symbol": ["600000.SH", "600001.SH", "601088.SH", "000002.SZ"],
            "name": ["浦发银行", "*ST银行", "中国神华", "科技股"],
        }),
    )

    for ds, closes, amts in (
        (prev_day, [10.0, 5.0, 20.0, 30.0], [1e8, 2e7, 2e8, 5e8]),
        (as_of, [10.3, 5.5, 20.6, 29.1], [1.2e8, 2.5e7, 2.4e8, 4e8]),
    ):
        d = date.fromisoformat(ds)
        _write_parquet(
            tmp_path / "kline_daily" / f"date={ds}" / "part.parquet",
            pl.DataFrame({
                "symbol": ["600000.SH", "600001.SH", "601088.SH", "000002.SZ", "920001.BJ"],
                "date": [d] * 5,
                **{key: [*closes, 12.0] for key in ("open", "high", "low", "close")},
                "volume": [1e6] * 5, "amount": [*amts, 1e9],
                "quote_ts": [None] * 5,
            }, schema={
                "symbol": pl.String, "date": pl.Date,
                "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
                "volume": pl.Float64, "amount": pl.Float64, "quote_ts": pl.Int64,
            }),
        )

    # 写入收盘盘眼快照（无晚报时阶段 1 照常执行并标 evening_report_available=False）
    snap = {
        "version": "market-eye-v2",
        "trade_date": as_of,
        "slot": "close",
        "breadth": {"state": "weak", "up_pct": 0.32, "total_amount": 7.85e8},
        "sentiment": {"phase": "ebb", "limit_up": 38},
        "style_spread": {
            "as_of": as_of,
            "pools": {"large_cap_20b": {"return_5d": -0.025}},
            "leading_style": "defensive",
        },
        "mainline_branches": [
            {"id": "B1", "name": "算力", "rank": 1, "score": 82.0, "is_persistent": True, "dims": {}}
        ],
    }
    market_eye.save_snapshot(tmp_path, snap)

    data_slice, meta = recap_slices.build_stage_slice(tmp_path, as_of, "index_style")
    assert meta == {"evening_report_available": False, "degraded_without_evening_report": True}
    assert data_slice["evening_report_available"] is False
    assert data_slice["index_context"]["sh_above_ma5"] is True
    assert data_slice["index_context"]["cyb_above_ma5_days_10d"] == 0
    assert data_slice["index_context"]["index_distortion"] is True
    assert data_slice["market_amount"]["today"] == 785_000_000
    assert data_slice["market_amount"]["delta"] == -35_000_000
    assert data_slice["breadth"]["up_pct"] == pytest.approx(0.0032)
    assert "total_amount" not in data_slice["breadth"]
    assert data_slice["market_amount"]["percentile"]["60"] is None
    assert data_slice["indices"]["000001.SH"]["ma"]["20"] == 3107.5
    assert data_slice["indices"]["000001.SH"]["ma"]["55"] is None
    assert data_slice["attack"]["branches"][0]["name"] == "算力"

    by_ind = {row["industry"]: row for row in data_slice["defensive_sectors"]}
    assert set(by_ind) == {"银行", "煤炭"}
    # *ST银行 已被剔除，银行仅计 600000.SH (+3%, 成交额 +20%)
    assert by_ind["银行"]["stock_count"] == 1
    assert by_ind["银行"]["avg_change_pct"] == pytest.approx(0.03, abs=1e-5)
    assert by_ind["银行"]["amount_delta_pct"] == pytest.approx(0.20, abs=1e-5)
    assert by_ind["煤炭"]["avg_change_pct"] == pytest.approx(0.03, abs=1e-5)


def test_stage2_abnormal_ecology_samples_sorted_and_bounded(tmp_path, monkeypatch):
    days = _make_weekdays(date(2026, 10, 20), 12)
    as_of = days[-1]
    ev_day = days[-5]
    _setup_calendar(tmp_path, days)
    market_eye.save_snapshot(tmp_path, {"version": "market-eye-v2", "trade_date": as_of, "slot": "close"})

    fake_stance = {
        "stance": "loose",
        "stance_reasons": ["触严异次日正反馈"],
        "signal_code": "space_breakthrough",
        "signal_summary": "空间打开",
        "abnormal_ecology": {
            "regime": "multi_wave_tolerant",
            "stance_10d": "loose",
            "severe_sample_count": 4,
            "severe_5d_limit_down_rate": 0.0,
            "severe_5d_new_high_rate": 0.75,
            "severe_3d_avg_premium": 0.12,
            "dodge_sample_count": 2,
            "dodge_3d_avg_premium": 0.04,
        },
        "severe_tolerance": {
            "samples": [
                {"symbol": "000001.SZ", "name": "高标甲", "trigger_date": ev_day, "trigger_boards": 5, "t1_close_pct": 0.10, "t1_date": days[-4], "t1_limit_down": False},
                {"symbol": "000002.SZ", "name": "高标乙", "trigger_date": ev_day, "trigger_boards": 5, "t1_close_pct": 0.05, "t1_date": days[-4], "t1_limit_down": False},
            ]
        },
        "pattern_premiums": {
            "dodge_abnormal": {
                "samples": [
                    {"symbol": "300001.SZ", "name": "绕异动丙", "prev_date": ev_day, "date": days[-4], "prev_boards": 3, "close_pct": 0.08, "is_limit_down": False},
                ]
            }
        },
    }
    monkeypatch.setattr(regulatory_stance, "get_regulatory_stance_for_dir", lambda *a, **kw: fake_stance)

    # 写 5 日 enriched 正式行（000002.SZ 成交额更大应排在同为 5 板的 000001.SZ 前面）
    for offset, ds in enumerate(days[-5:]):
        d = date.fromisoformat(ds)
        rows = [
            {"symbol": "000001.SZ", "date": d, "close": 10.0 * (1 + 0.05 * offset), "amount": 5e8, "consecutive_limit_ups": 5 if offset == 0 else 1, "consecutive_limit_downs": 0, "quote_ts": None},
            {"symbol": "000002.SZ", "date": d, "close": 20.0 * (1 + 0.02 * offset), "amount": 9e8, "consecutive_limit_ups": 5 if offset == 0 else 0, "consecutive_limit_downs": 1 if offset == 2 else 0, "quote_ts": None},
            {"symbol": "300001.SZ", "date": d, "close": 15.0 * (1 + 0.04 * offset), "amount": 8e8, "consecutive_limit_ups": 3 if offset == 0 else 0, "consecutive_limit_downs": 0, "quote_ts": None},
        ]
        _write_parquet(
            tmp_path / "kline_daily_enriched" / f"date={ds}" / "part.parquet",
            pl.DataFrame(rows, schema={
                "symbol": pl.String, "date": pl.Date, "close": pl.Float64, "amount": pl.Float64,
                "consecutive_limit_ups": pl.UInt32, "consecutive_limit_downs": pl.UInt32, "quote_ts": pl.Int64,
            }),
        )

    data_slice, _meta = recap_slices.build_stage_slice(tmp_path, as_of, "abnormal_ecology")
    assert data_slice["abnormal_ecology"]["regime"] == "multi_wave_tolerant"
    samples = data_slice["samples"]
    assert [s["symbol"] for s in samples] == ["000002.SZ", "000001.SZ", "300001.SZ"]
    assert samples[0]["t5_limit_down"] is True
    assert samples[1]["t5_limit_down"] is False
    assert samples[1]["t3_pct"] == pytest.approx(0.15, abs=1e-5)


def test_stage3_and_stage4_with_v4_evening_report_and_degraded_fallback(tmp_path):
    days = _make_weekdays(date(2026, 10, 20), 20)
    as_of = days[-1]
    prev_day = days[-2]
    _setup_calendar(tmp_path, days)

    # 写入 mainline_history：AI算力连续 4 天在 Top 5，机器人 2 天
    ml_rows = []
    for ds in days[-4:]:
        ml_rows.append({"date": date.fromisoformat(ds), "kind": "concept", "member": "AI算力", "rank": 1, "score": 90.0, "limit_up_count": 8, "max_boards": 4, "rungs_filled": 3, "ge2_count": 3})
    for ds in days[-2:]:
        ml_rows.append({"date": date.fromisoformat(ds), "kind": "concept", "member": "机器人", "rank": 2, "score": 70.0, "limit_up_count": 5, "max_boards": 2, "rungs_filled": 2, "ge2_count": 1})
    _write_parquet(mainline_path(tmp_path), pl.DataFrame(ml_rows))

    # 写入当日 readiness 概念成分与 D-1/D 涨停 enriched 行
    store = EveningReportStore(tmp_path)
    store.save_readiness(as_of, {
        "complete": True,
        "classifications": [{
            "kind": "concept",
            "memberships": [
                {"symbol": "000001.SZ", "sector_id": "S1", "sector_name": "AI算力"},
                {"symbol": "000002.SZ", "sector_id": "S1", "sector_name": "AI算力"},
                {"symbol": "000001.SZ", "sector_id": "S2", "sector_name": "机器人"},
                {"symbol": "000003.SZ", "sector_id": "S3", "sector_name": "低空经济"},
            ],
        }],
    })
    for ds, lu_map in (
        (prev_day, {"000001.SZ": 2, "000002.SZ": 1, "000003.SZ": 0}),
        (as_of, {"000001.SZ": 3, "000002.SZ": 0, "000003.SZ": 1}),
    ):
        d = date.fromisoformat(ds)
        _write_parquet(
            tmp_path / "kline_daily_enriched" / f"date={ds}" / "part.parquet",
            pl.DataFrame({
                "symbol": list(lu_map.keys()),
                "date": [d] * len(lu_map),
                "close": [10.0, 12.0, 8.0],
                "amount": [8e8, 6e8, 4e8],
                "change_pct": [0.10, -0.05, 0.10],
                "consecutive_limit_ups": list(lu_map.values()),
                "quote_ts": [None, None, None],
            }, schema={
                "symbol": pl.String, "date": pl.Date, "close": pl.Float64, "amount": pl.Float64,
                "change_pct": pl.Float64, "consecutive_limit_ups": pl.UInt32, "quote_ts": pl.Int64,
            }),
        )

    # 先测无晚报的降级路径（仅 mainline_history）
    s3_deg, meta3 = recap_slices.build_stage_slice(tmp_path, as_of, "branch_verdict")
    assert meta3["degraded_without_evening_report"] is True
    assert s3_deg["degraded_without_evening_report"] is True
    assert isinstance(s3_deg["news_catalyst"], dict)
    assert s3_deg["news_catalyst"]["ext_news_enabled"] is False
    assert s3_deg["previous_scorecard"] == {"available": False, "recent_days": []}
    assert all(b["seal_sequence"] is None and b["prev_seal_sequence"] is None for b in s3_deg["top_branches"])
    assert s3_deg["avg_top5_consecutive_days_20d"] == 3.0  # (4 + 2) / 2
    s4_deg, meta4 = recap_slices.build_stage_slice(tmp_path, as_of, "core_expectation")
    assert meta4["degraded_without_evening_report"] is True
    assert s4_deg["stocks"]
    assert all(row["bypass_stalled"] is None and row["beta_pos"] is None for row in s4_deg["stocks"])
    assert all(isinstance(row["recent_5d"], list) and len(row["recent_5d"]) >= 1 for row in s4_deg["stocks"])

    # 发布正式 v4 晚报后再测正常路径
    report_payload = {
        "trade_date": as_of,
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "branches": [
            {"id": "S1", "name": "AI算力", "rank": 1, "score": 92.0, "is_persistent": True, "dims": {"limit_up": 8}, "mid_health": {"mid_big_loss_rate": 0.1}, "rotation_degraded": False},
            {"id": "S2", "name": "机器人", "rank": 2, "score": 76.0, "is_persistent": False, "dims": {"limit_up": 5}, "mid_health": {"mid_big_loss_rate": 0.6}, "rotation_degraded": True},
            {"id": "S3", "name": "低空经济", "rank": 3, "score": 65.0, "is_persistent": False, "dims": {"limit_up": 3}, "mid_health": None, "rotation_degraded": False},
        ],
        "selected": ["000001.SZ"],
        "records": [
            {
                "symbol": "000001.SZ", "name": "算力龙", "selected": True,
                "observation": {
                    "primary_branch": {"id": "S1", "name": "AI算力"},
                    "pool": {"id": "A", "reason_code": None},
                    "niche": {"id": "dragon"},
                    "decision": {"comparison_eligible": True, "comparison_group": "S1:dragon", "rank_within_niche": 1, "steps": []},
                    "eligibility": {"inputs": {}},
                    "data_completeness": {"missing_fields": []},
                    "values": {
                        "effective_identity_score": 88.0, "consecutive_limit_ups": 3,
                        "change_pct": 0.10, "daily_amplitude": 0.08, "close_position": 1.0,
                        "bypass_stalled": False, "beta_pos": 1.4, "beta_neg": 0.6, "asymmetric_weakness": False,
                    },
                    "abnormal_move": {"next_day_headroom": {"status": "known", "headroom_tight": False, "d1_limit_triggers_severe": False, "remaining_pct": 0.18}},
                },
            },
            {
                "symbol": "000002.SZ", "name": "中位股", "selected": False,
                "observation": {
                    "primary_branch": {"id": "S1", "name": "AI算力"},
                    "pool": {"id": "C", "reason_code": "branch_mid_collapse"},
                    "niche": {"id": "relay"},
                    "decision": {"comparison_eligible": True, "comparison_group": "S1:relay", "rank_within_niche": 1, "steps": []},
                    "eligibility": {"inputs": {}},
                    "data_completeness": {"missing_fields": []},
                    "values": {
                        "effective_identity_score": 60.0, "consecutive_limit_ups": 0,
                        "change_pct": -0.05, "daily_amplitude": 0.09, "close_position": 0.2,
                        "bypass_stalled": True, "beta_pos": 0.4, "beta_neg": 1.5, "asymmetric_weakness": True,
                    },
                },
            },
        ],
        "audit": {},
    }
    store.save(as_of, report_payload, {"stock_generation": "g1", "cutoff": "16:00"})

    s3_ok, meta3_ok = recap_slices.build_stage_slice(tmp_path, as_of, "branch_verdict")
    assert meta3_ok == {"evening_report_available": True, "degraded_without_evening_report": False}
    assert isinstance(s3_ok["news_catalyst"], dict)
    assert s3_ok["news_catalyst"]["coverage_status"] == "cached_only"
    assert s3_ok["news_catalyst"]["branches"]["S1"]["status"] == "fetch_unavailable"
    assert s3_ok["previous_scorecard"] == {"available": False, "recent_days": []}
    assert len(s3_ok["branch_mid_collapse"]) == 1
    assert s3_ok["branch_mid_collapse"][0]["symbol"] == "000002.SZ"
    b_map = {b["sector_id"]: b for b in s3_ok["top_branches"]}
    assert b_map["S1"]["today_promotion_rate"] == 0.5  # 2 prev_lu (000001, 000002), 1 promoted (000001)
    assert b_map["S2"]["today_promotion_rate"] == 1.0  # 1 prev_lu (000001), 1 promoted
    assert b_map["S3"]["today_promotion_rate"] is None  # 0 prev_lu -> null

    s4_ok, meta4_ok = recap_slices.build_stage_slice(tmp_path, as_of, "core_expectation")
    assert meta4_ok == {"evening_report_available": True, "degraded_without_evening_report": False}
    assert [s["symbol"] for s in s4_ok["stocks"]] == ["000001.SZ", "000002.SZ"]
    assert set(s4_ok["stocks"][0]["related_branches"]) == {"AI算力", "机器人"}
    assert s4_ok["stocks"][1]["bypass_stalled"] is True
    assert s4_ok["stocks"][1]["asymmetric_weakness"] is True
    assert len(s4_ok["stocks"][0]["recent_5d"]) == 2
    assert s4_ok["stocks"][0]["recent_5d"][-1][0] == as_of
    assert s4_ok["stocks"][0]["recent_5d"][-1][4] == 3


def test_stage2_multi_day_dodge_ranked_in_top10_and_halted_days_return_none(tmp_path, monkeypatch):
    """P2-4 回归：跨多日(非昨日)绕异动样本进入统一排名前十；停牌日严格返回 None，绝不顺延取 T+2/T+4。"""
    days = _make_weekdays(date(2026, 10, 23), 12)
    as_of = days[-1]
    ev_day = days[-6]  # T=days[-6], T+1=days[-5], T+2=days[-4], T+3=days[-3], T+4=days[-2], T+5=days[-1]
    _setup_calendar(tmp_path, days)
    market_eye.save_snapshot(tmp_path, {"version": "market-eye-v2", "trade_date": as_of, "slot": "close"})

    # 10 只严异样本（均为 3 板、低成交额）+ 1 只 D-5 绕异动高标（6 板、高成交额）+ 2 只停牌测试股（5 板、4 板）
    severe_samples = [
        {
            "symbol": f"6001{i:02d}.SH",
            "name": f"普通严异{i}",
            "trigger_date": ev_day,
            "trigger_boards": 3,
            "max_consecutive_limit_ups": 3,
            "amount": 1e8 + i * 1e7,
            "t1_date": days[-5],
            "t1_halted": False,
            "t1_close_pct": 0.02,
            "t1_limit_down": False,
        }
        for i in range(10)
    ]
    # 停牌股 A（5 板）：T+1 停牌（缺行 + trading_status 确认），T+2=+15%, T+3=+30%, T+4=+45%
    severe_samples.append({
        "symbol": "000010.SZ",
        "name": "T1停牌股",
        "trigger_date": ev_day,
        "trigger_boards": 5,
        "max_consecutive_limit_ups": 5,
        "amount": 8e8,
        "t1_date": days[-5],
        "t1_halted": True,
        "t1_close_pct": None,
        "t1_limit_down": False,
    })
    # 停牌股 B（4 板）：T+1=+5%, T+2=+8%, T+3 停牌（缺行），T+4=+25%
    severe_samples.append({
        "symbol": "000011.SZ",
        "name": "T3停牌股",
        "trigger_date": ev_day,
        "trigger_boards": 4,
        "max_consecutive_limit_ups": 4,
        "amount": 7e8,
        "t1_date": days[-5],
        "t1_halted": False,
        "t1_close_pct": 0.05,
        "t1_limit_down": False,
    })

    # D-5（非昨日）绕异动样本，6 连板、9 亿成交额，必须排在统一前十第 1 位；昨日 pattern_premiums 为空
    fake_stance = {
        "stance": "neutral",
        "stance_reasons": [],
        "signal_code": "normal",
        "signal_summary": "",
        "abnormal_ecology": {"regime": "neutral", "stance_10d": "neutral"},
        "severe_tolerance": {"samples": severe_samples},
        "dodge_events": [
            {
                "symbol": "300099.SZ",
                "name": "多日前绕异动龙",
                "event_date": ev_day,
                "max_consecutive_limit_ups": 6,
                "amount": 9e8,
                "t1_date": days[-5],
                "t1_halted": False,
                "t1_close_pct": 0.06,
                "t1_limit_down": False,
            },
            {
                "symbol": "000012.SZ",
                "name": "全停牌绕异动股",
                "event_date": ev_day,
                "max_consecutive_limit_ups": 5,
                "amount": 6e8,
                "t1_date": days[-5],
                "t1_halted": True,
                "t1_close_pct": None,
                "t1_limit_down": False,
            },
        ],
        "pattern_premiums": {"dodge_abnormal": {"samples": []}},
    }
    monkeypatch.setattr(regulatory_stance, "get_regulatory_stance_for_dir", lambda *a, **kw: fake_stance)

    # 写入 trading_status 确认停牌（000010.SZ 在 T+1 停牌；000011.SZ 在 T+3 停牌）
    atomic_json(tmp_path / "trading_status" / f"{days[-5]}.json", [{"symbol": "000010.SZ", "date": days[-5], "confirmed": True}])
    atomic_json(tmp_path / "trading_status" / f"{days[-3]}.json", [{"symbol": "000011.SZ", "date": days[-3], "confirmed": True}])

    # 写入 T..T+5 日 enriched 行
    schema = {
        "symbol": pl.String, "date": pl.Date,
        "open": pl.Float64, "high": pl.Float64, "close": pl.Float64,
        "volume": pl.Float64, "amount": pl.Float64,
        "consecutive_limit_ups": pl.UInt32, "consecutive_limit_downs": pl.UInt32,
        "quote_ts": pl.Int64,
    }
    prices_t1_halt = {0: 10.0, 2: 11.5, 3: 13.0, 4: 14.5, 5: 15.0}  # 缺少 offset=1 (T+1 停牌)
    prices_t3_halt = {0: 20.0, 1: 21.0, 2: 21.6, 4: 25.0, 5: 27.0}  # 缺少 offset=3 (T+3 停牌)
    for offset, ds in enumerate(days[-6:]):
        d = date.fromisoformat(ds)
        rows = [
            {
                "symbol": "300099.SZ", "date": d, "open": 10.0, "high": 10.5,
                "close": 10.0 * (1.0 + 0.06 * offset), "volume": 1e6, "amount": 9e8,
                "consecutive_limit_ups": 6 if offset == 0 else 0, "consecutive_limit_downs": 0,
                "quote_ts": None,
            },
        ]
        if offset == 0:
            rows.append({
                "symbol": "000012.SZ", "date": d, "open": 12.0, "high": 12.0, "close": 12.0,
                "volume": 1e6, "amount": 6e8, "consecutive_limit_ups": 5, "consecutive_limit_downs": 0,
                "quote_ts": None,
            })
        if offset in prices_t1_halt:
            c = prices_t1_halt[offset]
            rows.append({
                "symbol": "000010.SZ", "date": d, "open": c, "high": c, "close": c,
                "volume": 1e6, "amount": 8e8, "consecutive_limit_ups": 5 if offset == 0 else 0,
                "consecutive_limit_downs": 0, "quote_ts": None,
            })
        if offset in prices_t3_halt:
            c = prices_t3_halt[offset]
            rows.append({
                "symbol": "000011.SZ", "date": d, "open": c, "high": c, "close": c,
                "volume": 1e6, "amount": 7e8, "consecutive_limit_ups": 4 if offset == 0 else 0,
                "consecutive_limit_downs": 0, "quote_ts": None,
            })
        for i in range(10):
            rows.append({
                "symbol": f"6001{i:02d}.SH", "date": d, "open": 10.0, "high": 10.2,
                "close": 10.0 * (1.0 + 0.02 * offset), "volume": 5e5, "amount": 1e8 + i * 1e7,
                "consecutive_limit_ups": 3 if offset == 0 else 0, "consecutive_limit_downs": 0,
                "quote_ts": None,
            })
        _write_parquet(tmp_path / "kline_daily_enriched" / f"date={ds}" / "part.parquet", pl.DataFrame(rows, schema=schema))

    data_slice, _ = recap_slices.build_stage_slice(tmp_path, as_of, "abnormal_ecology")
    samples = data_slice["samples"]
    assert len(samples) == 10
    # 前 4 位严格按 max_consecutive_limit_ups 降序、amount 降序排列，非昨日绕异动龙排第 1
    assert [s["symbol"] for s in samples[:4]] == ["300099.SZ", "000010.SZ", "000012.SZ", "000011.SZ"]
    assert samples[0]["kind"] == "dodge_abnormal"
    assert samples[0]["event_date"] == ev_day

    by_sym = {s["symbol"]: s for s in samples}
    # 000010.SZ: T+1 停牌必须返回 None（不得取 T+2 的 +15%）；T+3 严格取 days[-3] 的 +30%（不得顺延取 T+4 的 +45%）
    assert by_sym["000010.SZ"]["t1_pct"] is None
    assert by_sym["000010.SZ"]["t3_pct"] == pytest.approx(0.30, abs=1e-5)
    assert by_sym["000010.SZ"]["t5_limit_down"] is False

    # 000011.SZ: T+1 正常 +5%；T+3 停牌必须返回 None（不得顺延取 T+4 的 +25%）
    assert by_sym["000011.SZ"]["t1_pct"] == pytest.approx(0.05, abs=1e-5)
    assert by_sym["000011.SZ"]["t3_pct"] is None
    assert by_sym["000011.SZ"]["t5_limit_down"] is False

    # 000012.SZ: T+1..T+5 全部停牌/缺行 -> t1/t3/t5_limit_down 均为 None
    assert by_sym["000012.SZ"]["t1_pct"] is None
    assert by_sym["000012.SZ"]["t3_pct"] is None
    assert by_sym["000012.SZ"]["t5_limit_down"] is None


def test_stage4_cross_branch_candidate_included_and_preserves_primary_branch(tmp_path):
    """P2-5 回归：主分支 X 排第 6、关联分支 Y 排第 1 的跨分支核心不得遗漏，且保留原主分支 X 归属。"""
    days = _make_weekdays(date(2026, 10, 20), 5)
    as_of = days[-1]
    _setup_calendar(tmp_path, days)
    store = EveningReportStore(tmp_path)

    def _make_record(sym: str, name: str, score: float, *, related: list[dict] | None = None) -> dict:
        return {
            "symbol": sym,
            "name": name,
            "selected": score >= 90.0,
            "observation": {
                "primary_branch": {"id": "SX", "name": "分支X"},
                "related_branches": related or [],
                "pool": {"id": "A" if score >= 90.0 else "C", "reason_code": None},
                "niche": {"id": "dragon" if score == 100.0 else "relay"},
                "decision": {"comparison_eligible": True, "comparison_group": "SX:relay", "rank_within_niche": 1, "steps": []},
                "eligibility": {"inputs": {}},
                "data_completeness": {"missing_fields": []},
                "values": {
                    "effective_identity_score": score,
                    "amount": 5e8,
                    "consecutive_limit_ups": 2,
                    "change_pct": 0.05,
                    "daily_amplitude": 0.06,
                    "close_position": 0.8,
                },
            },
        }

    records = [
        _make_record("000001.SZ", "X一核", 100.0, related=[{"id": "SZ", "name": "分支Z"}]),
        _make_record("000002.SZ", "X二核", 90.0),
        _make_record("000003.SZ", "X三核", 80.0),
        _make_record("000004.SZ", "X四核", 70.0),
        _make_record("000005.SZ", "X五核", 60.0),
        # 主分支 X 排第 6（score=50），通过 related_branches 归属分支 Y 且在 Y 排第 1
        _make_record("000006.SZ", "跨分支核心", 50.0, related=[{"id": "SY", "name": "分支Y"}]),
    ]
    report_payload = {
        "trade_date": as_of,
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "branches": [
            {"id": "SX", "name": "分支X", "rank": 1, "score": 95.0, "is_persistent": True, "dims": {}},
            {"id": "SY", "name": "分支Y", "rank": 2, "score": 85.0, "is_persistent": False, "dims": {}},
            {"id": "SZ", "name": "分支Z", "rank": 3, "score": 75.0, "is_persistent": False, "dims": {}},
        ],
        "selected": ["000001.SZ", "000002.SZ"],
        "records": records,
        "audit": {},
    }
    store.save(as_of, report_payload, {"stock_generation": "g1", "cutoff": "16:00"})

    s4, meta = recap_slices.build_stage_slice(tmp_path, as_of, "core_expectation")
    assert meta == {"evening_report_available": True, "degraded_without_evening_report": False}
    stocks = s4["stocks"]
    # 预期返回 6 只（含 X 第 6、Y 第 1 的 000006.SZ），而非截断后的 5 只；000001.SZ 跨分支仅去重出现 1 次
    assert [s["symbol"] for s in stocks] == [
        "000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ", "000006.SZ",
    ]
    cross = stocks[-1]
    assert cross["primary_branch_id"] == "SX"
    assert cross["primary_branch_name"] == "分支X"
    assert cross["related_branches"] == ["分支X", "分支Y"]
    assert stocks[0]["related_branches"] == ["分支X", "分支Z"]


def test_stage4_formal_report_never_polluted_by_current_ext_gn_ths_after_readiness_expiry(tmp_path):
    """新增 P2 回归：历史 readiness 过期清理后，正式晚报第四步绝不回退实时 ext_gn_ths 污染历史排名。"""
    from app.services.ext_data import ExtConfigStore
    from app.services.ext_presets import get_preset

    days = _make_weekdays(date(2026, 9, 20), 5)
    as_of = days[-1]
    _setup_calendar(tmp_path, days)
    store = EveningReportStore(tmp_path)

    def _make_record(sym: str, name: str, bid: str, bname: str, score: float) -> dict:
        return {
            "symbol": sym,
            "name": name,
            "selected": score >= 90.0,
            "observation": {
                "primary_branch": {"id": bid, "name": bname},
                "related_branches": [],
                "pool": {"id": "A" if score >= 90.0 else "C", "reason_code": None},
                "niche": {"id": "dragon" if score >= 95.0 else "relay"},
                "decision": {"comparison_eligible": True, "comparison_group": f"{bid}:relay", "rank_within_niche": 1, "steps": []},
                "eligibility": {"inputs": {}},
                "data_completeness": {"missing_fields": []},
                "values": {
                    "effective_identity_score": score,
                    "amount": 5e8,
                    "consecutive_limit_ups": 2,
                    "change_pct": 0.05,
                    "daily_amplitude": 0.06,
                    "close_position": 0.8,
                },
            },
        }

    x_syms = [f"00000{i}.SZ" for i in range(1, 6)]
    y_syms = [f"00001{i}.SZ" for i in range(1, 6)]
    records = [
        *[_make_record(s, f"X{idx}", "SX", "分支X", 100.0 - idx * 5.0) for idx, s in enumerate(x_syms)],
        *[_make_record(s, f"Y{idx}", "SY", "分支Y", 90.0 - idx * 10.0) for idx, s in enumerate(y_syms)],
    ]
    report_payload = {
        "trade_date": as_of,
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "branches": [
            {"id": "SX", "name": "分支X", "rank": 1, "score": 95.0, "is_persistent": True, "dims": {}},
            {"id": "SY", "name": "分支Y", "rank": 2, "score": 85.0, "is_persistent": False, "dims": {}},
        ],
        "selected": [x_syms[0], y_syms[0]],
        "records": records,
        "audit": {},
    }
    store.save(as_of, report_payload, {"stock_generation": "g1", "cutoff": "16:00"})

    # 当日冻结 readiness：X 仅属分支X，Y 仅属分支Y
    store.save_readiness(as_of, {
        "complete": True,
        "classifications": [{
            "kind": "concept",
            "memberships": [
                *[{"symbol": s, "sector_id": "SX", "sector_name": "分支X"} for s in x_syms],
                *[{"symbol": s, "sector_id": "SY", "sector_name": "分支Y"} for s in y_syms],
            ],
        }],
    })

    # 当前实时 ext_gn_ths 给高辨识度股 X0(score=100) 新增了未来跨分支标签「分支Y」
    ExtConfigStore(tmp_path).upsert(get_preset("ext_gn_ths"))
    _write_parquet(
        tmp_path / "ext_data" / "ext_gn_ths" / "snapshot.parquet",
        pl.DataFrame({
            "symbol": [*x_syms, *y_syms],
            "股票代码": [*x_syms, *y_syms],
            "所属概念": ["分支X;分支Y", *["分支X"] * 4, *["分支Y"] * 5],
        }),
    )

    s4_with_readiness, _ = recap_slices.build_stage_slice(tmp_path, as_of, "core_expectation")
    syms_with_readiness = [s["symbol"] for s in s4_with_readiness["stocks"]]
    assert syms_with_readiness == [*x_syms, *y_syms]
    assert len(syms_with_readiness) == 10

    # 模拟 30 天过期清理 readiness 文件
    (store.root / "ready" / f"{as_of}.json").unlink()
    assert store.readiness(as_of) is None
    # 严格点时读取绝不回退顶层最新 ext_gn_ths 快照
    pit_by_branch, _ = recap_slices._load_concept_memberships(tmp_path, as_of)
    assert pit_by_branch == {}

    # 正式晚报第四步禁用实时回退：X0 绝不挤掉 Y 第 5 名，名单与就绪记录存在时完全一致（均为 10 只）
    s4_after_expiry, _ = recap_slices.build_stage_slice(tmp_path, as_of, "core_expectation")
    assert s4_after_expiry["stocks"] == s4_with_readiness["stocks"]
    assert [s["symbol"] for s in s4_after_expiry["stocks"]] == [*x_syms, *y_syms]
    assert y_syms[-1] in [s["symbol"] for s in s4_after_expiry["stocks"]]
    assert s4_after_expiry["stocks"][0]["related_branches"] == ["分支X"]


def test_resolve_default_as_of_aligns_three_sources_and_ignores_invalid_or_future_files(tmp_path, monkeypatch):
    """P2-7 边界回归：26 日有晚报、27 日仅写入概念 mainline_history（无盘眼/晚报）、周六 28 日返回 27 日，并忽略非法/未来/损坏文件。"""
    monkeypatch.setattr(recap_slices, "cn_today", lambda: date(2026, 11, 28))
    _setup_calendar(tmp_path, ["2026-11-25", "2026-11-26", "2026-11-27"])

    store = EveningReportStore(tmp_path)
    store.save(
        "2026-11-26",
        {"trade_date": "2026-11-26", "selection_policy_version": SELECTION_POLICY_VERSION, "branches": [], "records": [], "selected": [], "audit": {}},
        {"stock_generation": "g1", "cutoff": "16:00"},
    )
    # 写入 mainline_history：27 日概念主线 + 28 日仅行业主线（不得误计入）+ 30 日未来概念主线（不得误计入）
    _write_parquet(
        mainline_path(tmp_path),
        pl.DataFrame([
            {"date": date(2026, 11, 27), "kind": "concept", "member": "AI算力", "rank": 1, "score": 90.0},
            {"date": date(2026, 11, 28), "kind": "industry", "member": "银行", "rank": 1, "score": 80.0},
            {"date": date(2026, 11, 30), "kind": "concept", "member": "未来题材", "rank": 1, "score": 99.0},
        ]),
    )
    # 混入非法文件名、未来日期盘眼、以及损坏 JSON 的 28 日盘眼，均必须被忽略
    eye_dir = tmp_path / "market_eye" / "slot=close"
    eye_dir.mkdir(parents=True, exist_ok=True)
    (eye_dir / "date=2026-11-99.json").write_text('{"trade_date":"2026-11-99"}', encoding="utf-8")
    (eye_dir / "date=2026-11-27-extra.json").write_text('{"trade_date":"2026-11-27"}', encoding="utf-8")
    (eye_dir / "date=2026-11-30.json").write_text('{"trade_date":"2026-11-30"}', encoding="utf-8")
    (eye_dir / "date=2026-11-28.json").write_text("{corrupt-json", encoding="utf-8")

    assert recap_slices.resolve_default_as_of(tmp_path) == "2026-11-27"
    meta = recap_slices.check_slice_availability(tmp_path, "2026-11-27")
    assert meta == {"evening_report_available": False, "degraded_without_evening_report": True}


def test_stage3_seal_sequence_and_previous_scorecard_cold_start_and_settled(tmp_path):
    from app.services import limit_up_micro, recap_scorecard

    days = _make_weekdays(date(2026, 10, 20), 6)
    as_of, prev_day = days[-1], days[-2]
    _setup_calendar(tmp_path, days)

    store = EveningReportStore(tmp_path)
    store.save_readiness(as_of, {
        "complete": True,
        "classifications": [{
            "kind": "concept",
            "memberships": [
                *[{"symbol": f"00000{i}.SZ", "sector_id": "S1", "sector_name": "AI算力"} for i in range(1, 8)],
                {"symbol": "000010.SZ", "sector_id": "S2", "sector_name": "机器人"},
            ],
        }],
    })
    store.save(as_of, {
        "trade_date": as_of,
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "branches": [
            {"id": "S1", "name": "AI算力", "rank": 1, "score": 90.0, "is_persistent": True, "dims": {}, "mid_health": {"mid_big_loss_rate": 0.1}},
            {"id": "S2", "name": "机器人", "rank": 2, "score": 70.0, "is_persistent": False, "dims": {}, "mid_health": {"mid_big_loss_rate": 0.2}},
        ],
        "selected": ["000001.SZ"],
        "records": [],
        "audit": {},
    }, {"stock_generation": "g1", "cutoff": "16:00"})

    _write_parquet(
        tmp_path / "instruments" / "instruments.parquet",
        pl.DataFrame({
            "symbol": [f"00000{i}.SZ" for i in range(1, 8)] + ["000010.SZ"],
            "name": [f"算力股{i}" for i in range(1, 8)] + ["机器股10"],
        }),
    )

    # 当日 limit_up_micro 分区存在：S1 有 7 只封板股（验证按 first_seal_time 升序截断前 6），S2 无封板股（应为 []）
    times = ["09:45", "09:31", "10:15", "09:35", "11:00", "09:50", "13:05"]
    _write_parquet(
        limit_up_micro.micro_path(tmp_path, as_of),
        pl.DataFrame([
            {
                "symbol": f"00000{i}.SZ",
                "trade_date": as_of,
                "first_seal_time": times[i - 1],
                "open_board_count": 1 if i == 1 else 0,
            }
            for i in range(1, 8)
        ]),
    )
    # 写入当日 enriched（含 signal_broken_limit_up，标记 000001.SZ 炸板）
    _write_parquet(
        tmp_path / "kline_daily_enriched" / f"date={as_of}" / "part.parquet",
        pl.DataFrame({
            "symbol": [f"00000{i}.SZ" for i in range(1, 8)],
            "date": [date.fromisoformat(as_of)] * 7,
            "close": [10.0] * 7,
            "amount": [5e8] * 7,
            "consecutive_limit_ups": [0, 1, 1, 1, 1, 1, 1],
            "signal_broken_limit_up": [True, False, False, False, False, False, False],
            "quote_ts": [None] * 7,
        }),
    )

    # 损坏 scorecard.json 时优雅降级
    sc_path = recap_scorecard.scorecard_path(tmp_path)
    sc_path.parent.mkdir(parents=True, exist_ok=True)
    sc_path.write_text("{corrupt", encoding="utf-8")

    s3, _ = recap_slices.build_stage_slice(tmp_path, as_of, "branch_verdict")
    assert s3["previous_scorecard"] == {"available": False, "recent_days": []}
    b_map = {b["sector_id"]: b for b in s3["top_branches"]}
    assert b_map["S1"]["prev_seal_sequence"] is None  # 前日无分区 -> None
    assert b_map["S2"]["seal_sequence"] == []  # 当日分区存在但分支无封板 -> []
    seq = b_map["S1"]["seal_sequence"]
    assert len(seq) == 6
    assert [x["first_seal_time"] for x in seq] == ["09:31", "09:35", "09:45", "09:50", "10:15", "11:00"]
    assert seq[0]["name"] == "算力股2"
    broken_row = next(x for x in seq if x["symbol"] == "000001.SZ")
    assert broken_row["is_broken"] is True and broken_row["open_board_count"] == 1

    # 写入有效 scorecard.json（4 个历史日：1 个 pending 不入，3 个已核销按最近 3 日回注；当日不入）
    atomic_json(sc_path, {
        "version": recap_scorecard.SCORECARD_VERSION,
        "updated_at": "2026-10-20T16:00:00+08:00",
        "days": {
            days[0]: {"d1_due_date": days[1], "d3_due_date": days[3], "cited_memories": {}, "stages": {"index_style": {"verdict": "bullish", "verdict_tag": "偏多", "d1": "hit", "d3": "hit"}, "abnormal_ecology": None, "branch_verdict": [], "core_expectation": []}},
            days[1]: {"d1_due_date": days[2], "d3_due_date": days[4], "cited_memories": {}, "stages": {"index_style": {"verdict": "defensive_bearish", "verdict_tag": "防御", "d1": "miss", "d3": "neutral"}, "abnormal_ecology": None, "branch_verdict": [], "core_expectation": []}},
            days[2]: {"d1_due_date": days[3], "d3_due_date": days[5], "cited_memories": {}, "stages": {"index_style": {"verdict": "bullish", "verdict_tag": "多头", "d1": "hit", "d3": "pending"}, "abnormal_ecology": None, "branch_verdict": [], "core_expectation": []}},
            days[3]: {"d1_due_date": days[4], "d3_due_date": "", "cited_memories": {}, "stages": {"index_style": {"verdict": "range_structural", "verdict_tag": "震荡", "d1": "hit", "d3": "pending"}, "abnormal_ecology": None, "branch_verdict": [], "core_expectation": []}},
            prev_day: {"d1_due_date": as_of, "d3_due_date": "", "cited_memories": {}, "stages": {"index_style": {"verdict": "bullish", "verdict_tag": "待核销", "d1": "pending", "d3": "pending"}, "abnormal_ecology": None, "branch_verdict": [], "core_expectation": []}},
            as_of: {"d1_due_date": "", "d3_due_date": "", "cited_memories": {}, "stages": {"index_style": {"verdict": "bullish", "verdict_tag": "当日", "d1": "hit", "d3": "pending"}, "abnormal_ecology": None, "branch_verdict": [], "core_expectation": []}},
        },
        "memory_stats": {},
    })
    s3_with_sc, _ = recap_slices.build_stage_slice(tmp_path, as_of, "branch_verdict")
    prev_sc = s3_with_sc["previous_scorecard"]
    assert prev_sc["available"] is True
    assert [d["recap_date"] for d in prev_sc["recent_days"]] == [days[3], days[2], days[1]]


def test_stage3_pit_seal_sequences_never_leak_future_or_latest_constituents(tmp_path):
    """P1 #6 回归：无 readiness 时严格按 PIT(date<=D / date<=D-1) 读成分，绝不泄最新快照或以 D 代 D-1。"""
    from app.services import limit_up_micro

    days = ["2026-10-16", "2026-10-19", "2026-10-20"]
    d_pre, d19, d20 = days
    _setup_calendar(tmp_path, days)

    # 写入 mainline_history 使三日均可构建 Stage 3 切片（无 readiness 文件）
    _write_parquet(
        mainline_path(tmp_path),
        pl.DataFrame([
            {"date": date.fromisoformat(ds), "kind": "concept", "member": "AI算力", "rank": 1, "score": 90.0}
            for ds in days
        ]),
    )
    # 仅写 10-19 PIT(600001.SH) 与 10-20 PIT(600001.SH + 600002.SH)，以及顶层最新快照(多出 600003.SH)
    _write_parquet(
        tmp_path / "ext_data" / "ext_gn_ths" / "timeseries" / f"date={d19}" / "part.parquet",
        pl.DataFrame({"symbol": ["600001.SH"], "所属概念": ["AI算力"]}),
    )
    _write_parquet(
        tmp_path / "ext_data" / "ext_gn_ths" / "timeseries" / f"date={d20}" / "part.parquet",
        pl.DataFrame({"symbol": ["600001.SH", "600002.SH"], "所属概念": ["AI算力", "AI算力"]}),
    )
    _write_parquet(
        tmp_path / "ext_data" / "ext_gn_ths" / "snapshot.parquet",
        pl.DataFrame({"symbol": ["600001.SH", "600002.SH", "600003.SH"], "所属概念": ["AI算力", "AI算力", "AI算力"]}),
    )

    for ds in days:
        _write_parquet(
            limit_up_micro.micro_path(tmp_path, ds),
            pl.DataFrame([
                {"symbol": "600001.SH", "trade_date": ds, "first_seal_time": "09:35", "open_board_count": 0},
                {"symbol": "600002.SH", "trade_date": ds, "first_seal_time": "10:00", "open_board_count": 0},
                {"symbol": "600003.SH", "trade_date": ds, "first_seal_time": "09:30", "open_board_count": 0},
            ]),
        )

    # 重跑 10-19：seal_sequence 仅含 10-19 PIT 的 600001.SH；10-16 无 PIT -> prev_seal_sequence 必为 None
    s3_19, _ = recap_slices.build_stage_slice(tmp_path, d19, "branch_verdict")
    b19 = s3_19["top_branches"][0]
    assert [x["symbol"] for x in b19["seal_sequence"]] == ["600001.SH"]
    assert b19["prev_seal_sequence"] is None

    # 重跑 10-20：seal_sequence 含 10-20 PIT 的 600001+600002（无顶层 600003）；prev_seal_sequence 严格仅含 10-19 PIT 的 600001
    s3_20, _ = recap_slices.build_stage_slice(tmp_path, d20, "branch_verdict")
    b20 = s3_20["top_branches"][0]
    assert [x["symbol"] for x in b20["seal_sequence"]] == ["600001.SH", "600002.SH"]
    assert [x["symbol"] for x in b20["prev_seal_sequence"]] == ["600001.SH"]

    # 重跑 10-16（无 <=10-16 的 PIT，即使顶层 snapshot 与 micro 均存在）：显式降级为 None
    s3_pre, _ = recap_slices.build_stage_slice(tmp_path, d_pre, "branch_verdict")
    b_pre = s3_pre["top_branches"][0]
    assert b_pre["seal_sequence"] is None
    assert b_pre["prev_seal_sequence"] is None


def test_stage4_halted_stock_produces_4_day_trajectory_and_degrades_m06(tmp_path):
    """P2 #11 端到端回归：核心股 5 日内停牌 1 日（含 trading_status 停牌记录）-> recent_5d 仅 4 行 -> M06 降级。"""
    from app.services import recap_memories

    days = _make_weekdays(date(2026, 10, 20), 6)
    as_of = days[-1]
    halted_day = days[-3]
    _setup_calendar(tmp_path, days)

    store = EveningReportStore(tmp_path)
    store.save_readiness(as_of, {
        "complete": True,
        "classifications": [{
            "kind": "concept",
            "memberships": [{"symbol": "000001.SZ", "sector_id": "S1", "sector_name": "AI算力"}],
        }],
    })
    store.save(as_of, {
        "trade_date": as_of,
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "branches": [{"id": "S1", "name": "AI算力", "rank": 1, "score": 90.0}],
        "selected": ["000001.SZ"],
        "records": [{
            "symbol": "000001.SZ",
            "name": "算力龙",
            "selected": True,
            "observation": {
                "primary_branch": {"id": "S1", "name": "AI算力"},
                "pool": {"id": "A", "reason_code": None},
                "niche": {"id": "dragon"},
                "decision": {"comparison_eligible": True, "comparison_group": "S1:dragon", "rank_within_niche": 1, "steps": []},
                "eligibility": {"inputs": {}},
                "data_completeness": {"missing_fields": []},
                "values": {"effective_identity_score": 90.0, "amount": 5e8, "beta_pos": 1.2, "beta_neg": 0.7},
                "abnormal_move": {"next_day_headroom": {"status": "known", "severe_headroom_pct": 0.15}},
            },
        }],
        "audit": {},
    }, {"stock_generation": "g1", "cutoff": "16:00"})

    # 写入全部 6 日 enriched，但在 halted_day 标记确认停牌
    atomic_json(tmp_path / "trading_status" / f"{halted_day}.json", [{"symbol": "000001.SZ", "date": halted_day, "confirmed": True}])
    for ds in days:
        _write_parquet(
            tmp_path / "kline_daily_enriched" / f"date={ds}" / "part.parquet",
            pl.DataFrame({
                "symbol": ["000001.SZ"],
                "date": [date.fromisoformat(ds)],
                "open": [10.0], "high": [10.5], "low": [9.8], "close": [10.2],
                "volume": [1e6], "amount": [5e8], "change_pct": [0.02],
                "consecutive_limit_ups": [0], "quote_ts": [None],
            }, schema={
                "symbol": pl.String, "date": pl.Date,
                "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
                "volume": pl.Float64, "amount": pl.Float64, "change_pct": pl.Float64,
                "consecutive_limit_ups": pl.UInt32, "quote_ts": pl.Int64,
            }),
        )

    s4, _ = recap_slices.build_stage_slice(tmp_path, as_of, "core_expectation")
    assert len(s4["stocks"][0]["recent_5d"]) == 4
    assert recap_memories.DATA_FACT_REGISTRY["core_5d_trajectory_ready"].check(s4) is False
    inj, _ = recap_memories.select_stage_memories("core_expectation", s4, data_dir=tmp_path)
    m06 = next(c for c in inj if c["id"] == "M06")
    assert m06["injection_status"] == "degraded"
    assert "核心股近5日量价轨迹" in m06["missing_data"]
