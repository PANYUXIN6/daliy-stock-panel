"""市场总览聚合 API。"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Request

from app.services.snapshot_cache import SnapshotCache

router = APIRouter(prefix="/api/overview", tags=["overview"])

_overview_cache = SnapshotCache(ttl=5.0, maxsize=16)


def invalidate_overview_cache() -> None:
    _overview_cache.clear()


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


@router.get("/market")
def market_overview(request: Request, as_of: date | None = None):
    """总览页单次请求聚合数据，避免前端拉全市场明细后再计算。"""
    key = (str(request.app.state.repo.store.data_dir.resolve()), as_of)
    return _overview_cache.get_or_compute(key, lambda: _build_overview(request, as_of))
