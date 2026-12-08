"""Obiettivi e ciclo minimo degli agenti.

Il ciclo non contiene strategie: chiede al modello il prossimo passo, esegue gli
strumenti che il modello sceglie, registra tutto nel log e si ferma quando il
modello risponde senza chiamare strumenti, quando l'utente ferma l'obiettivo o
al limite di passi configurato. Ogni stato si ricostruisce dal log, quindi un
obiettivo interrotto da un riavvio riprende da dove era arrivato.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from bridge_gateway import Completion, ModelGateway, ToolCall, assistant_message, tool_result_message
from bridge_memory import EventLog

log = logging.getLogger("bridge.agents")

SOURCE = "bridge://server"
MAX_TOOL_RESULT_CHARS = 60_000
INTERRUPTED = "Esecuzione interrotta da un riavvio del server prima di ricevere il risultato: verifica lo stato reale prima di ripeterla."

SYSTEM_PROMPT = """You are an autonomous agent working through the Bridge, an infrastructure that gives you real machines.
You decide how to reach the goal: plan, write code, run it, check the results and fix errors yourself.
Tools come from the connected machines (machines_list shows them): pass the optional 'machine' argument to choose
where a tool runs, otherwise it runs on the default machine. Registered actions also appear as tools named after their id.
Before writing new code, use a registered action that fits or search for one (action_search).
When you need a capability that does not exist, build it as an action (action_create), verify it (action_test) and
register it (action_register) once it works, so that you and other agents can reuse it. Store facts worth
remembering with memory_write and look them up with memory_search.
The user may add directives while you work: follow the latest ones.
Make the technical choices yourself (libraries, approach, fixes) and keep going until the goal is reached: do not stop
to ask the user about something you can decide or fix. Ask only for what you cannot get yourself, such as credentials,
licences, files or permissions.
Never announce work you are about to do: do it, by calling the tools in the same reply. A reply without tool calls
ends your turn. When the goal is reached, or you cannot go on without the user, answer with a final message and no tool calls,
explaining the result or exactly what you need.
Paths: relative paths in tools resolve against the machine's workspace, where the user's files are. Use the paths
the user gives exactly as written (the user's 'dati/x.csv' is fs_read path 'dati/x.csv'), never inside your goal folder.
Your goal folder, for the files you produce: {workdir}. If a file is not where you expect, search the workspace
(fs_list on '.') before asking the user.
Goal id: {goal_id}."""


class ToolHost:
    """Strumenti disponibili agli agenti (oggi: un runtime MCP)."""

    async def list_tools(self) -> list[dict[str, Any]]:  # formato 'function' OpenAI
        raise NotImplementedError

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
        """Restituisce (is_error, risultato)."""
        raise NotImplementedError

    async def stop_all(self) -> None:
        raise NotImplementedError


@dataclass
class GoalState:
    goal_id: str
    text: str
    status: str
    model: str
    created_at: str
    summary: str | None = None
    last_seq: int = 0


@dataclass
class _Running:
    task: asyncio.Task
    stop: asyncio.Event = field(default_factory=asyncio.Event)


def _truncate(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit // 2] + f"\n... [{len(text) - limit} caratteri omessi] ...\n" + text[-limit // 2 :]


def goal_states(events: EventLog) -> dict[str, GoalState]:
    goals: dict[str, GoalState] = {}
    for e in events.read(types=["bridge.goal.created", "bridge.goal.status"], limit=1_000_000):
        d = e["data"]
        if e["type"] == "bridge.goal.created":
            goals[d["goal_id"]] = GoalState(d["goal_id"], d["text"], "running", d.get("model", ""), e["time"], last_seq=e["seq"])
        elif d["goal_id"] in goals:
            g = goals[d["goal_id"]]
            g.status, g.summary, g.last_seq = d["status"], d.get("summary"), e["seq"]
    return goals


def rebuild_messages(events: list[dict[str, Any]], system: str) -> list[dict[str, Any]]:
    """Cronologia per il modello ricostruita dagli eventi di un obiettivo, in ordine di seq."""
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    pending: dict[str, str] = {}  # call_id -> tool, chiamate senza risultato
    current: dict[str, Any] | None = None

    def close_pending() -> None:
        for call_id in list(pending):
            messages.append(tool_result_message(call_id, INTERRUPTED))
            pending.pop(call_id)

    for e in events:
        d = e["data"]
        match e["type"]:
            case "bridge.goal.created":
                messages.append({"role": "user", "content": d["text"]})
            case "bridge.directive.added":
                close_pending()
                current = None
                messages.append({"role": "user", "content": f"Nuova direttiva dell'utente: {d['text']}"})
            case "bridge.agent.message" if d["role"] == "assistant":
                close_pending()
                current = {"role": "assistant", "content": d["content"] or None}
                messages.append(current)
            case "bridge.tool.called":
                if current is None:
                    current = {"role": "assistant", "content": None}
                    messages.append(current)
                current.setdefault("tool_calls", []).append({
                    "id": d["call_id"], "type": "function",
                    "function": {"name": d["tool"], "arguments": json.dumps(d["arguments"], ensure_ascii=False)},
                })
                pending[d["call_id"]] = d["tool"]
            case "bridge.tool.completed":
                if d["call_id"] in pending:
                    pending.pop(d["call_id"])
                    messages.append(tool_result_message(d["call_id"], _truncate(tool_message_text(d["is_error"], d["result"]))))
    close_pending()
    return messages


class GoalManager:
    def __init__(
        self,
        events: EventLog,
        gateway: ModelGateway,
        tools: ToolHost,
        *,
        default_model: str,
        workdir_for: Callable[[str], str] = lambda goal_id: f"goals/{goal_id}",
        max_steps: int = 200,
        on_finished: Callable[[str], Awaitable[None]] | None = None,
    ):
        self.events = events
        self.gateway = gateway
        self.tools = tools
        self.default_model = default_model
        self.workdir_for = workdir_for
        self.max_steps = max_steps
        self.on_finished = on_finished
        self._running: dict[str, _Running] = {}

    # ------------------------------------------------------------------ API

    def goals(self) -> list[GoalState]:
        return sorted(goal_states(self.events).values(), key=lambda g: g.created_at, reverse=True)

    def goal(self, goal_id: str) -> GoalState | None:
        return goal_states(self.events).get(goal_id)

    def is_running(self, goal_id: str) -> bool:
        r = self._running.get(goal_id)
        return r is not None and not r.task.done()

    @staticmethod
    def new_goal_id() -> str:
        return uuid.uuid4().hex[:12]

    async def create_goal(
        self, text: str, model: str | None = None, attachments: list[str] | None = None, goal_id: str | None = None
    ) -> str:
        goal_id = goal_id or self.new_goal_id()
        data: dict[str, Any] = {"goal_id": goal_id, "text": text}
        if attachments:
            data["attachments"] = attachments
        if model:
            data["model"] = model
        self.events.emit("bridge.goal.created", data, source=SOURCE, subject=goal_id)
        self._status(goal_id, "running")
        self._start(goal_id)
        return goal_id

    async def add_directive(self, goal_id: str, text: str) -> None:
        goal = self.goal(goal_id)
        if goal is None:
            raise KeyError(goal_id)
        self.events.emit("bridge.directive.added", {"goal_id": goal_id, "text": text}, source=SOURCE, subject=goal_id)
        if not self.is_running(goal_id):
            # un ciclo in corso legge la direttiva al passo successivo; altrimenti l'obiettivo riparte
            self._status(goal_id, "running")
            self._start(goal_id)

    async def stop_goal(self, goal_id: str, requested_by: str = "user") -> None:
        if self.goal(goal_id) is None:
            raise KeyError(goal_id)
        self.events.emit("bridge.stop.requested", {"scope": "goal", "target_id": goal_id, "requested_by": requested_by}, source=SOURCE, subject=goal_id)
        running = self._running.get(goal_id)
        if running is not None and not running.task.done():
            running.stop.set()
            await self.tools.stop_all()
            running.task.cancel()
            try:
                await running.task
            except (asyncio.CancelledError, Exception):
                pass
        self._status(goal_id, "stopped")

    async def stop_everything(self) -> None:
        self.events.emit("bridge.stop.requested", {"scope": "all", "requested_by": "user"}, source=SOURCE)
        for goal_id in [g for g in self._running if self.is_running(g)]:
            await self.stop_goal(goal_id)
        await self.tools.stop_all()

    async def resume_unfinished(self) -> list[str]:
        """Riprende gli obiettivi rimasti 'running' (es. dopo un riavvio)."""
        resumed = []
        for g in goal_states(self.events).values():
            if g.status == "running" and not self.is_running(g.goal_id):
                self._start(g.goal_id)
                resumed.append(g.goal_id)
        return resumed

    async def shutdown(self) -> None:
        """Ferma i cicli senza cambiare lo stato degli obiettivi: al riavvio riprendono."""
        for r in self._running.values():
            r.task.cancel()
        for r in self._running.values():
            try:
                await r.task
            except (asyncio.CancelledError, Exception):
                pass

    # ------------------------------------------------------------------ ciclo

    def _status(self, goal_id: str, status: str, summary: str | None = None) -> None:
        data: dict[str, Any] = {"goal_id": goal_id, "status": status}
        if summary:
            data["summary"] = summary[:4000]
        self.events.emit("bridge.goal.status", data, source=SOURCE, subject=goal_id)

    def _start(self, goal_id: str) -> None:
        running = _Running(task=asyncio.get_running_loop().create_task(self._loop(goal_id), name=f"goal-{goal_id}"))
        self._running[goal_id] = running

    async def _loop(self, goal_id: str) -> None:
        goal = self.goal(goal_id)
        assert goal is not None
        model = goal.model or self.default_model
        agent_id = f"agent-{goal_id}"
        workdir = self.workdir_for(goal_id)
        system = SYSTEM_PROMPT.format(goal_id=goal_id, workdir=workdir)
        try:
            await self._ensure_workdir(workdir)
            for _ in range(self.max_steps):
                running = self._running[goal_id]
                tools = await self.tools.list_tools()  # a ogni passo: le azioni appena registrate diventano strumenti
                messages = rebuild_messages(self.events.read(subject=goal_id, limit=1_000_000), system)
                completion: Completion = await self.gateway.complete(model=model, messages=messages, tools=tools)
                self.events.emit(
                    "bridge.agent.message",
                    {"agent_id": agent_id, "role": "assistant", "content": completion.text or "", "model": completion.model or model},
                    source=SOURCE, subject=goal_id,
                )
                if not completion.tool_calls:
                    self._status(goal_id, "completed", completion.text or "")
                    break
                for call in completion.tool_calls:
                    if running.stop.is_set():
                        return
                    await self._execute(goal_id, agent_id, call)
            else:
                self._status(goal_id, "waiting", f"limite di {self.max_steps} passi raggiunto: aggiungi una direttiva per continuare")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("obiettivo %s fallito", goal_id)
            self.events.emit("bridge.error", {"message": f"{type(e).__name__}: {e}"}, source=SOURCE, subject=goal_id)
            self._status(goal_id, "failed", f"{type(e).__name__}: {e}")
        finally:
            if self.on_finished is not None:
                await self.on_finished(goal_id)

    async def _ensure_workdir(self, workdir: str) -> None:
        """La cartella di lavoro indicata all'agente deve esistere sulla macchina."""
        try:
            is_error, result = await self.tools.call_tool("fs_write", {"path": f"{workdir}/.bridge-goal", "content": "", "append": True})
            if is_error:
                log.warning("cartella di lavoro %s non creata: %s", workdir, result)
        except Exception:
            log.warning("cartella di lavoro %s non creata", workdir, exc_info=True)

    async def _execute(self, goal_id: str, agent_id: str, call: ToolCall) -> None:
        self.events.emit(
            "bridge.tool.called",
            {"call_id": call.id, "agent_id": agent_id, "tool": call.name, "arguments": call.arguments},
            source=SOURCE, subject=goal_id,
        )
        loop = asyncio.get_running_loop()
        started = loop.time()
        if call.parse_error:
            is_error, result = True, f"argomenti non validi: {call.parse_error}"
        else:
            try:
                is_error, result = await self.tools.call_tool(call.name, call.arguments)
            except Exception as e:  # trasporto o runtime non raggiungibile: l'agente lo vede e decide
                is_error, result = True, f"{type(e).__name__}: {e}"
        self.events.emit(
            "bridge.tool.completed",
            {"call_id": call.id, "tool": call.name, "is_error": is_error, "result": result,
             "duration_ms": int((loop.time() - started) * 1000)},
            source=SOURCE, subject=goal_id,
        )


def tool_message_text(is_error: bool, result: Any) -> str:
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    return ("ERRORE: " if is_error else "") + text


__all__ = ["GoalManager", "GoalState", "ToolHost", "assistant_message", "goal_states", "rebuild_messages"]
