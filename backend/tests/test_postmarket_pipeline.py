"""盘后自动执行依赖顺序、当日覆盖验收和调度恢复。"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import polars as pl
import pytest

from app.api import pipeline
from app.data_providers import trading_status
from app.indicators.pipeline import run_pipeline as calculate_indicators
from app.jobs import daily_pipeline
from app.market_time import CN_TZ
from app.services import (
    auction_benchmark,
    data_integrity,
    dragon_tiger,
    ext_presets,
    market_mainline,
    ordinary_minute,
    pipeline_jobs,
    postmarket,
    preferences,
    regime_builder,
    repair_daily,
    review_publication,
    user_runtime,
)
from app.services.daily_coverage import DailyCoverage, DailyCoverageError
from app.services.index_const import CORE_INDEX_SYMBOLS, PIPELINE_INDEX_SYMBOLS
from app.services.pipeline_jobs import JobStore
from app.services.regime_builder import compute_regime_incremental as calculate_environment
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository

DAY = date(2026, 10, 16)
SYMBOLS = ["600000.SH", "000001.SZ"]
SYNC_BOARDS = daily_pipeline._sync_recap_boards
ENSURE_CORE_INDEX_MINUTES = ordinary_minute.ensure_core_index_minutes


def bars(symbols=SYMBOLS, day=DAY):
    return pl.DataFrame({
        "symbol": symbols, "date": [day] * len(symbols),
        **{c: [v] * len(symbols) for c, v in {
            "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5,
            "volume": 100.0, "amount": 100000.0,
        }.items()},
    })


def write(data_dir, table, frame):
    p = data_dir / table / f"date={DAY}" / "part.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(p)


@pytest.fixture
def closing(tmp_path, monkeypatch):
    steps = []
    controls = SimpleNamespace(symbols=list(SYMBOLS), daily=bars(), bad_enriched=False,
                               index_symbols=list(CORE_INDEX_SYMBOLS))
    from app.enriched_generation import bump_enriched_generation
    from app.services import evening_report_inputs
    from app.services.evening_report_store import atomic_json

    monkeypatch.setattr(evening_report_inputs, "cn_now", lambda: datetime(2026, 10, 16, 16, tzinfo=CN_TZ))
    atomic_json(tmp_path / "calendar" / "trading_days.json", {"days": [str(DAY)], "start": str(DAY), "end": str(DAY)})
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: DAY)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: datetime(2026, 10, 16, 16, tzinfo=CN_TZ))
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_index": False,
        "minute_sync_enabled": True,
    })
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_instruments_view", lambda *_: None)
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_, **__: [])
    monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda *_: 250)
    monkeypatch.setattr(daily_pipeline, "_resolve_minute_symbols", lambda *_: SYMBOLS)
    monkeypatch.setattr(trading_status, "get_daily_trading_status", lambda day, *_args, **_kwargs:
                        trading_status.DailyTradingStatus(day=day))

    def instruments(data_dir, **kwargs):
        assert kwargs == {"require_complete": True}
        steps.append("instruments")
        path = data_dir / "instruments" / "instruments.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({"symbol": controls.symbols, "as_of": [DAY] * len(controls.symbols)}).write_parquet(path)
        return len(controls.symbols)

    def daily(symbols, repo, capset, *, coverage=None, **kwargs):
        assert set(symbols) == set(controls.symbols)
        assert kwargs["end_date"].date() == DAY
        steps.append("daily")
        if coverage is not None:
            coverage.observe(controls.daily)
        write(tmp_path, "kline_daily", controls.daily)
        return controls.daily.height

    def indicators(**kwargs):
        steps.append("enriched")
        frame = controls.daily.with_columns(
            pl.col("close").alias("raw_close"), pl.col("high").alias("raw_high"),
            pl.col("low").alias("raw_low"), pl.lit(0).alias("consecutive_limit_ups"),
            pl.lit(0).alias("consecutive_limit_downs"),
        )
        if controls.bad_enriched:
            frame = frame.head(1)
        write(tmp_path, "kline_daily_enriched", frame)
        bump_enriched_generation(tmp_path, "stock")
        return frame.height

    def index(repo, capset, *, coverage=None, symbols_override, **kwargs):
        if len(symbols_override) == 1:
            assert symbols_override[0] in PIPELINE_INDEX_SYMBOLS[4:]
            return 0
        assert symbols_override == list(CORE_INDEX_SYMBOLS)
        steps.append("indices")
        frame = bars(controls.index_symbols)
        if coverage is not None:
            coverage.observe(frame)
        write(tmp_path, "kline_index_daily", frame)
        write(tmp_path, "kline_index_enriched", frame.with_columns(
            pl.col("close").alias("raw_close"), pl.col("high").alias("raw_high"), pl.col("low").alias("raw_low"),
        ))
        return len(controls.index_symbols)

    def prepare_index(capset, symbols, start_date, end_date, *, coverage_day, **kwargs):
        assert symbols == list(CORE_INDEX_SYMBOLS)
        coverage = DailyCoverage(coverage_day)
        frame = bars(controls.index_symbols)
        coverage.observe(frame)
        return daily_pipeline.index_sync.PreparedIndexDaily((frame,), coverage)

    def commit_index(prepared, repo, *, coverage, **kwargs):
        return index(repo, None, coverage=coverage, symbols_override=list(CORE_INDEX_SYMBOLS))

    async def prepare_classification(config_id, data_dir, **kwargs):
        return SimpleNamespace(config=SimpleNamespace(id=config_id, label=config_id), observation={
            "id": config_id, "source": config_id, "obtained_at": "2026-10-16T16:00:00+08:00",
            "complete": True, "symbols": list(controls.symbols), "memberships": [],
        })

    def commit_classification(prepared, data_dir, **kwargs):
        assert kwargs.get("target_day") == DAY
        if prepared.config.id == "ext_gn_ths":
            steps.append("classifications")
        return 2

    def environment(repo, data_dir, **kwargs):
        steps.append("regime")
        result = pl.DataFrame({"date": [DAY], "state": ["range"], "score": [50], "phase": ["repair"],
                               "method_version": [regime_builder.VERSION], "exclude_st": [True],
                               "is_complete_day": [True]})
        regime_builder.upsert_regime_history(data_dir, result)
        return result

    def mainline(repo, data_dir, *, kind, refresh_today=False, refresh_from=None):
        assert refresh_today or refresh_from is not None
        controls.mainline_refresh_from = refresh_from
        steps.append(kind)
        return pl.DataFrame()

    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", instruments)
    monkeypatch.setattr(daily_pipeline.kline_sync, "sync_and_persist_daily_batch", daily)
    monkeypatch.setattr(daily_pipeline.kline_sync, "sync_daily_by_quotes", Mock(side_effect=AssertionError("不能用实时快照替代正式日线")))
    monkeypatch.setattr(daily_pipeline.kline_sync, "sync_adj_factor", lambda *_, **__: (steps.append("adj") or 0, []))
    monkeypatch.setattr(daily_pipeline, "run_pipeline", indicators)
    monkeypatch.setattr(daily_pipeline.index_sync, "sync_index_instruments", lambda *_, **__: 4)
    monkeypatch.setattr(daily_pipeline.kline_sync, "iter_daily_frames", lambda *args, **kwargs: iter(()))
    monkeypatch.setattr(daily_pipeline.index_sync, "sync_and_persist_index_daily", index)
    monkeypatch.setattr(daily_pipeline.index_sync, "prepare_index_daily", prepare_index)
    monkeypatch.setattr(daily_pipeline.index_sync, "commit_prepared_index_daily", commit_index)
    monkeypatch.setattr(ext_presets, "prepare_preset", prepare_classification)
    monkeypatch.setattr(ext_presets, "commit_prepared_preset", commit_classification)
    monkeypatch.setattr(auction_benchmark, "prepare_auction_benchmark", lambda *_: {})
    monkeypatch.setattr(dragon_tiger, "prepare_dragon_tiger", lambda *_: {})
    monkeypatch.setattr(regime_builder, "compute_regime_incremental", environment)
    monkeypatch.setattr(market_mainline, "compute_mainline_incremental", mainline)
    monkeypatch.setattr(user_runtime, "settle_user_accounts", lambda *_: steps.append("paper") or {})
    monkeypatch.setattr(
        ordinary_minute,
        "ensure_core_index_minutes",
        lambda repo, capset, as_of, **kw: (
            steps.append("index_minute")
            or {
                "status": "complete",
                "as_of": as_of.isoformat() if hasattr(as_of, "isoformat") else str(as_of),
                "days": [DAY.isoformat()],
                "expected_pairs": 4,
                "initially_complete": 4,
                "repaired_pairs": 0,
                "still_missing": 0,
                "timed_out": False,
                "gaps": [],
            }
        ),
    )
    monkeypatch.setattr(daily_pipeline.kline_sync, "sync_and_persist_minute", lambda *_, **__: steps.append("minute") or 0)
    monkeypatch.setattr(daily_pipeline, "_push_phase_change_alert", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_sync_recap_boards", lambda *_, **__: steps.append("boards"))
    monkeypatch.setattr(review_publication, "publish_review_if_ready", lambda *_: steps.append("publication"))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), latest_daily_date=lambda: DAY,
                           refresh_cache=lambda: steps.append("cache"), refresh_index_views=lambda: None,
                           symbols_lagging=lambda *_, **__: [])
    state = SimpleNamespace(repo=repo, quote_service=None,
                            depth_service=SimpleNamespace(finalize=lambda: steps.append("depth")))
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: state)
    caps = CapabilitySet({cap: CapabilityLimits() for cap in (Cap.KLINE_DAILY_BATCH, Cap.ADJ_FACTOR, Cap.QUOTE_POOL, Cap.KLINE_MINUTE_BATCH)})
    state.capabilities = caps
    return repo, caps, steps, controls


def test_automatic_order_forces_core_inputs_and_environment_but_keeps_manual_preferences(closing):
    repo, caps, steps, _ = closing
    result = daily_pipeline.run_now(repo, caps, postmarket=True)
    ordered = ["instruments", "daily", "adj", "enriched", "indices", "classifications",
               "regime", "concept", "industry", "paper", "index_minute", "minute", "depth", "boards", "publication"]
    assert [step for step in steps if step != "cache"] == ordered
    assert steps.index("cache") < steps.index("regime")
    assert steps.count("cache") == 1  # 最终刷新由 API 任务边界负责，此处不重复加载股票缓存。
    assert result["postmarket_date"] == DAY.isoformat()
    assert result["readiness"]["daily"]["active"] == 2
    assert result["readiness"]["indices"]["active"] == 4
    assert result["readiness"]["enriched"]["symbols"] == 2
    assert result["index_minute"]["status"] == "complete"
    assert result["index_minute"]["expected_pairs"] == 4


def test_manual_evening_preparation_reuses_acceptance_and_stops_after_required_inputs(closing, monkeypatch):
    from app.services.evening_report_inputs import require_ready

    repo, caps, steps, _ = closing
    monkeypatch.setattr(preferences, 'get_pipeline_pull_etf', lambda: True)
    for module, name in ((auction_benchmark, 'prepare_auction_benchmark'),
                         (dragon_tiger, 'prepare_dragon_tiger'),
                         (daily_pipeline.index_sync, 'sync_etf_instruments')):
        monkeypatch.setattr(module, name, Mock(side_effect=AssertionError('晚报不依赖此采集')))
    result = daily_pipeline.run_now(repo, caps, postmarket=True, target_date=DAY, evening_only=True)
    assert [step for step in steps if step != 'cache'] == [
        'instruments', 'daily', 'adj', 'enriched', 'indices', 'classifications',
        'regime', 'concept', 'industry',
    ]
    assert result['readiness']['daily']['active'] == len(SYMBOLS)
    assert require_ready(repo.store.data_dir, DAY)['complete'] is True


@pytest.mark.parametrize('failure', ['daily', 'enriched', 'classification', 'mainline'])
def test_manual_evening_preparation_never_accepts_incomplete_inputs(closing, monkeypatch, failure):
    from app.services.evening_report_inputs import require_ready

    repo, caps, steps, controls = closing
    daily_pipeline.run_now(repo, caps, postmarket=True, target_date=DAY, evening_only=True)
    if failure == 'daily':
        controls.daily = controls.daily.head(1)
    elif failure == 'enriched':
        controls.bad_enriched = True
    elif failure == 'classification':
        monkeypatch.setattr(ext_presets, 'prepare_preset', AsyncMock(side_effect=ValueError('分类失败')))
    else:
        monkeypatch.setattr(market_mainline, 'compute_mainline_incremental', Mock(side_effect=ValueError('主线失败')))
    with pytest.raises((DailyCoverageError, ValueError, daily_pipeline.PipelineStageError)):
        daily_pipeline.run_now(repo, caps, postmarket=True, target_date=DAY, evening_only=True)
    with pytest.raises(DailyCoverageError):
        require_ready(repo.store.data_dir, DAY)
    assert 'paper' not in steps and 'minute' not in steps


@pytest.mark.parametrize("repair_start", [None, DAY - timedelta(days=400)])
def test_user_workflows_complete_analysis_and_leave_minutes_independent(closing, repair_start):
    repo, caps, steps, controls = closing
    result = (daily_pipeline.run_now(repo, caps, with_analysis=True) if repair_start is None
              else repair_daily.run_repair_daily(repo, caps, repair_start))
    assert [step for step in steps if step != "cache"] == [
        "instruments", "daily", "adj", "enriched", "indices", "classifications",
        "regime", "concept", "industry", "paper", "boards", "publication",
    ]
    assert steps.index("cache") < steps.index("regime")
    assert controls.mainline_refresh_from == (repair_start or DAY)
    assert result["analysis"]["as_of"] == DAY.isoformat()
    assert result["analysis"]["radar_ready"] is False
    assert result["analysis"]["radar_history_min"] == 0
    assert preferences.get_minute_sync_enabled() is True


def test_user_workflow_does_not_compute_analysis_after_classification_failure(closing, monkeypatch):
    repo, caps, steps, _ = closing

    async def unavailable(*args, **kwargs):
        raise RuntimeError("行业分类请求失败")

    monkeypatch.setattr(ext_presets, "sync_classifications", unavailable)
    with pytest.raises(RuntimeError, match="行业分类请求失败"):
        daily_pipeline.run_now(repo, caps, with_analysis=True)
    assert "regime" not in steps
    assert "publication" not in steps


def test_pure_index_and_classification_fetch_overlap_indicators_but_commit_on_owner_thread(closing, monkeypatch):
    repo, caps, steps, _ = closing
    write(repo.store.data_dir, "kline_index_daily", bars(list(PIPELINE_INDEX_SYMBOLS)))
    calculating = Event()
    fetching_index = Event()
    fetching_concept = Event()
    owner = get_ident()
    prepare_index = daily_pipeline.index_sync.prepare_index_daily
    commit_index = daily_pipeline.index_sync.commit_prepared_index_daily
    prepare_preset = ext_presets.prepare_preset
    commit_preset = ext_presets.commit_prepared_preset
    indicators = daily_pipeline.run_pipeline

    def index_fetch(*args, **kwargs):
        assert get_ident() != owner
        fetching_index.set()
        assert calculating.wait(5)
        return prepare_index(*args, **kwargs)

    async def classification_fetch(config_id, data_dir, **kwargs):
        assert get_ident() != owner
        if config_id == "ext_gn_ths":
            fetching_concept.set()
        assert calculating.wait(5)
        return await prepare_preset(config_id, data_dir, **kwargs)

    def compute(**kwargs):
        calculating.set()
        assert fetching_index.wait(5) and fetching_concept.wait(5)
        return indicators(**kwargs)

    def index_commit(*args, **kwargs):
        assert get_ident() == owner and "enriched" in steps
        return commit_index(*args, **kwargs)

    def classification_commit(*args, **kwargs):
        assert get_ident() == owner and "indices" in steps
        return commit_preset(*args, **kwargs)

    monkeypatch.setattr(daily_pipeline.index_sync, "prepare_index_daily", index_fetch)
    monkeypatch.setattr(daily_pipeline.index_sync, "commit_prepared_index_daily", index_commit)
    monkeypatch.setattr(ext_presets, "prepare_preset", classification_fetch)
    monkeypatch.setattr(ext_presets, "commit_prepared_preset", classification_commit)
    monkeypatch.setattr(daily_pipeline, "run_pipeline", compute)
    result = daily_pipeline.run_now(repo, caps, postmarket=True)
    assert result["readiness"]["indices"]["active"] == 4
    assert steps.index("enriched") < steps.index("indices") < steps.index("regime")
    assert "publication" in steps


def test_required_index_prefetch_failure_cannot_reuse_cached_inputs(closing, monkeypatch):
    repo, caps, steps, _ = closing
    write(repo.store.data_dir, "kline_index_daily", bars(list(PIPELINE_INDEX_SYMBOLS)))
    monkeypatch.setattr(daily_pipeline.index_sync, "prepare_index_daily", Mock(side_effect=ValueError("指数取数失败")))
    with pytest.raises(daily_pipeline.PipelineStageError, match="指数取数失败"):
        daily_pipeline.run_now(repo, caps, postmarket=True)
    assert "indices" not in steps and "regime" not in steps and "publication" not in steps


@pytest.mark.parametrize("manual", [False, True])
def test_industry_failure_still_accepts_evening_but_keeps_main_pipeline_failure(closing, monkeypatch, manual):
    from app.services.evening_report_inputs import require_ready
    repo, caps, steps, _ = closing
    prepare = ext_presets.prepare_preset

    async def fetch(config_id, data_dir, **kwargs):
        if config_id == "ext_hy_ths":
            raise ValueError("行业取数失败")
        return await prepare(config_id, data_dir, **kwargs)

    monkeypatch.setattr(ext_presets, "prepare_preset", fetch)
    if manual:
        daily_pipeline.run_now(repo, caps, postmarket=True, evening_only=True)
    else:
        with pytest.raises(daily_pipeline.PipelineStageError, match="行业取数失败"):
            daily_pipeline.run_now(repo, caps, postmarket=True)
    evidence = require_ready(repo.store.data_dir, DAY)
    assert evidence["industry_status"] == "missing"
    assert [o["kind"] for o in evidence["classifications"]] == ["concept"]
    assert "regime" in steps and "concept" in steps and "industry" not in steps and "publication" not in steps


def test_optional_board_prefetch_error_is_reported_without_blocking_core_publication(closing, monkeypatch):
    from app.services import trading_day

    repo, caps, steps, _ = closing
    monkeypatch.setattr(trading_day, "is_trading_day", lambda **_: True)
    monkeypatch.setattr(daily_pipeline, "_sync_recap_boards", SYNC_BOARDS)
    monkeypatch.setattr(auction_benchmark, "prepare_auction_benchmark", Mock(side_effect=ValueError("上游尚未发布")))
    monkeypatch.setattr(dragon_tiger, "prepare_dragon_tiger", lambda *_: {
        "state": "source_unavailable", "requested_date": DAY.isoformat(),
    })
    result = daily_pipeline.run_now(repo, caps, postmarket=True)
    assert result["board_status"]["auction"] == {"state": "error", "error": "上游尚未发布"}
    assert result["board_status"]["dragon_tiger"]["state"] == "source_unavailable"
    assert "publication" in steps


def test_cancel_during_step_eight_leaves_readiness_unpublished(closing, monkeypatch):
    from app.services import evening_report_store, pipeline_jobs

    repo, caps, _, _ = closing
    store = evening_report_store.EveningReportStore(repo.store.data_dir)

    def cancel_before_ready(_stage, _pct, message, **_kwargs):
        if message == "提交每日晚报正式验收…":
            raise pipeline_jobs.JobCancelledError("手动取消")

    with pytest.raises(pipeline_jobs.JobCancelledError):
        daily_pipeline.run_now(repo, caps, postmarket=True, evening_only=True, on_progress=cancel_before_ready)
    assert not (store.readiness(str(DAY)) or {}).get("complete")


@pytest.mark.parametrize("problem", ["paper", "publication", "evening_readiness"])
def test_task_failure_is_attributed_to_the_actual_stage_not_successful_cleanup(closing, monkeypatch, problem):
    repo, caps, _, _ = closing
    store = JobStore(store_dir=repo.store.data_dir / "jobs")
    job_id, _ = store.create()
    store.start(job_id)
    if problem == "paper":
        monkeypatch.setattr(user_runtime, "settle_user_accounts", Mock(side_effect=ValueError("结算失败")))
        expected = "paper_settle"
    elif problem == "publication":
        monkeypatch.setattr(review_publication, "publish_review_if_ready", Mock(side_effect=ValueError("发布失败")))
        expected = "publish_review"
    else:
        from app.services import evening_report_inputs
        monkeypatch.setattr(evening_report_inputs, "save_ready", Mock(side_effect=ValueError("晚报输入保存失败")))
        expected = "evening_report_ready"
    with pytest.raises((daily_pipeline.PipelineStageError, ValueError)):
        daily_pipeline.run_now(repo, caps, postmarket=True,
                               on_progress=lambda *args, **kwargs: store.progress(job_id, *args, **kwargs))
    tasks = store.get(job_id)["tasks"]
    assert tasks[expected]["status"] == "failed"
    assert tasks["refresh_views"]["status"] == "succeeded"
    if problem == "publication":
        assert tasks["sync_boards"]["status"] == "succeeded"


@pytest.mark.parametrize("problem", ["daily", "enriched", "indices"])
def test_missing_current_inputs_never_compute_or_publish_environment(closing, problem):
    repo, caps, steps, controls = closing
    if problem == "daily":
        controls.daily = bars(SYMBOLS[:1])
    elif problem == "enriched":
        controls.bad_enriched = True
    else:
        controls.index_symbols = list(CORE_INDEX_SYMBOLS[:1])
    with pytest.raises(DailyCoverageError):
        daily_pipeline.run_now(repo, caps, postmarket=True)
    assert "regime" not in steps
    assert "paper" not in steps
    assert "publication" not in steps


def test_existing_today_indicator_is_recomputed_even_when_only_amount_changes(closing):
    repo, caps, steps, _ = closing
    daily_pipeline.run_now(repo, caps, postmarket=True)
    steps.clear()
    daily_pipeline.run_now(repo, caps, postmarket=True)
    assert "enriched" in steps
    assert steps.index("enriched") < steps.index("regime")


def test_empty_recompute_cannot_reuse_old_same_day_environment(closing, monkeypatch):
    repo, caps, steps, _ = closing
    regime_builder.upsert_regime_history(repo.store.data_dir, pl.DataFrame({
        "date": [DAY], "state": ["range"], "score": [50], "phase": ["repair"],
    }))
    monkeypatch.setattr(regime_builder, "compute_regime_incremental", lambda *_, **__: pl.DataFrame())
    with pytest.raises(DailyCoverageError, match="未完成"):
        daily_pipeline.run_now(repo, caps, postmarket=True)
    assert "publication" not in steps


def test_queued_automatic_job_cannot_run_for_a_different_day(closing):
    repo, caps, steps, _ = closing
    with pytest.raises(DailyCoverageError, match="跨日期"):
        daily_pipeline.run_now(repo, caps, postmarket=True, target_date=date(2026, 10, 15))
    assert steps == []


@pytest.mark.parametrize("manual", [False, True])
def test_real_indicator_storage_and_environment_builder_complete_together(closing, monkeypatch, manual):
    mocked_repo, caps, _, controls = closing
    repo = KlineRepository(DataStore(mocked_repo.store.data_dir))
    history = []
    cursor = DAY - timedelta(days=1)
    while len(history) < 35:
        if cursor.weekday() < 5:
            history.append(bars(day=cursor))
        cursor -= timedelta(days=1)
    repo.append_daily(pl.concat(history))
    monkeypatch.setattr(daily_pipeline, "run_pipeline", calculate_indicators)
    monkeypatch.setattr(regime_builder, "compute_regime_incremental", calculate_environment)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda r, _: r.rebuild_views())
    monkeypatch.setattr(daily_pipeline, "_refresh_instruments_view", lambda r: r.rebuild_views())
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda r: r.rebuild_views())
    try:
        options = {"with_analysis": True} if manual else {"postmarket": True}
        result = daily_pipeline.run_now(repo, caps, **options)
        frame = regime_builder.load_regime_history(repo.store.data_dir).filter(pl.col("date") == DAY)
        assert result["regime_days"] > 0
        assert frame.height == 1
        assert frame["phase"][0] is not None
        assert frame["score"][0] is None
        assert frame["seal_rate"][0] is None
        assert frame["touched_limit"][0] == 0
        assert frame["state"][0] == "unavailable"
        assert frame["method_version"][0] == regime_builder.VERSION
        assert repo.get_enriched_latest()[1] == DAY
        # 同价修订成交额：日常更新仍须刷新指标及下游环境。
        controls.daily = bars().with_columns((pl.col("amount") * 2).alias("amount"))
        daily_pipeline.run_now(repo, caps, **options)
        updated = regime_builder.load_regime_history(repo.store.data_dir).filter(pl.col("date") == DAY)
        assert updated["total_amount"][0] == frame["total_amount"][0] * 2
    finally:
        repo.db.close()


@pytest.fixture
def schedule(tmp_path, monkeypatch):
    now = SimpleNamespace(value=datetime(2026, 10, 16, 16, tzinfo=CN_TZ))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(postmarket, "cn_now", lambda: now.value)
    monkeypatch.setattr(preferences, "load", lambda: {})
    from app.services import trading_day
    monkeypatch.setattr(trading_day, "is_trading_day", lambda when, **kw: when.date() == DAY)
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: SimpleNamespace(capabilities=object(), quote_service=None))
    store = JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    from app.services import job_runner

    submit = AsyncMock(return_value={"job_id": "new"})
    monkeypatch.setattr(job_runner, "trigger_pipeline_job", submit)
    return repo, now, store, submit


def test_schedule_respects_beijing_time_calendar_and_busy_retry(schedule):
    from fastapi import HTTPException
    repo, now, _, submit = schedule
    now.value = now.value.replace(hour=15, minute=59)
    assert asyncio.run(postmarket.run_scheduled(repo)) is None
    submit.assert_not_awaited()
    now.value = now.value.replace(hour=16, minute=0)
    submit.side_effect = [HTTPException(409, "busy"), {"job_id": "after_busy"}]
    assert asyncio.run(postmarket.run_scheduled(repo)) is None
    assert asyncio.run(postmarket.run_scheduled(repo)) == {"job_id": "after_busy"}
    now.value = now.value.replace(day=17)
    assert asyncio.run(postmarket.run_scheduled(repo)) is None
    assert submit.await_count == 2


def test_failed_day_retries_and_success_deduplicates_after_restart(schedule, monkeypatch):
    repo, _, store, submit = schedule
    job_id, _ = store.create(request_key=f"postmarket:{DAY}")
    store.start(job_id)
    store.fail(job_id, "上游未齐")
    assert asyncio.run(postmarket.run_scheduled(repo)) == {"job_id": "new"}
    job_id, _ = store.create(request_key=f"postmarket:{DAY}")
    store.start(job_id)
    store.succeed(job_id, {"postmarket_date": str(DAY)})
    monkeypatch.setattr(pipeline_jobs, "job_store", JobStore(store_dir=repo.store.data_dir / "jobs"))
    assert asyncio.run(postmarket.run_scheduled(repo)) is None
    assert submit.await_count == 1


def test_user_cancel_pauses_automatic_retries_for_that_day(schedule):
    repo, _, store, submit = schedule
    job_id, _ = store.create(request_key=f"postmarket:{DAY}")
    store.fail(job_id, "用户手动取消")
    assert asyncio.run(postmarket.run_scheduled(repo)) is None
    submit.assert_not_awaited()


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("postmarket", [False, True])
def test_api_job_publishes_after_cache_refresh_even_on_partial_failure(tmp_path, monkeypatch, failed, postmarket):
    from app.services import shared_runtime

    store = JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    monkeypatch.setattr(pipeline, "job_store", store)
    monkeypatch.setattr(pipeline_jobs, "_run_slot_owner", None)
    monkeypatch.setattr(pipeline_jobs, "_CANCEL_FLAGS", {})
    monkeypatch.setattr(preferences, "load", lambda: {})
    steps = []
    def compute(*args, **kwargs):
        steps.append("compute")
        assert kwargs.get("postmarket", False) is postmarket
        assert kwargs.get("with_analysis", False) is (not postmarket)
        if failed:
            raise RuntimeError("上游未齐")
        return {"daily_days": 1}
    monkeypatch.setattr(daily_pipeline, "run_now", compute)
    monkeypatch.setattr(shared_runtime, "publish_data_update", lambda root, datasets: steps.append("publish"))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), refresh_cache=lambda: steps.append("cache"))

    async def run():
        result = await pipeline.trigger_pipeline_job(repo, object(), postmarket=postmarket)
        await asyncio.gather(*pipeline._tasks)
        return result["job_id"]
    job_id = asyncio.run(run())
    assert steps == ["compute", "cache", "publish"]
    assert store.get(job_id)["status"] == ("failed" if failed else "succeeded")


def test_default_and_legacy_pipeline_time_are_not_before_1600(monkeypatch):
    monkeypatch.setattr(preferences, "load", lambda: {})
    assert preferences.get_pipeline_schedule() == {"hour": 16, "minute": 0}
    monkeypatch.setattr(preferences, "load", lambda: {"pipeline_schedule": {"hour": 15, "minute": 35}})
    assert preferences.get_pipeline_schedule() == {"hour": 16, "minute": 0}


@pytest.mark.parametrize("change", ["yesterday", "snapshot", "null", "missing"])
def test_coverage_does_not_treat_stale_snapshot_or_invalid_prices_as_complete(change):
    frame = bars()
    if change == "yesterday":
        frame = frame.with_columns(pl.lit(date(2026, 10, 15)).alias("date"))
    elif change == "snapshot":
        frame = frame.with_columns(pl.lit(123).alias("quote_ts"))
    elif change == "null":
        frame = frame.with_columns(pl.lit(None, dtype=pl.Float64).alias("close"))
    else:
        frame = frame.head(1)
    coverage = DailyCoverage(DAY)
    coverage.observe(frame)
    with pytest.raises(DailyCoverageError):
        coverage.require(SYMBOLS)


def test_explicit_halted_rows_are_allowed_but_unknown_missing_symbols_are_not():
    coverage = DailyCoverage(DAY)
    coverage.observe(pl.concat([bars(SYMBOLS[:1]), bars(SYMBOLS[1:]).with_columns(
        pl.lit(0.0).alias("open"), pl.lit(0.0).alias("high"),
    )]))
    assert coverage.require(SYMBOLS)["halted"] == 1
    assert coverage.active == {SYMBOLS[0]}
    with pytest.raises(DailyCoverageError):
        coverage.require([*SYMBOLS, "600001.SH"])


@pytest.mark.parametrize("state,version", [("range", regime_builder.VERSION), ("unavailable", "old"), ("unavailable", None)])
def test_incomplete_score_requires_current_explicit_unavailable(closing, monkeypatch, state, version):
    repo, caps, steps, _ = closing

    def compute(*args, **kwargs):
        rows = pl.DataFrame({"date": [DAY], "state": [state], "score": [None],
                             "phase": ["unknown"], "method_version": [version]})
        regime_builder.upsert_regime_history(repo.store.data_dir, rows)
        return rows

    monkeypatch.setattr(regime_builder, "compute_regime_incremental", compute)
    with pytest.raises(DailyCoverageError, match="缺少有效计算状态"):
        daily_pipeline.run_now(repo, caps, postmarket=True)
    assert "publication" not in steps


def test_core_index_window_only_tracks_formal_core_closes(tmp_path):
    old = DAY - timedelta(days=27)
    for d, symbols in ((old, PIPELINE_INDEX_SYMBOLS), (DAY, CORE_INDEX_SYMBOLS)):
        path = tmp_path / "kline_index_daily" / f"date={d}" / "part.parquet"
        path.parent.mkdir(parents=True)
        bars(symbols, d).write_parquet(path)
    assert daily_pipeline._index_window_start(tmp_path, DAY, None, None) == DAY
    path = tmp_path / "kline_index_daily" / f"date={DAY}" / "part.parquet"
    prices = bars(PIPELINE_INDEX_SYMBOLS)
    prices.with_columns(pl.when(pl.col("symbol") == "399102.SZ").then(pl.lit(123, dtype=pl.Int64)).alias("quote_ts")).write_parquet(path)
    assert daily_pipeline._index_window_start(tmp_path, DAY, None, None) == DAY
    prices.write_parquet(path)
    assert daily_pipeline._index_window_start(tmp_path, DAY, None, None) == DAY
    prices.with_columns(pl.when(pl.col("symbol") == CORE_INDEX_SYMBOLS[0]).then(pl.lit(123, dtype=pl.Int64)).alias("quote_ts")).write_parquet(path)
    assert daily_pipeline._index_window_start(tmp_path, DAY, None, None) == old


async def test_evening_after_job_triggers_admin_recap_pipeline_idempotently(tmp_path, monkeypatch):
    import json

    from app import secrets_store
    from app.services import (
        auth,
        evening_report_jobs,
        recap_memories,
        recap_pipeline,
        recap_slices,
    )
    from app.services.ai_credits import CreditStore, current_credit_task
    from app.services.recap_memories import STAGE_IDS

    accounts = auth.AuthStore(tmp_path)
    admin = accounts.bootstrap("admin", "initial-password")
    credit_store = CreditStore(tmp_path)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    monkeypatch.setattr(evening_report_jobs, "_queue_tracking", AsyncMock(return_value=None))
    monkeypatch.setattr(recap_memories, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(recap_pipeline, "publish_data_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        recap_slices,
        "check_slice_availability",
        lambda _dir, _day: {"evening_report_available": True, "degraded_without_evening_report": False},
    )
    monkeypatch.setattr(
        recap_slices,
        "build_stage_slice",
        lambda _dir, day, stage: (
            {"as_of": day, "stage": stage},
            {"evening_report_available": True, "degraded_without_evening_report": False},
        ),
    )

    pushed: list = []
    monkeypatch.setattr(daily_pipeline, "push_review_channels", lambda *a, **kw: pushed.append(a))

    llm_calls = {"n": 0}

    async def metered_stage(_msgs, **_kw):
        task = current_credit_task()
        assert task is not None
        call = task.reserve_call(600, 300)
        task.settle_call(call.id, 1500, prompt_tokens=400, completion_tokens=100)
        stage = STAGE_IDS[llm_calls["n"]]
        llm_calls["n"] += 1
        payload = {
            "stage": stage,
            "verdict_tag": f"{stage[:4]}结论",
            "summary_80c": f"{stage} 摘要",
            "key_points": ["要点"],
            "cited_memory_ids": [],
        }
        if stage == "index_style":
            payload["direction_bias"] = "bullish"
        elif stage == "abnormal_ecology":
            payload["regime_preference"] = "multi_wave"
            payload["benchmark_symbols"] = []
        elif stage == "branch_verdict":
            payload["branch_verdicts"] = []
        elif stage == "core_expectation":
            payload["stock_warnings"] = []
        return json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(recap_pipeline.ai_provider, "generate_ai_text", metered_stage)

    job = {
        "id": "job-evening-1",
        "request_key": f"evening_report:{DAY.isoformat()}:live",
        "status": "succeeded",
        "finished_at": "2026-10-16T16:05:00+08:00",
    }

    # 1. 开关关闭 / 缺 owner_id / 缺 AI Key 均跳过
    monkeypatch.setattr(preferences, "get_recap_pipeline_auto_run", lambda: {"enabled": False, "owner_id": admin["id"]})
    monkeypatch.setattr(secrets_store, "get_ai_key", lambda: "sk-admin-key")
    await evening_report_jobs.after_job(repo, job)
    assert not evening_report_jobs._BACKGROUND_RECAP_TASKS

    monkeypatch.setattr(preferences, "get_recap_pipeline_auto_run", lambda: {"enabled": True, "owner_id": None})
    await evening_report_jobs.after_job(repo, job)
    assert not evening_report_jobs._BACKGROUND_RECAP_TASKS

    monkeypatch.setattr(preferences, "get_recap_pipeline_auto_run", lambda: {"enabled": True, "owner_id": admin["id"]})
    monkeypatch.setattr(secrets_store, "get_ai_key", lambda: "")
    await evening_report_jobs.after_job(repo, job)
    assert not evening_report_jobs._BACKGROUND_RECAP_TASKS

    # 2. 开关开启 + owner_id + AI Key -> 异步派生后台任务，落盘记账且不外发推送
    monkeypatch.setattr(secrets_store, "get_ai_key", lambda: "sk-admin-key")
    await evening_report_jobs.after_job(repo, job)
    pending = list(evening_report_jobs._BACKGROUND_RECAP_TASKS)
    assert len(pending) == 1
    await asyncio.gather(*pending)
    assert not evening_report_jobs._BACKGROUND_RECAP_TASKS
    assert llm_calls["n"] == 4
    assert pushed == []
    assert recap_pipeline.is_archive_complete(tmp_path, DAY.isoformat()) is True

    usage = credit_store.usage_for_users([accounts.get_user(admin["id"])])[admin["id"]]
    assert usage["total_calls"] == 4
    assert usage["total_tokens"] == 2000

    # 3. 同日再次触发 after_job（如 force=True 重建晚报）幂等跳过，不再消耗 Token
    await evening_report_jobs.after_job(repo, job)
    assert not evening_report_jobs._BACKGROUND_RECAP_TASKS
    assert llm_calls["n"] == 4

    # 4. shutdown 清理接口可取消在途任务
    blocker = asyncio.Event()

    async def slow_task():
        await blocker.wait()

    t = asyncio.create_task(slow_task())
    evening_report_jobs._BACKGROUND_RECAP_TASKS.add(t)
    await evening_report_jobs.shutdown_background_recap_tasks()
    assert t.cancelled()
    assert not evening_report_jobs._BACKGROUND_RECAP_TASKS


def test_sync_index_minute_runs_when_stock_minute_disabled_and_skips_evening_or_manual(closing, monkeypatch):
    repo, caps, steps, _ = closing
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_index": False,
        "minute_sync_enabled": False,
    })
    res_post = daily_pipeline.run_now(repo, caps, postmarket=True)
    assert "index_minute" in steps
    assert "minute" not in steps
    assert "sync_minute" in res_post["skipped_stages"]
    assert "sync_index_minute" not in res_post["skipped_stages"]
    assert res_post["index_minute"]["status"] == "complete"

    steps.clear()
    res_evening = daily_pipeline.run_now(repo, caps, postmarket=True, evening_only=True)
    assert "index_minute" not in steps
    assert "index_minute" not in res_evening

    steps.clear()
    res_manual = daily_pipeline.run_now(repo, caps, with_analysis=True)
    assert "index_minute" not in steps
    assert "index_minute" not in res_manual


def test_sync_index_minute_skips_when_minute_capability_unavailable(closing, monkeypatch):
    repo, _, steps, _ = closing
    no_min_caps = CapabilitySet({cap: CapabilityLimits() for cap in (Cap.KLINE_DAILY_BATCH, Cap.ADJ_FACTOR, Cap.QUOTE_POOL)})
    monkeypatch.setattr(ordinary_minute, "minute_allowed", lambda _c: False)
    result = daily_pipeline.run_now(repo, no_min_caps, postmarket=True)
    assert "index_minute" not in steps
    assert "sync_index_minute" in result["skipped_stages"]
    assert result["index_minute"]["status"] == "skipped"
    assert result["index_minute"]["expected_pairs"] == 0
    assert "publication" in steps


@pytest.mark.parametrize("mode", ["timeout_gaps", "exception"])
def test_sync_index_minute_failures_and_timeouts_never_block_pipeline_or_publication(closing, monkeypatch, mode):
    repo, caps, steps, _ = closing
    if mode == "timeout_gaps":
        monkeypatch.setattr(
            ordinary_minute,
            "ensure_core_index_minutes",
            lambda *_a, **_kw: {
                "status": "partial",
                "as_of": DAY.isoformat(),
                "days": [DAY.isoformat()],
                "expected_pairs": 4,
                "initially_complete": 1,
                "repaired_pairs": 1,
                "still_missing": 2,
                "timed_out": True,
                "gaps": [
                    {"symbol": "399006.SZ", "date": DAY.isoformat(), "reason": "分钟不完整"},
                    {"symbol": "000680.SH", "date": DAY.isoformat(), "reason": "分钟不完整"},
                ],
            },
        )
    else:
        monkeypatch.setattr(
            ordinary_minute,
            "ensure_core_index_minutes",
            Mock(side_effect=RuntimeError("指数分钟网络故障")),
        )
    result = daily_pipeline.run_now(repo, caps, postmarket=True)
    assert result["stage_errors"] == []
    assert "publication" in steps
    if mode == "timeout_gaps":
        assert result["index_minute"]["timed_out"] is True
        assert result["index_minute"]["repaired_pairs"] == 1
        assert result["index_minute"]["still_missing"] == 2
    else:
        assert result["index_minute"]["status"] == "error"
        assert "指数分钟网络故障" in result["index_minute"]["reason"]


def test_sync_index_minute_cancellation_propagates_without_swallowing(closing, monkeypatch):
    repo, caps, steps, _ = closing
    monkeypatch.setattr(
        ordinary_minute,
        "ensure_core_index_minutes",
        Mock(side_effect=pipeline_jobs.JobCancelledError("job-cancel-index-min")),
    )
    with pytest.raises(pipeline_jobs.JobCancelledError):
        daily_pipeline.run_now(repo, caps, postmarket=True)
    assert "publication" not in steps


@pytest.mark.parametrize("repaired_pairs,expect_minute", [(2, True), (0, False)])
def test_trigger_pipeline_job_publishes_minute_when_index_minute_repaired(
    tmp_path, monkeypatch, repaired_pairs, expect_minute
):
    from app.services import shared_runtime

    store = JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    monkeypatch.setattr(pipeline, "job_store", store)
    monkeypatch.setattr(pipeline_jobs, "_run_slot_owner", None)
    monkeypatch.setattr(pipeline_jobs, "_CANCEL_FLAGS", {})
    monkeypatch.setattr(preferences, "load", lambda: {"minute_sync_enabled": False})
    published: list[list[str]] = []
    monkeypatch.setattr(
        daily_pipeline,
        "run_now",
        lambda *_a, **_kw: {
            "daily_days": 1,
            "index_minute": {
                "status": "complete",
                "as_of": DAY.isoformat(),
                "days": [DAY.isoformat()],
                "expected_pairs": 4,
                "initially_complete": 4 - repaired_pairs,
                "repaired_pairs": repaired_pairs,
                "still_missing": 0,
                "timed_out": False,
                "gaps": [],
            },
        },
    )
    monkeypatch.setattr(shared_runtime, "publish_data_update", lambda _root, ds: published.append(list(ds)))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), refresh_cache=lambda **_kw: None)

    async def run():
        await pipeline.trigger_pipeline_job(repo, object(), postmarket=True)
        await asyncio.gather(*pipeline._tasks)

    asyncio.run(run())
    assert len(published) == 1
    assert ("minute" in published[0]) is expect_minute


def test_real_postmarket_pipeline_preserves_partial_repaired_pairs_and_publishes_minute_on_d_minus_1_oserror(
    closing, monkeypatch
):
    from app import market_time
    from app.services import job_runner, kline_sync, shared_runtime
    from app.services.evening_report_store import atomic_json

    repo, caps, steps, _ = closing
    monkeypatch.setattr(market_time, "cn_today", lambda: DAY)
    prev_day = date(2026, 10, 15)
    atomic_json(
        repo.store.data_dir / "calendar" / "trading_days.json",
        {"days": [str(prev_day), str(DAY)], "start": str(prev_day), "end": str(DAY)},
    )
    prev_path = repo.store.data_dir / "kline_index_daily" / f"date={prev_day}" / "part.parquet"
    prev_path.parent.mkdir(parents=True, exist_ok=True)
    bars(list(CORE_INDEX_SYMBOLS), prev_day).write_parquet(prev_path)

    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_index": False,
        "minute_sync_enabled": False,
    })
    monkeypatch.setattr(ordinary_minute, "ensure_core_index_minutes", ENSURE_CORE_INDEX_MINUTES)

    def _valid_day_df(symbols, *, start_time, **_kwargs):
        base = datetime.combine(start_time.date(), datetime.min.time())
        slots = [*range(571, 691), *range(781, 901)]
        rows = [
            {
                "symbol": sym,
                "datetime": base + timedelta(minutes=m),
                "open": 10.5,
                "high": 10.5,
                "low": 10.5,
                "close": 10.5,
                "volume": 100.0,
                "amount": 1000.0,
            }
            for sym in symbols
            for m in slots
        ]
        return pl.DataFrame(rows)

    monkeypatch.setattr(kline_sync, "sync_minute_batch", _valid_day_df)
    real_replace = kline_sync.replace_minute_partition_pairs

    def flaky_replace(df, minute_dir, pairs, on_persist=None):
        pairs = list(pairs)
        if pairs[0][1] == prev_day:
            raise OSError("disk full on D-1")
        return real_replace(df, minute_dir, pairs, on_persist=on_persist)

    monkeypatch.setattr(kline_sync, "replace_minute_partition_pairs", flaky_replace)

    published: list[list[str]] = []
    monkeypatch.setattr(shared_runtime, "publish_data_update", lambda _root, ds: published.append(list(ds)))
    store = JobStore(store_dir=repo.store.data_dir / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    monkeypatch.setattr(pipeline, "job_store", store)
    monkeypatch.setattr(pipeline_jobs, "_run_slot_owner", None)
    monkeypatch.setattr(pipeline_jobs, "_CANCEL_FLAGS", {})
    monkeypatch.setattr(job_runner, "_tasks", set())

    async def _run():
        submitted = await job_runner.trigger_pipeline_job(repo, caps, postmarket=True)
        await asyncio.gather(*job_runner._tasks)
        return store.get(submitted["job_id"])

    job = asyncio.run(_run())
    assert job["status"] == "succeeded"
    assert job["result"]["stage_errors"] == []
    im = job["result"]["index_minute"]
    assert im["status"] == "partial"
    assert im["expected_pairs"] == 8
    assert im["initially_complete"] == 0
    assert im["repaired_pairs"] == 4
    assert im["still_missing"] == 4
    assert "disk full on D-1" in im["reason"]
    assert "publication" in steps
    finalize_events = [ds for ds in published if "daily" in ds]
    assert len(finalize_events) == 1
    assert "minute" in finalize_events[0]
