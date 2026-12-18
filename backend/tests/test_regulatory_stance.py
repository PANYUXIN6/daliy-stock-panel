from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.parquet import ENRICHED_STORAGE_SCHEMA
from app.services.regulatory_stance import (
    evaluate_abnormal_ecology,
    evaluate_regulatory_stance,
    get_regulatory_stance,
    get_regulatory_stance_for_dir,
)


def _days(count: int, start: date = date(2026, 11, 2)) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def test_regulatory_matrix_tight_loose_neutral_and_insufficient_sample():
    window = _days(10)
    as_of = window[-1]

    # 1) 小样本: 无触线无特停 → 明确标注 insufficient_sample
    empty = evaluate_regulatory_stance(
        as_of=as_of, window_days=window, halt_checks=[], severe_events=[],
        pattern_samples={}, recent_5d_dodge_limit_downs=[],
        max_boards_today=3, peak_boards_3d=3,
    )
    assert empty["stance"] == "neutral"
    assert empty["insufficient_sample"] is True
    assert "无高标触线样本" in empty["stance_summary"]

    # 2) 未触线特停 → tight + 叠加高标负溢价跌停 → 退潮预警
    tight = evaluate_regulatory_stance(
        as_of=as_of, window_days=window,
        halt_checks=[{
            "symbol": "603030.SH", "name": "全筑股份", "halt_date": window[-2],
            "kind": "untriggered_halt", "pre_halt_boards": 5, "pre_halt_10d_dev": 0.957,
            "is_matter_halt": False, "is_active_halt": True,
        }],
        severe_events=[],
        pattern_samples={
            "dodge_abnormal": [
                {"symbol": "002579.SZ", "name": "中京电子", "open_pct": 0.001, "close_pct": -0.10, "is_limit_down": True, "is_limit_up": False, "halted": False},
            ],
        },
        recent_5d_dodge_limit_downs=[],
        max_boards_today=4, peak_boards_3d=5,
    )
    assert tight["stance"] == "tight"
    assert tight["emotion_signal"]["code"] == "ebbing_warning"

    # 3) 重大资产重组停牌不计入监管偏紧; 2例触严异不停牌且T+1收涨/晋级 → loose + 空间破局
    loose = evaluate_regulatory_stance(
        as_of=as_of, window_days=window,
        halt_checks=[{
            "symbol": "600001.SH", "name": "重组示例", "halt_date": window[-2],
            "kind": "untriggered_halt", "pre_halt_boards": 4, "is_matter_halt": True,
        }],
        severe_events=[
            {"symbol": "301391.SZ", "name": "卡莱特", "trigger_date": window[-3], "t1_date": window[-2], "t1_halted": False, "t1_close_pct": 0.20, "t1_limit_up": True, "t1_limit_down": False},
            {"symbol": "301391.SZ", "name": "卡莱特", "trigger_date": window[-2], "t1_date": as_of, "t1_halted": False, "t1_close_pct": 0.12, "t1_limit_up": True, "t1_limit_down": False},
        ],
        pattern_samples={
            "breakthrough": [
                {"symbol": "301391.SZ", "name": "卡莱特", "open_pct": 0.08, "close_pct": 0.20, "is_limit_up": True, "is_limit_down": False, "halted": False},
            ],
        },
        recent_5d_dodge_limit_downs=[],
        max_boards_today=5, peak_boards_3d=5,
    )
    assert loose["stance"] == "loose"
    assert loose["emotion_signal"]["code"] == "space_breakthrough"

    # 4) 最高板腰斩(6→3) + 高标批量跌停 → 退潮确认
    ebbing = evaluate_regulatory_stance(
        as_of=as_of, window_days=window,
        halt_checks=[],
        severe_events=[
            {"symbol": "002148.SZ", "name": "北纬科技", "trigger_date": window[-2], "t1_date": as_of, "t1_halted": False, "t1_close_pct": -0.10, "t1_limit_up": False, "t1_limit_down": True},
        ],
        pattern_samples={
            "high_board_relay": [
                {"symbol": "600001.SH", "name": "高标A", "open_pct": -0.05, "close_pct": -0.10, "is_limit_down": True, "is_limit_up": False, "halted": False},
                {"symbol": "600002.SH", "name": "高标B", "open_pct": -0.04, "close_pct": -0.10, "is_limit_down": True, "is_limit_up": False, "halted": False},
            ],
        },
        recent_5d_dodge_limit_downs=[],
        max_boards_today=3, peak_boards_3d=6,
    )
    assert ebbing["stance"] == "neutral"
    assert ebbing["emotion_signal"]["code"] == "ebbing_confirmed"


def test_regulatory_stance_from_parquet_respects_as_of_and_announcement_tag(tmp_path):
    days = _days(12)
    # 写基准指数 000002.SH 平盘 100
    for d in days:
        idx_dir = tmp_path / "kline_index_daily" / f"date={d}"
        idx_dir.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": ["000002.SH"], "date": [date.fromisoformat(d)],
            "close": [100.0], "quote_ts": pl.Series([None], dtype=pl.Int64),
        }).write_parquet(idx_dir / "part.parquet")

    # 600010.SH 连涨 4 板到 days[9], days[10] 未触严异停牌核查; days[11] 仍停牌
    prices = [10.0] * 6 + [11.0, 12.1, 13.31, 14.64]  # days[0..9], 10d涨幅 +46.4% < 100%
    for i, d in enumerate(days):
        rows = []
        if i < 10:
            c = prices[i]
            prev = prices[i - 1] if i > 0 else 10.0
            is_lu = i >= 6
            boards = i - 5 if is_lu else 0
            rows.append({
                "symbol": "600010.SH", "date": date.fromisoformat(d), "name": "特停高标",
                "open": c, "high": c, "low": c, "close": c, "raw_close": c, "raw_high": c, "raw_low": c,
                "change_pct": c / prev - 1.0, "turnover_rate": 5.0, "volume": 1000.0,
                "momentum_10d": c / 10.0 - 1.0, "signal_limit_up": is_lu, "signal_limit_down": False,
                "consecutive_limit_ups": boards, "quote_ts": None,
            })
        # 另放一只正常交易股以保持分区非空
        rows.append({
            "symbol": "600000.SH", "date": date.fromisoformat(d), "name": "普通股",
            "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "raw_close": 10.0, "raw_high": 10.1, "raw_low": 9.9,
            "change_pct": 0.0, "turnover_rate": 1.0, "volume": 500.0,
            "momentum_10d": 0.0, "signal_limit_up": False, "signal_limit_down": False,
            "consecutive_limit_ups": 0, "quote_ts": None,
        })
        pdir = tmp_path / "kline_daily_enriched" / f"date={d}"
        pdir.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(
            rows,
            schema_overrides={"quote_ts": pl.Int64, "consecutive_limit_ups": pl.UInt32},
        ).write_parquet(pdir / "part.parquet")

    # 写入停牌证据与停牌核查公告快照
    ts_dir = tmp_path / "trading_status"
    ts_dir.mkdir(parents=True, exist_ok=True)
    for d in (days[10], days[11]):
        (ts_dir / f"{d}.json").write_text(json.dumps([
            {"symbol": "600010.SH", "date": d, "confirmed": True}
        ]), encoding="utf-8")

    ann_dir = tmp_path / "announcements" / "stocks"
    ann_dir.mkdir(parents=True, exist_ok=True)
    (ann_dir / "600010.SH.json").write_text(json.dumps({
        "symbol": "600010.SH", "fetched_at": "2026-11-20T18:00:00+08:00", "window": None,
        "items": [{"title": "关于股票交易异常波动停牌核查的公告", "published_at": days[10]}],
    }, ensure_ascii=False), encoding="utf-8")

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        enriched_latest_date=lambda: date.fromisoformat(days[-1]),
        get_enriched_latest=lambda: (pl.DataFrame(), None),
    )

    # 回看 days[9]（停牌前一日）：严禁未来函数，不能看到 days[10] 的停牌
    before = get_regulatory_stance(repo, as_of=date.fromisoformat(days[9]))
    assert before["halt_checks"] == []
    assert before["stance"] == "neutral"

    # 查看 days[10]（停牌当日）：精准捕获未触线特停并标注“停牌核查”
    on_halt = get_regulatory_stance(repo, as_of=date.fromisoformat(days[10]))
    assert on_halt["stance"] == "tight"
    assert len(on_halt["halt_checks"]) == 1
    hc = on_halt["halt_checks"][0]
    assert hc["symbol"] == "600010.SH"
    assert hc["kind"] == "untriggered_halt"
    assert hc["announcement_tag"] == "停牌核查"
    assert hc["is_active_halt"] is True


def _write_15col_enriched(root, d_str: str, rows: list[dict]) -> None:
    pdir = root / "kline_daily_enriched" / f"date={d_str}"
    pdir.mkdir(parents=True, exist_ok=True)
    df = pl.DataFrame(rows, schema=ENRICHED_STORAGE_SCHEMA)
    assert set(df.columns) == set(ENRICHED_STORAGE_SCHEMA)
    df.write_parquet(pdir / "part.parquet")


def _write_instruments(root, items: list[tuple[str, str]]) -> None:
    idir = root / "instruments"
    idir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [s for s, _ in items],
        "name": [n for _, n in items],
        "type": ["stock"] * len(items),
        "security_type": ["a_share"] * len(items),
        "is_st": [False] * len(items),
    }).write_parquet(idir / "instruments.parquet")


def _write_flat_sh_index(root, days: list[str]) -> None:
    for d in days:
        idx_dir = root / "kline_index_daily" / f"date={d}"
        idx_dir.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": ["000002.SH"], "date": [date.fromisoformat(d)],
            "close": [100.0], "quote_ts": pl.Series([None], dtype=pl.Int64),
        }).write_parquet(idx_dir / "part.parquet")


def _bar15(sym: str, d_str: str, close: float, *, open_p: float | None = None, high: float | None = None,
           low: float | None = None, boards_up: int = 0, boards_down: int = 0, turnover: float = 5.0) -> dict:
    op = open_p if open_p is not None else close
    hi = high if high is not None else max(op, close)
    lo = low if low is not None else min(op, close)
    return {
        "symbol": sym, "date": date.fromisoformat(d_str),
        "open": op, "high": hi, "low": lo, "close": close,
        "volume": 1000.0, "amount": close * 1000.0,
        "raw_close": close, "raw_high": hi, "raw_low": lo,
        "turnover_rate": turnover,
        "consecutive_limit_ups": boards_up,
        "consecutive_limit_downs": boards_down,
        "quote_ts": None,
    }


def test_regulatory_stance_strict_15col_loose_breakthrough_dodge_and_neg_mon_excluded(tmp_path):
    days = _days(16)
    _write_flat_sh_index(tmp_path, days)
    _write_instruments(tmp_path, [
        ("600001.SH", "破局龙头甲"),
        ("600002.SH", "破局龙头乙"),
        ("600003.SH", "绕线套利股"),
        ("600022.SH", "暴跌反弹股"),
    ])

    # 600001.SH: days[6..15] 连续涨停，days[13] 触 10d >= +100% 正向严异(21.436)，days[14]/days[15] 继续涨停晋级
    p_drag1 = [10.0] * 6
    for _ in range(10):
        p_drag1.append(round(p_drag1[-1] * 1.10, 4))
    # 600002.SH: days[7..14] 连续涨停，days[14] 触 10d >= +100% 正向严异，days[15] 高开 +3% 收 +5%
    p_drag2 = [10.0] * 7
    for _ in range(8):
        p_drag2.append(round(p_drag2[-1] * 1.10, 4))
    p_drag2.append(round(p_drag2[-1] * 1.05, 4))
    # 600003.SH: days[12]=10.6, days[13]=11.25, days[14]=11.95 (绕一般异动 3d=19.5%), days[15]=12.428 (+4%)
    p_dodge = [10.0] * 12 + [10.6, 11.25, 11.95, round(11.95 * 1.04, 4)]
    # 600022.SH: days[7..13] 7连 -10% 跌停触负向严异，days[14] 负向监控期反弹涨停(+10%)，days[15] +2%
    p_crash = [10.0] * 7
    for _ in range(7):
        p_crash.append(round(p_crash[-1] * 0.90, 4))
    p_crash.append(round(p_crash[-1] * 1.10, 4))
    p_crash.append(round(p_crash[-1] * 1.02, 4))

    for i, d in enumerate(days):
        rows = [
            _bar15("600001.SH", d, p_drag1[i], boards_up=max(0, i - 5)),
            _bar15(
                "600002.SH", d, p_drag2[i],
                open_p=round(p_drag2[i - 1] * 1.03, 4) if i == 15 else p_drag2[i],
                boards_up=(i - 6 if 7 <= i <= 14 else 0),
            ),
            _bar15("600003.SH", d, p_dodge[i], boards_up=0),
            _bar15(
                "600022.SH", d, p_crash[i],
                boards_up=(1 if i == 14 else 0),
                boards_down=(i - 6 if 7 <= i <= 13 else 0),
            ),
        ]
        _write_15col_enriched(tmp_path, d, rows)

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        enriched_latest_date=lambda: date.fromisoformat(days[-1]),
        get_enriched_latest=lambda: (pl.DataFrame(), None),
    )
    res = get_regulatory_stance(repo, as_of=date.fromisoformat(days[-1]))

    assert res["stance"] == "loose"
    sev = res["severe_tolerance"]
    assert sev["t1_positive_count"] >= 2
    assert sev["t1_avg_close_pct"] is not None and sev["t1_avg_close_pct"] > 0.05
    sev_by_sym = {s["symbol"]: s for s in sev["samples"]}
    assert set(sev_by_sym) == {"600001.SH", "600002.SH"}
    assert sev_by_sym["600001.SH"]["name"] == "破局龙头甲"
    assert sev_by_sym["600001.SH"]["t1_limit_up"] is True
    assert sev_by_sym["600001.SH"]["t1_close_pct"] == pytest.approx(0.10, abs=1e-3)
    assert sev_by_sym["600002.SH"]["t1_close_pct"] == pytest.approx(0.05, abs=1e-3)

    # 3板+接力池 / 破局池 / 绕异动池均在 15 列存储口径下有效；负向监控反弹股不得混入破局池
    relay = res["pattern_premiums"]["high_board_relay"]
    assert {s["symbol"] for s in relay["samples"]} == {"600001.SH", "600002.SH"}
    assert relay["promo_count"] == 1

    brk = res["pattern_premiums"]["breakthrough"]
    brk_syms = {s["symbol"] for s in brk["samples"]}
    assert {"600001.SH", "600002.SH"}.issubset(brk_syms)
    assert "600022.SH" not in brk_syms
    assert brk["promo_count"] == 1

    dodge = res["pattern_premiums"]["dodge_abnormal"]
    assert [s["symbol"] for s in dodge["samples"]] == ["600003.SH"]
    assert dodge["samples"][0]["close_pct"] == pytest.approx(0.04, abs=1e-3)


def test_regulatory_stance_strict_15col_ebbing_confirmed(tmp_path):
    days = _days(12)
    _write_flat_sh_index(tmp_path, days)
    _write_instruments(tmp_path, [
        ("600011.SH", "高标一"),
        ("600012.SH", "高标二"),
        ("600013.SH", "补涨低标"),
    ])

    # 600011/600012 在 days[5..10] 走到 6 连板，days[11] 集体 -10% 跌停；600013 在 days[11] 3 连板
    p_hi = [10.0] * 5
    for _ in range(6):
        p_hi.append(round(p_hi[-1] * 1.10, 4))
    p_hi.append(round(p_hi[-1] * 0.90, 4))
    p_lo = [10.0] * 9
    for _ in range(3):
        p_lo.append(round(p_lo[-1] * 1.10, 4))

    for i, d in enumerate(days):
        rows = [
            _bar15(
                "600011.SH", d, p_hi[i],
                boards_up=(i - 4 if 5 <= i <= 10 else 0),
                boards_down=(1 if i == 11 else 0),
            ),
            _bar15(
                "600012.SH", d, p_hi[i],
                boards_up=(i - 4 if 5 <= i <= 10 else 0),
                boards_down=(1 if i == 11 else 0),
            ),
            _bar15("600013.SH", d, p_lo[i], boards_up=(i - 8 if i >= 9 else 0)),
        ]
        _write_15col_enriched(tmp_path, d, rows)

    # 模拟冷启动时 repo.get_enriched_latest 返回不含涨跌停列的正式帧，不得覆盖磁盘正式行
    partial_latest = pl.DataFrame({
        "symbol": ["600011.SH", "600012.SH", "600013.SH"],
        "date": [date.fromisoformat(days[-1])] * 3,
        "close": [p_hi[-1], p_hi[-1], p_lo[-1]],
        "quote_ts": pl.Series([None, None, None], dtype=pl.Int64),
    })
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        enriched_latest_date=lambda: date.fromisoformat(days[-1]),
        get_enriched_latest=lambda: (partial_latest, date.fromisoformat(days[-1])),
    )
    res = get_regulatory_stance(repo, as_of=date.fromisoformat(days[-1]))
    assert res["emotion_signal"]["peak_boards_3d"] == 6
    assert res["emotion_signal"]["max_boards_today"] == 3
    assert res["pattern_premiums"]["high_board_relay"]["limit_down_count"] == 2
    assert res["emotion_signal"]["code"] == "ebbing_confirmed"


def test_regulatory_stance_cache_invalidates_on_announcement_snapshot_refresh(tmp_path):
    days = _days(12)
    _write_flat_sh_index(tmp_path, days)
    _write_instruments(tmp_path, [("600010.SH", "停牌高标"), ("600000.SH", "普通股")])

    prices = [10.0] * 6 + [11.0, 12.1, 13.31, 14.64]
    for i, d in enumerate(days):
        rows = [_bar15("600000.SH", d, 10.0)]
        if i < 10:
            rows.append(_bar15("600010.SH", d, prices[i], boards_up=(i - 5 if i >= 6 else 0)))
        _write_15col_enriched(tmp_path, d, rows)

    ts_dir = tmp_path / "trading_status"
    ts_dir.mkdir(parents=True, exist_ok=True)
    for d in (days[10], days[11]):
        (ts_dir / f"{d}.json").write_text(
            json.dumps([{"symbol": "600010.SH", "date": d, "confirmed": True}]),
            encoding="utf-8",
        )

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        enriched_latest_date=lambda: date.fromisoformat(days[-1]),
        get_enriched_latest=lambda: (pl.DataFrame(), None),
    )
    target = date.fromisoformat(days[10])

    # 1) 本地无任何公告快照 → 写入缓存，停牌定性为未触线监管停牌 (tight)
    first = get_regulatory_stance(repo, as_of=target)
    assert first["stance"] == "tight"
    assert len(first["halt_checks"]) == 1
    assert first["halt_checks"][0]["is_matter_halt"] is False
    assert first["halt_checks"][0]["announcement_tag"] is None

    # 2) 首次落盘重大资产重组公告快照 → 缓存自动失效，切换为重组停牌 (非 tight)
    ann_dir = tmp_path / "announcements" / "stocks"
    ann_dir.mkdir(parents=True, exist_ok=True)
    ann_file = ann_dir / "600010.SH.json"
    ann_file.write_text(json.dumps({
        "symbol": "600010.SH", "fetched_at": "2026-11-20T18:00:00+08:00", "window": None,
        "items": [{"title": "关于筹划重大资产重组停牌的公告", "published_at": days[10]}],
    }, ensure_ascii=False), encoding="utf-8")

    second = get_regulatory_stance(repo, as_of=target)
    assert second["stance"] == "neutral"
    assert second["halt_checks"][0]["is_matter_halt"] is True
    assert second["halt_checks"][0]["announcement_tag"] == "重组/事项停牌"

    # 3) 覆盖更新既有公告快照为停牌核查 → 缓存再次失效并恢复 tight
    ann_file.write_text(json.dumps({
        "symbol": "600010.SH", "fetched_at": "2026-11-20T19:00:00+08:00", "window": None,
        "items": [{"title": "关于股票交易异常波动停牌核查的公告（更新版）", "published_at": days[10]}],
    }, ensure_ascii=False), encoding="utf-8")

    third = get_regulatory_stance(repo, as_of=target)
    assert third["stance"] == "tight"
    assert third["halt_checks"][0]["is_matter_halt"] is False
    assert third["halt_checks"][0]["announcement_tag"] == "停牌核查"


def test_regulatory_stance_cache_invalidates_on_older_partition_inplace_repair(tmp_path):
    """回归 [P2 #18]: 4~90 个交易日内原位修补历史分区（不改变父目录 mtime）必须可靠失效缓存。"""
    import os

    days = _days(14)
    _write_flat_sh_index(tmp_path, days)
    _write_instruments(tmp_path, [("600010.SH", "测试股"), ("600000.SH", "基准股")])

    # 初始：所有交易日均平盘无涨停无异动 -> stance=neutral, insufficient_sample=True
    for d in days:
        _write_15col_enriched(tmp_path, d, [
            _bar15("600000.SH", d, 10.0),
            _bar15("600010.SH", d, 10.0),
        ])

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        enriched_latest_date=lambda: date.fromisoformat(days[-1]),
        get_enriched_latest=lambda: (pl.DataFrame(), None),
    )
    target = date.fromisoformat(days[-1])

    first = get_regulatory_stance(repo, as_of=target)
    assert first["stance"] == "neutral"
    assert first["halt_checks"] == []

    # 在距 as_of 6 个交易日之前（超出最近 3 日窗口）原位修补 enriched 分区 + 停牌文件：
    # 600010.SH 在 days[5..7] 走 3 连板后于 days[8] 停牌（days[8] 距 days[13] 为 5 个交易日）
    repaired_prices = {days[5]: (11.0, 1), days[6]: (12.1, 2), days[7]: (13.31, 3)}
    for d_str, (px, boards) in repaired_prices.items():
        part = tmp_path / "kline_daily_enriched" / f"date={d_str}" / "part.parquet"
        prev_mt = part.stat().st_mtime_ns
        _write_15col_enriched(tmp_path, d_str, [
            _bar15("600000.SH", d_str, 10.0),
            _bar15("600010.SH", d_str, px, boards_up=boards),
        ])
        st = part.stat()
        if st.st_mtime_ns == prev_mt:
            os.utime(part, ns=(st.st_atime_ns, prev_mt + 10_000_000))

    # 原位覆写 days[8] 剔除 600010.SH 并标记停牌（同样早于最近 3 日窗口）
    halt_day = days[8]
    halt_part = tmp_path / "kline_daily_enriched" / f"date={halt_day}" / "part.parquet"
    prev_halt_mt = halt_part.stat().st_mtime_ns
    _write_15col_enriched(tmp_path, halt_day, [_bar15("600000.SH", halt_day, 10.0)])
    st = halt_part.stat()
    if st.st_mtime_ns == prev_halt_mt:
        os.utime(halt_part, ns=(st.st_atime_ns, prev_halt_mt + 10_000_000))

    ts_dir = tmp_path / "trading_status"
    ts_dir.mkdir(parents=True, exist_ok=True)
    (ts_dir / f"{halt_day}.json").write_text(
        json.dumps([{"symbol": "600010.SH", "date": halt_day, "confirmed": True}]),
        encoding="utf-8",
    )

    second = get_regulatory_stance(repo, as_of=target)
    assert second["stance"] == "tight"
    assert len(second["halt_checks"]) == 1
    assert second["halt_checks"][0]["halt_date"] == halt_day


def test_abnormal_ecology_strict_if_elif_priority_matrix():
    good_severe = [
        {"has_5d_data": True, "has_5d_limit_down": False, "has_5d_new_high": True, "t3_return": 0.08},
        {"has_5d_data": True, "has_5d_limit_down": False, "has_5d_new_high": True, "t3_return": 0.06},
        {"has_5d_data": True, "has_5d_limit_down": False, "has_5d_new_high": False, "t3_return": 0.04},
        # Halted all 5 days -> must be excluded from severe_sample_count
        {"has_5d_data": False, "has_5d_limit_down": True, "has_5d_new_high": None, "t3_return": None},
    ]
    good_dodge = [
        {"t3_return": 0.12},
        {"t3_return": 0.10},
        {"t3_return": 0.09},
    ]

    # 1) tight -> strict overrides everything
    s1 = evaluate_abnormal_ecology(stance_10d="tight", severe_events_20d=good_severe, dodge_events_20d=good_dodge)
    assert s1["regime"] == "strict"
    assert s1["stance_10d"] == "tight"
    assert s1["severe_sample_count"] == 3
    assert s1["severe_5d_limit_down_rate"] == pytest.approx(0.0)
    assert s1["severe_5d_new_high_rate"] == pytest.approx(2 / 3)

    # 2) loose + valid severe metrics -> multi_wave_tolerant overrides bypass_preferred
    s2 = evaluate_abnormal_ecology(stance_10d="loose", severe_events_20d=good_severe, dodge_events_20d=good_dodge)
    assert s2["regime"] == "multi_wave_tolerant"

    # 3) neutral (or loose failing severe thresholds) + dodge > 3% and > severe_3d -> bypass_preferred
    s3 = evaluate_abnormal_ecology(stance_10d="neutral", severe_events_20d=good_severe, dodge_events_20d=good_dodge)
    assert s3["regime"] == "bypass_preferred"
    assert s3["dodge_sample_count"] == 3
    assert s3["dodge_3d_avg_premium"] == pytest.approx((0.12 + 0.10 + 0.09) / 3, abs=1e-6)

    # 3b) severe_3d_avg_premium is None -> bypass_preferred still triggers when dodge > 3%
    s3b = evaluate_abnormal_ecology(stance_10d="neutral", severe_events_20d=[], dodge_events_20d=good_dodge)
    assert s3b["regime"] == "bypass_preferred"

    # 3c) dodge <= severe_3d -> neutral
    weak_dodge = [{"t3_return": 0.04}, {"t3_return": 0.05}, {"t3_return": 0.05}]
    s3c = evaluate_abnormal_ecology(stance_10d="neutral", severe_events_20d=good_severe, dodge_events_20d=weak_dodge)
    assert s3c["regime"] == "neutral"

    # 4) small samples (< 3) -> neutral
    s4 = evaluate_abnormal_ecology(stance_10d="loose", severe_events_20d=good_severe[:2], dodge_events_20d=good_dodge[:2])
    assert s4["regime"] == "neutral"


def test_regulatory_stance_for_dir_25d_lagged_windows_zero_lookahead(tmp_path):
    days = _days(30, start=date(2026, 9, 1))
    _write_flat_sh_index(tmp_path, days)
    _write_instruments(tmp_path, [
        ("600001.SH", "多波龙头一"),
        ("600002.SH", "多波龙头二"),
        ("600003.SH", "多波龙头三"),
        ("600004.SH", "停牌排除股"),
        ("600005.SH", "近四日严异股"),
        ("600006.SH", "绕严异标杆"),
    ])

    def _ramp_series(trigger_idx: int, *, after_mults: list[float], halt_after: bool = False):
        # 8连板(+10% each -> 10d +114.36% >= 100%) ending on trigger_idx
        start = trigger_idx - 7
        out = {}
        px = 10.0
        for i, d in enumerate(days):
            if i < start:
                out[d] = (10.0, 0, False)
            elif i <= trigger_idx:
                px = round(px * 1.10, 4)
                out[d] = (px, i - start + 1, False)
            else:
                off = i - trigger_idx
                if halt_after and off <= 5:
                    out[d] = None
                else:
                    m = after_mults[off - 1] if off - 1 < len(after_mults) else 1.0
                    px = round(px * m, 4)
                    out[d] = (px, 1 if m >= 1.099 else 0, m <= 0.901)
        return out

    # D = days[29]; severe window [D-24..D-5] = days[5..24]; recent 10d stance = days[20..29]
    # 600001 triggers at days[14] (D-15): +5% on t+1..t+3 (new high, no limit-down)
    s1 = _ramp_series(14, after_mults=[1.05, 1.03, 1.02, 1.0, 1.0])
    # 600002 triggers at days[21] (D-8, in both 10d stance AND [D-24..D-5]): +10% T+1 promo, new high
    s2 = _ramp_series(21, after_mults=[1.10, 1.03, 1.02, 1.0, 1.0])
    # 600003 triggers at days[22] (D-7, in both 10d stance AND [D-24..D-5]): +10% T+1 promo, new high
    s3 = _ramp_series(22, after_mults=[1.10, 1.02, 1.01, 1.0, 1.0])
    # 600004 triggers at days[16] (D-13) then halted for all 5 days days[17..21] -> excluded from 5d sample
    s4 = _ramp_series(16, after_mults=[1.0] * 5, halt_after=True)
    # 600005 triggers at days[26] (D-3, outside [D-24..D-5]!) -> must NOT enter severe_sample_count (zero lookahead)
    s5 = _ramp_series(26, after_mults=[0.90, 0.90, 0.90])
    # 600006 ramps days[15..21] to 18.8 (+88%), so on days[22] (D-7 in [D-22..D-3]) a +10% limit-up would
    # exceed +100% (today_sev_tight=True); closing at 19.6 (+4.25%, 10d=+96%) dodges severe -> dodge_severe!
    # Then t+1..t+3 (days[23..25]) gain +3% each -> t3_return > +9%.
    s6_px = {}
    ramp_6 = [11.0, 12.1, 13.31, 14.64, 16.10, 17.50, 18.80]
    px6 = 10.0
    for i, d in enumerate(days):
        if i < 15:
            s6_px[d] = (10.0, 0)
        elif i <= 21:
            px6 = ramp_6[i - 15]
            s6_px[d] = (px6, 0)
        elif i == 22:
            px6 = 19.60
            s6_px[d] = (px6, 0)
        elif i <= 25:
            px6 = round(px6 * 1.03, 4)
            s6_px[d] = (px6, 0)
        else:
            s6_px[d] = (px6, 0)

    ts_dir = tmp_path / "trading_status"
    ts_dir.mkdir(parents=True, exist_ok=True)
    for d in days[17:22]:
        (ts_dir / f"{d}.json").write_text(
            json.dumps([{"symbol": "600004.SH", "date": d, "confirmed": True}]),
            encoding="utf-8",
        )

    series_map = {"600001.SH": s1, "600002.SH": s2, "600003.SH": s3, "600004.SH": s4, "600005.SH": s5}
    for d in days:
        rows = []
        for sym, smap in series_map.items():
            item = smap[d]
            if item is None:
                continue
            px, bu, is_ld = item
            rows.append(_bar15(sym, d, px, boards_up=bu, boards_down=(1 if is_ld else 0)))
        px6, bu6 = s6_px[d]
        rows.append(_bar15("600006.SH", d, px6, boards_up=bu6))
        _write_15col_enriched(tmp_path, d, rows)

    as_of_d = date.fromisoformat(days[-1])
    res = get_regulatory_stance_for_dir(tmp_path, as_of_d, window=25, live_as_of_frame=None)
    assert res["stance"] == "loose"
    assert res["window_days"] == 10  # 10d stance window invariant preserved
    eco = res["abnormal_ecology"]
    assert eco["stance_10d"] == "loose"
    # s1, s2, s3 each triggered on days[14], days[21], days[22] (all within [D-24..D-5]);
    # s4 halted all 5 days (excluded); s5 triggered at D-3 (excluded, zero lookahead)
    assert eco["severe_sample_count"] >= 3
    assert eco["severe_5d_limit_down_rate"] == pytest.approx(0.0)
    assert eco["severe_5d_new_high_rate"] == pytest.approx(1.0)
    assert eco["regime"] == "multi_wave_tolerant"
    assert eco["dodge_sample_count"] >= 1
    assert eco["dodge_3d_avg_premium"] is not None and eco["dodge_3d_avg_premium"] > 0.05

    # Earlier as_of=days[15] cannot see days[21..29] events (zero lookahead)
    early = get_regulatory_stance_for_dir(tmp_path, date.fromisoformat(days[15]), window=25, live_as_of_frame=None)
    assert early["abnormal_ecology"]["severe_sample_count"] == 0
    assert early["abnormal_ecology"]["dodge_sample_count"] == 0
    assert early["abnormal_ecology"]["regime"] == "neutral"


def test_regulatory_stance_10d_dodge_events_retains_non_yesterday_samples_without_changing_stance(tmp_path):
    """近 10 日窗口内非昨日绕异动事件必须保留于 dodge_events，且不改变昨日战法样本与 10 日 stance 口径。"""
    days = _days(18, start=date(2026, 10, 1))
    _write_flat_sh_index(tmp_path, days)
    _write_instruments(tmp_path, [
        ("600031.SH", "多日前绕异动标杆"),
        ("600032.SH", "昨日绕异动股"),
    ])

    # D = days[17]; 近 10 日窗口 = days[8..17]
    # 600031.SH 在 days[10..11] 连板(2板) 并在 days[12] (D-5，非昨日!) 收 11.95 绕一般异动(3d=+19.5%)，之后横盘
    p_early_dodge = [10.0] * 10 + [10.6, 11.25, 11.95, 12.20, 12.40, 12.60, 12.70, 12.80]
    # 600032.SH 在 days[16] (D-1 昨日) 绕一般异动(3d=+19.5%)，days[17] 收涨 +3%
    p_yest_dodge = [10.0] * 14 + [10.6, 11.25, 11.95, round(11.95 * 1.03, 4)]

    for i, d in enumerate(days):
        row1 = _bar15(
            "600031.SH",
            d,
            p_early_dodge[i],
            boards_up=(i - 9 if i in (10, 11) else 0),
        )
        row1["amount"] = 9.5e8 if i == 12 else 3.0e8
        row2 = _bar15("600032.SH", d, p_yest_dodge[i], boards_up=0)
        row2["amount"] = 2.0e8
        _write_15col_enriched(tmp_path, d, [row1, row2])

    res = get_regulatory_stance_for_dir(tmp_path, date.fromisoformat(days[-1]), window=25, live_as_of_frame=None)
    # 既有昨日战法样本只含昨日绕异动（不含 D-5），10 日 stance 不受影响
    assert [s["symbol"] for s in res["pattern_premiums"]["dodge_abnormal"]["samples"]] == ["600032.SH"]
    assert res["stance"] == "neutral"

    # 新增独立近 10 日 dodge_events 同时保留 D-5 与 D-1 绕异动事件及排序字段
    dodge_by_key = {(e["symbol"], e["event_date"]): e for e in res["dodge_events"]}
    assert ("600031.SH", days[12]) in dodge_by_key
    assert ("600032.SH", days[16]) in dodge_by_key
    ev_early = dodge_by_key[("600031.SH", days[12])]
    assert ev_early["name"] == "多日前绕异动标杆"
    assert ev_early["max_consecutive_limit_ups"] == 2
    assert ev_early["amount"] == pytest.approx(9.5e8)
    assert ev_early["t1_date"] == days[13]
    assert ev_early["t1_halted"] is False
    assert ev_early["t1_close_pct"] == pytest.approx(12.20 / 11.95 - 1.0, abs=1e-5)
