"""概念/行业轮动信号预计算 (_compute_rotation_signals) 单元测试。"""
from __future__ import annotations

from app.services.concept_rotation_analyzer import _compute_rotation_signals

# dates 与服务口径一致: 最新在最前
_DATES = ["2026-01-09", "2026-01-08", "2026-01-07", "2026-01-06", "2026-01-05"]


def _column(names_pcts: list[tuple[str, float]]) -> list[list]:
    return [[name, pct] for name, pct in names_pcts]


def _baseline_columns() -> dict[str, list[list]]:
    """每日 40 个陪跑概念, 排名稳定, 用于把待测概念挤到指定名次。"""
    filler = [(f"陪跑{i:02d}", 0.01 - i * 0.0001) for i in range(40)]
    return {d: _column(filler) for d in _DATES}


def test_missing_early_days_do_not_shift_ranks_forward():
    """概念只在最近两日出现时, 缺失日必须补在时间轴左端 (早期), 不能补在右端。

    补位若一律追加到列表末尾, "只在最近两日上榜且排第一"的新晋概念会被读成
    "早期第一、最新掉出榜外", 从而被误判为退潮。
    """
    columns = _baseline_columns()
    for d, pct in (("2026-01-09", 0.09), ("2026-01-08", 0.08)):
        columns[d] = _column([("新晋题材", pct)]) + columns[d]

    signals = _compute_rotation_signals(_DATES, columns)
    by_name = {
        item["concept"]: item
        for group in signals.values()
        for item in group
    }
    assert "新晋题材" in by_name
    # ranks[0]=最早日, ranks[-1]=最新日: 最早两日缺席(999), 最近两日排第一
    assert by_name["新晋题材"]["ranks"] == [999, 999, 999, 1, 1]

    rising = [item["concept"] for item in signals["rising"]]
    fading = [item["concept"] for item in signals["fading"]]
    assert "新晋题材" in rising
    assert "新晋题材" not in fading


def test_missing_recent_days_pad_at_the_right_end():
    """概念只在最早两日出现时, 缺失日补在时间轴右端 (最新)。"""
    columns = _baseline_columns()
    for d, pct in (("2026-01-05", 0.09), ("2026-01-06", 0.08)):
        columns[d] = _column([("退潮题材", pct)]) + columns[d]

    signals = _compute_rotation_signals(_DATES, columns)
    by_name = {
        item["concept"]: item
        for group in signals.values()
        for item in group
    }
    assert "退潮题材" in by_name
    assert by_name["退潮题材"]["ranks"] == [1, 1, 999, 999, 999]
    assert "退潮题材" in [item["concept"] for item in signals["fading"]]


def test_fake_rank_std_institutional_hot_money_keys_removed():
    """废除 rank_std 伪映射: 不再输出 institutional / hot_money 分组。"""
    columns = _baseline_columns()
    for d in _DATES:
        columns[d] = _column([("稳居第一", 0.04)]) + columns[d]
    signals = _compute_rotation_signals(_DATES, columns)
    assert "institutional" not in signals
    assert "hot_money" not in signals
    assert {"capacity_institutional", "elastic_speculative", "balanced_mixed"} <= set(signals)


def test_mutually_exclusive_three_way_capital_classification():
    """三档互斥 if/elif/else 归类: 零跨章重叠, 小盘机构抢筹优先归入大容量/机构并附注。"""
    from app.services.concept_rotation_analyzer import _build_user_prompt

    columns = _baseline_columns()
    featured = [
        ("大容量主线", 0.05),
        ("小盘机构抢筹", 0.048),
        ("短线弹性涨停", 0.045),
        ("小盘涨幅主导", 0.043),
        ("中段均衡", 0.041),
        ("少量机构试水", 0.040),
    ]
    for d in _DATES:
        columns[d] = _column(featured) + columns[d]

    metrics = {
        "大容量主线": {
            "core_cap_amount_share": 0.42,
            "org_net_buy_hits": 0,
            "top5_limit_up_share": 0.80,
            "small_cap_gain_share": 0.90,
        },
        "小盘机构抢筹": {
            "core_cap_amount_share": 0.12,
            "org_net_buy_hits": 3,
            "top5_limit_up_share": 0.80,
            "small_cap_gain_share": 0.90,
        },
        "短线弹性涨停": {
            "core_cap_amount_share": 0.10,
            "org_net_buy_hits": 0,
            "top5_limit_up_share": 0.60,
            "small_cap_gain_share": 0.20,
        },
        "小盘涨幅主导": {
            "core_cap_amount_share": 0.15,
            "org_net_buy_hits": None,
            "top5_limit_up_share": 0.20,
            "small_cap_gain_share": 0.75,
        },
        "中段均衡": {
            "core_cap_amount_share": 0.28,
            "org_net_buy_hits": 0,
            "top5_limit_up_share": 0.80,
            "small_cap_gain_share": 0.80,
        },
        "少量机构试水": {
            "core_cap_amount_share": 0.10,
            "org_net_buy_hits": 2,
            "top5_limit_up_share": 0.80,
            "small_cap_gain_share": 0.80,
        },
    }

    signals = _compute_rotation_signals(_DATES, columns, sector_metrics=metrics)
    cap_names = {it["concept"] for it in signals["capacity_institutional"]}
    ela_names = {it["concept"] for it in signals["elastic_speculative"]}
    bal_names = {it["concept"] for it in signals["balanced_mixed"]}

    assert cap_names == {"大容量主线", "小盘机构抢筹"}
    assert ela_names == {"短线弹性涨停", "小盘涨幅主导"}
    assert bal_names == {"中段均衡", "少量机构试水"}
    # 严格互斥, 零交集
    assert not (cap_names & ela_names)
    assert not (cap_names & bal_names)
    assert not (ela_names & bal_names)

    grab_item = next(it for it in signals["capacity_institutional"] if it["concept"] == "小盘机构抢筹")
    assert grab_item.get("capital_note") == "中小盘机构席位抢筹"
    big_item = next(it for it in signals["capacity_institutional"] if it["concept"] == "大容量主线")
    assert "capital_note" not in big_item

    prompt = _build_user_prompt(signals, {}, 5, _DATES, "", kind="concept", dragon_tiger_available=True)
    assert "中小盘机构席位抢筹" in prompt
    assert "缺少可用本地龙虎榜机构缓存" not in prompt


def test_sector_capital_metrics_concept_and_industry_levels_with_dragon_tiger(tmp_path, monkeypatch):
    """验证 concept 与 L1/L2/L3 industry 成员映射 + kline_daily_enriched + dragon_tiger org 精确计算。"""
    import json
    from types import SimpleNamespace

    import polars as pl

    from app.services import concept_rotation_analyzer as cra
    from app.services import rps_rotation

    # 构造 5 日 enriched 数据:
    # 600001.SH (大容量: 5日均额 30亿), 000001.SZ (中小盘: 5日均额 5亿, 有涨停),
    # 300001.SZ (中小盘: 5日均额 4亿, 3天登龙虎榜机构净买 > 0)
    rows = []
    for d in _DATES:
        rows.extend([
            {"symbol": "600001.SH", "date": d, "amount": 3.0e9, "change_pct": 0.03, "signal_limit_up": False},
            {"symbol": "000001.SZ", "date": d, "amount": 0.5e9, "change_pct": 0.06, "signal_limit_up": d == "2026-01-09"},
            {"symbol": "300001.SZ", "date": d, "amount": 0.4e9, "change_pct": 0.05, "signal_limit_up": False},
        ])
    enriched_df = pl.DataFrame(rows)

    dt_dir = tmp_path / "dragon_tiger"
    dt_dir.mkdir(parents=True)
    for d in ("2026-01-09", "2026-01-08", "2026-01-07"):
        (dt_dir / f"date={d}.json").write_text(
            json.dumps({
                "state": "ok",
                "org": {
                    "stock_items": [
                        {"thscode": "300001.SZ", "org_net_value": 5e7},
                        # 机构净卖出不计入
                        {"thscode": "000001.SZ", "org_net_value": -2e7},
                    ]
                },
            }),
            encoding="utf-8",
        )

    class _FakeRepo:
        store = SimpleNamespace(data_dir=tmp_path)

        def get_enriched_range(self, start, end, columns=None):
            return enriched_df

    concept_map = pl.DataFrame({
        "_sym_up": ["600001.SH", "000001.SZ", "300001.SZ"],
        "concept": ["算力硬件", "题材弹性", "小盘机构"],
    })
    industry_map = pl.DataFrame({
        "_sym_up": ["600001.SH", "000001.SZ", "300001.SZ"],
        "industry": [
            "电子-半导体-数字芯片",
            "电子-消费电子-模组",
            "医药-化学制药-原料药",
        ],
    })

    def fake_load_map(repo, kind="concept"):
        if kind == "industry":
            return industry_map, 3
        return concept_map, 3

    monkeypatch.setattr(rps_rotation, "_load_concept_map_df", fake_load_map)

    # 1. kind="concept"
    metrics_c, dt_ok = cra._compute_sector_capital_metrics(_FakeRepo(), _DATES, kind="concept")
    assert dt_ok is True
    assert metrics_c["算力硬件"]["core_cap_amount_share"] == 1.0
    assert metrics_c["算力硬件"]["org_net_buy_hits"] == 0
    assert metrics_c["题材弹性"]["core_cap_amount_share"] == 0.0
    assert metrics_c["题材弹性"]["org_net_buy_hits"] == 0
    assert metrics_c["题材弹性"]["top5_limit_up_share"] == 1.0
    assert metrics_c["小盘机构"]["core_cap_amount_share"] == 0.0
    assert metrics_c["小盘机构"]["org_net_buy_hits"] == 3

    assert cra._classify_capital_style(metrics_c["算力硬件"]) == ("capacity_institutional", None)
    assert cra._classify_capital_style(metrics_c["题材弹性"]) == ("elastic_speculative", None)
    assert cra._classify_capital_style(metrics_c["小盘机构"]) == ("capacity_institutional", "中小盘机构席位抢筹")

    # 2. kind="industry" level=1 (合并"电子") & level=2 (拆"半导体"/"消费电子") & level=3
    m_l1, _ = cra._compute_sector_capital_metrics(_FakeRepo(), _DATES, kind="industry", level=1)
    assert set(m_l1) == {"电子", "医药"}
    # 电子 = 600001(30e8) + 000001(5e8) => core share = 30/35 ≈ 0.8571
    assert abs(m_l1["电子"]["core_cap_amount_share"] - (30.0 / 35.0)) < 1e-3
    assert m_l1["医药"]["org_net_buy_hits"] == 3

    m_l2, _ = cra._compute_sector_capital_metrics(_FakeRepo(), _DATES, kind="industry", level=2)
    assert set(m_l2) == {"半导体", "消费电子", "化学制药"}
    assert m_l2["半导体"]["core_cap_amount_share"] == 1.0
    assert m_l2["消费电子"]["core_cap_amount_share"] == 0.0

    m_l3, _ = cra._compute_sector_capital_metrics(_FakeRepo(), _DATES, kind="industry", level=3)
    assert set(m_l3) == {"数字芯片", "模组", "原料药"}


def test_dragon_tiger_source_unavailable_or_missing_org_yields_none_and_honest_note(tmp_path, monkeypatch):
    """龙虎榜 state=='source_unavailable' 或缺 org 键时置 org_net_buy_hits=None 并输出诚实提示。"""
    import json
    from types import SimpleNamespace

    import polars as pl

    from app.services import concept_rotation_analyzer as cra
    from app.services import rps_rotation

    dt_dir = tmp_path / "dragon_tiger"
    dt_dir.mkdir(parents=True)
    (dt_dir / "date=2026-01-09.json").write_text(
        json.dumps({"state": "source_unavailable", "requested_date": "2026-01-09"}),
        encoding="utf-8",
    )
    (dt_dir / "date=2026-01-08.json").write_text(
        json.dumps({"state": "ok", "all": {"stock_items": []}}),  # 缺少 org 键
        encoding="utf-8",
    )

    enriched_df = pl.DataFrame([
        {"symbol": "000001.SZ", "date": d, "amount": 0.5e9, "change_pct": 0.05, "signal_limit_up": True}
        for d in _DATES
    ])

    class _FakeRepo:
        store = SimpleNamespace(data_dir=tmp_path)

        def get_enriched_range(self, start, end, columns=None):
            return enriched_df

    monkeypatch.setattr(
        rps_rotation,
        "_load_concept_map_df",
        lambda repo, kind="concept": (
            pl.DataFrame({"_sym_up": ["000001.SZ"], kind: ["纯容量缺龙虎"]}),
            1,
        ),
    )

    metrics, dt_ok = cra._compute_sector_capital_metrics(_FakeRepo(), _DATES, kind="concept")
    assert dt_ok is False
    assert metrics["纯容量缺龙虎"]["org_net_buy_hits"] is None

    columns = _baseline_columns()
    for d in _DATES:
        columns[d] = _column([("纯容量缺龙虎", 0.05)]) + columns[d]
    signals = cra._compute_rotation_signals(_DATES, columns, sector_metrics=metrics)
    assert [it["concept"] for it in signals["elastic_speculative"]] == ["纯容量缺龙虎"]

    prompt = cra._build_user_prompt(signals, {}, 5, _DATES, "", kind="concept", dragon_tiger_available=dt_ok)
    assert "缺少可用本地龙虎榜机构缓存" in prompt
    assert "仅按容量成交结构划分" in prompt


def test_analyze_rotation_stream_industry_end_to_end(tmp_path, monkeypatch):
    """端到端验证 analyze_rotation_stream 支持 kind='industry' 与 level=2 并正确注入三档互斥分组。"""
    import asyncio
    import json
    from types import SimpleNamespace

    import polars as pl

    from app.services import ai_provider, market_overview_builder, rps_rotation
    from app.services import concept_rotation_analyzer as cra

    enriched_df = pl.DataFrame([
        {"symbol": "600001.SH", "date": d, "amount": 3.0e9, "change_pct": 0.04, "signal_limit_up": False}
        for d in _DATES
    ] + [
        {"symbol": "000001.SZ", "date": d, "amount": 0.4e9, "change_pct": 0.06, "signal_limit_up": d == "2026-01-09"}
        for d in _DATES
    ])

    class _FakeRepo:
        store = SimpleNamespace(data_dir=tmp_path)

        def get_enriched_range(self, start, end, columns=None):
            return enriched_df

    monkeypatch.setattr(
        rps_rotation,
        "build_rps_rotation",
        lambda repo, days, kind, level: {
            "dates": _DATES,
            "columns": {d: [["半导体", 0.04], ["消费电子", 0.06]] for d in _DATES},
            "concept_count": 2,
        },
    )
    monkeypatch.setattr(
        rps_rotation,
        "_load_concept_map_df",
        lambda repo, kind="concept": (
            pl.DataFrame({
                "_sym_up": ["600001.SH", "000001.SZ"],
                kind: ["电子-半导体-数字芯片", "电子-消费电子-模组"],
            }),
            2,
        ),
    )
    monkeypatch.setattr(market_overview_builder, "build_market_overview", lambda *a, **k: {})
    monkeypatch.setattr(ai_provider, "ai_configured", lambda: True)

    captured: list[list[dict]] = []

    async def fake_stream(messages, **kwargs):
        captured.append(messages)
        yield "行业轮动客观分析"

    monkeypatch.setattr(ai_provider, "stream_ai_text", fake_stream)

    async def _run():
        return [
            json.loads(ev)
            async for ev in cra.analyze_rotation_stream(
                _FakeRepo(), days=7, focus="", kind="industry", level=2,
            )
        ]

    events = asyncio.run(_run())
    assert [e["type"] for e in events] == ["meta", "delta", "done"]
    sys_prompt = captured[0][0]["content"]
    user_prompt = captured[0][1]["content"]
    assert "行业" in sys_prompt
    assert "半导体" in user_prompt and "消费电子" in user_prompt
    assert "大容量/机构席位驱动" in user_prompt
    assert "中小盘弹性/短线游资博弈" in user_prompt
    assert "容量与弹性均衡共振" in user_prompt
    assert "缺少可用本地龙虎榜机构缓存" in user_prompt
