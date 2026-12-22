"""Tool registry with SAFE / CONFIRM / BLOCKED permissions.

Adapted from the proven `02` registry (same contract): validate
arguments, ask the human for CONFIRM tools (the model can never approve
itself), run with a timeout, report honest result words, log the action.
No shell/arbitrary-code tool exists at this layer.
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

logger = logging.getLogger(__name__)


class Permission(str, Enum):
    SAFE = "safe"
    CONFIRM = "confirm"
    BLOCKED = "blocked"


class ResultStatus(str, Enum):
    DONE = "done"
    UNVERIFIED = "unverified"
    FAILED = "failed"
    ASK = "ask"
    STARTED = "started"


@dataclass
class ToolResult:
    status: ResultStatus
    message: str

    def __str__(self) -> str:
        return f"{self.status.value}: {self.message}"


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    permission: Permission
    func: Callable[..., str | ToolResult]
    short_description: str = ""
    timeout: float = 30.0
    confirmation: Callable[[dict[str, Any]], str] | None = None
    redact_arguments: tuple[str, ...] = ()

    def definition(self, short: bool = False) -> dict[str, Any]:
        description = self.description
        if short:
            description = self.short_description or self.description.split(".")[0][:100]
        return {
            "type": "function",
            "function": {"name": self.name, "description": description,
                         "parameters": self.parameters},
        }


Confirmer = Callable[[str], bool]
ActionLogger = Callable[..., None]

_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}

_CORE_TOOLS = {"recall_memory", "remember_fact", "get_current_time"}
_CONTROL_TOOLS = {"open_app", "take_screenshot", "list_windows", "focus_window",
                  "mouse_move", "mouse_click", "type_text", "press_key", "scroll_at",
                  "check_connection", "probe_ports", "play_song", "stop_music", "list_apps"}
_CONTROL_WORDS = {"click", "type", "press", "login", "screen", "screenshot", "window",
                  "focus", "scroll", "key", "open", "close", "mouse", "keyboard",
                  "play", "song", "music", "stop"}
_STOPWORDS = {"a", "an", "and", "are", "can", "do", "for", "from", "i", "in",
              "is", "it", "me", "my", "of", "on", "please", "the", "to", "with", "you"}


def validate_arguments(tool: Tool, arguments: Any) -> str | None:
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    schema = tool.parameters or {}
    properties = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in arguments:
            return f"missing required argument: {key}"
    for key, value in arguments.items():
        spec = properties.get(key)
        if spec is None:
            return f"unknown argument: {key}"
        checker = _TYPE_CHECKS.get(spec.get("type") or "")
        if checker is not None and not checker(value):
            return f"argument '{key}' must be {spec.get('type')}"
        choices = spec.get("enum")
        if choices is not None and value not in choices:
            return f"argument '{key}' must be one of {choices}"
    return None


@dataclass
class ToolRegistry:
    tools: list[Tool] = field(default_factory=list)
    confirmer: Confirmer | None = None
    log_action: ActionLogger | None = None

    def __post_init__(self) -> None:
        self._by_name: dict[str, Tool] = {}
        for tool in self.tools:
            self._by_name[tool.name] = tool

    def register(self, tool: Tool) -> None:
        if tool.name in self._by_name:
            self.tools = [t for t in self.tools if t.name != tool.name]
        self.tools.append(tool)
        self._by_name[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._by_name.get(name)

    def safe_arguments(self, name: str, arguments: Any) -> Any:
        if not isinstance(arguments, dict):
            return {}
        tool = self._by_name.get(name)
        if tool is None or not tool.redact_arguments:
            return arguments
        safe = dict(arguments)
        for key in tool.redact_arguments:
            if key in safe:
                safe[key] = "[redacted]"
        return safe

    def definitions(self, short: bool = False, query: str | None = None,
                    limit: int | None = None) -> list[dict[str, Any]]:
        return [t.definition(short=short) for t in self._select_tools(query, limit)]

    def _select_tools(self, query: str | None, limit: int | None) -> list[Tool]:
        if not limit or len(self.tools) <= limit:
            return list(self.tools)
        words = set(re.findall(r"[a-z0-9_]+", (query or "").lower())) - _STOPWORDS
        scored = []
        for index, tool in enumerate(self.tools):
            text = f"{tool.name} {tool.description} {tool.short_description}".lower()
            score = sum(1 for w in words if w in text)
            if tool.name in _CORE_TOOLS:
                score += 3
            if tool.name in _CONTROL_TOOLS and words & _CONTROL_WORDS:
                score += 4
            scored.append((score, index, tool))
        scored.sort(key=lambda item: (item[0], -item[1]), reverse=True)
        return [t for _, _, t in scored[:limit]]

    def execute_result(self, name: str, arguments: Any, session: str = "default") -> ToolResult:
        tool = self._by_name.get(name)
        if tool is None:
            result = ToolResult(ResultStatus.FAILED, f"Unknown tool: {name}")
            self._log(session, name, arguments, str(result), result.status.value)
            return result
        if tool.permission == Permission.BLOCKED:
            result = ToolResult(ResultStatus.FAILED, f"Blocked tool: {name}")
            self._log(session, name, arguments, str(result), result.status.value, tool)
            return result
        error = validate_arguments(tool, arguments)
        if error is not None:
            result = ToolResult(ResultStatus.FAILED, f"Invalid arguments for {name}: {error}")
            self._log(session, name, arguments, str(result), result.status.value, tool)
            return result
        if tool.permission == Permission.CONFIRM:
            if tool.confirmation is not None:
                try:
                    prompt = tool.confirmation(arguments)
                except Exception as exc:  # noqa: BLE001
                    result = ToolResult(ResultStatus.FAILED,
                                        f"Could not prepare confirmation for {name}: {exc}")
                    self._log(session, name, arguments, str(result), result.status.value, tool)
                    return result
            else:
                preview = str(arguments)
                prompt = f"Run {name} with {preview[:300]}?"
            if not bool(self.confirmer and self.confirmer(prompt)):
                result = ToolResult(ResultStatus.FAILED,
                                    "Cancelled by user. Do not retry unless the user asks.")
                self._log(session, name, arguments, str(result), result.status.value, tool)
                return result
        raw = self._run(tool, arguments)
        result = raw if isinstance(raw, ToolResult) else ToolResult(ResultStatus.DONE, str(raw))
        self._log(session, name, arguments, str(result), result.status.value, tool)
        logger.info("tool=%s status=%s", name, result.status.value)
        return result

    def _run(self, tool: Tool, arguments: dict[str, Any]) -> str | ToolResult:
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(tool.func, **arguments)
            try:
                return future.result(timeout=tool.timeout)
            except FuturesTimeoutError:
                return ToolResult(ResultStatus.FAILED,
                                  f"Tool {tool.name} timed out after {tool.timeout:g}s.")
            except TypeError as exc:
                return ToolResult(ResultStatus.FAILED,
                                  f"Invalid arguments for {tool.name}: {exc}")
            except Exception as exc:  # noqa: BLE001
                return ToolResult(ResultStatus.FAILED, f"Tool {tool.name} failed: {exc}")
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def _log(self, session, name, arguments, result, status, tool=None) -> None:
        if self.log_action is not None:
            self.log_action(
                session=session, tool=name,
                arguments=self.safe_arguments(tool.name, arguments) if tool is not None
                else (arguments if isinstance(arguments, dict) else {}),
                result=result, status=status,
            )
