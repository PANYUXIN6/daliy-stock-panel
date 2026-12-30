"""AI 分析 prompt 指数 / ETF 文案测试。"""
from app.services.stock_analyzer import _build_user_prompt


def test_user_prompt_index_no_financials():
    prompt = _build_user_prompt(
        kline_tail=[{"date": "2026-07-24", "close": 3000.0}],
        fins={"metrics": [], "income": []},
        levels={}, close=3000.0, symbol="000001.SH", focus="",
        asset_type="index",
    )
    assert "指数" in prompt
    assert "Free 模式" not in prompt  # 指数无财务是常态, 不走 Free 文案


def test_user_prompt_etf_no_financials():
    """ETF 无上市公司财务是常态, 不得走股票 Free/未同步文案。

    指数分支已单独处理, ETF 若落入 else, 提示词会写成「Free 模式或尚未
    同步财务报表」, 模型按系统提示词第 4 节输出「财务接入中」, 用户会以为
    是套餐或同步问题, 而不是场内基金本来就没有公司报表。
    """
    prompt = _build_user_prompt(
        kline_tail=[{"date": "2026-07-24", "close": 4.12}],
        fins={"metrics": [], "income": []},
        levels={}, close=4.12, symbol="510300.SH", focus="",
        asset_type="etf",
    )
    assert "ETF" in prompt
    assert "Free 模式" not in prompt
    assert "尚未同步财务报表" not in prompt


# ===== 客观模拟盘持仓注入 (无操作建议, 严格区分不复权盈亏与前复权支撑距离) =====

def test_user_prompt_injects_paper_position():
    """模拟盘持有该标的: 纯客观输出持仓/可卖/成本/浮盈/支撑距离, 严禁出现操作建议。"""
    from app.services.stock_analyzer import _build_user_prompt, _paper_position_part

    part = _paper_position_part(
        [{"account_id": "default", "qty": 1000, "sellable_qty": 600, "avg_cost": 10.0}],
        close=11.0,
        raw_close=11.0,
        support_price=9.9,
    )
    assert "1000 股" in part
    assert "600 股" in part
    assert "10.000" in part
    assert "+10.00%" in part
    assert "10.00%" in part
    assert "模拟盘" in part
    for forbidden in ("持有", "减仓", "加仓", "可执行参考", "操作建议"):
        assert forbidden not in part

    prompt = _build_user_prompt(
        kline_tail=[{"date": "2026-07-24", "close": 11.0}],
        fins={"metrics": [], "income": []},
        levels={"sr": [{"value": 9.9, "side": "support", "label": "支撑"}]},
        close=11.0,
        symbol="600000.SH",
        focus="",
        paper_positions=[{"account_id": "default", "qty": 1000, "sellable_qty": 600, "avg_cost": 10.0}],
        raw_close=11.0,
    )
    assert "模拟盘" in prompt and "持仓 1000 股" in prompt and "600 股" in prompt


def test_paper_position_part_multi_account():
    """V2 多账户: 逐账户注入, 空仓账户跳过, 全空返回空串。"""
    from app.services.stock_analyzer import _paper_position_part

    part = _paper_position_part(
        [
            {"account_id": "a1", "qty": 100, "sellable_qty": 100, "avg_cost": 10.0},
            {"account_id": "a2", "qty": 0, "sellable_qty": 0, "avg_cost": 10.0},
            {"account_id": "a3", "qty": 200, "sellable_qty": 0, "avg_cost": 20.0},
        ],
        close=11.0, raw_close=11.0,
    )
    assert "账户 a1" in part and "账户 a3" in part
    assert "a2" not in part


def test_paper_position_part_empty_without_position():
    """无持仓/零仓/无效成本: 返回空串, 不注入误导性「空仓」表述。"""
    from app.services.stock_analyzer import _paper_position_part

    assert _paper_position_part([], 11.0, 11.0) == ""
    assert _paper_position_part([{"qty": 0, "avg_cost": 10.0}], 11.0, 11.0) == ""
    assert _paper_position_part([{"qty": 100, "avg_cost": 0}], 11.0, 11.0) == ""


def test_paper_position_part_separates_raw_pnl_and_qfq_support_distance():
    """除权后严格隔离双口径: 浮盈用 raw_close vs raw_cost, 支撑距离用 qfq close vs qfq support。

    raw 成本 20 元, 除权后前复权 close=11、raw_close=21、前复权箱体下沿=9.9:
    - 浮盈 = (21 / 20 - 1) = +5.00% (不得误用前复权 close 算出 -45%)
    - 距支撑空间 = (11 - 9.9) / 11 = 10.00% (不得误用 raw_close 21 算出 52.86%)
    """
    from app.services.stock_analyzer import _build_paper_position_records, _paper_position_part

    records = _build_paper_position_records(
        [{"account_id": "default", "qty": 100, "sellable_qty": 100, "avg_cost": 20.0}],
        close=11.0,
        raw_close=21.0,
        support_price=9.9,
    )
    assert len(records) == 1
    assert records[0]["unrealized_pnl_pct"] == 5.0
    assert records[0]["distance_to_support_pct"] == 10.0

    part = _paper_position_part(
        [{"account_id": "default", "qty": 100, "sellable_qty": 100, "avg_cost": 20.0}],
        close=11.0,
        raw_close=21.0,
        support_price=9.9,
    )
    assert "+5.00%" in part
    assert "10.00%" in part
    assert "-45" not in part
    assert "52.86" not in part
