"""日 K 同步服务(§7.7 Step 1)。

调度器在 capability 允许下,把符号集合的日 K 批量同步到本地 Parquet。
策略:
  - 日 K 仅使用 `kline.daily.batch`
  - 除权因子仅使用 `adj_factor`
"""
from __future__ import annotations

import contextlib
import logging
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import suppress
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import polars as pl

from app.data_providers.base import AssetType
from app.data_providers.normalizer import (
    ADJ_DETAIL_COLS,
    normalize_adj_factors,
    normalize_daily,
)
from app.data_providers.normalizer import (
    CANONICAL_DAILY_COLS as CANONICAL_DAILY_COLS,
)
from app.indicators.pipeline import filter_halt_days
from app.market_time import CN_TZ, cn_now, cn_today
from app.services import minute_adjust, preferences
from app.services.daily_coverage import DailyCoverage
from app.services.fs_utils import atomic_write_parquet as _atomic_write_parquet
from app.tickflow import rate_limits as _rate_limits
from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.client import get_client
from app.tickflow.rate_limits import batch_interval, chunked, resolve_limit, sleep_between_batches
from app.tickflow.repository import KlineRepository

if TYPE_CHECKING:
    from app.data_providers.custom.provider import GenericHTTPProvider

logger = logging.getLogger(__name__)

# ── SDK 批量调用守护 deadline ────────────────────────────────────────────
# TickFlow SDK 自带 timeout=30s×3 重试, 但只保护其覆盖的请求阶段; 真挂死在
# 不可中断的网络读里时调用永不返回 → 持有独占槽的重任务线程被连坐卡死,
# 后续所有重任务无限排队(「分钟K同步卡死空转」的持有侧根因)。
# 正常单批(限速+重试)远低于该值; 超时按分块失败处理, 心跳与协作取消照常推进。
_SDK_CALL_DEADLINE_S = 600.0


class SDKCallTimeoutError(TimeoutError):
    """单次 SDK 批量调用超过守护 deadline 仍未返回(调用线程已放弃等待)。"""


def _sdk_call_with_deadline(
    fn: Callable[[], Any],
    *,
    timeout_s: float = _SDK_CALL_DEADLINE_S,
    check_cancel: Callable[[], None] | None = None,
) -> Any:
    """在 daemon 线程执行一次 SDK 调用, join 超时即放弃并抛 SDKCallTimeoutError。

    放弃后调用方按既有分块失败路径继续(记 warning / 标记本批失败), 协作式
    取消在下一分块边界生效, 重任务槽得以释放。被放弃的线程为 daemon:
    不阻塞进程退出, 迟到的结果被丢弃。
    """
    if check_cancel is not None:
        check_cancel()
    if timeout_s <= 0:
        raise SDKCallTimeoutError(f"SDK 调用剩余预算不足 ({timeout_s:.2f}s), 已放弃发起")

    outcome: dict[str, Any] = {}

    def _worker() -> None:
        try:
            outcome["result"] = fn()
        except BaseException as e:  # noqa: BLE001 — 原样转交调用方
            outcome["error"] = e

    t = threading.Thread(target=_worker, daemon=True, name="sdk-call-deadline")
    t.start()
    if check_cancel is None:
        t.join(timeout_s)
    else:
        end = time.monotonic() + timeout_s
        while t.is_alive():
            check_cancel()
            rem = end - time.monotonic()
            if rem <= 0:
                break
            t.join(min(0.2, rem))
    if t.is_alive():
        raise SDKCallTimeoutError(f"SDK 调用超过 {timeout_s:.1f}s 未返回, 已放弃等待")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")


_DEFAULT_SDK_CALL_WITH_DEADLINE = _sdk_call_with_deadline


def _call_sdk_bounded(
    fn: Callable[[], Any],
    *,
    deadline: float | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> Any:
    if check_cancel is not None:
        check_cancel()
    if deadline is None and check_cancel is None:
        return _sdk_call_with_deadline(fn)
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise SDKCallTimeoutError("分钟同步超过时间预算")
        if check_cancel is not None and _sdk_call_with_deadline is _DEFAULT_SDK_CALL_WITH_DEADLINE:
            return _sdk_call_with_deadline(fn, timeout_s=rem, check_cancel=check_cancel)
        return _sdk_call_with_deadline(fn, timeout_s=rem)
    if _sdk_call_with_deadline is _DEFAULT_SDK_CALL_WITH_DEADLINE:
        return _sdk_call_with_deadline(fn, check_cancel=check_cancel)
    return _sdk_call_with_deadline(fn)


def _sleep_between_batches_bounded(
    step: int,
    rpm: int | None,
    *,
    deadline: float | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> None:
    if deadline is None and check_cancel is None:
        sleep_between_batches(step, rpm)
        return
    if check_cancel is not None:
        check_cancel()
    if deadline is not None and deadline - time.monotonic() <= 0:
        raise SDKCallTimeoutError("分钟同步超过时间预算")
    interval = batch_interval(rpm)
    if interval <= 0:
        return
    key = rpm if rpm and rpm > 0 else -1
    with _rate_limits._slot_lock:
        now = time.monotonic()
        scheduled = max(now, _rate_limits._next_slot.get(key, now))
        if deadline is not None and scheduled >= deadline:
            raise SDKCallTimeoutError("分钟同步限速等待超过剩余时间预算")
        _rate_limits._next_slot[key] = scheduled + interval
    while True:
        if check_cancel is not None:
            check_cancel()
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            raise SDKCallTimeoutError("分钟同步限速等待超时")
        wait = scheduled - now
        if wait <= 0:
            return
        time.sleep(min(0.1, wait))


def _normalize_daily(df_in, default_symbol: str | None = None,
                     coverage: DailyCoverage | None = None) -> pl.DataFrame:
    """把 SDK 返回的 pandas/任意 DataFrame 规范成 canonical 列（委托 normalizer）。"""
    return normalize_daily(
        df_in,
        default_symbol=default_symbol,
        coverage=coverage,
        include_quote_ts=False,
    )


def _instruments_symbol_index(data_dir) -> dict[str, list[str]] | None:
    """裸代码 → instruments 维表完整符号列表; 维表缺失/不可读返回 None。"""
    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        return None
    try:
        symbols = pl.read_parquet(path, columns=["symbol"])["symbol"].drop_nulls().to_list()
    except (OSError, pl.exceptions.PolarsError) as e:
        logger.warning("instruments 维表读取失败, 裸符号无法补全后缀: %s", e, exc_info=True)
        return None
    index: dict[str, list[str]] = {}
    for s in symbols:
        code, _, _suffix = str(s).partition(".")
        if code:
            index.setdefault(code, []).append(str(s))
    return index


def _normalize_bare_symbols(
    symbols: list[str], data_dir,
) -> tuple[list[str], dict[str, str], list[str]]:
    """裸符号(无交易所后缀, 如 600000)按 instruments 维表补全为 600000.SH (#302)。

    返回 (规范化后的去重请求列表, {裸符号: 补全后符号}, 被跳过的裸符号)。
    上游对裸符号返回 200 空 payload, 本地静默写 0 行 — 补全失败时显式跳过并告警,
    不再带着已知无效的符号发请求。全部带后缀时不读维表, 行为与开销同旧版;
    带后缀符号原样透传, 由上游照常处理。
    """
    bare = [s for s in symbols if "." not in s]
    if not bare:
        return symbols, {}, []

    index = _instruments_symbol_index(data_dir)
    resolved: dict[str, str] = {}
    skipped: list[str] = []
    for s in bare:
        matches = (index or {}).get(s, [])
        if len(matches) == 1:
            resolved[s] = matches[0]
        else:
            skipped.append(s)

    if index is None:
        logger.warning(
            "日K同步: instruments 维表不可用, %d 个裸符号(无交易所后缀)将被跳过 — "
            "请先同步标的维表, 或改用带后缀符号 (如 600000.SH)", len(skipped))
    elif skipped:
        logger.warning(
            "日K同步: %d 个裸符号在维表中无唯一匹配(不支持或非股票), 已跳过: %s",
            len(skipped), skipped[:20])
    if resolved:
        logger.info("日K同步: 已按维表补全 %d 个裸符号后缀 (样例: %s)",
                    len(resolved), list(resolved.items())[:5])

    out: list[str] = []
    seen: set[str] = set()
    skipped_set = set(skipped)
    for s in symbols:
        if s in skipped_set:
            continue  # 无法补全的裸符号不发请求 (上游必然 200 空 payload)
        full = resolved.get(s, s)
        if full not in seen:
            seen.add(full)
            out.append(full)
    return out, resolved, skipped


def sync_daily_batch(symbols: list[str],
                     count: int | None = None,
                     batch_size: int | None = None,
                     rpm: int | None = None,
                     start_time: datetime | None = None,
                     end_time: datetime | None = None,
                     on_chunk_done: Callable[[int, int], None] | None = None,
                     failed_out: list[str] | None = None,
                     coverage: DailyCoverage | None = None) -> pl.DataFrame:
    """批量拉取多股日 K。

    优先使用 start_time / end_time 区间 + count=10000,确保覆盖完整时间段。
    仅传 count 时按条数回溯。

    failed_out: 可选出参。拉取失败的分块标的会追加进该 list, 供上层判定「部分失败」
                而非静默当成功(某分块断网 → 这些标的本轮未更新, 保持旧数据)。
    """
    out = list(_iter_tickflow_daily_frames(
        symbols, count=count, batch_size=batch_size, rpm=rpm, start_time=start_time,
        end_time=end_time, on_chunk_done=on_chunk_done, failed_out=failed_out, coverage=coverage,
    ))
    return pl.concat(out, how="diagonal_relaxed") if out else pl.DataFrame()


def _iter_tickflow_daily_frames(symbols, *, count=None, batch_size=None, rpm=None,
                               start_time=None, end_time=None, on_chunk_done=None,
                               failed_out=None, coverage=None):
    """逐批产生标准日线，使多年精准补数可以边核对边暂存。"""
    tf = get_client()
    chunks = chunked(symbols, batch_size)
    failed_syms: list[str] = []

    for i, chunk in enumerate(chunks):
        sleep_between_batches(i, rpm)
        try:
            if start_time and end_time:
                raw = _sdk_call_with_deadline(lambda chunk=chunk: tf.klines.batch(
                    chunk, period="1d", adjust="none",
                    start_time=_datetime_to_ms(start_time),
                    end_time=_datetime_to_ms(end_time),
                    count=10000,
                    as_dataframe=False, show_progress=False,
                ))
            else:
                raw = _sdk_call_with_deadline(lambda chunk=chunk: tf.klines.batch(
                    chunk, period="1d", count=count or 250, adjust="none",
                    as_dataframe=False, show_progress=False))
        except SDKCallTimeoutError as e:
            logger.warning("batch fetch timed out for %d symbols (chunk %d/%d): %s",
                           len(chunk), i + 1, len(chunks), e)
            failed_syms.extend(chunk)
            if on_chunk_done:
                # 心跳: 分块失败也推进进度/取消检查点, 防持续超时的同步
                # 长时间无上报(reap 误判)且协作取消无边界可退出。
                on_chunk_done(i + 1, len(chunks))
            continue
        except Exception as e:  # noqa: BLE001
            logger.warning("batch fetch failed for %d symbols (chunk %d/%d): %s",
                           len(chunk), i + 1, len(chunks), e)
            failed_syms.extend(chunk)
            if on_chunk_done:
                on_chunk_done(i + 1, len(chunks))
            continue

        # False 直转: timestamp(UTC 毫秒) → 北京墙钟 datetime 列,
        # _normalize_daily 将 datetime 映射为 date — 与 SDK True 路径的
        # trade_date 字符串列同口径 (fromtimestamp(ts/1000, Asia/Shanghai))。
        seg = _compact_klines_to_df(raw)
        if not seg.is_empty():
            seg = seg.with_columns(_timestamp_to_beijing_datetime(pl.col("timestamp")).alias("datetime")).drop("timestamp")
            normalized = _normalize_daily(seg, coverage=coverage)
        else:
            normalized = None

        if on_chunk_done:
            on_chunk_done(i + 1, len(chunks))
        if normalized is not None:
            yield normalized

    # 部分失败可见化: 聚合一条 WARNING(而非只有逐块 debug/warning), 并回传出参。
    if failed_syms:
        if coverage is not None:
            coverage.failed.update(failed_syms)
        logger.warning("日K批量同步部分失败: %d/%d 标的未获取, 本轮保持旧数据 (样例: %s)",
                       len(failed_syms), len(symbols), failed_syms[:10])
        if failed_out is not None:
            failed_out.extend(failed_syms)

def iter_custom_daily_frames(provider, symbols, *, asset_type="stock", **kwargs):
    """复用流式/单帧插件契约; 旧股票插件可继续省略 asset_type 参数。"""
    if asset_type != "stock":
        kwargs["asset_type"] = asset_type
    stream = getattr(provider, "iter_daily", None)
    if callable(stream):
        yield from stream(symbols, **kwargs)
    else:
        frame = provider.get_daily(symbols, **kwargs)
        if not frame.is_empty():
            yield frame


class DailySourceUnavailableError(RuntimeError):
    """有效日K路由没有可用数据能力。"""


def iter_daily_frames(
    symbols: list[str], capset: CapabilitySet, *,
    start_time: datetime, end_time: datetime, asset_type: str = "stock", on_chunk_done=None,
):
    """只取标准日K帧, 不写正式数据、不计算指标; 调用方决定校验和发布边界。"""
    if asset_type not in {"stock", "etf", "index"}:
        raise ValueError("不支持的日K资产类型")
    from app.data_providers import custom

    provider_name = preferences.get_daily_data_provider()
    logger.info("日K修补取数: provider=%s asset=%s symbols=%d start=%s end=%s",
                provider_name, asset_type, len(symbols), start_time.isoformat(), end_time.isoformat())
    if provider_name != "tickflow" and custom.provider_has_dataset(provider_name, "daily"):
        found = False
        for frame in iter_custom_daily_frames(
            custom.get_provider(provider_name), symbols, asset_type=asset_type,
            start_time=start_time, end_time=end_time, on_chunk_done=on_chunk_done,
        ):
            if not frame.is_empty():
                found = True
                yield frame
        if not found:
            logger.warning("日K源 %s 未返回 %s 数据", provider_name, asset_type)
        return
    elif provider_name != "tickflow":
        raise DailySourceUnavailableError("当前日K数据源未提供日K能力, 请检查数据源配置")
    if not capset.has(Cap.KLINE_DAILY_BATCH):
        raise DailySourceUnavailableError("当前日K数据源不可用, 请检查数据源配置")
    limit = resolve_limit(capset, Cap.KLINE_DAILY_BATCH, default_batch=100)
    failures: list[str] = []
    yield from _iter_tickflow_daily_frames(
        symbols, start_time=start_time, end_time=end_time,
        batch_size=limit.batch, rpm=limit.rpm, on_chunk_done=on_chunk_done, failed_out=failures,
    )
    if failures:
        raise RuntimeError(f"日K获取失败: {', '.join(failures[:10])}")


def sync_and_persist_daily_batch(
    symbols: list[str],
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
    zero_row_out: list[str] | None = None,
    coverage: DailyCoverage | None = None,
) -> int:
    """批量同步日 K 并落到 Parquet。返回写入的行数。

    start_date/end_date: 外部传入的时间范围(由 pipeline 根据已有数据计算)。
    未传入时默认拉最近 1 年。
    zero_row_out: 可选出参。本轮实际入库 0 行的标的(含无法识别被跳过的裸符号、
                  上游 200 空 payload 的静默 0 行)按调用方原始写法追加进该 list,
                  供上层 fail-loud 展示, 不再"显示成功实则全空" (#302)。
    """
    seen: set[str] = set()
    failed_syms: list[str] = []
    skipped_bare: list[str] = []
    provider = None

    def _finalize(written: int) -> int:
        if coverage is not None and set(requested) - coverage.active - coverage.halted:
            # provider 若已过滤停牌行，只有明确的当日日线证据才能豁免缺失标的。
            halted_symbols = getattr(provider, "get_daily_halted_symbols", None)
            if callable(halted_symbols):
                coverage.record_halted(halted_symbols(coverage.day),
                                       source=type(provider).__name__, basis="provider_formal_daily_halted_symbols")
        zero_full = [s for s in requested if s not in seen and s not in failed_syms]
        if zero_full or skipped_bare:
            zero = [orig_by_full.get(s, s) for s in zero_full] + skipped_bare
            logger.warning(
                "日K批量同步: %d/%d 标的本轮入库 0 行 (符号无法识别/停牌/窗口内无数据; 样例: %s)",
                len(zero), len(requested) + len(skipped_bare), zero[:10])
            if zero_row_out is not None:
                zero_row_out.extend(zero)
        return written

    original = list(symbols)
    symbols, resolved, skipped_bare = _normalize_bare_symbols(symbols, repo.store.data_dir)
    requested = symbols
    # 完整符号 → 调用方原始写法: 0 行回报用用户输入的形式, 裸符号也能对上
    orig_by_full: dict[str, str] = {}
    for orig in original:
        orig_by_full.setdefault(resolved.get(orig, orig), orig)

    if not symbols:
        return _finalize(0)

    def _refresh_kline_daily_view() -> None:
        try:
            d = repo.store.data_dir.as_posix()
            sql = (
                f"CREATE OR REPLACE VIEW kline_daily AS "
                f"SELECT * FROM read_parquet('{d}/kline_daily/**/*.parquet', union_by_name=true)"
            )
            lock = getattr(repo, "_lock", None)
            if lock is not None:
                with lock:
                    repo.db.execute(sql)
            else:
                repo.db.execute(sql)
        except Exception as e:  # noqa: BLE001
            logger.warning("refresh view failed: %s", e)

    provider_name = preferences.get_daily_data_provider()
    if provider_name != "tickflow":
        from app.data_providers import custom as custom_sources
        if custom_sources.provider_has_dataset(provider_name, "daily"):
            provider = custom_sources.get_provider(provider_name)
            end_time = end_date or cn_now()
            days = count or 365
            start_time = start_date or (end_time - timedelta(days=days))
            iter_daily = getattr(provider, "iter_daily", None)
            if callable(iter_daily):

                def _tracking_chunks(chunks):
                    for df in chunks:
                        if coverage is not None:
                            coverage.observe(df)
                        if not df.is_empty() and "symbol" in df.columns:
                            seen.update(df["symbol"].cast(pl.Utf8).unique().to_list())
                        yield df

                written = _persist_daily_chunks(
                    _tracking_chunks(iter_daily(
                        symbols,
                        start_time=start_time,
                        end_time=end_time,
                        on_chunk_done=on_chunk_done,
                    )),
                    repo,
                )
                if written > 0:
                    _refresh_kline_daily_view()
                return _finalize(written)
            df = provider.get_daily(
                symbols,
                start_time=start_time,
                end_time=end_time,
                on_chunk_done=on_chunk_done,
            )
            if coverage is not None:
                coverage.observe(df)
            if df.is_empty():
                return _finalize(0)
            if "symbol" in df.columns:
                seen.update(df["symbol"].cast(pl.Utf8).unique().to_list())
            repo.append_daily(df)
            _refresh_kline_daily_view()
            return _finalize(df.height)
        if coverage is not None:
            raise RuntimeError(f"数据源 {provider_name} 未提供正式日线，无法执行盘后同步")
        # 自定义源未配置 daily → 回退 TickFlow

    if not capset.has(Cap.KLINE_DAILY_BATCH):
        return _finalize(0)

    limit = resolve_limit(capset, Cap.KLINE_DAILY_BATCH, default_batch=100)

    end_time = end_date or cn_now()
    start_time = start_date or (end_time - timedelta(days=365))

    coverage_kwargs = {"coverage": coverage} if coverage is not None else {}
    df = sync_daily_batch(
        symbols, count=count, batch_size=limit.batch, rpm=limit.rpm,
        start_time=start_time, end_time=end_time,
        on_chunk_done=on_chunk_done,
        failed_out=failed_syms,
        **coverage_kwargs,
    )
    if coverage is not None:
        coverage.observe(df)

    if not df.is_empty() and "symbol" in df.columns:
        seen.update(df["symbol"].cast(pl.Utf8).unique().to_list())

    if df.is_empty():
        return _finalize(0)

    repo.append_daily(df)
    _refresh_kline_daily_view()

    return _finalize(df.height)


def _persist_daily_chunks(chunks, repo: KlineRepository) -> int:
    """先把流式 provider 结果写入私有 staging,完整取数后再提交正式分区。"""
    staging_base = repo.store.data_dir / ".daily_sync_staging"
    _sweep_stale_daily_staging(staging_base)
    root = staging_base / uuid.uuid4().hex
    written = 0
    try:
        for index, df in enumerate(chunks):
            if df.is_empty():
                continue
            for date_df in df.partition_by("date"):
                dt = date_df["date"][0]
                ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
                out = root / f"date={ds}" / f"part-{index}.parquet"
                out.parent.mkdir(parents=True, exist_ok=True)
                date_df.write_parquet(out)
                written += date_df.height

        for date_dir in sorted(root.glob("date=*")):
            files = sorted(date_dir.glob("*.parquet"))
            if files:
                repo.append_daily(pl.scan_parquet(files).collect(engine="streaming"))
    finally:
        shutil.rmtree(root, ignore_errors=True)
        with contextlib.suppress(OSError):
            root.parent.rmdir()

    return written


def _sweep_stale_daily_staging(staging_base, max_age_s: int = 24 * 60 * 60) -> None:
    """清理崩溃遗留的旧同步目录,不碰仍可能活跃的新目录。"""
    if not staging_base.exists():
        return
    cutoff = time.time() - max_age_s
    for run_dir in staging_base.iterdir():
        try:
            if run_dir.is_dir() and run_dir.stat().st_mtime < cutoff:
                shutil.rmtree(run_dir)
        except OSError:
            logger.warning("failed to clean stale daily staging: %s", run_dir)


def sync_daily_by_quotes(repo: KlineRepository) -> int:
    """用实时行情接口拉全市场当日数据,覆写 kline_daily 今天分区。

    一个请求覆盖 ~5500 只股票,比 batch K-line 快几个数量级。
    返回写入的行数。
    """

    from app.tickflow.client import get_client

    tf = get_client()
    try:
        resp = tf.quotes.get_by_universes(universes=["CN_Equity_A"])
    except Exception as e:  # noqa: BLE001 — 快照接口失败返回本轮未写入状态，调用方继续报告同步结果
        logger.warning("get_by_universes failed: %s", e, exc_info=True)
        return 0

    if not resp:
        logger.warning("get_by_universes returned empty")
        return 0

    records = []
    for q in resp:
        records.append({
            "symbol": q.get("symbol"),
            "open": q.get("open"),
            "high": q.get("high"),
            "low": q.get("low"),
            "close": q.get("last_price"),
            "volume": q.get("volume"),
            "amount": q.get("amount"),
            # 快照时刻标记: data_integrity 靠 quote_ts 区分盘中快照与盘后权威历史,
            # 缺失会让盘中覆写的分区在停机后被当成完整历史, 永远不进修复。
            "quote_ts": q.get("timestamp"),
        })

    df = pl.DataFrame(records)
    if df.is_empty():
        return 0
    df = df.with_columns(pl.col("quote_ts").cast(pl.Int64, strict=False))

    # 分区日期用北京交易日 (与 quote_service._build_daily 的 cn_today 一致),
    # 避免 UTC 服务器在盘中把日分区写成服务器本地日期。
    today = cn_today()
    daily_df = df.with_columns(pl.lit(today).cast(pl.Date).alias("date"))

    # 过滤停牌 (open/high 为 0; close 可能被填充为前收盘价, 不能用全零判断)
    daily_df = filter_halt_days(daily_df)

    repo.flush_live_daily(daily_df)
    logger.info("sync_daily_by_quotes: %d symbols flushed for %s", daily_df.height, today)
    return daily_df.height


def _normalize_adj_factor(raw) -> pl.DataFrame:
    """Normalize SDK ex_factors response to symbol/trade_date/ex_factor (delegates to normalizer)."""
    return normalize_adj_factors(raw)


def _align_adj_factor_frame(df: pl.DataFrame) -> pl.DataFrame:
    """除权因子帧对齐为统一 schema: 规范三列 + 明细列 (缺则补 null 列)。"""
    df = df.with_columns(
        pl.col("trade_date").cast(pl.Date, strict=False),
        pl.col("ex_factor").cast(pl.Float64, strict=False),
        *[pl.col(c).cast(pl.Float64, strict=False)
          for c in ADJ_DETAIL_COLS if c in df.columns],
    )
    df = df.with_columns([
        pl.lit(None, dtype=pl.Float64).alias(c)
        for c in ADJ_DETAIL_COLS if c not in df.columns
    ])
    return df.select(["symbol", "trade_date", "ex_factor", *ADJ_DETAIL_COLS])


def _merge_adj_factor_store(out: Path, new_data: pl.DataFrame, *, only_missing: bool = False) -> tuple[int, list[str]]:
    """合并写入 adj_factor 的 all.parquet, 返回 (新增行数, 因子发生变化的 symbol 列表)。

    how="diagonal" 兼容存量三列 schema (旧行明细自动为 null);
    unique keep="last" → 重复 (symbol, trade_date) 以本次同步为准,
    重跑一次同步即完成存量数据的明细回填。

    变化判定只看 ex_factor (新键 + 因子值差异 > 1e-9): 仅明细列回填
    (dividend/prev_close 等补 null) 不改变复权价格 → 不计入变化列表,
    enriched 局部重算因此不会被明细回填触发全市场重算。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    new_data = _align_adj_factor_frame(new_data)
    if only_missing and new_data.filter(
        pl.col("symbol").is_null() | pl.col("trade_date").is_null()
        | (~pl.col("ex_factor").is_finite() | (pl.col("ex_factor") <= 0)).fill_null(True),
    ).height:
        raise ValueError("除权因子来源返回了无效记录，未写入数据")
    if not out.exists():
        _atomic_write_parquet(new_data.sort(["symbol", "trade_date"]), out)
        return new_data.height, sorted(new_data["symbol"].unique().to_list())
    existing = pl.read_parquet(out)
    if only_missing:
        existing = _align_adj_factor_frame(existing)
        valid = existing.filter(pl.col("ex_factor").is_finite() & (pl.col("ex_factor") > 0))
        new_data = new_data.join(valid.select("symbol", "trade_date"), on=["symbol", "trade_date"], how="anti")
        if new_data.is_empty():
            return 0, []
    before = existing.height
    # ex_factor 变化判定 (明细回填不算): 与存量按 (symbol, trade_date) 对齐,
    # 旧值缺失 (新事件) 或值差超容差即视为变化。
    diffed = new_data.select(["symbol", "trade_date", "ex_factor"]).join(
        existing.select(["symbol", "trade_date", "ex_factor"]),
        on=["symbol", "trade_date"], how="left", suffix="_old",
    ).filter(
        pl.col("ex_factor_old").is_null()
        | (~pl.col("ex_factor_old").is_finite() | ((pl.col("ex_factor") - pl.col("ex_factor_old")).abs() > 1e-9))
    )
    changed_symbols = sorted(set(diffed["symbol"].to_list()))
    merged = pl.concat([existing, new_data], how="diagonal").unique(
        subset=["symbol", "trade_date"], keep="last",
    ).sort(["symbol", "trade_date"])
    _atomic_write_parquet(merged, out)
    return merged.height - before, changed_symbols


def sync_adj_factor(symbols: list[str], repo: KlineRepository,
                    capset: CapabilitySet,
                    start_time: datetime | None = None,
                    end_time: datetime | None = None,
                    on_chunk_done: Callable[[int, int], None] | None = None,
                    asset_type: str = "stock",
                    require_complete: bool = False,
                    only_missing: bool = False) -> tuple[int, list[str]]:
    """同步除权因子(Starter+)。SDK 接口:`tf.klines.ex_factors(symbols=...)`。

    支持增量: 传 start_time/end_time 只拉取该时间范围内的新除权事件。
    返回 (写入行数, 受影响的 symbol 列表) — 供 enriched 局部重算使用。
    受影响 = 因子新增或值变化 (ex_factor diff) 的标的; 仅事件明细列
    (dividend 等) 回填不改变复权价, 不计入受影响列表。
    """
    if not symbols:
        return 0, []

    def commit(new_data: pl.DataFrame) -> tuple[int, list[str]]:
        if only_missing:
            new_data = _align_adj_factor_frame(new_data)
            selected = pl.col("symbol").is_in(symbols)
            if start_time:
                selected &= pl.col("trade_date") >= start_time.date()
            if end_time:
                selected &= pl.col("trade_date") <= end_time.date()
            new_data = new_data.filter(selected.fill_null(True))
            if new_data.is_empty():
                return 0, []
        factor_dir = "adj_factor_etf" if asset_type == "etf" else "adj_factor"
        return _merge_adj_factor_store(repo.store.data_dir / factor_dir / "all.parquet", new_data,
                                       only_missing=only_missing)

    provider_name = preferences.get_adj_factor_provider()
    if provider_name != "tickflow":
        from app.data_providers import custom as custom_sources
        if custom_sources.provider_has_dataset(provider_name, "adj_factor"):
            provider = custom_sources.get_provider(provider_name)
            strict_kwargs = {}
            if require_complete:
                import inspect

                if "require_complete" in inspect.signature(provider.get_adj_factors).parameters:
                    strict_kwargs["require_complete"] = True
            new_data = provider.get_adj_factors(
                symbols,
                start_time=start_time,
                end_time=end_time,
                asset_type=asset_type,
                on_chunk_done=on_chunk_done,
                **strict_kwargs,
            )
            if new_data.is_empty():
                # 扶摇等自定义源对 ETF 直接空返回, 与「该 ETF 无除权」无法区分;
                # 有 TickFlow 除权能力时回退, 否则 ETF 日K永远不复权。
                if asset_type == "etf":
                    logger.info(
                        "custom adj_factor provider %s returned no ETF rows, falling back to TickFlow",
                        provider_name,
                    )
                else:
                    return 0, []
            else:
                return commit(new_data)
        elif require_complete:
            raise RuntimeError(f"数据源 {provider_name} 未提供可用除权因子")
        # 自定义源未配置 adj_factor → 回退 TickFlow

    if not capset.has(Cap.ADJ_FACTOR):
        if require_complete:
            raise RuntimeError("除权因子能力不可用，不能生成当日复权指标")
        return 0, []

    tf = get_client()
    limit = resolve_limit(
        capset,
        Cap.ADJ_FACTOR,
        default_batch=50,
        default_rpm=30,
        default_rpm_when_unset=False,
    )

    # 构建 SDK 参数 (False: _normalize_adj_factor 的 dict 分支原生支持)
    sdk_kwargs: dict = {"as_dataframe": False, "batch_size": limit.batch, "show_progress": False}
    if start_time:
        sdk_kwargs["start_time"] = _datetime_to_ms(start_time)
    if end_time:
        sdk_kwargs["end_time"] = _datetime_to_ms(end_time)

    chunks = chunked(symbols, limit.batch)
    all_dfs: list[pl.DataFrame] = []
    failed_syms: list[str] = []

    for i, chunk in enumerate(chunks):
        sleep_between_batches(i, limit.rpm)
        try:
            raw = _sdk_call_with_deadline(lambda chunk=chunk: tf.klines.ex_factors(chunk, **sdk_kwargs))
            normalized = _normalize_adj_factor(raw)
            if not normalized.is_empty():
                all_dfs.append(normalized)
            logger.debug("adj_factor chunk %d/%d: %d symbols", i + 1, len(chunks), len(chunk))
        except SDKCallTimeoutError as e:
            # on_chunk_done 在 try 外, 成败都会走到 → 心跳/取消检查点不缺
            logger.warning("adj_factor chunk %d/%d timed out: %s", i + 1, len(chunks), e)
            failed_syms.extend(chunk)
        except Exception as e:  # noqa: BLE001
            logger.warning("adj_factor chunk %d/%d failed: %s", i + 1, len(chunks), e)
            failed_syms.extend(chunk)

        if on_chunk_done:
            on_chunk_done(i + 1, len(chunks))

    # 部分失败可见化: 失败分块的标的不在 affected 里 → enriched 不会重算它们,
    # 它们会保持**旧的前复权价**直到下次成功同步。聚合一条 WARNING 让其可见。
    if failed_syms:
        logger.warning("adj_factor 同步部分失败: %d/%d 标的未获取复权因子, 将保持旧复权价 (样例: %s)",
                       len(failed_syms), len(symbols), failed_syms[:10])
        if require_complete:
            raise RuntimeError(f"除权因子同步失败 {len(failed_syms)} 只，不能生成当日复权指标")

    if not all_dfs:
        return 0, []

    new_data = pl.concat(all_dfs, how="diagonal_relaxed") if len(all_dfs) > 1 else all_dfs[0]

    added, affected = commit(new_data)
    logger.info("adj_factor merged: +%d new rows, %d changed symbols, %d fetched / %d symbols",
                added, len(affected), new_data.height, len(symbols))
    return added, affected


# ===== 分钟 K 同步 =====

CANONICAL_MINUTE_COLS = [
    "symbol", "datetime", "open", "high", "low", "close", "volume", "amount",
]


# 北京墙钟特征时段(含集合竞价 09:15 与收盘 15:00): 上午 09-11, 下午 13-15
_BJ_HOURS = [9, 10, 11, 13, 14, 15]
# 上述时段 -8h 的 UTC 墙钟特征: 上午 01-03, 下午 05-07
_UTC_SHIFTED_HOURS = [1, 2, 3, 5, 6, 7]


def _enforce_minute_beijing_wallclock(df: pl.DataFrame, *, source: str) -> pl.DataFrame:
    """分钟 K datetime 时区契约守卫: 统一为北京墙钟 (naive)。

    契约 (CONTRIBUTING §3.3): kline_minute.datetime 必须是北京时间墙钟, 如 09:35:00。
    在两个源头入口强制 —— _normalize_minute (TickFlow 帧) 与 _try_custom_minute
    (插件/自定义源帧); 落盘 (_write_minute_partition) 与内存消费 (监控/补拉/脉冲)
    均在其下游, 这里收口即全覆盖:
    - tz-aware → 转 Asia/Shanghai 后去时区;
    - naive 且时刻落在 A 股交易时段 → 直通 (已是北京墙钟);
    - naive 且整体呈"交易时段 -8h"的 UTC 特征 → 自动 +8 纠偏并记日志;
    - 无法识别的口径 → fail-closed 抛 ValueError, 不让脏时间入库或下发。
    幂等: 纠偏后的帧再过守卫直通, 不会二次改写。
    """
    if df.is_empty() or "datetime" not in df.columns:
        return df
    dtype = df.schema["datetime"]
    if not isinstance(dtype, pl.Datetime):
        # trade_time 等字符串路径: 先解析成 Datetime (失败置 null), 再做时段分类
        if dtype == pl.Utf8:
            df = df.with_columns(pl.col("datetime").str.to_datetime(strict=False))
        else:
            df = df.with_columns(pl.col("datetime").cast(pl.Datetime("us"), strict=False))
        dtype = df.schema["datetime"]
        if not isinstance(dtype, pl.Datetime):
            return df  # 仍非 Datetime: 维持原行为交由下游处理
    if isinstance(dtype, pl.Datetime) and dtype.time_zone is not None:
        df = df.with_columns(
            pl.col("datetime")
            .dt.convert_time_zone("Asia/Shanghai")
            .dt.replace_time_zone(None)
            .cast(pl.Datetime("us"))
        )
        logger.info("minute datetime tz-aware input converted to Beijing wallclock (source=%s)", source)
        return df

    hour = pl.col("datetime").dt.hour()
    beijing = int(df.select(hour.is_in(_BJ_HOURS).sum()).item() or 0)
    utc_shifted = int(df.select(hour.is_in(_UTC_SHIFTED_HOURS).sum()).item() or 0)
    if beijing == 0 and utc_shifted == 0:
        if df["datetime"].null_count() == df.height:
            return df  # 全 null: 维持原行为, 由下游落盘过滤
        raise ValueError(
            f"minute datetime 口径无法识别 (source={source}, rows={df.height}, "
            f"sample={df['datetime'].drop_nulls().head(2).to_list()}): "
            "契约要求北京墙钟 (09:30-15:00), 既非交易时段也非 UTC 平移特征"
        )
    if utc_shifted > beijing:
        if beijing:
            logger.warning(
                "minute datetime mixed convention, shifting all by +8h per UTC majority "
                "(source=%s, utc=%d, beijing=%d)", source, utc_shifted, beijing,
            )
        else:
            logger.info(
                "minute datetime UTC wallclock detected, shifted +8h to Beijing "
                "(source=%s, rows=%d)", source, utc_shifted,
            )
        return df.with_columns(pl.col("datetime") + pl.duration(hours=8))
    if utc_shifted:
        logger.warning(
            "minute datetime has %d UTC-like rows among %d Beijing rows, left as-is "
            "(source=%s)", utc_shifted, beijing, source,
        )
    return df


def _normalize_minute(df_in, default_symbol: str | None = None) -> pl.DataFrame:
    """把 SDK 返回的分钟 K 数据规范成 canonical 列 (datetime 收口为北京墙钟)。"""
    if df_in is None or len(df_in) == 0:
        return pl.DataFrame()

    if not isinstance(df_in, pl.DataFrame):
        df = pl.from_pandas(df_in.reset_index() if hasattr(df_in, "reset_index") else df_in)
    else:
        df = df_in

    rename_map = {
        "ts_code": "symbol",
        "vol": "volume",
        "amt": "amount",
    }
    df = df.rename({k: v for k, v in rename_map.items() if k in df.columns})

    # datetime 列:优先用 timestamp(毫秒精度),其次 trade_time
    if "timestamp" in df.columns:
        # TickFlow 毫秒时间戳为 UTC 基准; 契约要求北京墙钟 naive
        df = df.with_columns(
            pl.from_epoch(pl.col("timestamp").cast(pl.Int64), time_unit="ms")
            .dt.replace_time_zone("UTC")
            .dt.convert_time_zone("Asia/Shanghai")
            .dt.replace_time_zone(None)
            .alias("datetime")
        ).drop("timestamp")
        for drop_col in ("trade_time", "trade_date"):
            if drop_col in df.columns:
                df = df.drop(drop_col)
    elif "trade_time" in df.columns:
        df = df.rename({"trade_time": "datetime"})
        if "trade_date" in df.columns:
            df = df.drop("trade_date")
    elif "trade_date" in df.columns:
        df = df.rename({"trade_date": "datetime"})

    if "datetime" in df.columns:
        # 时区契约守卫: 须在下方通用 us-cast 之前, 避免带时区列被静默剥成 UTC-naive
        df = _enforce_minute_beijing_wallclock(df, source="tickflow")

    if "symbol" not in df.columns and default_symbol is not None:
        df = df.with_columns(pl.lit(default_symbol).alias("symbol"))

    # 类型规范:统一转 Datetime('us')
    if "datetime" in df.columns:
        dt_type = df.schema["datetime"]
        if not isinstance(dt_type, pl.Datetime) or dt_type.time_unit != "us":
            df = df.with_columns(pl.col("datetime").cast(pl.Datetime("us"), strict=False))

    for col in ("open", "high", "low", "close"):
        if col in df.columns:
            df = df.with_columns(pl.col(col).cast(pl.Float64, strict=False))
    for col in ("volume", "amount"):
        if col in df.columns:
            df = df.with_columns(pl.col(col).cast(pl.Float64, strict=False))

    keep = [c for c in CANONICAL_MINUTE_COLS if c in df.columns]
    return df.select(keep)


def _compact_klines_to_df(raw, default_symbol: str | None = None) -> pl.DataFrame:
    """SDK as_dataframe=False 的 K 线原始数据 (CompactKlineData, 列式) → polars 直转。

    raw 两种形态: {symbol: Compact} (batch/universe) 或顶层 Compact (单标的)。
    列数组本身就是 polars 的原生形状 — 无 pandas 中转, 也无 SDK True 路径对
    每根 K 做的 datetime.fromtimestamp + trade_date/trade_time 字符串拼接。
    这里只搬运原始列 (timestamp 毫秒 Int64 + OHLCV), datetime/类型收口交给
    _normalize_minute / _normalize_daily — 与 True 路径同一契约。
    """
    if isinstance(raw, dict) and "timestamp" in raw:
        items: list[tuple[str | None, dict]] = [(None, raw)]
    elif isinstance(raw, dict):
        items = list(raw.items())
    else:
        return pl.DataFrame()
    frames: list[pl.DataFrame] = []
    for sym, kd in items:
        if not isinstance(kd, dict):
            continue
        ts = kd.get("timestamp") or []
        if not ts:
            continue
        key = sym if sym is not None else default_symbol
        cols: dict[str, object] = {"timestamp": ts}
        if key:
            cols["symbol"] = [key] * len(ts)
        for field in ("open", "high", "low", "close", "volume", "amount"):
            values = kd.get(field)
            if values is not None:
                cols[field] = values
        frames.append(pl.DataFrame(cols))
    return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()


def _timestamp_to_beijing_datetime(col: pl.Expr) -> pl.Expr:
    """timestamp (UTC 毫秒) → 北京墙钟 naive datetime 表达式。

    与 SDK True 路径 trade_date 列同口径: datetime.fromtimestamp(ts/1000, Asia/Shanghai)。
    """
    return (
        pl.from_epoch(col.cast(pl.Int64), time_unit="ms")
        .dt.replace_time_zone("UTC")
        .dt.convert_time_zone("Asia/Shanghai")
        .dt.replace_time_zone(None)
    )


def _datetime_to_ms(dt: datetime) -> int:
    """datetime → 毫秒时间戳 (naive 按北京墙钟解释，防止 UTC 容器偏斜 8 小时)。"""
    return int(_as_beijing(dt).timestamp() * 1000)


def _write_minute_partition(
    df: pl.DataFrame, minute_dir, on_persist: Callable[[int], None] | None = None,
) -> int:
    """按 _trade_date 分区落盘分钟 K (读旧→concat→unique→原子写)。返回写入行数。

    抽自原 sync_and_persist_minute 末尾的循环, 供流式落盘 (每段一次) 与一次性迁移共用。
    """
    if df.is_empty():
        return 0
    df = df.with_columns(pl.col("datetime").dt.date().alias("_trade_date"))
    written = 0
    for day_df in df.partition_by("_trade_date"):
        trade_date = day_df["_trade_date"][0]
        out = minute_dir / f"date={trade_date}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            existing = pl.read_parquet(out)
            if "datetime" in existing.columns:
                existing = existing.filter(pl.col("datetime").is_not_null())
            new_rows = day_df.drop("_trade_date")
            # 只对本次触及的 symbol 合并去重, 未触及行原样保留: 单股补齐时避免
            # 为合并几行数据把全市场分区整体 unique 的写放大 (issue #305)。
            touched = new_rows["symbol"].unique().to_list()
            same = existing.filter(pl.col("symbol").is_in(touched))
            other = existing.filter(~pl.col("symbol").is_in(touched))
            merged = pl.concat([same, new_rows]).unique(
                subset=["symbol", "datetime"], keep="last",
            )
            day_df = pl.concat([other, merged])
        else:
            day_df = day_df.drop("_trade_date").unique(
                subset=["symbol", "datetime"], keep="last",
            )
        day_df = day_df.sort("symbol", "datetime")
        _atomic_write_parquet(day_df, out)
        written += day_df.height
        if on_persist is not None:
            on_persist(day_df.height)
    return written


def replace_minute_partition_pairs(
    df: pl.DataFrame,
    minute_dir: Path,
    pairs: Iterable[tuple[str, date | str]],
    on_persist: Callable[[int], None] | None = None,
) -> int:
    """按 (symbol, day) 整组原子替换分钟分区记录，保留同分区其余标的。

    绝不将旧行与新行按 (symbol, datetime) 合并去重：若旧数据为 239 根起点标签、
    新数据为 241 根终点标签，整组剔除旧行后写入新行，避免合并变 242 根。
    返回实际替换的 (symbol, day) 组数。
    """
    if df.is_empty():
        return 0
    by_date: dict[date, set[str]] = {}
    for sym, raw_day in pairs:
        trade_date = date.fromisoformat(raw_day) if isinstance(raw_day, str) else raw_day
        by_date.setdefault(trade_date, set()).add(sym)
    if not by_date:
        return 0

    replaced_pairs = 0
    for trade_date, target_symbols in sorted(by_date.items()):
        new_rows = df.filter(
            pl.col("symbol").is_in(sorted(target_symbols))
            & pl.col("datetime").is_not_null()
            & (pl.col("datetime").dt.date() == trade_date)
        )
        if new_rows.is_empty():
            continue
        present_symbols = sorted(new_rows["symbol"].unique().to_list())
        part_dir = Path(minute_dir) / f"date={trade_date.isoformat()}"
        out = part_dir / "part.parquet"
        part_dir.mkdir(parents=True, exist_ok=True)
        existing_files = sorted(part_dir.glob("*.parquet"))
        extra_files = [p for p in existing_files if p != out]
        if existing_files:
            if len(existing_files) == 1:
                existing = pl.read_parquet(existing_files[0])
            else:
                existing = pl.concat(
                    [pl.read_parquet(p) for p in existing_files],
                    how="diagonal_relaxed",
                )
            if "datetime" in existing.columns:
                existing = existing.filter(pl.col("datetime").is_not_null())
            other = existing.filter(~pl.col("symbol").is_in(present_symbols))
            day_df = (
                pl.concat([other, new_rows], how="diagonal_relaxed")
                if not other.is_empty()
                else new_rows
            )
        else:
            day_df = new_rows
        day_df = day_df.sort("symbol", "datetime")
        _atomic_write_parquet(day_df, out)
        for stale_file in extra_files:
            with suppress(OSError):
                stale_file.unlink()
        replaced_pairs += len(present_symbols)
        if on_persist is not None:
            on_persist(day_df.height)
    return replaced_pairs


def _resolve_minute_provider(provider_name: str) -> GenericHTTPProvider | None:
    """返回可用的自定义分钟源。插件不可用时由调用方按原生能力路由。"""
    if provider_name == "tickflow":
        return None
    from app.data_providers import custom as custom_sources
    try:
        if custom_sources.provider_has_dataset(provider_name, "minute"):
            return custom_sources.get_provider(provider_name)
    except Exception:  # noqa: BLE001 — 插件能力声明可能失败，重载也可能撤销已声明的源
        logger.warning("custom minute provider %s resolution failed", provider_name, exc_info=True)
    return None


def _try_custom_minute(
    symbols: list[str],
    start_time: datetime | None,
    end_time: datetime | None,
    asset_type: AssetType,
    freq: str = "1m",
    on_chunk_done: Callable[[int, int, str], None] | None = None,
    *,
    deadline: float | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> pl.DataFrame | None:
    """返回自定义源的北京墙钟分钟帧。空帧是有效响应，None 表示走原生路由。"""
    if check_cancel is not None:
        check_cancel()
    provider_name = preferences.get_minute_data_provider()
    provider = _resolve_minute_provider(provider_name)
    if provider is None:
        return None
    if deadline is not None and deadline - time.monotonic() <= 0:
        raise SDKCallTimeoutError("自定义分钟源调用前时间预算已耗尽")

    # 包装 on_chunk_done: provider 调 2 参 → 补 seg_label="custom" → 转发上层 3 参；
    # 若守护超时已放弃等待，屏蔽迟到 daemon 线程的回调，并让内部批次循环感知停止。
    import inspect

    from app.data_providers.custom.provider import ProviderDeadlineExceededError

    abandoned = threading.Event()
    wrapped_cb: Callable[[int, int], None] | None = None
    if on_chunk_done is not None:
        def _wrapped_cb(cur: int, total: int) -> None:
            if not abandoned.is_set():
                on_chunk_done(cur, total, "custom")
        wrapped_cb = _wrapped_cb

    def _inner_check_cancel() -> None:
        if abandoned.is_set():
            raise ProviderDeadlineExceededError("自定义分钟源已超时放弃")
        if check_cancel is not None:
            check_cancel()

    extra_kwargs: dict[str, Any] = {}
    if deadline is not None or check_cancel is not None:
        try:
            params = inspect.signature(provider.get_minute).parameters
        except (TypeError, ValueError):
            params = {}
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if deadline is not None and (has_var_kw or "deadline" in params):
            extra_kwargs["deadline"] = deadline
        if has_var_kw or "check_cancel" in params:
            extra_kwargs["check_cancel"] = _inner_check_cancel

    def _call_provider() -> pl.DataFrame:
        return provider.get_minute(
            symbols, start_time=start_time, end_time=end_time,
            asset_type=asset_type, freq=freq, on_chunk_done=wrapped_cb,
            **extra_kwargs,
        )

    try:
        if deadline is not None or check_cancel is not None:
            df = _call_sdk_bounded(_call_provider, deadline=deadline, check_cancel=check_cancel)
        else:
            df = _call_provider()
    except (SDKCallTimeoutError, ProviderDeadlineExceededError) as exc:
        abandoned.set()
        logger.warning(
            "custom minute provider %s timed out within budget, aborting without fallback: %s",
            provider_name, exc,
        )
        raise SDKCallTimeoutError(str(exc)) from exc
    except Exception as e:
        if deadline is not None and deadline - time.monotonic() <= 0:
            abandoned.set()
            logger.warning(
                "custom minute provider %s failed after budget exhausted, aborting without fallback: %s",
                provider_name, e,
            )
            raise SDKCallTimeoutError(f"自定义分钟源异常且时间预算已耗尽: {e}") from e
        logger.warning("custom minute provider %s call failed, falling back to TickFlow: %s",
                       provider_name, e, exc_info=True)
        return None
    finally:
        abandoned.set()
    try:
        # 时区契约守卫: 插件/自定义源帧同样收口为北京墙钟 (CONTRIBUTING §3.3)
        df = _enforce_minute_beijing_wallclock(df, source=provider_name)
    except Exception as e:  # noqa: BLE001 — 第三方分钟帧校验失败拒绝该帧，保持现有路由失败契约
        logger.warning("custom minute provider %s datetime 契约校验失败, falling back to TickFlow: %s",
                       provider_name, e, exc_info=True)
        return None
    return df


def sync_minute_batch(
    symbols: list[str],
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    count: int | None = None,
    batch_size: int | None = None,
    rpm: int | None = None,
    on_chunk_done: Callable[[int, int, str] | None] | None = None,
    segment_trading_days: int = 20,
    on_segment: Callable[[pl.DataFrame], None] | None = None,
    asset_type: AssetType = "stock",
    raw_basis: bool = False,
    timeout_s: float | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> pl.DataFrame:
    """批量拉取多股分钟 K。

    优先使用 start_time / end_time 区间, 确保所有标的覆盖同一时间段。
    count 仅作为 fallback 保留。
    on_chunk_done(current, total) 每个 chunk 完成后回调。

    segment_trading_days: 单段大小 (交易日), 控制每次 SDK 请求覆盖的天数。
        TickFlow count 上限 10000 根/股, 1 天 240 根 → 物理上限 ~41 交易日;
        默认 20 (4800 根, 安全余量足), 范围建议 [5, 30]。
        段越小: 单次内存峰值越低 (适合小内存机器), 但总批数↑ → 限速 sleep↑ → 更慢。
        段越大: 速度越快, 内存峰值越高。
    on_segment: 每个时间段拉完后回调 (传入该段拼接后的 DataFrame)。
        传入时走「流式落盘」: 段内结果累积到 seg_out, 段末 concat 后回调并清空,
        不进入全局 out → 内存峰值从「全量」降到「单段」。适用于 sync_and_persist_minute。
        普通分时采集不传回调，直接取回本次所有分段的结果。
    timeout_s: 可选共享时间预算(秒)。传入时按单一单调时钟截止时间约束自定义源、
        自定义失败回退 TickFlow、限速等待与每批 SDK 调用；耗尽即抛 SDKCallTimeoutError
        止损，不再继续下一批或触发回退。
    """
    if check_cancel is not None:
        check_cancel()
    deadline = (time.monotonic() + timeout_s) if timeout_s is not None else None
    if deadline is not None and deadline - time.monotonic() <= 0:
        raise SDKCallTimeoutError("分钟同步调用前时间预算已耗尽")

    df = _try_custom_minute(
        symbols, start_time=start_time, end_time=end_time,
        asset_type=asset_type, freq="1m", on_chunk_done=on_chunk_done,
        deadline=deadline, check_cancel=check_cancel,
    )
    if df is not None:
        if on_segment and not df.is_empty():
            on_segment(df)
            return pl.DataFrame()
        return df

    if check_cancel is not None:
        check_cancel()
    if deadline is not None and deadline - time.monotonic() <= 0:
        raise SDKCallTimeoutError("分钟同步回退 TickFlow 前时间预算已耗尽")

    tf = get_client()

    # naive 窗口按北京墙钟解释 (同 _as_beijing): /api/kline/minute-batch 以 naive 北京墙钟
    # 构造窗口, 直接交给 _datetime_to_ms 会按服务器本地时区换算, UTC 主机上整体晚 8 小时
    if start_time is not None:
        start_time = _as_beijing(start_time)
    if end_time is not None:
        end_time = _as_beijing(end_time)

    # TickFlow count 上限 10000 根/股, 1 天 240 根 → 单次最多约 41 个交易日。
    # 按 segment_trading_days 交易日分段 (交易日→自然日 ×7/5 换算, 含节假日余量)。
    seg_calendar_days = max(1, int(segment_trading_days * 7 / 5))
    seg_chunk = timedelta(days=seg_calendar_days)
    time_segments: list[tuple[datetime | None, datetime | None]] = []
    if start_time and end_time:
        seg_start = start_time
        while seg_start < end_time:
            seg_end = min(seg_start + seg_chunk, end_time)
            time_segments.append((seg_start, seg_end))
            seg_start = seg_end
    else:
        time_segments = [(None, None)]  # fallback: 用 count 模式

    total_steps = len(time_segments) * len(chunked(symbols, batch_size))
    step = 0
    # 全局累积 (仅 on_segment=None 时使用, 末尾一次性 concat 返回)
    out: list[pl.DataFrame] = []
    # 段内累积: 每段拉完即 flush, 避免全量攒内存 (OOM 根因)
    seg_out: list[pl.DataFrame] = []

    for cur_start, cur_end in time_segments:
        # 当前的日期段描述 (供进度展示)
        if cur_start and cur_end:
            seg_label = f"{cur_start.strftime('%m-%d')}~{cur_end.strftime('%m-%d')}"
        else:
            seg_label = "最新"
        chunks = chunked(symbols, batch_size)
        for chunk in chunks:
            _sleep_between_batches_bounded(
                step, rpm, deadline=deadline, check_cancel=check_cancel,
            )
            step += 1
            try:
                if cur_start and cur_end:
                    raw = _call_sdk_bounded(
                        lambda chunk=chunk, cur_start=cur_start, cur_end=cur_end: tf.klines.batch(
                            chunk, period="1m",
                            start_time=_datetime_to_ms(cur_start),
                            end_time=_datetime_to_ms(cur_end),
                            count=10000,
                            adjust="none" if raw_basis else "forward",
                            as_dataframe=False, show_progress=False,
                        ),
                        deadline=deadline,
                        check_cancel=check_cancel,
                    )
                else:
                    raw = _call_sdk_bounded(
                        lambda chunk=chunk: tf.klines.batch(
                            chunk, period="1m", count=count or 1200,
                            adjust="none" if raw_basis else "forward",
                            as_dataframe=False, show_progress=False,
                        ),
                        deadline=deadline,
                        check_cancel=check_cancel,
                    )
            except SDKCallTimeoutError as e:
                logger.warning("minute batch fetch timed out for %d symbols: %s", len(chunk), e)
                if deadline is not None:
                    raise
                if on_chunk_done:
                    # 心跳: 持续超时时保留进度上报与取消检查点(分钟路径的成功
                    # 分支才回调, 这里补齐失败分支), 防僵尸线程滞留独占槽。
                    on_chunk_done(step, total_steps, seg_label)
                continue
            except Exception as e:  # noqa: BLE001
                logger.warning("minute batch fetch failed for %d symbols: %s", len(chunk), e)
                if on_chunk_done:
                    on_chunk_done(step, total_steps, seg_label)
                continue

            seg = _normalize_minute(_compact_klines_to_df(raw))
            if not seg.is_empty():
                seg_out.append(seg)

            if on_chunk_done:
                on_chunk_done(step, total_steps, seg_label)

        # 段末 flush: 流式落盘回调 或 并入全局 out
        if seg_out:
            if on_segment:
                on_segment(pl.concat(seg_out, how="diagonal_relaxed"))
            else:
                out.extend(seg_out)
            seg_out = []

    if not out:
        return pl.DataFrame()
    return pl.concat(out, how="diagonal_relaxed")


def intraday_monitor_support(capset: CapabilitySet | None) -> dict[str, object]:
    """返回分时信号监控可用的数据能力和单轮标的上限。"""
    provider_name = preferences.get_minute_data_provider()
    if _resolve_minute_provider(provider_name) is not None:
        return {
            "available": True, "source": "custom_minute", "max_symbols": 100,
            "reason": "使用已配置的分钟数据插件",
        }
    if capset is None:
        return {
            "available": False, "source": None, "max_symbols": 0,
            "reason": "需要分钟 K 或日内分时数据权限",
        }
    for cap, source in (
        (Cap.INTRADAY_BATCH, "intraday_batch"),
        (Cap.KLINE_MINUTE_BATCH, "minute_batch"),
    ):
        if capset.has(cap):
            limits = capset.limits(cap)
            return {
                "available": True, "source": source,
                "max_symbols": max(1, int(limits.batch or 100)) if limits else 100,
                "reason": "日内分时数据可用" if cap == Cap.INTRADAY_BATCH else "分钟 K 数据可用",
            }
    for cap, source in (
        (Cap.INTRADAY, "intraday_single"),
        (Cap.KLINE_MINUTE_BY_SYMBOL, "minute_single"),
    ):
        if capset.has(cap):
            return {
                "available": True, "source": source, "max_symbols": 1,
                "reason": "当前权限仅支持单标的分时监控",
            }
    return {
        "available": False, "source": None, "max_symbols": 0,
        "reason": "需要分钟 K 或日内分时数据权限",
    }


def fetch_intraday_monitor_batch(
    symbols: list[str], capset: CapabilitySet | None, *, now: datetime | None = None,
) -> pl.DataFrame:
    """按当前能力获取分时信号所需的当日分钟数据，不落盘。"""
    if not symbols:
        return pl.DataFrame()
    support = intraday_monitor_support(capset)
    if not support["available"] or len(symbols) > int(support["max_symbols"]):
        return pl.DataFrame()

    now = now or cn_now()
    start_time = now.replace(hour=9, minute=25, second=0, microsecond=0)
    source = support["source"]
    if source in {"custom_minute", "minute_batch"}:
        limits = capset.limits(Cap.KLINE_MINUTE_BATCH) if capset and capset.has(Cap.KLINE_MINUTE_BATCH) else None
        return sync_minute_batch(
            symbols, start_time=start_time, end_time=now,
            batch_size=limits.batch if limits else None,
            rpm=limits.rpm if limits else None,
        )

    tf = get_client()
    frames: list[pl.DataFrame] = []
    try:
        if source == "intraday_batch":
            limits = capset.limits(Cap.INTRADAY_BATCH) if capset else None
            raw = tf.klines.intraday_batch(
                symbols, count=300, as_dataframe=False, show_progress=False,
                batch_size=limits.batch if limits and limits.batch else 100,
            )
            df = _normalize_minute(_compact_klines_to_df(raw))
        elif source == "intraday_single":
            raw = tf.klines.intraday(symbols[0], count=300, as_dataframe=False)
            df = _normalize_minute(_compact_klines_to_df(raw, default_symbol=symbols[0]))
        elif source == "minute_single":
            raw = tf.klines.get(symbols[0], period="1m", count=300, as_dataframe=False)
            df = _normalize_minute(_compact_klines_to_df(raw, default_symbol=symbols[0]))
        else:
            df = pl.DataFrame()
        if not df.is_empty():
            frames.append(df)
    except Exception as e:  # noqa: BLE001
        logger.warning("intraday monitor fetch failed (%s, %d symbols): %s", source, len(symbols), e)
        return pl.DataFrame()
    return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()


def fetch_intraday_full_market_burst(
    symbols: list[str],
    capset: CapabilitySet | None,
    *,
    count: int = 300,
) -> tuple[pl.DataFrame, int, bool]:
    """全市场当日分钟K并发脉冲拉取 (盘中增量刷新专用, 不落盘)。

    与 fetch_intraday_monitor_batch 的区别:
    - 监控路径每轮只拉少量标的 (≤ batch 上限, 单请求);
      本函数按 batch_size 把全市场切块后用线程池一次全部打出
      (5546/200 = 28 并发), 配合 >=60s 的固定轮节奏, 任何 60s
      滑动窗口至多一个脉冲 (28 < 48 安全 rpm)。
    - 单块失败不拖垮整轮: 成功块照常返回落盘; 失败块立即单独重试一次,
      仍失败则跳过该块 (本函数每轮拉全天, 下一轮天然自愈)。失败块过多
      (>4, 系统性故障/限流风暴) 时跳过重试, 避免向已过载的服务端加压。

    限流口径: 只用 intraday.batch 独立池 (Cap.INTRADAY_BATCH, Expert 专有),
    不与 kline.minute.batch (盘后分钟同步) 共享配额。
    返回 (当日全市场分钟K, 请求数, 所有分块请求是否成功)。部分失败仍返回成功帧，
    调用方必须保留修复状态，不能仅凭非空数据进入增量模式。
    """
    if not symbols:
        return (pl.DataFrame(), 0, False)
    limits = capset.limits(Cap.INTRADAY_BATCH) if capset and capset.has(Cap.INTRADAY_BATCH) else None
    batch_size = max(1, int(limits.batch) if limits and limits.batch else 200)
    chunks = list(chunked(symbols, batch_size))
    if not chunks:
        return (pl.DataFrame(), 0, False)

    from concurrent.futures import ThreadPoolExecutor

    tf = get_client()

    def _fetch(chunk: list[str]) -> tuple[list[pl.DataFrame], Exception | None]:
        # 单块独立容错: 异常作为返回值上交而不是抛出, 避免一个块把整轮
        # 已成功的数据一起拖垮 (pool.map 迭代中抛异常会废弃全部已收 frames)
        try:
            raw = tf.klines.intraday_batch(
                chunk, count=count, as_dataframe=False, show_progress=False,
                batch_size=len(chunk),
            )
            seg = _normalize_minute(_compact_klines_to_df(raw))
            return ([seg] if not seg.is_empty() else [], None)
        except Exception as e:  # noqa: BLE001 — 分块错误作为返回值上交，由聚合层决定重试与失败统计
            logger.debug("intraday burst 分块请求失败", exc_info=True)
            return ([], e)

    frames: list[pl.DataFrame] = []
    failed: list[list[str]] = []
    with ThreadPoolExecutor(max_workers=min(len(chunks), 32)) as pool:
        for chunk, (sub, err) in zip(chunks, pool.map(_fetch, chunks), strict=True):
            if err is not None:
                failed.append(chunk)
            else:
                frames.extend(sub)

    requests = len(chunks)
    complete = True
    if failed:
        if len(failed) > 4:
            complete = False
            missed = sum(len(chunk) for chunk in failed)
            logger.warning(
                "intraday burst: %d/%d chunks failed (%d symbols), systemic — skip retry, next round re-pulls full day",
                len(failed), len(chunks), missed,
            )
        else:
            logger.warning("intraday burst: %d/%d chunks failed, retrying once", len(failed), len(chunks))
            for chunk in failed:
                sub, err = _fetch(chunk)
                requests += 1
                if err is None:
                    frames.extend(sub)
                else:
                    complete = False
                    logger.warning(
                        "intraday burst: chunk retry still failed, skip %d symbols this round: %s",
                        len(chunk), err,
                    )
    if not frames:
        return (pl.DataFrame(), requests, complete)
    return (pl.concat(frames, how="diagonal_relaxed"), requests, complete)


def fetch_intraday_universe_increment(
    universe: str = "CN_Equity_A",
    *,
    count: int = 3,
) -> tuple[pl.DataFrame, int]:
    """全市场当日分钟K增量拉取 (盘中稳态轮专用, 不落盘)。

    /v1/klines/intraday/universe: 传 universe ID 一次请求返回全市场每只标的
    最新 count 根分钟K (服务端实测上限 3 根/标的), 替代稳态场景下 28 块并发
    的 intraday.batch 脉冲 (请求量 28→1, 传输量 ~40 倍降)。缺口回补
    (冷启动/长时间断档/全天修复) 仍走 fetch_intraday_full_market_burst。
    返回 (增量分钟K, 请求数); 拉取失败返回空 df 由调用方按失败轮处理。

    as_dataframe=False: raw 的 CompactKlineData 已按列组织 (字段→数组),
    直接用列数组建 polars 帧 — 无 pandas 中转、无逐行转换、无 _resolve_names
    名称解析, 全市场单轮本地转换 ~1.1s → ~0.1s。时区/dtype/列序契约
    复用 _normalize_minute (timestamp→北京墙钟 datetime, 输出 canonical 8 列)。
    """
    tf = get_client()
    try:
        raw = tf.klines.intraday_universe(universe, count=count, as_dataframe=False)
    except Exception as e:  # noqa: BLE001 — 增量接口失败返回无本轮数据，不污染已有分钟分区
        logger.warning("intraday universe fetch failed (%s): %s", universe, e, exc_info=True)
        return (pl.DataFrame(), 0)
    seg = _compact_klines_to_df(raw)
    if seg.is_empty():
        return (pl.DataFrame(), 0)
    return (_normalize_minute(seg), 1)


def _resolve_full_minute_provider(
    provider_name: str,
) -> tuple[object | None, bool, str | None]:
    """解析全量分钟生效的自定义源。返回 (provider, should_use_tickflow, error_msg):

    - provider_name == "tickflow" / 未配 full_minute dataset → (None, True, None)
    - resolver 异常 (registry 损坏 / 插件失效 / 源不存在) → (None, True, str(e))
    - 成功 → (provider, False, None)

    """
    if provider_name == "tickflow":
        return (None, True, None)
    from app.data_providers import custom as custom_sources
    try:
        if not custom_sources.provider_has_dataset(provider_name, "full_minute"):
            return (None, True, None)
        provider = custom_sources.get_provider(provider_name)
        return (provider, False, None)
    except Exception as e:  # noqa: BLE001
        return (None, True, str(e))


def fetch_intraday_custom_batch(
    provider: object,
    provider_name: str,
    symbols: list[str],
) -> tuple[pl.DataFrame, int]:
    """自定义源全量分钟修复轮: 当日窗口全市场批量拉取 (不落盘)。

    provider 契约 (见 docs/plugin-development.md):
    - get_intraday_batch(symbols, count, asset_type) 优先 — 源自管批量端点;
    - 未实现则回退 get_minute(symbols, 当日窗口) — 复用逐标的分钟K机制,
      请求数按 chunk 回调统计。
    帧统一过北京墙钟守卫 (与 _try_custom_minute 同纪律)。
    返回 (当日分钟K, 请求数); 失败返回空 df 由调用方按空轮处理。
    """
    try:
        method = getattr(provider, "get_intraday_batch", None)
        if callable(method):
            df = method(symbols)
            requests = 1
        else:
            counted = {"requests": 0}

            def _count_requests(cur: int, total: int) -> None:
                counted["requests"] = max(counted["requests"], int(total))

            end = cn_now()
            start = end.replace(hour=0, minute=0, second=0, microsecond=0)
            df = provider.get_minute(
                symbols, start_time=start, end_time=end,
                asset_type="stock", freq="1m", on_chunk_done=_count_requests,
            )
            requests = counted["requests"]
    except Exception as e:  # noqa: BLE001
        logger.warning("custom full_minute batch via %s failed: %s", provider_name, e)
        return (pl.DataFrame(), 0)
    try:
        df = _enforce_minute_beijing_wallclock(df, source=provider_name)
    except Exception as e:  # noqa: BLE001
        logger.warning("custom full_minute datetime 契约校验失败 (%s): %s", provider_name, e)
        return (pl.DataFrame(), 0)
    return (df, max(requests, 1))


def fetch_intraday_custom_latest(
    provider: object,
    provider_name: str,
    *,
    count: int = 3,
) -> tuple[pl.DataFrame, int] | None:
    """自定义源全量分钟稳态增量轮 (不落盘)。

    provider 可选实现 get_intraday_latest(symbols=None, count) → 每只标的最新
    count 根分钟K, 尽量单请求/低请求量 (TickFlow 的 intraday.universe 同义)。
    未实现返回 None — 调用方降级为仅修复轮模式。失败返回 (空 df, 0) 按空轮处理。
    """
    method = getattr(provider, "get_intraday_latest", None)
    if not callable(method):
        return None
    try:
        df = method(count=count)
    except Exception as e:  # noqa: BLE001
        logger.warning("custom full_minute latest via %s failed: %s", provider_name, e)
        return (pl.DataFrame(), 0)
    try:
        df = _enforce_minute_beijing_wallclock(df, source=provider_name)
    except Exception as e:  # noqa: BLE001
        logger.warning("custom full_minute datetime 契约校验失败 (%s): %s", provider_name, e)
        return (pl.DataFrame(), 0)
    return (df, 1)


def _as_beijing(d: datetime) -> datetime:
    """落盘的分钟 datetime 是北京墙钟 naive, 带上北京时区再交给取数窗口。

    naive 值经 _datetime_to_ms 会被 .timestamp() 按服务器本地时区解释, 与同
    窗口另一端的服务器本地时间混用后整体错位 (UTC 容器上错 8 小时)。
    """
    return d if d.tzinfo is not None else d.replace(tzinfo=CN_TZ)


def minute_session_covered(frame: pl.DataFrame, symbol: str, day: date, until: datetime) -> bool:
    """单股当日已结束或正在进行的时段必须覆盖首尾，兼容分钟起点和终点时间戳。"""
    if frame.is_empty():
        return False
    minutes = frame.filter(
        (pl.col("symbol") == symbol) & (pl.col("datetime").dt.date() == day)
    )["datetime"].dt.time()
    cutoff = until.time() if until.date() == day else clock_time(15)
    for start, end in ((clock_time(9, 30), clock_time(11, 30)), (clock_time(13), clock_time(15))):
        if cutoff <= start:
            break
        stop = min(end, cutoff)
        segment = minutes.filter(minutes.is_between(start, stop))
        first, last = segment.min(), segment.max()
        if first is None or last is None:
            return False
        if first > clock_time(start.hour, start.minute + 1):
            return False
        latest_expected = datetime.combine(day, stop).replace(second=0, microsecond=0) - timedelta(minutes=1)
        if last < latest_expected.time():
            return False
    return cutoff > clock_time(9, 30)


def _latest_minute_datetime(repo: KlineRepository) -> datetime | None:
    """本地分钟 K 数据的最新时间 (北京时区)。"""
    try:
        res = repo.execute_one("SELECT max(datetime) FROM kline_minute")
        if res and res[0]:
            d = res[0]
            if isinstance(d, datetime):
                return _as_beijing(d)
            return _as_beijing(datetime.fromisoformat(str(d)))
    except Exception:  # noqa: BLE001
        pass
    return None


def _earliest_minute_datetime(repo: KlineRepository) -> datetime | None:
    """本地分钟 K 数据的最早时间 (北京时区, 用于向前扩展的起点)。"""
    try:
        res = repo.execute_one("SELECT min(datetime) FROM kline_minute")
        if res and res[0]:
            d = res[0]
            if isinstance(d, datetime):
                return _as_beijing(d)
            return _as_beijing(datetime.fromisoformat(str(d)))
    except Exception:  # noqa: BLE001
        pass
    return None


def _cleanup_null_datetime_minute(repo: KlineRepository) -> None:
    """检测并清除 datetime 全为 null 的旧版分钟 K 数据(迁移用)。"""
    minute_dir = repo.store.data_dir / "kline_minute"
    if not minute_dir.exists():
        return
    try:
        row = repo.execute_one(
            "SELECT count(*) AS total, count(datetime) AS non_null FROM kline_minute"
        )
        if row and row[0] > 0 and (row[1] is None or row[1] == 0):
            # 全部 datetime 为 null — 清除所有分钟 K parquet
            n = 0
            for f in minute_dir.rglob("*.parquet"):
                f.unlink()
                n += 1
            logger.info("cleaned %d corrupted minute-K parquet files (null datetime)", n)
    except Exception as e:  # noqa: BLE001
        logger.debug("minute cleanup check failed: %s", e)


def _migrate_symbol_to_date_partition(repo: KlineRepository) -> None:
    """将旧版 symbol= 分区迁移为 date= 分区。迁移完成后删除旧目录。"""
    minute_dir = repo.store.data_dir / "kline_minute"
    if not minute_dir.exists():
        return

    old_dirs = [d for d in minute_dir.iterdir() if d.is_dir() and d.name.startswith("symbol=")]
    if not old_dirs:
        return

    logger.info("migrating %d symbol-partitioned minute-K dirs to date partition…", len(old_dirs))

    all_frames: list[pl.DataFrame] = []
    for sym_dir in old_dirs:
        for pq in sym_dir.glob("*.parquet"):
            try:
                df = pl.read_parquet(pq)
                if "datetime" in df.columns:
                    df = df.filter(pl.col("datetime").is_not_null())
                if not df.is_empty():
                    all_frames.append(df)
            except Exception:  # noqa: BLE001
                pass

    if not all_frames:
        # 数据全部不可用，直接删旧目录
        for d in old_dirs:
            d.mkdir(parents=True, exist_ok=True)
            for f in d.rglob("*"):
                if f.is_file():
                    f.unlink()
            d.rmdir()
        return

    combined = pl.concat(all_frames, how="diagonal_relaxed")
    combined = combined.unique(subset=["symbol", "datetime"], keep="last")

    # 按日期写新分区
    combined = combined.with_columns(pl.col("datetime").dt.date().alias("_trade_date"))
    for day_df in combined.partition_by("_trade_date"):
        trade_date = day_df["_trade_date"][0]
        out = minute_dir / f"date={trade_date}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        day_df = day_df.drop("_trade_date").sort("symbol", "datetime")
        _atomic_write_parquet(day_df, out)

    # 删旧目录
    for d in old_dirs:
        for f in d.rglob("*"):
            if f.is_file():
                f.unlink()
        # 移除空目录
        with suppress(OSError):
            d.rmdir()

    logger.info("minute-K migration done: %d rows migrated", combined.height)


def sync_and_persist_minute(
    symbols: list[str],
    repo: KlineRepository,
    capset: CapabilitySet,
    days: int = 5,
    on_chunk_done: Callable[[int, int, str], None] | None = None,
    extend_backward: bool = False,
    force_full_days: bool = False,
    on_persist: Callable[[int], None] | None = None,
) -> int:
    """同步分钟 K 并存到 Parquet。返回写入行数。

    存储口径由基准标记决定 (services/minute_adjust): 存量未迁移 → SDK adjust=qfq
    前复权 (旧行为); 已迁移 → adjust='none' 原始价落盘, 复权读取时投影。
    使用 start_time / end_time 区间拉取, 确保所有标的覆盖同一时间段。
    on_chunk_done(current, total) 每个 chunk 完成后回调。
    普通同步首次回溯 days 自然日，已有数据回补最新数据日，再更新到现在。
    extend_backward=True 或 force_full_days=True 的窗口按 days 个交易日估算，
    使用自然日区间拉取，不保证精确交易日数量；单标的手动采集走 ordinary_minute。
    """
    if not symbols:
        return 0
    minute_provider = preferences.get_minute_data_provider()
    minute_is_custom = _resolve_minute_provider(minute_provider) is not None
    if not minute_is_custom and not capset.has(Cap.KLINE_MINUTE_BATCH):
        return 0

    # 迁移:旧版 _normalize_minute 未转换 timestamp→datetime,导致全部 datetime 为 null
    # 检测到后直接清除(这些数据无法使用)
    _cleanup_null_datetime_minute(repo)

    # 迁移:旧版按 symbol= 分区转为 date= 分区
    _migrate_symbol_to_date_partition(repo)

    # 窗口两端统一为北京时区: 起止点会与本地分钟 K 的北京墙钟混用, 用服务器
    # 本地时间会让窗口整体错位 (UTC 容器上起点晚于终点, 增量补拉一个请求都发不出)。
    now = cn_now()

    if extend_backward:
        # 向前扩展模式: 从本地最早数据往前补, 叠加已有数据避免缺口。
        earliest_dt = _earliest_minute_datetime(repo)
        # 按交易日换算自然日 (7/5 系数)。>41 交易日时 +10 天余量覆盖节假日。
        # (分段由 sync_minute_batch 的 segment_trading_days 控制, 与此处的区间天数独立。)
        calendar_days = int(days * 7 / 5) + (10 if days > 41 else 0)
        if earliest_dt:
            end_time = earliest_dt
            start_time = end_time - timedelta(days=calendar_days)
        else:
            # 本地无数据 → 从今天往前拉
            start_time = now - timedelta(days=calendar_days)
            end_time = now
    else:
        # 默认模式: 首次回溯 N 天；已有数据时重采最新数据日，再补到现在。
        # force_full_days=True: 按交易日数估算回溯窗口，不走增量。
        last_dt = _latest_minute_datetime(repo)
        if force_full_days:
            # 按交易日换算自然日 (7/5 系数), 确保覆盖足够交易日
            calendar_days = int(days * 7 / 5) + 5
            start_time = now - timedelta(days=calendar_days)
        elif last_dt:
            # 单股补采与全市场同步共用分钟分区；某股最新时间不能证明其他
            # 股票已有当天历史。至少重叠最新数据日，避免只拉到尾盘几根。
            start_time = last_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            start_time = now - timedelta(days=days)
        end_time = now

    # 历史窗口首日从开盘前开始，不能继承手动点击或上次落盘的盘中时刻。
    start_time = start_time.replace(hour=0, minute=0, second=0, microsecond=0)

    limit = resolve_limit(
        capset,
        Cap.KLINE_MINUTE_BATCH,
        default_batch=100,
        default_rpm=30,
        default_rpm_when_unset=False,
    )

    # 流式落盘: 每段拉完立即写盘, 内存峰值 = 单段 (而非全量)。
    # 全量攒内存曾导致 1 年全市场分钟 K OOM 卡死 (3 亿行 / 数十 GB)。
    minute_dir = repo.store.data_dir / "kline_minute"
    written_box = [0]  # list 闭包, 绕过 Python 闭包外层赋值

    def _persist(seg_df: pl.DataFrame) -> None:
        # 单股自动补齐可能与另一个补齐请求同时写同一日期分区。Windows 不允许
        # 替换仍被另一写入占用的临时文件,因此读-改-写必须复用仓库写锁。
        with repo._write_lock:
            written_box[0] += _write_minute_partition(seg_df, minute_dir, on_persist=on_persist)

    segment_days = preferences.get_minute_sync_segment_days()
    sync_minute_batch(
        symbols, start_time=start_time, end_time=end_time,
        batch_size=limit.batch, rpm=limit.rpm,
        on_chunk_done=on_chunk_done,
        segment_trading_days=segment_days,
        on_segment=_persist,
        asset_type="stock",
        raw_basis=minute_adjust.minute_basis_is_raw(repo.store.data_dir),
    )

    if written_box[0] == 0:
        return 0
    written = written_box[0]

    # 刷新视图
    try:
        d = repo.store.data_dir.as_posix()
        repo.db.execute(
            f"""CREATE OR REPLACE VIEW kline_minute AS
                SELECT * FROM read_parquet('{d}/kline_minute/**/*.parquet', union_by_name=true)"""
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("refresh kline_minute view failed: %s", e)

    logger.info("minute K synced: %d rows (%d symbols)", written, len(symbols))
    return written
