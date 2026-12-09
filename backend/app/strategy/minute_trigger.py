"""支持分钟级触发的卖出信号白名单（供策略详情 API 声明）。"""
from __future__ import annotations

MINUTE_EXIT_TRIGGER_SIGNALS = frozenset({
    "signal_ma5_breakdown",
    "signal_ma10_breakdown",
    "signal_ma20_breakdown",
    "signal_ma_dead_5_20",
})
