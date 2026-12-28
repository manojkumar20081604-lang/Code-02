"""memory_engine daemon — Phase 4 Qdrant-backed semantic memory (Python).

Serves the IPC actions store/search/delete/consolidate/snapshot over
the same frame protocol the Rust daemon will use in Phase 6. Every
action degrades gracefully: Qdrant/Ollama down -> structured error
(retryable=True) or empty result; SQLite memory stays authoritative.
"""
from __future__ import annotations

from ..config import settings
from ..ipc import DaemonError, ErrorInfo
from ..vector_memory import VectorMemory

_engine: VectorMemory | None = None


def _get_engine() -> VectorMemory:
    global _engine
    if _engine is None:
        _engine = VectorMemory(settings)
    return _engine


def _unavailable(action: str) -> DaemonError:
    return DaemonError(ErrorInfo(
        "backend_unavailable", True,
        f"memory_engine.{action}: Qdrant/Ollama unreachable "
        f"({settings.qdrant_url}); SQLite memory remains active."))


def handle(action: str, payload: dict):
    payload = payload or {}
    engine = _get_engine()
    if action == "ping":
        ok, ver = engine.qdrant.health()
        return {
            "status": "ok", "daemon": "memory_engine", "backend": "qdrant",
            "qdrant_healthy": ok, "qdrant_version": ver,
            "embed_model": settings.embed_model,
        }
    if action == "store":
        content = str(payload.get("content", ""))
        stored = engine.store(
            content,
            session_id=str(payload.get("session_id", "")),
            category=str(payload.get("category", "knowledge")),
            daemon_source=str(payload.get("daemon_source", "frontend")),
            collection=str(payload.get("collection", "conversational_memory")),
            confidence=float(payload.get("confidence", 1.0)),
            decay_weight=float(payload.get("decay_weight", 1.0)),
            message_id=payload.get("message_id"),
            extra=payload.get("extra") if isinstance(payload.get("extra"), dict) else None,
        )
        if not stored:
            raise _unavailable(action)
        return {"stored": True}
    if action == "search":
        query = str(payload.get("query", ""))
        if not query.strip():
            return {"hits": []}
        hits = engine.search(
            query,
            session_id=payload.get("session_id"),
            limit=int(payload.get("limit", 5)),
            collection=str(payload.get("collection", "conversational_memory")),
            category=payload.get("category"),
        )
        return {"hits": [
            {"content": h.content, "score": h.score, "payload": h.payload,
             "snippet": h.snippet()}
            for h in hits
        ]}
    if action == "delete":
        ok = engine.delete_by_content_key(
            str(payload.get("collection", "conversational_memory")),
            str(payload.get("session_id", "")),
            payload.get("message_id"),
            str(payload.get("content", "")),
        )
        return {"deleted": bool(ok)}
    if action == "consolidate":
        stats = engine.consolidate(
            str(payload.get("collection", "conversational_memory")))
        return {"stats": stats}
    if action == "snapshot":
        dest = settings.snapshots_dir
        got = engine.snapshot_all(dest)
        return {"snapshots": [str(p) for p in got]}
    if action == "backfill":
        from ..memory import Memory

        mem = Memory(settings.db_path)
        count = engine.backfill_from_sqlite(mem, session=payload.get("session_id"))
        return {"indexed": count}
    raise DaemonError(ErrorInfo("unknown_action", False, f"memory_engine has no action '{action}'"))
