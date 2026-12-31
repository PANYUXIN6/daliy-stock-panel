"""市场总览聚合 API。"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Request

from app.market_time import in_continuous_session
from app.services import preferences
from app.services.snapshot_cache import SnapshotCache

router = APIRouter(prefix="/api/overview", tags=["overview"])

# 历史日期与非交易时段走 300s 缓存；交易时段最新态走 5s 短缓存，且命中时动态覆写 quote_status 保鲜
_overview_cache = SnapshotCache(ttl=300.0, maxsize=16)
_overview_live_cache = SnapshotCache(ttl=5.0, maxsize=4)


def invalidate_overview_cache() -> None:
    _overview_cache.clear()
    _overview_live_cache.clear()


def _build_overview(request: Request, as_of: date | None = None) -> dict:
    """装配市场总览(委托给 services.market_overview_builder,保持行为一致)。

    逻辑已抽离至 build_market_overview,以解耦对 Request 的依赖,
    使大盘复盘等无 Request 的调用方可复用同一装配逻辑。
    """
    from app.services.market_overview_builder import build_market_overview
    return build_market_overview(
        repo=request.app.state.repo,
        quote_service=getattr(request.app.state, "quote_service", None),
        depth_service=getattr(request.app.state, "depth_service", None),
        as_of=as_of,
    )


def _is_intraday_live(as_of: date | None, live_status: dict | None) -> bool:
    if as_of is not None:
        return False
    if live_status is not None and "is_trading_hours" in live_status:
        return bool(live_status["is_trading_hours"])
    return in_continuous_session()


@router.get("/market")
def market_overview(request: Request, as_of: date | None = None):
    """总览页单次请求聚合数据，避免前端拉全市场明细后再计算。"""
    quote_service = getattr(request.app.state, "quote_service", None)
    live_status = quote_service.status() if quote_service is not None else None
    exclude_st = preferences.get_sentiment_exclude_st()
    key = (str(request.app.state.repo.store.data_dir.resolve()), as_of, exclude_st)
    cache = _overview_live_cache if _is_intraday_live(as_of, live_status) else _overview_cache
    result = cache.get_or_compute(key, lambda: _build_overview(request, as_of))
    if live_status is not None and isinstance(result, dict) and "quote_status" in result:
        return {**result, "quote_status": live_status}
    return result
