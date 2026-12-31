"""Recap Scorecard 零 LLM 客观核销台账、不可变冻结与 d3 终局记忆卡胜率测试。"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import polars as pl

from app.services import recap_pipeline, recap_scorecard
from app.services.evening_report_store import EveningReportStore, atomic_json


def _setup_cal(data_dir: Path, days: list[str]) -> None:
    atomic_json(
        data_dir / "calendar" / "trading_days.json",
        {"days": days, "start": days[0], "end": days[-1]},
    )


def _write_index_day(data_dir: Path, ds: str, sh_close: float, sh_low: float, cyb_close: float) -> None:
    d = date.fromisoformat(ds)
    p = data_dir / "kline_index_daily" / f"date={ds}" / "part.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame([
        {"symbol": "000001.SH", "date": d, "open": sh_close, "high": sh_close + 5, "low": sh_low, "close": sh_close, "volume": 1e8, "amount": 3e11, "quote_ts": None},
        {"symbol": "399006.SZ", "date": d, "open": cyb_close, "high": cyb_close + 5, "low": cyb_close - 5, "close": cyb_close, "volume": 1e8, "amount": 2e11, "quote_ts": None},
    ], schema={
        "symbol": pl.String, "date": pl.Date, "open": pl.Float64, "high": pl.Float64,
        "low": pl.Float64, "close": pl.Float64, "volume": pl.Float64, "amount": pl.Float64, "quote_ts": pl.Int64,
    }).write_parquet(p)


def _write_enriched_day(data_dir: Path, ds: str, rows: list[dict]) -> None:
    d = date.fromisoformat(ds)
    p = data_dir / "kline_daily_enriched" / f"date={ds}" / "part.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    norm = [
        {
            "symbol": r["symbol"],
            "date": d,
            "open": float(r.get("open", r["close"])),
            "high": float(r.get("high", r["close"])),
            "close": float(r["close"]),
            "volume": float(r.get("volume", 1e6)),
            "amount": float(r.get("amount", 1e8)),
            "consecutive_limit_ups": int(r.get("boards", 0)),
            "consecutive_limit_downs": int(r.get("ld_boards", 0)),
            "signal_limit_up": bool(r.get("lu", r.get("boards", 0) >= 1)),
            "signal_limit_down": bool(r.get("ld", r.get("ld_boards", 0) >= 1)),
            "quote_ts": None,
        }
        for r in rows
    ]
    pl.DataFrame(norm, schema={
        "symbol": pl.String, "date": pl.Date, "open": pl.Float64, "high": pl.Float64,
        "close": pl.Float64, "volume": pl.Float64, "amount": pl.Float64,
        "consecutive_limit_ups": pl.UInt32, "consecutive_limit_downs": pl.UInt32,
        "signal_limit_up": pl.Boolean, "signal_limit_down": pl.Boolean, "quote_ts": pl.Int64,
    }).write_parquet(p)


def _write_archive(data_dir: Path, day: str, stages: dict) -> None:
    path = recap_pipeline.archive_path(data_dir, day)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": recap_pipeline.PIPELINE_VERSION,
        "as_of": day,
        "status": "completed",
        "updated_at": f"{day}T16:10:00+08:00",
        "evening_report_available": True,
        "degraded_without_evening_report": False,
        "stages": stages,
    }, ensure_ascii=False), encoding="utf-8")


def test_all_four_stages_verdict_rules_halts_st_and_miss_priority(tmp_path):
    days = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"]
    d0, d1, d2, d3 = days
    _setup_cal(tmp_path, days)

    # ST 股 600999.SH 必须被排除出全 A 与分支收益
    inst_p = tmp_path / "instruments" / "instruments.parquet"
    inst_p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ", "600999.SH"],
        "name": ["主线龙", "主线二", "伪分支甲", "跟风股", "停牌股", "*ST干扰"],
    }).write_parquet(inst_p)

    # 冻结 D0 概念成分：S1={000001, 000002}, S2={000003, 000004}
    EveningReportStore(tmp_path).save_readiness(d0, {
        "complete": True,
        "classifications": [{
            "kind": "concept",
            "memberships": [
                {"symbol": "000001.SZ", "sector_id": "S1", "sector_name": "AI算力"},
                {"symbol": "000002.SZ", "sector_id": "S1", "sector_name": "AI算力"},
                {"symbol": "000003.SZ", "sector_id": "S2", "sector_name": "伪热点"},
                {"symbol": "000004.SZ", "sector_id": "S2", "sector_name": "伪热点"},
            ],
        }],
    })
    # 000005.SZ 在 D1 全天停牌
    atomic_json(tmp_path / "trading_status" / f"{d1}.json", [{"symbol": "000005.SZ", "date": d1, "confirmed": True}])

    # 指数：D0=3000/2000; D1=+1% (bullish hit), D3=+2% (bullish hit)
    _write_index_day(tmp_path, d0, 3000.0, 2990.0, 2000.0)
    _write_index_day(tmp_path, d1, 3030.0, 3000.0, 2020.0)
    _write_index_day(tmp_path, d2, 3045.0, 3010.0, 2030.0)
    _write_index_day(tmp_path, d3, 3060.0, 3020.0, 2040.0)

    # 股票：
    # S1 (000001, 000002): D0 3板/1板 -> D1 均涨停 (+10%) -> 真主线扩张 d1=hit, d3=hit
    # S2 (000003, 000004): D0 0板/0板 -> D1 000003 跌 -1%, 000004 跌 -11% (均值 -6%):
    #   S2 均值 -6% <= 全 A -> 主线证伪降级轮动 d1=hit;
    #   第 4 步 000003.SZ 为 negative_warning：虽 ret_1d=-1%<0，但相对主分支 S2(-6%) 超额 +5% >= +4% -> miss 优先短路！
    #   000001.SZ 为 positive_karwei：+10% 且跑赢 S1? 同分支两股均 +10% 超额=0 -> neutral；改 000002 +8% 令 000001 超额 +1% -> hit
    #   000005.SZ 在 D1 停牌 -> 必判 neutral
    _write_enriched_day(tmp_path, d0, [
        {"symbol": "000001.SZ", "close": 10.0, "boards": 3},
        {"symbol": "000002.SZ", "close": 10.0, "boards": 1},
        {"symbol": "000003.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000004.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000005.SZ", "close": 10.0, "boards": 2},
        {"symbol": "600999.SH", "close": 10.0, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d1, [
        {"symbol": "000001.SZ", "close": 11.0, "boards": 4, "lu": True},
        {"symbol": "000002.SZ", "close": 10.8, "boards": 2, "lu": True},
        {"symbol": "000003.SZ", "close": 9.9, "boards": 0},
        {"symbol": "000004.SZ", "close": 8.9, "boards": 0},
        {"symbol": "600999.SH", "close": 5.0, "boards": 0},  # ST 暴跌不得拉低全 A
    ])
    _write_enriched_day(tmp_path, d2, [
        {"symbol": "000001.SZ", "close": 11.5, "boards": 0},
        {"symbol": "000002.SZ", "close": 11.0, "boards": 0},
        {"symbol": "000003.SZ", "close": 9.6, "boards": 0},
        {"symbol": "000004.SZ", "close": 8.8, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d3, [
        {"symbol": "000001.SZ", "close": 12.0, "boards": 0},
        {"symbol": "000002.SZ", "close": 11.2, "boards": 0},
        {"symbol": "000003.SZ", "close": 9.2, "boards": 0},
        {"symbol": "000004.SZ", "close": 8.6, "boards": 0},
    ])

    _write_archive(tmp_path, d0, {
        "index_style": {
            "status": "done",
            "injected_memories_snapshot": [{"id": "M01", "revision": 1}],
            "output": {"stage": "index_style", "direction_bias": "bullish", "verdict_tag": "共振偏多", "summary_80c": "偏多", "cited_memory_ids": ["M01"]},
        },
        "abnormal_ecology": {
            "status": "done",
            "data_slice": {"samples": [{"symbol": "000001.SZ", "kind": "severe", "event_date": d0}]},
            "injected_memories_snapshot": [{"id": "M04", "revision": 1}],
            "output": {"stage": "abnormal_ecology", "regime_preference": "multi_wave", "benchmark_symbols": ["000001.SZ"], "verdict_tag": "多波宽松", "summary_80c": "多波", "cited_memory_ids": ["M04"]},
        },
        "branch_verdict": {
            "status": "done",
            "data_slice": {"top_branches": [{"sector_id": "S1", "sector_name": "AI算力"}, {"sector_id": "S2", "sector_name": "伪热点"}]},
            "injected_memories_snapshot": [{"id": "M05", "revision": 1}],
            "output": {
                "stage": "branch_verdict", "verdict_tag": "主线分化", "summary_80c": "分化", "cited_memory_ids": ["M05"],
                "branch_verdicts": [
                    {"sector_id": "S1", "sector_name": "AI算力", "tag": "真主线扩张", "reason": "强"},
                    {"sector_id": "S2", "sector_name": "伪热点", "tag": "主线证伪降级轮动", "reason": "弱"},
                ],
            },
        },
        "core_expectation": {
            "status": "done",
            "data_slice": {
                "stocks": [
                    {"symbol": "000001.SZ", "primary_branch_id": "S1", "primary_branch_name": "AI算力"},
                    {"symbol": "000003.SZ", "primary_branch_id": "S2", "primary_branch_name": "伪热点"},
                    {"symbol": "000005.SZ", "primary_branch_id": "S1", "primary_branch_name": "AI算力"},
                ]
            },
            "injected_memories_snapshot": [{"id": "M06", "revision": 1}],
            "output": {
                "stage": "core_expectation", "verdict_tag": "核心检验", "summary_80c": "检验", "cited_memory_ids": ["M06"],
                "stock_warnings": [
                    {"symbol": "000001.SZ", "name": "主线龙", "polarity": "positive_karwei", "tag": "弱转强卡位", "reason": "强"},
                    {"symbol": "000003.SZ", "name": "伪分支甲", "polarity": "negative_warning", "tag": "走弱警示", "reason": "弱"},
                    {"symbol": "000005.SZ", "name": "停牌股", "polarity": "negative_warning", "tag": "停牌观察", "reason": "停"},
                ],
            },
        },
    })

    sc = recap_scorecard.sync_scorecard(tmp_path, d3)
    assert sc["version"] == "recap-scorecard-v1"
    day_rec = sc["days"][d0]
    assert day_rec["d1_due_date"] == d1 and day_rec["d3_due_date"] == d3
    assert day_rec["stages"]["index_style"]["d1"] == "hit"
    assert day_rec["stages"]["index_style"]["d3"] == "hit"
    assert day_rec["stages"]["abnormal_ecology"]["d1"] == "hit"
    assert day_rec["stages"]["abnormal_ecology"]["d3"] == "hit"
    bvs = {b["sector_id"]: b for b in day_rec["stages"]["branch_verdict"]}
    assert bvs["S1"]["d1"] == "hit" and bvs["S1"]["d3"] == "hit"
    assert bvs["S2"]["d1"] == "hit" and bvs["S2"]["d3"] == "hit"
    cws = {c["symbol"]: c for c in day_rec["stages"]["core_expectation"]}
    assert cws["000001.SZ"]["d1"] == "hit"
    assert cws["000003.SZ"]["d1"] == "miss"  # 分支 -6%、个股 -1% -> 超额 +5% >= +4% -> miss 优先
    assert cws["000005.SZ"]["d1"] == "neutral"  # D+1 停牌必判 neutral
    # Stage 4: 1 hit vs 1 miss + 1 neutral -> 单日平局 neutral
    assert sc["memory_stats"]["M06@r1"]["neutrals"] == 1
    assert sc["memory_stats"]["M06@r1"]["decided_days"] == 0
    assert sc["memory_stats"]["M06@r1"]["hit_rate"] is None
    assert sc["memory_stats"]["M01@r1"]["hit_rate"] == 1.0


def test_immutable_freeze_and_d3_terminal_memory_stats_idempotency(tmp_path):
    days = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"]
    d0, d1, d2, d3 = days
    _setup_cal(tmp_path, days)

    # D0->D1: +1% (bullish hit); D0->D3: +0.2% 且未破 sh_low*0.99 -> bullish d3=neutral
    _write_index_day(tmp_path, d0, 3000.0, 2990.0, 2000.0)
    _write_index_day(tmp_path, d1, 3030.0, 3000.0, 2020.0)
    _write_index_day(tmp_path, d2, 3010.0, 2995.0, 2005.0)
    _write_index_day(tmp_path, d3, 3006.0, 2995.0, 2004.0)

    # 1) D0 当日全 pending：先写入 defensive_bearish + M02，再同日重跑改为 bullish + M01 -> 允许更新
    _write_archive(tmp_path, d0, {
        "index_style": {
            "status": "done",
            "injected_memories_snapshot": [{"id": "M02", "revision": 1}],
            "output": {"stage": "index_style", "direction_bias": "defensive_bearish", "verdict_tag": "防御", "summary_80c": "防御", "cited_memory_ids": ["M02"]},
        },
    })
    sc0a = recap_scorecard.sync_scorecard(tmp_path, d0)
    assert sc0a["days"][d0]["stages"]["index_style"]["verdict"] == "defensive_bearish"
    assert sc0a["days"][d0]["stages"]["index_style"]["d1"] == "pending"

    _write_archive(tmp_path, d0, {
        "index_style": {
            "status": "done",
            "injected_memories_snapshot": [{"id": "M01", "revision": 2}],
            "output": {"stage": "index_style", "direction_bias": "bullish", "verdict_tag": "偏多", "summary_80c": "偏多", "cited_memory_ids": ["M01"]},
        },
    })
    sc0b = recap_scorecard.sync_scorecard(tmp_path, d0)
    assert sc0b["days"][d0]["stages"]["index_style"]["verdict"] == "bullish"
    assert sc0b["days"][d0]["cited_memories"]["index_style"] == [{"card_id": "M01", "revision": 2}]

    # 2) D1 到期核销：d1=hit, d3=pending -> 过渡期 memory_stats 暂计 M01@r2 hit=1
    sc1 = recap_scorecard.sync_scorecard(tmp_path, d1)
    assert sc1["days"][d0]["stages"]["index_style"]["d1"] == "hit"
    assert sc1["days"][d0]["stages"]["index_style"]["d3"] == "pending"
    assert sc1["memory_stats"]["M01@r2"] == {
        "card_id": "M01", "revision": 2, "evaluated_days": 1, "decided_days": 1,
        "hits": 1, "misses": 0, "neutrals": 0, "hit_rate": 1.0,
    }

    # 3) 事后历史重跑篡改 D0 归档为 defensive_bearish + M03 -> 不可变冻结必须阻止覆写！
    _write_archive(tmp_path, d0, {
        "index_style": {
            "status": "done",
            "injected_memories_snapshot": [{"id": "M03", "revision": 1}],
            "output": {"stage": "index_style", "direction_bias": "defensive_bearish", "verdict_tag": "事后改口", "summary_80c": "改口", "cited_memory_ids": ["M03"]},
        },
    })
    sc3 = recap_scorecard.sync_scorecard(tmp_path, d3)
    s1_final = sc3["days"][d0]["stages"]["index_style"]
    assert s1_final["verdict"] == "bullish"
    assert s1_final["verdict_tag"] == "偏多"
    assert s1_final["d1"] == "hit"
    assert s1_final["d3"] == "neutral"  # 按冻结的 bullish 核算 d3=+0.2% -> neutral
    assert sc3["days"][d0]["cited_memories"]["index_style"] == [{"card_id": "M01", "revision": 2}]
    assert "M03@r1" not in sc3["memory_stats"]

    # 4) d3 到期后即使 d3 == "neutral" 也绝不退回采 d1="hit"；重复 sync 幂等不重复累加
    assert sc3["memory_stats"]["M01@r2"] == {
        "card_id": "M01", "revision": 2, "evaluated_days": 1, "decided_days": 0,
        "hits": 0, "misses": 0, "neutrals": 1, "hit_rate": None,
    }
    sc3_again = recap_scorecard.sync_scorecard(tmp_path, d3)
    assert sc3_again["memory_stats"] == sc3["memory_stats"]


def test_stage3_missing_pit_and_zero_lu_promo_and_legacy_skip(tmp_path):
    days = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"]
    d0, d1, _d2, _d3 = days
    _setup_cal(tmp_path, days)
    _write_index_day(tmp_path, d0, 3000.0, 2990.0, 2000.0)
    _write_index_day(tmp_path, d1, 3010.0, 2995.0, 2010.0)

    # 仅有 D0 顶层 ext_gn_ths 快照（无 timeseries、无 readiness），绝不得回退顶层快照 -> S1 判 neutral
    top_p = tmp_path / "ext_data" / "ext_gn_ths" / "snapshot.parquet"
    top_p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": ["000001.SZ"], "所属概念": ["旧概念"]}).write_parquet(top_p)

    # 写入 PIT timeseries 仅含 S2 (000002.SZ)，且 D0 无涨停 (lu(D)=0)，D1 微涨 +1% 略超全 A (+0.5%) ->
    # 对 "一波流套利"：lu(D)=0 时 promo_1d=None 不触发 <=0.25，excess=+0.5%>0 未达 miss(+1.5%) -> neutral
    ts_p = tmp_path / "ext_data" / "ext_gn_ths" / "timeseries" / f"date={d0}" / "part.parquet"
    ts_p.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": ["000002.SZ"], "所属概念": ["新概念"]}).write_parquet(ts_p)

    _write_enriched_day(tmp_path, d0, [
        {"symbol": "000001.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000002.SZ", "close": 10.0, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d1, [
        {"symbol": "000001.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000002.SZ", "close": 10.1, "boards": 0},
    ])

    _write_archive(tmp_path, d0, {
        # 旧归档缺 direction_bias / regime_preference -> 跳过不核销
        "index_style": {"status": "done", "output": {"stage": "index_style", "verdict_tag": "旧1", "summary_80c": "旧1", "cited_memory_ids": []}},
        "abnormal_ecology": {"status": "done", "output": {"stage": "abnormal_ecology", "verdict_tag": "旧2", "summary_80c": "旧2", "cited_memory_ids": []}},
        "branch_verdict": {
            "status": "done",
            "output": {
                "stage": "branch_verdict", "verdict_tag": "测试", "summary_80c": "测试", "cited_memory_ids": [],
                "branch_verdicts": [
                    {"sector_id": "S1", "sector_name": "旧概念", "tag": "真主线扩张", "reason": "无PIT"},
                    {"sector_id": "S2", "sector_name": "新概念", "tag": "一波流套利", "reason": "零涨停"},
                ],
            },
        },
    })

    sc = recap_scorecard.sync_scorecard(tmp_path, d1)
    assert sc["days"][d0]["stages"]["index_style"] is None
    assert sc["days"][d0]["stages"]["abnormal_ecology"] is None
    bvs = {b["sector_id"]: b for b in sc["days"][d0]["stages"]["branch_verdict"]}
    assert bvs["S1"]["d1"] == "neutral"  # 无 PIT/readiness 成分 -> neutral
    assert bvs["S2"]["d1"] == "neutral"  # lu(D)==0 时 promo_1d=None 不误触发 <=0.25 判 hit


def test_stage1_and_stage2_secondary_regimes_defensive_range_bypass_contracting(tmp_path):
    days = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"]
    d0, d1, d2, d3 = days
    _setup_cal(tmp_path, days)
    EveningReportStore(tmp_path).save_readiness(d0, {
        "complete": True,
        "classifications": [{
            "kind": "concept",
            "memberships": [{"symbol": "000001.SZ", "sector_id": "S1", "sector_name": "算力"}],
        }],
    })
    # D0->D1: 双指数涨 +1% (+0.01 >= +0.008 -> defensive_bearish miss);
    # 000002 (bypass) 涨 +5% > 全A (+1%) 且 > 000001 (severe, +1%) -> bypass_group d1=hit
    _write_index_day(tmp_path, d0, 3000.0, 2990.0, 2000.0)
    _write_index_day(tmp_path, d1, 3030.0, 3000.0, 2020.0)
    _write_index_day(tmp_path, d2, 3030.0, 3000.0, 2020.0)
    _write_index_day(tmp_path, d3, 3045.0, 3010.0, 2030.0)  # +1.5% -> defensive_bearish d3=miss

    _write_enriched_day(tmp_path, d0, [
        {"symbol": "000001.SZ", "close": 10.0, "boards": 3},
        {"symbol": "000002.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000003.SZ", "close": 10.0, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d1, [
        {"symbol": "000001.SZ", "close": 10.1, "boards": 0},
        {"symbol": "000002.SZ", "close": 10.5, "boards": 0},
        {"symbol": "000003.SZ", "close": 9.9, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d2, [
        {"symbol": "000001.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000002.SZ", "close": 10.6, "boards": 0},
        {"symbol": "000003.SZ", "close": 9.9, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d3, [
        {"symbol": "000001.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000002.SZ", "close": 10.8, "boards": 0},
        {"symbol": "000003.SZ", "close": 9.9, "boards": 0},
    ])

    _write_archive(tmp_path, d0, {
        "index_style": {
            "status": "done",
            "output": {"stage": "index_style", "direction_bias": "defensive_bearish", "verdict_tag": "防御", "summary_80c": "防御", "cited_memory_ids": []},
        },
        "abnormal_ecology": {
            "status": "done",
            "data_slice": {"samples": [{"symbol": "000002.SZ", "kind": "dodge_abnormal", "event_date": d0}]},
            "output": {"stage": "abnormal_ecology", "regime_preference": "bypass_group", "benchmark_symbols": ["000002.SZ"], "verdict_tag": "绕异动", "summary_80c": "绕异动", "cited_memory_ids": []},
        },
    })
    sc = recap_scorecard.sync_scorecard(tmp_path, d3)
    assert sc["days"][d0]["stages"]["index_style"]["d1"] == "miss"
    assert sc["days"][d0]["stages"]["index_style"]["d3"] == "miss"
    assert sc["days"][d0]["stages"]["abnormal_ecology"]["d1"] == "hit"
    assert sc["days"][d0]["stages"]["abnormal_ecology"]["d3"] == "hit"


def test_stage1_range_structural_and_stage2_contracting_rules(tmp_path):
    days = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"]
    d0, d1, d2, d3 = days
    _setup_cal(tmp_path, days)
    EveningReportStore(tmp_path).save_readiness(d0, {
        "complete": True,
        "classifications": [{
            "kind": "concept",
            "memberships": [{"symbol": "000001.SZ", "sector_id": "S1", "sector_name": "算力"}],
        }],
    })
    # D0->D1: |idx_ret|=0.2% < 1.0%, S1 涨 +3% vs 全A 中位数 0% -> 差 +3% >= 1.0% -> range_structural d1=hit
    # D0->D3: |idx_ret|=3.0% >= 2.5% -> range_structural d3=miss
    _write_index_day(tmp_path, d0, 3000.0, 2990.0, 2000.0)
    _write_index_day(tmp_path, d1, 3006.0, 2995.0, 2004.0)
    _write_index_day(tmp_path, d2, 3050.0, 3000.0, 2030.0)
    _write_index_day(tmp_path, d3, 3090.0, 3040.0, 2060.0)

    # contracting: D0 有 3 板高标 000002.SZ，D1 大跌 -9% (大面率 1.0 >= 0.30) 且连板数不增 -> d1=hit
    # D1..D3 最高板未超过 D0(3板) -> d3=hit
    _write_enriched_day(tmp_path, d0, [
        {"symbol": "000001.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000002.SZ", "close": 10.0, "boards": 3},
        {"symbol": "000003.SZ", "close": 10.0, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d1, [
        {"symbol": "000001.SZ", "close": 10.3, "boards": 0},
        {"symbol": "000002.SZ", "close": 9.1, "boards": 0},
        {"symbol": "000003.SZ", "close": 10.0, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d2, [
        {"symbol": "000001.SZ", "close": 10.4, "boards": 0},
        {"symbol": "000002.SZ", "close": 9.0, "boards": 0},
        {"symbol": "000003.SZ", "close": 10.0, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d3, [
        {"symbol": "000001.SZ", "close": 10.5, "boards": 0},
        {"symbol": "000002.SZ", "close": 8.9, "boards": 0},
        {"symbol": "000003.SZ", "close": 10.0, "boards": 0},
    ])

    _write_archive(tmp_path, d0, {
        "index_style": {
            "status": "done",
            "output": {"stage": "index_style", "direction_bias": "range_structural", "verdict_tag": "震荡轮动", "summary_80c": "震荡", "cited_memory_ids": []},
        },
        "abnormal_ecology": {
            "status": "done",
            "output": {"stage": "abnormal_ecology", "regime_preference": "contracting", "benchmark_symbols": [], "verdict_tag": "生态收缩", "summary_80c": "收缩", "cited_memory_ids": []},
        },
        "branch_verdict": {
            "status": "done",
            "data_slice": {"top_branches": [{"sector_id": "S1", "sector_name": "算力"}]},
            "output": {"stage": "branch_verdict", "verdict_tag": "算力", "summary_80c": "算力", "cited_memory_ids": [], "branch_verdicts": [{"sector_id": "S1", "sector_name": "算力", "tag": "真主线扩张", "reason": "强"}]},
        },
    })
    sc = recap_scorecard.sync_scorecard(tmp_path, d3)
    assert sc["days"][d0]["stages"]["index_style"]["d1"] == "hit"
    assert sc["days"][d0]["stages"]["index_style"]["d3"] == "miss"
    assert sc["days"][d0]["stages"]["abnormal_ecology"]["d1"] == "hit"
    assert sc["days"][d0]["stages"]["abnormal_ecology"]["d3"] == "hit"


def test_down_pct_percent_unit_no_heuristic_conversion(tmp_path, monkeypatch):
    """回归：regime_history 的 down_pct 恒为百分数 (0..100)，0.8 表示 0.8% 下跌绝不能被启发式当成 80%。"""
    days = ["2026-10-19", "2026-10-20"]
    d0, d1 = days
    _setup_cal(tmp_path, days)
    # D1 指数微涨 +0.2%（不触发 defensive_bearish miss >=+0.8%，也不触发 idx_ret<=-0.3%）
    _write_index_day(tmp_path, d0, 3000.0, 2990.0, 2000.0)
    _write_index_day(tmp_path, d1, 3006.0, 3000.0, 2004.0)
    _write_enriched_day(tmp_path, d0, [{"symbol": "000001.SZ", "close": 10.0}])
    _write_enriched_day(tmp_path, d1, [{"symbol": "000001.SZ", "close": 10.1}])

    # 普涨日仅 0.8% 股票下跌（百分数 0.8），若错误不做 /100 会被当成 0.80 >= 0.55 误判 defensive_bearish 为 hit
    monkeypatch.setattr(
        recap_scorecard.recap_index,
        "regime_rows",
        lambda _root, _days: {
            d1: {"date": d1, "is_complete_day": True, "down_pct": 0.8},
        },
    )
    _write_archive(tmp_path, d0, {
        "index_style": {
            "status": "done",
            "output": {
                "stage": "index_style", "direction_bias": "defensive_bearish",
                "verdict_tag": "偏空防御", "summary_80c": "防御", "cited_memory_ids": [],
            },
        },
    })
    sc = recap_scorecard.sync_scorecard(tmp_path, d1)
    assert sc["days"][d0]["stages"]["index_style"]["d1"] == "neutral"


def test_resolve_ecology_groups_matches_real_evening_report_abnormal_move_schema(tmp_path):
    """回归：严格适配真实晚报 abnormal_move 结构（severe_triggered / 正向监控 / headroom_tight / 当日 badges），不混入 prev_day_badges。"""
    from app.services.evening_report_rules import SELECTION_POLICY_VERSION

    days = ["2026-10-19", "2026-10-20"]
    d0, d1 = days
    _setup_cal(tmp_path, days)
    _write_index_day(tmp_path, d0, 3000.0, 2990.0, 2000.0)
    _write_index_day(tmp_path, d1, 3000.0, 2990.0, 2000.0)

    def _rec(sym: str, board: str, abnormal_move: dict, score: float) -> dict:
        return {
            "symbol": sym,
            "name": f"股{sym[:6]}",
            "selected": False,
            "observation": {
                "board": board,
                "primary_branch": {"id": "S1", "name": "算力"},
                "pool": {"id": "C", "reason_code": None},
                "niche": {"id": "relay"},
                "decision": {"comparison_eligible": True, "comparison_group": "S1:relay", "rank_within_niche": 1, "steps": []},
                "eligibility": {"inputs": {}},
                "data_completeness": {"missing_fields": []},
                "values": {"effective_identity_score": score, "amount": 5e8},
                "abnormal_move": abnormal_move,
            },
        }

    EveningReportStore(tmp_path).save(d0, {
        "trade_date": d0,
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "branches": [{"id": "S1", "name": "算力", "rank": 1, "score": 90.0}],
        "selected": [],
        "records": [
            # 000001.SZ: 真实 severe_triggered 正向严重异动（非 3 板仍须入 severe_group）
            _rec("000001.SZ", "main", {
                "status": "severe_triggered",
                "windows": {"10d": {"value": 1.05, "threshold": 1.0, "closeness": 1.05, "span": 10}},
                "recent_events": [{"date": d0, "level": "severe", "direction": "up"}],
            }, 95.0),
            # 000002.SZ: 负向(下跌)严重异动 -> 不得混入正向进异动组
            _rec("000002.SZ", "main", {
                "status": "severe_triggered",
                "windows": {"10d": {"value": -0.55, "threshold": 0.5, "closeness": 1.1, "span": 10}},
                "recent_events": [{"date": d0, "level": "severe", "direction": "down"}],
            }, 50.0),
            # 000003.SZ: 真实 next_day_headroom（无 headroom_tight 布尔键，severe_headroom_pct=0.03 < 0.05）-> 入 bypass_group
            _rec("000003.SZ", "main", {
                "status": "edge",
                "next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.03},
            }, 85.0),
            # 300001.SZ: 当日 badges 含 dodge_ordinary -> 入 bypass_group
            _rec("300001.SZ", "chinext", {
                "status": "normal",
                "badges": [{"code": "dodge_ordinary"}],
                "next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.25},
            }, 80.0),
            # 300002.SZ: 仅 prev_day_badges 含 dodge_ordinary（D 日无绕异动且空间充裕）-> 不得混入 D 日 bypass_group
            _rec("300002.SZ", "chinext", {
                "status": "normal",
                "prev_day_badges": [{"code": "dodge_ordinary"}],
                "next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.25},
            }, 82.0),
            # 000004.SZ: 空间充裕普通股 -> 不入任何异动组
            _rec("000004.SZ", "main", {
                "status": "normal",
                "next_day_headroom": {"status": "known", "d1_limit_triggers_severe": False, "severe_headroom_pct": 0.18},
            }, 60.0),
        ],
        "audit": {},
    }, {"stock_generation": "g1", "cutoff": "16:00"})

    # D0->D1: severe_group (000001) -2%; bypass_group (000003 +5%, 300001 +5% -> +5%) > 全A 且 > severe (-2%) -> hit
    _write_enriched_day(tmp_path, d0, [
        {"symbol": "000001.SZ", "close": 10.0, "boards": 1},
        {"symbol": "000002.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000003.SZ", "close": 10.0, "boards": 1},
        {"symbol": "300001.SZ", "close": 10.0, "boards": 0},
        {"symbol": "300002.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000004.SZ", "close": 10.0, "boards": 0},
    ])
    _write_enriched_day(tmp_path, d1, [
        {"symbol": "000001.SZ", "close": 9.8, "boards": 0},
        {"symbol": "000002.SZ", "close": 9.9, "boards": 0},
        {"symbol": "000003.SZ", "close": 10.5, "boards": 0},
        {"symbol": "300001.SZ", "close": 10.5, "boards": 0},
        {"symbol": "300002.SZ", "close": 9.1, "boards": 0},
        {"symbol": "000004.SZ", "close": 10.0, "boards": 0},
    ])

    bars_d0 = {s: {"close": 10.0, "amount": 5e8, "consecutive_limit_ups": 1 if s in ("000001.SZ", "000003.SZ") else 0}
               for s in ("000001.SZ", "000002.SZ", "000003.SZ", "300001.SZ", "300002.SZ", "000004.SZ")}
    _hb, sev_g, byp_g = recap_scorecard._resolve_ecology_groups(tmp_path, d0, {"stages": {}}, bars_d0)
    assert sev_g == {"000001.SZ"}
    assert byp_g == {"000003.SZ", "300001.SZ"}

    _write_archive(tmp_path, d0, {
        "abnormal_ecology": {
            "status": "done",
            "data_slice": {"samples": []},
            "output": {
                "stage": "abnormal_ecology", "regime_preference": "bypass_group",
                "benchmark_symbols": [], "verdict_tag": "绕异动占优", "summary_80c": "绕异动", "cited_memory_ids": [],
            },
        },
    })
    sc = recap_scorecard.sync_scorecard(tmp_path, d1)
    assert sc["days"][d0]["stages"]["abnormal_ecology"]["d1"] == "hit"


def test_previous_scorecard_causal_projection_masks_unsettled_d3_and_keeps_disk_frozen(tmp_path):
    """P1 #5 回归：重跑 10-20 读取 10-19（已在 10-22 结清 d3=hit）时，d1 可见、全环节 d3 必须掩码为 pending，且磁盘冻结值不变。"""
    days = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"]
    d0, d1, d2, d3 = days
    sc_path = recap_scorecard.scorecard_path(tmp_path)
    atomic_json(sc_path, {
        "version": recap_scorecard.SCORECARD_VERSION,
        "updated_at": f"{d3}T16:10:00+08:00",
        "days": {
            d0: {
                "d1_due_date": d1,
                "d3_due_date": d3,
                "cited_memories": {},
                "stages": {
                    "index_style": {"verdict": "bullish", "verdict_tag": "偏多", "d1": "hit", "d3": "hit"},
                    "abnormal_ecology": {"verdict": "multi_wave", "verdict_tag": "多波", "d1": "hit", "d3": "hit"},
                    "branch_verdict": [{"sector_id": "S1", "sector_name": "算力", "tag": "真主线扩张", "d1": "hit", "d3": "hit"}],
                    "core_expectation": [{"symbol": "000001.SZ", "polarity": "positive_karwei", "d1": "hit"}],
                },
            },
            # d1_due_date 未到期日（2026-10-16 -> d1_due=2026-10-19，在 2026-10-17 视角不可见）
            "2026-10-16": {
                "d1_due_date": d0,
                "d3_due_date": d2,
                "cited_memories": {},
                "stages": {
                    "index_style": {"verdict": "bullish", "verdict_tag": "节前", "d1": "hit", "d3": "hit"},
                    "abnormal_ecology": None,
                    "branch_verdict": [],
                    "core_expectation": [],
                },
            },
        },
        "memory_stats": {},
    })
    raw_before = sc_path.read_text(encoding="utf-8")

    # 2026-10-17 视角：2026-10-16 的 d1_due_date=2026-10-19 > 2026-10-17 -> 不可见
    prev_gap = recap_scorecard.get_previous_scorecard(tmp_path, "2026-10-17")
    assert prev_gap == {"available": False, "recent_days": []}

    # 2026-10-20 视角：10-19 的 d1 已到期可见，d3 到期日 10-22 > 10-20 -> 全环节 d3 必须掩码为 pending
    prev_d1 = recap_scorecard.get_previous_scorecard(tmp_path, d1)
    assert prev_d1["available"] is True
    rec_19 = next(r for r in prev_d1["recent_days"] if r["recap_date"] == d0)
    assert rec_19["index_style"]["d1"] == "hit"
    assert rec_19["index_style"]["d3"] == "pending"
    assert rec_19["abnormal_ecology"]["d1"] == "hit"
    assert rec_19["abnormal_ecology"]["d3"] == "pending"
    assert rec_19["branch_verdict"][0]["d1"] == "hit"
    assert rec_19["branch_verdict"][0]["d3"] == "pending"
    assert rec_19["core_expectation"][0]["d1"] == "hit"

    # 2026-10-21 视角：10-19 的 d3 仍未到期 -> 仍为 pending
    prev_d2 = recap_scorecard.get_previous_scorecard(tmp_path, d2)
    rec_19_d2 = next(r for r in prev_d2["recent_days"] if r["recap_date"] == d0)
    assert rec_19_d2["index_style"]["d3"] == "pending"
    assert rec_19_d2["branch_verdict"][0]["d3"] == "pending"

    # 2026-10-22 视角：10-19 的 d3 到期 -> 完整可见
    prev_d3 = recap_scorecard.get_previous_scorecard(tmp_path, d3)
    rec_19_d3 = next(r for r in prev_d3["recent_days"] if r["recap_date"] == d0)
    assert rec_19_d3["index_style"]["d3"] == "hit"
    assert rec_19_d3["abnormal_ecology"]["d3"] == "hit"
    assert rec_19_d3["branch_verdict"][0]["d3"] == "hit"

    # 磁盘 scorecard.json 严格冻结未被任何只读投影改写
    assert sc_path.read_text(encoding="utf-8") == raw_before
    on_disk = json.loads(sc_path.read_text(encoding="utf-8"))
    assert on_disk["days"][d0]["stages"]["index_style"]["d3"] == "hit"


def test_bypass_ecology_group_excludes_historical_d3_dodge_events(tmp_path):
    """P1 #7 回归：绕异动客观组仅纳 D 日样本；混入的 D-3 历史绕异动暴跌股不得污染 D+1/D+3 核销。"""
    days = ["2026-10-14", "2026-10-15", "2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"]
    d_minus3 = days[0]
    d0, d1, d2, d3 = days[3], days[4], days[5], days[6]
    _setup_cal(tmp_path, days)
    for ds in (d0, d1, d2, d3):
        _write_index_day(tmp_path, ds, 3000.0, 2990.0, 2000.0)

    # D 日：000001.SZ 严异高标 (0%)，000002.SZ D 日绕异动 (+3%)，000003.SZ 仅 D-3 绕异动 (-9%)，000004.SZ 基准股 (0%)
    _write_enriched_day(tmp_path, d0, [
        {"symbol": "000001.SZ", "close": 10.0, "boards": 3},
        {"symbol": "000002.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000003.SZ", "close": 10.0, "boards": 0},
        {"symbol": "000004.SZ", "close": 10.0, "boards": 0},
    ])
    for ds, byp_c, old_c in ((d1, 10.3, 9.1), (d2, 10.3, 9.1), (d3, 10.3, 9.1)):
        _write_enriched_day(tmp_path, ds, [
            {"symbol": "000001.SZ", "close": 10.0, "boards": 0},
            {"symbol": "000002.SZ", "close": byp_c, "boards": 0},
            {"symbol": "000003.SZ", "close": old_c, "boards": 0},
            {"symbol": "000004.SZ", "close": 10.0, "boards": 0},
        ])

    _write_archive(tmp_path, d0, {
        "abnormal_ecology": {
            "status": "done",
            "data_slice": {
                "samples": [
                    {"symbol": "000001.SZ", "kind": "severe", "event_date": d0},
                    {"symbol": "000002.SZ", "kind": "dodge_abnormal", "event_date": d0},
                    {"symbol": "000003.SZ", "kind": "dodge_abnormal", "event_date": d_minus3},
                ]
            },
            "output": {
                "stage": "abnormal_ecology",
                "regime_preference": "bypass_group",
                "benchmark_symbols": ["000002.SZ", "000003.SZ"],
                "verdict_tag": "绕异动占优",
                "summary_80c": "绕异动占优",
                "cited_memory_ids": [],
            },
        },
    })

    arch = recap_pipeline.get_archive(tmp_path, d0)
    assert arch is not None
    bars_d0 = {
        s: {"close": 10.0, "amount": 5e8, "consecutive_limit_ups": 3 if s == "000001.SZ" else 0}
        for s in ("000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ")
    }
    _hb, sev_g, byp_g = recap_scorecard._resolve_ecology_groups(tmp_path, d0, arch, bars_d0)
    assert sev_g == {"000001.SZ"}
    assert byp_g == {"000002.SZ"}

    sc = recap_scorecard.sync_scorecard(tmp_path, d3)
    assert sc["days"][d0]["stages"]["abnormal_ecology"]["d1"] == "hit"
    assert sc["days"][d0]["stages"]["abnormal_ecology"]["d3"] == "hit"
