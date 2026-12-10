"""盘后管道 API — 异步触发 + 进度跟踪。

后台任务编排实现位于 `app.services.job_runner`，本模块仅保留路由与向后兼容导出。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.api.data import invalidate_storage_cache
from app.jobs import daily_pipeline
from app.services import job_runner
from app.services.job_runner import (
    _long_task_executor,
    _refresh_cache_silent,
    _submit_job,
    _tasks,
    finalize_market_data,
    submit_job,
    trigger_pipeline_job,
)
from app.services.pipeline_jobs import job_store

job_runner.register_storage_cache_invalidator(lambda: invalidate_storage_cache())

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])

__all__ = [
    "_long_task_executor",
    "_refresh_cache_silent",
    "_submit_job",
    "_tasks",
    "cancel_job",
    "finalize_market_data",
    "get_job",
    "invalidate_storage_cache",
    "job_store",
    "list_jobs",
    "router",
    "run_adj_factor_now",
    "run_now",
    "submit_job",
    "trigger_pipeline_job",
]


@router.post("/run")
async def run_now(request: Request) -> dict:
    """异步触发盘后管道,立即返回 job_id。客户端轮询 /jobs/{id} 拿进度。"""
    return await trigger_pipeline_job(
        request.app.state.repo,
        request.app.state.capabilities,
        getattr(request.app.state, "quote_service", None),
    )


@router.post("/adj-factor/run")
async def run_adj_factor_now(request: Request) -> dict:
    """独立同步除权因子(全历史 + 受影响个股 enriched 局部重算), 任务化+进度轮询。

    与盘后管道共用单飞与重任务槽 (两者写同一批 parquet); 门控与矩阵
    usable 同口径: TickFlow 档位不足且未路由到其他可用源时 400。
    """
    from app.services import preferences
    from app.tickflow.capabilities import Cap

    capset = request.app.state.capabilities
    if not (capset.has(Cap.ADJ_FACTOR) or preferences.get_adj_factor_provider() != "tickflow"):
        raise HTTPException(
            status_code=400,
            detail="除权因子能力不可用: 请先在 设置 → 数据源 中配置可用数据源",
        )
    repo = request.app.state.repo
    return await _submit_job(
        repo,
        getattr(request.app.state, "quote_service", None),
        lambda progress: (lambda: daily_pipeline.run_adj_factor_sync(repo, capset, on_progress=progress)),
        request_key="adj_factor",
    )


@router.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    job_store.reap_stale()
    j = job_store.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="job not found")
    return j


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    """手动取消一个 running 的 job(协作式: 拉取线程在当前分块完成后自行退出)。"""
    j = job_store.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="job not found")
    if j["status"] not in ("running", "pending"):
        raise HTTPException(status_code=400, detail=f"job status is {j['status']}, cannot cancel")
    job_store.terminate(job_id, "用户手动取消", cancelled=True)
    return {"cancelled": job_id}


@router.get("/jobs")
def list_jobs(limit: int = 20) -> dict:
    return {
        "active_id": job_store.active_id(),
        "jobs": job_store.list_recent(limit=limit),
    }
