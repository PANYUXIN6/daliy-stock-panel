"""竞价定盘归档和管理员采集入口。"""

from datetime import date as date_cls

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.market_time import cn_today
from app.services import auction_board
from app.services.auth import AuthError, require_current_session

router = APIRouter(prefix="/api/auction-board", tags=["auction-board"])


class ScheduleRequest(BaseModel):
    enabled: bool


def _admin():
    if require_current_session()["role"] != "admin":
        raise AuthError("竞价采集与定时设置仅限管理员", 403)


@router.get("/dates")
def dates(request: Request):
    return {"dates": auction_board.dates(request.app.state.repo.store.data_dir)}


@router.get("/overview")
def overview(request: Request, date: date_cls | None = None, include_observation: bool = False):
    return auction_board.overview(request.app.state.repo.store.data_dir, date or cn_today(), include_observation)


@router.get("/status")
def status(request: Request):
    return auction_board.status(request.app.state.repo.store.data_dir)


@router.post("/collect", dependencies=[Depends(_admin)])
def collect(request: Request):
    try:
        auction_board.collect(request.app.state.repo)
    except auction_board.AuctionError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return status(request)


@router.put("/schedule", dependencies=[Depends(_admin)])
def set_schedule(request: Request, body: ScheduleRequest):
    auction_board.set_schedule(request.app.state.repo.store.data_dir, body.enabled)
    return status(request)
