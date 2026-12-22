"""App wiring: settings -> memory -> registry -> router -> orchestrator."""
from __future__ import annotations

from typing import Callable

from .blueprint import Blueprint
from .config import settings as default_settings
from .memory import Memory
from .orchestrator import Orchestrator
from .platform_detect import detect_os, platform_label
from .providers import ProviderRouter
from .tools import builtin_tools
from .tools_registry import ToolRegistry


def build_agent(confirmer: Callable[[str], bool] | None = None,
                on_event: Callable[[str, str], None] | None = None,
                provider: str | None = None):
    cfg = default_settings
    if provider:
        cfg.provider = provider
    cfg.ensure_dirs()
    memory = Memory(cfg.db_path)
    memory.init()
    registry = ToolRegistry(
        tools=builtin_tools(memory),
        confirmer=confirmer,
        log_action=memory.log_action,
    )
    router = ProviderRouter.from_settings(cfg)
    blueprint = Blueprint.default(cfg)
    blueprint.tools = [t.name for t in registry.tools]
    agent = Orchestrator(memory, registry, router, blueprint, on_event=on_event)
    return agent, memory


def doctor_report(agent) -> str:
    cfg = default_settings
    lines = [
        "CODE-02 doctor",
        f"Platform: {platform_label(detect_os())}",
        f"Workspace: {cfg.workspace_dir}",
        f"Database: {cfg.db_path} (exists={cfg.db_path.is_file()})",
        f"Avatar: {cfg.avatar_path} (exists={cfg.avatar_path.is_file()})",
        "Providers:",
    ]
    for name, (ok, info) in agent.router.health().items():
        status = "OK" if ok else "unavailable"
        lines.append(f"  - {name}: {status} {info[:3]}")
    return "\n".join(lines)
