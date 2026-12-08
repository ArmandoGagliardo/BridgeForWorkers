from __future__ import annotations

import json

from bridge_gateway import (
    Completion,
    ToolCall,
    _parse_arguments,
    assistant_message,
    mcp_tool_to_function,
    tool_result_message,
)
from bridge_runtime.server import build_server
from mcp import Client


async def test_mcp_tools_convert_to_openai_functions() -> None:
    async with Client(build_server({"env_info": lambda a: {}})) as client:
        tools = (await client.list_tools()).tools
    fn = mcp_tool_to_function(tools[0])
    assert fn["type"] == "function"
    assert fn["function"]["name"] == "env_info"
    assert fn["function"]["parameters"] == tools[0].input_schema
    assert fn["function"]["description"]


def test_dict_tool_converts() -> None:
    fn = mcp_tool_to_function({"name": "fs_read", "description": "d", "input_schema": {"type": "object"}})
    assert fn["function"]["parameters"] == {"type": "object"}


def test_parse_arguments() -> None:
    assert _parse_arguments('{"a": 1}') == ({"a": 1}, None)
    assert _parse_arguments("") == ({}, None)
    assert _parse_arguments(None) == ({}, None)
    assert _parse_arguments({"a": 1}) == ({"a": 1}, None)
    args, err = _parse_arguments("{not json")
    assert args == {} and err
    args, err = _parse_arguments("[1, 2]")
    assert args == {} and err


def test_assistant_message_round_trip() -> None:
    c = Completion(text=None, tool_calls=[ToolCall(id="call_1", name="env_info", arguments={"x": "à"})])
    msg = assistant_message(c)
    assert msg["role"] == "assistant"
    assert msg["tool_calls"][0]["id"] == "call_1"
    assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"x": "à"}
    assert "tool_calls" not in assistant_message(Completion(text="fine"))
    assert tool_result_message("call_1", "{}") == {"role": "tool", "tool_call_id": "call_1", "content": "{}"}


async def test_rate_limits_are_waited_out_but_exhausted_quota_is_not(monkeypatch) -> None:
    import litellm
    from bridge_gateway import LiteLLMGateway

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("asyncio.sleep", no_sleep)
    calls = {"n": 0}

    async def busy_then_ok(**kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            raise litellm.RateLimitError("Rate limit reached for gpt-4.1 on tokens per min (TPM)", llm_provider="openai", model="gpt-4.1")
        return "risposta"

    monkeypatch.setattr(litellm, "acompletion", busy_then_ok)
    assert await LiteLLMGateway()._acompletion(model="openai/gpt-4.1", messages=[]) == "risposta"
    assert calls["n"] == 3

    async def no_credit(**kwargs):
        calls["n"] += 1
        raise litellm.RateLimitError("You exceeded your current quota (insufficient_quota)", llm_provider="openai", model="gpt-4.1")

    calls["n"] = 0
    monkeypatch.setattr(litellm, "acompletion", no_credit)
    try:
        await LiteLLMGateway()._acompletion(model="openai/gpt-4.1", messages=[])
    except litellm.RateLimitError:
        pass
    else:
        raise AssertionError("la quota esaurita deve fallire subito")
    assert calls["n"] == 1

    async def spend_limit(**kwargs):
        calls["n"] += 1
        raise litellm.RateLimitError("Your API key has reached its configured spend limit.", llm_provider="openai", model="gpt-4.1")

    calls["n"] = 0
    monkeypatch.setattr(litellm, "acompletion", spend_limit)
    try:
        await LiteLLMGateway()._acompletion(model="openai/gpt-4.1", messages=[])
    except litellm.RateLimitError:
        pass
    assert calls["n"] == 1

    calls["n"] = 0
    monkeypatch.setattr(litellm, "acompletion", busy_then_ok)
    try:
        await LiteLLMGateway(rate_limit_wait=1)._acompletion(model="openai/gpt-4.1", messages=[])
    except litellm.RateLimitError:
        pass
    else:
        raise AssertionError("oltre l'attesa massima l'errore deve arrivare")
