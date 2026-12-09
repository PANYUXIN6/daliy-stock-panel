"""OpenAI 兼容 SSE 流式工具调用 — 助手模块自建, 不改核心。

复用核心的公开配置读取(Key/模型/Base URL/URL 规范化)，自行驱动
stream=True + tools= 的对话: 文本 delta 逐段产出, 同一个流里累积
tool_calls 分片, 流结束时统一返回本轮结果, 由 chat_service 决定是否
执行工具并进入下一轮。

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

import anyio
from openai import AsyncOpenAI

from app import secrets_store
from app.config import settings
from app.services.ai_capacity import limited_ai
from app.services.ai_metering import (
    metering_active,
    prepare_metered_call,
    require_complete_finish,
    retry_metered_request,
)
from app.services.ai_provider import (
    OPENAI_PROVIDER,
    _format_openai_error,
    _is_openai_transport_error,
    current_ai_model,
    current_ai_provider,
    current_openai_reasoning_effort,
    current_reasoning_context_key,
    normalize_openai_base_url,
    prepare_tool_messages,
)

# 部分推理型模型把整段预算花在 reasoning_content 上, 以 200 + length 结束。
_LENGTH_FINISH_REASONS = {"length", "max_tokens", "max_output_tokens"}


def _build_kwargs(temperature: float | None) -> dict[str, Any]:
    """与核心 _openai_kwargs 同语义的精简版: temperature/max_tokens/reasoning_effort。"""
    kwargs: dict[str, Any] = {}
    if temperature is not None:
        kwargs["temperature"] = temperature
    if current_ai_provider() == OPENAI_PROVIDER:
        effort = current_openai_reasoning_effort()
        if effort:
            kwargs["reasoning_effort"] = effort
    return kwargs


def _retry_kwargs(exc: Exception, kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """400 明确拒绝某个可选参数时移除后重试(流尚未开始, 安全), 一次一个。"""
    status = getattr(exc, "status_code", None)
    if status != 400:
        return None
    text = f"{getattr(exc, 'body', '')} {exc}".lower()
    retry = dict(kwargs)
    if "stream_options" in retry and any(hint in text for hint in ("stream_options", "include_usage")):
        retry.pop("stream_options")
        return retry
    if "temperature" in retry and "temperature" in text:
        retry.pop("temperature")
        return retry
    if "reasoning_effort" in retry and "reasoning_effort" in text:
        retry.pop("reasoning_effort")
        return retry
    return None


def _client(timeout: float, *, base_url: str | None = None) -> AsyncOpenAI:
    ai_key = secrets_store.get_ai_key()
    if not ai_key:
        raise RuntimeError("AI API Key 未配置, 请在设置页配置")
    user_agent = secrets_store.get_ai_config("ai_user_agent", "") or settings.ai_user_agent
    return AsyncOpenAI(
        api_key=ai_key,
        base_url=normalize_openai_base_url(
            base_url if base_url is not None else secrets_store.get_ai_config("ai_base_url", settings.ai_base_url),
        ),
        timeout=timeout,
        max_retries=0 if metering_active() else 2,
        default_headers={"User-Agent": user_agent},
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
    model = current_ai_model()
    base_url = secrets_store.get_ai_config("ai_base_url", settings.ai_base_url)
    req_messages = prepare_tool_messages(messages, model=model, base_url=base_url)
    reasoning_context = current_reasoning_context_key(model=model, base_url=base_url)
    kwargs = _build_kwargs(temperature)
    if tools:
        kwargs["tools"] = list(tools)

    include_usage = True
    transport_retries = 0
    while True:
        permit = prepare_metered_call(
            model=model, base_url=base_url, messages=req_messages, tools=tools,
            max_tokens=kwargs.get("max_tokens"),
        )
        request_kwargs = permit.request_kwargs(kwargs, stream=True, include_usage=include_usage) if permit else kwargs
        try:
            client = _client(timeout, base_url=base_url) if permit else _client(timeout)
            stream = await client.chat.completions.create(
                model=model,
                messages=req_messages,
                stream=True,
                **request_kwargs,
            )
            break
        except BaseException as exc:
            if permit:
                permit.settle(success=False)
            retry = _retry_kwargs(exc, request_kwargs) if isinstance(exc, Exception) else None
            if retry is not None:
                if "stream_options" in request_kwargs and "stream_options" not in retry:
                    include_usage = False
                kwargs = retry
                continue
            if isinstance(exc, Exception) and permit and await retry_metered_request(exc, transport_retries):
                transport_retries += 1
                continue
            if isinstance(exc, Exception) and _is_openai_transport_error(exc):
                raise RuntimeError(_format_openai_error(exc)) from exc
            raise

    content_seen = False
    reasoning_seen = False
    reasoning_parts: list[str] = []
    reasoning_field_seen = False
    finish_reason = ""
    calls: dict[int, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    success = False

    try:
        async for chunk in stream:
            if permit:
                permit.record_usage(getattr(chunk, "usage", None))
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

        if permit:
            require_complete_finish(finish_reason, allow_tools=bool(calls))
        if not calls and finish_reason in _LENGTH_FINISH_REASONS:
            raise RuntimeError("AI 输出达到长度上限, 内容不完整; 请提高输出 Token 上限后重试")
        if not calls and not content_seen:
            if reasoning_seen:
                raise RuntimeError("AI 仅返回推理内容, 未生成正文; 请检查模型配置或改用非推理模型")
            raise RuntimeError("AI 服务未返回正文内容; 请检查模型配置或稍后重试")
        success = True
    except Exception as exc:
        if _is_openai_transport_error(exc):
            raise RuntimeError(_format_openai_error(exc)) from exc
        raise
    finally:
        try:
            with anyio.CancelScope(shield=True):
                await stream.close()
        except BaseException:
            success = False
            raise
        finally:
            if permit:
                permit.settle(success=success)

    end = {"type": "round_end", "tool_calls": ordered, "finish_reason": finish_reason}
    if reasoning_field_seen:
        end["reasoning_content"] = "".join(reasoning_parts)
        end["reasoning_context"] = reasoning_context
    yield end
