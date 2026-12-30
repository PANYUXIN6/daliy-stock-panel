"""巨潮公告 20s 有界预取、确定性催化打标与 ext_news_catalyst 扩展表测试。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.data_providers import cninfo_announcements as cninfo
from app.market_time import CN_TZ
from app.services import recap_catalysts, recap_memories, stock_announcements
from app.services.evening_report_rules import SELECTION_POLICY_VERSION
from app.services.evening_report_store import EveningReportStore, atomic_json


def _setup_evening_branches(data_dir: Path, as_of: str, branches_leaders: dict[str, list[str]]) -> list[dict]:
    branches = []
    records = []
    memberships = []
    for idx, (sid, syms) in enumerate(branches_leaders.items(), start=1):
        bname = f"分支{idx}"
        branches.append({"id": sid, "name": bname, "rank": idx, "score": 90.0 - idx})
        for rank_i, sym in enumerate(syms):
            memberships.append({"symbol": sym, "sector_id": sid, "sector_name": bname})
            records.append({
                "symbol": sym,
                "name": f"标的{sym[:6]}",
                "selected": rank_i == 0,
                "observation": {
                    "primary_branch": {"id": sid, "name": bname},
                    "pool": {"id": "A" if rank_i == 0 else "C", "reason_code": None},
                    "niche": {"id": "dragon" if rank_i == 0 else "relay"},
                    "decision": {"comparison_eligible": True, "comparison_group": f"{sid}:dragon", "rank_within_niche": rank_i + 1, "steps": []},
                    "eligibility": {"inputs": {}},
                    "data_completeness": {"missing_fields": []},
                    "values": {"effective_identity_score": 90.0 - rank_i * 10.0, "amount": 5e8},
                },
            })
    store = EveningReportStore(data_dir)
    store.save_readiness(as_of, {
        "complete": True,
        "classifications": [{"kind": "concept", "memberships": memberships}],
    })
    store.save(as_of, {
        "trade_date": as_of,
        "selection_policy_version": SELECTION_POLICY_VERSION,
        "branches": branches,
        "selected": [r["symbol"] for r in records if r["selected"]],
        "records": records,
        "audit": {},
    }, {"stock_generation": "g1", "cutoff": "16:00"})
    return [{"sector_id": b["id"], "sector_name": b["name"]} for b in branches]


def test_keyword_classifier_all_six_categories():
    assert recap_catalysts.classify_announcement_title("关于股票交易严重异常波动停牌核查的公告") == "regulatory_halt"
    assert recap_catalysts.classify_announcement_title("控股股东减持股份预披露公告") == "negative_supply"
    assert recap_catalysts.classify_announcement_title("2026年半年度业绩快报：净利润同比下降30%") == "negative_supply"
    assert recap_catalysts.classify_announcement_title("股票交易异常波动暨风险提示公告") == "abnormal_clarification"
    assert recap_catalysts.classify_announcement_title("2026年三季度业绩预增公告") == "earnings_positive"
    assert recap_catalysts.classify_announcement_title("关于中标重大合同的公告") == "business_catalyst"
    assert recap_catalysts.classify_announcement_title("关于召开2026年第一次临时股东大会的通知") == "routine"


def test_today_prefetch_uses_30m_cache_and_enforces_causal_cutoff_and_budget(tmp_path, monkeypatch):
    today = date(2026, 10, 20)
    now = datetime(2026, 10, 20, 16, 10, tzinfo=CN_TZ)
    monkeypatch.setattr(recap_catalysts, "cn_today", lambda: today)
    monkeypatch.setattr(recap_catalysts, "cn_now", lambda: now)

    branches = _setup_evening_branches(tmp_path, "2026-10-20", {
        "S1": ["000001.SZ", "000002.SZ"],
        "S2": ["600001.SH"],
    })

    # 预写 000001.SZ < 30m 新鲜共享缓存（含一条未来日期 2026-10-21 公告用于检验因果过滤）
    atomic_json(
        tmp_path / "announcements" / "stocks" / "000001.SZ.json",
        {
            "symbol": "000001.SZ",
            "fetched_at": (now - timedelta(minutes=10)).isoformat(),
            "window": {"start": "2026-10-06", "end": "2026-10-23"},
            "items": [
                {"id": "1", "title": "2026年业绩预增公告", "published_date": "2026-10-19", "published_at": "2026-10-19 18:00"},
                {"id": "2", "title": "关于中标重大合同的公告", "published_date": "2026-10-21", "published_at": "2026-10-21 08:00"},
                {"id": "3", "title": "董事会决议公告", "published_date": "2026-10-18", "published_at": None},
            ],
        },
    )

    refreshed: list[str] = []

    def fake_refresh(data_dir: Path, symbol: str, _before_write):
        refreshed.append(symbol)
        if symbol == "000002.SZ":
            raise cninfo.AnnouncementSourceError("timeout")
        payload = {
            "symbol": symbol,
            "fetched_at": now.isoformat(),
            "window": {"start": "2026-10-06", "end": "2026-10-23"},
            "items": [{"id": "9", "title": "董事会日常公告", "published_date": "2026-10-19", "published_at": None}],
        }
        atomic_json(data_dir / "announcements" / "stocks" / f"{symbol}.json", payload)
        return payload

    monkeypatch.setattr(stock_announcements, "refresh", fake_refresh)
    res = recap_catalysts.prefetch_recap_announcements(tmp_path, "2026-10-20", budget_s=20.0)
    assert refreshed == ["000002.SZ", "600001.SH"]  # 000001.SZ 命中 30m 缓存不重拉
    assert res["coverage_status"] == "partial"
    assert res["cached"] == 1 and res["fetched"] == 1 and res["failed"] == 1

    # 校验三态分支状态与 branch_catalysts_ready
    nc = recap_catalysts.build_branch_news_catalyst(
        tmp_path, "2026-10-20", branches, evening_report=EveningReportStore(tmp_path).get("2026-10-20", view=False),
    )
    assert nc["coverage_status"] == "partial"
    # S1: 000001.SZ 有业绩预增 (未来 10-21 公告已被严格过滤)，但 000002.SZ 失败 -> covered=1 < total=2
    s1 = nc["branches"]["S1"]
    assert s1["status"] == "has_items"
    assert s1["covered_leaders"] == 1 and s1["total_leaders"] == 2
    assert [it["title"] for it in s1["items"]] == ["2026年业绩预增公告"]
    # S2: 600001.SH 成功且仅 routine -> no_recent_material_announcement
    s2 = nc["branches"]["S2"]
    assert s2["status"] == "no_recent_material_announcement"
    assert s2["covered_leaders"] == 1 and s2["total_leaders"] == 1
    assert s2["items"] == []
    # 因 S1 covered_leaders < total_leaders -> branch_catalysts_ready 必须为 False
    assert recap_memories.DATA_FACT_REGISTRY["branch_catalysts_ready"].check(
        {"top_branches": branches, "news_catalyst": nc}
    ) is False


def test_historical_prefetch_does_not_overwrite_today_cache_and_merges_ext_news(tmp_path, monkeypatch):
    monkeypatch.setattr(recap_catalysts, "cn_today", lambda: date(2026, 10, 25))
    monkeypatch.setattr(recap_catalysts, "cn_now", lambda: datetime(2026, 10, 25, 16, 10, tzinfo=CN_TZ))

    branches = _setup_evening_branches(tmp_path, "2026-10-20", {"S1": ["000001.SZ"]})

    today_cache_path = tmp_path / "announcements" / "stocks" / "000001.SZ.json"
    today_sentinel = {
        "symbol": "000001.SZ",
        "fetched_at": "2026-10-25T16:00:00+08:00",
        "window": {"start": "2026-10-11", "end": "2026-10-28"},
        "items": [{"id": "future", "title": "今日最新公告", "published_date": "2026-10-25"}],
    }
    atomic_json(today_cache_path, today_sentinel)

    monkeypatch.setattr(stock_announcements, "_org_id", lambda *_a: "org123")
    called_windows: list[tuple[date, date]] = []

    def fake_fetch_items(_sym, _org, start: date, end: date):
        called_windows.append((start, end))
        return [
            {"id": "h1", "title": "关于签署重大合同的公告", "published_date": "2026-10-18", "published_at": "2026-10-18 19:00"},
            {"id": "h2", "title": "越界未来公告", "published_date": "2026-10-22", "published_at": "2026-10-22 09:00"},
        ]

    monkeypatch.setattr(cninfo, "fetch_items", fake_fetch_items)
    res = recap_catalysts.prefetch_recap_announcements(tmp_path, "2026-10-20", budget_s=20.0)
    assert res["coverage_status"] == "complete"
    assert called_windows == [(date(2026, 10, 15), date(2026, 10, 20))]
    # 今日共享缓存完全未被覆写
    assert json.loads(today_cache_path.read_text(encoding="utf-8")) == today_sentinel
    # 写入独立历史日期缓存且已截断越界公告
    hist_path = tmp_path / "announcements" / "recap_history" / "2026-10-20" / "000001.SZ.json"
    assert hist_path.exists()
    assert [it["id"] for it in json.loads(hist_path.read_text(encoding="utf-8"))["items"]] == ["h1"]

    # 写入可选扩展表 ext_news_catalyst（含当日 + 未来日分区），验证仅归并 date <= as_of
    for ds, title in (("2026-10-20", "算力产业链重磅政策落地"), ("2026-10-22", "未来快讯不得穿越")):
        p = tmp_path / "ext_data" / "ext_news_catalyst" / "timeseries" / f"date={ds}" / "part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame([{
            "date": ds,
            "published_at": f"{ds} 14:30",
            "title": title,
            "category": "business_catalyst",
            "symbols": "000001.SZ",
            "concepts": "分支1",
            "source": "cls",
        }]).write_parquet(p)

    nc = recap_catalysts.build_branch_news_catalyst(
        tmp_path, "2026-10-20", branches, evening_report=EveningReportStore(tmp_path).get("2026-10-20", view=False),
    )
    assert nc["ext_news_enabled"] is True
    assert nc["coverage_status"] == "complete"
    titles = [it["title"] for it in nc["branches"]["S1"]["items"]]
    assert "算力产业链重磅政策落地" in titles
    assert "关于签署重大合同的公告" in titles
    assert "未来快讯不得穿越" not in titles
    assert "越界未来公告" not in titles
    assert recap_memories.DATA_FACT_REGISTRY["branch_catalysts_ready"].check(
        {"top_branches": branches, "news_catalyst": nc}
    ) is True


def test_prefetch_timeout_marks_branch_fetch_unavailable_and_caps_at_20(tmp_path, monkeypatch):
    today = date(2026, 10, 20)
    monkeypatch.setattr(recap_catalysts, "cn_today", lambda: today)
    monkeypatch.setattr(recap_catalysts, "cn_now", lambda: datetime(2026, 10, 20, 16, 10, tzinfo=CN_TZ))

    branches = _setup_evening_branches(tmp_path, "2026-10-20", {
        f"S{i}": [f"000{i}{j:02d}.SZ" for j in range(1, 5)]
        for i in range(1, 6)
    })
    # budget_s=0 -> 全部超时，零网络调用
    monkeypatch.setattr(stock_announcements, "refresh", lambda *_a: pytest.fail("budget=0 不应发网络请求"))
    res = recap_catalysts.prefetch_recap_announcements(tmp_path, "2026-10-20", budget_s=0.0)
    assert res["total_targets"] == 15  # 5 分支 × 前 3 领涨 = 15
    assert res["timed_out"] == 15
    assert res["coverage_status"] == "cached_only"

    nc = recap_catalysts.build_branch_news_catalyst(
        tmp_path, "2026-10-20", branches, evening_report=EveningReportStore(tmp_path).get("2026-10-20", view=False),
    )
    assert all(b["status"] == "fetch_unavailable" and b["covered_leaders"] == 0 for b in nc["branches"].values())
    assert recap_memories.DATA_FACT_REGISTRY["branch_catalysts_ready"].check(
        {"top_branches": branches, "news_catalyst": nc}
    ) is False
