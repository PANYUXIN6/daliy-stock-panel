"""连续竞价时段按北京墙钟判断。"""
from datetime import datetime

import pytest

from app.market_time import CN_TZ, in_continuous_session


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (9, 29, False),
        (9, 30, True),
        (11, 30, True),
        (11, 31, False),
        (12, 30, False),
        (13, 0, True),
        (15, 0, True),
        (15, 1, False),
    ],
)
def test_in_continuous_session_boundaries(hour: int, minute: int, expected: bool):
    now = datetime(2026, 8, 26, hour, minute, tzinfo=CN_TZ)  # 周三
    assert in_continuous_session(now) is expected


def test_in_continuous_session_rejects_weekend():
    assert in_continuous_session(datetime(2026, 8, 29, 10, 0, tzinfo=CN_TZ)) is False
