"""sys_control daemon (Python v1): app launching + window management.

Rust replacement (Phase 6) must implement the same actions:
open_app {name} | list_windows {} | focus_window {title} | ping {}
Errors are structured: app_not_found / window_not_found (not retryable).
"""
from __future__ import annotations

from ..ipc import DaemonError, ErrorInfo
from .. import tools as _tools


def handle(action: str, payload: dict):
    if action == "ping":
        return {"status": "ok", "daemon": "sys_control"}
    if action == "open_app":
        name = str(payload.get("name", "")).strip()
        if not name:
            raise DaemonError(ErrorInfo("invalid_payload", False, "open_app needs a name"))
        text = _tools._launch_app(name)
        if text.startswith("FAILED:"):
            raise DaemonError(ErrorInfo("app_not_found", False, text[len("FAILED:"):].strip()))
        return {"text": text}
    if action == "list_windows":
        text = _tools._list_windows()
        if text.startswith("FAILED:"):
            raise DaemonError(ErrorInfo("daemon_error", False, text[len("FAILED:"):].strip()))
        return {"text": text}
    if action == "focus_window":
        title = str(payload.get("title", "")).strip()
        text = _tools._focus_window(title)
        if text.startswith("FAILED:"):
            raise DaemonError(ErrorInfo("window_not_found", False, text[len("FAILED:"):].strip()))
        return {"text": text}
    if action == "close_app":
        name = str(payload.get("name", "")).strip()
        text = _tools._close_app_impl(name)
        if text.startswith("FAILED:"):
            raise DaemonError(ErrorInfo("app_not_found", False, text[len("FAILED:"):].strip()))
        return {"text": text}
    if action == "login_first_profile":
        text = _tools._login_first_profile_impl()
        if text.startswith("FAILED:"):
            raise DaemonError(ErrorInfo("daemon_error", False, text[len("FAILED:"):].strip()))
        return {"text": text}
    if action == "play_song":
        query = str(payload.get("query", "")).strip()
        if not query:
            raise DaemonError(ErrorInfo("invalid_payload", False, "play_song needs a query"))
        return {"text": _tools._play_song_impl(query)}
    if action == "stop_music":
        return {"text": _tools._stop_music_impl()}
    if action == "list_apps":
        return {"text": _tools._list_apps_impl()}
    raise DaemonError(ErrorInfo("unknown_action", False, f"sys_control has no action '{action}'"))
