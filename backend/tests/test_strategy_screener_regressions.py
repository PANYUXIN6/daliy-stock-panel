"""回归测试：策略引擎/配置/内置策略与选股缓存性能修复。"""
from __future__ import annotations

from datetime import date, timedelta
from types import MappingProxyType, SimpleNamespace

import numpy as np
import polars as pl
import pytest
from fastapi import HTTPException

from app.api import strategy as strategy_api
from app.backtest.matrix import MarketDataMatrix
from app.services import screener as screener_svc
from app.services import screener_snapshots
from app.strategy.builtin import (
    active_limit_gene,
    broken_board_recovery,
    ma_convergence_breakout,
    macd_below_zero_revival,
    platform_consolidation_breakout,
)
from app.strategy.engine import StrategyDataContext, StrategyEngine


def _mk_matrix(
    close: np.ndarray,
    *,
    high: np.ndarray | None = None,
    low: np.ndarray | None = None,
    volume: np.ndarray | None = None,
    limit_up_locked: np.ndarray | None = None,
    extra_fields: dict[str, np.ndarray] | None = None,
) -> MarketDataMatrix:
    t, n = close.shape
    base = date(2025, 1, 2)
    labels = tuple((base + timedelta(days=i)).isoformat() for i in range(t))
    fields = {"raw_close": close}
    if extra_fields:
        fields.update(extra_fields)
    return MarketDataMatrix(
        timestamps=np.arange(t, dtype=np.int64),
        timestamp_labels=labels,
        session_ids=np.arange(t, dtype=np.int64),
        symbols=tuple(f"60000{i}.SH" for i in range(n)),
        names=tuple(f"股票{i}" for i in range(n)),
        open=close,
        high=close if high is None else high,
        low=close if low is None else low,
        close=close,
        volume=np.full((t, n), 1000.0, dtype=np.float32) if volume is None else volume,
        tradable=np.isfinite(close),
        limit_up_locked=np.zeros((t, n), dtype=bool) if limit_up_locked is None else limit_up_locked,
        limit_down_locked=np.zeros((t, n), dtype=bool),
        fields=MappingProxyType(fields),
    )


def test_builtin_strategies_nan_safety_and_logic():
    # 1. ma_convergence_breakout: 首 k 行 NaN 不得经 astype(bool) 变成 True
    t = 25
    close = np.full((t, 1), np.nan, dtype=np.float32)
    # 仅最后 3 日有数据 (上市 3 日新股), 远不足 ma20 + squeeze_days
    close[-3:, 0] = [10.0, 10.0, 11.0]
    m1 = _mk_matrix(close, volume=np.full((t, 1), 1000.0, dtype=np.float32))
    sig1 = ma_convergence_breakout.MATRIX_STRATEGY.compute_signals(m1, {"squeeze_days": 5})
    assert not sig1.entry.any()

    # 2. active_limit_gene.required_fields() 必须包含 consecutive_limit_ups
    assert "consecutive_limit_ups" in active_limit_gene.MATRIX_STRATEGY.required_fields()

    # 3. broken_board_recovery: 必须满足前序连板>=2 + 断板1-2天, 单日涨停不得触发
    t3 = 10
    c3 = np.full((t3, 2), 10.0, dtype=np.float32)
    c3[-1, :] = 11.0
    v3 = np.full((t3, 2), 1000.0, dtype=np.float32)
    v3[-1, :] = 3000.0  # vol_ratio >= 1.5
    lu = np.zeros((t3, 2), dtype=bool)
    lu[-1, :] = True
    consec = np.zeros((t3, 2), dtype=np.float32)
    # col 0: 无连板仅单日涨停; col 1: t-2 为 2 连板, t-1 断板(0), t 反包涨停
    consec[-3, 1] = 2.0
    consec[-2, 1] = 0.0
    consec[-1, 1] = 1.0
    m3 = _mk_matrix(c3, volume=v3, limit_up_locked=lu, extra_fields={"consecutive_limit_ups": consec})
    sig3 = broken_board_recovery.MATRIX_STRATEGY.compute_signals(m3, {})
    assert sig3.entry[-1, 0] == 0
    assert sig3.entry[-1, 1] == 1

    # 4. platform_consolidation_breakout & macd_below_zero_revival: 上市不足窗口天数的新股不得绕过窗口
    t4 = 15
    c4 = np.full((t4, 1), np.nan, dtype=np.float32)
    c4[-3:, 0] = [10.0, 10.0, 10.5]  # 仅 3 天数据
    v4 = np.full((t4, 1), 1000.0, dtype=np.float32)
    v4[-1, 0] = 3000.0
    m4 = _mk_matrix(c4, high=c4 + 0.1, low=c4 - 0.1, volume=v4)
    sig_plat = platform_consolidation_breakout.MATRIX_STRATEGY.compute_signals(m4, {"platform_days": 10})
    assert not sig_plat.entry.any()
    sig_macd = macd_below_zero_revival.MATRIX_STRATEGY.compute_signals(m4, {"low_window": 10})
    assert not sig_macd.entry.any()


def test_save_config_validates_children_and_cascades_invalidation(tmp_path):
    from app.services.user_context import UserContext, user_scope

    sdir = tmp_path / "strats"
    sdir.mkdir()
    (sdir / "leaf_a.py").write_text(
        'META = {"id": "leaf_a", "name": "叶A", "asset_types": ["stock"], "timeframes": ["1d"]}\n'
        'import polars as pl\n'
        'def filter(df, params): return pl.col("close") > 0\n',
        encoding="utf-8",
    )
    (sdir / "comp_parent.py").write_text(
        'META = {"id": "comp_parent", "name": "叠加父", "asset_types": ["stock"], "timeframes": ["1d"],'
        ' "children": [{"strategy_id": "leaf_a", "weight": 1.0}]}\n'
        'EXECUTION_BACKEND = "composite"\n',
        encoding="utf-8",
    )
    engine = StrategyEngine(strategy_dirs=[sdir])

    invalidated: list[str | None] = []
    monitor = SimpleNamespace(invalidate_strategy_state=lambda sid: invalidated.append(sid))
    runtime = SimpleNamespace(strategy_engine=engine, monitor_engine=monitor, paper_monitor_engine=None)
    state = SimpleNamespace(
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
        strategy_engine=engine,
        user_runtimes=SimpleNamespace(get=lambda _owner: runtime),
    )
    req = SimpleNamespace(app=SimpleNamespace(state=state))

    with user_scope(UserContext("a" * 32, "admin", tmp_path)):
        # 自引用 children 必须被 400 拒绝
        with pytest.raises(HTTPException) as exc:
            strategy_api.save_config(
                strategy_api.SaveConfigRequest(
                    strategy_id="comp_parent",
                    overrides={"children": [{"strategy_id": "comp_parent", "weight": 1.0}]},
                ),
                req,
            )
        assert exc.value.status_code == 400

        # 修改叶策略必须级联失效父叠加策略
        strategy_api.save_config(
            strategy_api.SaveConfigRequest(strategy_id="leaf_a", overrides={"params": {"k": 2}}),
            req,
        )
        assert "leaf_a" in invalidated
        assert "comp_parent" in invalidated

        # _run_composite_strategy 必须按 pool 过滤
        df = pl.DataFrame({
            "symbol": ["600001.SH", "000002.SZ"],
            "date": [date(2025, 5, 2), date(2025, 5, 2)],
            "close": [10.0, 20.0],
            "amount": [1e8, 1e8],
        })
        ctx = StrategyDataContext(asset_type="stock", timeframe="1d", as_of=date(2025, 5, 2), current=df)
        res = engine.run("comp_parent", ctx, pool=["600001.SH"])
        assert [r["symbol"] for r in res.rows] == ["600001.SH"]


def test_screener_recent_ipo_hits_repo_cache_without_full_scan(tmp_path):
    today = date(2025, 6, 10)
    # 600001 有 25 根 K，次新股 301999 上市仅 5 天只有 4 根 K
    rows = []
    for i in range(25):
        rows.append({"symbol": "600001.SH", "date": today - timedelta(days=25 - i), "close": 10.0})
    for i in range(4):
        rows.append({"symbol": "301999.SZ", "date": today - timedelta(days=4 - i), "close": 20.0})
    cached_df = pl.DataFrame(rows)
    instruments = pl.DataFrame({
        "symbol": ["600001.SH", "301999.SZ"],
        "name": ["老股", "次新股"],
        "listing_date": ["2010-01-01", (today - timedelta(days=5)).isoformat()],
    })

    class _FakeRepo:
        def __init__(self):
            self.store = SimpleNamespace(data_dir=tmp_path)

        def get_enriched_history(self, target_date, lookback_days):
            return cached_df

        def get_instruments_asset(self, asset_type):
            return instruments

    svc = screener_svc.ScreenerService(_FakeRepo(), asset_type="stock")
    svc._assert_integrity = lambda *_a, **_kw: None
    called_compute = False

    def _boom(*_a, **_kw):
        nonlocal called_compute
        called_compute = True
        raise AssertionError("should hit 0ms repo cache")

    svc._compute_history = _boom
    out = svc._load_enriched_history(today, 20)
    assert not called_compute
    assert out.height == cached_df.height


def test_screener_snapshots_per_user_invalidation(tmp_path):
    from app.services.user_context import UserContext, user_scope

    u1 = UserContext("1" * 32, "admin", tmp_path)
    u2 = UserContext("2" * 32, "admin", tmp_path)
    with user_scope(u1):
        screener_snapshots.write(tmp_path, {"stock:1d": {"s1": {"total": 1}}})
        assert screener_snapshots.read(tmp_path)["stock:1d"]["s1"]["total"] == 1
    with user_scope(u2):
        screener_snapshots.write(tmp_path, {"stock:1d": {"s2": {"total": 2}}})
        assert screener_snapshots.read(tmp_path)["stock:1d"]["s2"]["total"] == 2

    # 失效 u1 不得清空 u2 的内存缓存
    screener_snapshots.forget_user_cache(tmp_path, u1.id)
    with screener_snapshots._CACHE_LOCK:
        keys = set(screener_snapshots._SNAPSHOT_CACHE.keys())
    with user_scope(u2):
        assert str(screener_snapshots.path(tmp_path)) in keys
    with user_scope(u1):
        assert str(screener_snapshots.path(tmp_path)) not in keys
