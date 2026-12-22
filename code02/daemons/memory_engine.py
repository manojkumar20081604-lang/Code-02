"""memory_engine daemon (Python v1 stub — real Qdrant engine is Phase 4).

Ping works today so lifecycle/health checks pass; search/store answer
with a structured not_implemented error (retryable=False) instead of
pretending. Phase 4 replaces this module with Qdrant-backed handlers:
collections conversational_memory / system_telemetry /
workflow_procedures, hybrid dense+sparse retrieval, consolidation.
"""
from __future__ import annotations

from ..ipc import DaemonError, ErrorInfo


def _not_ready(action: str) -> DaemonError:
    return DaemonError(ErrorInfo(
        "not_implemented", False,
        f"memory_engine.{action} arrives in Phase 4 (Qdrant). "
        "SQLite memory remains active meanwhile."))


def handle(action: str, payload: dict):
    if action == "ping":
        return {"status": "ok", "daemon": "memory_engine", "backend": "pending-phase4"}
    if action in ("search", "store", "delete", "consolidate", "snapshot"):
        raise _not_ready(action)
    raise DaemonError(ErrorInfo("unknown_action", False, f"memory_engine has no action '{action}'"))
