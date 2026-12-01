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
