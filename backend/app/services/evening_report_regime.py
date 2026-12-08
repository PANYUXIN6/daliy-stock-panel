"""盘后市场状态决定各池可用的生态位（委托统一心法决策网关）。"""
from __future__ import annotations

from app.services.evening_report_mindset import (
    ACTIVE_A,
    CORE_B,
    OPEN_B,
    ROUTES,
    mindset_from_market,
)

__all__ = ["ACTIVE_A", "CORE_B", "OPEN_B", "ROUTES", "route"]


def route(market, *, index_waves=None):
    return mindset_from_market(market, index_waves=index_waves)
