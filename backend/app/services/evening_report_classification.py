"""Versioned, exact-label non-industry exclusions for the evening report only.

These declarations classify explicit region/channel/constituent/style labels.
They never infer semantics from loose substrings such as 城市, 数字 or a number.
"""
from __future__ import annotations

from app.services.sector_filter import (
    EVENING_EXCLUSION_LABELS as _LABELS,
)
from app.services.sector_filter import (
    EVENING_EXCLUSION_REASONS as _REASONS,
)
from app.services.sector_filter import (
    classify_evening_exclusion,
)

RULE_VERSION = "evening-classification-v2"


def exclusion(label: str) -> tuple[str, str] | None:
    return classify_evening_exclusion(label)


__all__ = ["RULE_VERSION", "_LABELS", "_REASONS", "exclusion"]
