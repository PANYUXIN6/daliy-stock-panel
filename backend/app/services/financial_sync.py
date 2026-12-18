"""财务数据存储、取数与候选核验辅助（采集编排由 financial_demand 执行）。"""
from __future__ import annotations

import inspect
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import polars as pl

from app.data_providers.base import ProviderFinancialDataUnavailableError, ProviderRateLimitError
from app.services.financial_versions import read_versions, record_versions
from app.services.fs_utils import atomic_write_parquet
from app.tickflow.capabilities import Cap, CapabilitySet

logger = logging.getLogger(__name__)

# 每个 API 请求最多 100 个标的
_BATCH_SIZE = 100

# 财务报表 + 历史股本表
FINANCIAL_TABLES = ("balance_sheet", "cash_flow", "metrics", "income", "shares")
_RATE_LIMIT_COOLDOWN_S = 600
# 按需任务与候选股核验共享提交锁，网络请求始终在锁外。
financial_write_lock = threading.RLock()


# ================================================================
# 同步辅助函数
# ================================================================


def _financial_is_custom() -> bool:
    """当前财务数据源是否走 custom (用于绕过 TickFlow Expert 套餐门槛)。"""
    from app.services import preferences
    provider = preferences.get_financial_provider()
    if provider == "tickflow":
        return False
    from app.data_providers import custom as custom_sources
    return custom_sources.provider_has_dataset(provider, "financial")


def _fetch_table(
    table: str,
    symbols: list[str],
    capset: CapabilitySet,
    latest_only: bool = True,
    on_progress=None,
    *, cancel_event: threading.Event | None = None,
    start_date: date | None = None, end_date: date | None = None,
) -> pl.DataFrame:
    """通过当前财务数据源拉取一张标准化财务表。"""
    if on_progress:
        on_progress(0, 1)
    is_custom = _financial_is_custom()
    if not is_custom and not capset.has(Cap.FINANCIAL):
        logger.info("sync_%s skipped: no FINANCIAL capability", table)
        return pl.DataFrame()
    if not symbols:
        logger.warning("sync_%s skipped: no symbols", table)
        return pl.DataFrame()

    # 自定义数据源分流
    if is_custom:
        from app.data_providers import custom as custom_sources
        from app.services import preferences

        try:
            source = preferences.get_financial_provider()
            provider = custom_sources.get_provider(source)
            parameters = inspect.signature(provider.get_financials).parameters
            cancel_kwargs = ({"cancel_event": cancel_event}
                             if cancel_event is not None and "cancel_event" in parameters else {})
            if "start_date" in parameters and "end_date" in parameters and start_date is not None:
                cancel_kwargs.update(start_date=start_date, end_date=end_date)
            if "on_chunk_done" in parameters:
                # 支持原生进度的源自行控频；旧插件仍按原有 100 股批次调用。
                df = provider.get_financials(table, symbols, latest_only=latest_only,
                                            on_chunk_done=on_progress, **cancel_kwargs)
            else:
                frames: list[pl.DataFrame] = []
                total_batches = (len(symbols) + _BATCH_SIZE - 1) // _BATCH_SIZE
                for i in range(0, len(symbols), _BATCH_SIZE):
                    batch_num = i // _BATCH_SIZE + 1
                    if on_progress:
                        on_progress(batch_num - 1, total_batches)
                    frame = provider.get_financials(table, symbols[i:i + _BATCH_SIZE],
                                                   latest_only=latest_only, **cancel_kwargs)
                    if not frame.is_empty() and "symbol" in frame.columns:
                        frames.append(frame)
                    if on_progress:
                        on_progress(batch_num, total_batches)
                df = pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()
        except ProviderFinancialDataUnavailableError as exc:
            if not exc.data.is_empty():
                exc.data = exc.data.with_columns(pl.lit(source).alias("source"))
            raise
        except ProviderRateLimitError:
            raise
        except Exception as e:
            logger.warning("sync_%s custom provider failed: %s", table, e)
            raise
        if df.is_empty() or "symbol" not in df.columns:
            return pl.DataFrame()
        return df.with_columns(pl.lit(source).alias("source"))

    from app.tickflow.client import get_client
    tf = get_client()

    # 分批拉取
    api_method = {
        "metrics": tf.financials.metrics,
        "income": tf.financials.income,
        "balance_sheet": tf.financials.balance_sheet,
        "cash_flow": tf.financials.cash_flow,
        "shares": getattr(tf.financials, "shares", None),
    }[table]
    if api_method is None:
        logger.warning("sync_shares skipped: current TickFlow SDK does not support shares")
        return pl.DataFrame()

    all_records: list[dict] = []
    errors: list[Exception] = []
    total_batches = (len(symbols) + _BATCH_SIZE - 1) // _BATCH_SIZE

    for i in range(0, len(symbols), _BATCH_SIZE):
        chunk = symbols[i : i + _BATCH_SIZE]
        batch_num = i // _BATCH_SIZE + 1
        if on_progress:
            on_progress(batch_num - 1, total_batches)
        try:
            range_kwargs = ({"start_date": start_date.isoformat(), "end_date": end_date.isoformat()}
                            if start_date is not None and end_date is not None else {})
            data = api_method(chunk, latest=latest_only, **range_kwargs)
            # data 格式: { "600519.SH": [record, ...], ... }
            if isinstance(data, dict):
                for sym, records in data.items():
                    if isinstance(records, list):
                        for rec in records:
                            if isinstance(rec, dict):
                                rec["symbol"] = sym
                                all_records.append(rec)
            logger.debug("sync_%s batch %d/%d: %d records", table, batch_num, total_batches, len(data) if isinstance(data, dict) else 0)
        except Exception as e:  # noqa: BLE001 — SDK 单批错误汇总给后续失败判定，保留其他批次的成功结果
            logger.warning("sync_%s batch %d/%d failed: %s", table, batch_num, total_batches, e, exc_info=True)
            errors.append(e)

    if on_progress:
        on_progress(total_batches, total_batches)
    if not all_records:
        if errors:
            raise errors[0]
        return pl.DataFrame()

    df = pl.DataFrame(all_records, infer_schema_length=None)
    if df.is_empty() or "symbol" not in df.columns:
        return pl.DataFrame()
    return df.with_columns(pl.lit("tickflow").alias("source"))


def _write_table(table: str, df: pl.DataFrame, data_dir: Path, *, publish: bool = True) -> int:
    if df.is_empty() or "symbol" not in df.columns:
        return 0

    # 写入 Parquet (全量覆盖)
    out_dir = data_dir / "financials" / table
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "part.parquet"
    atomic_write_parquet(df, out_file)
    from app.services.shared_runtime import publish_data_update

    if publish:
        publish_data_update(data_dir, ["financials"])

    logger.info("sync_%s done: %d records written", table, len(df))
    return len(df)


def _record_table(table: str, frame: pl.DataFrame, data_dir: Path) -> pl.DataFrame:
    from app.services import preferences

    if frame.is_empty():
        return frame
    # 取数后路由配置可能已变化，版本归属以实际执行请求的源为准。
    sources = frame["source"].drop_nulls().unique().to_list() if "source" in frame.columns else []
    if len(sources) > 1:
        raise ValueError("同一财务采集不能混合多个数据源")
    source = sources[0] if sources else preferences.get_financial_provider()
    return record_versions(data_dir, table, frame, source, datetime.now(UTC))


def _merge_report_history(*frames: pl.DataFrame) -> pl.DataFrame:
    """浏览表每期取完整最新记录，不再跨版本或数据源逐列拼接。"""
    valid = [
        frame
        for frame in frames
        if not frame.is_empty() and {"symbol", "period_end"} <= set(frame.columns)
    ]
    if not valid:
        return pl.DataFrame()
    merged = (
        pl.concat(valid, how="diagonal_relaxed")
        .filter(pl.col("symbol").is_not_null() & pl.col("period_end").is_not_null())
    )
    keys = ["symbol", "period_end"]
    if "disclosure_type" in merged.columns:
        # 历史浏览表未标注类型，但该五表契约属于正式财务数据。
        merged = merged.with_columns(pl.col("disclosure_type").fill_null("formal"))
        keys.append("disclosure_type")
    sort_keys = keys + (
        ["announce_date"] if "announce_date" in merged.columns else []
    )
    if "observed_at" in merged.columns:
        sort_keys = [*keys, "observed_at"]
    merged = merged.sort(sort_keys, nulls_last=False)
    return merged.unique(subset=keys, keep="last", maintain_order=True).sort(keys)


def _financial_batch_policy() -> tuple[str, int, int] | None:
    """仅声明可分批保存的源启用恢复，旧插件保持整表提交契约。"""
    if not _financial_is_custom():
        return None
    from app.data_providers import custom as sources
    from app.services import preferences

    source = preferences.get_financial_provider()
    provider = sources.get_provider(source)
    size = getattr(provider, "financial_sync_batch_size", 0)
    periods = getattr(provider, "financial_history_periods", 0)
    return (source, int(size), int(periods)) if size > 0 else None


def wait_financial_rate_limit(attempt: int, on_wait, cancel_event=None) -> bool:
    """有恢复能力的后台任务冷却后续跑；客户端本身不重试限流响应。"""
    if _financial_batch_policy() is None:
        return False
    from app.services.pipeline_jobs import JobCancelledError

    seconds = min(_RATE_LIMIT_COOLDOWN_S * 2 ** min(attempt - 1, 2), 1800)
    deadline = time.monotonic() + seconds
    while True:
        remaining = max(0, int(deadline - time.monotonic()))
        on_wait(remaining)
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("financial")
        if remaining == 0:
            return True
        if cancel_event is not None:
            cancel_event.wait(min(30, remaining))
        else:
            time.sleep(min(30, remaining))


def sync_candidate_income(
    symbols: list[str], data_dir: Path, capset: CapabilitySet, on_progress=None,
    *, cancel_event: threading.Event | None = None,
    before_write: Callable[[], None] | None = None,
) -> dict:
    """在采集任务唯一写入槽内更新候选股，不改全市场断点或同步完成时间。

    逐股保存完整利润表窗口；单股取数失败仍继续其他候选。版本时间由既有
    record_versions 确定，不能把本次才观察到的记录提前至缺口形成日。
    before_write 在版本与浏览表分别写入前复核延迟操作的授权。
    """
    from app.services import preferences
    from app.services.pipeline_jobs import JobCancelledError

    if preferences.get_financial_provider() != "fuyao" or not _financial_is_custom():
        raise ValueError("候选股利润核验需要启用可用的扶摇财务数据源")
    symbols = list(dict.fromkeys(symbol.strip() for symbol in symbols if symbol.strip()))
    total = len(symbols)
    result = {"requested": total, "updated_symbols": [], "errors": {}}
    if not symbols:
        return result

    def progress(done):
        if on_progress:
            on_progress(done, total)
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("financial_candidates")

    progress(0)
    # 与页面单股获取及其他任务共用按股按表单飞，不修改全市场断点。
    from app.services.financial_demand import fetch_stock
    path = data_dir / "financials" / "income" / "part.parquet"
    if path.exists():
        pl.read_parquet(path)
    read_versions(data_dir, "income")
    for index, symbol in enumerate(symbols):
        attempts = 0
        while True:
            progress(index)
            if preferences.get_financial_provider() != "fuyao" or not _financial_is_custom():
                raise ValueError("财务数据源已改变，停止候选股利润核验")
            try:
                fetch_stock(data_dir, capset, symbol, "income", before_write=before_write,
                            cancel_event=cancel_event)
            except ProviderRateLimitError:
                attempts += 1
                if wait_financial_rate_limit(attempts, lambda _, done=index: progress(done), cancel_event):
                    continue
                result["errors"][symbol] = "利润表接口限流，本次未完成核验"
            except JobCancelledError:
                raise
            except PermissionError:
                raise
            except Exception as exc:  # noqa: BLE001 — 单股失败留痕，继续其他候选
                progress(index)
                result["errors"][symbol] = f"利润表获取失败：{exc}"
            else:
                result["updated_symbols"].append(symbol)
            break
        progress(index + 1)
    return result


def get_financial_df(data_dir: Path, table: str) -> pl.DataFrame:
    """读取本地财务 Parquet。"""
    path = data_dir / "financials" / table / "part.parquet"
    if not path.exists():
        return pl.DataFrame()
    try:
        return pl.read_parquet(path)
    except (OSError, pl.exceptions.PolarsError) as e:
        logger.warning("读取 financials/%s 失败: %s", table, e, exc_info=True)
        return pl.DataFrame()
