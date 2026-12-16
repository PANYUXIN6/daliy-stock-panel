"""AI 用量统计入口清单与 DeepSeek Flash 估算报价常量。"""
from __future__ import annotations

FEATURES = (
    "assistant", "stock_analysis", "financial_analysis", "market_recap",
    "concept_rotation", "industry_rotation",
)
FLASH_MODELS = ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp")

# 官方高峰价（整数微元，1 元 = 1,000,000 微元），仅用于估算月度金额，不阻断调用。
INPUT_MICROS_PER_MILLION = 2_000_000
CACHED_INPUT_MICROS_PER_MILLION = 40_000
OUTPUT_MICROS_PER_MILLION = 8_000_000


def cny(micros: int) -> str:
    return f"{micros // 1_000_000}.{micros % 1_000_000:06d}"
