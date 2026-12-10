"""后端基础设施收敛重构的契约回归测试。"""
from __future__ import annotations

import ast
import math
from datetime import date, datetime
from pathlib import Path

import polars as pl
import pytest
from fastapi import HTTPException

from app.api import ext_data as ext_data_api
from app.api import pipeline as pipeline_api
from app.data_providers.normalizer import (
    ADJ_DETAIL_COLS,
    CANONICAL_DAILY_COLS,
    normalize_adj_factors,
    normalize_daily,
)
from app.services import ext_data as ext_data_service
from app.services import job_runner, kline_sync
from app.services.daily_coverage import DailyCoverage
from app.services.fs_utils import sanitize_json_value, sanitize_records


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_no_service_or_job_imports_api_pipeline():
    app_root = Path(__file__).resolve().parents[1] / "app"
    targets = [
        app_root / "services" / "job_runner.py",
        app_root / "services" / "postmarket.py",
        app_root / "services" / "evening_report_jobs.py",
        app_root / "services" / "etf_flow_sync.py",
        app_root / "jobs" / "daily_pipeline.py",
    ]
    for path in targets:
        modules = _imported_modules(path)
        assert not any(m == "app.api.pipeline" or m.startswith("app.api.pipeline.") for m in modules), (
            f"{path.name} 不应反向依赖 app.api.pipeline: {modules}"
        )
    assert pipeline_api.submit_job is job_runner.submit_job
    assert pipeline_api._submit_job is job_runner.submit_job
    assert pipeline_api.finalize_market_data is job_runner.finalize_market_data
    assert pipeline_api._tasks is job_runner._tasks


def test_normalizer_daily_dedup_duplicate_cols_coverage_and_quote_ts():
    day = date(2026, 9, 10)
    official = pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ", "000002.SZ"],
        "date": [day, day, day],
        "trade_date": [day, day, day],  # 同时存在时不触发 DuplicateError
        "open": [10.0, 10.5, 0.0],
        "high": [11.0, 11.5, 0.0],
        "low": [9.5, 10.0, 0.0],
        "close": [10.2, 11.2, 8.0],
        "volume": [100.0, 200.0, 0.0],
        "amount": [1000.0, 2000.0, 0.0],
    })
    cov = DailyCoverage(day)
    full = normalize_daily(official, coverage=cov)
    assert full.height == 1
    assert full["close"][0] == pytest.approx(11.2)
    assert "000001.SZ" in cov.active
    assert "000002.SZ" in cov.halted

    snapshot = official.with_columns(pl.Series("timestamp", [1700000000000, 1700000001000, 1700000002000]))
    snap_out = normalize_daily(snapshot)
    assert snap_out["quote_ts"][0] == 1700000001000

    canonical = kline_sync._normalize_daily(snapshot)
    assert canonical.columns == CANONICAL_DAILY_COLS
    assert canonical["close"][0] == pytest.approx(11.2)


def test_normalizer_adj_factors_handles_duplicate_columns_and_dedup():
    raw = pl.DataFrame({
        "symbol": ["600519.SH", "600519.SH"],
        "date": [date(2026, 6, 26), date(2026, 6, 26)],
        "timestamp": [1782403200000, 1782403200000],
        "adj_factor": [1.01, 1.02],
        "ex_factor": [1.02, 1.03],
        "dividend": [20.0, 28.0],
    })
    out = normalize_adj_factors(raw)
    assert out.height == 1
    assert out["ex_factor"][0] == pytest.approx(1.03)
    assert out["dividend"][0] == pytest.approx(28.0)
    assert set(out.columns) <= {"symbol", "trade_date", "ex_factor", *ADJ_DETAIL_COLS}
    assert kline_sync._normalize_adj_factor(raw).equals(out)


def test_sanitize_json_value_and_records():
    nested = {
        "a": float("nan"),
        "b": [1.5, float("inf"), float("-inf"), {"d": date(2026, 1, 2)}],
        "t": (datetime(2026, 1, 2, 9, 30), math.nan),
    }
    cleaned = sanitize_json_value(nested, isoformat_dates=True)
    assert cleaned == {
        "a": None,
        "b": [1.5, None, None, {"d": "2026-01-02"}],
        "t": ["2026-01-02T09:30:00", None],
    }
    records = sanitize_records(
        [{"symbol": "000001.SZ", "roe": float("nan"), "pe": 12.5}],
        exclude_keys=("symbol",),
    )
    assert records == [{"roe": None, "pe": 12.5}]


def test_ext_data_service_raises_value_error_and_api_maps_to_400(tmp_path: Path):
    cfg = ext_data_service.ExtConfig(
        id="demo",
        label="Demo",
        mode="timeseries",
        fields=[ext_data_service.ExtField("symbol", "string"), ext_data_service.ExtField("v", "float")],
    )
    part = tmp_path / "ext_data" / "demo" / "timeseries" / "date=2026-09-10"
    part.mkdir(parents=True)
    pl.DataFrame({"symbol": ["000001.SZ"], "v": [1.0]}).write_parquet(part / "part.parquet")

    df, active = ext_data_service.read_ext_dataframe(cfg, tmp_path)
    assert active == "2026-09-10" and df.height == 1

    with pytest.raises(ValueError, match="日期格式错误"):
        ext_data_service.read_ext_dataframe(cfg, tmp_path, snapshot_date="../escape")
    with pytest.raises(ValueError, match="过滤字段不存在"):
        ext_data_service.apply_row_filters(df, ["missing:1"])
    with pytest.raises(ValueError, match="排序字段不存在"):
        ext_data_service.apply_row_sort(df, "missing")

    with pytest.raises(HTTPException) as exc:
        ext_data_api._read_ext_dataframe(cfg, tmp_path, snapshot_date="../escape")
    assert exc.value.status_code == 400
