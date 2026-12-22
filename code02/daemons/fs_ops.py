"""fs_ops daemon (Python v1): workspace-jailed file operations.

Actions: list_dir {} | read_file {path} | write_file {path, content}
| stat {path} | ping {}. Path escapes raise invalid_payload via the
shared jail in tools.py. Rust replacement must keep the jail.
"""
from __future__ import annotations

from .. import tools as _tools
from ..ipc import DaemonError, ErrorInfo


def handle(action: str, payload: dict):
    if action == "ping":
        return {"status": "ok", "daemon": "fs_ops"}
    if action == "list_dir":
        ws = _tools._workspace()
        names = sorted(p.name + ("/" if p.is_dir() else "") for p in ws.iterdir())
        return {"text": "\n".join(names) if names else "Workspace is empty."}
    if action == "read_file":
        path = str(payload.get("path", ""))
        target = _tools._jail(path)
        if not target.is_file():
            raise DaemonError(ErrorInfo("not_found", False, f"no such file in workspace: {path}"))
        text = target.read_text(encoding="utf-8", errors="replace")
        return {"path": path, "content": text[:12000]}
    if action == "write_file":
        path = str(payload.get("path", ""))
        content = str(payload.get("content", ""))
        _tools._backup(path)
        target = _tools._jail(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {"path": path, "chars": len(content)}
    if action == "stat":
        path = str(payload.get("path", ""))
        target = _tools._jail(path)
        return {
            "exists": target.exists(),
            "is_file": target.is_file(),
            "size": target.stat().st_size if target.is_file() else None,
        }
    raise DaemonError(ErrorInfo("unknown_action", False, f"fs_ops has no action '{action}'"))
