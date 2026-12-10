import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest
from test_evening_report_storage import rejected_inputs
from test_sector_review import market as market

from app.custom.assistant.catalog import TOOLS, evening_report, structure
from app.custom.assistant.catalog import market as market_tools
from app.custom.assistant.catalog.base import ToolContext
from app.services import evening_report_jobs, financial_demand, rps_rotation
from app.services.evening_report_engine import build_report
from app.services.evening_report_store import EveningReportStore


@pytest.mark.parametrize("query", ["平安", "000001", "payh", "银行业"])
def test_search_local_instruments_and_membership(monkeypatch, query):
    stock = pl.DataFrame({"symbol": ["000001.SZ"], "code": ["000001"], "name": ["平安银行"]})
    repo = SimpleNamespace(
        get_instruments_asset=lambda kind: stock if kind == "stock" else pl.DataFrame()
    )

    def tags(repo, kind):
        return pl.DataFrame(
            {"_sym_up": ["000001"], kind: ["银行业" if kind == "industry" else "金融"]}
        ), 1

    monkeypatch.setattr(rps_rotation, "_load_concept_map_df", tags)
    result = TOOLS["search_securities"].handler({"query": query}, ToolContext(repo=repo))
    assert result["count"] == 1
    assert result["rows"][0] == {
        **stock.to_dicts()[0],
        "asset_type": "stock",
        "industry": ["银行业"],
        "concept": ["金融"],
    }


def test_evening_archive_selection_competition_and_rejection(tmp_path, monkeypatch):
    inputs = rejected_inputs()
    report = EveningReportStore(tmp_path).save(inputs.trade_date, build_report(inputs), {})
    day = date.fromisoformat(inputs.trade_date)
    tomorrow = day + timedelta(days=1)
    monkeypatch.setattr(evening_report, "cn_today", lambda: tomorrow)
    monkeypatch.setattr(evening_report_jobs, "status", lambda root, date: {"status": "waiting"})
    ctx = ToolContext(data_dir=tmp_path)
    summary = evening_report.get_evening_report({}, ctx)
    assert summary["actual_report_date"] == inputs.trade_date
    assert summary["today_status"]["status"] == "waiting"
    assert len(summary["branches"]) == 5
    assert {r["symbol"] for r in summary["records"]} == set(report["selected"])
    assert [t["rank"] for t in summary["branches"]] == list(range(1, 6))
    assert all("P6" in t["dims"] and "members" not in t for t in summary["branches"])
    for selected in (True, False):
        row = next(row for row in report["records"] if row["selected"] == selected)
        evidence = evening_report.explain_evening_stock({"symbol": row["symbol"]}, ctx)
        assert evidence["observation"] == row["observation"]
        assert evidence["selected"] == selected
        if not selected:
            holders = evidence["quota_holders"]
            assert all(r["primary_branch"] == evidence["primary_branch"] and
                       r["niche"]["id"] == evidence["niche"]["id"] for r in holders)
            assert len(evidence["competitors"]) <= 3
            assert all(r["symbol"] != row["symbol"] for r in evidence["competitors"])
    audit = evening_report.explain_evening_stock({"symbol": "000003.SZ"}, ctx)
    assert audit["record"]["decision"]["steps"][0]["status"] == "failed"
    assert audit["record"]["hard_checks"]["正常交易"] is False
    assert audit["branches"] and "dims" in audit["branches"][0]
    for args, context in [
        ({"date": str(tomorrow)}, ctx),
        ({}, ToolContext(data_dir=tmp_path, report_date=str(tomorrow))),
    ]:
        waiting = evening_report.get_evening_report(args, context)
        assert waiting["status"] == "waiting" and waiting["actual_report_date"] is None


def test_v1_archive_only_summarizes_confirmed_entries_in_rank_order(tmp_path):
    store = EveningReportStore(tmp_path)
    day = "2026-11-03"
    version = "a" * 32

    def sector(i, entered, rank):
        return {
            "id": f"concept:{i}",
            "sector_name": str(i),
            "source": "concept",
            "entry": {"value": entered},
            "ecology": {"rank": rank},
            "scores": {"stock": "x" * 32000},
        }

    sectors = [sector(i, False, i) for i in range(5)]
    sectors += [sector(5, None, 1), sector(6, True, None), sector(7, True, 3), sector(8, True, 2)]
    (store.root / "reports").mkdir(parents=True, exist_ok=True)
    (store.root / "archive").mkdir(exist_ok=True)
    (store.root / "reports" / f"{day}.json").write_text(
        json.dumps(
            {"versions": [{"kind": "original", "version": version, "rule_version": "evening-v1"}]}
        )
    )
    (store.root / "archive" / f"{version}.json").write_text(
        json.dumps({"date": day, "rule_version": "evening-v1", "sectors": sectors, "records": []})
    )
    result = evening_report.get_evening_report({"date": day}, ToolContext(data_dir=tmp_path))
    assert result["actual_report_date"] is None
    assert "records" not in result
    assert len(json.dumps(result, ensure_ascii=False)) < 3000


@pytest.mark.parametrize("mode", ["countertrend", "event"])
def test_review_filters_all_rows_before_count_and_limit(monkeypatch, mode):
    from app.services import sector_review

    rows = []
    snapshot = SimpleNamespace(payload={"rows": rows})
    monkeypatch.setattr(sector_review, "get_snapshot", lambda *args, **kwargs: snapshot)
    tool = TOOLS["get_sector_review"].handler
    args, ctx = {"mode": mode}, ToolContext()

    def row(i, eligible, classification, candidate):
        return {
            "sector_id": str(i),
            "eligible_for_comparison": eligible,
            "classification": classification,
            "candidate": candidate,
        }

    rows.extend(row(i, False, "countertrend_up", True) for i in range(16))
    rows.append(row(16, True, "pending", None))
    rows.append(row(160, True, "lagging_in_rise", False))
    assert tool(args, ctx)["matching_count"] == 0
    rows.extend([row(17, True, "resilient", False), row(18, True, "relative_leader", True)])
    rows.extend(row(i, True, "countertrend_up", True) for i in range(19, 35))
    result = tool(args, ctx)
    if mode == "countertrend":
        assert result["matching_count"] == 18
        assert [r["sector_id"] for r in result["rows"]] == [str(i) for i in [17, 18, *range(19, 32)]]
    else:
        assert result["matching_count"] == 17
        assert [r["sector_id"] for r in result["rows"]] == [str(i) for i in [18, *range(19, 33)]]


@pytest.mark.parametrize("mode", ["countertrend", "event"])
def test_review_fixed_members_by_return(market, mode):
    args = {"mode": mode, "kind": "industry", "sector_query": "一级", "as_of": str(market.days[82])}
    if mode == "event":
        args["event_date"] = str(market.days[80])
    result = TOOLS["get_sector_review"].handler(args, ToolContext(repo=market.repo))
    assert result["matching_count"] == 1 and result["coverage"] and "warnings" in result
    members = result["members"]["rows"]
    assert {r["symbol"] for r in members} == set(market.symbols)
    assert all(r["formation_eligible"] and r["observations"] for r in members)
    assert [r["window_return"] for r in members] == sorted(
        (r["window_return"] for r in members), reverse=True
    )


@pytest.mark.usefixtures("authenticated_actor")
def test_structure_intraday_and_missing_financials(tmp_path, monkeypatch):
    day = date(2026, 11, 27)
    symbol = "000001.SZ"
    frame = pl.DataFrame(
        {
            "date": [day - timedelta(days=1)],
            "symbol": [symbol],
            "open": [10.0],
            "high": [12.0],
            "low": [9.0],
            "close": [11.0],
            "volume": [100.0],
            "bull_bear_line": [10.0],
        }
    )
    live = frame.with_columns(
        pl.lit(day).alias("date"), pl.lit(11.0).alias("bull_bear_line"), pl.lit(12.0).alias("close")
    )
    repo = SimpleNamespace(
        get_daily_asset=lambda *args, **kwargs: frame,
        get_name_map=lambda symbols: {},
        resolve_asset_type=lambda symbol: "stock",
        get_financial_versions=lambda *args: pl.DataFrame(),
    )
    quotes = SimpleNamespace(get_enriched_today=lambda: (live, day))
    monkeypatch.setattr(market_tools, "cn_today", lambda: day)
    monkeypatch.setattr(structure, "cn_today", lambda: day)
    demand = Mock(side_effect=ValueError("未配置数据源"))
    monkeypatch.setattr(financial_demand, "fetch_stock_history", demand)
    result = structure.inspect_stock_structure(
        {"symbol": symbol, "sections": ["lines", "earnings"]},
        ToolContext(repo=repo, quote_service=quotes, data_dir=tmp_path, capabilities=object()),
    )
    assert (
        result["financial_note"] == "未配置数据源" and result["earnings"]["status"] == "no_versions"
    )
    assert demand.call_args.args[2:] == (symbol, "income")
    assert result["bar_status"] == "intraday_live" and result["lines"]["streak"] == 1
    assert result["lines"]["deviations"]["close_vs_bull_bear_line"] == pytest.approx(
        12 / 11 - 1, abs=0.0001
    )
    assert result["lines"]["pierced_and_held"][-1]["date"] == str(day)
    assert result["charts"][0]["bull_bear_line"] == [10.0, 11.0]


@pytest.mark.usefixtures("authenticated_actor")
async def test_cold_factor_tool_does_not_warm_global_indicators(tmp_path, monkeypatch):
    from app.custom.assistant.tools import execute_assistant_tool
    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore(tmp_path))
    refresh = Mock()
    monkeypatch.setattr(repo, "_refresh_enriched", refresh)
    result = await execute_assistant_tool(
        "get_factor_values", {"factor": "change_pct"}, ToolContext(repo=repo)
    )
    assert not result["ok"] and "未知工具" in result["error"]
    refresh.assert_not_called()
    repo.get_enriched_latest()
    refresh.assert_called_once()


@pytest.mark.parametrize("returned, start", [(False, "2026-01-16"), (True, "2026-01-28")])
def test_confirmed_box_chart_and_gap_evidence(tmp_path, monkeypatch, returned, start):
    from test_box_oscillation import established, prices

    data = established()
    if returned:
        extra = prices([113.5, 105]).with_columns(pl.col("date") + pl.duration(days=data.height))
        data = pl.concat([data, extra])
    data = data.with_columns(
        pl.lit("600000.SH").alias("symbol"),
        pl.lit(100.0).alias("volume"),
        pl.lit(10000.0).alias("amount"),
    )
    end = data["date"][-1]
    monkeypatch.setattr(market_tools, "cn_today", lambda: end)
    monkeypatch.setattr(structure, "cn_today", lambda: end)
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_daily_asset=lambda *args, **kwargs: data,
        get_name_map=lambda _: {},
        resolve_asset_type=lambda _: "stock",
    )
    result = structure.inspect_stock_structure(
        {"symbol": "600000.SH", "sections": ["boxes", "gaps"]}, ToolContext(repo=repo)
    )
    box = result["boxes"]["active"]
    assert box["thresholds"]["touch_tolerance"] > 0
    assert result["charts"][0]["active_box"] == {
        "lower": box["lower"],
        "upper": box["upper"],
        "start_date": start,
    }
    assert result["gaps"]["status"] == "ready" and result["gaps"]["as_of"] == str(end)
    assert result["price_basis"] == "qfq"


@pytest.mark.usefixtures("authenticated_actor")
def test_financial_demand_only_for_stocks_and_reload(tmp_path, monkeypatch):
    from app.services import financial_sync

    symbol = "600000.SH"
    frame = pl.DataFrame({"symbol": [symbol], "period_end": ["2026-09-30"], "net_income": [120.0]})
    get_table = Mock(side_effect=[pl.DataFrame(), frame, pl.DataFrame()])
    monkeypatch.setattr(financial_sync, "get_financial_df", get_table)
    monkeypatch.setattr(financial_demand, "history_start", lambda *args: None)
    fetch = Mock(return_value={"reused": True})
    monkeypatch.setattr(financial_demand, "fetch_stock_history", fetch)

    def query(symbol, asset):
        return TOOLS["get_financials"].handler(
            {"symbol": symbol, "table": "income"},
            ToolContext(
                repo=SimpleNamespace(resolve_asset_type=lambda _: asset),
                capabilities=object(),
                data_dir=tmp_path,
            ),
        )

    assert query(symbol, "stock")["rows"][0]["net_income"] == 120
    assert query("510300.SH", "etf")["rows"] == []
    assert fetch.call_count == 1 and fetch.call_args.args[2:] == (symbol, "income")


def test_guest_financial_and_structure_tools_skip_remote_fetch(tmp_path, monkeypatch):
    from app.config import settings
    from app.services import financial_sync
    from app.services.auth import AuthStore
    from app.services.user_context import UserContext, user_scope

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    store = AuthStore(tmp_path)
    store.bootstrap("admin", "initial-password")
    guest = store.create_user("guest", "temp-password")
    token, _ = store.login("guest", "temp-password", "test", "")
    token, _ = store.change_password(token, "temp-password", "changed-password")

    monkeypatch.setattr(financial_sync, "get_financial_df", lambda *args: pl.DataFrame())
    monkeypatch.setattr(financial_demand, "history_start", lambda *args: None)
    fetch = Mock()
    monkeypatch.setattr(financial_demand, "fetch_stock_history", fetch)

    with user_scope(UserContext(guest["id"], "guest", tmp_path, session_token=token)):
        res = TOOLS["get_financials"].handler(
            {"symbol": "600000.SH", "table": "income"},
            ToolContext(
                repo=SimpleNamespace(resolve_asset_type=lambda _: "stock"),
                capabilities=object(),
                data_dir=tmp_path,
            ),
        )
    assert res["financial_note"] == "本地暂无，补采仅限管理员"
    assert res["rows"] == []
    fetch.assert_not_called()


@pytest.mark.parametrize(
    "hour, stored_hour, live_hour, expected_price, status",
    [
        (13, 11, 12, 12.0, "intraday_live"),
        (13, 12, 11, 10.0, "intraday_live"),
        (16, None, 14, 10.0, "closed"),
    ],
)
def test_daily_fields_and_snapshot_precedence(
    monkeypatch, hour, stored_hour, live_hour, expected_price, status
):
    from app.market_time import CN_TZ

    now = datetime(2026, 11, 27, hour, tzinfo=CN_TZ)
    day = now.date()

    def timestamp(h):
        return now.replace(hour=h).timestamp() * 1000 if h else None

    history = pl.DataFrame(
        {
            "symbol": ["000001.SZ"],
            "date": [day],
            "close": [10.0],
            "raw_close": [11.0],
            "quote_ts": [timestamp(stored_hour)],
        }
    )
    live = history.with_columns(
        pl.lit(12.0).alias("close"),
        pl.lit(13.0).alias("raw_close"),
        pl.lit(timestamp(live_hour)).alias("quote_ts"),
    )
    monkeypatch.setattr(market_tools, "cn_today", lambda: day)
    monkeypatch.setattr(market_tools, "cn_now", lambda: now)
    ctx = ToolContext(
        repo=SimpleNamespace(
            resolve_asset_type=lambda _: "stock",
            get_daily_asset=lambda *a: history,
            get_name_map=lambda _: {},
        ),
        quote_service=SimpleNamespace(get_enriched_today=lambda: (live, day)),
    )
    result = TOOLS["get_stock_daily"].handler({"symbol": "000001.SZ", "fields": ["raw_close"]}, ctx)
    assert result["latest_bar_status"] == status
    assert (
        result["rows"][0]["close"] == expected_price
        and result["rows"][0]["raw_close"] == expected_price + 1
    )
    with pytest.raises(ValueError, match="fields"):
        TOOLS["get_stock_daily"].handler({"symbol": "000001.SZ", "fields": ["unknown_column"]}, ctx)
