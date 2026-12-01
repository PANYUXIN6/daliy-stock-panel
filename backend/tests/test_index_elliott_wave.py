from datetime import date, timedelta

import polars as pl
import pytest

from app.indicators.index_elliott_wave import Pivot, classify, impulse, index_elliott_wave
from app.services.evening_report_store import atomic_json
from app.services.index_wave_regime import index_history, save_adjustment


def pivots(prices, *, first_high=False):
    return [Pivot(i * 8, price, bool(i % 2) != first_high) for i, price in enumerate(prices)]


@pytest.mark.parametrize(
    "prices",
    [
        [100, 120, 99, 145, 127, 160],  # 2 跌破起点
        [100, 120, 115, 130, 124, 145],  # 3 是最短推动浪
        [100, 120, 110, 145, 120, 160],  # 4 进入 1 浪
    ],
)
def test_completed_impulse_rejects_broken_rule(prices):
    assert not impulse(pivots(prices))
    assert classify(pivots(prices)) != ("上升", "5", "推动")


def test_impulse_and_corrective_structures():
    base = [100, 120, 110, 145, 127, 160]
    assert impulse(pivots([100, 120, 100, 145, 127, 160]))
    for n in range(1, 6):
        assert classify(pivots(base[: n + 1])) == ("上升", str(n), "推动")
    for legs, expected in [
        ([141, 149, 131], ("下杀", "C", "锯齿")),
        ([141, 158, 110], ("下杀", "C", "锯齿")),
        ([141, 158, 140], ("横盘", "C", "平台")),
        ([141, 156, 145, 152, 148], ("横盘", "E", "三角")),
    ]:
        assert classify(pivots(base + legs)) == expected


def bars():
    closes = [100.0] * 16
    for target in [120, 110, 145, 127, 160, 141, 149, 131, 148]:
        start = closes[-1]
        closes.extend(start + (target - start) * n / 10 for n in range(1, 11))
    return pl.DataFrame(
        [
            {
                "date": date(2025, 1, 1) + timedelta(days=i),
                "open": p,
                "high": p + 0.1,
                "low": p - 0.1,
                "close": p,
            }
            for i, p in enumerate(closes)
        ]
    )


def test_prefix_invariance_and_confirmed_attribution():
    frame = bars()
    rows = index_elliott_wave(frame)
    for n in range(14, frame.height, 3):
        as_of = index_elliott_wave(frame.head(n))
        assert [r["causal"] for r in as_of] == [r["causal"] for r in rows[:n]]
    assert rows[-1]["retrospective"] is None
    confirmed = [r for r in rows if r["pivot"] is not None]
    assert all(r["date"] < r["confirmed_at"] for r in confirmed)
    assert [r["retrospective"]["wave"] for r in confirmed[1:6]] == list("12345")


def test_manual_interval_only_changes_retrospective_and_formal_bars(tmp_path):
    frame = bars()
    days = frame["date"].cast(pl.String).to_list()
    atomic_json(tmp_path / "calendar/trading_days.json", {"days": days})
    quotes = frame.with_columns(
        pl.lit("000001.SH").alias("symbol"), pl.lit(None, dtype=pl.Int64).alias("quote_ts")
    )
    for (session,), part in quotes.partition_by("date", as_dict=True).items():
        path = tmp_path / "kline_index_daily" / f"date={session}" / "bars.parquet"
        path.parent.mkdir(parents=True)
        part.write_parquet(path)
    before = index_history(tmp_path, days[0], days[-1])
    save_adjustment(tmp_path, "000001.SH", days[-4], days[-1], "横盘", "B", "平台")
    after = index_history(tmp_path, days[-4], days[-1])
    assert after["399006.SZ"] == []
    assert all(r["retrospective"]["manual"] for r in after["000001.SH"])
    assert [r["causal"] for r in after["000001.SH"]] == [
        r["causal"] for r in before["000001.SH"][-4:]
    ]
    with pytest.raises(ValueError, match="重叠"):
        save_adjustment(tmp_path, "000001.SH", days[-5], days[-3], "横盘", "A", "三角")
    # Moving the same record must preserve its label, and a collision must roll back.
    original = (days[-4], days[-1])
    shorter = (days[-4], days[-2])
    save_adjustment(tmp_path, "000001.SH", *shorter, "横盘", "B", "平台", previous_range=original)
    shifted = index_history(tmp_path, *original)["000001.SH"]
    assert shifted[0]["retrospective"]["wave"] == "B"
    assert shifted[-1] == before["000001.SH"][-1]
    other = (days[-6], days[-5])
    save_adjustment(tmp_path, "000001.SH", *other, "下杀", "A", "锯齿")
    with pytest.raises(ValueError, match="重叠"):
        save_adjustment(tmp_path, "000001.SH", *other, "横盘", "B", "平台", previous_range=shorter)
    assert index_history(tmp_path, *original)["000001.SH"] == shifted
    save_adjustment(tmp_path, "000001.SH", *shorter, None, None, None)
    assert index_history(tmp_path, days[-4], days[-1])["000001.SH"] == before["000001.SH"][-4:]


def test_reversal_retains_opposite_extreme_seen_before_confirmation():
    values = [(101, 99, 100)] * 15
    values += [(v + 0.4, v - 0.4, v) for v in [103, 106, 109, 112, 115, 118, 120]]
    values += [
        (119.9, 113, 119),
        (119, 117, 118),
        (118, 114, 114),
        (117, 114, 116),
        (119, 116, 118),
        (123, 118, 122),
        (125, 121, 124),
        (128, 124, 127),
    ]
    for mirrored in (False, True):
        frame = pl.DataFrame(
            [
                {
                    "date": date(2026, 1, 1) + timedelta(days=i),
                    "open": close,
                    "close": close,
                    "high": high,
                    "low": low,
                }
                for i, (high, low, close) in enumerate(values)
            ]
        )
        if mirrored:
            frame = frame.with_columns(
                (250 - pl.col("low")).alias("high"),
                (250 - pl.col("high")).alias("low"),
                (250 - pl.col("close")).alias("close"),
                (250 - pl.col("open")).alias("open"),
            )
        rows = index_elliott_wave(frame)
        assert rows[21]["confirmed_at"] == rows[24]["date"]
        assert rows[22]["pivot"] == (137 if mirrored else 113)
        assert rows[22]["confirmed_at"] == rows[27]["date"]
        assert all(r["causal"] is None for r in rows[:13])
        for n in (13, 22, 24, 25, 27, 28):
            prefix = index_elliott_wave(frame.head(n))
            assert [(r["causal"], r["confirmed_pivot"]) for r in prefix] == [
                (r["causal"], r["confirmed_pivot"]) for r in rows[:n]
            ]


def test_atr_needs_fourteen_consecutive_bars_after_gap(tmp_path):
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(39)]
    atomic_json(tmp_path / "calendar/trading_days.json", {"days": [str(d) for d in days]})
    for i, day in enumerate(days):
        if i == 19:
            continue
        path = tmp_path / "kline_index_daily" / f"date={day}" / "bars.parquet"
        path.parent.mkdir(parents=True)
        pl.DataFrame(
            [
                {
                    "date": day,
                    "symbol": "399006.SZ",
                    "open": 100.0 + i,
                    "close": 100.0 + i,
                    "high": 100.1 + i,
                    "low": 99.9 + i,
                }
            ]
        ).write_parquet(path)
    rows = index_history(tmp_path, str(days[0]), str(days[-1]))["399006.SZ"]
    for segment in (rows[:19], rows[19:]):
        assert all(r["causal"] is None for r in segment[:13])
        assert segment[13]["causal"]["wave"] == "1"
