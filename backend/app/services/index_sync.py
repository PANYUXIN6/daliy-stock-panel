"""指数 / ETF 数据同步服务。

标的列表优先用免费的 exchanges.get_instruments(type=index/etf) 拉取
(None/Free 档均可用,无需 quote.pool 权限);付费档可额外用
quotes.get_by_universes 作为补充来源。日K按已配置的数据源与资产类型路由，写入仍使用各资产独立仓库。
"""
from __future__ import annotations

import gc
import logging
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl

from app.enriched_generation import EnrichedPublication, enriched_publication_incomplete
from app.indicators.pipeline import ENRICHED_STORAGE_COLS, compute_enriched
from app.market_time import cn_now
from app.services import data_integrity, kline_sync, preferences
from app.services.daily_coverage import DailyCoverage
from app.services.index_const import (
    ABNORMAL_BENCHMARK_NAMES,
    CORE_INDEX_SYMBOLS,
)
from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.client import get_client
from app.tickflow.rate_limits import chunked, min_batch, resolve_limit, sleep_between_batches
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)

# exchanges.get_instruments 查询的交易所(沪深京)
_EXCHANGES = ["SH", "SZ", "BJ"]

# 只预取短窗口的少量核心指数，首次历史回填继续逐批取数、加工和落盘。
INDEX_PREFETCH_MAX_DAYS = 14
INDEX_PREFETCH_MAX_SYMBOLS = len(CORE_INDEX_SYMBOLS)


def daily_source_available(capset: CapabilitySet) -> bool:
    """所选日线源的能力；自定义源不受 TickFlow 档位限制。"""
    name = preferences.get_daily_data_provider()
    if name == "tickflow":
        return capset.has(Cap.KLINE_DAILY_BATCH)
    from app.data_providers import custom
    return custom.provider_has_dataset(name, "daily")


def _asset_daily_frames(symbols, capset, *, asset_type, start_time, end_time, on_chunk_done=None):
    found = False
    for raw in kline_sync.iter_daily_frames(
        symbols, capset, asset_type=asset_type, start_time=start_time,
        end_time=end_time, on_chunk_done=on_chunk_done,
    ):
        if raw.is_empty():
            continue
        if "symbol" not in raw.columns or set(raw["symbol"].drop_nulls().to_list()) - set(symbols):
            raise ValueError("日线数据源返回了请求范围之外的标的")
        found = True
        yield raw
    if not found:
        label = "指数" if asset_type == "index" else "ETF"
        raise kline_sync.DailySourceUnavailableError(
            f"所选日线数据源未返回{label}日K，请确认该源支持此资产与时间范围")


def _persist_custom_daily(frames, repo, persist_frame, on_chunk_done=None) -> int:
    """有界暂存整条流；取数失败时正式数据保持原样。按原批次保留指标窗口。"""
    with tempfile.TemporaryDirectory(prefix=".asset-daily-", dir=repo.store.data_dir) as temp:
        paths = []
        for index, raw in enumerate(frames):
            path = Path(temp) / f"{index}.parquet"
            raw.write_parquet(path)
            paths.append(path)
        total_rows = 0
        for index, path in enumerate(paths):
            if on_chunk_done:
                on_chunk_done(index, len(paths))
            raw = pl.read_parquet(path)
            total_rows += persist_frame(raw)
        if on_chunk_done:
            on_chunk_done(len(paths), len(paths))
        repo.refresh_index_views()
        return total_rows


@dataclass(frozen=True)
class PreparedIndexDaily:
    frames: tuple[pl.DataFrame, ...]
    coverage: DailyCoverage | None = None


def prepare_index_daily(
    capset: CapabilitySet,
    symbols: list[str],
    start_date: datetime,
    end_date: datetime,
    *,
    on_chunk_done: Callable[[int, int], None] | None = None,
    coverage_day: date | None = None,
) -> PreparedIndexDaily:
    """纯网络取数与规范化，不访问仓库、加工指标或写入文件。"""
    symbols = sorted(set(symbols))
    if end_date < start_date or end_date - start_date > timedelta(days=INDEX_PREFETCH_MAX_DAYS):
        raise ValueError("指数预取仅支持不超过 14 天的有效窗口；历史回填应使用流式同步")
    if len(symbols) > INDEX_PREFETCH_MAX_SYMBOLS:
        raise ValueError(f"指数预取最多包含 {INDEX_PREFETCH_MAX_SYMBOLS} 个指数")
    coverage = DailyCoverage(coverage_day) if coverage_day is not None else None
    if not symbols:
        return PreparedIndexDaily((), coverage)
    if preferences.get_daily_data_provider() != "tickflow":
        frames = tuple(_asset_daily_frames(
            symbols, capset, asset_type="index", start_time=start_date,
            end_time=end_date, on_chunk_done=on_chunk_done,
        ))
        if coverage is not None:
            for raw in frames:
                coverage.observe(raw)
        return PreparedIndexDaily(frames, coverage)
    if not capset.has(Cap.KLINE_DAILY_BATCH):
        return PreparedIndexDaily((), coverage)
    limit = resolve_limit(capset, Cap.KLINE_DAILY_BATCH)
    chunks = chunked(symbols, min_batch(preferences.get_index_daily_batch_size(), limit))
    frames: list[pl.DataFrame] = []
    for index, chunk in enumerate(chunks):
        sleep_between_batches(index, limit.rpm)
        raw = kline_sync.sync_daily_batch(
            chunk, batch_size=None, start_time=start_date, end_time=end_date,
            **({"coverage": coverage} if coverage is not None else {}),
        )
        if not raw.is_empty():
            frames.append(raw)
        if on_chunk_done:
            on_chunk_done(index + 1, len(chunks))
    return PreparedIndexDaily(tuple(frames), coverage)


def _load_local_index_daily_window(
    repo: KlineRepository,
    symbols: list[str],
    target_dates: list[date],
    *,
    warmup_partitions: int = 120,
) -> pl.DataFrame:
    """回读受影响指数的本地历史日K（含预热窗口）供增量 enriched 计算。"""
    if not symbols or not target_dates:
        return pl.DataFrame()
    store = getattr(repo, "store", None)
    if store is None or getattr(store, "data_dir", None) is None:
        return pl.DataFrame()
    daily_dir = store.data_dir / "kline_index_daily"
    if not daily_dir.exists():
        return pl.DataFrame()
    min_target = min(target_dates)
    max_target = max(target_dates)
    dated_files: list[tuple[date, Path]] = []
    for part_dir in daily_dir.iterdir():
        if not part_dir.is_dir() or not part_dir.name.startswith("date="):
            continue
        part_file = part_dir / "part.parquet"
        if not part_file.exists():
            continue
        try:
            part_day = date.fromisoformat(part_dir.name[5:])
        except ValueError:
            continue
        if part_day <= max_target:
            dated_files.append((part_day, part_file))
    if not dated_files:
        return pl.DataFrame()
    dated_files.sort(key=lambda item: item[0])
    before = [f for d, f in dated_files if d < min_target][-warmup_partitions:]
    in_range = [f for d, f in dated_files if min_target <= d <= max_target]
    files = before + in_range
    if not files:
        return pl.DataFrame()
    from app.parquet import scan_daily_parquet
    try:
        return (
            scan_daily_parquet(files)
            .filter(pl.col("symbol").is_in(symbols))
            .collect()
        )
    except (OSError, pl.exceptions.PolarsError) as e:
        logger.warning("读取本地指数历史日K失败，回退当前批次: %s", e, exc_info=True)
        return pl.DataFrame()


def _commit_index_daily_batch(raw: pl.DataFrame, repo: KlineRepository) -> int:
    if raw.is_empty():
        return 0
    repo.append_index_daily(raw)
    from app.services.index_quotes_fallback import invalidate_index_fallback_cache
    from app.services.index_wave_regime import invalidate_index_wave_cache

    invalidate_index_fallback_cache()
    invalidate_index_wave_cache()
    symbols = raw["symbol"].drop_nulls().unique().to_list() if "symbol" in raw.columns else []
    target_dates = (
        raw["date"].cast(pl.Date, strict=False).drop_nulls().unique().to_list()
        if "date" in raw.columns
        else []
    )
    history = _load_local_index_daily_window(repo, symbols, target_dates)
    enriched = compute_enriched(history if not history.is_empty() else raw, factors=None, instruments=None)
    if target_dates and "date" in enriched.columns and not enriched.is_empty():
        enriched = enriched.filter(pl.col("date").cast(pl.Date, strict=False).is_in(target_dates))
    repo.append_index_enriched(enriched)
    return raw.height


def commit_prepared_index_daily(
    prepared: PreparedIndexDaily,
    repo: KlineRepository,
    *,
    coverage: DailyCoverage | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> int:
    """由管道所属线程串行提交预取结果，完整保留本轮覆盖和失败证据。"""
    if coverage is not None and prepared.coverage is not None:
        if coverage.day != prepared.coverage.day:
            raise ValueError("指数预取覆盖证据的日期与提交日期不一致")
        coverage.active.update(prepared.coverage.active)
        coverage.halted.update(prepared.coverage.halted)
        coverage.failed.update(prepared.coverage.failed)
    total = 0
    for index, raw in enumerate(prepared.frames):
        total += _commit_index_daily_batch(raw, repo)
        if on_chunk_done:
            on_chunk_done(index + 1, len(prepared.frames))
    repo.refresh_index_views()
    return total


def _quotes_to_index_instruments(resp) -> pl.DataFrame:
    """将 TickFlow quotes 响应(get_by_universes)规范为指数 instruments。

    付费档(Starter+)的补充来源,免费档用不到。
    """
    if resp is None:
        return pl.DataFrame()

    if isinstance(resp, pl.DataFrame):
        df = resp
    elif hasattr(resp, "columns"):
        df = pl.from_pandas(resp.reset_index() if hasattr(resp, "reset_index") else resp)
    else:
        rows: list[dict] = []
        for q in resp or []:
            item = q if isinstance(q, dict) else {}
            ext = item.get("ext") or {}
            symbol = item.get("symbol")
            if not symbol:
                continue
            rows.append({
                "symbol": str(symbol),
                "name": ext.get("name") or item.get("name") or str(symbol),
            })
        df = pl.DataFrame(rows)

    if df.is_empty() or "symbol" not in df.columns:
        return pl.DataFrame()

    rename = {"ts_code": "symbol"}
    df = df.rename({k: v for k, v in rename.items() if k in df.columns})

    if "name" not in df.columns:
        df = df.with_columns(pl.col("symbol").cast(pl.Utf8).alias("name"))

    result = df.select([
        pl.col("symbol").cast(pl.Utf8),
        pl.col("name").cast(pl.Utf8),
    ]).with_columns([
        pl.col("symbol").str.split(".").list.first().alias("code"),
        pl.lit("index").alias("asset_type"),
    ])
    return result.unique(subset=["symbol"], keep="last").sort("symbol")


def _fetch_instruments_by_type(instrument_type: str, asset_type_label: str) -> pl.DataFrame:
    """用免费的 exchanges.get_instruments 拉取指定类型的标的列表。

    None/Free 档均可使用(标的信息查询免费开放)。
    instrument_type: 'index' / 'etf'
    asset_type_label: 写入 instruments 表的 asset_type 标记('index' / 'etf')
    """
    tf = get_client()
    rows: list[dict] = []
    for ex in _EXCHANGES:
        try:
            items = tf.exchanges.get_instruments(ex, instrument_type=instrument_type)
            for it in items or []:
                item = it if isinstance(it, dict) else {}
                symbol = item.get("symbol")
                if not symbol:
                    continue
                rows.append({
                    "symbol": str(symbol),
                    "name": item.get("name") or str(symbol),
                })
        except Exception as e:  # noqa: BLE001
            logger.warning("get_instruments(%s, type=%s) failed: %s", ex, instrument_type, e)

    if not rows:
        return pl.DataFrame()

    return (
        pl.DataFrame(rows)
        .with_columns([
            pl.col("symbol").str.split(".").list.first().alias("code"),
            pl.lit(asset_type_label).alias("asset_type"),
        ])
        .unique(subset=["symbol"], keep="last")
        .sort("symbol")
    )


def sync_index_instruments(
    repo: KlineRepository,
    pull_index: bool = True,
    pull_etf: bool = True,
) -> int:
    """同步指数 / ETF 标的维表,返回标的总数。

    新版物理分开保存: 指数写 instruments_index, ETF 写 instruments_etf。
    读取层仍兼容旧版 instruments_index 中 asset_type='etf' 的历史数据。
    """
    index_parts: list[pl.DataFrame] = []
    etf_parts: list[pl.DataFrame] = []

    # 1) 免费通道:按开关分别拉 index / etf
    if pull_index:
        index_df = _fetch_instruments_by_type("index", "index")
        if not index_df.is_empty():
            index_parts.append(index_df)
    if pull_etf:
        etf_df = _fetch_instruments_by_type("etf", "etf")
        if not etf_df.is_empty():
            etf_parts.append(etf_df)

    # 2) 付费补充:Starter+ 用 get_by_universes 补指数(仅当开启指数拉取)
    if pull_index:
        capset = None
        try:
            from app.tickflow import policy
            capset = policy.detect_capabilities(force=False)
        except Exception:  # noqa: BLE001
            pass
        if capset is not None and capset.has(Cap.QUOTE_POOL):
            tf = get_client()
            for kwargs in (
                {"universes": ["CN_Index"]},
                {"universes": ["CN_Index"], "as_dataframe": False},
            ):
                try:
                    resp = tf.quotes.get_by_universes(**kwargs)
                    if resp is not None and len(resp) > 0:
                        sup = _quotes_to_index_instruments(resp)
                        if not sup.is_empty():
                            index_parts.append(sup)
                        break
                except Exception as e:  # noqa: BLE001
                    logger.debug("CN_Index universe supplement failed: %s", e)

    total = 0
    if index_parts:
        index_inst = pl.concat(index_parts, how="diagonal_relaxed").unique(subset=["symbol"], keep="last").sort("symbol")
        if not index_inst.is_empty():
            repo.save_index_instruments(index_inst)
            total += index_inst.height
    if etf_parts:
        etf_inst = pl.concat(etf_parts, how="diagonal_relaxed").unique(subset=["symbol"], keep="last").sort("symbol")
        if not etf_inst.is_empty():
            repo.save_etf_instruments(etf_inst)
            total += etf_inst.height

    if total == 0:
        logger.warning("指数/ETF 标的列表为空(pull_index=%s, pull_etf=%s)", pull_index, pull_etf)
        return 0
    repo.refresh_index_views()
    logger.info("指数/ETF 标的同步完成: %d 只", total)
    return total


def sync_etf_instruments(repo: KlineRepository) -> int:
    """单独同步 ETF 标的维表(返回 ETF 数量)。"""
    etf_df = _fetch_instruments_by_type("etf", "etf")
    if etf_df.is_empty():
        return 0
    repo.save_etf_instruments(etf_df)
    repo.refresh_index_views()
    return etf_df.height


def sync_and_persist_index_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    symbols_override: list[str] | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
    coverage: DailyCoverage | None = None,
) -> int:
    """同步指数/ETF 日K到独立 parquet,并计算 enriched。

    symbols_override 非空时,只拉这些代码(跳过 instruments 表),用于自定义范围。
    否则取 index_instruments 表全量(指数+ETF 合并存储)。
    on_chunk_done(current, total) 每个批次完成后回调。
    """
    if preferences.get_daily_data_provider() == "tickflow" and not capset.has(Cap.KLINE_DAILY_BATCH):
        return 0

    if symbols_override:
        symbols = sorted(set(s for s in symbols_override if s))
        if not symbols:
            return 0
    else:
        instruments = repo.get_index_instruments()
        if instruments.is_empty():
            sync_index_instruments(repo, pull_index=True, pull_etf=False)
            instruments = repo.get_index_instruments()
        if not instruments.is_empty() and "asset_type" in instruments.columns:
            instruments = instruments.filter(pl.col("asset_type") != "etf")
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return 0
        symbols = sorted(set(instruments["symbol"].to_list()))
    end_time = end_date or cn_now()
    start_time = start_date or (end_time - timedelta(days=365))
    if preferences.get_daily_data_provider() != "tickflow":
        def commit(raw):
            if coverage is not None:
                coverage.observe(raw)
            return _commit_index_daily_batch(raw, repo)
        return _persist_custom_daily(_asset_daily_frames(
            symbols, capset, asset_type="index", start_time=start_time,
            end_time=end_time, on_chunk_done=on_chunk_done,
        ), repo, commit, on_chunk_done)

    limit = resolve_limit(capset, Cap.KLINE_DAILY_BATCH)
    batch_size = min_batch(preferences.get_index_daily_batch_size(), limit)


    total_rows = 0
    chunks = chunked(symbols, batch_size)
    for i, chunk in enumerate(chunks):
        sleep_between_batches(i, limit.rpm)
        raw = kline_sync.sync_daily_batch(
            chunk,
            count=count,
            batch_size=None,
            start_time=start_time,
            end_time=end_time,
            **({"coverage": coverage} if coverage is not None else {}),
        )
        if raw.is_empty():
            if on_chunk_done:
                on_chunk_done(i + 1, len(chunks))
            continue

        total_rows += _commit_index_daily_batch(raw, repo)
        logger.info("index/etf daily synced: %d/%d chunks, +%d rows", i + 1, len(chunks), raw.height)
        if on_chunk_done:
            on_chunk_done(i + 1, len(chunks))
        del raw
        gc.collect()
    repo.refresh_index_views()
    return total_rows


def _sync_abnormal_benchmark(repo, capset, symbol, start, end, *, check_older, coverage, on_chunk_done):
    start_date = datetime.combine(start, datetime.min.time(), tzinfo=end.tzinfo)
    if check_older:
        # 先确认源能提供近期数据，长期缺席的可选代码不会触发全历史扫描。
        frames = tuple(_asset_daily_frames(
            [symbol], capset, asset_type="index", start_time=start_date, end_time=end,
            on_chunk_done=on_chunk_done,
        ))
        older = data_integrity.latest_index_closes(repo.store.data_dir, start - timedelta(days=1), [symbol])
        if symbol not in older:
            for frame in frames:
                coverage.observe(frame)
            return commit_prepared_index_daily(PreparedIndexDaily(frames), repo, on_chunk_done=on_chunk_done)
        # 长期中断后恢复供数，从真实锚点同步。成功之前不发布较新的试取窗口。
        start_date = datetime.combine(older[symbol], datetime.min.time(), tzinfo=end.tzinfo)
    return sync_and_persist_index_daily(
        repo, capset, symbols_override=[symbol], coverage=coverage,
        start_date=start_date, end_date=end, on_chunk_done=on_chunk_done,
    )


def sync_abnormal_benchmarks(repo, capset, *, end_date, override_start=None, issues=(), on_chunk_done=None):
    day = end_date.date()
    recent = day - timedelta(days=150)
    latest = {} if override_start else data_integrity.latest_index_closes(
        repo.store.data_dir, day, ABNORMAL_BENCHMARK_NAMES, since=recent,
    )
    total = 0
    for symbol in ABNORMAL_BENCHMARK_NAMES:
        start = override_start or latest.get(symbol, recent)
        if override_start is None:
            stale = data_integrity.earliest_issue_day(issues, ("kline_index_daily",), symbols=[symbol])
            if stale:
                start = min(start, stale)
        coverage = DailyCoverage(day)
        try:
            total += _sync_abnormal_benchmark(
                repo, capset, symbol, start, end_date, coverage=coverage, on_chunk_done=on_chunk_done,
                check_older=symbol not in latest and override_start is None,
            )
        except Exception as exc:  # noqa: BLE001 - 每只可选基准独立同步，取消信号仍向上传播。
            logger.warning("异动基准 %s 同步失败 (%s): %s", symbol, day, exc)
            continue
        if symbol not in coverage.active:
            logger.warning("异动基准 %s 缺少 %s 正式日线", symbol, day)
    return total


def _load_etf_factors(repo: KlineRepository) -> pl.DataFrame:
    factor_path = repo.store.data_dir / "adj_factor_etf" / "all.parquet"
    if not factor_path.exists():
        return pl.DataFrame()
    try:
        return pl.read_parquet(factor_path)
    except Exception as e:  # noqa: BLE001
        logger.warning("ETF 复权因子读取失败: %s", e)
        return pl.DataFrame()


def etf_adj_factor_window_start(adj_path, history_start: datetime) -> datetime:
    """ETF 除权拉取窗口起点。

    本地还没有因子文件时与日K历史对齐 (调用方传入 today-365 或最早分区日),
    不要只拉最近 30 天: 拆分落在窗口外则全年日K都不复权。已有文件则从最新
    事件日续拉。
    """
    if not adj_path.exists():
        return history_start
    try:
        max_date = pl.scan_parquet(adj_path).select(pl.col("trade_date").max()).collect().item()
    except (OSError, pl.exceptions.PolarsError) as e:
        logger.warning("读取 ETF 除权因子最新日期失败, 回退日K历史起点: %s", e, exc_info=True)
        return history_start
    if max_date is None:
        return history_start
    tz = history_start.tzinfo
    if isinstance(max_date, str):
        stored = datetime.combine(datetime.fromisoformat(max_date).date(), datetime.min.time(), tzinfo=tz)
    elif isinstance(max_date, datetime):
        stored = datetime.combine(max_date.date(), datetime.min.time(), tzinfo=tz)
    else:
        stored = datetime.combine(max_date, datetime.min.time(), tzinfo=tz)
    return stored


def _load_local_etf_daily(repo: KlineRepository, symbols: list[str]) -> pl.DataFrame:
    """读本批 symbol 的完整本地 ETF 日K, 供前复权改写历史价。"""
    daily_dir = repo.store.data_dir / "kline_etf_daily"
    if not daily_dir.exists() or not any(daily_dir.glob("date=*")):
        return pl.DataFrame()
    from app.parquet import scan_daily_parquet
    try:
        return (
            scan_daily_parquet((daily_dir / "**" / "*.parquet").as_posix())
            .filter(pl.col("symbol").is_in(symbols))
            .collect()
        )
    except (OSError, pl.exceptions.PolarsError) as e:
        logger.warning("读取本地 ETF 日K失败: %s", e, exc_info=True)
        return pl.DataFrame()


def sync_etf_adj_factor(
    symbols: list[str],
    repo: KlineRepository,
    capset: CapabilitySet,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    on_chunk_done=None,
    *,
    require_complete: bool = False,
) -> tuple[int, list[str]]:
    """经既有路由同步 ETF 复权因子；严格模式禁止用失败结果发布新指标。"""
    return kline_sync.sync_adj_factor(
        symbols,
        repo,
        capset,
        start_time=start_time,
        end_time=end_time,
        on_chunk_done=on_chunk_done,
        asset_type="etf",
        require_complete=require_complete,
    )


def _recover_etf_enriched(
    repo: KlineRepository,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> None:
    """显式同步时按标的批次重建中断的 ETF 指标，全部成功才发布。"""
    if not enriched_publication_incomplete(repo.store.data_dir, "etf"):
        return
    from app.parquet import scan_daily_parquet

    daily = repo.store.data_dir / "kline_etf_daily"
    base = repo.store.data_dir / "kline_etf_enriched"
    publication = EnrichedPublication(repo.store.data_dir, "etf", recover=True, full_rebuild=True)
    publication.begin()
    try:
        files = list(daily.glob("date=*/*.parquet"))
        if not files:
            raise RuntimeError("缺少本地 ETF 日K，无法恢复中断的指标发布")
        scan = scan_daily_parquet(files)
        symbols = sorted(scan.select("symbol").unique().collect()["symbol"].drop_nulls().to_list())
        source_dates = {str(day) for day in scan.select("date").unique().collect()["date"].drop_nulls()}
        existing_dates = {p.name.removeprefix("date=") for p in base.glob("date=*") if p.is_dir()}
        daily_dates = {p.name.removeprefix("date=") for p in daily.glob("date=*") if p.is_dir()}
        if not symbols or (existing_dates & daily_dates) - source_dates:
            raise RuntimeError("本地 ETF 日K日期覆盖不完整，无法恢复中断的指标发布")
        factors = _load_etf_factors(repo)
        written_dates: set[str] = set()
        batches = chunked(symbols, 100)
        if on_chunk_done:
            on_chunk_done(0, len(batches))
        for index, batch in enumerate(batches):
            raw = scan.filter(pl.col("symbol").is_in(batch)).collect()
            batch_factors = factors.filter(pl.col("symbol").is_in(batch)) if not factors.is_empty() else factors
            enriched = compute_enriched(raw, factors=batch_factors, instruments=None)
            if enriched.is_empty():
                raise RuntimeError("ETF 指标重建未生成数据，发布保持未完成")
            enriched = enriched.select([c for c in ENRICHED_STORAGE_COLS if c in enriched.columns])
            for frame in enriched.partition_by("date"):
                day = str(frame["date"][0])
                out = base / f"date={day}" / "part.parquet"
                # 首批覆盖该日期，后续只合并本轮已写入批次；不混入旧版半批结果。
                if day in written_dates:
                    frame = pl.concat([pl.read_parquet(out), frame], how="diagonal_relaxed")
                publication.write_parquet(frame.sort("symbol"), out)
                written_dates.add(day)
            del raw, enriched
            if on_chunk_done:
                on_chunk_done(index + 1, len(batches))
        if source_dates - written_dates:
            raise RuntimeError("ETF 指标重建缺少日K日期，发布保持未完成")
        publication.commit()
        # 本地恢复已独立发布；后续上游请求即使失败，也不能继续使用旧视图。
        repo.refresh_index_views()
        logger.info("已恢复 ETF 指标发布：%d 个标的、%d 个日期", len(symbols), len(written_dates))
    finally:
        publication.abandon()
        repo.invalidate_etf_enriched_cache()


def persist_etf_daily(raw: pl.DataFrame, repo: KlineRepository, *, factors: pl.DataFrame | None = None) -> None:
    """提交标准化ETF日线，按完整本地历史重建受影响标的的复权指标。"""
    if raw.is_empty():
        return
    symbols = raw["symbol"].unique().to_list()
    repo.append_etf_daily(raw)
    if factors is None:
        factors = _load_etf_factors(repo)
    batch_factors = factors.filter(pl.col("symbol").is_in(symbols)) if not factors.is_empty() else factors
    local = _load_local_etf_daily(repo, symbols)
    enriched = compute_enriched(local if not local.is_empty() else raw, factors=batch_factors, instruments=None)
    repo.append_etf_enriched(enriched)


def sync_and_persist_etf_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    symbols_override: list[str] | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> int:
    """同步 ETF 日K到独立 kline_etf_* parquet,并计算 ETF enriched。
    on_chunk_done(current, total) 每个批次完成后回调。
    """
    if preferences.get_daily_data_provider() == "tickflow" and not capset.has(Cap.KLINE_DAILY_BATCH):
        return 0

    _recover_etf_enriched(repo, on_chunk_done=on_chunk_done)

    if symbols_override:
        symbols = sorted(set(s for s in symbols_override if s))
    else:
        instruments = repo.get_etf_instruments()
        if instruments.is_empty():
            sync_etf_instruments(repo)
            instruments = repo.get_etf_instruments()
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return 0
        symbols = sorted(set(instruments["symbol"].to_list()))
    if not symbols:
        return 0

    end_time = end_date or cn_now()
    start_time = start_date or (end_time - timedelta(days=365))
    if preferences.get_daily_data_provider() != "tickflow":
        factors = _load_etf_factors(repo)
        def commit(raw):
            persist_etf_daily(raw, repo, factors=factors)
            return raw.height
        return _persist_custom_daily(_asset_daily_frames(
            symbols, capset, asset_type="etf", start_time=start_time,
            end_time=end_time, on_chunk_done=on_chunk_done,
        ), repo, commit, on_chunk_done)

    limit = resolve_limit(capset, Cap.KLINE_DAILY_BATCH)
    batch_size = min_batch(preferences.get_index_daily_batch_size(), limit)


    total_rows = 0
    chunks = chunked(symbols, batch_size)
    factors = _load_etf_factors(repo)
    for i, chunk in enumerate(chunks):
        sleep_between_batches(i, limit.rpm)
        raw = kline_sync.sync_daily_batch(
            chunk,
            count=count,
            batch_size=None,
            start_time=start_time,
            end_time=end_time,
        )
        if raw.is_empty():
            if on_chunk_done:
                on_chunk_done(i + 1, len(chunks))
            continue

        persist_etf_daily(raw, repo, factors=factors)
        total_rows += raw.height
        logger.info("etf daily synced: %d/%d chunks, +%d rows", i + 1, len(chunks), raw.height)
        if on_chunk_done:
            on_chunk_done(i + 1, len(chunks))
        del raw
        gc.collect()
    repo.refresh_index_views()
    return total_rows
