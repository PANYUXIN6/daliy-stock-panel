"""显式策略、因子和独立研究 worker 在计算之前准备财务输入。"""
import asyncio
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from test_financial_demand import env as env

from app.custom.assistant.tools import ToolContext, execute_assistant_tool, summarize_tool_result
from app.services import financial_demand as demand
from app.services.screener import ScreenerService
from app.strategy.engine import StrategyDataContext, StrategyEngine


def frame():
    return pl.DataFrame({"symbol": ["600000.SH"], "date": [date(2026, 9, 1)],
                         "open": [10.], "high": [11.], "low": [9.], "close": [10.],
                         "volume": [1000.], "amount": [10000.]})


def test_factor_frame_prepares_before_materializing_and_preserves_time_gate(env):
    panel = demand.prepare_factor_frame(env.root, frame(), ["net_margin_latest"])
    assert panel["net_margin_latest"].item() == 10.
    assert env.fetch.call_count == 1
    earlier = frame().with_columns(pl.lit(date(2026, 8, 1)).alias("date"))
    panel = demand.prepare_factor_frame(env.root, earlier, ["net_margin_latest"])
    # 尚未到新一期可用日，仍只能使用上年已公布的 50/800。
    assert panel["net_margin_latest"].item() == 6.25
    assert env.fetch.call_count == 1


def test_strategy_command_prepares_only_selected_pool_and_read_context_does_not_fetch(env, authenticated_actor):
    folder = env.root / "test-strategies"
    folder.mkdir()
    (folder / "financial.py").write_text('''import polars as pl
META = {"id": "financial_test", "name": "financial_test", "scoring": {"net_margin_latest": 1}}
BASIC_FILTER = {"enabled": False}
REQUIRED_FEATURES = {"net_margin_latest"}
LOOKBACK_DAYS = 1
def filter(df, params):
    return pl.col("close") >= 10
''')
    engine = StrategyEngine(strategy_dirs=[folder])
    service = ScreenerService(env.repo)
    current = pl.concat([frame(), frame().with_columns(pl.lit("000001.SZ").alias("symbol"))])
    plain = service.build_strategy_context(engine, date(2026, 9, 1), ["financial_test"], current=current)
    assert "net_margin_latest" not in plain.current.columns
    env.fetch.assert_not_called()
    env.repo.enriched_latest_date = lambda: date(2026, 9, 1)
    env.repo.get_enriched_latest_asset = lambda asset_type, end: (current, end)
    env.repo.get_instruments_asset = lambda asset_type: pl.DataFrame()

    def assistant_run():
        response = asyncio.run(execute_assistant_tool(
            "run_strategy", {"strategy_id": "financial_test"},
            ToolContext(engine=engine, repo=env.repo, data_dir=env.root),
        ))
        assert response["ok"], response
        return response["result"]

    current = current.with_columns(
        pl.when(pl.col("symbol") == "600000.SH").then(10.).otherwise(9.).alias("close")
    )
    missing = assistant_run()
    assert missing["status"] == "missing_financial_data" and missing["total"] is None
    summary = summarize_tool_result("run_strategy", {"ok": True, "result": missing})
    assert "0/1" in summary and "net_margin_latest" in summary and "命中 0 只" not in summary
    assert missing["financial_data_gaps"] == [{
        "strategy_id": "financial_test", "candidate_count": 1, "covered_count": 0,
        "factor_covered_counts": {"net_margin_latest": 0}, "missing_factors": ["net_margin_latest"],
    }]
    env.fetch.assert_not_called()
    prepared = service.build_strategy_context(engine, date(2026, 9, 1), ["financial_test"], current=current,
                                               prepare_financials=True, pool=["600000.SH"])
    assert env.fetch.call_args.args[:2] == ("income", ["600000.SH"])
    assert prepared.current.filter(pl.col("symbol") == "600000.SH")["net_margin_latest"].item() == 10.
    assert prepared.current.filter(pl.col("symbol") == "000001.SZ")["net_margin_latest"].item() is None

    env.fetch.reset_mock()
    regular = engine.run("financial_test", prepared)
    assistant = assistant_run()
    assert "financial_data_gaps" not in assistant and assistant["rows"][0]["score"] == 50
    assert assistant["total"] == regular.total == 1
    assert assistant["rows"][0]["symbol"] == regular.rows[0]["symbol"] == "600000.SH"
    assert assistant["rows"][0]["score"] == regular.rows[0]["score"]
    env.fetch.assert_not_called()

    # 市场里有一只有财报，但它已被筛掉；只统计真正进入评分的另一只。
    current = current.with_columns((19. - pl.col("close")).alias("close"))
    assert assistant_run()["financial_data_gaps"] == missing["financial_data_gaps"]
    current = current.with_columns(pl.lit(9.).alias("close"))
    empty = assistant_run()
    assert empty["total"] == 0 and "financial_data_gaps" not in empty
    env.fetch.assert_not_called()


def test_matrix_financial_coverage_uses_signal_and_pool_on_target_date():
    engine = StrategyEngine(strategy_dirs=[Path(__file__).parents[1] / "app/strategy/builtin"])
    day = date(2026, 9, 1)
    frame_a = frame().with_columns(pl.lit(9.).alias("open"), pl.lit(None, dtype=pl.Float64).alias("net_margin_latest"))
    frame_b = frame_a.with_columns(pl.lit("000001.SZ").alias("symbol"), pl.lit(12.).alias("net_margin_latest"))
    panel = pl.concat([frame_a, frame_b])
    context = StrategyDataContext("stock", "1d", day, current=panel, history=panel,
                                  local_financial_factors=frozenset({"net_margin_latest"}))
    kwargs = {"params": {"use_open_gap_filter": False, "use_change_filter": False},
              "overrides": {"basic_filter": {"enabled": False}, "scoring_replace": True, "scoring": {"net_margin_latest": 1}}}
    result = engine.run("strong_open", context, pool=["600000.SH"], **kwargs)
    assert result.total == 0
    assert result.financial_data_gaps[0]["candidate_count"] == 1
    assert result.financial_data_gaps[0]["factor_covered_counts"] == {"net_margin_latest": 0}
    covered = engine.run("strong_open", context, **kwargs)
    assert covered.financial_data_gaps == []
    assert covered.scores == {"000001.SZ": 50.}


@pytest.mark.parametrize("strategy,index", [("earnings_breakout_gap", 40), ("earnings_breakout_pullback", 42)])
def test_earnings_preparation_only_fetches_price_candidates(env, strategy, index):
    from test_earnings_breakout import bars
    first = bars().with_columns(pl.lit(1000.).alias("volume"), pl.lit(10000.).alias("amount"))
    flat = first.with_columns(pl.lit("000001.SZ").alias("symbol"), pl.lit(10.).alias("open"),
                              pl.lit(10.2).alias("high"), pl.lit(9.8).alias("low"), pl.lit(10.).alias("close"))
    prices = pl.concat([first, flat])
    env.repo.get_daily_batch = lambda symbols, start, end, columns=None: prices.filter(pl.col("date") <= end).select(columns)
    engine = StrategyEngine(strategy_dirs=[Path(__file__).parents[1] / "app/strategy/builtin"])
    target = first["date"][index]
    demand.prepare_strategies(env.repo, engine, [strategy], prices.filter(pl.col("date") == target), target)
    assert env.fetch.call_count == 1
    assert env.fetch.call_args.args[:2] == ("income", ["600000.SH"])


def test_formula_save_validation_prepares_financial_inputs(env, monkeypatch, authenticated_actor):
    from app.factors import trial as factors_trial
    monkeypatch.setattr(factors_trial, "load_trial_panel", lambda *args, **kwargs: frame())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=env.repo)))
    factors_trial._trial_nonempty(request, "net_margin_latest")
    assert env.fetch.call_count == 1


def test_guest_strategy_and_factor_preparation_skip_remote_fetch(env, monkeypatch):
    from app.config import settings
    from app.services.auth import AuthStore
    from app.services.user_context import UserContext, user_scope

    monkeypatch.setattr(settings, "data_dir", env.root)
    store = AuthStore(env.root)
    store.bootstrap("admin", "initial-password")
    guest = store.create_user("guest", "temp-password")
    token, _ = store.login("guest", "temp-password", "test", "")
    token, _ = store.change_password(token, "temp-password", "changed-password")

    folder = env.root / "guest-strategies"
    folder.mkdir()
    (folder / "financial.py").write_text('''import polars as pl
META = {"id": "financial_guest", "name": "financial_guest", "scoring": {"net_margin_latest": 1}}
BASIC_FILTER = {"enabled": False}
REQUIRED_FEATURES = {"net_margin_latest"}
LOOKBACK_DAYS = 1
def filter(df, params):
    return pl.col("close") >= 10
''')
    engine = StrategyEngine(strategy_dirs=[folder])
    service = ScreenerService(env.repo)
    current = frame()

    with user_scope(UserContext(guest["id"], "guest", env.root, session_token=token)):
        ctx = service.build_strategy_context(
            engine, date(2026, 9, 1), ["financial_guest"],
            current=current, prepare_financials=True, pool=["600000.SH"],
        )
        assert ctx.local_financial_factors == frozenset({"net_margin_latest"})
        env.fetch.assert_not_called()

        panel = demand.prepare_factor_frame(env.root, current, ["net_margin_latest"])
        assert panel["net_margin_latest"].item() is None
        env.fetch.assert_not_called()
