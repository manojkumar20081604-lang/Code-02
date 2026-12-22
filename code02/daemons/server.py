"""TCP daemon server: serves Python handlers over loopback TCP using
the IPC frame protocol. Rust daemons (Phase 6) replace these processes
one by one without protocol changes.

  python -m code02.daemons.server --daemon fs_ops            # :7702
  python -m code02.daemons.server --all                      # all four
"""
from __future__ import annotations

import argparse
import logging
import os
import socketserver
import threading

from ..ipc import DEFAULT_PORTS, Frame, InProcessTransport, Response
from . import HANDLERS

logger = logging.getLogger(__name__)


class _Handler(socketserver.StreamRequestHandler):
    handlers: dict = HANDLERS

    def handle(self) -> None:
        transport = InProcessTransport(self.handlers)
        while True:
            line = self.rfile.readline()
            if not line:
                break
            try:
                frame = Frame.from_line(line)
            except Exception as exc:  # noqa: BLE001 - malformed frame, structured reply
                from ..ipc import ErrorInfo

                resp = Response.failure("unknown", ErrorInfo(
                    "invalid_payload", False, f"malformed frame: {exc}"))
                self.wfile.write(resp.to_line())
                continue
            expected_token = getattr(self.server, "token", "")
            if expected_token and frame.auth != expected_token:
                from ..ipc import ErrorInfo

                resp = Response.failure(frame.id, ErrorInfo(
                    "unauthorized", False, "daemon token mismatch"))
                self.wfile.write(resp.to_line())
                continue
            self.wfile.write(transport.request(frame).to_line())


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve_one(daemon: str, host: str, port: int) -> _Server:
    server = _Server((host, port), _Handler)
    server.token = os.environ.get("CODE02_DAEMON_TOKEN", "")
    logger.info("daemon %s listening on %s:%d", daemon, host, port)
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="CODE-02 daemon server (Python v1)")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--daemon", choices=sorted(DEFAULT_PORTS))
    group.add_argument("--all", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=None, help="override port (single-daemon mode)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.all:
        servers = [serve_one(name, args.host, args.port or DEFAULT_PORTS[name])
                   for name in DEFAULT_PORTS]
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
        for thread in threads:
            thread.start()
        try:
            threads[0].join()
        except KeyboardInterrupt:
            pass
        for server in servers:
            server.shutdown()
        return 0

    server = serve_one(args.daemon, args.host, args.port or DEFAULT_PORTS[args.daemon])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
