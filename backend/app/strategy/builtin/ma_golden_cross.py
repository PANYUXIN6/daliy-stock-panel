"""MA金叉 — MA5上穿MA20 + 量能配合 + MA60上方"""

import numpy as np

from app.strategy.matrix import (
    MarketDataMatrix,
    SignalMatrix,
    cross_above,
    cross_below,
    matrix_feature,
    single_signal_matrix,
)

META = {
    "id": "ma_golden_cross",
    "name": "MA 金叉",
    "description": "MA5上穿MA20当日触发, 量能配合",
    "tags": ["均线", "金叉"],
    "asset_types": ["stock", "etf"],
    "timeframes": ["1d"],
    "params": [
        {"id": "require_ma_golden", "label": "要求MA5上穿MA20", "type": "bool", "default": True},
        {"id": "use_volume_filter", "label": "启用量比过滤", "type": "bool", "default": True},
        {
            "id": "vol_ratio_min",
            "label": "最低量比",
            "type": "float",
            "default": 1.2,
            "min": 0.5,
            "max": 5.0,
            "step": 0.1,
        },
        {
            "id": "require_above_ma60",
            "label": "要求收盘价在MA60上方",
            "type": "bool",
            "default": True,
        },
    ],
    "scoring": {"momentum_20d": 0.5, "vol_ratio_5d": 0.3, "change_pct": 0.2},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}

EXECUTION_BACKEND = "matrix_native"
ENTRY_SIGNALS = ["signal_ma_golden_5_20"]
EXIT_SIGNALS = ["signal_ma_dead_5_20"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 15


class MAGoldenCrossMatrixStrategy:
    def required_fields(self) -> frozenset[str]:
        return frozenset({"close", "volume"})

    def required_warmup_bars(self, params: dict) -> int:
        del params
        return 60

    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:
        ma5 = matrix_feature(market, "ma5")
        ma20 = matrix_feature(market, "ma20")
        golden = cross_above(ma5, ma20)
        dead = cross_below(ma5, ma20)
        entry = np.ones(market.shape, dtype=bool)
        if params.get("require_ma_golden", True):
            entry &= golden
        if params.get("use_volume_filter", True):
            entry &= matrix_feature(market, "vol_ratio_5d") >= float(
                params.get("vol_ratio_min", 1.2)
            )
        if params.get("require_above_ma60", True):
            entry &= market.close > matrix_feature(market, "ma60")
        return single_signal_matrix(
            market.shape,
            entry,
            dead,
            entry_id="signal_ma_golden_5_20",
            exit_id="signal_ma_dead_5_20",
        )


MATRIX_STRATEGY = MAGoldenCrossMatrixStrategy()
