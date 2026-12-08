"""Shared evening archives, account-owned feedback and administrator jobs."""
from __future__ import annotations

import sqlite3
from datetime import date as _date
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.services import evening_report_jobs, evening_report_tracking
from app.services.evening_report_store import EveningReportStore

router = APIRouter(prefix='/api/evening-report', tags=['evening-report'])


class RebuildRequest(BaseModel):
    date: _date
    mode: Literal['live', 'revision'] = 'live'
    diagnostics: bool = Field(default=False, strict=True)


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    date: _date
    version: str = Field(pattern=r'^[a-f0-9]{32}$')
    symbol: str = Field(pattern=r'^\d{6}\.(SH|SZ|BJ)$')
    starred: bool = Field(strict=True)
    outcome: Literal['profit', 'loss'] | None


@router.get('/personal')
def personal(request: Request, date: _date,
             version: str = Query(pattern=r'^[a-f0-9]{32}$')) -> dict:
    return evening_report_tracking.personal_report(request.app.state.repo.store.data_dir, date.isoformat(), version)


@router.put('/feedback')
def feedback(request: Request, body: FeedbackRequest) -> dict:
    try:
        return evening_report_tracking.update_feedback(
            request.app.state.repo.store.data_dir, day=body.date.isoformat(), version=body.version,
            symbol=body.symbol, starred=body.starred, outcome=body.outcome)
    except evening_report_tracking.FeedbackConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail='个人记录暂时无法保存，请刷新确认后重试') from exc


@router.get('/history')
def personal_history(request: Request, month: str | None = Query(default=None, pattern=r'^\d{4}-(0[1-9]|1[0-2])$')) -> dict:
    return evening_report_tracking.personal_history(request.app.state.repo.store.data_dir, month)


@router.get('/overview')
def personal_overview(request: Request) -> dict:
    return evening_report_tracking.personal_overview(request.app.state.repo.store.data_dir)


@router.get('/dates')
def dates(request: Request, mode: Literal['live'] = 'live') -> dict:
    return {'dates': EveningReportStore(request.app.state.repo.store.data_dir).dates()}


@router.get('/status')
def status(request: Request, date: _date | None = None) -> dict:
    return evening_report_jobs.status(request.app.state.repo.store.data_dir, date.isoformat() if date else None)


@router.get('/intraday-slot')
def intraday_slot(
    request: Request,
    date: _date,
    slot: Literal['0925', '1430'] = Query(...),
) -> dict:
    from app.services import evening_report_intraday

    return evening_report_intraday.get_intraday_slot_view(
        request.app.state.repo.store.data_dir,
        date.isoformat(),
        slot,
    )


@router.get('')
def report(request: Request, date: _date | None = None,
           version: str | None = Query(default=None, pattern=r'^[a-f0-9]{32}$'),
           mode: Literal['live'] = 'live') -> dict:
    store = EveningReportStore(request.app.state.repo.store.data_dir)
    if date is None:
        latest = evening_report_jobs.status(request.app.state.repo.store.data_dir)
        if latest['status'] != 'published':
            return latest
        date = _date.fromisoformat(latest['date'])
    result = store.get(date.isoformat(), version, view=True)
    if result is None:
        if store.original_metadata(date.isoformat(), version):
            return {'date': date.isoformat(), 'status': 'missing', 'reason': '该日晚报已定稿，归档文件暂不可读'}
        if version:
            raise HTTPException(status_code=404, detail='该日期的报告版本不存在')
        return evening_report_jobs.status(request.app.state.repo.store.data_dir, date.isoformat())
    return result


@router.post('/rebuild')
async def rebuild(request: Request, body: RebuildRequest) -> dict:
    return await evening_report_jobs.trigger(request.app.state.repo,
                                             getattr(request.app.state, 'quote_service', None),
                                             day=body.date, revision=body.mode == 'revision',
                                             diagnostics=body.diagnostics,
                                             capset=request.app.state.capabilities)


class ReplayRange(BaseModel):
    start: _date
    end: _date


def _interval(start, end):
    if start > end:
        raise HTTPException(422, '起日不能晚于止日')


@router.get('/index-waves')
def index_waves(request: Request, start: _date, end: _date):
    from app.services.index_wave_regime import index_history
    _interval(start, end)
    return index_history(request.app.state.repo.store.data_dir, start.isoformat(), end.isoformat())


class Adjustment(ReplayRange):
    previous_range: tuple[_date, _date] | None = None
    symbol: Literal['000001.SH', '399006.SZ']
    pattern: Literal['推动', '平台', '三角', '箱体', '锯齿', '破位'] | None = None
    wave: Literal['1', '2', '3', '4', '5', 'A', 'B', 'C', 'D', 'E'] | None = None


@router.put('/index-waves/adjustment')
def adjust_wave(request: Request, body: Adjustment):
    from app.services.index_wave_regime import (
        EmptyWaveIntervalError,
        closed_through,
        save_adjustment,
    )
    _interval(body.start, body.end)
    valid = {'推动': '12345', '三角': 'ABCDE', '箱体': 'ABCDE', '平台': 'ABC', '锯齿': 'ABC', '破位': 'ABC'}
    if (body.end > closed_through() or (body.pattern is None) != (body.wave is None)
            or (body.pattern and body.wave not in valid[body.pattern])):
        raise HTTPException(422, '请核对已收盘区间、形态与浪号')
    regime = ('上升' if body.pattern == '推动' else '下杀' if body.pattern in ('锯齿', '破位')
              else '横盘' if body.pattern else None)
    try:
        save_adjustment(request.app.state.repo.store.data_dir, body.symbol, body.start.isoformat(),
                        body.end.isoformat(), regime, body.wave, body.pattern,
                        previous_range=tuple(d.isoformat() for d in body.previous_range) if body.previous_range else None)
    except EmptyWaveIntervalError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    from app.services.shared_runtime import publish_data_update
    publish_data_update(request.app.state.repo.store.data_dir, ['index_waves'])
    return {'saved': True}


@router.post('/backtest/replay')
async def sandbox_replay(request: Request, body: ReplayRange):
    from app.api.pipeline import _submit_job
    from app.services.evening_report_sandbox import replay
    from app.services.index_wave_regime import closed_through
    _interval(body.start, body.end)
    if body.end > closed_through():
        raise HTTPException(422, '回放日期须已收盘')
    repo = request.app.state.repo
    from app.services.auth import require_current_session
    from app.services.shared_runtime import publish_data_update
    from app.services.user_context import current_user, user_scope
    owner = current_user()

    def make_run(progress):
        def run():
            with user_scope(owner):
                if require_current_session()['role'] != 'admin':
                    raise PermissionError('仅管理员可提交共享沙盒回放')
                return replay(repo, body.start, body.end, progress)
        return run

    return await _submit_job(repo, None, make_run, request_key=f'evening_sandbox:{body.start}:{body.end}',
                             finalize=lambda: publish_data_update(repo.store.data_dir, ['evening_backtest']),
                             pause_quotes=False)


@router.get('/backtest')
def backtest(request: Request, start: _date, end: _date, pool: Literal['live', 'sandbox'] = 'live',
             basis: Literal['auto', 'next_open', 'support_touch', 'report_close'] = 'auto',
             support: Literal['either', 'ma10', 'bull_bear_line'] = 'either',
             gap_min: float = Query(-.04, ge=-1, allow_inf_nan=False),
             gap_max: float = Query(.02, ge=-1, allow_inf_nan=False),
             dimension: Literal['wave', 'dip', 'pool', 'track', 'niche', 'emotion', 'appearance', 'star'] = 'wave',
             benchmark: Literal['auto', '000001.SH', '399006.SZ', 'resonance'] = 'auto',
             mode: Literal['causal', 'retrospective'] = 'causal',
             segment_start: _date | None = None, segment_end: _date | None = None,
             stop_exit: bool = False,
             a_entry: Literal['next_open', 'intraday_5m_confirm'] = 'next_open',
             track: Literal['all', 'mainline', 'gem_washout', 'slow_climb'] = 'all'):
    from app.services.evening_report_backtest import analyze
    _interval(start, end)
    if gap_min > gap_max or (dimension == 'star' and pool == 'sandbox'):
        raise HTTPException(422, '请核对开盘区间及星标样本池')
    return analyze(request.app.state.repo.store.data_dir, start.isoformat(), end.isoformat(),
                   pool=pool, basis=basis, support=support, gap_min=gap_min, gap_max=gap_max,
                   dimension=dimension, benchmark=benchmark, mode=mode,
                   segment_start=str(segment_start) if segment_start else None,
                   segment_end=str(segment_end) if segment_end else None,
                   stop_exit=stop_exit, a_entry=a_entry, track=track)
