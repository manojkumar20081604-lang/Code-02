"""Python daemon handlers behind the IPC protocol (Phase 3).

Each handler takes (action, payload) and returns a JSON-able result or
raises DaemonError. These same handlers are served over TCP by
`python -m code02.daemons.server` and will be replaced one-by-one by
Rust binaries speaking the identical frame protocol (Phase 6).
"""
from __future__ import annotations

from . import fs_ops, memory_engine, net_ops, sys_control

HANDLERS = {
    "sys_control": sys_control.handle,
    "fs_ops": fs_ops.handle,
    "net_ops": net_ops.handle,
    "memory_engine": memory_engine.handle,
}


def default_handlers() -> dict:
    return dict(HANDLERS)
