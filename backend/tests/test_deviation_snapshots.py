"""固定窗口偏离的基期、盘中目标价和重启补行使用各自对应的收盘或实时行情。"""
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.indicators import pipeline
from app.market_time import CN_TZ
from app.services import quote_service
from app.services.screener import ScreenerService
from app.services.shared_runtime import QuoteMirror, publish_quotes
from app.tickflow import repository

TARGET = date(2026, 10, 16)
BASE_SNAPSHOTS = {"600003.SH": 3, "600010.SH": 10, "600030.SH": 30}
FORMAL_GAIN = "600001.SH"
INTRADAY_GAIN = "600002.SH"


def _ten_am(day):
    return int(datetime.combine(day, time(10), CN_TZ).timestamp() * 1000)


def _write_days(directory, frame):
    for part in frame.partition_by("date"):
        folder = directory / f"date={part['date'][0]}"
        folder.mkdir(parents=True, exist_ok=True)
        # 混合旧分区（省略 quote_ts）和带时间戳的新分区。
        if part["quote_ts"].null_count() == part.height:
            part = part.drop("quote_ts")
        part.write_parquet(folder / "part.parquet")


@pytest.fixture
def bars(tmp_path):
    days = sorted(d for i in range(155) if (d := TARGET - timedelta(days=i)).weekday() < 5)
    index_dir = tmp_path / "kline_index_daily"
    index_dir.mkdir()
    pl.DataFrame({"symbol": "000002.SH", "date": days, "close": 100.}).write_parquet(index_dir / "index.parquet")
    rows = []
    for symbol in (FORMAL_GAIN, INTRADAY_GAIN, *BASE_SNAPSHOTS):
        for day in days:
            bad_base = symbol in BASE_SNAPSHOTS and day == days[-1 - BASE_SNAPSHOTS[symbol]]
            close = 9.5 if bad_base else 10.
            if day == TARGET and symbol in (FORMAL_GAIN, INTRADAY_GAIN):
                close = 10.6
            ts = _ten_am(day) if bad_base or (day == TARGET and symbol == INTRADAY_GAIN) else None
            rows.append((symbol, day, close, ts))
    schema = {"symbol": pl.String, "date": pl.Date, "close": pl.Float64, "quote_ts": pl.Int64}
    frame = pl.DataFrame(rows, schema=schema, orient="row").with_columns(
        *[pl.col("close").alias(c) for c in ("open", "high", "low")],
        pl.lit(1000.).alias("volume"), (pl.col("close") * 1000).alias("amount"),
    )
    _write_days(tmp_path / "kline_daily", frame)
    return frame


def _assert_windows(frame, *, live=False, repaired=False):
    assert frame.height == 5
    assert not any(c.startswith(("_date_", "bench_")) or c == "_close_date" for c in frame.columns)
    for n in (3, 10, 30):
        field = f"deviate_{n}d"
        selected = {FORMAL_GAIN, INTRADAY_GAIN} if live else {FORMAL_GAIN}
        assert set(frame.filter(pl.col(field) > .05)["symbol"]) == selected
        for symbol, value in frame.select("symbol", field).iter_rows():
            if symbol in selected:
                assert value == pytest.approx(.06)
            elif symbol == INTRADAY_GAIN or (not repaired and BASE_SNAPSHOTS[symbol] == n):
                assert value is None
            else:
                assert value == pytest.approx(0.)


@pytest.mark.parametrize("route", ["history_cache", "parquet_agg", "full_recalculation"])
def test_live_deviations_use_formal_bases_and_current_quotes(tmp_path, monkeypatch, bars, route):
    monkeypatch.setattr(pipeline, "cn_today", lambda: TARGET)
    monkeypatch.setattr(quote_service, "cn_today", lambda: TARGET)
    history = bars.filter(pl.col("date") < TARGET)
    if route != "full_recalculation":
        _write_days(tmp_path / "kline_daily_enriched", history)
    repo = repository.KlineRepository(repository.DataStore(tmp_path))
    if route == "parquet_agg":
        repo._build_live_agg(history["date"].max())
    assert repo.get_live_agg().is_empty() == (route == "full_recalculation")
    service = quote_service.QuoteService()
    service.set_repo(repo)
    service._index_quotes_cache = pl.DataFrame({
        "symbol": ["000002.SH"], "change_pct": [0.], "timestamp": [_ten_am(TARGET)],
    })
    service._flush_live_enriched(bars.filter(pl.col("date") == TARGET).with_columns(
        pl.lit(_ten_am(TARGET), dtype=pl.Int64).alias("quote_ts")
    ))
    live, as_of = repo.get_enriched_latest()
    assert as_of == TARGET
    _assert_windows(live, live=True)


@pytest.mark.parametrize("with_history_cache", [False, True])
def test_screen_without_ex_rights_survives_other_factor_sync(tmp_path, monkeypatch, bars, private_owner, with_history_cache):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.screener import router

    for module in (pipeline, quote_service):
        monkeypatch.setattr(module, "cn_today", lambda: TARGET)
    monkeypatch.setattr("app.services.screener.cn_today", lambda: TARGET)
    if with_history_cache:
        _write_days(tmp_path / "kline_daily_enriched", bars.filter(pl.col("date") < TARGET))
    repo = repository.KlineRepository(repository.DataStore(tmp_path))
    service = quote_service.QuoteService()
    service.set_repo(repo)
    service._index_quotes_cache = pl.DataFrame({"symbol": ["000002.SH"], "change_pct": 0., "timestamp": _ten_am(TARGET)})
    today = bars.filter(pl.col("date") == TARGET).with_columns(pl.lit(_ten_am(TARGET)).alias("quote_ts"))
    app = FastAPI()
    app.include_router(router)
    app.state.repo = repo
    with TestClient(app) as client:
        for synced in (False, True):
            if synced:
                pl.DataFrame({"symbol": [INTRADAY_GAIN], "trade_date": TARGET, "ex_factor": 1.1}).write_parquet(
                    tmp_path / "adj_factor" / "all.parquet"
                )
            service._flush_live_enriched(today)
            response = client.post("/api/screener/run", json={
                "as_of": str(TARGET), "conditions": ["NOT ex_rights AND deviate_10d > .05"],
            })
            assert response.status_code == 200, response.text
            selected = {row["symbol"]: row["deviate_10d"] for row in response.json()["rows"]}
            expected = {FORMAL_GAIN: .06} if synced else {FORMAL_GAIN: .06, INTRADAY_GAIN: .06}
            assert selected == pytest.approx(expected)


def test_historical_screen_masks_intraday_rows_in_latest_and_shared_cache(tmp_path, monkeypatch):
    cols = [f"deviate_{n}d" for n in (3, 10, 30)]
    frame = pl.DataFrame({
        "symbol": [FORMAL_GAIN, INTRADAY_GAIN], "date": [TARGET, TARGET],
        "close": [10.6, 10.6], "quote_ts": [None, _ten_am(TARGET)],
        **{col: [.06, .06] for col in cols},
    })
    writer = repository.KlineRepository(repository.DataStore(tmp_path))
    writer.flush_live_enriched(frame)
    publish_quotes(SimpleNamespace(_repo=writer, status=lambda: {}, get_index_quotes=pl.DataFrame))
    reader = repository.KlineRepository(repository.DataStore(tmp_path))
    assert QuoteMirror(reader).load_snapshot(SimpleNamespace())
    engine = SimpleNamespace(required_history_bars=lambda *args, **kwargs: 1)
    for day in (TARGET, TARGET + timedelta(days=3)):
        monkeypatch.setattr("app.services.screener.cn_today", lambda day=day: day)
        for repo in (writer, reader):
            svc = ScreenerService(repo)
            rows = svc.run(TARGET, [f"{col} > .05" for col in cols]).rows
            expected = {FORMAL_GAIN, INTRADAY_GAIN} if day == TARGET else {FORMAL_GAIN}
            assert {row["symbol"] for row in rows} == expected
            context = svc.build_strategy_context(engine, TARGET, [])
            quote = context.current.filter(pl.col("symbol") == INTRADAY_GAIN)
            assert quote.select(cols).row(0) == ((.06,) * 3 if day == TARGET else (None,) * 3)


@pytest.mark.parametrize("restart_day", [TARGET, TARGET + timedelta(days=3)])
def test_restart_recovers_deviations_with_partial_enriched_partition(tmp_path, monkeypatch, bars, restart_day):
    monkeypatch.setattr(repository, "cn_today", lambda: restart_day)
    partial = bars.filter((pl.col("date") < TARGET) | (pl.col("symbol") == "600030.SH"))
    _write_days(tmp_path / "kline_daily_enriched", partial)
    repo = repository.KlineRepository(repository.DataStore(tmp_path))
    repo.refresh_cache()
    result, as_of = repo.get_enriched_latest()
    assert as_of == TARGET
    _assert_windows(result)
    svc = ScreenerService(repo)
    assert [r["symbol"] for r in svc.run(TARGET, [f"deviate_{n}d > .05" for n in (3, 10, 30)]).rows] == [FORMAL_GAIN]
    _assert_windows(repo.get_enriched_history(TARGET, 1).filter(pl.col("date") == TARGET))
    saved = pl.read_parquet(tmp_path / "kline_daily_enriched" / f"date={TARGET}" / "part.parquet")
    assert saved["symbol"].to_list() == ["600030.SH"]

    # 首轮报价同为 10.60 元；当日重启应使用前一交易日状态，下一交易日则应包含补回行。
    monkeypatch.setattr(pipeline, "cn_today", lambda: restart_day)
    monkeypatch.setattr(quote_service, "cn_today", lambda: restart_day)
    service = quote_service.QuoteService()
    service.set_repo(repo)
    service._index_quotes_cache = pl.DataFrame({
        "symbol": ["000002.SH"], "change_pct": [0.], "timestamp": [_ten_am(restart_day)],
    })
    quote = bars.filter((pl.col("date") == TARGET) & (pl.col("symbol") == FORMAL_GAIN)).with_columns(
        pl.lit(restart_day).alias("date"), pl.lit(_ten_am(restart_day)).alias("quote_ts"),
    )
    service._flush_live_enriched(quote)
    live, as_of = repo.get_enriched_latest()
    assert as_of == restart_day and live.height == 1
    assert live.select("deviate_3d", "deviate_10d", "deviate_30d").row(0) == pytest.approx((.06,) * 3)


def test_disk_screens_recompute_after_snapshot_replaced_by_close(tmp_path, monkeypatch, bars):
    _write_days(tmp_path / "kline_daily_enriched", bars)
    repo = repository.KlineRepository(repository.DataStore(tmp_path))
    # 启动预热期两个缓存都未就绪，单日选股和历史窗口各自走磁盘回算。
    monkeypatch.setattr(repo, "_enriched_warming", True)
    svc = ScreenerService(repo)
    for repaired in (False, True):
        if repaired:
            closes = bars.filter((pl.col("date") < TARGET) & pl.col("quote_ts").is_not_null()).with_columns(
                *[pl.lit(10.).alias(c) for c in ("open", "high", "low", "close")],
                pl.lit(10000.).alias("amount"), pl.lit(None, dtype=pl.Int64).alias("quote_ts"),
            )
            repo.append_enriched(closes)
        for result in (svc._load_enriched_for_date(TARGET), svc._load_enriched_history(TARGET, 2)):
            target = result.filter(pl.col("date") == TARGET)
            _assert_windows(target, repaired=repaired)
            # 10:00 成交量等于前五日均量，按已交易 30 分钟折算为 8 倍。
            assert target.filter(pl.col("symbol") == INTRADAY_GAIN)["vol_ratio_5d"].item() == 8.


def test_factor_sync_live_and_recovered_ex_date_screen(tmp_path, monkeypatch, private_owner):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import screener
    from app.data_providers import custom
    from app.jobs import daily_pipeline
    from app.tickflow.capabilities import CapabilitySet

    dates = sorted(d for i in range(1, 120) if (d := TARGET - timedelta(days=i)).weekday() < 5)
    day = TARGET
    for module in (pipeline, quote_service, repository):
        monkeypatch.setattr(module, "cn_today", lambda: day)
    monkeypatch.setattr("app.services.screener.cn_today", lambda: day)
    repo = repository.KlineRepository(repository.DataStore(tmp_path))
    template = pl.DataFrame({"symbol": [FORMAL_GAIN, INTRADAY_GAIN], "close": [11., 10.]})

    def bars_on_days(prices, days):
        return prices.join(pl.DataFrame({"date": days}), how="cross").with_columns(
            *[pl.col("close").alias(c) for c in ("open", "high", "low")],
            pl.lit(1000.).alias("volume"), (pl.col("close") * 1000).alias("amount"),
        )

    repo.append_daily(bars_on_days(template, dates))
    repo.append_index_daily(pl.DataFrame({"symbol": "000002.SH", "date": [*dates, TARGET], "close": 100.}))
    event = pl.DataFrame({"symbol": [FORMAL_GAIN], "trade_date": [TARGET], "ex_factor": [1.1]})
    # 先暖好旧文件缓存，再由独立同步任务新增当日事件并重算历史分区。
    factor_path = tmp_path / "adj_factor" / "all.parquet"
    event.with_columns(pl.lit(dates[0]).alias("trade_date"), pl.lit(1.).alias("ex_factor")).write_parquet(factor_path)
    pipeline.run_pipeline(data_dir=tmp_path)
    assert pipeline.load_adjustment_factors(factor_path).ratios_on(TARGET)["ex_rights"].item() is False
    monkeypatch.setattr(daily_pipeline._prefs, "get_adj_factor_provider", lambda: "fixture")
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_: [FORMAL_GAIN])
    monkeypatch.setattr(custom, "provider_has_dataset", lambda *_: True)
    monkeypatch.setattr(custom, "get_provider", lambda *_: SimpleNamespace(get_adj_factors=lambda *a, **kw: event))
    sync = daily_pipeline.run_adj_factor_sync(repo, CapabilitySet())
    assert sync["adj_factor_symbols"] == 1 and sync["enriched_days"] > 0
    repo.refresh_cache()
    previous, _ = repo.get_enriched_latest()
    assert previous.filter(pl.col("symbol") == FORMAL_GAIN).select("raw_close", "close").row(0) == pytest.approx((11., 10.))

    app = FastAPI()
    app.include_router(screener.router)
    app.state.repo = repo
    client = TestClient(app)
    fields = ["deviate_3d", "deviate_10d", "deviate_30d"]

    def check_screen(as_of, *, ex_rights, prev_close, ma5):
        response = client.post("/api/screener/run", json={
            "as_of": as_of.isoformat(), "conditions": [f"{col} > .05" for col in fields],
        })
        assert response.status_code == 200, response.text
        rows = response.json()["rows"]
        assert [row["symbol"] for row in rows] == [FORMAL_GAIN]
        row = rows[0]
        assert row["ex_rights"] is ex_rights
        assert [row[c] for c in ("raw_close", "close", "prev_close", "ma5")] == pytest.approx(
            [10.6, 10.6, prev_close, ma5]
        )
        assert [row[c] for c in fields] == pytest.approx([.06] * 3)

    today = bars_on_days(template.with_columns(pl.Series("close", [10.6, 10.])), [TARGET])

    def publish_live(prev_close):
        service = quote_service.QuoteService()
        service.set_repo(app.state.repo)
        service._index_quotes_cache = pl.DataFrame({
            "symbol": ["000002.SH"], "timestamp": [_ten_am(day)], "change_pct": [0.],
        })
        quotes = today.with_columns(pl.lit(day).alias("date"), pl.lit(_ten_am(day)).alias("quote_ts"))
        service._flush_live_enriched(quotes, quotes.select("symbol", pl.Series("prev_close", [prev_close, 10.])))

    publish_live(10.)
    check_screen(TARGET, ex_rights=True, prev_close=10., ma5=10.12)

    # 重启时指标分区仅剩对照股，标的需从原始日线补回并参与下一交易日的递推。
    repo.append_daily(today)
    repo.flush_live_enriched(today.filter(pl.col("symbol") != FORMAL_GAIN))
    day = TARGET + timedelta(days=3)
    app.state.repo = repository.KlineRepository(repository.DataStore(tmp_path))
    app.state.repo.refresh_cache()
    check_screen(TARGET, ex_rights=True, prev_close=10., ma5=10.12)
    publish_live(10.6)
    check_screen(day, ex_rights=False, prev_close=10.6, ma5=10.24)
