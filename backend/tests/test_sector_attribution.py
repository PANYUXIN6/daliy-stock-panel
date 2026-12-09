from __future__ import annotations

import math
from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest

from app.parquet import ENRICHED_STORAGE_SCHEMA
from app.services import sector_attribution
from app.services.sector_attribution import (
    attribute_sectors_for_date,
    attribute_sectors_from_frames,
    is_noise_concept,
)


def _concept_map(mapping: dict[str, list[str]]) -> pl.DataFrame:
    rows = [(sym, concept) for concept, syms in mapping.items() for sym in syms]
    return pl.DataFrame(
        {"_sym_up": [r[0] for r in rows], "concept": [r[1] for r in rows]},
        schema={"_sym_up": pl.Utf8, "concept": pl.Utf8},
    )


def _day_frame(rows: list[tuple[str, bool, int, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "signal_limit_up": [r[1] for r in rows],
            "consecutive_limit_ups": [r[2] for r in rows],
            "change_pct": [r[3] for r in rows],
        }
    )


def test_noise_concepts_are_filtered_out():
    for noise in ("昨日涨停", "昨日连板", "融资融券", "沪股通", "沪深300", "上海自贸区", "2026中报预增", "转融券标的"):
        assert is_noise_concept(noise) is True
    for theme in ("量子科技", "算力租赁", "智能家居", "白酒概念"):
        assert is_noise_concept(theme) is False


def test_focused_theme_beats_broad_concept_and_attaches_secondary():
    # 量子科技: 16只成员(含4只涨停+1只3板), 鸿蒙概念: 16只成员(含3只涨停+1只2板)
    # 人工智能: 850只大概念(即使10只涨停也不压过细分主线)
    # 融资融券: 噪音标签必须被剔除
    quantum = [f"{600000 + i}.SH" for i in range(16)]
    harmony = ["600000.SH", *[f"{600100 + i}.SH" for i in range(15)]]
    broad_ai = [f"{600000 + i}.SH" for i in range(850)]
    concept_df = _concept_map({
        "量子科技": quantum,
        "鸿蒙概念": harmony,
        "人工智能": broad_ai,
        "融资融券": quantum,
        "昨日连板": quantum[:4],
    })
    today = _day_frame([
        ("600000.SH", True, 4, 0.10),  # 目标股
        ("600001.SH", True, 3, 0.10),  # 量子科技 3板同伴
        ("600002.SH", True, 1, 0.10),  # 量子科技 首板同伴
        ("600003.SH", False, 0, 0.07), # 量子科技 大涨助攻
        ("600100.SH", True, 2, 0.10),  # 鸿蒙 2板同伴
        ("600101.SH", True, 1, 0.10),  # 鸿蒙 首板同伴
    ])
    res = attribute_sectors_from_frames(["600000.SH"], today, concept_df)
    info = res["600000.SH"]
    assert info["is_independent"] is False
    assert info["primary_sector"] == "量子科技"
    # 扣除自身: peer_lu=2, peer_ge2=1, peer_strong=1, N=16 -> (2 + 0.6 + 0.2) / 4 = 0.70
    assert info["primary_stats"]["peer_lu"] == 2
    assert info["primary_stats"]["peer_ge2"] == 1
    assert info["primary_stats"]["peer_strong"] == 1
    assert info["primary_stats"]["score"] == pytest.approx((2 + 0.6 + 0.2) / math.sqrt(16))
    # 鸿蒙 peer_lu=2, peer_ge2=1 -> (2 + 0.6)/4 = 0.65 >= 0.6 * 0.70 -> 成为叠加共振板块
    assert info["secondary_sectors"] == ["鸿蒙概念"]


def test_streak_trajectory_preserves_origin_theme():
    # 600000.SH 3连板: 前2天一直跟着题材A走强, 今日题材B偶发多1只首板
    theme_a = [f"{600000 + i}.SH" for i in range(9)]
    theme_b = ["600000.SH", *[f"{600200 + i}.SH" for i in range(8)]]
    concept_df = _concept_map({"题材A": theme_a, "题材B": theme_b})

    day_t2 = _day_frame([
        ("600000.SH", True, 1, 0.10),
        ("600001.SH", True, 2, 0.10),
        ("600002.SH", True, 1, 0.10),
        ("600003.SH", True, 1, 0.10),
    ])
    day_t1 = _day_frame([
        ("600000.SH", True, 2, 0.10),
        ("600001.SH", True, 3, 0.10),
        ("600002.SH", True, 2, 0.10),
    ])
    day_t = _day_frame([
        ("600000.SH", True, 3, 0.10),
        ("600001.SH", True, 1, 0.10),
        ("600200.SH", True, 1, 0.10),
        ("600201.SH", True, 1, 0.10),
    ])
    # 无轨迹时今日题材B得分更高(peer_lu=2 vs 1); 带连板轨迹后锁定原生主线题材A
    single_day = attribute_sectors_from_frames(["600000.SH"], day_t, concept_df, symbol_boards={"600000.SH": 1})
    assert single_day["600000.SH"]["primary_sector"] == "题材B"

    with_streak = attribute_sectors_from_frames(
        ["600000.SH"], day_t, concept_df,
        prior_frames=[day_t1, day_t2],
        symbol_boards={"600000.SH": 3},
    )
    assert with_streak["600000.SH"]["primary_sector"] == "题材A"


def test_independent_stock_falls_back_to_industry_l2_without_forced_sector():
    concept_df = _concept_map({"某题材": [f"{600000 + i}.SH" for i in range(10)]})
    industry_df = pl.DataFrame(
        {"_sym_up": ["600000.SH"], "industry": ["计算机-软件开发-垂直应用软件"]},
        schema={"_sym_up": pl.Utf8, "industry": pl.Utf8},
    )
    # 只有自己涨停, 无任何同伴涨停或大涨
    today = _day_frame([("600000.SH", True, 5, 0.10)])
    res = attribute_sectors_from_frames(["600000.SH"], today, concept_df, industry_df=industry_df)
    info = res["600000.SH"]
    assert info["is_independent"] is True
    assert info["primary_sector"] is None
    assert info["secondary_sectors"] == []
    assert info["industry_l2"] == "计算机-软件开发"


def _write_strict_15col_enriched(root, day: date, rows: list[tuple[str, float, int]]) -> None:
    pdir = root / "kline_daily_enriched" / f"date={day.isoformat()}"
    pdir.mkdir(parents=True, exist_ok=True)
    df = pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "date": [day] * len(rows),
            "open": [r[1] for r in rows],
            "high": [r[1] for r in rows],
            "low": [r[1] for r in rows],
            "close": [r[1] for r in rows],
            "volume": [1000.0] * len(rows),
            "amount": [r[1] * 1000.0 for r in rows],
            "raw_close": [r[1] for r in rows],
            "raw_high": [r[1] for r in rows],
            "raw_low": [r[1] for r in rows],
            "turnover_rate": [5.0] * len(rows),
            "consecutive_limit_ups": [r[2] for r in rows],
            "consecutive_limit_downs": [0] * len(rows),
            "quote_ts": [None] * len(rows),
        },
        schema=ENRICHED_STORAGE_SCHEMA,
    )
    assert set(df.columns) == set(ENRICHED_STORAGE_SCHEMA)
    df.write_parquet(pdir / "part.parquet")


def test_attribute_sectors_for_date_loads_strict_15col_prior_partitions(tmp_path, monkeypatch):
    # 严格按 15 列 ENRICHED_STORAGE_SCHEMA 落盘前序分区(不含 signal_limit_up / change_pct):
    # 600000.SH 今日(T)3连板: T-2、T-1 题材A有同伴涨停(consecutive_limit_ups>=1)与大涨助攻(close/prev-1>=6%)
    theme_a = [f"{600000 + i}.SH" for i in range(9)]
    theme_b = ["600000.SH", *[f"{600200 + i}.SH" for i in range(8)]]
    concept_df = _concept_map({"题材A": theme_a, "题材B": theme_b})
    monkeypatch.setattr(
        sector_attribution,
        "_load_concept_map_df",
        lambda _repo, kind: (concept_df if kind == "concept" else pl.DataFrame(), None),
    )

    d_t3, d_t2, d_t1, d_t = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5)
    # T-3 作为 T-2 计算 change_pct 的前收基准
    _write_strict_15col_enriched(tmp_path, d_t3, [
        ("600000.SH", 10.0, 0), ("600001.SH", 10.0, 1), ("600002.SH", 10.0, 0),
        ("600003.SH", 10.0, 0), ("600200.SH", 10.0, 0), ("600201.SH", 10.0, 0),
    ])
    # T-2: 600000 首板; 题材A同伴 600001(2板)、600002(首板)、600003(非涨停大涨+7.5%)
    _write_strict_15col_enriched(tmp_path, d_t2, [
        ("600000.SH", 11.0, 1), ("600001.SH", 11.0, 2), ("600002.SH", 11.0, 1),
        ("600003.SH", 10.75, 0), ("600200.SH", 10.0, 0), ("600201.SH", 10.0, 0),
    ])
    # T-1: 600000 2板; 题材A同伴 600001(3板)、600002(2板)、600003(非涨停大涨+7.0%)
    _write_strict_15col_enriched(tmp_path, d_t1, [
        ("600000.SH", 12.1, 2), ("600001.SH", 12.1, 3), ("600002.SH", 12.1, 2),
        ("600003.SH", 11.5025, 0), ("600200.SH", 10.0, 0), ("600201.SH", 10.0, 0),
    ])

    # 今日(T): 题材B有2只首板，题材A仅有1只首板；按单日看题材B胜，带连板轨迹(0.6*今日+0.4*前序均)应锁定题材A
    today = _day_frame([
        ("600000.SH", True, 3, 0.10),
        ("600001.SH", True, 1, 0.10),
        ("600002.SH", False, 0, 0.01),
        ("600003.SH", False, 0, 0.01),
        ("600200.SH", True, 1, 0.10),
        ("600201.SH", True, 1, 0.10),
    ])
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    as_first_board = attribute_sectors_for_date(repo, d_t, ["600000.SH"], today, symbol_boards={"600000.SH": 1})
    assert as_first_board["600000.SH"]["primary_sector"] == "题材B"

    as_third_board = attribute_sectors_for_date(repo, d_t, ["600000.SH"], today, symbol_boards={"600000.SH": 3})
    info = as_third_board["600000.SH"]
    assert info["primary_sector"] == "题材A"
    # 精确核对 0.6 * 今日 + 0.4 * 前序日均(含磁盘推算出的涨停与+6%大涨助攻):
    # 今日题材A: peer_lu=1, peer_ge2=0, peer_strong=0 -> 1 / 3
    # T-2题材A: peer_lu=2, peer_ge2=1, peer_strong=1 -> (2 + 0.6 + 0.2) / 3 = 2.8 / 3
    # T-1题材A: peer_lu=2, peer_ge2=2, peer_strong=1 -> (2 + 1.2 + 0.2) / 3 = 3.4 / 3
    expected_score = 0.6 * (1.0 / 3.0) + 0.4 * ((2.8 / 3.0 + 3.4 / 3.0) / 2.0)
    assert info["primary_stats"]["score"] == pytest.approx(expected_score, abs=1e-5)
