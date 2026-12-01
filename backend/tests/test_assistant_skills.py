import json

import pytest

from app.custom.assistant import chat_service
from app.custom.assistant.catalog import SKILLS, TOOLS
from app.custom.assistant.catalog.base import ToolContext


@pytest.mark.usefixtures("authenticated_actor")
async def test_page_context_and_once_per_turn_skill(monkeypatch):
    captured = []

    async def stream(messages, *args, **kwargs):
        captured.append([dict(m) for m in messages])
        calls = (
            []
            if messages[-1]["role"] == "tool"
            else [{"id": id, "name": "get_evening_report", "arguments": "{}"} for id in ("a", "b")]
        )
        if not calls:
            yield {"type": "text", "delta": "已完成"}
        yield {"type": "round_end", "tool_calls": calls}

    monkeypatch.setattr(chat_service, "ai_configured", lambda: True)
    monkeypatch.setattr(chat_service, "is_codex_cli_provider", lambda: False)
    monkeypatch.setattr(chat_service, "stream_openai_round", stream)

    async def execute(*args):
        return {"ok": True, "result": {"status": "waiting"}}

    monkeypatch.setattr(chat_service.assistant_tools, "execute_assistant_tool", execute)
    for page in ("页面甲", "页面乙"):
        events = [
            json.loads(line)
            async for line in chat_service.chat_stream(
                history=[{"role": "user", "content": "解释晚报"}], context={"page": page}
            )
        ]
        assert not any(e["type"] == "error" for e in events)
    assert captured[0][0] == captured[2][0]
    assert "页面甲" in captured[0][-1]["content"] and "页面乙" in captured[2][-1]["content"]
    expected = TOOLS["get_domain_skill"].handler({"topic": "evening_report"}, ToolContext())
    assert expected == SKILLS["evening_report"].payload()
    for messages in (captured[1], captured[3]):
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        assert [r["domain_skill"] for r in results if "domain_skill" in r] == [expected]
