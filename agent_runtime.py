"""Generic tool-calling agent loop, shared by every LLM-driven agent (Seraj, Fahas analyst, ...).

One place owns the mechanics that every agent needs and that were missing from the ad-hoc loop
inside seraj_llm_service: a hard turn cap, a per-tool timeout, bounded tool results, one record
per tool call (AgentStep) and an event hook for observability.

It stays deliberately dumb about the domain:
* the model call is injected   (call_llm)      -> provider choice/fallback lives with the caller;
* tool execution is injected   (execute_tool)  -> the caller injects session context and turns
  domain exceptions (security rejection, Odoo error) into a ToolOutcome;
* nothing here can write to Odoo: it only runs the tools the caller hands it.
"""
from __future__ import annotations

import json
import logging
import time
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from execution_control import ExecutionStopped, check_execution, current_execution, execution_scope
from programmatic_job_read import COMPOSE, MAX_PROPOSAL_CHARS, PROGRAMS

logger = logging.getLogger(__name__)

STATUS_ANSWERED = "answered"
STATUS_MAX_TURNS = "max_turns"
STATUS_LLM_UNAVAILABLE = "llm_unavailable"

_TOOL_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="agent-tool")


@dataclass(frozen=True)
class ToolOutcome:
    """What a tool returned to the model. `error` is a human-readable reason when it failed."""

    content: str
    error: Optional[str] = None


@dataclass(frozen=True)
class AgentSpec:
    name: str
    tools_schema: List[Dict[str, Any]]
    max_turns: int = 5
    tool_timeout_s: Optional[float] = 60.0
    max_tool_result_chars: int = 8000


@dataclass
class AgentStep:
    turn: int
    tool: str
    args: Dict[str, Any]
    ok: bool
    seconds: float
    result_chars: int
    truncated: bool = False
    error: Optional[str] = None


@dataclass
class AgentRun:
    status: str
    answer: Optional[str] = None
    steps: List[AgentStep] = field(default_factory=list)
    turns: int = 0
    provider: Optional[str] = None
    model: Optional[str] = None
    last_tool_error: Optional[str] = None

    @property
    def answered(self) -> bool:
        return self.status == STATUS_ANSWERED


CallLLM = Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], Any]
ExecuteTool = Callable[[str, Dict[str, Any]], ToolOutcome]
FinalGuard = Callable[[str, Optional[str]], Optional[str]]
EventSink = Callable[[str, Dict[str, Any]], None]


def _truncate(content: str, limit: int) -> tuple[str, bool]:
    if limit and len(content) > limit:
        note = f"\n…[قُصَّت النتيجة: عُرض {limit} من {len(content)} حرفاً. اطلب حقولاً أقل أو أضف limit]"
        return content[:limit] + note, True
    return content, False


@execution_scope()
def run_with_tool_budget(invoke: Callable[[], Any], timeout: Optional[float] = 60.0) -> Any:
    """Apply the same tool deadline and cancellation to model-led and deterministic reads."""
    def checked():
        check_execution()
        return invoke()

    check_execution()
    if timeout is None:
        return checked()
    control = current_execution()
    assert control is not None
    with control.tool_budget(timeout) as deadline:
        future = _TOOL_POOL.submit(copy_context().run, checked)
        try:
            return control.wait_for_tool(future, deadline)
        except ExecutionStopped:
            future.cancel()
            raise


def _run_one_tool(spec: AgentSpec, execute_tool: ExecuteTool, name: str, args: Dict[str, Any]) -> ToolOutcome:
    try:
        return run_with_tool_budget(lambda: execute_tool(name, args), spec.tool_timeout_s)
    except ExecutionStopped:
        raise
    except Exception as exc:
        from agents.tool_registry import tool_failure

        status, msg = tool_failure(exc)
        return ToolOutcome(json.dumps({"status": status, "error": msg}, ensure_ascii=False), error=msg)


def _emit(on_event: Optional[EventSink], kind: str, payload: Dict[str, Any]) -> None:
    if on_event is None:
        return
    try:
        on_event(kind, payload)
    except Exception:  # observability must never break the agent
        logger.debug("agent event sink failed", exc_info=True)


@execution_scope()
def run_agent(
    spec: AgentSpec,
    messages: List[Dict[str, Any]],
    *,
    call_llm: CallLLM,
    execute_tool: ExecuteTool,
    final_guard: Optional[FinalGuard] = None,
    on_event: Optional[EventSink] = None,
    finish_after_tools: Optional[Callable[[], Optional[str]]] = None,
) -> AgentRun:
    """Run `spec` until the model answers without asking for a tool, or the turn cap is hit."""
    convo = list(messages)
    run = AgentRun(status=STATUS_MAX_TURNS)

    for turn in range(1, spec.max_turns + 1):
        run.turns = turn
        check_execution()
        try:
            reply = call_llm(convo, spec.tools_schema)
        except ExecutionStopped:
            raise
        except Exception:
            if run.last_tool_error is None:
                raise
            logger.warning("Model call failed after a rejected or failed tool call")
            run.status = STATUS_LLM_UNAVAILABLE
            return run

        check_execution()
        if not reply:
            run.status = STATUS_LLM_UNAVAILABLE
            return run
        if isinstance(reply, str):
            reply = {"content": reply}

        run.provider = reply.get("_provider_used")
        run.model = reply.get("_model_used")
        tool_calls = reply.get("tool_calls")
        content = reply.get("content") or ""

        if tool_calls is not None and (
            not isinstance(tool_calls, list) or any(
                not isinstance(call, dict) or not isinstance(call.get("function"), dict)
                or not isinstance(call["function"].get("name"), str)
                or not call["function"]["name"].strip()
                for call in tool_calls
            )
        ):
            run.last_tool_error = "تعذر إتمام الطلب بسبب استجابة أدوات غير صالحة."
            run.status = STATUS_LLM_UNAVAILABLE
            _emit(on_event, "malformed_tool_calls", {"agent": spec.name, "turn": turn})
            return run

        if not tool_calls:
            if final_guard is not None:
                guarded = final_guard(content, run.last_tool_error)
                if guarded is not None:
                    content = guarded
            check_execution()
            run.status, run.answer = STATUS_ANSWERED, content
            return run

        proposed_names = {tc["function"]["name"] for tc in tool_calls}
        program_proposed = bool(proposed_names & PROGRAMS)
        ordinary_proposed = bool(proposed_names - PROGRAMS)
        history_calls = tool_calls
        if program_proposed:
            history_calls = [
                {"id": tc.get("id") or "call_1", "type": "function",
                 "function": {"name": tc["function"]["name"], "arguments": "{}"}}
                if tc["function"]["name"] in PROGRAMS else tc
                for tc in tool_calls
            ]
        assistant_turn = {"role": "assistant", "content": "" if program_proposed else content, "tool_calls": history_calls}
        if not program_proposed:
            for k in ("extra_content", "thought_signature", "reasoning_content"):
                if k in reply:
                    assistant_turn[k] = reply[k]
        convo.append(assistant_turn)

        for tc in tool_calls:
            check_execution()
            call_id = tc.get("id") or "call_1"
            func = tc.get("function") or {}
            name = func.get("name", "")
            from agents.tool_registry import InvalidToolArguments, ToolNotFound, WITHDRAWN_CALCULATION_TOOL, parse_tool_arguments, tool_failure

            started = time.monotonic()
            args = {}
            try:
                if name == WITHDRAWN_CALCULATION_TOOL:
                    raise ToolNotFound("Host source execution is unavailable.")
                raw = func.get("arguments", {})
                if name in PROGRAMS:
                    if name == COMPOSE and ordinary_proposed:
                        raise InvalidToolArguments("A composition cannot be combined with ordinary tool calls.")
                    if not any(t.get("function", {}).get("name") == name for t in spec.tools_schema):
                        raise ToolNotFound("Optional programmatic job reads are unavailable.")
                    if type(raw) is not str or len(raw) > MAX_PROPOSAL_CHARS or not raw.isascii():
                        raise InvalidToolArguments("Invalid programmatic tool arguments.")
                args = parse_tool_arguments(raw, tool_name=name)
            except (InvalidToolArguments, ToolNotFound) as exc:
                status, msg = tool_failure(exc)
                outcome = ToolOutcome(json.dumps({"status": status, "error": msg}, ensure_ascii=False), error=msg)
            else:
                outcome = _run_one_tool(spec, execute_tool, name, args)
            check_execution()
            seconds = round(time.monotonic() - started, 3)
            body, truncated = _truncate(outcome.content, spec.max_tool_result_chars)

            if outcome.error:
                run.last_tool_error = outcome.error
            step = AgentStep(
                turn=turn, tool=name, args={} if name in PROGRAMS else args, ok=outcome.error is None, seconds=seconds,
                result_chars=len(outcome.content), truncated=truncated, error=outcome.error,
            )
            run.steps.append(step)
            _emit(on_event, "tool_call", {"agent": spec.name, "result_preview": outcome.content[:2000], **step.__dict__})

            convo.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": body})

        if finish_after_tools is not None:
            answer = finish_after_tools()
            if answer is not None:
                check_execution()
                run.status, run.answer = STATUS_ANSWERED, answer
                return run

    _emit(on_event, "max_turns", {"agent": spec.name, "turns": run.turns})
    return run
