"""财务数据 API — 浏览本地数据，采集命令检查财务数据源能力。"""
from __future__ import annotations

import logging
import math
from datetime import date
from typing import Literal

import polars as pl
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.services import ai_reports
from app.services.financial_analyzer import analyze_financials_stream
from app.services.financial_snapshot import read_table
from app.services.financial_sync import FINANCIAL_SYNC_TABLES, FINANCIAL_TABLES
from app.tickflow.capabilities import Cap

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/financials", tags=["financials"])


class FetchRequest(BaseModel):
    symbol: str
    table: Literal["metrics", "income", "balance_sheet", "cash_flow", "shares"]
    before: date | None = None


@router.get("/collection-options")
def collection_options(request: Request):
    from app.services.financial_demand import supported_tables
    return {"tables": supported_tables(request.app.state.capabilities)}


@router.post("/fetch")
def fetch_financials(request: Request, req: FetchRequest):
    """所有登录用户均可请求一股一表；不允许传入任意路径、股票池或源。"""
    from app.data_providers.base import ProviderRateLimitError
    from app.services.auth import AuthError, require_current_session
    from app.services.financial_demand import fetch_stock_history
    require_current_session()
    try:
        return fetch_stock_history(request.app.state.repo.store.data_dir, request.app.state.capabilities,
                                   req.symbol, req.table, before=req.before, before_write=require_current_session)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except ProviderRateLimitError as exc:
        raise HTTPException(429, "财务数据源限流，请稍后重试") from exc
    except AuthError:
        raise
    except Exception as exc:
        logger.exception("单股财务获取失败")
        raise HTTPException(502, "财务数据获取失败，请稍后重试") from exc


def _financial_allowed(capset) -> bool:
    """是否有财务数据访问权限 (TickFlow FINANCIAL 套餐 或 custom 财务源)。"""
    if capset.has(Cap.FINANCIAL):
        return True
    from app.services.financial_sync import _financial_is_custom
    return _financial_is_custom()


def _require_financial(capset) -> None:
    """_require_financial(capset) 的 custom 感知版本。"""
    if not _financial_allowed(capset):
        from app.tickflow.capabilities import CapabilityDenied
        raise CapabilityDenied(Cap.FINANCIAL)


@router.get("/status")
def financial_status(request: Request):
    """返回本地财务覆盖画像，采集进程离线也能浏览已有数据。"""
    data_dir = request.app.state.repo.store.data_dir
    tables = {}

    for table in FINANCIAL_TABLES:
        path = data_dir / "financials" / table / "part.parquet"
        if path.exists():
            try:
                df = pl.read_parquet(path, columns=["symbol"])
                tables[table] = {
                    "rows": len(df),
                    "symbols": df["symbol"].n_unique() if not df.is_empty() else 0,
                }
            except Exception:
                logger.exception("financial table statistics failed: %s", table)
                tables[table] = {"rows": 0, "symbols": 0}
        else:
            tables[table] = {"rows": 0, "symbols": 0}

    return {
        "available": any(table["rows"] > 0 for table in tables.values()),
        "tables": tables,
    }


@router.get("/execution-status")
def financial_execution_status(request: Request):
    """执行状态由采集进程回答，与本地数据是否可读分开。"""
    scheduler = getattr(request.app.state, "financial_scheduler", None)
    active_job_id = _active_financial_job()
    return {
        "last_sync": scheduler.last_sync if scheduler else {},
        "syncing": bool(active_job_id),
        "active_job_id": active_job_id,
    }


@router.get("/metrics")
def get_metrics(request: Request, symbol: str | None = None):
    """查询核心财务指标。"""
    return _table_data(request, "metrics", symbol)


@router.get("/income")
def get_income(request: Request, symbol: str | None = None):
    """查询利润表。"""
    return _table_data(request, "income", symbol)


@router.get("/balance-sheet")
def get_balance_sheet(request: Request, symbol: str | None = None):
    """查询资产负债表。"""
    return _table_data(request, "balance_sheet", symbol)


@router.get("/cash-flow")
def get_cash_flow(request: Request, symbol: str | None = None):
    """查询现金流量表。"""
    return _table_data(request, "cash_flow", symbol)


@router.get("/shares")
def get_shares(request: Request, symbol: str | None = None):
    """查询历史股本表。"""
    return _table_data(request, "shares", symbol)


def _clean_rows(rows: list[dict]) -> list[dict]:
    """清洗非有限浮点数 (NaN/Inf → None)，避免 JSON 序列化报 500。"""
    cleaned = []
    for row in rows:
        cleaned.append({
            k: (None if isinstance(v, float) and not math.isfinite(v) else v)
            for k, v in row.items()
        })
    return cleaned


def _table_data(request: Request, table: str, symbol: str | None) -> dict:
    from app.services.financial_demand import history_meta
    data_dir = request.app.state.repo.store.data_dir
    path = data_dir / "financials" / table / "part.parquet"
    df = pl.DataFrame()
    if path.exists():
        try:
            if symbol:
                df = pl.scan_parquet(path).filter(pl.col("symbol") == symbol).collect()
            else:
                df = read_table(path)
        except (OSError, pl.exceptions.PolarsError) as e:
            logger.warning("读取 financials/%s 失败: %s", table, e, exc_info=True)
    result: dict = {"data": _clean_rows(df.to_dicts()) if not df.is_empty() else []}
    if symbol:
        try:
            start_val, missing = history_meta(data_dir, table, symbol, df)
            result["history_start"] = start_val
            result["missing_periods"] = missing
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return result


def _active_financial_job() -> str | None:
    from app.services.pipeline_jobs import job_store
    job_id = job_store.active_id()
    job = job_store.get(job_id) if job_id else None
    return job_id if job and str(job.get("request_key") or "").startswith("financial:") else None


async def trigger_financial_sync(repo, capset, scheduler, table: str = "all", quote_service=None):
    """数据页的财务同步复用统一任务注册、执行槽和取消协议。"""
    from app.api.pipeline import _submit_job

    _require_financial(capset)
    if table not in {*FINANCIAL_SYNC_TABLES, "all", "unfinished"}:
        raise HTTPException(400, "当前财务采集仅支持利润表")
    if table == "unfinished":
        from app.services.financial_sync import unfinished_financial_tables

        try:
            tables = unfinished_financial_tables(repo.store.data_dir)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not tables:
            raise HTTPException(400, "利润表已完成，更新数据请使用更新利润表")
    else:
        tables = list(FINANCIAL_SYNC_TABLES) if table == "all" else [table]
    labels = {"metrics": "核心指标", "income": "利润表", "balance_sheet": "资产负债表",
              "cash_flow": "现金流量表", "shares": "历史股本"}

    def make_run(progress, cancel_event):
        def run():
            from app.data_providers.base import ProviderRateLimitError

            result = {}
            errors = []
            for index, name in enumerate(tables):
                progress("financials", int(index * 100 / len(tables)), f"同步财务 {name}…")
                rate_limits = 0
                try:
                    while True:
                        try:
                            result.update(scheduler.run_now(name, on_progress=lambda done, total, index=index, name=name: progress(
                                "financials", int((index + done / max(total, 1)) * 95 / len(tables)),
                                f"财务 {name} {done}/{total}",
                            ), cancel_event=cancel_event))
                            break
                        except ProviderRateLimitError:
                            from app.services.financial_sync import wait_financial_rate_limit

                            rate_limits += 1
                            if not wait_financial_rate_limit(rate_limits, lambda remaining, index=index, name=name: progress(
                                "financials", int(index * 95 / len(tables)),
                                f"{labels[name]}限流冷却，{remaining}秒后从已保存批次继续",
                            ), cancel_event):
                                raise
                except ProviderRateLimitError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{labels[name]}: {exc}")
                    progress("financials", int((index + 1) * 95 / len(tables)), f"{labels[name]}取数失败：{exc}")
            if errors:
                raise RuntimeError("财务同步部分或全部取数失败：" + "；".join(errors))
            if not any(result.get(name, 0) > 0 for name in tables):
                raise RuntimeError("本次财务同步未获取可用数据，历史数据保持不变")
            empty = [name for name in tables if result.get(name, 0) == 0]
            if empty:
                progress("financials", 95, "本次未获取可用数据（可能不受当前源支持）：" + "、".join(labels[name] for name in empty))
            progress("done", 100, "财务同步完成")
            return result
        return run

    result = await _submit_job(repo, quote_service, make_run,
                               request_key=f"financial:{table}", datasets=["financials"],
                               with_cancel_event=True, pause_quotes=False)
    return {"status": "ok", "synced": {"started": not result["reused"]}, **result}


@router.post("/sync/{table}")
async def sync_table(request: Request, table: str):
    _require_financial(request.app.state.capabilities)
    raise HTTPException(410, "财务数据已改为按需获取，请在个股财务页或运行策略、因子时获取")


class AnalyzeRequest(BaseModel):
    """AI 财务分析请求。"""
    symbol: str
    focus: str = ""  # 可选:用户追加的分析关注点


@router.post("/analyze")
async def analyze_financials(request: Request, req: AnalyzeRequest):
    """AI 财务分析 — SSE 流式返回。

    后端读取该标的财务报表与股本表 → 注入 CFA 分析师级提示词 → 流式调用 LLM →
    逐 chunk 以 SSE 形式推给前端(JSON per line, 非 text/event-stream,
    以便前端用 ReadableStream 逐行解析,更简单可靠)。
    """
    if not req.symbol:
        raise HTTPException(400, "symbol 不能为空")

    data_dir = request.app.state.repo.store.data_dir

    from app.services.ai_credit_stream import CreditStreamingResponse, prepare_credit_task
    from app.services.analysis_archive import archive_analysis

    credit_task = await prepare_credit_task(request, "financial_analysis")

    return CreditStreamingResponse(
        archive_analysis(
            analyze_financials_stream(data_dir, req.symbol, req.focus),
            ai_reports.save_report, data_dir, "financials", {"symbol": req.symbol, "focus": req.focus},
        ),
        credit_task=credit_task,
    )


# ================================================================
# AI 报告 CRUD(历史报告持久化)
# ================================================================

class SaveReportRequest(BaseModel):
    """保存一条 AI 财务分析报告。"""
    symbol: str
    name: str = ""
    focus: str = ""
    content: str
    periods: int | None = None
    summary: str = ""


@router.get("/reports")
def list_reports(request: Request):
    """获取全部本地历史报告(按时间降序,后端已裁剪到上限)。"""
    return {"reports": ai_reports.list_reports()}


@router.post("/reports")
def save_report(request: Request, req: SaveReportRequest):
    """保存一条报告。"""
    report = ai_reports.save_report({
        "symbol": req.symbol,
        "name": req.name,
        "focus": req.focus,
        "content": req.content,
        "periods": req.periods,
        "summary": req.summary,
    })
    return {"ok": True, "report": report}


@router.delete("/reports/{report_id}")
def delete_report(request: Request, report_id: str):
    """删除一条报告。"""
    ok = ai_reports.delete_report(report_id)
    return {"ok": ok}
