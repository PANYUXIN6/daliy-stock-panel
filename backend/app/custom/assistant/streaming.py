"""OpenAI 兼容 SSE 流式工具调用 — 基于 ai_provider.open_openai_stream 共享流式原语。

输出为归一化事件流:
- {"type": "text", "delta": str}             正文增量(可能多次)
- {"type": "round_end", "tool_calls": [...], "finish_reason": str}
  本轮结束; tool_calls 非空表示模型请求工具, 元素形如
  {"id", "name", "arguments"(JSON 字符串)}, 上游附带 extra_content 时
  (如 Gemini 的 thought_signature) 另有 "extra_content" 键, 需原样回传。
  上游提供 reasoning_content 时保留完整分片（包括显式空串）及请求身份，工具轮和最终轮相同。
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any

from app.services.ai_capacity import limited_ai
from app.services.ai_provider import (
    _LENGTH_FINISH_REASONS,
    open_openai_stream,
)


@limited_ai
async def stream_openai_round(
    messages: Sequence[dict[str, Any]],
    tools: Sequence[dict[str, Any]],
    *,
    temperature: float | None = 0.3,
    timeout: float = 240.0,
) -> AsyncIterator[dict[str, Any]]:
    """执行一轮流式补全: yield 文本 delta, 最后 yield 一个 round_end 事件。"""
    content_seen = False
    reasoning_seen = False
    reasoning_parts: list[str] = []
    reasoning_field_seen = False
    finish_reason = ""
    calls: dict[int, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    reasoning_context = ""

    async with open_openai_stream(
        messages,
        temperature=temperature,
        timeout=timeout,
        tools=tools,
        prepare_messages=True,
        missing_key_message="AI API Key 未配置, 请在设置页配置",
    ) as session:
        reasoning_context = session.reasoning_context
        async for chunk in session.chunks():
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            choice = choices[0]
            reason = getattr(choice, "finish_reason", None)
            if reason:
                finish_reason = str(reason)
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue
            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning is not None:
                reasoning_field_seen = True
            if reasoning:
                reasoning_seen = True
                reasoning_parts.append(str(reasoning))

            text = getattr(delta, "content", None)
            if text:
                content_seen = True
                yield {"type": "text", "delta": text}

            for tc in getattr(delta, "tool_calls", None) or []:
                idx = int(getattr(tc, "index", 0) or 0)
                tc_id = str(getattr(tc, "id", None) or "")
                entry = calls.get(idx)
                # Gemini 的兼容接口会把并行调用逐个整条下发且 index 相同(或缺省),
                # 只靠 index 累积会把两个调用的 name/arguments 拼成一个; 同一 index
                # 上出现不同的 id 即视为新的调用。
                if entry is None or (tc_id and entry["id"] and tc_id != entry["id"]):
                    entry = {"id": "", "name": "", "arguments": ""}
                    calls[idx] = entry
                    ordered.append(entry)
                if tc_id:
                    entry["id"] = tc_id
                # Gemini 3 在 extra_content.google.thought_signature 里返回思考签名,
                # 下一轮回传历史时缺了它会被 400 拒绝。
                extra = getattr(tc, "extra_content", None)
                if extra and "extra_content" not in entry:
                    entry["extra_content"] = extra
                fn = getattr(tc, "function", None)
                if fn is not None:
                    if getattr(fn, "name", None):
                        entry["name"] += str(fn.name)
                    if getattr(fn, "arguments", None):
                        entry["arguments"] += str(fn.arguments)

        session.require_complete(finish_reason, allow_tools=bool(calls))
        if not calls and finish_reason in _LENGTH_FINISH_REASONS:
            raise RuntimeError("AI 输出达到长度上限, 内容不完整; 请提高输出 Token 上限后重试")
        if not calls and not content_seen:
            if reasoning_seen:
                raise RuntimeError("AI 仅返回推理内容, 未生成正文; 请检查模型配置或改用非推理模型")
            raise RuntimeError("AI 服务未返回正文内容; 请检查模型配置或稍后重试")
        session.mark_success()

    end: dict[str, Any] = {
        "type": "round_end",
        "tool_calls": ordered,
        "finish_reason": finish_reason,
    }
    if reasoning_field_seen:
        end["reasoning_content"] = "".join(reasoning_parts)
        end["reasoning_context"] = reasoning_context
    yield end
