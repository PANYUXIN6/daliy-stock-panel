"""盘后四指数分钟自动核验与补采确定性回归（设计文档 §6 第一、二行全覆盖）。"""
from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app.services import kline_sync, ordinary_minute, preferences, recap_minutes
from app.services.index_const import CORE_INDEX_SYMBOLS
from app.services.pipeline_jobs import JobCancelledError
from app.tickflow import rate_limits
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository

DAYS_6 = [
    "2026-12-17",
    "2026-12-18",
    "2026-12-21",
    "2026-12-22",
    "2026-12-23",
    "2026-12-24",
]
BASE_CLOSE = {
    "000001.SH": 3583.72,
    "399001.SZ": 11234.56,
    "399006.SZ": 2345.67,
    "000680.SH": 1456.78,
}


def _write_calendar(data_dir: Path, days: list[str] = DAYS_6) -> None:
    path = data_dir / "calendar" / "trading_days.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"days": days, "start": days[0], "end": days[-1]}),
        encoding="utf-8",
    )


def _write_daily(
    data_dir: Path,
    day: str,
    closes: dict[str, float] | None = None,
    *,
    quote_ts: dict[str, int | None] | None = None,
) -> None:
    closes = BASE_CLOSE if closes is None else closes
    quote_ts = quote_ts or {}
    d = date.fromisoformat(day)
    rows = [
        {
            "symbol": sym,
            "date": d,
            "open": px,
            "high": px + 5.0,
            "low": px - 5.0,
            "close": px,
            "volume": 1000.0,
            "amount": 1_000_000.0,
            "quote_ts": quote_ts.get(sym),
        }
        for sym, px in closes.items()
    ]
    out = data_dir / "kline_index_daily" / f"date={day}" / "part.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows, schema_overrides={"quote_ts": pl.Int64}).write_parquet(out)


def _minute_frame(
    symbol: str,
    day: str,
    close: float,
    *,
    mode: str = "end240",
    drop_minutes: set[int] | None = None,
    second_override: dict[int, int] | None = None,
    bad_close_at: dict[int, float] | None = None,
) -> pl.DataFrame:
    if mode == "end240":
        slots = [*range(571, 691), *range(781, 901)]
    elif mode == "end241":
        slots = [570, *range(571, 691), *range(781, 901)]
    elif mode == "start240":
        slots = [*range(570, 690), *range(780, 900)]
    elif mode == "end239_no_1500":
        slots = [*range(571, 691), *range(781, 900)]
    elif mode == "start239_no_1459":
        slots = [*range(570, 690), *range(780, 899)]
    else:
        raise ValueError(f"unknown mode: {mode}")
    drop = drop_minutes or set()
    sec_ov = second_override or {}
    bad_c = bad_close_at or {}
    base = datetime.fromisoformat(f"{day}T00:00:00")
    rows = []
    for m in slots:
        if m in drop:
            continue
        dt = base + timedelta(minutes=m, seconds=sec_ov.get(m, 0))
        px = bad_c.get(m, close)
        rows.append({
            "symbol": symbol,
            "datetime": dt,
            "open": px,
            "high": px,
            "low": px,
            "close": px,
            "volume": 10.0,
            "amount": 100.0,
        })
    return pl.DataFrame(rows)


def _write_minutes(data_dir: Path, frames: list[pl.DataFrame]) -> None:
    if not frames:
        return
    kline_sync._write_minute_partition(
        pl.concat(frames, how="diagonal_relaxed"),
        data_dir / "kline_index_minute",
    )


@pytest.fixture(autouse=True)
def _isolate_prefs(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "_path", lambda: tmp_path / "preferences.json")
    preferences._invalidate_cache()
    yield
    preferences._invalidate_cache()


def _caps(rpm: int | None = None, batch: int = 100) -> CapabilitySet:
    return CapabilitySet({Cap.KLINE_MINUTE_BATCH: CapabilityLimits(batch=batch, rpm=rpm)})


def test_verifier_rejects_1459_missing_close_midday_gap_and_close_mismatch(tmp_path):
    day = DAYS_6[-1]
    _write_daily(tmp_path, day)
    frames = [
        # 000001.SH: 终点标签停在 14:59 缺 15:00 收盘（239 根）
        _minute_frame("000001.SH", day, BASE_CLOSE["000001.SH"], mode="end239_no_1500"),
        # 399001.SZ: 盘中 10:15 断档 1 分钟
        _minute_frame("399001.SZ", day, BASE_CLOSE["399001.SZ"], mode="end240", drop_minutes={615}),
        # 399006.SZ: 末根收盘与正式日线偏差 > 0.01 + 1e-9
        _minute_frame("399006.SZ", day, BASE_CLOSE["399006.SZ"] + 0.02, mode="end240"),
        # 000680.SH: 秒非零
        _minute_frame("000680.SH", day, BASE_CLOSE["000680.SH"], mode="end240", second_override={600: 5}),
    ]
    _write_minutes(tmp_path, frames)

    insp = recap_minutes.inspect_core_index_minutes(tmp_path, [day])
    assert insp["valid"] == {}
    assert insp["gaps"]["000001.SH"] == {day: recap_minutes.GAP_INCOMPLETE_MINUTES}
    assert insp["gaps"]["399001.SZ"] == {day: recap_minutes.GAP_INCOMPLETE_MINUTES}
    assert insp["gaps"]["399006.SZ"] == {day: recap_minutes.GAP_CLOSE_MISMATCH}
    assert insp["gaps"]["000680.SH"] == {day: recap_minutes.GAP_INCOMPLETE_MINUTES}


def test_verifier_accepts_240_start_labeled_ending_at_1459(tmp_path):
    day = DAYS_6[-1]
    _write_daily(tmp_path, day)
    frames = [
        _minute_frame(sym, day, BASE_CLOSE[sym], mode="start240")
        for sym in CORE_INDEX_SYMBOLS
    ]
    _write_minutes(tmp_path, frames)

    insp = recap_minutes.inspect_core_index_minutes(tmp_path, [day])
    assert len(insp["valid"]) == 4
    assert insp["missing_pairs"] == []
    for sym in CORE_INDEX_SYMBOLS:
        sess, reason = recap_minutes.verify_minute_day_frame(
            _minute_frame(sym, day, BASE_CLOSE[sym], mode="start240"),
            sym,
            day,
            {"close": BASE_CLOSE[sym]},
        )
        assert sess is not None and reason is None


def test_verifier_accepts_exact_0_01_ieee754_close_difference_and_rejects_larger(tmp_path):
    day = DAYS_6[-1]
    # IEEE 754: abs(3583.73 - 3583.72) == 0.010000000000218279 > 0.01，必须通过 <= 0.01 + 1e-9
    assert abs(3583.73 - 3583.72) > 0.01
    _write_daily(tmp_path, day, {**BASE_CLOSE, "000001.SH": 3583.72})
    df_exact = _minute_frame("000001.SH", day, 3583.73, mode="end240")
    df_over = _minute_frame("000001.SH", day, 3583.731, mode="end240")

    sess_ok, reason_ok = recap_minutes.verify_minute_day_frame(
        df_exact, "000001.SH", day, {"close": 3583.72}
    )
    assert sess_ok is not None and reason_ok is None

    sess_bad, reason_bad = recap_minutes.verify_minute_day_frame(
        df_over, "000001.SH", day, {"close": 3583.72}
    )
    assert sess_bad is None and reason_bad == recap_minutes.GAP_CLOSE_MISMATCH

    _write_minutes(tmp_path, [df_exact])
    insp = recap_minutes.inspect_core_index_minutes(tmp_path, [day])
    assert ("000001.SH", day) in insp["valid"]
    facts = recap_minutes.minute_facts([day], insp["history"], insp["bars"])
    assert facts["indices"]["000001.SH"]["gaps"] == {}


def test_all_24_pairs_complete_makes_zero_network_calls(tmp_path, monkeypatch):
    _write_calendar(tmp_path, DAYS_6)
    for d in DAYS_6:
        _write_daily(tmp_path, d)
        _write_minutes(
            tmp_path,
            [_minute_frame(sym, d, BASE_CLOSE[sym], mode="start240") for sym in CORE_INDEX_SYMBOLS],
        )
    repo = KlineRepository(DataStore(tmp_path))
    fetch = Mock(side_effect=AssertionError("24 组齐全时严禁发起任何网络调用"))
    monkeypatch.setattr(kline_sync, "sync_minute_batch", fetch)

    try:
        res = ordinary_minute.ensure_core_index_minutes(repo, _caps(), DAYS_6[-1])
        assert res["status"] == "complete"
        assert res["expected_pairs"] == 24
        assert res["initially_complete"] == 24
        assert res["repaired_pairs"] == 0
        assert res["still_missing"] == 0
        assert res["timed_out"] is False
        assert res["gaps"] == []
        fetch.assert_not_called()
    finally:
        repo.db.close()


def test_missing_formal_daily_or_snapshot_skips_pointless_minute_fetch(tmp_path, monkeypatch):
    day = DAYS_6[-1]
    _write_calendar(tmp_path, [day])
    # 000001.SH 为盘中快照(quote_ts 非空)，399001.SZ 缺行；仅 399006.SZ / 000680.SH 有正式日线
    _write_daily(
        tmp_path,
        day,
        {"000001.SH": 3583.72, "399006.SZ": 2345.67, "000680.SH": 1456.78},
        quote_ts={"000001.SH": 1735023600000},
    )
    repo = KlineRepository(DataStore(tmp_path))
    requested: list[list[str]] = []

    def fake_fetch(symbols, **kwargs):
        requested.append(list(symbols))
        return pl.concat(
            [_minute_frame(sym, day, BASE_CLOSE[sym], mode="end240") for sym in symbols],
            how="diagonal_relaxed",
        )

    monkeypatch.setattr(kline_sync, "sync_minute_batch", fake_fetch)
    monkeypatch.setattr("app.services.shared_runtime.publish_data_update", lambda *_a: None)
    try:
        res = ordinary_minute.ensure_core_index_minutes(repo, _caps(), day, lookback_days=1)
        assert requested == [["399006.SZ", "000680.SH"]]
        assert res["status"] == "partial"
        assert res["expected_pairs"] == 4
        assert res["initially_complete"] == 0
        assert res["repaired_pairs"] == 2
        assert res["still_missing"] == 2
        assert {g["symbol"]: g["reason"] for g in res["gaps"]} == {
            "000001.SH": recap_minutes.GAP_MISSING_DAILY,
            "399001.SZ": recap_minutes.GAP_MISSING_DAILY,
        }
    finally:
        repo.db.close()


def test_239_start_replaced_by_241_end_preserves_other_symbols_and_refreshes_view(tmp_path, monkeypatch):
    day = DAYS_6[-1]
    _write_calendar(tmp_path, [day])
    _write_daily(tmp_path, day)
    # 000001.SH: 239 根起点标签（缺 14:59）；其余 3 只核心指数齐全；同分区另含 000002.SH
    _write_minutes(
        tmp_path,
        [
            _minute_frame("000001.SH", day, BASE_CLOSE["000001.SH"], mode="start239_no_1459"),
            *[_minute_frame(sym, day, BASE_CLOSE[sym], mode="end240") for sym in CORE_INDEX_SYMBOLS[1:]],
            _minute_frame("000002.SH", day, 3700.0, mode="end240").head(5),
        ],
    )
    repo = KlineRepository(DataStore(tmp_path))
    published: list[list[str]] = []
    monkeypatch.setattr(
        "app.services.shared_runtime.publish_data_update",
        lambda _dir, ds: published.append(list(ds)),
    )

    def fake_fetch(symbols, **kwargs):
        assert symbols == ["000001.SH"]
        assert kwargs["asset_type"] == "index"
        assert kwargs["raw_basis"] is True
        return _minute_frame("000001.SH", day, BASE_CLOSE["000001.SH"] + 0.01, mode="end241")

    monkeypatch.setattr(kline_sync, "sync_minute_batch", fake_fetch)
    try:
        res = ordinary_minute.ensure_core_index_minutes(repo, _caps(), day, lookback_days=1)
        assert res["status"] == "complete"
        assert res["expected_pairs"] == 4
        assert res["initially_complete"] == 3
        assert res["repaired_pairs"] == 1
        assert res["still_missing"] == 0
        assert published == [["minute"]]

        part = pl.read_parquet(tmp_path / "kline_index_minute" / f"date={day}" / "part.parquet")
        assert part.filter(pl.col("symbol") == "000001.SH").height == 241
        assert part.filter(pl.col("symbol") == "399001.SZ").height == 240
        assert part.filter(pl.col("symbol") == "000002.SH").height == 5

        insp = recap_minutes.inspect_core_index_minutes(tmp_path, [day])
        assert len(insp["valid"]) == 4
        # DuckDB 视图 kline_index_minute 已刷新可见
        cnt = repo.execute_one("SELECT count(*) FROM kline_index_minute WHERE symbol = '000001.SH'")
        assert cnt == (241,)
    finally:
        repo.db.close()


def test_incomplete_or_mismatched_backfill_rejected_without_overwriting_existing(
    tmp_path, monkeypatch, caplog
):
    day = DAYS_6[-1]
    _write_calendar(tmp_path, [day])
    _write_daily(tmp_path, day)
    # 原分区: 000001.SH 有 239 根旧数据，399001.SZ 有 240 根但收盘差 0.5
    orig_sh = _minute_frame("000001.SH", day, 3500.0, mode="start239_no_1459")
    orig_sz = _minute_frame("399001.SZ", day, BASE_CLOSE["399001.SZ"] - 0.5, mode="end240")
    _write_minutes(
        tmp_path,
        [
            orig_sh,
            orig_sz,
            *[_minute_frame(sym, day, BASE_CLOSE[sym], mode="end240") for sym in CORE_INDEX_SYMBOLS[2:]],
        ],
    )
    repo = KlineRepository(DataStore(tmp_path))

    def bad_fetch(symbols, **kwargs):
        return pl.concat(
            [
                # 000001.SH 补采仍缺 15:00
                _minute_frame("000001.SH", day, BASE_CLOSE["000001.SH"], mode="end239_no_1500"),
                # 399001.SZ 补采收盘偏差 > 0.01 + 1e-9
                _minute_frame("399001.SZ", day, BASE_CLOSE["399001.SZ"] + 0.05, mode="end240"),
            ],
            how="diagonal_relaxed",
        )

    monkeypatch.setattr(kline_sync, "sync_minute_batch", bad_fetch)
    published: list[list[str]] = []
    monkeypatch.setattr(
        "app.services.shared_runtime.publish_data_update",
        lambda _dir, ds: published.append(list(ds)),
    )
    try:
        with caplog.at_level("WARNING"):
            res = ordinary_minute.ensure_core_index_minutes(repo, _caps(), day, lookback_days=1)
        assert res["status"] == "partial"
        assert res["expected_pairs"] == 4
        assert res["initially_complete"] == 2
        assert res["repaired_pairs"] == 0
        assert res["still_missing"] == 2
        assert published == []
        assert "拒绝覆盖原分区" in caplog.text

        part = pl.read_parquet(tmp_path / "kline_index_minute" / f"date={day}" / "part.parquet")
        sh = part.filter(pl.col("symbol") == "000001.SH")
        assert sh.height == 239
        assert sh["close"].unique().to_list() == [3500.0]
        sz = part.filter(pl.col("symbol") == "399001.SZ")
        assert sz["close"].unique().to_list() == [BASE_CLOSE["399001.SZ"] - 0.5]
    finally:
        repo.db.close()


def test_six_days_missing_backfills_reverse_chronologically_and_reports_pair_counts(tmp_path, monkeypatch):
    _write_calendar(tmp_path, DAYS_6)
    for d in DAYS_6:
        _write_daily(tmp_path, d)
    # 预先写入 21 组完整数据，留 3 天各有 1 组缺口（故意跨 6 天，另验证全 6 天倒序）
    for d in DAYS_6:
        _write_minutes(
            tmp_path,
            [_minute_frame(sym, d, BASE_CLOSE[sym], mode="end240") for sym in CORE_INDEX_SYMBOLS[1:]],
        )
    repo = KlineRepository(DataStore(tmp_path))
    fetch_order: list[str] = []
    progress_msgs: list[str] = []

    def fake_fetch(symbols, *, start_time, **kwargs):
        day_str = start_time.date().isoformat()
        fetch_order.append(day_str)
        assert symbols == ["000001.SH"]
        assert kwargs["raw_basis"] is True
        assert kwargs["asset_type"] == "index"
        # 最早一天故意返回空数据，制造 1 组仍缺
        if day_str == DAYS_6[0]:
            return pl.DataFrame()
        return _minute_frame("000001.SH", day_str, BASE_CLOSE["000001.SH"], mode="end240")

    monkeypatch.setattr(kline_sync, "sync_minute_batch", fake_fetch)
    monkeypatch.setattr("app.services.shared_runtime.publish_data_update", lambda *_a: None)
    try:
        res = ordinary_minute.ensure_core_index_minutes(
            repo,
            _caps(),
            DAYS_6[-1],
            on_progress=lambda _st, _pct, msg: progress_msgs.append(msg),
        )
        # 必须按交易日倒序：最近交易日优先
        assert fetch_order == list(reversed(DAYS_6))
        assert res["expected_pairs"] == 24
        assert res["initially_complete"] == 18
        assert res["repaired_pairs"] == 5
        assert res["still_missing"] == 1
        assert res["timed_out"] is False
        assert res["status"] == "partial"
        assert res["gaps"] == [{"symbol": "000001.SH", "date": DAYS_6[0], "reason": recap_minutes.GAP_INCOMPLETE_MINUTES}]
        assert progress_msgs[-1] == "核心指数分钟数据：应核验 24 组，原有完整 18 组，补齐 5 组，仍缺 1 组"
    finally:
        repo.db.close()


def test_budget_exhaustion_stops_subsequent_days_and_records_timed_out(tmp_path, monkeypatch):
    _write_calendar(tmp_path, DAYS_6)
    for d in DAYS_6:
        _write_daily(tmp_path, d)
    repo = KlineRepository(DataStore(tmp_path))
    clock = [1000.0]
    monkeypatch.setattr(ordinary_minute.time_mod, "monotonic", lambda: clock[0])
    monkeypatch.setattr(kline_sync.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr("app.services.shared_runtime.publish_data_update", lambda *_a: None)

    seen_timeouts: list[tuple[str, float]] = []

    def slow_fetch(symbols, *, start_time, timeout_s=None, **kwargs):
        day_str = start_time.date().isoformat()
        seen_timeouts.append((day_str, timeout_s))
        # 第 1 天用掉 8s，第 2 天直接超过剩余预算
        if len(seen_timeouts) == 1:
            clock[0] += 8.0
            return pl.concat(
                [_minute_frame(sym, day_str, BASE_CLOSE[sym], mode="end240") for sym in symbols],
                how="diagonal_relaxed",
            )
        clock[0] += 5.0
        raise kline_sync.SDKCallTimeoutError("budget exhausted")

    monkeypatch.setattr(kline_sync, "sync_minute_batch", slow_fetch)
    try:
        res = ordinary_minute.ensure_core_index_minutes(repo, _caps(), DAYS_6[-1], budget_s=10.0)
        assert [d for d, _ in seen_timeouts] == [DAYS_6[-1], DAYS_6[-2]]
        assert seen_timeouts[0][1] == pytest.approx(10.0)
        assert seen_timeouts[1][1] == pytest.approx(2.0)
        assert res["timed_out"] is True
        assert res["repaired_pairs"] == 4
        assert res["still_missing"] == 20
        assert res["status"] == "partial"
    finally:
        repo.db.close()


def test_custom_provider_timeout_or_budget_exhaustion_never_falls_back_to_tickflow(monkeypatch):
    tickflow_called = Mock(side_effect=AssertionError("预算耗尽后严禁回退 TickFlow"))
    monkeypatch.setattr(kline_sync, "get_client", tickflow_called)
    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: "custom_slow")

    release = threading.Event()
    late_cb_called = threading.Event()

    class SlowCustomProvider:
        def get_minute(self, symbols, *, on_chunk_done=None, **kwargs):
            release.wait(2.0)
            if on_chunk_done:
                on_chunk_done(1, 1)
            return pl.DataFrame()

    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda _name: SlowCustomProvider())
    with pytest.raises(kline_sync.SDKCallTimeoutError):
        kline_sync.sync_minute_batch(
            ["000001.SH"],
            start_time=datetime(2026, 12, 24, 9, 30),
            end_time=datetime(2026, 12, 24, 15, 0),
            asset_type="index",
            raw_basis=True,
            timeout_s=0.05,
            on_chunk_done=lambda *_a: late_cb_called.set(),
        )
    release.set()
    time.sleep(0.05)
    assert not late_cb_called.is_set()
    tickflow_called.assert_not_called()

    # 自定义源抛出普通异常但此时已耗尽预算 -> 同样禁止回退 TickFlow
    class FailingSlowProvider:
        def get_minute(self, symbols, **kwargs):
            time.sleep(0.08)
            raise RuntimeError("upstream 500")

    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda _name: FailingSlowProvider())
    with pytest.raises(kline_sync.SDKCallTimeoutError):
        kline_sync.sync_minute_batch(
            ["000001.SH"],
            start_time=datetime(2026, 12, 24, 9, 30),
            end_time=datetime(2026, 12, 24, 15, 0),
            asset_type="index",
            raw_basis=True,
            timeout_s=0.05,
        )
    tickflow_called.assert_not_called()


def test_rate_limit_wait_exceeding_remaining_budget_aborts_immediately(monkeypatch):
    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: "tickflow")
    calls = []

    def batch_call(symbols, **kwargs):
        calls.append(list(symbols))
        return {}

    monkeypatch.setattr(
        kline_sync,
        "get_client",
        lambda: SimpleNamespace(klines=SimpleNamespace(batch=batch_call)),
    )
    # 预先占满 rpm=1 的限速槽 (下一次可用时刻在 60s 后)，预算仅 0.2s 应立刻中止而非死等
    with rate_limits._slot_lock:
        old_slot = rate_limits._next_slot.get(1)
        rate_limits._next_slot[1] = time.monotonic() + 60.0
    try:
        t0 = time.monotonic()
        with pytest.raises(kline_sync.SDKCallTimeoutError, match="限速等待"):
            kline_sync.sync_minute_batch(
                ["000001.SH"],
                start_time=datetime(2026, 12, 24, 9, 30),
                end_time=datetime(2026, 12, 24, 15, 0),
                rpm=1,
                asset_type="index",
                raw_basis=True,
                timeout_s=0.2,
            )
        assert time.monotonic() - t0 < 0.5
        assert calls == []
    finally:
        with rate_limits._slot_lock:
            if old_slot is None:
                rate_limits._next_slot.pop(1, None)
            else:
                rate_limits._next_slot[1] = old_slot


def test_pre_write_budget_check_and_abandoned_daemon_result_discarded(tmp_path, monkeypatch):
    day = DAYS_6[-1]
    _write_calendar(tmp_path, [day])
    _write_daily(tmp_path, day)
    repo = KlineRepository(DataStore(tmp_path))

    # 场景 1: 网络返回时恰好已耗尽预算 -> 写盘前二次复查拒绝写盘，不落盘
    clock = [2000.0]
    monkeypatch.setattr(ordinary_minute.time_mod, "monotonic", lambda: clock[0])

    def returns_just_after_deadline(symbols, **kwargs):
        clock[0] += 15.0  # 超过 budget_s=10.0
        return pl.concat(
            [_minute_frame(sym, day, BASE_CLOSE[sym], mode="end240") for sym in symbols],
            how="diagonal_relaxed",
        )

    monkeypatch.setattr(kline_sync, "sync_minute_batch", returns_just_after_deadline)
    try:
        res = ordinary_minute.ensure_core_index_minutes(repo, _caps(), day, lookback_days=1, budget_s=10.0)
        assert res["timed_out"] is True
        assert res["repaired_pairs"] == 0
        assert not (tmp_path / "kline_index_minute" / f"date={day}" / "part.parquet").exists()
    finally:
        repo.db.close()

    # 场景 2: daemon 线程超时被放弃后迟到返回 -> 结果被彻底丢弃，不会延迟写盘
    monkeypatch.undo()
    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: "tickflow")
    repo2 = KlineRepository(DataStore(tmp_path / "late"))
    _write_calendar(tmp_path / "late", [day])
    _write_daily(tmp_path / "late", day)
    release = threading.Event()
    finished = threading.Event()

    def hanging_batch(symbols, **kwargs):
        release.wait(2.0)
        finished.set()
        return {}

    monkeypatch.setattr(
        kline_sync,
        "get_client",
        lambda: SimpleNamespace(klines=SimpleNamespace(batch=hanging_batch)),
    )
    try:
        res2 = ordinary_minute.ensure_core_index_minutes(repo2, _caps(), day, lookback_days=1, budget_s=0.05)
        assert res2["timed_out"] is True
        assert res2["repaired_pairs"] == 0
        release.set()
        assert finished.wait(1.0)
        time.sleep(0.05)
        assert not (tmp_path / "late" / "kline_index_minute" / f"date={day}" / "part.parquet").exists()
    finally:
        repo2.db.close()


def test_job_cancelled_error_propagates_immediately_during_fetch_and_before_write(tmp_path, monkeypatch):
    day = DAYS_6[-1]
    _write_calendar(tmp_path, [day])
    _write_daily(tmp_path, day)
    repo = KlineRepository(DataStore(tmp_path))
    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: "tickflow")

    # 场景 1: 在途 SDK 阻塞期间触发取消 -> 立即抛出 JobCancelledError，不等到超时
    cancel_flag = threading.Event()
    release = threading.Event()

    def hanging_batch(symbols, **kwargs):
        release.wait(5.0)
        return {}

    monkeypatch.setattr(
        kline_sync,
        "get_client",
        lambda: SimpleNamespace(klines=SimpleNamespace(batch=hanging_batch)),
    )

    def check_cancel():
        if cancel_flag.is_set():
            raise JobCancelledError("cancel-mid-fetch")

    timer = threading.Timer(0.08, cancel_flag.set)
    timer.start()
    try:
        t0 = time.monotonic()
        with pytest.raises(JobCancelledError, match="cancel-mid-fetch"):
            ordinary_minute.ensure_core_index_minutes(
                repo, _caps(), day, lookback_days=1, budget_s=30.0, check_cancel=check_cancel,
            )
        assert time.monotonic() - t0 < 1.0
    finally:
        timer.cancel()
        release.set()

    # 场景 2: 拉取返回后、写盘前触发取消 -> 抛出 JobCancelledError 且绝不落盘
    after_fetch = [False]

    def fetch_then_cancel(symbols, **kwargs):
        after_fetch[0] = True
        return pl.concat(
            [_minute_frame(sym, day, BASE_CLOSE[sym], mode="end240") for sym in symbols],
            how="diagonal_relaxed",
        )

    monkeypatch.setattr(kline_sync, "sync_minute_batch", fetch_then_cancel)
    try:
        with pytest.raises(JobCancelledError, match="cancel-before-write"):
            ordinary_minute.ensure_core_index_minutes(
                repo,
                _caps(),
                day,
                lookback_days=1,
                check_cancel=lambda: (_ for _ in ()).throw(JobCancelledError("cancel-before-write"))
                if after_fetch[0]
                else None,
            )
        assert not (tmp_path / "kline_index_minute" / f"date={day}" / "part.parquet").exists()
    finally:
        repo.db.close()


def test_custom_provider_quick_failure_falls_back_to_tickflow_with_remaining_budget(monkeypatch):
    clock = [5000.0]
    monkeypatch.setattr(kline_sync.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: "custom_flaky")

    class QuickFailProvider:
        def get_minute(self, symbols, **kwargs):
            clock[0] += 3.0
            raise RuntimeError("transient custom error")

    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda _name: QuickFailProvider())
    seen_timeouts: list[float] = []

    def fake_deadline(fn, *, timeout_s=kline_sync._SDK_CALL_DEADLINE_S, check_cancel=None):
        seen_timeouts.append(timeout_s)
        return fn()

    monkeypatch.setattr(kline_sync, "_sdk_call_with_deadline", fake_deadline)
    monkeypatch.setattr(
        kline_sync,
        "get_client",
        lambda: SimpleNamespace(klines=SimpleNamespace(batch=lambda *_a, **_kw: {})),
    )

    df = kline_sync.sync_minute_batch(
        ["000001.SH"],
        start_time=datetime(2026, 12, 24, 9, 30),
        end_time=datetime(2026, 12, 24, 15, 0),
        asset_type="index",
        raw_basis=True,
        timeout_s=10.0,
    )
    assert df.is_empty()
    # 第 1 次调自定义源预算 10.0s；失败消耗 3.0s 后回退 TickFlow 重算剩余 7.0s
    assert seen_timeouts == [pytest.approx(10.0), pytest.approx(7.0)]


def test_tickflow_multi_chunk_stops_immediately_when_budget_exhausted(monkeypatch):
    clock = [6000.0]
    monkeypatch.setattr(kline_sync.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: "tickflow")
    batches_called: list[list[str]] = []

    def fake_batch(symbols, **kwargs):
        batches_called.append(list(symbols))
        clock[0] += 6.0  # 第 1 批消耗 6s > 总预算 5s
        return {}

    monkeypatch.setattr(
        kline_sync,
        "get_client",
        lambda: SimpleNamespace(klines=SimpleNamespace(batch=fake_batch)),
    )
    with pytest.raises(kline_sync.SDKCallTimeoutError):
        kline_sync.sync_minute_batch(
            ["000001.SH", "399001.SZ"],
            start_time=datetime(2026, 12, 24, 9, 30),
            end_time=datetime(2026, 12, 24, 15, 0),
            batch_size=1,
            asset_type="index",
            raw_basis=True,
            timeout_s=5.0,
        )
    # 预算耗尽后严禁发起第 2 批请求
    assert batches_called == [["000001.SH"]]


@pytest.mark.parametrize("amount_on_first_day", [False, True])
def test_mixed_optional_amount_schema_across_six_days_reads_all_24_pairs(
    tmp_path, monkeypatch, amount_on_first_day
):
    """P2 #1: 6 日分区跨日混合缺/有 amount 列及数值类型差异时，必须完整读出 24/24 组并保留有值日的成交额。"""
    _write_calendar(tmp_path, DAYS_6)
    for idx, d in enumerate(DAYS_6):
        _write_daily(tmp_path, d)
        has_amount = (idx == 0) if amount_on_first_day else (idx > 0)
        frames = []
        for sym in CORE_INDEX_SYMBOLS:
            f = _minute_frame(sym, d, BASE_CLOSE[sym], mode="end240")
            if not has_amount:
                f = f.drop("amount")
            elif idx == 1:
                # 混入 Int64 数值类型验证安全统一
                f = f.with_columns(pl.col("amount").cast(pl.Int64))
            frames.append(f)
        out = tmp_path / "kline_index_minute" / f"date={d}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        pl.concat(frames).sort("symbol", "datetime").write_parquet(out)

    insp = recap_minutes.inspect_core_index_minutes(tmp_path, DAYS_6)
    assert len(insp["valid"]) == 24
    assert insp["missing_pairs"] == []

    facts = recap_minutes.minute_facts(DAYS_6, insp["history"], insp["bars"])
    assert facts["indices"]["000001.SH"]["continuous_sessions"] == 6
    assert facts["indices"]["000001.SH"]["gaps"] == {}
    if not amount_on_first_day:
        # 第 2–6 日保留真实 amount，末两日分时段成交额与环比非空
        assert facts["amount_by_session"][DAYS_6[-1]]["am"] == pytest.approx(24000.0)
        assert facts["amount_by_session"][DAYS_6[-1]]["pm"] == pytest.approx(24000.0)
        assert facts["change_pct"]["am"] == 0.0
        assert facts["change_pct"]["pm"] == 0.0
    else:
        assert insp["history"][("000001.SH", DAYS_6[0])]["am"] == pytest.approx(12000.0)
        assert facts["amount_by_session"][DAYS_6[-1]]["am"] is None

    repo = KlineRepository(DataStore(tmp_path))
    fetch = Mock(side_effect=AssertionError("24/24 全齐不得发网络请求"))
    monkeypatch.setattr(kline_sync, "sync_minute_batch", fetch)
    try:
        res = ordinary_minute.ensure_core_index_minutes(repo, _caps(), DAYS_6[-1])
        assert res["status"] == "complete"
        assert res["initially_complete"] == 24
        assert res["repaired_pairs"] == 0
        assert res["still_missing"] == 0
        fetch.assert_not_called()
    finally:
        repo.db.close()


def _make_custom_minute_provider(
    handler,
    *,
    batch: int = 1,
    rpm: int | None = None,
    timeout: float = 30.0,
):
    import httpx

    from app.data_providers.custom.config import CustomSourceConfig, DatasetConfig
    from app.data_providers.custom.provider import GenericHTTPProvider

    cfg = CustomSourceConfig(
        name="mock_custom_min",
        display_name="Mock Custom Minute",
        datasets={
            "minute": DatasetConfig(
                url="https://mock.test/minute",
                method="GET",
                batch=batch,
                rpm=rpm,
                timeout=timeout,
                response_path="data",
                field_map={
                    "code": "symbol",
                    "dt": "datetime",
                    "o": "open",
                    "h": "high",
                    "l": "low",
                    "c": "close",
                    "v": "volume",
                    "a": "amount",
                },
            ),
        },
    )
    provider = GenericHTTPProvider(cfg)
    provider._client.close()
    provider._client = httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout)
    return provider


def test_generic_http_provider_stops_all_http_requests_after_deadline_and_on_cancel(monkeypatch):
    """P2 #2: 真实 GenericHTTPProvider 在预算耗尽、限速超预算或取消后必须立刻停止后续 HTTP 请求。"""
    import httpx

    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: "mock_custom_min")
    tickflow_called = Mock(side_effect=AssertionError("超预算后严禁回退 TickFlow"))
    monkeypatch.setattr(kline_sync, "get_client", tickflow_called)

    # 场景 A: batch=1, rpm=60 (槽间隔 1.0s), budget=0.15s -> 第 1 批成功后第 2 批限速等待超预算立即中止，0 次超时后请求
    req_times_a: list[float] = []
    seen_timeouts_a: list[float] = []

    def handler_a(request: httpx.Request) -> httpx.Response:
        req_times_a.append(time.monotonic())
        seen_timeouts_a.append(float(request.extensions.get("timeout", {}).get("read", 999)))
        return httpx.Response(200, json={"data": []})

    provider_a = _make_custom_minute_provider(handler_a, batch=1, rpm=60, timeout=30.0)
    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda _n: provider_a)
    with rate_limits._slot_lock:
        old_slot = rate_limits._next_slot.pop(60, None)
    try:
        t0 = time.monotonic()
        with pytest.raises(kline_sync.SDKCallTimeoutError):
            kline_sync.sync_minute_batch(
                list(CORE_INDEX_SYMBOLS),
                start_time=datetime(2026, 12, 24, 9, 30),
                end_time=datetime(2026, 12, 24, 15, 0),
                asset_type="index",
                raw_basis=True,
                timeout_s=0.15,
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        assert len(req_times_a) == 1  # 仅发了第 1 批，后 3 批 0 请求
        assert seen_timeouts_a[0] <= 0.2  # 单次 HTTP timeout 已钳制在剩余预算内
        tickflow_called.assert_not_called()
    finally:
        provider_a.close()
        with rate_limits._slot_lock:
            if old_slot is None:
                rate_limits._next_slot.pop(60, None)
            else:
                rate_limits._next_slot[60] = old_slot

    # 场景 B: batch=1, 无 rpm, 每次 HTTP 耗时 0.08s, 总预算 0.05s -> 第 1 批返回后预算耗尽，0 次超时后 HTTP 请求
    req_count_b = {"n": 0}
    after_deadline_reqs = {"n": 0}
    deadline_box = [0.0]

    def handler_b(request: httpx.Request) -> httpx.Response:
        req_count_b["n"] += 1
        if time.monotonic() > deadline_box[0]:
            after_deadline_reqs["n"] += 1
        time.sleep(0.08)
        return httpx.Response(200, json={"data": []})

    provider_b = _make_custom_minute_provider(handler_b, batch=1, rpm=None, timeout=30.0)
    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda _n: provider_b)
    try:
        deadline_box[0] = time.monotonic() + 0.05
        with pytest.raises(kline_sync.SDKCallTimeoutError):
            kline_sync.sync_minute_batch(
                list(CORE_INDEX_SYMBOLS),
                start_time=datetime(2026, 12, 24, 9, 30),
                end_time=datetime(2026, 12, 24, 15, 0),
                asset_type="index",
                raw_basis=True,
                timeout_s=0.05,
            )
        time.sleep(0.12)
        assert req_count_b["n"] == 1
        assert after_deadline_reqs["n"] == 0
        tickflow_called.assert_not_called()
    finally:
        provider_b.close()

    # 场景 C: 取消信号在 batch 之间立即中断，不发后续 HTTP 请求
    req_count_c = {"n": 0}
    cancelled = [False]

    def handler_c(request: httpx.Request) -> httpx.Response:
        req_count_c["n"] += 1
        cancelled[0] = True
        return httpx.Response(200, json={"data": []})

    provider_c = _make_custom_minute_provider(handler_c, batch=1, rpm=None, timeout=30.0)
    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda _n: provider_c)
    try:
        with pytest.raises(JobCancelledError, match="cancel-custom-http"):
            kline_sync.sync_minute_batch(
                list(CORE_INDEX_SYMBOLS),
                start_time=datetime(2026, 12, 24, 9, 30),
                end_time=datetime(2026, 12, 24, 15, 0),
                asset_type="index",
                raw_basis=True,
                timeout_s=10.0,
                check_cancel=lambda: (_ for _ in ()).throw(JobCancelledError("cancel-custom-http"))
                if cancelled[0]
                else None,
            )
        assert req_count_c["n"] == 1
    finally:
        provider_c.close()

    # 场景 D: 第三方自定义插件不接受 deadline/check_cancel 参数时仍保持向后兼容
    class LegacyThirdPartyProvider:
        def get_minute(self, symbols, start_time=None, end_time=None, asset_type="stock", freq="1m", on_chunk_done=None):
            return _minute_frame(symbols[0], "2026-12-24", BASE_CLOSE["000001.SH"], mode="end240")

    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda _n: LegacyThirdPartyProvider())
    legacy_df = kline_sync.sync_minute_batch(
        ["000001.SH"],
        start_time=datetime(2026, 12, 24, 9, 30),
        end_time=datetime(2026, 12, 24, 15, 0),
        asset_type="index",
        raw_basis=True,
        timeout_s=5.0,
        check_cancel=lambda: None,
    )
    assert legacy_df.height == 240


def test_partial_repair_before_write_oserror_preserves_counts_and_publishes_minute(tmp_path, monkeypatch):
    """P2 #3: minute_sync_enabled=False 时 D 日写 4 组成功、D-1 日写盘抛 OSError，必须保留 repaired_pairs=4 并触发 finalize 发布 minute；取消信号仍立即传播。"""
    import asyncio

    from app.jobs import daily_pipeline
    from app.services import job_runner, pipeline_jobs, shared_runtime

    days_2 = DAYS_6[-2:]
    day_prev, day_cur = days_2[0], days_2[1]
    _write_calendar(tmp_path, days_2)
    for d in days_2:
        _write_daily(tmp_path, d)

    repo = KlineRepository(DataStore(tmp_path))
    monkeypatch.setattr(preferences, "load", lambda: {"minute_sync_enabled": False})
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: date.fromisoformat(day_cur))

    def fake_fetch(symbols, *, start_time, **kwargs):
        d = start_time.date().isoformat()
        return pl.concat(
            [_minute_frame(sym, d, BASE_CLOSE[sym], mode="end240") for sym in symbols],
            how="diagonal_relaxed",
        )

    monkeypatch.setattr(kline_sync, "sync_minute_batch", fake_fetch)

    real_replace = kline_sync.replace_minute_partition_pairs
    replace_calls: list[str] = []

    def flaky_replace(df, minute_dir, pairs, on_persist=None):
        pairs = list(pairs)
        d = pairs[0][1].isoformat() if hasattr(pairs[0][1], "isoformat") else str(pairs[0][1])
        replace_calls.append(d)
        if d == day_prev:
            raise OSError("disk full on D-1")
        return real_replace(df, minute_dir, pairs, on_persist=on_persist)

    monkeypatch.setattr(kline_sync, "replace_minute_partition_pairs", flaky_replace)

    published: list[list[str]] = []
    monkeypatch.setattr(shared_runtime, "publish_data_update", lambda _dir, ds: published.append(list(ds)))

    store = pipeline_jobs.JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    monkeypatch.setattr(pipeline_jobs, "_run_slot_owner", None)
    monkeypatch.setattr(pipeline_jobs, "_CANCEL_FLAGS", {})
    monkeypatch.setattr(job_runner, "_tasks", set())

    def fake_run_now(r, capset, on_progress=None, **kwargs):
        res = ordinary_minute.ensure_core_index_minutes(
            r, capset, date.fromisoformat(day_cur), lookback_days=2,
        )
        return {"daily_days": 1, "stage_errors": [], "index_minute": res}

    monkeypatch.setattr(daily_pipeline, "run_now", fake_run_now)
    try:
        async def _run():
            submitted = await job_runner.trigger_pipeline_job(repo, _caps(), postmarket=True)
            await asyncio.gather(*job_runner._tasks)
            return store.get(submitted["job_id"])

        job = asyncio.run(_run())
        assert job["status"] == "succeeded"
        im = job["result"]["index_minute"]
        assert replace_calls == [day_cur, day_prev]
        assert im["status"] == "partial"
        assert im["expected_pairs"] == 8
        assert im["initially_complete"] == 0
        assert im["repaired_pairs"] == 4
        assert im["still_missing"] == 4
        assert "disk full on D-1" in im["reason"]
        summary = ordinary_minute.format_index_minute_summary(im)
        assert "应核验 8 组，原有完整 0 组，补齐 4 组，仍缺 4 组" in summary
        assert "disk full on D-1" in summary
        # 既有 ensure_core_index_minutes 的即时发布，也有 finalize_market_data 含 "minute" 的收尾发布
        finalize_events = [ds for ds in published if "daily" in ds]
        assert len(finalize_events) == 1
        assert "minute" in finalize_events[0]

        # JobCancelledError 在 D-1 触发时仍立即向上传播不被吞
        published.clear()
        def cancel_on_prev(df, minute_dir, pairs, on_persist=None):
            pairs = list(pairs)
            d = pairs[0][1].isoformat() if hasattr(pairs[0][1], "isoformat") else str(pairs[0][1])
            if d == day_prev:
                raise JobCancelledError("cancel-after-day-cur")
            return real_replace(df, minute_dir, pairs, on_persist=on_persist)

        monkeypatch.setattr(kline_sync, "replace_minute_partition_pairs", cancel_on_prev)
        # 清理 D 日让两日都重新走写盘
        (tmp_path / "kline_index_minute" / f"date={day_cur}" / "part.parquet").unlink()
        with pytest.raises(JobCancelledError, match="cancel-after-day-cur"):
            ordinary_minute.ensure_core_index_minutes(repo, _caps(), day_cur, lookback_days=2)
        # 已落盘的 D 日仍在 finally 发布了 minute
        assert ["minute"] in published
    finally:
        repo.db.close()


def test_prewrite_ohlcv_validation_via_custom_yaml_provider_rejects_bad_and_keeps_valid_siblings(
    tmp_path, monkeypatch, caplog
):
    """P2 #4: 写前校验必填 OHLCV（允许 volume==0 与缺省 amount），拒绝缺 volume/空 OHLC/负 amount，保护旧 239 根成交量，并允许同批有效兄弟标的落盘。"""
    import httpx

    from app.data_providers.custom.config import load_config
    from app.data_providers.custom.provider import GenericHTTPProvider

    day = DAYS_6[-1]
    _write_calendar(tmp_path, [day])
    _write_daily(tmp_path, day)

    # 预先写入 4 只核心指数各 239 根带合法 volume=77.0 的旧分区
    _write_minutes(
        tmp_path,
        [
            _minute_frame(sym, day, BASE_CLOSE[sym], mode="start239_no_1459").with_columns(
                pl.lit(77.0).alias("volume")
            )
            for sym in CORE_INDEX_SYMBOLS
        ],
    )

    # 真实 YAML 配置加载 custom provider
    yaml_path = tmp_path / "custom_min.yaml"
    yaml_path.write_text(
        """
name: yaml_min_src
display_name: YAML Minute Source
auth:
  type: none
datasets:
  minute:
    url: https://mock.test/v1/minute
    method: GET
    batch: 10
    timeout: 15
    response_path: data.rows
    field_map:
      code: symbol
      ts: datetime
      o: open
      h: high
      l: low
      c: close
      vol: volume
      amt: amount
""".strip(),
        encoding="utf-8",
    )
    cfg = load_config(yaml_path)
    provider = GenericHTTPProvider(cfg)
    assert provider.validate() == []

    def _build_json_rows(sym: str, *, omit_vol=False, null_open=False, zero_vol_no_amt=False, neg_amt=False):
        base = datetime.fromisoformat(f"{day}T00:00:00")
        slots = [*range(571, 691), *range(781, 901)]
        px = BASE_CLOSE[sym]
        rows = []
        for idx, m in enumerate(slots):
            rec: dict[str, object] = {
                "code": sym,
                "ts": (base + timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M:%S"),
                "o": None if (null_open and idx == 10) else px,
                "h": px,
                "l": px,
                "c": px,
            }
            if not omit_vol:
                rec["vol"] = 0.0 if zero_vol_no_amt else 123.0
            if not zero_vol_no_amt:
                rec["amt"] = -1.0 if (neg_amt and idx == 5) else 456.0
            rows.append(rec)
        return rows

    # 场景 1: 响应完全缺失 vol（所有标的均缺 volume 列）-> 全部拒绝，原 239 根 volume=77.0 完好保留
    def handler_no_vol(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": {"rows": _build_json_rows("000001.SH", omit_vol=True)}},
        )

    provider._client.close()
    provider._client = httpx.Client(transport=httpx.MockTransport(handler_no_vol), timeout=15.0)
    monkeypatch.setattr(preferences, "get_minute_data_provider", lambda: "yaml_min_src")
    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda _n: provider)
    monkeypatch.setattr("app.services.shared_runtime.publish_data_update", lambda *_a: None)

    repo = KlineRepository(DataStore(tmp_path))
    try:
        with caplog.at_level("WARNING"):
            res1 = ordinary_minute.ensure_core_index_minutes(repo, _caps(), day, lookback_days=1)
        assert res1["repaired_pairs"] == 0
        assert res1["still_missing"] == 4
        part1 = pl.read_parquet(tmp_path / "kline_index_minute" / f"date={day}" / "part.parquet")
        sh1 = part1.filter(pl.col("symbol") == "000001.SH")
        assert sh1.height == 239
        assert sh1["volume"].unique().to_list() == [77.0]

        # 场景 2: 同批混合:
        # - 000001.SH: 合法 OHLCV，volume==0 且省略可选 amount -> 允许通过并替换落盘！
        # - 399001.SZ: 缺失 vol (行中为 null volume) -> 拒绝，保留原 239 根 volume=77.0
        # - 399006.SZ: 第 10 根 open=None -> 拒绝，保留原 239 根 volume=77.0
        # - 000680.SH: 第 5 根 amount=-1.0 -> 拒绝，保留原 239 根 volume=77.0
        def handler_mixed(_req: httpx.Request) -> httpx.Response:
            rows = (
                _build_json_rows("000001.SH", zero_vol_no_amt=True)
                + _build_json_rows("399001.SZ", omit_vol=True)
                + _build_json_rows("399006.SZ", null_open=True)
                + _build_json_rows("000680.SH", neg_amt=True)
            )
            return httpx.Response(200, json={"data": {"rows": rows}})

        provider._client.close()
        provider._client = httpx.Client(transport=httpx.MockTransport(handler_mixed), timeout=15.0)
        res2 = ordinary_minute.ensure_core_index_minutes(repo, _caps(), day, lookback_days=1)
        assert res2["status"] == "partial"
        assert res2["expected_pairs"] == 4
        assert res2["initially_complete"] == 0
        assert res2["repaired_pairs"] == 1
        assert res2["still_missing"] == 3
        assert {g["symbol"]: g["reason"] for g in res2["gaps"]} == {
            "399001.SZ": recap_minutes.GAP_INVALID_OHLCV,
            "399006.SZ": recap_minutes.GAP_INVALID_OHLCV,
            "000680.SH": recap_minutes.GAP_INVALID_OHLCV,
        }

        part2 = pl.read_parquet(tmp_path / "kline_index_minute" / f"date={day}" / "part.parquet")
        sh2 = part2.filter(pl.col("symbol") == "000001.SH")
        assert sh2.height == 240
        assert sh2["volume"].unique().to_list() == [0.0]
        # 三个无效兄弟标的的原 239 根带 volume=77.0 均完好未覆写
        for bad_sym in ("399001.SZ", "399006.SZ", "000680.SH"):
            bad_part = part2.filter(pl.col("symbol") == bad_sym)
            assert bad_part.height == 239
            assert bad_part["volume"].unique().to_list() == [77.0]
    finally:
        provider.close()
        repo.db.close()


def test_map_rows_preserves_late_columns_in_mixed_batches():
    """P3: map_rows 自身扫描完整批次 schema，首 240 行缺 volume 且后 240 行含 volume 时不得静默丢弃 volume 列。"""
    from app.data_providers.custom.mapper import map_rows

    first_240 = [{"code": "000001.SH", "c": 3583.72} for _ in range(240)]
    next_240 = [{"code": "399001.SZ", "c": 11234.56, "vol": float(i + 1)} for i in range(240)]
    df = map_rows(
        first_240 + next_240,
        {"code": "symbol", "c": "close", "vol": "volume"},
    )
    assert df.columns == ["symbol", "close", "volume"]
    assert df.height == 480
    sh = df.filter(pl.col("symbol") == "000001.SH")
    sz = df.filter(pl.col("symbol") == "399001.SZ")
    assert sh["volume"].null_count() == 240
    assert sz["volume"].null_count() == 0
    assert sz["volume"].to_list() == [float(i + 1) for i in range(240)]
