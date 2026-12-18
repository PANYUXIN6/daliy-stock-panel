"""盘后管道 + 盘前维表同步。

调度:
  09:10 盘前 — 同步个股维表 instruments (全量覆盖)
  16:00 盘后 — 正式行情与指标验收后增量计算环境；数据页仍可手动同步。

盘后同步策略:
  日 K: QuoteService 交易时段已实时落盘 → 有数据时跳过 batch,首次拉 1 年区间
  除权因子: 从已有数据最新日期的下一天开始增量获取,避免重复拉取和计算
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import date as _date
from pathlib import Path

import polars as pl
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import settings
from app.indicators.pipeline import filter_halt_days, run_pipeline
from app.market_time import CN_TZ, cn_now, cn_today
from app.services import data_integrity, index_sync, instrument_sync, kline_sync
from app.services import preferences as _prefs
from app.services.index_const import CORE_INDEX_SYMBOLS, PIPELINE_INDEX_SYMBOLS
from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.pools import DEMO_SYMBOLS, get_pool
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)

ProgressCb = Callable[..., None]


def _prune_partial_enriched_partitions(
    daily_dir: Path, enriched_dir: Path, *, max_dates: int = 10,
) -> list[str]:
    """删除最近窗口内 symbol 覆盖不完整的 enriched 日期分区, 返回被删的日期 (#223)。

    自选实时路径会在全市场 enriched 生成前提前创建当日分区 (只有几只自选),
    仅按日期目录计数比较会把它误判为完整分区而跳过计算, 造成日K缺失与
    均线错误。按与加工相同的停牌过滤口径检查 symbol 覆盖, 不能直接比较
    行数: 正常剔除停牌记录会让 enriched 少行, 导致每次管道都删除重算。
    删除后 run_pipeline(new_dates_only=True) 会把它们当"新日期"全市场补齐。
    daily 同日分区不存在 (今日日K尚未同步) 时不处理, 留给当日正常流程。
    限制检查最近 max_dates 个日期分区, 避免每轮管道全量扫描多年历史 Parquet。
    """
    import shutil

    pruned: list[str] = []
    parts = sorted(enriched_dir.glob("date=*"), key=lambda p: p.name)
    if max_dates > 0 and len(parts) > max_dates:
        parts = parts[-max_dates:]
    for part in parts:
        daily_part = daily_dir / part.stem
        if not daily_part.exists():
            continue
        try:
            expected: set[str] = set()
            # 每次只读单文件的停牌判定列, 不加载全历史或指标宽表。
            for path in daily_part.glob("*.parquet"):
                schema = pl.read_parquet_schema(path)
                if not {"symbol", "open", "high"}.issubset(schema):
                    raise ValueError("daily 缺少 symbol/open/high, 无法判断有效标的覆盖")
                columns = [c for c in ("symbol", "open", "high", "volume", "amount") if c in schema]
                daily = pl.read_parquet(path, columns=columns)
                expected.update(filter_halt_days(daily)["symbol"].drop_nulls().to_list())
            actual: set[str] = set()
            for path in part.glob("*.parquet"):
                actual.update(pl.read_parquet(path, columns=["symbol"])["symbol"].drop_nulls().to_list())
        except Exception as e:  # noqa: BLE001 -- 检查失败保留原分区，沿用warning而非删除数据
            logger.warning("enriched 覆盖检查跳过 %s, 保留分区: %s", part.name, e, exc_info=True)
            continue
        if expected - actual:
            shutil.rmtree(part, ignore_errors=True)
            pruned.append(part.stem.split("=")[1])
    return pruned


def _prune_stale_price_partitions(
    daily_dir: Path, enriched_dir: Path, max_dates: int = 5
) -> list[str]:
    """删除收盘价与官方日线不一致的 enriched 日期分区。

    实时 flush 写入的当日分区行数与 daily 相同, 但收盘价可能停留在收盘集合
    竞价前的快照 (实测: TickFlow 实时端点收盘后仍长期返回旧价, 3392/5554 只
    股票当日收盘价与官方日线不符), #223 的行数校验识别不到。对最近若干交易日
    做值级比对: enriched.raw_close 与 daily.close 任一标的差超过半个最小报价
    单位即删分区, 由后续增量重算按官方日线全市场重建。
    """
    import shutil

    common = sorted(
        (
            p.stem.split("=", 1)[1]
            for p in enriched_dir.glob("date=*")
            if (daily_dir / p.stem).exists()
        ),
        reverse=True,
    )[:max_dates]
    pruned: list[str] = []
    for ds in common:
        try:
            daily = pl.read_parquet(
                daily_dir / f"date={ds}" / "*.parquet", columns=["symbol", "close"]
            )
            enr = pl.read_parquet(
                enriched_dir / f"date={ds}" / "*.parquet", columns=["symbol", "raw_close"]
            )
        except Exception:
            logger.exception("enriched closing price comparison skipped: %s", ds)
            continue  # 列缺失/不可读 → 交给既有完整性检查兜底
        joined = enr.join(daily, on="symbol", how="inner").drop_nulls()
        if joined.is_empty():
            continue
        bad = joined.filter((pl.col("raw_close") - pl.col("close")).abs() > 0.005)
        if not bad.is_empty():
            shutil.rmtree(enriched_dir / f"date={ds}", ignore_errors=True)
            pruned.append(ds)
    return pruned


class PipelineStageError(RuntimeError):
    """管道有阶段软失败(数据可能陈旧)时抛出, 让上层 job_store 把任务标记为 failed。

    这些阶段单独 try/except 吞掉异常以不中断整条管道, 但一旦失败即代表对应数据陈旧。
    异常由任务边界记录为 failed，不能在复盘与收尾尚未完成时上报成功。
    """

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("盘后管道部分阶段失败: " + "; ".join(errors))


def _noop(stage: str, pct: int, msg: str, **kwargs) -> None:
    pass


def _invalidate(table: str | None = None) -> None:
    """stage 写完调用,让 /api/data/status 只重算被影响的那张表。"""
    from app.api.data import invalidate_data_cache
    invalidate_data_cache(table)


def _resolve_universe(capset: CapabilitySet, repo=None) -> list[str]:
    """解析标的池 — 以 CN_Equity_A (沪深京A股 ~5522只) 为主。

    有 batch 能力 → 直接拉 CN_Equity_A universe
    其他用户 → 用 instruments parquet + watchlist 兜底

    repo 传入时过滤自选兜底里的指数 symbol (指数日K走独立 kline_index_* 存储,
    进股票池会污染 kline_daily/kline_minute)。ETF 刻意保留 (既有行为)。
    """
    if capset.has(Cap.KLINE_DAILY_BATCH):
        try:
            all_a = get_pool("CN_Equity_A", refresh=True)
            if all_a:
                return sorted(all_a)
        except Exception as e:  # noqa: BLE001
            logger.warning("CN_Equity_A pool unavailable, fallback: %s", e)

    # Free 用户兜底: instruments parquet + watchlist + demo
    base: set[str] = set(DEMO_SYMBOLS)
    from app.services.user_runtime import active_watchlist_symbols
    base.update(active_watchlist_symbols(settings.data_dir))
    d = Path(settings.data_dir)
    inst_path = d / "instruments" / "instruments.parquet"
    if inst_path.exists():
        try:
            inst = pl.read_parquet(inst_path, columns=["symbol"])
            base.update(inst["symbol"].to_list())
        except Exception as e:  # noqa: BLE001
            logger.warning("instruments supplement failed: %s", e)
    # 过滤自选兜底里的指数 symbol (指数日K走独立 kline_index_* 存储,
    # 进股票池会污染 kline_daily/kline_minute)。ETF 刻意保留 (既有行为)。
    if repo is not None:
        base -= set(repo.get_index_symbol_set())
    return sorted(base)


def _index_window_start(data_dir: Path, today: _date, override: _date | None,
                        stale: _date | None) -> _date:
    from datetime import timedelta

    if override:
        return override
    latest = data_integrity.latest_index_closes(data_dir, today, CORE_INDEX_SYMBOLS)
    start = min(latest.get(symbol, today - timedelta(days=365)) for symbol in CORE_INDEX_SYMBOLS)
    return min(start, stale) if stale is not None else start


def _prepare_postmarket_inputs(prefetch, repo, capset, today: _date,
                               index_start: _date, *, evening_only: bool = False) -> None:
    """只并发轻量取数；历史指数、仓库写入、指标计算均留在管道线程。"""
    import asyncio
    from datetime import datetime

    from app.services import auction_benchmark, dragon_tiger, ext_presets

    if 0 <= (today - index_start).days <= index_sync.INDEX_PREFETCH_MAX_DAYS:
        prefetch.submit("prefetch_index", "预取核心指数", lambda: index_sync.prepare_index_daily(
            capset, list(CORE_INDEX_SYMBOLS),
            datetime.combine(index_start, datetime.min.time(), tzinfo=CN_TZ),
            datetime.combine(today, datetime.min.time(), tzinfo=CN_TZ), coverage_day=today,
        ))
    for config_id, task_id, label in (
        ("ext_gn_ths", "prefetch_concept", "预取概念分类"),
        ("ext_hy_ths", "prefetch_industry", "预取行业分类"),
    ):
        def prepare_classification(config_id=config_id, task_id=task_id, label=label):
            def progress(done, total):
                prefetch.check_cancelled()
                prefetch.progress.task(task_id, label, "running", int(100 * done / total),
                                       f"{label}：{done}/{total} 只")
            return asyncio.run(ext_presets.prepare_preset(config_id, repo.store.data_dir, on_progress=progress))
        prefetch.submit(task_id, label, prepare_classification)
    if not evening_only:
        prefetch.submit("prefetch_auction", "预取竞价风向标", lambda:
                        auction_benchmark.prepare_auction_benchmark(repo.store.data_dir, today))
        prefetch.submit("prefetch_dragon_tiger", "预取龙虎榜", lambda:
                        dragon_tiger.prepare_dragon_tiger(repo.store.data_dir, today))


def run_instruments_sync(repo: KlineRepository) -> dict:
    """盘前同步个股维表。

    维表含当日涨跌停价 (limit_up/down), 同步完成后刷新 enriched 内存缓存,
    确保跨天后连板梯队/选股等读到的是基于最新维表的数据 (而非前一交易日残留)。
    """
    rows = instrument_sync.sync_instruments(repo.store.data_dir)
    _refresh_instruments_view(repo)
    _invalidate("instruments")
    # 维表更新后重建 enriched 缓存 (clear + refresh, 与设置页「清理并刷新」同等效果)
    if rows > 0:
        repo.clear_cache()
        repo.refresh_cache()
    return {"instruments_rows": rows}


def run_scheduled_instruments_sync(repo: KlineRepository) -> bool:
    """到达配置时点后补齐今日维表；启动和 Cron 共用持久化去重。"""
    from app.services.trading_day import is_trading_day

    now = cn_now()
    schedule = _prefs.get_instruments_schedule()
    if (now.hour, now.minute) < (schedule["hour"], schedule["minute"]):
        return False
    if is_trading_day(now, data_dir=repo.store.data_dir) is not True:
        return False
    if instrument_sync.instruments_synced_on(repo.store.data_dir, now.date()):
        return False

    def _instruments_task(on_progress=None):
        # 启动检查与 Cron 可能同时到点，取得执行槽后再核对持久化结果。
        if instrument_sync.instruments_synced_on(repo.store.data_dir, cn_today()):
            return {"instruments_rows": 0}
        emit = on_progress or _noop
        emit("sync_instruments", 0, "同步个股维表…")
        result = run_instruments_sync(repo)
        if result["instruments_rows"] <= 0:
            raise RuntimeError("股票基础资料同步未返回有效数据")
        emit("done", 100, f"个股维表同步完成,{result['instruments_rows']} 只标的")
        return result

    return _run_tracked(_instruments_task, "instruments_sync")


def run_now(
    repo: KlineRepository,
    capset: CapabilitySet,
    on_progress: ProgressCb | None = None,
    override_start_date: _date | None = None,
    *,
    postmarket: bool = False,
    target_date: _date | None = None,
    with_analysis: bool = False,
    evening_only: bool = False,
) -> dict:
    from app.services.pipeline_prefetch import PipelinePrefetch, PipelineProgress

    progress = PipelineProgress(on_progress or _noop)
    prefetch = PipelinePrefetch(progress)
    try:
        return _run_now(repo, capset, progress, override_start_date,
                        postmarket=postmarket, target_date=target_date,
                        with_analysis=with_analysis, evening_only=evening_only, prefetch=prefetch)
    except BaseException as exc:
        from app.services.pipeline_jobs import JobCancelledError

        with suppress(JobCancelledError):
            progress.finish("cancelled" if isinstance(exc, JobCancelledError) else "failed", str(exc))
        raise
    finally:
        prefetch.close()


def _run_now(
    repo: KlineRepository,
    capset: CapabilitySet,
    on_progress: ProgressCb,
    override_start_date: _date | None = None,
    *,
    postmarket: bool = False,
    target_date: _date | None = None,
    with_analysis: bool = False,
    evening_only: bool = False,
    prefetch,
) -> dict:
    """立即执行一次盘后管道,支持进度回调。

    跳过的 stage **不 emit**,避免前端把"无 capability"的卡片错误标记为 active/done。
    result 里带 skipped_stages 列表供前端展示。

    override_start_date: 传入时强制走 batch 拉取分支,用该日期作为日K/除权/指数的
        拉取起点(到今天),用于「数据修正/补数据」场景。None 时走原有自动判定逻辑。
    postmarket: 自动盘后任务强制同步 A 股、核心指数与环境，并验收当日正式数据。
    with_analysis: 用户主动更新／补齐历史，固定准备分析依赖，分钟历史独立更新。
    target_date: 排队任务的目标北京日期，跨日期后不执行。
    evening_only: 手动晚报只准备并验收必需输入，在步骤8后结束。
    """
    emit = on_progress
    skipped: list[str] = []
    # 阶段软失败累积: 下列阶段 try/except 吞异常以不中断管道, 但失败即代表数据可能陈旧。
    # 管道末尾若非空则抛 PipelineStageError, 让任务终态如实标记为 failed(而非误报成功)。
    stage_errors: list[str] = []
    # 核心阻塞错误 (如核心指数失败) 阻断步骤 6-8 的环境/主线/晚报验收;
    # 可选阶段 (如 ETF) 仅计入 stage_errors, 不阻断核心盘后产出。
    core_stage_errors: list[str] = []
    from app.services import postmarket as postmarket_service
    from app.services.daily_coverage import DailyCoverage, DailyCoverageError

    today = cn_today()
    if evening_only and not postmarket:
        raise ValueError("晚报输入准备必须启用盘后完整性验收")
    if with_analysis and not index_sync.daily_source_available(capset):
        raise DailyCoverageError("日线批量能力不可用，无法更新股票与核心指数，请先配置数据源")
    if postmarket and target_date is not None and target_date != today:
        raise DailyCoverageError("盘后任务已跨日期，取消本次排队执行")
    coverage = DailyCoverage(today) if postmarket else None
    index_coverage = DailyCoverage(today) if postmarket else None
    readiness: dict = {}
    if postmarket:
        from app.services.evening_report_store import EveningReportStore

        EveningReportStore(repo.store.data_dir).save_readiness(today.isoformat(), {
            "date": today.isoformat(), "complete": False, "reason": "新一轮盘后输入正在验收",
        })

    # 显式或定时管道已持有唯一写入槽，先续修此前自检确认的历史问题。
    from app.services import preferences as _prefs_repair
    from app.services.integrity_check import repair_known_data

    repair_assets: tuple[str, ...] | None = None
    if postmarket or with_analysis:
        repair_assets = (
            ("stock", "index", "etf")
            if (not evening_only and _prefs_repair.get_pipeline_pull_etf())
            else ("stock", "index")
        )
    repair_known_data(repo, capset, on_progress=emit, assets=repair_assets)

    # 自动盘后与显式修正都需要完整当前 A 股名单，不能使用可能只返回部分行情的池。
    require_full_universe = postmarket or with_analysis or override_start_date is not None
    # Step 0: 先同步个股维表, 再解析标的池 — 确保标的池基于最新 instruments
    emit("sync_instruments", 2, "同步个股维表…")
    inst_rows = instrument_sync.sync_instruments(
        repo.store.data_dir, **({"require_complete": True} if require_full_universe else {}),
    )
    if require_full_universe and inst_rows <= 0:
        raise DailyCoverageError("当日股票维表未返回有效数据")
    if inst_rows > 0:
        _refresh_instruments_view(repo)
    emit("sync_instruments", 8, f"个股维表同步完成,{inst_rows} 只标的")
    _invalidate("instruments")

    emit("resolve_universe", 9, "解析标的池…")
    universe = (postmarket_service.stock_universe(repo, today) if require_full_universe
                else _resolve_universe(capset, repo))
    emit("resolve_universe", 10, f"标的池规模:{len(universe)} 只")

    # Step 1: 日 K 同步
    #   override_start_date 传入 → 强制 batch 拉取 [override_start_date ~ today] (数据修正)
    #   付费档 + 今天有数据 → 实时行情接口拉一次覆写（1请求全市场）
    #   有历史数据 → batch K-line API 补齐缺口
    #   无任何数据 → batch K-line API 拉首次 1 年
    from datetime import datetime as _dt
    from datetime import timedelta as _td
    boundary_tz = CN_TZ if postmarket or with_analysis else None
    latest_daily = repo.latest_daily_date()
    # 管道「今天」必须是北京日期: 美西主机 15:35 北京时间仍是本地昨天,
    # date.today() 会把昨日日K当成已齐, 当日官方收盘价永远拉不进来。
    today_exists = latest_daily and latest_daily >= today
    new_daily_days = 0

    # 完整性自愈: 检测最近交易日的盘中快照/缺口 (盘中停机后次日开实时会留下
    # 中午快照, 而下方"今天已有数据→只刷今天"分支会让它永久留存)。
    # 命中 → 本次管道放弃实时覆写分支, 降级为从最早坏日起的范围拉取。
    integrity_issues: list = []
    stale_day: _date | None = None
    etf_stale_day: _date | None = None
    index_stale_day: _date | None = None
    if override_start_date is None:
        try:
            integrity_issues = data_integrity.scan_recent_integrity(
                repo.store.data_dir, today=today,
            )
            if integrity_issues:
                stale_day = data_integrity.earliest_issue_day(integrity_issues, ("kline_daily",))
                etf_stale_day = data_integrity.earliest_issue_day(integrity_issues, ("kline_etf_daily",))
                index_stale_day = data_integrity.earliest_issue_day(
                    integrity_issues, ("kline_index_daily",), symbols=CORE_INDEX_SYMBOLS,
                )
                logger.warning(
                    "integrity: 检测到 %d 个不完整分区(%s), 本次管道改走范围拉取修复",
                    len(integrity_issues), data_integrity.describe_issues(integrity_issues),
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("integrity scan failed (soft, 按无坏数据处理): %s", e)
            integrity_issues = []
    # 日K范围拉取的起点(分支3补缺口/分支4首次/数据修正); 实时增量/跳过时为 None。
    # 供 Step 1.5 除权因子回溯范围对齐: 范围拉取→用日K范围, 非范围→最近N天兜底。
    daily_range_start: _date | None = None

    # A 股日K拉取开关(默认开);关闭时跳过日K同步,保留已有数据。
    # 数据修正(override_start_date)时即使关闭开关也强制拉取 — 修正就是来补数据的。
    pull_a_share = postmarket or with_analysis or _prefs.get_pipeline_pull_a_share()
    if not pull_a_share and not override_start_date:
        emit("sync_daily", 45, "已跳过 A 股日K同步(拉取内容未勾选)")
        emit.finish("skipped")
        skipped.append("sync_daily")
        logger.info("sync_daily: skipped (pipeline_pull_a_share=False)")
    elif override_start_date:
        # 数据修正: 强制用传入日期作起点 batch 拉取, 忽略实时行情覆写分支。
        start_date = override_start_date
        daily_range_start = start_date
        emit("sync_daily", 12, f"获取日K [{start_date} ~ {today}]…")
        logger.info("sync_daily: [%s ~ %s] repair/override", start_date, today)

        def _daily_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_daily", 12 + int(33 * cur / tot),
                 f"日K 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        written_daily = kline_sync.sync_and_persist_daily_batch(
            universe, repo, capset,
            start_date=_dt.combine(start_date, _dt.min.time(), tzinfo=boundary_tz),
            end_date=_dt.combine(today, _dt.min.time(), tzinfo=boundary_tz),
            on_chunk_done=_daily_chunk_progress,
            **({"coverage": coverage} if coverage is not None else {}),
        )
        gap_days = (today - start_date).days
        new_daily_days = gap_days
        emit("sync_daily", 45, f"日K 完成,覆盖 {gap_days} 天")
        logger.info("sync_daily: [%s ~ %s] done, %d days", start_date, today, gap_days)
    elif (
        today_exists
        and stale_day is None
        and capset.has(Cap.QUOTE_POOL)
        and _prefs.get_daily_data_provider() == "tickflow"
        and not postmarket
        and not with_analysis
    ):
        # 付费档:今天有数据(QuoteService 已落盘)→ 实时行情覆写,确保最新。
        # stale_day 非空时禁用本分支: "只刷今天"会让停机日的盘中快照永久留存,
        # 降级到下方 batch 路径从坏日起重拉。
        # free/none 档无 quote.pool 能力,即便今天已有数据(如从 expert 降级),
        # 也降级到下方 batch 路径刷新,避免调用无权限的实时行情接口。
        emit("sync_daily", 12, f"获取日K [{today} ~ {today}] 实时行情…")
        written_daily = kline_sync.sync_daily_by_quotes(repo)
        new_daily_days = 1
        emit("sync_daily", 45, f"日K 完成,{written_daily} 只标的")
        logger.info("sync_daily: [%s ~ %s] live quotes, %d symbols", today, today, written_daily)
    elif latest_daily or stale_day:
        # 有历史 → batch 补齐缺口。
        # 也覆盖"今天已有数据但无实时行情权限(free/none)"的降级场景:
        #   此时 start_date = latest_daily = today,batch 刷新当天日K。
        # 完整性修复场景: start_date = min(本地最新日, 最早坏日) —
        #   today_exists 时 latest_daily=今天, 不取 min 会漏掉坏日。
        start_date = min(d for d in (latest_daily, stale_day) if d is not None)
        daily_range_start = start_date
        emit("sync_daily", 12, f"获取日K [{start_date} ~ {today}]…")
        logger.info("sync_daily: [%s ~ %s] %s", start_date, today,
                    "refresh today" if today_exists else "gap fill")

        def _daily_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_daily", 12 + int(33 * cur / tot),
                 f"日K 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        written_daily = kline_sync.sync_and_persist_daily_batch(
            universe, repo, capset,
            start_date=_dt.combine(start_date, _dt.min.time(), tzinfo=boundary_tz),
            end_date=_dt.combine(today, _dt.min.time(), tzinfo=boundary_tz),
            on_chunk_done=_daily_chunk_progress,
            **({"coverage": coverage} if coverage is not None else {}),
        )
        gap_days = (today - start_date).days
        new_daily_days = gap_days
        emit("sync_daily", 45, f"日K 完成,覆盖 {gap_days} 天")
        logger.info("sync_daily: [%s ~ %s] done, %d days", start_date, today, gap_days)
    else:
        # 首次：无任何数据 → batch 拉 1 年
        start_date = today - _td(days=365)
        daily_range_start = start_date
        emit("sync_daily", 12, f"获取日K [{start_date} ~ {today}]…")
        logger.info("sync_daily: [%s ~ %s] initial fetch", start_date, today)

        def _daily_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_daily", 12 + int(33 * cur / tot),
                 f"日K 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        written_daily = kline_sync.sync_and_persist_daily_batch(
            universe, repo, capset,
            start_date=_dt.combine(start_date, _dt.min.time(), tzinfo=boundary_tz),
            end_date=_dt.combine(today, _dt.min.time(), tzinfo=boundary_tz),
            on_chunk_done=_daily_chunk_progress,
            **({"coverage": coverage} if coverage is not None else {}),
        )
        new_daily_days = 365
        emit("sync_daily", 45, "日K 完成")
        logger.info("sync_daily: [%s ~ %s] done", start_date, today)
    _invalidate("daily")
    if coverage is not None:
        postmarket_service.reconcile_daily_status(
            coverage, universe,
            check_cancel=lambda: emit("sync_daily", 45, "核对当日停复牌与新股上市状态…", skip_log=True),
        )
        readiness["daily"] = coverage.require(universe)
        postmarket_service.save_suspensions(repo.store.data_dir, coverage)
        emit("sync_daily", 45,
             f"{today} 正式日线验收通过：交易 {readiness['daily']['active']} 只，"
             f"停牌 {readiness['daily']['halted']} 只，"
             f"尚未上市 {readiness['daily'].get('not_listed', 0)} 只")

    # 完整性修复时删除股票 enriched 的坏分区: 增量重算只算 enriched 里不存在
    # 的日期, 盘中快照日分区已存在(虽是错的), 不删永远不会被重算。删除后
    # Step 2 把这些日期当"新日期"重算，使用剩余分区最近 60 天做历史前缀。
    repair_start = override_start_date if override_start_date is not None else stale_day
    if with_analysis:
        # 本轮重拉的日期同步重算，成交量额修订也不能留下旧指标。
        repair_start = min(d for d in (repair_start, daily_range_start) if d is not None)
    if postmarket:
        # 正式日线可能只修订成交量额，既有收盘价比较无法发现；当日必须重新加工。
        repair_start = min(d for d in (repair_start, today) if d is not None)
    if repair_start is not None:
        try:
            from app.services.data_integrity import prune_enriched_partitions
            pruned = prune_enriched_partitions(
                repo.store.data_dir, repair_start, "kline_daily_enriched",
            )
            if pruned:
                logger.info("integrity: 已删除 %d 个待重算的 enriched 分区 (≥ %s)", pruned, repair_start)
        except Exception as e:
            if with_analysis:
                raise
            logger.warning("enriched prune failed (soft): %s", e)


    # 单标的新鲜度: 全局 max(date) 会被任一有今日数据的标的"拉高", 掩盖停牌/复牌/
    # 一直拉失败而掉队的个股缺口(全局判据只刷"今天", 永不回补掉队标的的历史缺口)。
    # 这里检测并**可见化**(WARNING + 计入结果), 让掉队标的不再隐形。
    # (自动回补暂不做 —— 需带退市判定, 否则对已退市标的每轮空拉浪费 API 额度。)
    lagging_symbols: list[str] = []
    if pull_a_share and latest_daily:
        try:
            lagging_symbols = repo.symbols_lagging(today, min_gap_days=3)
            if lagging_symbols:
                logger.warning("日K新鲜度: %d 只标的落后 >3 日 (停牌/退市/拉取失败; 样例: %s)",
                               len(lagging_symbols), lagging_symbols[:10])
        except Exception as e:  # noqa: BLE001
            # 诊断性指标，失败仅记日志，不阻断核心盘后环境/主线/晚报
            logger.warning("laggard detection failed: %s", e)

    # Step 1.5: 同步除权因子 — 范围与日K拉取方式对齐
    #   日K范围拉取(补缺口/首次) → 除权用日K范围 [daily_range_start, now]
    #     首次会覆盖整个日K区间内的历史除权事件; 补缺口天然只增量(起点=latest_daily≈昨天)
    #   日K实时增量/跳过(分支2/分支1) → 除权兜底拉最近 30 天, 补可能遗漏的新除权
    #     (这两类分支不拉历史日K, 除权不能用日K范围, 只能兜底最近几日)
    _written_adj = 0
    affected_symbols: list[str] = []
    adj_provider = _prefs.get_adj_factor_provider()
    can_sync_adj = capset.has(Cap.ADJ_FACTOR) or adj_provider != "tickflow"
    if (postmarket or with_analysis) and not can_sync_adj:
        raise DailyCoverageError("除权因子能力不可用，无法确认复权指标已更新")
    if can_sync_adj:
        from datetime import datetime, timedelta
        adj_end = cn_now()
        if daily_range_start is not None:
            adj_start = datetime.combine(daily_range_start, datetime.min.time(), tzinfo=CN_TZ)
        else:
            # 日K实时增量/跳过时, 除权兜底拉最近 N 天, 覆盖周末/长假/停机期间的新除权事件。
            # 15 天: 覆盖春节/国庆最长约10天长假 + 故障恢复缓冲; sync_adj_factor 内部 merge+unique 幂等, 多拉无副作用。
            adj_start = adj_end - timedelta(days=15)
        adj_start_str = adj_start.strftime("%Y-%m-%d")
        adj_end_str = adj_end.strftime("%Y-%m-%d")
        emit("sync_adj", 50, f"获取除权因子 [{adj_start_str} ~ {adj_end_str}]…")
        logger.info("sync_adj: [%s ~ %s] start", adj_start_str, adj_end_str)

        def _adj_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_adj", 50 + int(10 * cur / tot),
                 f"除权因子批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        _written_adj, affected_symbols = kline_sync.sync_adj_factor(
            universe, repo, capset,
            start_time=adj_start, end_time=adj_end,
            on_chunk_done=_adj_chunk_progress,
            **({"require_complete": True} if postmarket or with_analysis else {}),
        )
        if affected_symbols:
            _refresh_single_view(repo, "adj_factor")
            emit("sync_adj", 60, f"除权因子完成,新增 {len(affected_symbols)} 只个股")
            logger.info("sync_adj: [%s ~ %s] done, %d symbols", adj_start_str, adj_end_str, len(affected_symbols))
        else:
            emit("sync_adj", 60, "除权因子完成,无新增")
            logger.info("sync_adj: [%s ~ %s] no new factors", adj_start_str, adj_end_str)
        _invalidate("adj_factor")
    else:
        skipped.append("sync_adj")
        emit.task("sync_adj", "同步除权因子", "skipped", message="数据源不支持除权因子")
        logger.info("sync_adj skipped: no ADJ_FACTOR capability")

    index_start = _index_window_start(repo.store.data_dir, today, override_start_date, index_stale_day)
    if postmarket:
        _prepare_postmarket_inputs(prefetch, repo, capset, today, index_start, evening_only=evening_only)

    # Step 2: 计算 enriched
    #   判断策略:
    #     - 首次 (enriched 目录不存在) → 全量
    #     - 往前扩展历史 (新日期 < enriched 已有最早日期) → 全量
    #       前面的除权因子会改变累积因子链,影响后面所有日期的复权价格
    #     - 往后新增日期或已有历史区间内的缺口
    #       → 增量补新区块(所有标的) + 受除权影响个股全日期重算
    #     - 无新日期 + 有新除权因子 → 增量: 只重算受影响个股的全部日期
    #     - 无新日期 + 无变化 → 跳过
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    enriched_exists = enriched_dir.exists() and any(enriched_dir.glob("date=*"))
    daily_dir = repo.store.data_dir / "kline_daily"
    daily_days = len(list(daily_dir.glob("date=*"))) if daily_dir.exists() else 0
    prev_enriched_days = len(list(enriched_dir.glob("date=*"))) if enriched_exists else 0

    # 部分分区修复 (#223) + 收盘价过期分区修复: 删除被实时合并提前创建、覆盖不全
    # 或收盘价停留在竞价前快照的 enriched 分区, 让下方计数比较与增量计算把它们
    # 重新当新日期处理 (值级比对以官方日线为准, 实时源不纠错也能自愈)
    if enriched_exists:
        partial_pruned = _prune_partial_enriched_partitions(daily_dir, enriched_dir)
        stale_pruned = _prune_stale_price_partitions(daily_dir, enriched_dir)
        pruned_dates = sorted(set(partial_pruned) | set(stale_pruned))
        if pruned_dates:
            logger.warning(
                "compute_enriched: 发现 %d 个异常 enriched 分区 (覆盖不全 %d / 收盘价过期 %d), "
                "已删除待重算: %s",
                len(pruned_dates), len(partial_pruned), len(stale_pruned),
                ", ".join(pruned_dates[:10]),
            )
            enriched_exists = enriched_dir.exists() and any(enriched_dir.glob("date=*"))
            prev_enriched_days = len(list(enriched_dir.glob("date=*"))) if enriched_exists else 0

    # 判断新日期方向: 找 daily 和 enriched 的日期集合做比较。
    # 不再以 daily_days > prev_enriched_days 门控: 存在按约定保留的孤儿旧 enriched
    # 分区时计数可能相等或更大, 直接求集合差确保当日/缺口日期不会被跳过。
    forward_incremental = False
    backward_extension = False

    if enriched_exists:
        daily_dates = sorted(d.stem.split("=")[1] for d in daily_dir.glob("date=*"))
        enriched_dates = sorted(d.stem.split("=")[1] for d in enriched_dir.glob("date=*"))
        if daily_dates and enriched_dates:
            earliest_enriched = enriched_dates[0]
            new_dates = set(daily_dates) - set(enriched_dates)
            if new_dates:
                # 有新日期早于 enriched 最早日期 → 往前扩展
                if any(d < earliest_enriched for d in new_dates):
                    backward_extension = True
                # 包含中间被删的异常分区; 没有新增末日也必须补算。
                # 往前扩展仍由下方优先走全量分支。
                forward_incremental = True

    def _enriched_batch_progress(cur: int, tot: int) -> None:
        emit("compute_enriched", 65 + int(23 * cur / tot),
             f"计算指标 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)

    if not enriched_exists or backward_extension:
        # 首次 或 往前扩展 → 全量
        emit("compute_enriched", 65, "全量计算 enriched…")
        logger.info("compute_enriched: full rebuild (first=%s, backward=%s, daily=%d, enriched=%d)",
                    not enriched_exists, backward_extension, daily_days, prev_enriched_days)
        written_enriched = run_pipeline(data_dir=repo.store.data_dir, on_batch_done=_enriched_batch_progress)
        new_enriched_days = len(list(enriched_dir.glob("date=*")))
        emit("compute_enriched", 88, f"enriched 完成,覆盖 {new_enriched_days} 天")
        logger.info("compute_enriched: full rebuild done, %d days", new_enriched_days)
    elif forward_incremental:
        # 往后新增日期: 增量补新区块 + 受影响个股全日期重算
        symbols_to_recompute = list(set(affected_symbols)) if affected_symbols else []
        emit("compute_enriched", 65,
             f"增量计算 enriched (新日期 + {len(symbols_to_recompute)} 只个股重算)…"
             if symbols_to_recompute else "增量计算 enriched (新日期)…")
        logger.info("compute_enriched: forward incremental, %d symbols to recompute",
                    len(symbols_to_recompute))
        written_enriched = run_pipeline(
            data_dir=repo.store.data_dir,
            new_dates_only=True,
            symbols=symbols_to_recompute or None,
            on_batch_done=_enriched_batch_progress,
        )
        new_enriched_days = len(list(enriched_dir.glob("date=*")))
        emit("compute_enriched", 88, f"enriched 完成,覆盖 {new_enriched_days} 天")
        logger.info("compute_enriched: forward incremental done, %d days", new_enriched_days)
    elif affected_symbols:
        # 无新日期,仅除权因子变更 → 只重算受影响个股的全部日期
        emit("compute_enriched", 65, f"增量计算 enriched ({len(affected_symbols)} 只个股)…")
        logger.info("compute_enriched: adj_factor incremental, %d symbols", len(affected_symbols))
        written_enriched = run_pipeline(data_dir=repo.store.data_dir, symbols=affected_symbols, on_batch_done=_enriched_batch_progress)
        emit("compute_enriched", 88, f"enriched 完成,{len(affected_symbols)} 只个股")
    else:
        written_enriched = 0
        emit.task("compute_enriched", "计算技术指标", "skipped", message="日线与除权因子均无变化")
        logger.info("compute_enriched: skip (no new daily, no adj_factor changes)")
    _refresh_single_view(repo, "kline_enriched")
    _invalidate("enriched")

    # Step 2.1: 数据充足性可见化 (#303) — 空库首跑/仅当日实时覆写 1 天的库,
    # 均线/动量/量比等指标暖机不足, 管道各 stage 都"成功"但选股会静默全 0。
    enriched_total_days = warn_if_enriched_too_thin(repo.store.data_dir)

    # Step 2.3: 指数 / ETF 同步 — 物理分开存储；ETF 可复权，指数不复权。
    written_index_daily = 0
    written_etf_daily = 0
    index_count = 0
    etf_count = 0
    etf_adj_symbols = 0
    pull_index = postmarket or with_analysis or _prefs.get_pipeline_pull_index()
    pull_etf = not evening_only and _prefs.get_pipeline_pull_etf()

    if index_sync.daily_source_available(capset) and (pull_index or pull_etf):
        _types = []
        if pull_index:
            _types.append("指数")
        if pull_etf:
            _types.append("ETF")
        emit("sync_index", 88, f"同步{'+'.join(_types)}日K…")
        # 指数与可选 ETF 使用独立异常域: 指数完成后立即刷新视图,
        # 可选 ETF 失败计入 stage_errors 但不阻断核心盘后环境/主线/晚报。
        index_failed = False
        etf_errors: list[str] = []
        if pull_index:
            try:
                emit("sync_index", 88, "同步指数维表…")
                index_count = index_sync.sync_index_instruments(repo, pull_index=True, pull_etf=False)
                emit("sync_index", 88, f"指数维表完成,{index_count} 只")

                def _index_chunk(cur: int, tot: int) -> None:
                    emit("sync_index", 88, f"指数日K批次 {cur}/{tot}",
                         stage_pct=int(100 * cur / tot) if tot else 100, skip_log=cur < tot)

                index_end = _dt.combine(today, _dt.min.time(), tzinfo=boundary_tz)
                if prefetch.has("prefetch_index"):
                    written_index_daily = index_sync.commit_prepared_index_daily(
                        prefetch.result("prefetch_index"), repo,
                        coverage=index_coverage, on_chunk_done=_index_chunk,
                    )
                else:
                    written_index_daily = index_sync.sync_and_persist_index_daily(
                        repo, capset, symbols_override=list(CORE_INDEX_SYMBOLS), coverage=index_coverage,
                        start_date=_dt.combine(index_start, _dt.min.time(), tzinfo=boundary_tz),
                        end_date=index_end, on_chunk_done=_index_chunk,
                    )
                written_index_daily += index_sync.sync_abnormal_benchmarks(
                    repo, capset, end_date=index_end, override_start=override_start_date,
                    issues=integrity_issues, on_chunk_done=_index_chunk,
                )
                if not (postmarket or with_analysis):
                    instruments = repo.get_index_instruments()
                    if "asset_type" in instruments.columns:
                        instruments = instruments.filter(pl.col("asset_type") != "etf")
                    others = sorted(set(instruments["symbol"]) - set(PIPELINE_INDEX_SYMBOLS)) if instruments.height else []
                    if others:
                        other_stale = data_integrity.earliest_issue_day(
                            integrity_issues, ("kline_index_daily",), symbols=others,
                        )
                        written_index_daily += index_sync.sync_and_persist_index_daily(
                            repo, capset, symbols_override=others,
                            start_date=_dt.combine(min(index_start, other_stale or index_start),
                                                   _dt.min.time(), tzinfo=boundary_tz),
                            end_date=index_end, on_chunk_done=_index_chunk,
                        )
                repo.refresh_index_views()
                emit("sync_index", 88, f"指数日K完成,{written_index_daily} 行")
                _invalidate("index_instruments")
                _invalidate("index_daily")
                _invalidate("index_enriched")
            except Exception as e:  # noqa: BLE001
                index_failed = True
                logger.warning("sync_index failed: %s", e)
                emit("sync_index", 89, f"指数同步失败:{e}")
                msg = f"index sync: {e}"
                core_stage_errors.append(msg)
                stage_errors.append(msg)
                emit.finish("failed", str(e))

        if pull_etf:
            try:
                emit("sync_index", 88, "同步 ETF 维表…")
                etf_count = index_sync.sync_etf_instruments(repo)
                emit("sync_index", 88, f"ETF 维表完成,{etf_count} 只")
                etf_symbols: list[str] = []
                etf_inst = repo.get_etf_instruments()
                if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
                    etf_symbols = sorted(set(etf_inst["symbol"].to_list()))
                if etf_symbols and capset.has(Cap.ADJ_FACTOR):
                    try:
                        emit("sync_index", 88, "同步 ETF 除权因子…")
                        from datetime import timedelta
                        adj_end = cn_now()
                        adj_path = repo.store.data_dir / "adj_factor_etf" / "all.parquet"
                        # 首次无文件时与 ETF 日K 默认一年窗口对齐, 不要只拉 30 天。
                        history_start = adj_end - timedelta(days=365)
                        adj_start = index_sync.etf_adj_factor_window_start(adj_path, history_start)
                        _, affected_etfs = index_sync.sync_etf_adj_factor(
                            etf_symbols,
                            repo,
                            capset,
                            start_time=adj_start,
                            end_time=adj_end,
                        )
                        etf_adj_symbols = len(affected_etfs)
                        emit("sync_index", 88, f"ETF 除权因子完成,{etf_adj_symbols} 只")
                    except Exception as e:  # noqa: BLE001
                        logger.warning("ETF adj_factor skipped: %s", e)
                        err_msg = f"ETF adj_factor: {e}"
                        etf_errors.append(err_msg)
                        stage_errors.append(err_msg)
                etf_dir = repo.store.data_dir / "kline_etf_enriched"
                etf_dates = sorted(
                    d.name[5:] for d in etf_dir.glob("date=*")
                    if d.is_dir() and d.name.startswith("date=")
                ) if etf_dir.exists() else []
                etf_start = _date.fromisoformat(etf_dates[-1]) if etf_dates else today - _td(days=365)
                # 同指数: 完整性修复时把 ETF 起点提前到最早坏日
                if etf_stale_day is not None and etf_start > etf_stale_day:
                    etf_start = etf_stale_day

                def _etf_chunk(cur: int, tot: int) -> None:
                    emit("sync_index", 88, f"ETF 日K批次 {cur}/{tot}",
                         stage_pct=int(100 * cur / tot) if tot else 100, skip_log=cur < tot)

                written_etf_daily = index_sync.sync_and_persist_etf_daily(
                    repo,
                    capset,
                    start_date=_dt.combine(etf_start, _dt.min.time(), tzinfo=boundary_tz),
                    end_date=_dt.combine(today, _dt.min.time(), tzinfo=boundary_tz),
                    on_chunk_done=_etf_chunk,
                )
                repo.refresh_index_views()
                emit("sync_index", 88, f"ETF 日K完成,{written_etf_daily} 行")
                _invalidate("etf_instruments")
                _invalidate("etf_daily")
            except Exception as e:  # noqa: BLE001
                logger.warning("sync_etf failed (optional): %s", e)
                err_msg = f"etf sync: {e}"
                etf_errors.append(err_msg)
                stage_errors.append(err_msg)

        if not index_failed:
            emit(
                "sync_index",
                89,
                f"同步完成,指数 {index_count} 只/{written_index_daily} 行, ETF {etf_count} 只/{written_etf_daily} 行"
                + (f", ETF复权 {etf_adj_symbols} 只" if etf_adj_symbols else ""),
            )
            if etf_errors:
                emit.finish("failed", "; ".join(etf_errors))
    else:
        skipped.append("sync_index")
        emit.task("sync_index", "同步指数与ETF", "skipped", message="未启用或能力不可用")

    if coverage is not None:
        emit("verify_postmarket", 89, "核验当日正式行情与指标覆盖…")
        if core_stage_errors:
            raise PipelineStageError(core_stage_errors)
        readiness["indices"] = index_coverage.require(list(CORE_INDEX_SYMBOLS))
        if not set(CORE_INDEX_SYMBOLS).issubset(index_coverage.active):
            raise DailyCoverageError("核心指数当日有效行情未齐，不能按股票停牌豁免")
        readiness["index_enriched"] = postmarket_service.require_enriched(
            repo.store.data_dir, DailyCoverage(today, active=set(CORE_INDEX_SYMBOLS)), asset_type="index",
        )
        readiness["enriched"] = postmarket_service.require_enriched(repo.store.data_dir, coverage)
        if cn_today() != today:
            raise DailyCoverageError("盘后任务已跨交易日期，请重新同步后生成环境")
        # 环境计算优先使用内存范围；必须先刷新，避免聚合上一轮行情。
        repo.refresh_cache()
        emit("sync_classifications", 89, "同步概念与行业分类…")
        from app.services import ext_presets
        classifications: dict[str, int] = {}
        classification_observations: list[dict] = []
        industry_available = False
        for kind in ("concept", "industry"):
            try:
                prepared = prefetch.result("prefetch_" + kind)
                classifications[prepared.config.id] = ext_presets.commit_prepared_preset(prepared, repo.store.data_dir)
                observation = getattr(prepared, "observation", None)
                if observation:
                    classification_observations.append({**observation, "kind": kind})
                if kind == "industry":
                    industry_available = True
                emit("sync_classifications", 89, f"{prepared.config.label}同步完成，{classifications[prepared.config.id]} 行")
            except Exception as exc:
                if kind == "concept":
                    raise
                logger.warning("当日行业分类缺失: %s", exc)
                emit.finish("failed", str(exc))
                if not evening_only:
                    stage_errors.append(f"industry classification: {exc}")
        # 概念映射有进程缓存，刷新后供本轮主线和复盘读取。
        from app.services.rps_rotation import invalidate_cache as invalidate_rotation_cache
        invalidate_rotation_cache()

    if with_analysis and not postmarket:
        # 手动更新也必须先让环境／主线读到本轮行情；分钟与自动当日验收保持独立。
        if core_stage_errors:
            raise PipelineStageError(core_stage_errors)
        repo.refresh_cache()
        from app.services import ext_presets
        from app.services.rps_rotation import invalidate_cache as invalidate_rotation_cache

        classifications = {}
        asyncio.run(ext_presets.sync_classifications(
            repo.store.data_dir, classifications,
            lambda _stage, pct, msg: emit("sync_classifications", 89, msg, stage_pct=pct),
        ))
        invalidate_rotation_cache()

    # Step 2.6: 市场环境(regime) 增量计算 — enriched 已就绪后聚合环境指标。
    # 双检测(缺口+stale)，自动补算遗漏/被覆写的日。
    # 用户更新与自动盘后固定计算；内部旧调用保留原偏好行为。
    regime_days = 0
    from app.services import preferences as _prefs_regime
    regime_enabled = postmarket or with_analysis or _prefs_regime.get_pipeline_regime_enabled()
    new_regime = pl.DataFrame()
    if not regime_enabled:
        skipped.append("regime")
        emit.task("compute_regime", "计算市场环境", "skipped", message="手动同步未启用环境计算")
        logger.info("compute_regime skipped: user disabled (pipeline_regime_enabled=False)")
    else:
        try:
            emit("compute_regime", 90, "计算市场环境…")
            from app.api.regime import invalidate_regime_cache
            from app.services import regime_builder
            new_regime = regime_builder.compute_regime_incremental(
                repo, repo.store.data_dir,
                **({"refresh_today": True} if postmarket or with_analysis else {}),
            )
            if postmarket and (new_regime.is_empty() or not new_regime["date"].eq(today).any()):
                raise DailyCoverageError("本轮未生成当日市场环境，不能沿用旧结果")
            regime_days = new_regime.height if not new_regime.is_empty() else 0
            if regime_days:
                invalidate_regime_cache()
                logger.info("compute_regime: %d days", regime_days)
            emit("compute_regime", 92, f"市场环境 {regime_days} 天")
            # 阶段切换推送监控通知 (软失败, 不影响管道): 末两日阶段不同 = 今日发生切换。
            # 切入退潮/冰点为风险信号, 用 warn 级别; 其余 info。
            if regime_days and not evening_only:
                try:
                    _push_phase_change_alert(repo.store.data_dir)
                except Exception as e:  # noqa: BLE001 -- 独立阶段隔离，保留warning及原任务错误汇总
                    logger.warning("phase change alert failed (soft): %s", e, exc_info=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("compute_regime failed (soft): %s", e)
            stage_errors.append(f"compute_regime: {e}")
            skipped.append("regime")
            emit.finish("failed", str(e))

    if with_analysis and "regime" in skipped:
        raise PipelineStageError(stage_errors)

    if postmarket:
        from app.services import regime_builder

        environment = regime_builder.load_regime_history(repo.store.data_dir)
        if "regime" in skipped or environment.is_empty() or "phase" not in environment.columns:
            raise DailyCoverageError("当日市场环境计算未完成")
        current = environment.filter(pl.col("date") == today)
        if current.is_empty() or current.select(pl.any_horizontal(
            pl.col(column).is_null() for column in ("state", "phase")
        ).any()).item():
            raise DailyCoverageError("当日市场环境或情绪周期未生成")
        # 已完成计算但合法缺少分母（如当日零触板）可返回 unavailable/null。
        # 这不替代上游股票、指数、因子和 enriched 的完整性验收。
        invalid_score = current.filter(pl.col("score").is_null())
        if not invalid_score.is_empty() and (
            "method_version" not in invalid_score.columns
            or invalid_score.filter(
                (pl.col("state") != "unavailable")
                | (pl.col("method_version") != regime_builder.VERSION).fill_null(True)
            ).height
        ):
            raise DailyCoverageError("当日环境缺少有效计算状态")

    # Step 2.7: 市场主线(概念/行业涨停梯队聚合) 增量计算 — regime 同开关。
    # 只窄扫连板 >=1 的行, 增量通常 1 天, 开销可忽略。软失败: 不阻断主管道。
    mainline_rows = 0
    if not regime_enabled:
        skipped.append("mainline")
        emit.task("compute_mainline", "计算市场主线", "skipped", message="手动同步未启用环境计算")
    else:
        from app.services import market_mainline

        emit("compute_mainline", 93, "计算市场主线…")
        mainline_errors = []
        for kind in ("concept", "industry"):
            if postmarket and kind == "industry" and not industry_available:
                continue
            try:
                rows = market_mainline.compute_mainline_incremental(
                    repo, repo.store.data_dir, kind=kind,
                    **({"refresh_today": True} if postmarket else {}),
                    **({"refresh_from": (override_start_date or new_regime["date"].min())}
                       if with_analysis and (override_start_date is not None or not new_regime.is_empty()) else {}),
                )
                mainline_rows += rows.height if not rows.is_empty() else 0
            except Exception as exc:  # noqa: BLE001 -- 概念、行业独立记录，失败保留到所属任务。
                logger.warning("compute_mainline %s failed: %s", kind, exc)
                mainline_errors.append(str(exc))
                if kind == "concept" or not evening_only:
                    stage_errors.append(f"compute_mainline ({kind}): {exc}")
                if kind == "concept" or not postmarket:
                    skipped.append("mainline")
                    break
        emit("compute_mainline", 94, f"市场主线 {mainline_rows} 行")
        if mainline_errors:
            emit.finish("failed", "; ".join(mainline_errors))

    if postmarket and "mainline" not in skipped:
        # 可选增强（软降级，不阻断晚报就绪）：1) 触板股 1m 微观特征落盘；2) 当日候选缺失财报小批量按需预热
        try:
            from app.services.limit_up_micro import collect_daily_limit_up_micro
            emit("limit_up_micro", 94, "提取当日触板股微观特征…", skip_log=True)
            collect_daily_limit_up_micro(repo, capset, today, cancel_check=lambda: emit("limit_up_micro", 94, "检查取消", skip_log=True))
        except Exception as exc:  # noqa: BLE001 - 涨停微观可选步骤失败只记日志，不阻断晚报
            logger.warning("涨停微观特征提取跳过(%s): %s", today, exc)

        try:
            from app.services.evening_report_risk_screen import prewarm_missing_financials
            from app.services.limit_up_micro import identify_touched_limit_up

            touched_df = identify_touched_limit_up(repo, today)
            cand_syms = sorted(set(touched_df["symbol"].to_list())) if not touched_df.is_empty() else []
            if cand_syms:
                prewarm_missing_financials(repo, capset, cand_syms, max_batch=50)
        except Exception as exc:  # noqa: BLE001 - 财报预热失败只记日志，晚报标财务待核验
            logger.warning("晚报候选财报预热跳过(%s): %s", today, exc)

        # Readiness belongs to steps 1–8, not to optional minute/book/list stages.
        # Evening calculation runs later as its own job after this writer exits.
        from app.services.evening_report_inputs import save_ready

        emit("evening_report_ready", 94, "记录每日晚报输入就绪证据…")
        try:
            save_ready(repo.store.data_dir, today, coverage, classification_observations,
                       current.to_dicts()[0], before_commit=lambda: emit(
                           "evening_report_ready", 94, "提交每日晚报正式验收…", skip_log=True))
        except Exception as exc:  # noqa: BLE001 -- 晚报证据失败不阻断后续原有结算／采集
            logger.warning("每日晚报输入待就绪: %s", exc)
            stage_errors.append(f"evening_report_ready: {exc}")
            emit.finish("failed", str(exc))
            EveningReportStore(repo.store.data_dir).save_readiness(today.isoformat(), {
                "date": today.isoformat(), "complete": False, "reason": str(exc),
            })

    if evening_only:
        if stage_errors:
            raise PipelineStageError(stage_errors)
        emit.finish()
        return {"postmarket_date": today.isoformat(), "readiness": readiness}

    # Step 2.8: 模拟盘结算: 顺延单按当日开盘/收盘撮合 → 除权调整 → 定版净值。
    # 幂等: 重跑同日不会重复成交/二次除权 (订单状态与 corp_action 台账守卫)。
    # 必须在日K/除权同步之后, 才能读到当日 raw OHLC 与因子。核心账务不受
    # 「市场环境」等可选开关控制, 恒运行 (开销可忽略); 软失败不阻断主管道。
    paper_summary: dict = {}
    try:
        emit("paper_settle", 94, "模拟盘结算…")
        from app.services.user_runtime import settle_user_accounts
        paper_summary = settle_user_accounts(repo.store.data_dir, today.isoformat())
        emit("paper_settle", 94, "模拟盘结算完成")
    except Exception as e:  # noqa: BLE001 -- 独立阶段隔离，保留warning及原任务错误汇总
        logger.warning("paper_settle failed (soft): %s", e, exc_info=True)
        stage_errors.append(f"paper_settle: {e}")
        emit.finish("failed", str(e))

    # Step 2.9: 分钟 K 同步(可选) — 未启用或无 capability 时静默跳过(不 emit)
    from app.services import preferences
    minute_on = preferences.get_minute_sync_enabled() and not with_analysis
    minute_days = preferences.get_minute_sync_days()
    written_minute = 0
    if minute_on and capset.has(Cap.KLINE_MINUTE_BATCH):
        emit("sync_minute", 94, f"获取分钟K：首次回溯 {minute_days} 个自然日，已有数据回补最新数据日并更新至今…")
        logger.info("sync_minute: initial lookback %d calendar days, replay latest stored day before updating", minute_days)
        minute_symbols = _resolve_minute_symbols(capset, repo)
        def _minute_chunk_progress(cur: int, tot: int, seg_label: str = "") -> None:
            emit("sync_minute", 94 + int(cur / tot),
                 f"分钟K 批次 {cur}/{tot}" + (f" [{seg_label}]" if seg_label else ""),
                 stage_pct=int(100 * cur / tot), skip_log=True)
        written_minute = kline_sync.sync_and_persist_minute(
            minute_symbols, repo, capset, days=minute_days,
            on_chunk_done=_minute_chunk_progress,
        )
        minute_dir = repo.store.data_dir / "kline_minute"
        minute_cover_days = len(list(minute_dir.glob("date=*"))) if minute_dir.exists() else 0
        emit("sync_minute", 95, f"分钟K完成，本地累计覆盖 {minute_cover_days} 个日期")
        logger.info("sync_minute: done, %d local date partitions", minute_cover_days)
        _invalidate("minute")
    else:
        skipped.append("sync_minute")
        emit.task("sync_minute", "同步分钟K", "skipped",
                  message="分钟历史按需独立更新" if with_analysis else
                  "分钟同步未启用" if not minute_on else "普通分钟能力不可用")
        if minute_on:
            logger.info("sync_minute skipped: no KLINE_MINUTE_BATCH capability")
        else:
            logger.info("sync_minute skipped: user disabled")

    # Step 3: 刷新视图
    emit("refresh_views", 95, "刷新 DuckDB 视图…")
    _refresh_views(repo)
    emit.finish()

    _invalidate(None)  # 兜底:全清

    result = {
        "universe_size": len(universe),
        "daily_days": new_daily_days,
        "adj_factor_symbols": len(affected_symbols),
        "enriched_days": written_enriched,
        "index_count": index_count,
        "index_daily_rows": written_index_daily,
        "etf_count": etf_count,
        "etf_daily_rows": written_etf_daily,
        "etf_adj_factor_symbols": etf_adj_symbols,
        "minute_rows": written_minute,
        "regime_days": regime_days,
        "mainline_rows": mainline_rows,
        "paper_settle": paper_summary,
        "lagging_symbols": len(lagging_symbols),
        "enriched_total_days": enriched_total_days,
        "integrity_repair_from": repair_start.isoformat() if repair_start else None,
        "integrity_issues": len(integrity_issues),
        "skipped_stages": skipped,
        "stage_errors": stage_errors,
        **({"postmarket_date": today.isoformat(), "readiness": readiness} if postmarket else {}),
    }

    # 阶段失败时保留已写入数据，由任务边界刷新读取方并如实记录失败。
    if stage_errors:
        raise PipelineStageError(stage_errors)

    if with_analysis:
        from app.services.sentiment_observations import analysis_readiness

        analysis = analysis_readiness(repo.store.data_dir)
        if analysis is None:
            raise DailyCoverageError("市场环境尚未生成有效结果，请检查行情和指标数据")
        result["analysis"] = analysis

    # 发布市场数据不依赖可选的 AI 文本生成，也不增加缺口补齐门禁。
    from app.services.review_publication import publish_review_if_ready
    state = _get_app_state()
    # 自动管道在验收后已刷新股票缓存；后续只写环境、分钟和榜单。
    # 最终快照和通知统一由任务边界刷新，避免这里再全量加载一次股票指标。
    if not postmarket and not with_analysis:
        repo.refresh_cache()
    if postmarket:
        depth = getattr(state, "depth_service", None)
        if depth is not None:
            emit("depth_finalize", 98, "更新盘后盘口快照…")
            depth.finalize()
    emit("sync_boards", 99, "更新竞价与龙虎榜…")
    result["board_status"] = (_sync_recap_boards(repo, prefetch=prefetch, target_date=today)
                              if postmarket else _sync_recap_boards(repo))
    emit("publish_review", 99, "发布市场复盘快照…")
    publish_review_if_ready(repo, getattr(state, "quote_service", None), getattr(state, "depth_service", None))
    emit("done", 100, "完成")
    return result


def run_adj_factor_sync(
    repo: KlineRepository,
    capset: CapabilitySet,
    on_progress: ProgressCb | None = None,
) -> dict:
    """独立同步除权因子(数据页单独按钮)。

    与盘后管道 Step 1.5 的差异: 管道只拉日K范围或 15 天兜底窗口;
    这里 start_time=None 拉**全历史** —— 用于切换数据源后的因子修复、
    以及事件明细列扩表后的存量回填 (明细回填不改变 ex_factor,
    sync_adj_factor 的变化判定不会因此触发 enriched 重算)。

    下游联动与管道同语义: adj_factor 视图刷新 → 受影响个股 enriched
    局部重算(全部日期) → kline_enriched 视图刷新 → 两表缓存失效。
    enriched 尚未构建时跳过重算 (全量计算是盘后管道的职责)。
    """
    from datetime import datetime

    emit = on_progress or _noop
    adj_provider = _prefs.get_adj_factor_provider()
    if not (capset.has(Cap.ADJ_FACTOR) or adj_provider != "tickflow"):
        return {
            "adj_factor_symbols": 0,
            "adj_written": 0,
            "enriched_days": 0,
            "skipped_stages": ["sync_adj"],
            "reason": "无可用除权因子数据源",
        }

    emit("resolve_universe", 5, "解析标的池…")
    universe = _resolve_universe(capset, repo)
    emit("resolve_universe", 10, f"标的池规模:{len(universe)} 只")

    def _adj_chunk_progress(cur: int, tot: int) -> None:
        emit("sync_adj", 10 + int(55 * cur / tot),
             f"除权因子批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)

    # 按需窗口: 钳到本地日K起点。前复权里早于任一根已存K线的事件在
    # cum/total 两侧同时出现、恰好抵消, 对所有已存价格零影响 (见
    # indicators.pipeline._apply_adj_factor) — 拉它们只会为远古事件
    # 逐只回补历史K线, 全市场一次曾多花 ~15 分钟。
    store_min = repo.earliest_daily_date()
    start = datetime(store_min.year, store_min.month, store_min.day) if store_min else None
    window_label = f"自 {store_min.isoformat()}" if store_min else "全历史"
    logger.info(
        "standalone adj sync: %d symbols, event window %s",
        len(universe), window_label,
    )
    emit("sync_adj", 10, f"获取除权因子 [{window_label}, {len(universe)} 只]…")
    written_adj, affected = kline_sync.sync_adj_factor(
        universe, repo, capset,
        start_time=start, end_time=datetime.now(),
        on_chunk_done=_adj_chunk_progress,
    )
    affected = sorted(set(affected))
    _refresh_single_view(repo, "adj_factor")
    emit("sync_adj", 65,
         f"除权因子完成,新增 {written_adj} 行,因子变更 {len(affected)} 只")
    _invalidate("adj_factor")

    # enriched 局部重算: 与管道「无新日期 + 有新除权因子」分支同语义 (只重算受影响个股)
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    enriched_exists = enriched_dir.exists() and any(enriched_dir.glob("date=*"))
    written_enriched = 0
    if affected and enriched_exists:
        def _enriched_batch_progress(cur: int, tot: int) -> None:
            emit("compute_enriched", 65 + int(30 * cur / tot),
                 f"计算指标 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)

        emit("compute_enriched", 65, f"增量计算 enriched ({len(affected)} 只个股)…")
        logger.info("compute_enriched: adj_factor incremental (standalone), %d symbols", len(affected))
        written_enriched = run_pipeline(symbols=affected, on_batch_done=_enriched_batch_progress)
        _refresh_single_view(repo, "kline_enriched")
        emit("compute_enriched", 95, f"enriched 完成,{len(affected)} 只个股")
        _invalidate("enriched")
    elif affected:
        logger.info("standalone adj sync: enriched 未构建, 跳过局部重算 (交由盘后管道全量计算)")

    emit("done", 100, "完成")
    return {
        "universe_size": len(universe),
        "adj_written": written_adj,
        "adj_factor_symbols": len(affected),
        "enriched_days": written_enriched,
        "skipped_stages": [],
    }


def warn_if_enriched_too_thin(data_dir: Path) -> int:
    """enriched 总覆盖天数; 低于常见指标暖机窗口时 WARN 引导全量回填 (#303)。

    返回天数供管道 result 上报。目录列举 O(天数), 不在热路径。
    """
    from app.services.screener import MIN_INDICATOR_WARMUP_DAYS, enriched_history_days

    days = enriched_history_days(data_dir)
    if days < MIN_INDICATOR_WARMUP_DAYS:
        logger.warning(
            "enriched 仅覆盖 %d 个交易日 (<%d): 指标暖机不足, 选股可能全部 0 命中且无提示 — "
            "建议全量回填 (同步标的维表 → 日K批量同步(带后缀符号) → 重算 enriched)",
            days, MIN_INDICATOR_WARMUP_DAYS,
        )
    return days


def _refresh_views(repo: KlineRepository) -> None:
    """刷新所有 DuckDB 视图 —— 委托给 repository 的唯一权威实现 rebuild_views()。"""
    repo.rebuild_views()


def _refresh_single_view(repo: KlineRepository, name: str) -> None:
    """刷新单个 DuckDB 视图。"""
    d = repo.store.data_dir.as_posix()
    paths = {
        "kline_daily": f"{d}/kline_daily/**/*.parquet",
        "kline_enriched": f"{d}/kline_daily_enriched/**/*.parquet",
        "kline_index_daily": f"{d}/kline_index_daily/**/*.parquet",
        "kline_index_enriched": f"{d}/kline_index_enriched/**/*.parquet",
        "kline_etf_daily": f"{d}/kline_etf_daily/**/*.parquet",
        "kline_etf_enriched": f"{d}/kline_etf_enriched/**/*.parquet",
        "kline_etf_minute": f"{d}/kline_etf_minute/**/*.parquet",
        "kline_index_minute": f"{d}/kline_index_minute/**/*.parquet",
        "kline_minute": f"{d}/kline_minute/**/*.parquet",
        "adj_factor": f"{d}/adj_factor/**/*.parquet",
        "adj_factor_etf": f"{d}/adj_factor_etf/**/*.parquet",
        "instruments": f"{d}/instruments/**/*.parquet",
        "instruments_index": f"{d}/instruments_index/**/*.parquet",
        "instruments_etf": f"{d}/instruments_etf/**/*.parquet",
    }
    path = paths.get(name)
    if not path:
        return
    try:
        repo.db.execute(
            f"CREATE OR REPLACE VIEW {name} AS "
            f"SELECT * FROM read_parquet('{path}', union_by_name=true)"
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("refresh view %s failed: %s", name, e)


def _resolve_minute_symbols(capset: CapabilitySet, repo=None) -> list[str]:
    """分钟 K 同步标的 — 与日K共用同一标的池。"""
    return _resolve_universe(capset, repo)


def _refresh_instruments_view(repo: KlineRepository) -> None:
    """单独刷新 instruments 视图。"""
    d = repo.store.data_dir.as_posix()
    try:
        repo.db.execute(
            f"CREATE OR REPLACE VIEW instruments AS "
            f"SELECT * FROM read_parquet('{d}/instruments/**/*.parquet', union_by_name=true)"
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("refresh instruments view failed: %s", e)


def _push_phase_change_alert(data_dir) -> None:
    """情绪周期阶段切换 → 推送监控通知(SSE toast + 监控中心)。

    阶段切换(如 退潮→冰点)是重要的市场信号, 原先只有打开市场环境页才能看到。
    复用 quote_service.push_alerts 广播通道; 未发生切换静默返回。
    """
    from app.services.market_phase import PHASE_LABELS
    from app.services.regime_builder import latest_phase_transition

    tr = latest_phase_transition(data_dir)
    if not tr:
        return
    prev, cur, d = tr
    msg = f"情绪周期阶段切换: {PHASE_LABELS.get(prev, prev)} → {PHASE_LABELS.get(cur, cur)} ({d})"
    severity = "warn" if cur in ("ebb", "ice") else "info"
    app_state = _get_app_state()
    qs = getattr(app_state, "quote_service", None) if app_state else None
    if qs:
        qs.push_alerts([{
            "source": "market",
            "type": "phase_change",
            "message": msg,
            "severity": severity,
        }])
    logger.info("phase change alert: %s (severity=%s)", msg, severity)


def _run_tracked(fn, job_label: str) -> bool:
    """调度触发时包装 JobStore 跟踪，确保同步历史有记录。

    单飞与重任务执行槽委托给 `services.job_runner.run_tracked_sync`。
    返回 True 仅表示任务已成功并且执行槽已释放。
    """
    from app.services.job_runner import run_tracked_sync
    from app.services.trading_day import is_trading_day

    if is_trading_day() is not True:
        logger.info("scheduled %s skipped: local calendar not trading/ready", job_label)
        return False
    return run_tracked_sync(fn, job_label)


# ================================================================
# 定时复盘 (AI 大盘复盘报告)
# ================================================================

REVIEW_JOB_ID = "scheduled_review"


async def _run_scheduled_review(repo) -> None:
    """Run the saved admin-owned schedule under its immutable account identity."""
    from app.services.auth import get_store
    from app.services.user_context import UserContext, user_scope
    schedule = _prefs.get_review_schedule()
    if not schedule["enabled"]:
        return
    store = get_store(repo.store.data_dir)
    owner_id = schedule.get("owner_id")
    if not owner_id:
        owner_id = store.first_admin_id()
        if not owner_id:
            return
        # Legacy schedules belong only to the persisted initial administrator.
        _prefs.save({"review_schedule": {**schedule, "owner_id": owner_id}})
    owner = store.get_user(owner_id)
    if not owner or not owner["is_active"] or owner["role"] != "admin":
        return
    with user_scope(UserContext(owner["id"], owner["role"], repo.store.data_dir)):
        await _run_scheduled_review_for_owner(repo)


async def _run_scheduled_review_for_owner(repo) -> None:
    """定时复盘 job: 流式生成复盘 → 实时推 SSE(开着页面可见) → 落盘归档 → 推飞书。

    与手动「生成复盘」体验一致: 流式事件经 quote_service.push_review_event →
    /api/intraday/stream 的 review_progress 事件 → 前端 reviewStore, 用户开着复盘页
    即可看到报告边生成边显示, 切走再回来也能看到生成中/已生成。
    LLM 偶发断流(peer closed connection)时自动重试最多 2 次。
    任何异常都吞掉只记日志, 绝不影响调度器主循环。
    """
    from app.services.trading_day import is_trading_day
    if is_trading_day() is not True:
        return

    import json

    try:
        from app import secrets_store as ss
        from app.services import market_recap_reports

        # AI Key 未配置时跳过(避免每日报错刷日志)
        if not ss.get_ai_key():
            logger.info("scheduled review skipped: AI key not configured")
            return

        app_state = _get_app_state()
        quote_service = getattr(app_state, "quote_service", None) if app_state else None
        depth_service = getattr(app_state, "depth_service", None) if app_state else None

        content, meta = await _stream_review_with_retry(repo, quote_service, depth_service)
        if not content:
            logger.warning("scheduled review produced no content (meta=%s)", meta)
            # 通知前端进入 error 态(若有页面在听)
            if quote_service:
                quote_service.push_review_event(json.dumps(
                    {"type": "error", "message": "复盘生成失败,请稍后手动重试"},
                    ensure_ascii=False))
            return

        # Recheck after model latency: a disabled/demoted owner cannot publish.
        from app.services.auth import get_store
        from app.services.user_context import current_user
        owner = get_store(repo.store.data_dir).get_user(current_user().id)
        if not owner or not owner["is_active"] or owner["role"] != "admin":
            return
        # 落盘: 与手动生成完全相同的归档格式
        market_recap_reports.save_report({
            "as_of": meta.get("as_of"),
            "focus": "",
            "content": content,
            "summary": meta.get("summary", ""),
            "emotion_score": meta.get("emotion_score"),
            "emotion_label": meta.get("emotion_label", ""),
            "system_prompt": meta.get("system_prompt"),
        })
        from app.services.shared_runtime import publish_data_update
        publish_data_update(repo.store.data_dir, ["review"], private=True)
        logger.info("scheduled review saved: as_of=%s", meta.get("as_of"))

        # 通知前端: 生成完成且已归档(archived=true 让前端只刷新列表, 不重复归档)
        if quote_service:
            quote_service.push_review_event(json.dumps(
                {"type": "done", "archived": True}, ensure_ascii=False))

        # 推送门控: review_push_mode=manual 时定时复盘只归档不推送,
        # 由用户对当日报告显式确认后才推; auto 时保持既有自动推送行为。
        # 失败静默降级, 不影响已归档的报告。
        if _prefs.get_review_push_mode() == "auto":
            _maybe_push_review(content, meta)
    except Exception as e:
        logger.exception("scheduled review failed: %s", e)
        # 兜底: 异常时通知前端停止「生成中」状态, 避免页面卡在 streaming
        with suppress(Exception):
            app_state = _get_app_state()
            qs = getattr(app_state, "quote_service", None) if app_state else None
            if qs:
                import json as _json
                qs.push_review_event(_json.dumps(
                    {"type": "error", "message": "复盘生成异常,请稍后手动重试"},
                    ensure_ascii=False))


async def _stream_review_with_retry(repo, quote_service, depth_service) -> tuple[str, dict]:
    """流式生成复盘, 每个事件推 SSE + 累积内容。LLM 断流时最多重试 2 次。

    返回 (content, meta)。重试时推一个 retry 事件让前端清空已累积内容重新开始。
    只有收到 done 才返回内容；耗尽重试抛错，残文不归档或推送。
    """
    import asyncio
    import json

    from app.services.market_recap import recap_market_stream

    max_attempts = 3  # 初次 + 2 次重试
    for attempt in range(1, max_attempts + 1):
        content_parts = []  # 每次重试重新累积
        last_meta: dict = {}
        try:
            async for evt_json in recap_market_stream(repo, quote_service, depth_service):
                evt = json.loads(evt_json)
                t = evt.get("type")

                # 推给前端(让开着页面的用户实时看到, 与手动一致)
                if quote_service:
                    quote_service.push_review_event(evt_json)

                if t == "meta":
                    last_meta = evt
                elif t == "delta" and evt.get("content"):
                    content_parts.append(evt["content"])
                elif t == "error":
                    logger.warning("scheduled review stream error (attempt %d/%d): %s",
                                   attempt, max_attempts, evt.get("message"))
                    break  # 触发重试
                elif t == "done":
                    # 正常完成
                    return "".join(content_parts), last_meta
        except Exception as e:  # noqa: BLE001
            # LLM 断流等异常(httpx.RemoteProtocolError)落到这里
            logger.warning("scheduled review stream exception (attempt %d/%d): %s",
                           attempt, max_attempts, e)

        # 失败: 决定是否重试
        if attempt < max_attempts:
            logger.info("scheduled review retrying in 3s (attempt %d → %d)", attempt, attempt + 1)
            # 通知前端: 即将重试, 清空已累积内容重新开始
            if quote_service:
                quote_service.push_review_event(json.dumps(
                    {"type": "retry", "attempt": attempt + 1}, ensure_ascii=False))
            await asyncio.sleep(3)

    raise RuntimeError("复盘生成未正常完成，重试次数已耗尽")


def push_review_channels(
    content: str,
    meta: dict | None = None,
    *,
    title: str = "每日复盘",
    event_type: str = "market_review",
) -> dict:
    """按 review_push_channels 选定的外部渠道推送复盘内容，返回 {pushed, channels}。

    无配置渠道或当前请求身份非有效管理员时返回 {"pushed": False, "channels": []}。
    单渠道推送失败静默降级为 status="failed"，不中断其余渠道。
    """
    from app.services.auth import get_store
    from app.services.user_context import current_user

    context = current_user(required=False)
    if context is not None:
        store = get_store(context.data_dir)
        owner = store.get_user(context.id)
        if not owner or not owner["is_active"] or owner["role"] != "admin":
            return {"pushed": False, "channels": []}
        if context.session_token and not store.session(context.session_token):
            return {"pushed": False, "channels": []}

    from app import secrets_store
    from app.services import email_adapter, preferences, webhook_adapter

    channels = preferences.get_review_push_channels()
    if not channels:
        return {"pushed": False, "channels": []}

    meta = dict(meta or {})
    emotion = f"{meta.get('emotion_label') or ''}".strip()
    as_of = meta.get("as_of") or ""
    subtitle = meta.get("subtitle") or (as_of + (f" · 情绪 {emotion}" if emotion else ""))

    results: list[dict[str, str]] = []
    for ch in channels:
        try:
            if ch == "feishu":
                url = preferences.get_feishu_webhook_url()
                if not url:
                    logger.info("review push(feishu) skipped: webhook not configured")
                    results.append({"channel": ch, "status": "skipped"})
                    continue
                secret = preferences.get_feishu_webhook_secret()
                ok = webhook_adapter.send_feishu_card(
                    url, title, subtitle, content, secret
                )
                status = "sent" if ok else "failed"
                logger.info("review push(feishu) %s", status)
                results.append({"channel": ch, "status": status})
            elif ch == "wecom":
                url = preferences.get_wecom_webhook_url()
                if not url:
                    logger.info("review push(wecom) skipped: webhook not configured")
                    results.append({"channel": ch, "status": "skipped"})
                    continue
                # 企业微信 markdown 标题已含一级标题, subtitle 拼到正文首行
                full_body = f"**{subtitle}**\n\n{content}" if subtitle else content
                ok = webhook_adapter.send_wecom_markdown(url, title, full_body)
                status = "sent" if ok else "failed"
                logger.info("review push(wecom) %s", status)
                results.append({"channel": ch, "status": status})
            elif ch == "custom":
                url = preferences.get_custom_webhook_url()
                if not url:
                    logger.info("review push(custom) skipped: webhook not configured")
                    results.append({"channel": ch, "status": "skipped"})
                    continue
                ok = webhook_adapter.send_custom(
                    url,
                    title,
                    content,
                    event_type,
                    meta,
                    secrets_store.get_custom_webhook_secret(),
                )
                status = "sent" if ok else "failed"
                logger.info("review push(custom) %s", status)
                results.append({"channel": ch, "status": status})
            elif ch == "email":
                config = preferences.get_email_smtp_config()
                if not email_adapter.is_configured(config):
                    logger.info("review push(email) skipped: SMTP not configured")
                    results.append({"channel": ch, "status": "skipped"})
                    continue
                email_body = f"{subtitle}\n\n{content}" if subtitle else content
                ok = email_adapter.send_email(
                    config,
                    secrets_store.get_email_smtp_password(),
                    title,
                    email_body,
                )
                status = "sent" if ok else "failed"
                logger.info("review push(email) %s", status)
                results.append({"channel": ch, "status": status})
        except Exception as e:  # noqa: BLE001
            logger.warning("review push(%s) error: %s", ch, e)
            results.append({"channel": ch, "status": "failed"})

    return {
        "pushed": any(item["status"] == "sent" for item in results),
        "channels": results,
    }


def _maybe_push_review(content: str, meta: dict) -> None:
    """复盘报告归档后, 按 review_push_channels 选定的外部工具逐个推送完整报告。

    定时生成与手动生成共用本函数 (手动归档端点 POST /api/market-recap/reports 也会调用)。
    channels 为空则不推送; 复用监控中心的全局外部渠道配置。
    推送失败静默降级 (Webhook 是辅助通道), 不影响已归档的报告。
    """
    from app.services.user_context import current_user

    if current_user(required=False) is None:
        return
    try:
        push_review_channels(content, meta)
    except Exception as e:  # noqa: BLE001
        logger.warning("review push error: %s", e)


def _register_review_job(scheduler, repo, hour: int, minute: int) -> None:
    """注册/更新定时复盘 job(工作日 mon-fri, Asia/Shanghai)。

    供 start_scheduler(启动时) 和 settings API(改时间时) 共用。
    用 replace_existing=True, 重复注册只更新 trigger。

    注意: _run_scheduled_review 是协程函数, 必须把函数对象本身(配合 args)传给
    add_job, 而非用 lambda 包裹 —— 否则 APScheduler 会把 lambda 当同步函数在线程池
    执行, 仅得到一个未 await 的协程对象, 复盘实际不会运行。
    """
    scheduler.add_job(
        _run_scheduled_review,
        args=[repo],
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=hour, minute=minute,
                            timezone="Asia/Shanghai"),
        id=REVIEW_JOB_ID,
        misfire_grace_time=7200,  # 复盘非关键, 允许 2 小时内补跑
        replace_existing=True,
    )


def _sync_recap_boards(repo, *, prefetch=None, target_date: _date | None = None) -> dict:
    from app.services import auction_benchmark, dragon_tiger, trading_day
    if trading_day.is_trading_day(data_dir=repo.store.data_dir) is not True:
        return {}
    day = target_date or cn_today()
    results = {}
    for name, task_id, label, sync, prepare, commit in (
        ("auction", "prefetch_auction", "正式同步竞价风向标", auction_benchmark.sync_auction_benchmark,
         auction_benchmark.prepare_auction_benchmark, auction_benchmark.commit_auction_benchmark),
        ("dragon_tiger", "prefetch_dragon_tiger", "正式同步龙虎榜", dragon_tiger.sync_dragon_tiger,
         dragon_tiger.prepare_dragon_tiger, dragon_tiger.commit_dragon_tiger),
    ):
        retry_task = None
        try:
            if prefetch is not None and prefetch.has(task_id):
                try:
                    prepared = prefetch.result(task_id)
                except Exception as exc:  # noqa: BLE001 -- 仅对预取异常重取一次，取消信号继续传播
                    # 预取早于供应商发布时点时，正式阶段重新取一次；写盘失败不重取。
                    retry_task = f"sync_{name}"
                    prefetch.check_cancelled()
                    prefetch.progress.task(retry_task, label, "running", message="预取失败，正式阶段重新取数")
                    logger.info("%s 预取失败，正式阶段重新取数: %s", label, exc)
                    prepared = prepare(repo.store.data_dir, day)
                    prefetch.check_cancelled()
                    prefetch.progress.task(retry_task, label, "running", 90, "重新取数完成，准备写入")
                payload = commit(prepared, repo.store.data_dir)
                if retry_task is not None:
                    prefetch.progress.task(retry_task, label, "succeeded", 100, "正式阶段同步完成")
            else:
                payload = sync(repo.store.data_dir)
            results[name] = {key: payload.get(key) for key in ("state", "requested_date", "trade_date")}
        except Exception as exc:
            if retry_task is not None:
                prefetch.progress.task(retry_task, label, "failed", error=str(exc), message="正式阶段同步失败")
            results[name] = {"state": "error", "error": str(exc)}
            logger.exception("复盘榜单后台更新失败")
    return results


def start_scheduler(repo: KlineRepository) -> AsyncIOScheduler:
    """基础维护、交易日 16:00 盘后管道和用户启用的 AI 复盘。"""
    from app.services import preferences
    inst_sched = preferences.get_instruments_schedule()

    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
    from app.services import auction_board, evening_report_intraday, evening_report_jobs

    scheduler.add_job(
        auction_board.run_scheduled, args=[repo, scheduler],
        trigger=CronTrigger(day_of_week="mon-fri", hour=9, minute=25, second=20, timezone="Asia/Shanghai"),
        id=auction_board.JOB_ID, replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=200,
    )

    scheduler.add_job(
        evening_report_intraday.run_scheduled_1430, args=[repo],
        trigger=CronTrigger(day_of_week="mon-fri", hour=14, minute=30, second=5, timezone="Asia/Shanghai"),
        id=evening_report_intraday.JOB_ID_1430, replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=300,
    )

    scheduler.add_job(
        evening_report_jobs.run_retention, args=[repo],
        trigger=CronTrigger(hour="2-5", minute=10, timezone="Asia/Shanghai"),
        id="evening_retention", replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=3600, next_run_time=cn_now(),
    )
    from app.services import etf_reference

    scheduler.add_job(
        etf_reference.run_scheduled, args=[repo],
        trigger=CronTrigger(hour=f"{etf_reference.CHECK_HOUR}-23", minute=0, timezone="Asia/Shanghai"),
        id=etf_reference.JOB_ID, replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=6 * 3600, next_run_time=cn_now(),
    )
    from app.services import etf_flow_sync

    scheduler.add_job(
        etf_flow_sync.run_scheduled, args=[repo],
        trigger=CronTrigger(hour=f"{etf_flow_sync.CHECK_HOUR}-23", minute="0,15,30,45", timezone="Asia/Shanghai"),
        id="etf_flow", replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=15 * 60, next_run_time=cn_now(),
    )
    from app.services import trading_day
    scheduler.add_job(
        trading_day.sync_calendar, args=[repo.store.data_dir],
        trigger=CronTrigger(hour=8, minute=0, timezone="Asia/Shanghai"),
        id="trading_calendar", replace_existing=True, misfire_grace_time=3600,
    )

    # 盘前: 同步 instruments（时间由偏好决定）
    scheduler.add_job(
        run_scheduled_instruments_sync,
        args=[repo],
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=inst_sched["hour"], minute=inst_sched["minute"],
                            timezone="Asia/Shanghai"),
        id="pre_market_instruments",
        misfire_grace_time=1800,
        replace_existing=True,
    )

    from app.services import postmarket
    closing = preferences.get_pipeline_schedule()
    scheduler.add_job(
        postmarket.run_scheduled, args=[repo],
        trigger=CronTrigger(hour=closing["hour"], minute=closing["minute"], timezone="Asia/Shanghai"),
        id=postmarket.JOB_ID, replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=8 * 3600,
    )
    # 上游延迟／执行槽繁忙／进程晚启动：同一交易日内补跑，成功任务由 JobStore 去重。
    scheduler.add_job(
        postmarket.run_scheduled, args=[repo],
        trigger=CronTrigger(hour="16-23", minute="*/15", timezone="Asia/Shanghai"),
        id="post_market_retry", replace_existing=True, coalesce=True, max_instances=1,
        misfire_grace_time=900, next_run_time=cn_now(),
    )

    # 周期性能力重探: 付费 Key 中途过期/续费无需重启即可被发现。
    # 热更新 app.state.capabilities, 手动同步读取当前能力。
    # 档位变化记 WARNING, 让「Key 失效」在日志/前端可见, 不再静默按旧档位打 403 端点。
    def _reprobe_capabilities():
        from app.tickflow.policy import detect_capabilities, tier_label
        app_state = _get_app_state()
        if app_state is None:
            return
        try:
            old = getattr(app_state, "capabilities", None)
            old_n = len(old.all()) if old else -1
            new_capset = detect_capabilities(force=True)
            app_state.capabilities = new_capset
            new_n = len(new_capset.all())
            if old_n != new_n:
                logger.warning(
                    "能力集变化: %d → %d capabilities (档位=%s)。Key 过期/续费或端点波动, "
                    "已热更新 app.state.capabilities。", old_n, new_n, tier_label(),
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("周期能力重探失败(保留现有能力集): %s", e)

    scheduler.add_job(
        _reprobe_capabilities,
        trigger=IntervalTrigger(minutes=60),
        id="reprobe_capabilities",
        misfire_grace_time=600,
        replace_existing=True,
    )

    # 定时复盘 (AI 大盘复盘报告): 工作日到点自动生成并归档。
    # 默认关闭 —— 仅当用户在复盘页开启时才注册 job。
    # 复用 recap_market_once(非流式) + market_recap_reports.save_report(落盘)。
    # quote_service / depth_service 通过 _get_app_state() 延迟取用。
    review_sched = preferences.get_review_schedule()
    if review_sched["enabled"]:
        _register_review_job(scheduler, repo, review_sched["hour"], review_sched["minute"])
        logger.info("scheduled_review enabled @%02d:%02d mon-fri",
                    review_sched["hour"], review_sched["minute"])

    scheduler.start()
    logger.info("scheduler started; instruments@%02d:%02d; postmarket@%02d:%02d Asia/Shanghai",
                inst_sched["hour"], inst_sched["minute"], closing["hour"], closing["minute"])
    return scheduler


# app_state 延迟引用(start_scheduler 在 lifespan 早期调用, app.state 可能还没就绪)
_app_state_ref = None


def set_app_state(app_state) -> None:
    """lifespan 注册 app.state 引用, 供复盘发布与研究访问运行时单例。"""
    global _app_state_ref
    _app_state_ref = app_state


def _get_app_state():
    return _app_state_ref
