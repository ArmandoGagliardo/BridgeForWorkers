"""Test di chiusura della Fase 0: un modello reale chiama uno strumento MCP del runtime.

Gira solo se c'e' un modello raggiungibile:
- BRIDGE_E2E_MODEL: nome LiteLLM del modello (default 'openai/gpt-4o-mini' se OPENAI_API_KEY e' impostata)
- BRIDGE_E2E_API_BASE: facoltativo, per endpoint locali (es. http://localhost:11434 con 'ollama_chat/qwen2.5:7b')
"""

from __future__ import annotations

import json
import os

import pytest
from bridge_gateway import LiteLLMGateway, assistant_message, mcp_tool_to_function, tool_result_message
from mcp import Client

MODEL = os.environ.get("BRIDGE_E2E_MODEL") or ("openai/gpt-4o-mini" if os.environ.get("OPENAI_API_KEY") else None)

pytestmark = [
    pytest.mark.e2e_model,
    pytest.mark.skipif(MODEL is None, reason="nessun modello configurato: imposta OPENAI_API_KEY o BRIDGE_E2E_MODEL"),
]

MAX_TURNS = 6


async def test_real_model_calls_runtime_tool(runtime_url: str) -> None:
    options = {"timeout": 120, "num_retries": 2}
    if api_base := os.environ.get("BRIDGE_E2E_API_BASE"):
        options["api_base"] = api_base
    gateway = LiteLLMGateway(**options)

    async with Client(runtime_url) as client:
        mcp_tools = (await client.list_tools()).tools
        tools = [mcp_tool_to_function(t) for t in mcp_tools]
        messages = [
            {"role": "system", "content": "Hai accesso agli strumenti di una macchina reale. Usali invece di indovinare."},
            {"role": "user", "content": "Su quale sistema operativo e con quale hostname gira la macchina collegata? "
                                        "Rispondi in una riga con il formato: os=<os> hostname=<hostname>"},
        ]
        called: list[dict] = []
        final_text = None
        for _ in range(MAX_TURNS):
            completion = await gateway.complete(model=MODEL, messages=messages, tools=tools)
            messages.append(assistant_message(completion))
            if not completion.tool_calls:
                final_text = completion.text
                break
            for call in completion.tool_calls:
                assert call.parse_error is None, call.parse_error
                result = await client.call_tool(call.name, call.arguments)
                payload = result.structured_content if result.structured_content is not None else result.content[0].text
                called.append({"name": call.name, "is_error": result.is_error, "result": payload})
                messages.append(tool_result_message(call.id, json.dumps(payload, ensure_ascii=False)))

    assert any(c["name"] == "env_info" and not c["is_error"] for c in called), called
    info = next(c["result"] for c in called if c["name"] == "env_info" and not c["is_error"])
    assert final_text, "il modello non ha dato una risposta finale"
    assert f"os={info['os']}" in final_text.lower().replace(" ", ""), final_text
    assert info["hostname"].lower() in final_text.lower(), final_text
