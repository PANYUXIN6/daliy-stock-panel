"""查询方可限制当前执行上下文只复用全市场指标缓存。"""

from contextlib import contextmanager
from contextvars import ContextVar

cached_market_only = ContextVar("cached_market_only", default=False)


@contextmanager
def cached_market_reads():
    token = cached_market_only.set(True)
    try:
        yield
    finally:
        cached_market_only.reset(token)
