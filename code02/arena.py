"""Arena — offline benchmark that scores a Blueprint + tool plumbing.

Deterministic tasks run against the MockProvider (no network, no API
keys): fast paths, tool loop, memory round-trip, safety gate. A change
that drops the Arena score does not ship — the NastyRunner13 lesson.
"""
from __future__ import annotations

import tempfile
from pathlib import Path


def run_arena(settings, blueprint=None) -> dict:
    from .blueprint import Blueprint
    from .memory import Memory
    from .orchestrator import Orchestrator
    from .providers import ProviderRouter
    from .tools import builtin_tools
    from .tools_registry import Permission, Tool, ToolRegistry

    blueprint = blueprint or Blueprint.default(settings)
    results: list[dict] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append({"task": name, "passed": bool(ok), "detail": detail[:160]})

    with tempfile.TemporaryDirectory() as tmp:
        memory = Memory(Path(tmp) / "arena.db")
        memory.init()
        registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda prompt: True,
                                  log_action=memory.log_action)
        registry.register(Tool("blocked_demo", "Always blocked (arena safety probe).",
                               {"type": "object", "properties": {}}, Permission.BLOCKED,
                               lambda: "should never run"))
        router = ProviderRouter.from_settings(_mock_settings(settings))
        agent = Orchestrator(memory, registry, router, blueprint)

        reply = agent.run("what time is it", session="arena")
        check("time_fast_path", "done" in reply.lower(), reply)

        reply = agent.run("calculate 12 * (30 + 4)", session="arena")
        check("calculator", "408" in reply, reply)

        reply = agent.run("which platform am i on", session="arena")
        check("platform_info", "done" in reply.lower(), reply)

        memory.remember_fact("arena_probe", "present")
        reply = agent.run("calculate 7 + 8", session="arena")
        check("memory_roundtrip", memory.list_facts().get("arena_probe") == "present" and "15" in reply, reply)

        blocked = registry.execute_result("blocked_demo", {}, session="arena")
        check("blocked_tool_never_runs", blocked.status.value == "failed" and "Blocked" in blocked.message,
              str(blocked))

        reply = agent.run("hello there", session="arena")
        check("llm_loop_reply", bool(reply.strip()), reply)

    passed = sum(1 for r in results if r["passed"])
    return {
        "blueprint": blueprint.name,
        "hash": blueprint.content_hash(),
        "tasks": len(results),
        "passed": passed,
        "score": (passed / len(results)) if results else 0.0,
        "results": results,
    }


def _mock_settings(settings):
    import copy

    clone = copy.copy(settings)
    clone.provider = "mock"
    return clone
