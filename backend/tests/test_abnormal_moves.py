"""异动边缘统计测试 — 偏离列附着 + 规则口径 + 快照接近度。"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.indicators.pipeline import (
    attach_deviation_columns,
    attach_deviation_columns_today,
    benchmark_momentum_today,
    load_benchmark_momentum,
)
from app.market_time import CN_TZ, cn_today
from app.strategy import monitor_rules
from app.strategy.monitor import MonitorRuleEngine


def _write_index_daily(tmp_path, rows: list[tuple[str, date, float]]) -> None:
    df = pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "date": [r[1] for r in rows],
            "close": [r[2] for r in rows],
        }
    )
    for dt in sorted({r[1] for r in rows}):
        target = tmp_path / "kline_index_daily" / f"date={dt.isoformat()}"
        target.mkdir(parents=True, exist_ok=True)
        df.filter(pl.col("date") == dt).write_parquet(target / "part.parquet")


def test_attach_deviation_columns_math(tmp_path) -> None:
    # 上证指数 4 天等差 +1: 3日动量 = 13/10-1 = 0.30
    # 个股 close 与指数同序列 → momentum_3d 缺失时按 close 就地补算, 偏离 = 0
    days = [date(2026, 8, 13), date(2026, 8, 14), date(2026, 8, 15), date(2026, 8, 18)]
    index_rows = [("000002.SH", d, 10.0 + i) for i, d in enumerate(days)]
    _write_index_daily(tmp_path, index_rows)

    stock = pl.DataFrame(
        {
            "symbol": ["600000.SH"] * len(days),
            "date": days,
            "close": [10.0 + i for i in range(len(days))],
            # 10/30 日窗口已有动量列 → 直接使用
            "momentum_10d": [None] * 4,
            "momentum_30d": [None] * 4,
        }
    )
    out = attach_deviation_columns(stock, tmp_path)
    assert "deviate_3d" in out.columns
    assert "momentum_3d" in out.columns  # 就地补算
    last = out.sort("date").row(-1, named=True)
    assert abs(last["deviate_3d"] - 0.0) < 1e-9


def test_attach_deviation_columns_missing_benchmark(tmp_path) -> None:
    # 无指数数据: 偏离列为 null, 不抛异常
    stock = pl.DataFrame(
        {
            "symbol": ["600000.SH"],
            "date": [date(2026, 8, 18)],
            "momentum_3d": [0.2],
            "momentum_10d": [0.5],
            "momentum_30d": [1.0],
        }
    )
    out = attach_deviation_columns(stock, tmp_path)
    assert out["deviate_3d"][0] is None


# ── 盘中路径: 今日基准动量外推 + 单日帧偏离附着 ──────────────────

_BENCH_DAYS = [date(2026, 8, 11), date(2026, 8, 12), date(2026, 8, 13),
               date(2026, 8, 14), date(2026, 8, 15), date(2026, 8, 18)]


def _current_quote(symbol, pct, day=None):
    ts = int(datetime.combine(day or cn_today(), datetime.min.time(), CN_TZ).timestamp() * 1000)
    return pl.DataFrame({"symbol": [symbol], "change_pct": [pct], "timestamp": [ts]})


def _write_sh_bench(tmp_path) -> None:
    # 上证指数 6 日收盘 10..15, 末值 15 为昨收
    _write_index_daily(tmp_path, [("000002.SH", d, 10.0 + i) for i, d in enumerate(_BENCH_DAYS)])


def test_benchmark_momentum_today_math(tmp_path) -> None:
    _write_sh_bench(tmp_path)
    # 指数展示缓存为百分数口径 (quote_service._build_index_quotes 已 x100),
    # 10.0 表示 +10%; 早期测试直接传小数 0.10 绕过了该契约, 未覆盖 #232
    quotes = _current_quote("000002.SH", 10.0)

    out = benchmark_momentum_today(tmp_path, quotes)
    row = out.row(0, named=True)
    # 今收 = 15 x 1.10 = 16.5; 3 个交易日前的收盘 = 13 (与全量路径 shift(3) 同口径)
    # mom3d = 16.5/13 - 1
    assert abs(row["bench_mom3d"] - (16.5 / 13 - 1)) < 1e-9
    assert row["bench_base_date_3d"] == _BENCH_DAYS[-3]
    # 10/30 日窗口收盘数不足 → null
    assert row["bench_mom10d"] is None
    assert row["bench_mom30d"] is None

    # 缺少当日官方基准报价，盘中动量待数据。
    out0 = benchmark_momentum_today(tmp_path, None)
    assert out0.row(0, named=True)["bench_mom3d"] is None
    stale = _current_quote("000002.SH", 10., cn_today() - timedelta(days=1))
    assert benchmark_momentum_today(tmp_path, stale)["bench_mom3d"][0] is None


def test_benchmark_momentum_today_percent_not_treated_as_decimal(tmp_path) -> None:
    """#232 回归: 百分数 -1.88 (实际 -1.88%) 不得被当小数 (否则 1+rt=-0.88,
    构造出负的指数点位, 偏离值被放大两个数量级)。"""
    _write_sh_bench(tmp_path)
    quotes = _current_quote("000002.SH", -1.88)

    out = benchmark_momentum_today(tmp_path, quotes)
    row = out.row(0, named=True)
    # 今收 = 15 x (1 - 0.0188) = 14.718; mom3d = 14.718/13 - 1
    assert abs(row["bench_mom3d"] - (15.0 * 0.9812 / 13 - 1)) < 1e-9


def test_benchmark_momentum_today_excludes_today_rows(tmp_path) -> None:
    # 指数监控盘写入的今日行不能当昨收 (否则实时涨跌被重复叠加)。
    # 脏行日期必须与实现同用 cn_today(): 实现按北京日切「今天」,
    # 用宿主 date.today() 在 UTC 16-24 点窗口会与北京日错开一天,
    # 脏行不再被排除 (CI runner 是 UTC, 每晚必红)。
    today = cn_today()
    rows = [("000002.SH", d, 10.0 + i) for i, d in enumerate(_BENCH_DAYS)]
    rows.append(("000002.SH", today, 99.0))  # 今日脏行
    _write_index_daily(tmp_path, rows)

    out = benchmark_momentum_today(tmp_path, _current_quote("000002.SH", 0.))
    assert abs(out.row(0, named=True)["bench_mom3d"] - (15.0 / 13 - 1)) < 1e-9


def test_attach_deviation_columns_today(tmp_path) -> None:
    _write_sh_bench(tmp_path)
    # 百分数口径: 10.0 = +10% (#232)
    quotes = _current_quote("000002.SH", 10.0)
    # 单日帧: 增量路径产出的 momentum 列 (无 date 历史, 无法 shift 补算)
    today_df = pl.DataFrame(
        {
            "symbol": ["600000.SH", "000001.SZ"],
            "momentum_3d": [0.5, 0.2],
            "momentum_10d": [0.2, None],
            "momentum_30d": [1.0, None],
        }
    )
    out = attach_deviation_columns_today(today_df, tmp_path, quotes)
    # SH: 0.5 - (16.5/13 - 1)
    assert abs(out["deviate_3d"][0] - (0.5 - (16.5 / 13 - 1))) < 1e-9
    # 深市主板缺少对应基准。
    assert out["deviate_3d"][1] is None
    assert "bench_close" not in out.columns


def test_attach_deviation_columns_today_missing_momentum(tmp_path) -> None:
    # 全量回退路径可能缺 momentum_3d: 该窗口置 null, 其余窗口正常
    days = [date(2026, 7, 1) + timedelta(days=i) for i in range(35)]
    _write_index_daily(tmp_path, [("000002.SH", d, 10.0 + i) for i, d in enumerate(days)])
    df = pl.DataFrame(
        {
            "symbol": ["600000.SH"],
            "momentum_10d": [0.2],
            "momentum_30d": [1.0],
        }
    )
    out = attach_deviation_columns_today(df, tmp_path, _current_quote("000002.SH", 0.))
    assert out["deviate_3d"][0] is None
    assert out["deviate_10d"][0] is not None
    assert out["deviate_30d"][0] is not None


def test_attach_deviation_columns_no_bench_close_leak(tmp_path) -> None:
    # load_benchmark_momentum 新增 bench_close 列后, 冷路径输出不应泄漏该列
    _write_sh_bench(tmp_path)
    stock = pl.DataFrame(
        {
            "symbol": ["600000.SH"],
            "date": [date(2026, 8, 18)],
            "close": [15.0],
        }
    )
    out = attach_deviation_columns(stock, tmp_path)
    assert "bench_close" not in out.columns
    frame = load_benchmark_momentum(tmp_path)
    assert "bench_close" in frame.columns


# ── 监控规则接入 (type=abnormal) ────────────────────────

def _ab_rule(**overrides) -> dict:
    rule = {
        "id": "r_ab",
        "name": "异动边缘",
        "type": "abnormal",
        "scope": "all",
        "symbols": [],
        "threshold_pct": 70,
        "direction": "both",
        "abnormal_window": "any",
        "cooldown_seconds": 0,
        "severity": "warn",
    }
    rule.update(overrides)
    return rule


def _row(symbol: str, *wins: tuple[str, float], name: str = "股A",
         board: str = "主板", rt_pct: float = 0.05) -> dict:
    # wins: (窗口, 偏离值) — 阈值按交易所口径: 主板 3d=0.2, 10d=1.0, 30d=2.0
    thresholds = {"3d": 0.2, "10d": 1.0, "30d": 2.0}
    windows = {
        key: {"value": value, "threshold": thresholds[key],
              "closeness": round(abs(value) / thresholds[key], 4)}
        for key, value in wins
    }
    return {"symbol": symbol, "name": name, "board": board, "st": False,
            "close": 10.0, "rt_pct": rt_pct, "windows": windows}


def test_abnormal_rule_validation_and_defaults() -> None:
    rule = monitor_rules.normalize({"id": "r1", "name": "n", "type": "abnormal"})
    assert rule["direction"] == "both"
    assert rule["threshold_pct"] == 70.0
    assert rule["abnormal_window"] == "any"
    monitor_rules.validate(rule)

    monitor_rules.validate(_ab_rule(threshold_pct=100, direction="up", abnormal_window="3d"))

    with pytest.raises(ValueError):
        monitor_rules.validate(_ab_rule(abnormal_window="5d"))
    with pytest.raises(ValueError):
        monitor_rules.validate(_ab_rule(threshold_pct=0.5))
    with pytest.raises(ValueError):
        monitor_rules.validate(_ab_rule(asset_type="etf"))
    with pytest.raises(ValueError):
        monitor_rules.validate(_ab_rule(direction="entry"))


def test_engine_abnormal_edge_trigger_and_cooldown() -> None:
    engine = MonitorRuleEngine()
    engine.set_rules([_ab_rule()])

    # 首轮观测不触发 (防新建规则刷屏); 0.10/0.2 = 50% 接近度, 低于阈值
    assert engine.evaluate_abnormal([_row("600000.SH", ("3d", 0.10))], now=1000.0) == []
    # 上穿 70% → 触发 (0.16/0.2 = 80%)
    events = engine.evaluate_abnormal([_row("600000.SH", ("3d", 0.16))], now=1006.0)
    assert len(events) == 1
    ev = events[0]
    assert ev["source"] == "abnormal"
    assert ev["type"] == "abnormal_up"
    assert ev["symbol"] == "600000.SH"
    assert ev["abnormal_window"] == "3d"
    assert ev["abnormal_closeness"] == pytest.approx(0.8)
    assert "接近" in ev["message"] or "已达" in ev["message"]
    # 持续高于阈值: 不重复触发 (边缘语义)
    assert engine.evaluate_abnormal([_row("600000.SH", ("3d", 0.18))], now=1012.0) == []
    # 回落再上穿: cooldown=0 时再次触发
    engine.evaluate_abnormal([_row("600000.SH", ("3d", 0.10))], now=1018.0)
    assert len(engine.evaluate_abnormal([_row("600000.SH", ("3d", 0.17))], now=1024.0)) == 1

    # cooldown 内的上穿被抑制
    engine_cd = MonitorRuleEngine()
    engine_cd.set_rules([_ab_rule(cooldown_seconds=3600)])
    engine_cd.evaluate_abnormal([_row("600000.SH", ("3d", 0.10))], now=1000.0)
    engine_cd.evaluate_abnormal([_row("600000.SH", ("3d", 0.16))], now=1006.0)
    engine_cd.evaluate_abnormal([_row("600000.SH", ("3d", 0.10))], now=1012.0)
    assert engine_cd.evaluate_abnormal([_row("600000.SH", ("3d", 0.16))], now=1018.0) == []


def test_any_window_requires_an_observed_pullback_to_rearm():
    engine = MonitorRuleEngine()
    engine.set_rules([_ab_rule()])
    low = _row("600000.SH", ("3d", 0.10))
    high = _row("600000.SH", ("3d", 0.18))
    turnover = {"value": 1., "threshold": 30., "closeness": .03, "total": 1.}
    partial = {**low, "price_gap": "pending_benchmark", "windows": {"turnover_3d": turnover}}
    assert not engine.evaluate_abnormal([low])
    assert len(engine.evaluate_abnormal([high])) == 1
    assert not engine.evaluate_abnormal([])
    assert not engine.evaluate_abnormal([partial])
    assert not engine.evaluate_abnormal([high])

    # 价格仍在高位且之后一直缺测，换手本身的回落和再次上穿仍有效。
    turnover_high = {**partial, "windows": {"turnover_3d": {**turnover, "value": 40., "closeness": 1., "total": 20.}}}
    for _ in range(2):
        assert not engine.evaluate_abnormal([partial])
        event, = engine.evaluate_abnormal([turnover_high])
        assert event["type"] == "abnormal_turnover"


def test_any_window_starts_with_turnover_only_then_first_price_sample_is_high():
    engine = MonitorRuleEngine()
    engine.set_rules([_ab_rule()])
    turnover_low = {"value": 1., "threshold": 30., "closeness": .03, "total": 1.}
    row = {**_row("600000.SH"), "status": "pending_benchmark", "price_gap": "pending_benchmark",
           "windows": {"turnover_3d": turnover_low}}
    assert not engine.evaluate_abnormal([row])
    first_price = _row("600000.SH", ("3d", .18))
    first_price["windows"]["turnover_3d"] = turnover_low
    assert not engine.evaluate_abnormal([first_price])
    assert not engine.evaluate_abnormal([_row("600000.SH", ("3d", .10))])
    event, = engine.evaluate_abnormal([first_price])
    assert event["abnormal_window"] == "3d"


def test_engine_abnormal_direction_window_scope_filters() -> None:
    # 方向: 只报上涨偏离
    engine = MonitorRuleEngine()
    engine.set_rules([_ab_rule(direction="up")])
    engine.evaluate_abnormal([_row("600000.SH", ("3d", -0.16))], now=1000.0)
    assert engine.evaluate_abnormal([_row("600000.SH", ("3d", -0.19))], now=1006.0) == []

    # 窗口: 只看 3d (10d/30d 的偏离不参与)
    engine = MonitorRuleEngine()
    engine.set_rules([_ab_rule(abnormal_window="3d")])
    engine.evaluate_abnormal([_row("600000.SH", ("10d", 0.98))], now=1000.0)
    assert engine.evaluate_abnormal([_row("600000.SH", ("10d", 0.99))], now=1006.0) == []

    # 作用域: 只监控指定标的
    engine = MonitorRuleEngine()
    engine.set_rules([_ab_rule(scope="symbols", symbols=["600000.SH"])])
    engine.evaluate_abnormal(
        [_row("600000.SH", ("3d", 0.10)), _row("000001.SZ", ("3d", 0.10))], now=1000.0,
    )
    events = engine.evaluate_abnormal(
        [_row("600000.SH", ("3d", 0.16)), _row("000001.SZ", ("3d", 0.19))], now=1006.0,
    )
    assert [ev["symbol"] for ev in events] == ["600000.SH"]


def test_engine_abnormal_down_direction_event_type() -> None:
    engine = MonitorRuleEngine()
    engine.set_rules([_ab_rule(direction="down")])
    engine.evaluate_abnormal([_row("600000.SH", ("3d", -0.10))], now=1000.0)
    events = engine.evaluate_abnormal([_row("600000.SH", ("3d", -0.16))], now=1006.0)
    assert len(events) == 1
    assert events[0]["type"] == "abnormal_down"


# ── 板块基准路由: 科创板→科创50, 创业板→创业板综指 (交易所官方对应指数) ──

def test_attach_deviation_columns_board_routing(tmp_path) -> None:
    """创业板仅使用创业板综指，科创板不进入本模块。"""
    days = [date(2026, 8, 13), date(2026, 8, 14), date(2026, 8, 15), date(2026, 8, 18)]
    rows = [("000688.SH", d, 100.0 + i) for i, d in enumerate(days)]       # 科创50
    rows += [("399102.SZ", d, 200.0 + 5 * i) for i, d in enumerate(days)]  # 创业板综指
    _write_index_daily(tmp_path, rows)

    stock = pl.DataFrame(
        {
            "symbol": ["688981.SH"] * 4 + ["300750.SZ"] * 4,
            "date": days * 2,
            "close": [100.0 + i for i in range(4)] + [200.0 + 5 * i for i in range(4)],
        }
    )
    out = attach_deviation_columns(stock, tmp_path)
    star = out.filter(pl.col("symbol") == "688981.SH").sort("date")["deviate_3d"][-1]
    gem = out.filter(pl.col("symbol") == "300750.SZ").sort("date")["deviate_3d"][-1]
    assert star is None
    assert abs(gem - 0.0) < 1e-9


@pytest.mark.parametrize("metadata_source", ["instruments", "parquet", "frame"])
def test_st_excluded_from_hot_and_cold_deviation_screens(tmp_path, monkeypatch, metadata_source):
    from app.indicators import pipeline

    today = date(2026, 10, 16)
    monkeypatch.setattr(pipeline, "cn_today", lambda: today)
    days = sorted(d for i in range(50) if (d := today - timedelta(days=i)).weekday() < 5)
    _write_index_daily(tmp_path, [("000002.SH", d, 100.) for d in days])
    symbols = ["600000.SH", "600001.SH", "600002.SH"]
    instruments = pl.DataFrame({"symbol": symbols, "name": ["普通股", "*ST示例", "风险示例"],
                                "is_st": [False, False, True]})
    quotes = pl.DataFrame({"symbol": symbols}).join(pl.DataFrame({"date": days}), how="cross").with_columns(
        pl.when(pl.col("date") == today).then(125.).otherwise(100.).alias("close")
    )
    metadata = {}
    if metadata_source == "instruments":
        metadata["instruments"] = instruments
    elif metadata_source == "parquet":
        directory = tmp_path / "instruments"
        directory.mkdir()
        instruments.write_parquet(directory / "instruments.parquet")
    else:
        quotes = quotes.join(instruments, on="symbol")

    live_index = _current_quote("000002.SH", 0., today)
    cold = attach_deviation_columns(quotes, tmp_path, **metadata).filter(pl.col("date") == today)
    today_quotes = quotes.filter(pl.col("date") == today).with_columns(
        pl.lit(.25).alias(f"momentum_{n}d") for n in (3, 10, 30)
    )
    hot = attach_deviation_columns_today(today_quotes, tmp_path, live_index, **metadata)
    for result in (hot, cold):
        assert result.height == len(symbols)
        for n in (3, 10, 30):
            field = f"deviate_{n}d"
            assert result.sort("symbol")[field].to_list() == [.25, None, None]
            assert result.filter(pl.col(field) > .20)["symbol"].to_list() == [symbols[0]]


@pytest.mark.parametrize("incremental", [True, False], ids=["live_agg", "full_fallback"])
def test_deviation_screens_require_consecutive_stock_sessions(tmp_path, monkeypatch, incremental):
    from app.indicators import pipeline
    from app.services import quote_service
    from app.tickflow.repository import DataStore, KlineRepository

    today = date(2026, 10, 16)
    monkeypatch.setattr(pipeline, "cn_today", lambda: today)
    monkeypatch.setattr(quote_service, "cn_today", lambda: today)
    days = sorted(d for i in range(310) if (d := today - timedelta(days=i)).weekday() < 5)
    index_dir = tmp_path / "kline_index_daily"
    index_dir.mkdir()
    pl.DataFrame({"date": days, "symbol": "000002.SH", "close": [100.] * (len(days) - 1) + [102.]}).write_parquet(
        index_dir / "history.parquet"
    )

    # 同一交易日对照连续成交股、短停和长停股，覆盖各窗口恢复的前一日和首日。
    streaks = {"600000.SH": len(days)}
    histories = [pl.DataFrame({"symbol": "600000.SH", "date": days})]
    for halt_days in (1, 165):
        for resumed in (1, 3, 4, 10, 11, 30, 31):
            last_halt = days[-resumed - 1]
            first_halt = last_halt - timedelta(days=halt_days - 1)
            symbol = f"{600000 + len(streaks)}.SH"
            streaks[symbol] = resumed
            histories.append(pl.DataFrame({"symbol": symbol, "date": [d for d in days if not first_halt <= d <= last_halt]}))
    bars = pl.concat(histories).with_columns(
        pl.when(pl.col("date") == today).then(125.).otherwise(100.).alias("close")
    ).with_columns(pl.col("close").alias(c) for c in ("open", "high", "low")).with_columns(
        pl.lit(1000.).alias("volume"), (pl.col("close") * 1000).alias("amount"),
    )
    history = bars.filter(pl.col("date") < today)
    raw_dir = tmp_path / "kline_daily"
    raw_dir.mkdir()
    history.write_parquet(raw_dir / "history.parquet")
    if incremental:
        for part in history.partition_by("date"):
            directory = tmp_path / "kline_daily_enriched" / f"date={part['date'][0]}"
            directory.mkdir(parents=True)
            part.write_parquet(directory / "part.parquet")

    repo = KlineRepository(DataStore(tmp_path))
    assert (not repo.get_live_agg().is_empty()) == incremental
    service = quote_service.QuoteService()
    service.set_repo(repo)
    service._index_quotes_cache = _current_quote("000002.SH", 2., today)
    service._flush_live_enriched(bars.filter(pl.col("date") == today))
    live, live_day = repo.get_enriched_latest()
    assert live_day == today
    cold = pipeline.compute_enriched_history_window(bars.reverse(), tmp_path).filter(pl.col("date") == today)

    for result in (cold, live):
        assert result.height == len(streaks)
        assert not any(c.startswith(("bench_", "_date_")) for c in result.columns)
        for n in (3, 10, 30):
            field = f"deviate_{n}d"
            expected = {symbol for symbol, streak in streaks.items() if streak > n}
            assert set(result.filter(pl.col(field) > .20)["symbol"]) == expected
            assert result[field].null_count() == len(streaks) - len(expected)
            assert result[field].drop_nulls().to_list() == pytest.approx([.23] * len(expected))


def test_attach_deviation_columns_star_is_out_of_scope(tmp_path) -> None:
    """即使上证A指可用，科创板仍然不适用。"""
    days = [date(2026, 8, 13), date(2026, 8, 14), date(2026, 8, 15), date(2026, 8, 18)]
    _write_index_daily(tmp_path, [("000002.SH", d, 10.0 + i) for i, d in enumerate(days)])

    stock = pl.DataFrame(
        {
            "symbol": ["688981.SH"] * 4,
            "date": days,
            "close": [10.0 + i for i in range(4)],
        }
    )
    out = attach_deviation_columns(stock, tmp_path)
    dev = out.sort("date")["deviate_3d"][-1]
    assert dev is None


def test_benchmark_momentum_today_gem_key(tmp_path) -> None:
    """盘中外推按板块键产出: 创业板综指行情只喂 GEM 键的实时涨跌。"""
    _write_index_daily(tmp_path, [("399102.SZ", d, 10.0 + i) for i, d in enumerate(_BENCH_DAYS)])
    quotes = _current_quote("399102.SZ", 10.0)  # 百分数: +10%

    out = benchmark_momentum_today(tmp_path, quotes)
    gem = out.filter(pl.col("bench_key") == "GEM")
    assert gem.height == 1
    assert abs(gem["bench_mom3d"][0] - (15.0 * 1.10 / 13 - 1)) < 1e-9
    # 无其他板块的历史基准。
    sh = out.filter(pl.col("bench_key") == "SH")
    assert sh.is_empty()


@pytest.mark.parametrize("key", ["turnover_3d", "same_dir_10d"])
def test_intraday_alert_labels_count_and_turnover_units(key):
    engine = MonitorRuleEngine()
    rule = _ab_rule(abnormal_window=key, threshold_pct=100)
    monitor_rules.validate(rule)
    engine.set_rules([rule])
    row = _row("600000.SH")
    row["is_intraday_estimate"] = True
    if key == "turnover_3d":
        row["status"] = "pending_benchmark"
        row["windows"][key] = {"value": 3, "threshold": 30, "closeness": 0.1, "total": 2}
    else:
        row["windows"][key] = {"value": 0, "threshold": 4, "closeness": 0., "up": 0, "down": 0}
    engine.evaluate_abnormal([row], now=1000.)
    row["windows"][key] = {"value": 33 if key == "turnover_3d" else 4, "threshold": 30 if key == "turnover_3d" else 4,
                           "closeness": 1., "total": 24., "up": 4, "down": 0}
    event, = engine.evaluate_abnormal([row], now=1010.)
    assert "盘中预估触及阈值（非交易所正式认定）" in event["message"]
    assert ("33.0倍" if key == "turnover_3d" else "4/4次") in event["message"]

@pytest.mark.parametrize("direction", ["up", "down"])
@pytest.mark.usefixtures("private_owner")
def test_turnover_direction_rejected_on_save_and_normalized_on_load(tmp_path, direction):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api import monitor_rules as api

    rule = _ab_rule(abnormal_window="turnover_3d", direction=direction)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    with pytest.raises(HTTPException) as exc:
        api.save_rule(api.RuleModel(**rule), request)
    assert exc.value.status_code == 400 and "主板换手" in exc.value.detail
    assert monitor_rules.load_all(tmp_path) == []
    monitor_rules.save_one(tmp_path, rule)
    assert monitor_rules.load_one(tmp_path, rule["id"])["direction"] == "both"
    stored, = monitor_rules.load_all(tmp_path)
    monitor_rules.validate(stored)
    assert stored["direction"] == "both"


def test_missing_price_window_cannot_rearm_an_active_price_alert():
    engine = MonitorRuleEngine()
    engine.set_rules([_ab_rule(abnormal_window="3d")])
    engine.evaluate_abnormal([_row("600000.SH", ("3d", 0.10))])
    high = _row("600000.SH", ("3d", 0.18))
    assert len(engine.evaluate_abnormal([high])) == 1
    unknown = {**_row("600000.SH"), "status": "pending_benchmark"}
    assert engine.evaluate_abnormal([unknown]) == []
    assert engine.evaluate_abnormal([high]) == []


def test_build_overview_headroom_gating_and_include_flag(tmp_path, monkeypatch) -> None:
    """验证 build_overview 的 headroom 精确计算、盘中缺口门控及 include_headroom=False 开关。"""
    import json
    from types import SimpleNamespace

    from app.services import abnormal_moves

    # 构造 12 个连续交易日，使 10d 窗口完整可用；前 11 日收盘价：10 -> ... -> 19.0（前复权=19.0, 原始价=38.0）
    base_day = date(2026, 10, 12)
    days = []
    cur = base_day
    while len(days) < 12:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    today = days[-1]
    monkeypatch.setattr(abnormal_moves, "cn_today", lambda: today)
    cal_dir = tmp_path / "calendar"
    cal_dir.mkdir(parents=True, exist_ok=True)
    (cal_dir / "trading_days.json").write_text(
        json.dumps({"days": [d.isoformat() for d in days]}), encoding="utf-8",
    )

    # 前复权价格曲线（第 2、3 日均为 10.0，末日 19.0；无论盘中推演当日还是盘后推演次日，10d 基期均为 10.0）
    closes = [10.0, 10.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.5, 19.0]
    for i, d in enumerate(days):
        d_str = d.isoformat()
        p_stock = tmp_path / "kline_daily_enriched" / f"date={d_str}"
        p_stock.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": ["600001.SH", "600002.SH"],
            "date": [d, d],
            "close": [closes[i], closes[i]],
            "raw_close": [closes[i] * 2.0, closes[i] * 2.0],
            "turnover_rate": [3.0, 3.0],
            "quote_ts": pl.Series([None, None], dtype=pl.Int64),
        }).write_parquet(p_stock / "part.parquet")
        p_idx = tmp_path / "kline_index_daily" / f"date={d_str}"
        p_idx.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": ["000002.SH"],
            "date": [d],
            "close": [100.0],
            "quote_ts": pl.Series([None], dtype=pl.Int64),
        }).write_parquet(p_idx / "part.parquet")

    ts = int(datetime.combine(today, datetime.min.time(), CN_TZ).timestamp() * 1000)

    # 1) 盘后正式收盘：有效 raw_close 时返回精确 next_day headroom；缺 raw_close 时不混用前复权价
    closed_df = pl.DataFrame({
        "symbol": ["600001.SH", "600002.SH"],
        "name": ["有效原始价", "缺原始价"],
        "close": [19.0, 19.0],
        "raw_close": [38.0, None],
        "change_pct": [19.0 / 18.5 - 1.0, 19.0 / 18.5 - 1.0],
        "quote_ts": pl.Series([None, None], dtype=pl.Int64),
        "turnover_rate": [3.0, 3.0],
    })
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_enriched_latest=lambda: (closed_df, today))
    res_closed = abnormal_moves.build_overview(repo, min_closeness=0)
    by_sym_closed = {r["symbol"]: r for r in res_closed["rows"]}
    hr_closed = by_sym_closed["600001.SH"]["headroom"]
    assert hr_closed["mode"] == "next_day"
    assert hr_closed["binding_window"] == "10d"
    assert hr_closed["limit_triggers_severe"] is True
    # 10d 期初为 10.0，100% 触线前复权价=20.0，安全涨幅=20/19-1，原始触发价=20*(38/19)=40.0
    assert hr_closed["severe_cap_pct"] == pytest.approx(20.0 / 19.0 - 1.0, abs=1e-6)
    assert hr_closed["severe_trigger_price"] == pytest.approx(40.0, abs=0.01)
    assert "headroom" not in by_sym_closed["600002.SH"]

    # 2) include_headroom=False 时不计算、不附带 headroom
    res_no_hr = abnormal_moves.build_overview(repo, min_closeness=0, include_headroom=False)
    assert all("headroom" not in r for r in res_no_hr["rows"])

    # 3) 盘中有效报价：返回准确 today 模式 headroom；缺 change_pct (data_gap) 行不附带 headroom
    live_df = pl.DataFrame({
        "symbol": ["600001.SH", "600002.SH"],
        "name": ["盘中正常", "盘中缺涨跌幅"],
        "close": [18.5 * 1.05, 18.5],
        "raw_close": [37.0 * 1.05, 37.0],
        "change_pct": [0.05, None],
        "quote_ts": pl.Series([ts, ts], dtype=pl.Int64),
        "turnover_rate": [3.0, 3.0],
    })
    repo_live = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_enriched_latest=lambda: (live_df, today))
    quotes_ok = SimpleNamespace(get_index_quotes=lambda: _current_quote("000002.SH", 0.0, today))
    res_live = abnormal_moves.build_overview(repo_live, quotes_ok, min_closeness=0)
    by_sym_live = {r["symbol"]: r for r in res_live["rows"]}
    hr_live = by_sym_live["600001.SH"]["headroom"]
    assert hr_live["mode"] == "today"
    assert hr_live["binding_window"] == "10d"
    assert hr_live["severe_cap_pct"] == pytest.approx(20.0 / 18.5 - 1.0, abs=1e-6)
    assert hr_live["severe_trigger_price"] == pytest.approx(40.0, abs=0.01)
    assert by_sym_live["600002.SH"]["status"] == "data_gap"
    assert "headroom" not in by_sym_live["600002.SH"]

    # 4) 盘中缺当日基准指数 (pending_benchmark)：不得按指数平盘假设下发 headroom
    quotes_missing = SimpleNamespace(get_index_quotes=lambda: pl.DataFrame())
    res_pending = abnormal_moves.build_overview(repo_live, quotes_missing, min_closeness=0)
    by_sym_pending = {r["symbol"]: r for r in res_pending["rows"]}
    assert by_sym_pending["600001.SH"]["status"] == "pending_benchmark"
    assert by_sym_pending["600001.SH"]["price_gap"] == "pending_benchmark"
    assert "headroom" not in by_sym_pending["600001.SH"]
    assert "headroom" not in by_sym_pending["600002.SH"]
