"""AI Provider Gateway.

Formato canonico dei messaggi: chat completions in stile OpenAI (ruoli system,
user, assistant, tool; tool_calls con argomenti JSON). LiteLLM lo traduce per
ogni provider: 'openai/...', 'anthropic/...', 'gemini/...', 'deepseek/...',
'mistral/...', 'openrouter/...', 'ollama_chat/...', 'hosted_vllm/...' ed
endpoint compatibili OpenAI con api_base.

Il resto del Bridge dipende solo da ModelGateway: LiteLLM si puo' sostituire
scrivendo un'altra implementazione.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

__all__ = [
    "Completion",
    "LiteLLMGateway",
    "ModelGateway",
    "ToolCall",
    "assistant_message",
    "mcp_tool_to_function",
    "tool_result_message",
]


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    parse_error: str | None = None
    """Valorizzato se il modello ha prodotto argomenti che non sono un oggetto JSON."""


@dataclass(frozen=True, slots=True)
class Completion:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    model: str | None = None


class ModelGateway(Protocol):
    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> Completion: ...


def mcp_tool_to_function(tool: Any) -> dict[str, Any]:
    """Converte uno strumento MCP (oggetto mcp.types.Tool o dict) nel formato 'function' di OpenAI."""
    if isinstance(tool, dict):
        name, description, schema = tool["name"], tool.get("description"), tool.get("input_schema") or tool.get("inputSchema")
    else:
        name, description, schema = tool.name, tool.description, tool.input_schema
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description or "",
            "parameters": schema or {"type": "object", "properties": {}},
        },
    }


def assistant_message(completion: Completion) -> dict[str, Any]:
    """Messaggio da aggiungere alla cronologia dopo una risposta del modello."""
    message: dict[str, Any] = {"role": "assistant", "content": completion.text}
    if completion.tool_calls:
        message["tool_calls"] = [
            {
                "id": c.id,
                "type": "function",
                "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)},
            }
            for c in completion.tool_calls
        ]
    return message


def tool_result_message(call_id: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _parse_arguments(raw: Any) -> tuple[dict[str, Any], str | None]:
    if isinstance(raw, dict):
        return raw, None
    if raw is None or raw == "":
        return {}, None
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as e:
        return {}, f"argomenti non JSON: {e}"
    if not isinstance(value, dict):
        return {}, "gli argomenti devono essere un oggetto JSON"
    return value, None


def _is_quota_exhausted(error: Exception) -> bool:
    """Credito finito o tetto di spesa raggiunto: aspettare non serve, decide chi gestisce l'account."""
    text = str(error).lower()
    return any(marker in text for marker in ("insufficient_quota", "spend limit", "exceeded your current quota", "billing"))


class LiteLLMGateway:
    """Implementazione di ModelGateway basata su LiteLLM.

    ``options`` viene passato a ogni chiamata (es. api_base, api_key, timeout,
    num_retries); le chiavi possono anche arrivare dalle variabili d'ambiente
    standard dei provider (OPENAI_API_KEY, ANTHROPIC_API_KEY, ...).
    """

    def __init__(self, *, rate_limit_wait: float = 300, **options: Any):
        self.options = options
        #: secondi massimi di attesa complessiva quando il provider risponde "troppe richieste"
        self.rate_limit_wait = rate_limit_wait

    async def _acompletion(self, **kwargs: Any) -> Any:
        """Chiama il modello; sui limiti di frequenza (429 temporanei) aspetta e riprova con backoff.

        Un agente al lavoro da ore non deve fallire perche' per un minuto ha superato i token al minuto.
        La quota esaurita (credito finito) invece non passa aspettando: l'errore arriva subito.
        """
        import asyncio

        import litellm

        delay, waited = 2.0, 0.0
        while True:
            try:
                return await litellm.acompletion(**kwargs)
            except litellm.RateLimitError as e:
                if _is_quota_exhausted(e) or waited + delay > self.rate_limit_wait:
                    raise
                await asyncio.sleep(delay)
                waited += delay
                delay = min(delay * 2, 60.0)

    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> Completion:
        kwargs: dict[str, Any] = {**self.options, "model": model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
        response = await self._acompletion(**kwargs)
        choice = response.choices[0]
        message = choice.message
        calls = []
        for raw in message.tool_calls or []:
            args, err = _parse_arguments(raw.function.arguments)
            calls.append(ToolCall(id=raw.id, name=raw.function.name, arguments=args, parse_error=err))
        return Completion(
            text=message.content,
            tool_calls=calls,
            finish_reason=choice.finish_reason,
            model=getattr(response, "model", None),
        )
