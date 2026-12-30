"""日线波段的极值日与反转确认日分别归档。"""

from __future__ import annotations

import math
from dataclasses import dataclass

import polars as pl

from app.indicators.box_oscillation import compute_box_oscillation
from app.indicators.pipeline import compute_indicators


@dataclass(frozen=True)
class Pivot:
    index: int
    price: float
    high: bool


def impulse(points: list[Pivot]) -> bool:
    """Only assert rules whose endpoints already exist in this prefix."""
    p = [point.price for point in points]
    return (
        2 <= len(p) <= 6
        and not points[0].high
        and p[1] > p[0]
        and (len(p) < 3 or p[1] > p[2] >= p[0])
        and (len(p) < 4 or p[3] > p[1])
        and (len(p) < 5 or p[3] > p[4] > p[1])
        and (len(p) < 6 or (p[5] > p[4] and p[3] - p[2] >= min(p[1] - p[0], p[5] - p[4])))
    )


def _correction(points, boxed):
    p = [point.price for point in points]
    n = len(p) - 1
    flat = n >= 2 and p[0] > p[1] and p[2] - p[1] >= 0.8 * (p[0] - p[1])
    if n >= 3:
        flat = flat and p[3] >= p[1] - 0.382 * (p[0] - p[1])
    triangle = n >= 3 and p[1] < p[3] < p[2] < p[0]
    if n >= 4:
        triangle = triangle and p[3] < p[4] < p[2]
    if n == 5:
        triangle = triangle and p[3] < p[5] < p[4]
    if triangle or flat or boxed:
        return "横盘", "ABCDE"[n - 1], "三角" if triangle else "箱体" if boxed else "平台"
    return "下杀", "ABC"[min(n, 3) - 1], "锯齿"


def classify(points, boxed=False):
    for legs in range(min(5, len(points) - 6), 0, -1):
        if impulse(points[-legs - 6 : -legs]):
            correction = _correction(points[-legs - 1 :], boxed)
            if legs <= 3 or correction[2] == "三角":
                return correction
    for size in (6, 5, 4):
        if len(points) >= size and points[-size].high:
            correction = _correction(points[-size:], boxed)
            if correction[2] == "三角":
                return correction
    if not boxed:
        for size in range(min(6, len(points)), 1, -1):
            if impulse(points[-size:]):
                return "上升", str(size - 1), "推动"
    for size in range(min(4, len(points)), 1, -1):
        if points[-size].high:
            return _correction(points[-size:], boxed)
    return "横盘", "A", "箱体"


def _state(label):
    return dict(zip(("regime", "wave", "pattern"), label, strict=True), manual=False)


def _is_benign_pullback(
    seq: list[Pivot],
    label: tuple[str, str, str],
    close: float,
    ma20: float | None,
) -> bool:
    """实时 causal 良性回踩判定：确认上升 5 浪或 3 浪后的首段单腿浅回调（<=50%）且站稳 MA20。"""
    if label[0] != "下杀" or label[2] != "锯齿":
        return False
    if ma20 is None or not math.isfinite(ma20) or close < ma20 - 1e-12:
        return False
    if len(seq) < 2 or not seq[-2].high or seq[-1].high:
        return False
    if len(seq) >= 7 and impulse(seq[-7:-1]) and label == ("下杀", "A", "锯齿"):
        p_low, p_high = seq[-7].price, seq[-2].price
    elif len(seq) >= 5 and impulse(seq[-5:-1]):
        p_low, p_high = seq[-5].price, seq[-2].price
    else:
        return False
    if p_high <= p_low:
        return False
    current_low = seq[-1].price
    retrace = (p_high - current_low) / (p_high - p_low)
    return retrace <= 0.50 + 1e-12


def index_elliott_wave(bars: pl.DataFrame) -> list[dict]:
    """Process one consecutive formal OHLC series. Only confirmed legs receive retrospective labels."""
    if bars.is_empty():
        return []
    bars = bars.sort("date")
    boxes = compute_box_oscillation(bars)
    breaks = {
        b["breakout"]["confirmed_date"]: b["lower"]
        for b in boxes
        if b["breakout"]["confirmed_date"] and b["breakout"]["direction"] == "down"
    }
    intervals = [
        (b["confirmed_date"], b["breakout"]["confirmed_date"]) for b in boxes if b["confirmed_date"]
    ]

    def boxed(day):
        return any(start <= day and (end is None or day < end) for start, end in intervals)

    indicators = compute_indicators(
        bars.with_columns(pl.lit("index").alias("symbol")),
        needed={"atr_14", "ma20"},
        assume_sorted=True,
    )
    atrs = indicators["atr_14"].to_list()
    ma20s = indicators["ma20"].to_list()
    highs, lows = bars["high"].to_list(), bars["low"].to_list()

    def next_candidate(pivot, through):
        # Only strictly later bars have a known order relative to the extreme.
        prices = lows if pivot.high else highs
        select = min if pivot.high else max
        index = select(range(pivot.index + 1, through + 1), key=prices.__getitem__)
        return Pivot(index, prices[index], not pivot.high)

    points = []
    rows = []
    candidate = initial_high = initial_low = None
    broken_level = None
    break_index = 0
    for i, bar in enumerate(
        bars.select("date", "open", "high", "low", "close").iter_rows(named=True)
    ):
        day = str(bar["date"])
        high, low, close = bar["high"], bar["low"], bar["close"]
        reversal = 2 * atrs[i] if i >= 13 and atrs[i] else None
        confirmed_pivot = None
        if not points:
            if initial_high is None or high > initial_high.price:
                initial_high = Pivot(i, high, True)
            if initial_low is None or low < initial_low.price:
                initial_low = Pivot(i, low, False)
            if reversal and initial_low.index + 4 <= i and close - initial_low.price >= reversal:
                points.append(initial_low)
                candidate = next_candidate(initial_low, i)
            elif (
                reversal and initial_high.index + 4 <= i and initial_high.price - close >= reversal
            ):
                points.append(initial_high)
                candidate = next_candidate(initial_high, i)
            if points:
                confirmed_pivot = points[0].price
                rows[points[0].index]["pivot"] = points[0].price
                rows[points[0].index]["confirmed_at"] = day
        else:
            price = high if candidate.high else low
            extends = price > candidate.price if candidate.high else price < candidate.price
            if extends:
                candidate = Pivot(i, price, candidate.high)
            move = candidate.price - close if candidate.high else close - candidate.price
            if reversal and move >= reversal and i > candidate.index and i - points[-1].index >= 5:
                points.append(candidate)
                confirmed_pivot = candidate.price
                rows[candidate.index].update(pivot=candidate.price, confirmed_at=day)
                candidate = next_candidate(candidate, i)
        is_boxed = boxed(day)
        if reversal and day in breaks:
            broken_level, break_index = breaks[day], i
        is_broken_active = False
        if broken_level is not None:
            if close >= broken_level or i - break_index > 20:
                broken_level = None
            else:
                is_broken_active = True
        label = None
        if points:
            seq = [*points[-11:], candidate]
            raw_label = classify(seq, is_boxed)
            if (
                not is_boxed
                and not is_broken_active
                and _is_benign_pullback(seq, raw_label, close, ma20s[i])
            ):
                raw_label = ("横盘", "A", "良性回踩")
            label = _state(raw_label)
        if is_broken_active and (day in breaks or (label and label["regime"] == "下杀")):
            label = _state(
                ("下杀", label["wave"] if label and label["wave"] in "ABC" else "A", "破位")
            )
        rows.append(
            {
                **bar,
                "date": day,
                "causal": label,
                "retrospective": None,
                "pivot": None,
                "confirmed_at": None,
                "confirmed_pivot": confirmed_pivot,
            }
        )
    labels = {}
    for j in range(1, len(points)):
        state = classify(points[max(0, j - 11) : j + 1], boxed(rows[points[j].index]["date"]))
        # The longest valid prefix settles its earlier legs. Restart a shorter
        # count if the new endpoint invalidates the earlier impulse hypothesis.
        alphabet = "12345" if state[2] == "推动" else "ABCDE"
        sequence = alphabet[: alphabet.index(state[1]) + 1]
        for k, wave in enumerate(reversed(sequence)):
            labels[j - k] = (state[0], wave, state[2])
    for j in range(1, len(points)):
        for i in range(points[j - 1].index + 1, points[j].index + 1):
            state = labels[j]
            if state[0] == "下杀" and (rows[i]["causal"] or {}).get("pattern") == "破位":
                state = ("下杀", state[1], "破位")
            rows[i]["retrospective"] = _state(state)
    return rows
