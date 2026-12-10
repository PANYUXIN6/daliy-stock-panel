"""观察名单和波次共用的三态比较。缺少正式事实时返回 None。"""

import math

import polars as pl

RULE_VERSION = "evening-v4"
SELECTION_POLICY_VERSION = "mainline-track-v3"
Tri = bool | None


def ensure_str_date(frame: pl.DataFrame) -> pl.DataFrame:
    """仅当 date 列非 String 时转换，避免在已规整表上重复全表 cast。"""
    if "date" in frame.columns and frame.schema.get("date") != pl.String:
        return frame.with_columns(pl.col("date").cast(pl.String))
    return frame


def minutes_since_open(hhmm: str) -> int | None:
    """将交易时段 HH:MM 转为自 09:30 起的连续交易分钟数（午休扣除）。"""
    try:
        hh, mm = (int(part) for part in hhmm[:5].split(":"))
    except (ValueError, TypeError, AttributeError):
        return None
    total = hh * 60 + mm
    if 9 * 60 + 30 <= total <= 11 * 60 + 30:
        return total - (9 * 60 + 30)
    if 13 * 60 <= total <= 15 * 60:
        return 120 + (total - 13 * 60)
    return None


def is_tradable_record(row: dict) -> bool:
    """判断晚报记录是否属于可交易池（A / B / W / S-T0）。"""
    if not row.get("selected"):
        return False
    obs = row.get("observation") or {}
    pool_id = (obs.get("pool") or {}).get("id")
    if pool_id in ("A", "B", "W"):
        return True
    return pool_id == "S" and (obs.get("slow_climb") or {}).get("grade") == "T0"


def dip_stop_price(
    support: float,
    candidates: dict[str, float | None],
    *,
    ceiling: float | None = None,
    floor_ratio: float = 0.93,
    ceiling_ratio: float = 0.995,
    floor_label: str = "7%兜底",
) -> tuple[float, str, bool]:
    """统一低吸轨（W/S/B）止损价计算：严格约束 stop <= support * ceiling_ratio < support，无合格候选回退 floor。"""
    floor = support * floor_ratio
    upper = support * ceiling_ratio
    if ceiling is not None and finite(ceiling, positive=True):
        upper = min(upper, ceiling)
    basis, best = max(
        (
            (label, price)
            for label, price in candidates.items()
            if price is not None and finite(price, positive=True) and price <= upper
        ),
        key=lambda pair: pair[1],
        default=(floor_label, 0.0),
    )
    if best < floor:
        return floor, floor_label, True
    return best, basis, False


def all_of(*values: Tri) -> Tri:
    return False if False in values else None if None in values else True


def any_of(*values: Tri) -> Tri:
    return True if True in values else None if None in values else False


def finite(value, *, positive: bool = False) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value) and (not positive or value > 0)


def compare(value, threshold: float, op: str = "ge") -> Tri:
    if not finite(value):
        return None
    if math.isclose(value, threshold, rel_tol=0, abs_tol=1e-12):
        return op in ("ge", "le")
    return {"ge": value >= threshold, "gt": value > threshold,
            "le": value <= threshold, "lt": value < threshold}[op]


def ratio(numerator, denominator):
    return numerator / denominator if finite(numerator) and finite(denominator, positive=True) else None


def judgement(parts: dict[str, Tri], *, mode: str = "and") -> dict:
    return {
        "value": (all_of if mode == "and" else any_of)(*parts.values()),
        "failed_reasons": [key for key, value in parts.items() if value is False],
        "unknown_reasons": [key for key, value in parts.items() if value is None],
        "inputs": parts,
    }
