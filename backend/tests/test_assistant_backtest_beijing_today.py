import pytest

from app.custom.assistant import tools


@pytest.mark.usefixtures("authenticated_actor")
@pytest.mark.parametrize("name", ["run_backtest", "get_factor_values", "list_factors"])
async def test_retired_tools_reject_stale_model_calls(name):
    assert name not in tools.TOOLS
    result = await tools.execute_assistant_tool(name, {}, tools.ToolContext())
    assert not result["ok"] and "未知工具" in result["error"]
