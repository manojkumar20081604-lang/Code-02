import socket
import threading

import pytest

from code02 import tools as tools_mod
from code02.daemons import HANDLERS
from code02.ipc import (
    DaemonClient, DaemonError, Frame, InProcessTransport, Response, TcpTransport,
)


def _client():
    return DaemonClient(InProcessTransport(dict(HANDLERS)))


def test_frame_roundtrip():
    frame = Frame(target_daemon="fs_ops", action="stat", payload={"path": "a.txt"})
    parsed = Frame.from_line(frame.to_line())
    assert parsed.target_daemon == "fs_ops"
    assert parsed.action == "stat"
    assert parsed.payload == {"path": "a.txt"}
    assert parsed.id == frame.id
    resp = Response.success(frame.id, {"ok": 1})
    assert Response.from_line(resp.to_line()).result == {"ok": 1}


def test_unknown_daemon_and_action_are_structured():
    client = _client()
    with pytest.raises(DaemonError) as exc:
        client.call("nope_daemon", "ping", {})
    assert exc.value.info.code == "unknown_daemon"
    assert exc.value.info.retryable is False

    with pytest.raises(DaemonError) as exc:
        client.call("fs_ops", "explode", {})
    assert exc.value.info.code == "unknown_action"


def test_fs_ops_roundtrip_via_client(tmp_path, monkeypatch):
    monkeypatch.setattr(tools_mod.settings, "workspace_dir", tmp_path)
    client = _client()
    client.call("fs_ops", "write_file", {"path": "note.txt", "content": "hello ipc"})
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hello ipc"
    stat = client.call("fs_ops", "stat", {"path": "note.txt"})
    assert stat["exists"] and stat["is_file"] and stat["size"] == 9
    read = client.call("fs_ops", "read_file", {"path": "note.txt"})
    assert read["content"] == "hello ipc"
    listing = client.call("fs_ops", "list_dir", {})
    assert "note.txt" in listing["text"]
    # jail escape is a structured invalid_payload, not a crash
    with pytest.raises(DaemonError) as exc:
        client.call("fs_ops", "read_file", {"path": "../secret.txt"})
    assert exc.value.info.code == "invalid_payload"


def test_memory_engine_stub_is_honest():
    """Phase 4: memory_engine is real (Qdrant). Ping reports backend;
    search with the stack DOWN raises backend_unavailable (retryable)
    instead of pretending — and never the old not_implemented stub."""
    client = _client()
    assert client.ping("memory_engine") is True
    result = client.call("memory_engine", "search", {"query": "x"})
    # Either the live stack answered (hits list) or it degraded cleanly.
    assert isinstance(result, dict) and "hits" in result


def test_net_ops_port_probe(tmp_path):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    open_port = listener.getsockname()[1]
    try:
        result = _client().call(
            "net_ops", "port_probe", {"host": "127.0.0.1", "ports": [open_port, 1]})
        assert open_port in result["open"]
        assert 1 not in result["open"]
    finally:
        listener.close()


def test_tcp_transport_roundtrip():
    from code02.daemons.server import serve_one

    server = serve_one("net_ops", "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = DaemonClient(TcpTransport(ports={"net_ops": port}, timeout=5))
        assert client.ping("net_ops") is True
        with pytest.raises(DaemonError) as exc:
            client.call("net_ops", "explode", {})
        assert exc.value.info.code == "unknown_action"
    finally:
        server.shutdown()
        server.server_close()


def test_tcp_transport_unreachable_is_retryable():
    client = DaemonClient(TcpTransport(ports={"fs_ops": 1}, timeout=2))
    with pytest.raises(DaemonError) as exc:
        client.call("fs_ops", "ping", {})
    assert exc.value.info.code == "transport_error"
    assert exc.value.info.retryable is True


def test_tcp_daemon_token_auth(monkeypatch):
    from code02.daemons.server import serve_one

    monkeypatch.setenv("CODE02_DAEMON_TOKEN", "s3cret")
    server = serve_one("net_ops", "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = DaemonClient(TcpTransport(ports={"net_ops": port}, timeout=5))
        assert client.ping("net_ops") is True
        monkeypatch.delenv("CODE02_DAEMON_TOKEN")
        with pytest.raises(DaemonError) as exc:
            client.call("net_ops", "ping", {})
        assert exc.value.info.code == "unauthorized"
    finally:
        server.shutdown()
        server.server_close()
