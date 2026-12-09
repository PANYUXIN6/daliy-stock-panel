"""平台缩量整理突破 — 窄幅横盘蓄势后放量突破平台上沿"""

import numpy as np

from app.strategy.matrix import (
    MarketDataMatrix,
    SignalMatrix,
    matrix_feature,
    prior_rolling_max,
    prior_rolling_min,
    single_signal_matrix,
)

META = {
    "id": "platform_consolidation_breakout",
    "name": "平台整理突破",
    "description": "近N日窄幅横盘 (振幅收敛) 后放量突破平台上沿, 蓄势变盘",
    "tags": ["形态", "平台", "突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [
        {
            "id": "platform_days",
            "label": "平台天数",
            "type": "int",
            "default": 10,
            "min": 5,
            "max": 30,
            "step": 1,
        },
        {
            "id": "range_pct_max",
            "label": "平台振幅上限%",
            "type": "float",
            "default": 8.0,
            "min": 3.0,
            "max": 20.0,
            "step": 0.5,
        },
        {
            "id": "vol_ratio_min",
            "label": "突破日最低量比",
            "type": "float",
            "default": 1.5,
            "min": 1.0,
            "max": 5.0,
            "step": 0.1,
        },
    ],
    "scoring": {"vol_ratio_5d": 0.4, "momentum_20d": 0.3, "change_pct": 0.3},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}

EXECUTION_BACKEND = "matrix_native"
ENTRY_SIGNALS = ["signal_platform_breakout"]
EXIT_SIGNALS = ["signal_platform_fail_ma20"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 15


class PlatformConsolidationBreakoutMatrixStrategy:
    def required_fields(self) -> frozenset[str]:
        return frozenset({"high", "low", "close", "volume"})

    def required_warmup_bars(self, params: dict) -> int:
        return int(params.get("platform_days", 10)) + 10

    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:
        days = max(4, int(params.get("platform_days", 10)))

        # 平台区间: 前 days 日 (不含今日) 的最高/最低; 严格传播 NaN, 防止新股绕过平台天数
        valid_close = np.isfinite(market.close)
        prior_high = prior_rolling_max(market.high, days, valid_close)
        prior_low = prior_rolling_min(market.low, days, valid_close)
        range_pct = (prior_high - prior_low) / market.close * 100.0

        # 平台成立 + 今日放量突破平台上沿
        entry = range_pct <= float(params.get("range_pct_max", 8.0))
        entry &= market.close > prior_high
        entry &= matrix_feature(market, "vol_ratio_5d") >= float(params.get("vol_ratio_min", 1.5))

        exit_ = market.close < matrix_feature(market, "ma20")
        return single_signal_matrix(
            market.shape,
            entry,
            exit_,
            entry_id="signal_platform_breakout",
            exit_id="signal_platform_fail_ma20",
        )


MATRIX_STRATEGY = PlatformConsolidationBreakoutMatrixStrategy()
