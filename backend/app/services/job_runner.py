"""后台数据任务编排 — 单飞、重任务槽、行情暂停、缓存刷新与同步调度包装。

服务层与 API 层统一经本模块提交重任务，避免 `services -> api` 分层反转。
"""
from __future__ import annotations

import asyncio
import concurrent.futures as _cf
import contextvars
import inspect
import logging
from collections.abc import Callable

from fastapi import HTTPException

from app.services import collection_status, pipeline_jobs
from app.services.pipeline_jobs import (
    JobBusyError,
    JobCancelledError,
)

# 长时间任务专用线程池（隔离于 FastAPI 默认线程池，防止阻塞请求处理）
_long_task_executor = _cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="long-task")

logger = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()
_storage_cache_invalidator: Callable[[], None] | None = None
_on_index_minute_repaired: contextvars.ContextVar[Callable[[], None] | None] = (
    contextvars.ContextVar("on_index_minute_repaired", default=None)
)


def mark_index_minute_repaired() -> None:
    """通知当前管道任务本轮已落盘修复至少 1 组核心指数分钟，确保退出刷新发布 minute。"""
    cb = _on_index_minute_repaired.get()
    if cb is not None:
        cb()


def register_storage_cache_invalidator(fn: Callable[[], None]) -> None:
    """由 API 层注册存储状态缓存失效回调，避免服务层反向依赖 app.api。"""
    global _storage_cache_invalidator
    _storage_cache_invalidator = fn


def _invalidate_storage_cache() -> None:
    if _storage_cache_invalidator is not None:
        _storage_cache_invalidator()


def _refresh_cache_silent(repo) -> None:
    """刷新仓库缓存但抑制回调通知，由调用方统一发布 quotes.zip 与 data_updated。"""
    if "notify" in inspect.signature(repo.refresh_cache).parameters:
        repo.refresh_cache(notify=False)
    else:
        repo.refresh_cache()


def finalize_market_data(
    repo,
    quote_service=None,
    *,
    include_minute: bool = False,
    extra_datasets: tuple[str, ...] = (),
) -> None:
    """更新与历史补数共用退出刷新；部分写入也发布，任务终态仍由异常决定。"""
    from app.services.shared_runtime import publish_data_update, publish_quotes

    _refresh_cache_silent(repo)
    if quote_service is not None:
        publish_quotes(quote_service)
    datasets = ["daily", "enriched", "regime", "mainline", "ext_data", *extra_datasets]
    if include_minute:
        datasets.append("minute")
    publish_data_update(repo.store.data_dir, datasets)


async def submit_job(
    repo,
    quote_service,
    make_run,
    *,
    request_key: str | None = None,
    datasets: list[str] | None = None,
    finalize: Callable[[], None] | None = None,
    with_cancel_event: bool = False,
    pause_quotes: bool = True,
    long_running: bool = False,
    context_key: str | None = None,
) -> dict:
    """任务化执行公共机制: 单飞 create → 重任务槽 → 行情暂停 → 缓存失效。

    make_run(progress) 返回实际执行闭包(阻塞 IO + CPU, 在 executor 里跑)。
    盘后管道、独立除权因子、分钟全市场同步与 enriched 重算共用单飞与重任务槽，
    防止并发覆写同一批 parquet。
    """
    store = pipeline_jobs.job_store
    store.reap_stale()
    ctx_key = request_key if context_key is None else context_key
    context = collection_status.collection_context(ctx_key, repo)

    try:
        job_id, is_new = store.create(long_running=long_running, request_key=request_key)
    except JobBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not is_new:
        return {"job_id": job_id, "reused": True}

    def progress(
        stage: str,
        pct: int,
        msg: str,
        stage_pct: int | None = None,
        skip_log: bool = False,
        **task_fields,
    ) -> None:
        store.progress(job_id, stage, pct, msg, stage_pct=stage_pct, skip_log=skip_log, **task_fields)

    run = make_run(progress, pipeline_jobs.get_cancel_event(job_id)) if with_cancel_event else make_run(progress)

    async def task() -> None:
        if not pipeline_jobs.try_acquire_run_slot(job_id):
            store.fail(job_id, "已有数据任务在运行(或上一次任务卡死未结束),请稍后再试")
            return
        qs = quote_service
        try:
            loop = asyncio.get_event_loop()

            def _run() -> dict:
                try:
                    if qs and pause_quotes:
                        with qs.paused():
                            return run()
                    return run()
                finally:
                    if finalize is None:
                        _refresh_cache_silent(repo)
                    else:
                        finalize()

            result = await loop.run_in_executor(
                _long_task_executor, pipeline_jobs.run_with_capacity, job_id, _run,
            )
            if context is not None and context == collection_status.collection_context(ctx_key, repo):
                result = {**result, "collection_context": context}
            if finalize is None:
                from app.services.shared_runtime import publish_data_update, publish_quotes

                if qs:
                    await asyncio.to_thread(publish_quotes, qs)
                publish_data_update(repo.store.data_dir, datasets or ["daily", "enriched"])
            store.succeed(job_id, result)
            _invalidate_storage_cache()
        except JobCancelledError:
            logger.warning("pipeline job %s cancelled", job_id)
            _invalidate_storage_cache()
        except Exception as e:
            logger.exception("pipeline job failed")
            store.fail(job_id, str(e))
            _invalidate_storage_cache()
        finally:
            pipeline_jobs.release_run_slot(job_id)
            if (request_key or "").startswith(("postmarket:", "evening_report:")):
                from app.services.evening_report_jobs import after_job

                try:
                    await after_job(repo, store.get(job_id))
                except Exception:
                    logger.exception("每日晚报任务收尾／派生失败，保留后续检查重试")

    running = asyncio.create_task(task())
    _tasks.add(running)
    running.add_done_callback(_tasks.discard)
    return {"job_id": job_id, "reused": False}


_submit_job = submit_job


async def trigger_pipeline_job(
    repo,
    capset,
    quote_service=None,
    *,
    postmarket: bool = False,
) -> dict:
    """触发数据页手动/盘后管道后台任务（单飞复用活跃任务，防止并发限流）。"""
    from app.jobs import daily_pipeline
    from app.market_time import cn_today

    day = cn_today()
    options = {"postmarket": True, "target_date": day} if postmarket else {"with_analysis": True}
    repaired_index_minute = {"flag": False}

    def finalize() -> None:
        from app.services import preferences

        finalize_market_data(
            repo,
            quote_service,
            include_minute=postmarket
            and (preferences.get_minute_sync_enabled() or repaired_index_minute["flag"]),
        )

    def make_run(progress):
        def _run_pipeline() -> dict:
            token = _on_index_minute_repaired.set(
                lambda: repaired_index_minute.__setitem__("flag", True)
            )
            try:
                res = daily_pipeline.run_now(repo, capset, on_progress=progress, **options)
            except daily_pipeline.PipelineStageError as exc:
                if getattr(exc, "index_minute_repaired", False):
                    repaired_index_minute["flag"] = True
                raise
            finally:
                _on_index_minute_repaired.reset(token)
            index_minute = res.get("index_minute") if isinstance(res, dict) else None
            if isinstance(index_minute, dict) and (index_minute.get("repaired_pairs") or 0) > 0:
                repaired_index_minute["flag"] = True
            return res

        return _run_pipeline

    return await submit_job(
        repo,
        quote_service,
        make_run,
        request_key=f"postmarket:{day}" if postmarket else "pipeline",
        finalize=finalize,
    )


def run_tracked_sync(fn, job_label: str, *, request_key: str | None = None) -> bool:
    """同步调度任务包装: 单飞 create → 重任务槽 → run_with_capacity → 终态落盘。

    返回 True 仅表示任务已成功且执行槽已释放。
    """
    store = pipeline_jobs.job_store
    job_id, is_new = store.create(request_key=request_key)
    if not is_new:
        logger.info("scheduled %s 跳过: 已有活跃任务在运行 (job_id=%s)", job_label, job_id)
        return False
    if not pipeline_jobs.try_acquire_run_slot(job_id):
        logger.warning("scheduled %s 跳过: 重任务执行槽被占用(疑似上次任务卡死)", job_label)
        store.fail(job_id, f"scheduled {job_label} skipped: 已有数据任务在运行")
        return False

    def progress(
        stage: str,
        pct: int,
        msg: str,
        stage_pct: int | None = None,
        skip_log: bool = False,
        **task_fields,
    ) -> None:
        store.progress(job_id, stage, pct, msg, stage_pct=stage_pct, skip_log=skip_log, **task_fields)

    succeeded = False
    try:
        result = pipeline_jobs.run_with_capacity(job_id, lambda: fn(on_progress=progress))
        store.succeed(job_id, result)
        succeeded = True
        logger.info("scheduled %s completed: job_id=%s", job_label, job_id)
    except JobCancelledError:
        logger.warning("scheduled %s cancelled: job_id=%s", job_label, job_id)
    except Exception:
        logger.exception("scheduled %s failed: job_id=%s", job_label, job_id)
        store.fail(job_id, f"scheduled {job_label} failed")
    finally:
        pipeline_jobs.release_run_slot(job_id)
    return succeeded
