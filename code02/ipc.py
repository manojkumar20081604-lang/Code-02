"""IPC frame protocol between the Python frontend and domain daemons.

Implements the Zero Two spec (docs/MASTER_PLAN.md Phase 3):
- Request frame:  {id, target_daemon, action, timestamp, payload}
- Error frame:    {code, retryable, message}  (structured daemon errors)
- Response frame: {id, ok, result | error, timestamp}

Transports (same protocol, swappable):
- InProcessTransport: Python daemon handlers in the same process (default)
- TcpTransport:       loopback TCP, newline-delimited JSON, one port per
                      daemon (7701 sys_control, 7702 fs_ops, 7703 net_ops,
                      7704 memory_engine) — today used by the Python
                      daemon server, tomorrow by the Rust daemons.
Named pipes (Windows) can replace TCP later without protocol changes.
"""
from __future__ import annotations

import json
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

DEFAULT_PORTS = {
    "sys_control": 7701,
    "fs_ops": 7702,
    "net_ops": 7703,
    "memory_engine": 7704,
}

DAEMONS = tuple(DEFAULT_PORTS)


@dataclass
class ErrorInfo:
    code: str
    retryable: bool
    message: str

    def to_dict(self) -> dict:
        return {"code": self.code, "retryable": self.retryable, "message": self.message}

    @classmethod
    def from_dict(cls, data: dict) -> "ErrorInfo":
        return cls(
            code=str(data.get("code", "daemon_error")),
            retryable=bool(data.get("retryable", False)),
            message=str(data.get("message", "")),
        )


class DaemonError(Exception):
    """Structured daemon failure (spec: code / retryable / message)."""

    def __init__(self, info: ErrorInfo) -> None:
        super().__init__(info.message)
        self.info = info

    @classmethod
    def raise_(cls, code: str, retryable: bool, message: str) -> "DaemonError":
        return cls(ErrorInfo(code, retryable, message))


@dataclass
class Frame:
    target_daemon: str
    action: str
    payload: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    timestamp: float = field(default_factory=time.time)
    auth: str = ""  # optional shared token (CODE02_DAEMON_TOKEN, TCP only)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "target_daemon": self.target_daemon,
            "action": self.action,
            "timestamp": self.timestamp,
            "payload": self.payload,
            "auth": self.auth,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Frame":
        return cls(
            target_daemon=str(data["target_daemon"]),
            action=str(data["action"]),
            payload=dict(data.get("payload") or {}),
            id=str(data.get("id") or uuid.uuid4().hex),
            timestamp=float(data.get("timestamp") or time.time()),
            auth=str(data.get("auth") or ""),
        )

    def to_line(self) -> bytes:
        return (json.dumps(self.to_dict()) + "\n").encode("utf-8")

    @classmethod
    def from_line(cls, line: bytes) -> "Frame":
        return cls.from_dict(json.loads(line.decode("utf-8")))


@dataclass
class Response:
    id: str
    ok: bool
    result: Any = None
    error: ErrorInfo | None = None
    timestamp: float = field(default_factory=time.time)

    @classmethod
    def success(cls, frame_id: str, result: Any) -> "Response":
        return cls(id=frame_id, ok=True, result=result)

    @classmethod
    def failure(cls, frame_id: str, error: ErrorInfo) -> "Response":
        return cls(id=frame_id, ok=False, error=error)

    def to_dict(self) -> dict:
        data: dict[str, Any] = {
            "id": self.id, "ok": self.ok, "timestamp": self.timestamp,
        }
        if self.ok:
            data["result"] = self.result
        else:
            data["error"] = self.error.to_dict() if self.error else {}
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Response":
        error = ErrorInfo.from_dict(data["error"]) if data.get("error") else None
        return cls(
            id=str(data.get("id", "")),
            ok=bool(data.get("ok", False)),
            result=data.get("result"),
            error=error,
            timestamp=float(data.get("timestamp") or time.time()),
        )

    def to_line(self) -> bytes:
        return (json.dumps(self.to_dict()) + "\n").encode("utf-8")

    @classmethod
    def from_line(cls, line: bytes) -> "Response":
        return cls.from_dict(json.loads(line.decode("utf-8")))


Handler = Callable[[str, dict], Any]


class Transport(Protocol):
    def request(self, frame: Frame) -> Response: ...


class InProcessTransport:
    """Dispatch frames to in-process Python daemon handlers."""

    def __init__(self, handlers: dict[str, Handler]) -> None:
        self.handlers = handlers

    def request(self, frame: Frame) -> Response:
        handler = self.handlers.get(frame.target_daemon)
        if handler is None:
            return Response.failure(frame.id, ErrorInfo(
                "unknown_daemon", False, f"Unknown daemon: {frame.target_daemon}"))
        try:
            result = handler(frame.action, frame.payload)
        except DaemonError as exc:
            return Response.failure(frame.id, exc.info)
        except (KeyError, TypeError, ValueError) as exc:
            return Response.failure(frame.id, ErrorInfo(
                "invalid_payload", False, str(exc)))
        except Exception as exc:  # noqa: BLE001 - structured, never crash caller
            return Response.failure(frame.id, ErrorInfo(
                "internal_error", True, f"{type(exc).__name__}: {exc}"))
        return Response.success(frame.id, result)


class TcpTransport:
    """Loopback TCP, one connection per request, JSON-lines framing."""

    def __init__(self, host: str = "127.0.0.1", ports: dict | None = None,
                 timeout: float = 15.0) -> None:
        self.host = host
        self.ports = dict(ports or DEFAULT_PORTS)
        self.timeout = timeout

    def request(self, frame: Frame) -> Response:
        port = self.ports.get(frame.target_daemon)
        if port is None:
            return Response.failure(frame.id, ErrorInfo(
                "unknown_daemon", False, f"Unknown daemon: {frame.target_daemon}"))
        token = os.environ.get("CODE02_DAEMON_TOKEN", "")
        if token:
            frame.auth = token
        try:
            with socket.create_connection((self.host, port), timeout=self.timeout) as sock:
                sock.settimeout(self.timeout)
                sock.sendall(frame.to_line())
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
        except OSError as exc:
            raise DaemonError(ErrorInfo(
                "transport_error", True,
                f"Cannot reach daemon {frame.target_daemon} on {self.host}:{port}: {exc}")) from exc
        if not buf:
            raise DaemonError(ErrorInfo(
                "transport_error", True,
                f"Daemon {frame.target_daemon} closed without responding"))
        return Response.from_line(buf)


class DaemonClient:
    """Frontend-side client: call(daemon, action, payload) -> result."""

    def __init__(self, transport: Transport) -> None:
        self.transport = transport

    def call(self, daemon: str, action: str, payload: dict | None = None) -> Any:
        frame = Frame(target_daemon=daemon, action=action, payload=payload or {})
        response = self.transport.request(frame)
        if response.id != frame.id:
            raise DaemonError(ErrorInfo(
                "id_mismatch", True, "Daemon response id does not match request"))
        if not response.ok:
            raise DaemonError(response.error or ErrorInfo("daemon_error", False, "unknown error"))
        return response.result

    def ping(self, daemon: str) -> bool:
        try:
            result = self.call(daemon, "ping", {})
            return bool(result) and result.get("status") == "ok"
        except Exception:
            return False


_default_client: DaemonClient | None = None


def get_default_client() -> DaemonClient:
    """Transport from CODE02_TRANSPORT (inprocess default | tcp)."""
    global _default_client
    if _default_client is None:
        if os.environ.get("CODE02_TRANSPORT", "inprocess").lower() == "tcp":
            transport: Transport = TcpTransport()
        else:
            from .daemons import default_handlers  # lazy: avoids import cycle

            transport = InProcessTransport(default_handlers())
        _default_client = DaemonClient(transport)
    return _default_client


def reset_default_client() -> None:
    global _default_client
    _default_client = None
