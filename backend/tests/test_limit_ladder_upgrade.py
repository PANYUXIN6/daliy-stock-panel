from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.screener import router
from app.services.limit_ladder import build_high_board_emotion, build_limit_ladder
from app.services.strength_ladder import build_strength_ladder


def _days(count: int, start: date = date(2026, 11, 2)) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _write_enriched_day(root, d_str: str, rows: list[dict]) -> None:
    pdir = root / "kline_daily_enriched" / f"date={d_str}"
    pdir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        rows,
        schema_overrides={"quote_ts": pl.Int64, "consecutive_limit_ups": pl.UInt32, "consecutive_limit_downs": pl.UInt32},
    ).write_parquet(pdir / "part.parquet")


def _write_index_day(root, d_str: str) -> None:
    pdir = root / "kline_index_daily" / f"date={d_str}"
    pdir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["000002.SH", "399107.SZ", "399102.SZ"],
        "date": [date.fromisoformat(d_str)] * 3,
        "close": [100.0, 100.0, 100.0],
        "quote_ts": pl.Series([None, None, None], dtype=pl.Int64),
    }).write_parquet(pdir / "part.parquet")


def test_strength_ladder_excludes_star_bse_and_st():
    frame = pl.DataFrame({
        "symbol": ["600001.SH", "300001.SZ", "688001.SH", "830001.BJ", "000002.SZ"],
        "name": ["沪主板", "创业板", "科创股", "北交股", "*ST风险"],
        "close": [12.0] * 5,
        "change_pct": [0.03] * 5,
        "momentum_20d": [0.20] * 5,
        "vol_ratio_5d": [1.2] * 5,
        "high_60d": [15.0] * 5,
        "low_60d": [8.0] * 5,
    })
    res = build_strength_ladder(frame, date(2026, 12, 7))
    syms = [s["symbol"] for t in res["tiers"] for s in t["stocks"]]
    assert sorted(syms) == ["300001.SZ", "600001.SH"]
    assert res["total"] == 2
    assert res["eligible"] == 2


def test_limit_ladder_pure_universe_counts_and_high_board_three_tiers(tmp_path):
    days = _days(12)
    target = date.fromisoformat(days[-1])

    # 准备 5 只测试证券:
    # 1) 600001.SH: 连续大涨 10d >= +100% -> 严重异动(severe)
    # 2) 600002.SH: 3日偏离 +22% -> 异动(ordinary)
    # 3) 600003.SH: 3日偏离 +16% (>= 70% * 20%) -> 即将异动(approaching)
    # 4) 688001.SH / 830001.BJ / *ST股: 涨停但必须被全页裁剪移除
    # 5) 600010.SH: 前期 4 连板，末日停牌核查 -> 严重异动(severe)
    seq_severe = [10.0, 10.0, 10.0, 10.0, 11.0, 12.1, 13.31, 14.64, 16.10, 17.71, 19.48, 21.43]
    seq_ord = [10.0] * 9 + [10.8, 11.5, 12.25]
    seq_app = [10.0] * 9 + [10.5, 11.0, 11.6]
    seq_halt = [10.0] * 7 + [11.0, 12.1, 13.31, 14.64]  # days[0..10], days[11] 停牌

    for i, d in enumerate(days):
        _write_index_day(tmp_path, d)
        rows = []

        def _row(sym: str, name: str, c: float, prev: float, is_lu: bool, boards: int, day_str: str = d):
            return {
                "symbol": sym, "date": date.fromisoformat(day_str), "name": name,
                "open": c, "high": c, "low": c, "close": c,
                "raw_close": c, "raw_high": c, "raw_low": c,
                "change_pct": c / prev - 1.0, "turnover_rate": 4.0, "volume": 1000.0,
                "momentum_10d": c / 10.0 - 1.0,
                "signal_limit_up": is_lu, "signal_limit_down": False,
                "signal_broken_limit_up": False, "signal_limit_down_recovery": False,
                "consecutive_limit_ups": boards, "consecutive_limit_downs": 0,
                "quote_ts": None,
            }

        c1, p1 = seq_severe[i], seq_severe[i - 1] if i > 0 else 10.0
        rows.append(_row("600001.SH", "严异龙头", c1, p1, i >= 4, max(0, i - 3)))
        c2, p2 = seq_ord[i], seq_ord[i - 1] if i > 0 else 10.0
        rows.append(_row("600002.SH", "一般异动", c2, p2, i == 11, 1 if i == 11 else 0))
        c3, p3 = seq_app[i], seq_app[i - 1] if i > 0 else 10.0
        rows.append(_row("600003.SH", "即将异动", c3, p3, False, 0))
        if i < 11:
            ch, ph = seq_halt[i], seq_halt[i - 1] if i > 0 else 10.0
            rows.append(_row("600010.SH", "特停高标", ch, ph, i >= 7, max(0, i - 6)))
        # 被裁剪的三类证券
        rows.append(_row("688001.SH", "科创涨停", 12.0, 10.0, True, 2))
        rows.append(_row("830001.BJ", "北交涨停", 13.0, 10.0, True, 2))
        rows.append(_row("000005.SZ", "*ST涨停", 10.5, 10.0, True, 3))
        _write_enriched_day(tmp_path, d, rows)

    ts_dir = tmp_path / "trading_status"
    ts_dir.mkdir(parents=True, exist_ok=True)
    (ts_dir / f"{days[-1]}.json").write_text(
        json.dumps([{"symbol": "600010.SH", "date": days[-1], "confirmed": True}]), encoding="utf-8"
    )

    latest_df = pl.read_parquet(tmp_path / "kline_daily_enriched" / f"date={days[-1]}" / "part.parquet")
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path, db=None),
        enriched_latest_date=lambda: target,
        get_enriched_latest=lambda: (latest_df, target),
        get_enriched_latest_asset=lambda asset, *, end=None: (latest_df, target),
        get_enriched_history=lambda *args: None,
        get_instruments_asset=lambda asset: pl.DataFrame(),
        get_historical_shares=lambda: pl.DataFrame(),
    )

    # 1) 连板梯队裁剪验证: 仅留 600001.SH 和 600002.SH, 计数 = 2
    ladder = build_limit_ladder(repo, as_of=target, direction="up")
    assert ladder is not None
    ladder_syms = [s["symbol"] for t in ladder["tiers"] for s in t["stocks"]]
    assert sorted(ladder_syms) == ["600001.SH", "600002.SH"]
    assert ladder["counts"]["up"] == 2
    assert ladder["counts_raw"]["up"] == 2
    dragon = next(s for t in ladder["tiers"] for s in t["stocks"] if s["symbol"] == "600001.SH")
    assert any(b["code"] == "breakthrough" for b in dragon["abnormal_badges"])

    # 2) 高标情绪三档互斥验证
    emotion = build_high_board_emotion(repo, as_of=target)
    groups = {g["id"]: [s["symbol"] for s in g["stocks"]] for g in emotion["groups"]}
    assert set(groups["severe"]) == {"600001.SH", "600010.SH"}
    assert groups["severe"][0] == "600010.SH"  # 停牌核查置顶
    assert groups["ordinary"] == ["600002.SH"]
    assert groups["approaching"] == ["600003.SH"]
    assert emotion["counts"] == {"severe": 2, "ordinary": 1, "approaching": 1, "total": 4}
    cards_by_sym = {s["symbol"]: s for g in emotion["groups"] for s in g["stocks"]}
    assert set(cards_by_sym["600001.SH"]["triggered_rules"]) == {"10d", "same_dir_10d"}
    assert cards_by_sym["600002.SH"]["triggered_rules"] == ["3d"]
    assert cards_by_sym["600003.SH"]["triggered_rules"] == []
    assert isinstance(cards_by_sym["600001.SH"]["headroom"]["severe_reasons"], list)
    assert cards_by_sym["600002.SH"]["headroom"]["severe_reasons"] == []

    # 3) FastAPI 路由端到端验证
    app = FastAPI()
    app.state.repo = repo
    app.include_router(router)
    with TestClient(app) as client:
        r1 = client.get("/api/screener/limit-ladder", params={"as_of": days[-1]})
        r2 = client.get("/api/screener/high-board-emotion", params={"as_of": days[-1]})
        r3 = client.get("/api/screener/regulatory-stance", params={"as_of": days[-1]})
        assert r1.status_code == 200 and r1.json()["counts"]["up"] == 2
        assert r2.status_code == 200 and r2.json()["counts"]["total"] == 4
        assert r3.status_code == 200 and r3.json()["stance"] == "tight"


def test_high_board_emotion_excludes_crash_severe_and_negative_monitoring(tmp_path):
    days = _days(12)
    target = date.fromisoformat(days[-1])

    # 1) 600001.SH: days[10] 正向触 10d >= +100% 严异，days[11] 正向重点监控期内继续涨停
    seq_bull = [10.0, 10.0, 10.0, 11.0, 12.1, 13.31, 14.64, 16.10, 17.71, 19.48, 21.43, 23.57]
    # 2) 600021.SH: 主板 7 连 -10% 跌停，末日触 -50% 负向严异
    seq_main_crash = [10.0] * 5
    for _ in range(7):
        seq_main_crash.append(round(seq_main_crash[-1] * 0.9, 4))
    # 3) 300021.SZ: 创业板 4 连 -20% 跌停，末日触 -50% 负向严异
    seq_gem_crash = [10.0] * 8
    for _ in range(4):
        seq_gem_crash.append(round(seq_gem_crash[-1] * 0.8, 4))
    # 4) 600022.SH: 前 7 日连跌触负向严异开启负向监控，末日(第8日)反弹 +10% 涨停
    seq_neg_mon_rebound = [10.0] * 4
    for _ in range(7):
        seq_neg_mon_rebound.append(round(seq_neg_mon_rebound[-1] * 0.9, 4))
    seq_neg_mon_rebound.append(round(seq_neg_mon_rebound[-1] * 1.1, 4))
    # 5) 300022.SZ: 创业板负向 same_dir_10d=3 触发严异（10d > -50%）
    seq_neg_same_dir = [10.0, 10.0]
    for factor in (0.835, 0.835, 1.12, 1.12, 0.835, 0.835, 1.12, 1.12, 0.835, 0.835):
        seq_neg_same_dir.append(round(seq_neg_same_dir[-1] * factor, 4))

    series = [
        ("600001.SH", "正向龙头", seq_bull, lambda i: i >= 3, lambda i: max(0, i - 2), lambda _i: False, lambda _i: 0),
        ("600021.SH", "主板暴跌", seq_main_crash, lambda _i: False, lambda _i: 0, lambda i: i >= 5, lambda i: max(0, i - 4)),
        ("300021.SZ", "创业暴跌", seq_gem_crash, lambda _i: False, lambda _i: 0, lambda i: i >= 8, lambda i: max(0, i - 7)),
        ("600022.SH", "暴跌反弹", seq_neg_mon_rebound, lambda i: i == 11, lambda i: 1 if i == 11 else 0, lambda i: 4 <= i <= 10, lambda i: i - 3 if 4 <= i <= 10 else 0),
        ("300022.SZ", "负向同向", seq_neg_same_dir, lambda _i: False, lambda _i: 0, lambda _i: False, lambda _i: 0),
    ]

    for i, d in enumerate(days):
        _write_index_day(tmp_path, d)
        rows = []
        for sym, name, seq, lu_fn, bu_fn, ld_fn, bd_fn in series:
            c = seq[i]
            prev = seq[i - 1] if i > 0 else seq[0]
            rows.append({
                "symbol": sym, "date": date.fromisoformat(d), "name": name,
                "open": c, "high": c, "low": c, "close": c,
                "raw_close": c, "raw_high": c, "raw_low": c,
                "change_pct": c / prev - 1.0, "turnover_rate": 4.0, "volume": 1000.0,
                "momentum_10d": c / seq[0] - 1.0,
                "signal_limit_up": lu_fn(i), "signal_limit_down": ld_fn(i),
                "signal_broken_limit_up": False, "signal_limit_down_recovery": False,
                "consecutive_limit_ups": bu_fn(i), "consecutive_limit_downs": bd_fn(i),
                "quote_ts": None,
            })
        _write_enriched_day(tmp_path, d, rows)

    latest_df = pl.read_parquet(tmp_path / "kline_daily_enriched" / f"date={days[-1]}" / "part.parquet")
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path, db=None),
        enriched_latest_date=lambda: target,
        get_enriched_latest=lambda: (latest_df, target),
        get_enriched_latest_asset=lambda asset, *, end=None: (latest_df, target),
        get_enriched_history=lambda *args: None,
        get_instruments_asset=lambda asset: pl.DataFrame(),
        get_historical_shares=lambda: pl.DataFrame(),
    )

    emotion = build_high_board_emotion(repo, as_of=target)
    groups = {g["id"]: g["stocks"] for g in emotion["groups"]}
    assert [s["symbol"] for s in groups["severe"]] == ["600001.SH"]
    bull_card = groups["severe"][0]
    assert bull_card["key_monitoring"] is not None and bull_card["key_monitoring"]["active"] is True
    assert any(b["code"] == "breakthrough" for b in bull_card["abnormal_badges"])

    all_emotion_syms = {s["symbol"] for g in emotion["groups"] for s in g["stocks"]}
    assert {"600021.SH", "300021.SZ", "300022.SZ"}.isdisjoint(all_emotion_syms)
    assert "600022.SH" not in [s["symbol"] for s in groups["severe"]]
    assert "600022.SH" not in [s["symbol"] for s in groups["ordinary"]]
    rebound_cards = [s for s in groups["approaching"] if s["symbol"] == "600022.SH"]
    if rebound_cards:
        assert rebound_cards[0]["key_monitoring"] is None
        assert not ({"breakthrough", "tripped_severe"} & {b["code"] for b in rebound_cards[0]["abnormal_badges"]})

    # 负向监控期第8日反弹涨停虽在连板梯队中，但不得贴 breakthrough 也不得贴 tripped_severe
    ladder = build_limit_ladder(repo, as_of=target, direction="up")
    assert ladder is not None
    by_sym = {s["symbol"]: s for t in ladder["tiers"] for s in t["stocks"]}
    assert "600022.SH" in by_sym
    rebound_codes = {b["code"] for b in by_sym["600022.SH"]["abnormal_badges"]}
    assert "breakthrough" not in rebound_codes
    assert "tripped_severe" not in rebound_codes
    assert "breakthrough" in {b["code"] for b in by_sym["600001.SH"]["abnormal_badges"]}


def test_high_board_emotion_triggered_rules_and_next_day_severe_reasons(tmp_path):
    """验证次日涨停即触发严重异动标的的 headroom.severe_reasons 与当日触发标的的 triggered_rules。"""
    days = _days(12)
    target = date.fromisoformat(days[-1])

    # 600031.SH: 10日累计已涨 +90%（未触 100%），末日涨停且 3d >= +20% -> ordinary，且次日涨停触 10d 严异
    seq_near_10d = [10.0, 10.0, 10.0, 10.8, 11.6, 12.5, 13.5, 14.5, 15.5, 16.5, 17.3, 19.03]
    for i, d in enumerate(days):
        _write_index_day(tmp_path, d)
        c = seq_near_10d[i]
        prev = seq_near_10d[i - 1] if i > 0 else 10.0
        _write_enriched_day(tmp_path, d, [{
            "symbol": "600031.SH", "date": date.fromisoformat(d), "name": "次日触严异",
            "open": c, "high": c, "low": c, "close": c,
            "raw_close": c, "raw_high": c, "raw_low": c,
            "change_pct": c / prev - 1.0, "turnover_rate": 4.0, "volume": 1000.0,
            "momentum_10d": c / 10.0 - 1.0,
            "signal_limit_up": i == 11, "signal_limit_down": False,
            "signal_broken_limit_up": False, "signal_limit_down_recovery": False,
            "consecutive_limit_ups": 1 if i == 11 else 0, "consecutive_limit_downs": 0,
            "quote_ts": None,
        }])

    latest_df = pl.read_parquet(tmp_path / "kline_daily_enriched" / f"date={days[-1]}" / "part.parquet")
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path, db=None),
        enriched_latest_date=lambda: target,
        get_enriched_latest=lambda: (latest_df, target),
        get_enriched_latest_asset=lambda asset, *, end=None: (latest_df, target),
        get_enriched_history=lambda *args: None,
        get_instruments_asset=lambda asset: pl.DataFrame(),
        get_historical_shares=lambda: pl.DataFrame(),
    )

    emotion = build_high_board_emotion(repo, as_of=target)
    cards = {s["symbol"]: s for g in emotion["groups"] for s in g["stocks"]}
    card = cards["600031.SH"]
    assert card["triggered_rules"] == ["3d"]
    assert card["headroom"]["binding_window"] == "10d"
    assert card["headroom"]["limit_triggers_severe"] is True
    assert card["headroom"]["severe_reasons"] == ["10d"]

    ladder = build_limit_ladder(repo, as_of=target, direction="up")
    assert ladder is not None
    stock = ladder["tiers"][0]["stocks"][0]
    assert stock["headroom"]["severe_reasons"] == ["10d"]
