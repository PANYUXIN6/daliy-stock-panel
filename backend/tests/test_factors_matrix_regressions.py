"""回归测试：因子 DSL、扩展/私有因子注册表并发、矩阵数值稳定与基本面快照。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from types import MappingProxyType, SimpleNamespace

import numpy as np
import polars as pl

from app.backtest.fundamentals import (
    attach_fundamental_factors,
    clear_fundamental_snapshot_cache,
    load_fundamental_snapshot,
)
from app.backtest.matrix import (
    MarketDataMatrix,
    _matrix_rolling_corr,
    _matrix_rolling_skew,
    build_basic_filter_mask,
)
from app.factors import ext_factors
from app.factors.dsl import FACTOR_COLUMN, compile_formula
from app.factors.registry import all_factors, get_factor


def _sample_panel() -> pl.DataFrame:
    rows = []
    base = date(2025, 1, 2)
    for sym, offset in (("600000.SH", 10.0), ("000001.SZ", 20.0), ("300001.SZ", 30.0)):
        for i in range(15):
            close = offset + i * 0.5 + (0.2 if i % 2 == 0 else -0.1)
            rows.append({
                "symbol": sym,
                "date": base + timedelta(days=i),
                "open": close - 0.1,
                "high": close + 0.3,
                "low": close - 0.3,
                "close": close,
                "volume": 1000.0 + i * 50.0,
                "amount": close * (1000.0 + i * 50.0),
                "turnover_rate": 1.0 + i * 0.1,
            })
    return pl.DataFrame(rows).sort(["symbol", "date"])


def test_dsl_winsorize_optional_k_and_nested_cross_and_nested_ts():
    panel = _sample_panel()

    # 1. winsorize(close) 省略 k 不抛 IndexError
    c1 = compile_formula("winsorize(close)")
    assert c1.ok and c1.frame_transform is not None
    out1 = c1.frame_transform(panel)
    assert out1 is not None and out1[FACTOR_COLUMN].is_not_null().sum() > 0

    # 2. 嵌套截面 rank(zscore(ts_mean(close, 5))) 逐阶段计算且不泄漏 __tsfx_*__ 列
    c2 = compile_formula("rank(zscore(ts_mean(close, 5)))")
    assert c2.ok and c2.frame_transform is not None
    out2 = c2.frame_transform(panel)
    assert out2 is not None
    assert not any(col.startswith("__tsfx_") for col in out2.columns)
    assert out2[FACTOR_COLUMN].is_not_null().sum() > 0

    # 3. ts_* 嵌套二元/函数包裹内层 ts_* 不产生双 .over("symbol")
    for formula in (
        "ts_std(close / ts_delay(close, 1) - 1, 5)",
        "ts_mean(abs(ts_delta(close, 1)), 5)",
        "ts_mean(if_else(ts_delta(close, 1) > 0, close, 0), 5)",
    ):
        compiled = compile_formula(formula)
        assert compiled.ok and compiled.frame_transform is not None, formula
        out = compiled.frame_transform(panel)
        assert out is not None and out[FACTOR_COLUMN].is_not_null().sum() > 0, formula


def test_ext_factors_concurrent_sync_and_lazy_get_factor(tmp_path, monkeypatch):
    from app import config as app_config
    from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField

    monkeypatch.setattr(app_config.settings, "data_dir", tmp_path)
    ext_factors.invalidate_ext_caches(tmp_path, keep_strategy_cache=True)
    ExtConfigStore(tmp_path).upsert(ExtConfig(
        id="conc", label="并发测试", mode="snapshot",
        fields=[ExtField(name="score", dtype="float", label="分")],
    ))
    ext_factors.invalidate_ext_caches(tmp_path, keep_strategy_cache=True)

    # 并发调用 get_factor / ensure_synced / all_factors 不得抛错或短暂丢失
    def worker(_i: int):
        ext_factors.ensure_synced(tmp_path)
        spec = get_factor("ext_conc_score")
        assert spec is not None
        ids = {s.id for s in all_factors()}
        assert "ext_conc_score" in ids

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(24)))

    ext_factors.invalidate_ext_caches(tmp_path, keep_strategy_cache=True)
    ExtConfigStore(tmp_path).delete("conc")
    ext_factors.ensure_synced(tmp_path)


def test_matrix_rolling_corr_and_skew_float64_precision():
    # 量级 1e7 + 微小波动: float32 朴素 E[X^2]-E[X]^2 会灾难性相消
    t = np.arange(30, dtype=np.float64)
    x = (1e7 + t * 100.0).astype(np.float32)[:, None]
    y = (1e7 + t * 200.0 + 50.0).astype(np.float32)[:, None]
    valid = np.ones_like(x, dtype=bool)
    corr = _matrix_rolling_corr(x, y, valid, 20)
    assert np.isfinite(corr[-1, 0])
    assert abs(float(corr[-1, 0]) - 1.0) < 1e-4

    # 偏度在大均值小波动上同样保持数值稳定
    skew_series = (1e6 + np.array([1, 1, 1, 1, 1, 1, 1, 1, 1, 100] * 3, dtype=np.float64)).astype(np.float32)[:, None]
    skew = _matrix_rolling_skew(skew_series, 10)
    assert np.isfinite(skew[-1, 0])
    assert float(skew[-1, 0]) > 2.0


def test_matrix_basic_filter_bound_no_cross_symbol_drift():
    def _mk(symbols, total_shares):
        n_rows = 2
        n_syms = len(symbols)
        close = np.full((n_rows, n_syms), 10.0, dtype=np.float32)
        return MarketDataMatrix(
            timestamps=np.array([1, 2], dtype=np.int64),
            timestamp_labels=("2025-01-02", "2025-01-03"),
            session_ids=np.array([1, 2], dtype=np.int64),
            symbols=tuple(symbols),
            names=tuple(symbols),
            open=close, high=close, low=close, close=close,
            volume=np.full((n_rows, n_syms), 1000.0, dtype=np.float32),
            tradable=np.ones((n_rows, n_syms), dtype=bool),
            limit_up_locked=np.zeros((n_rows, n_syms), dtype=bool),
            limit_down_locked=np.zeros((n_rows, n_syms), dtype=bool),
            fields=MappingProxyType({
                "raw_close": close,
                "total_shares": np.asarray(total_shares, dtype=np.float32),
            }),
        )

    cfg = {"enabled": True, "market_cap_min": 1e8}
    single = _mk(["000001.SZ"], [[np.nan], [np.nan]])
    batch = _mk(["000001.SZ", "600000.SH"], [[np.nan, 1e9], [np.nan, 1e9]])
    mask_single = build_basic_filter_mask(single, cfg)
    mask_batch = build_basic_filter_mask(batch, cfg)
    # 无论单股还是与有效股同批，缺值股均 fail-closed 一致拦截
    assert not mask_single.any()
    assert not mask_batch[:, 0].any()
    assert mask_batch[:, 1].all()


def test_fundamentals_attach_drops_internal_cols_and_caches_snapshot(tmp_path):
    panel = pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH"],
        "date": [date(2025, 5, 1), date(2025, 5, 2)],
        "raw_close": [10.0, 10.5],
    }).sort(["symbol", "date"])
    snap = pl.DataFrame({
        "symbol": ["600000.SH"],
        "period_end": ["2025-03-31"],
        "announce_date": ["2025-04-30"],
        "bps": [5.0],
        "roe": [12.0],
    })
    first = attach_fundamental_factors(panel, snap, ["pb_latest"])
    assert "_announce" not in first.columns
    assert "bps" not in first.columns
    assert "pb_latest" in first.columns
    # 二次附加另一组因子不发生列碰撞
    second = attach_fundamental_factors(first, snap, ["roe_latest"])
    assert "_announce" not in second.columns
    assert "roe" not in second.columns
    assert second["roe_latest"].to_list() == [12.0, 12.0]

    # 版本目录签名缓存: 空目录命中 None 缓存, 写入后自动刷新
    clear_fundamental_snapshot_cache()
    assert load_fundamental_snapshot(tmp_path) is None
    vdir = tmp_path / "financials" / "versions" / "metrics"
    vdir.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["600000.SH"],
        "source": ["tickflow"],
        "period_end": ["2025-03-31"],
        "available_date": ["2025-04-30"],
        "observed_at": ["2025-04-30T18:00:00+08:00"],
        "availability_basis": ["source_update"],
        "disclosure_type": ["formal"],
        "bps": [5.0],
        "roe": [12.0],
    }).write_parquet(vdir / "part.parquet")
    loaded = load_fundamental_snapshot(tmp_path)
    assert loaded is not None and loaded.height == 1


def test_trial_nonempty_requests_raw_close_and_consecutive_limit_ups(monkeypatch):
    from app.api import backtest as backtest_api
    from app.api import factors as factors_api

    captured: list[list[str] | None] = []
    rows = []
    base = date(2025, 1, 2)
    for i in range(65):
        close = 10.0 + i * 0.1
        rows.append({
            "symbol": "600000.SH",
            "date": base + timedelta(days=i),
            "open": close - 0.1,
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "raw_close": close,
            "volume": 1000.0,
            "amount": close * 1000.0,
            "turnover_rate": 1.0,
            "consecutive_limit_ups": 1 if i % 10 == 0 else 0,
        })
    panel = pl.DataFrame(rows).sort(["symbol", "date"])

    class _FakeEngine:
        def load_panel(self, symbols, start, end, columns=None, asset_type="stock"):
            captured.append(list(columns) if columns is not None else None)
            return panel.select([c for c in (columns or panel.columns) if c in panel.columns])

    monkeypatch.setattr(backtest_api, "_get_engine", lambda _req: _FakeEngine())
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    factors_api._trial_nonempty(req, "raw_close + limit_up_count_60d")
    assert captured
    assert "raw_close" in (captured[-1] or [])
    assert "consecutive_limit_ups" in (captured[-1] or [])
