"""net_ops daemon (Python v1): connectivity probes, no shell.

Actions: ping {} | dns_resolve {host} | port_probe {host, ports}
| public_ip {} | health_check {}
Port of the original Code-02 cybersecurity module's probing ideas,
minus the shell-string constructions.
"""
from __future__ import annotations

import socket

import httpx

from ..ipc import DaemonError, ErrorInfo


def handle(action: str, payload: dict):
    if action == "ping":
        return {"status": "ok", "daemon": "net_ops"}
    if action == "dns_resolve":
        host = str(payload.get("host", "")).strip()
        if not host:
            raise DaemonError(ErrorInfo("invalid_payload", False, "dns_resolve needs a host"))
        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror as exc:
            raise DaemonError(ErrorInfo("dns_error", True, f"cannot resolve {host}: {exc}")) from exc
        addresses = sorted({info[4][0] for info in infos})
        return {"host": host, "addresses": addresses}
    if action == "port_probe":
        host = str(payload.get("host", "127.0.0.1")).strip() or "127.0.0.1"
        ports = payload.get("ports") or [80, 443]
        ports = [int(p) for p in list(ports)[:64] if 0 < int(p) < 65536]
        open_ports = []
        for port in ports:
            try:
                with socket.create_connection((host, port), timeout=1.5):
                    open_ports.append(port)
            except OSError:
                continue
        return {"host": host, "open": open_ports}
    if action == "public_ip":
        try:
            resp = httpx.get("https://api.ipify.org?format=text", timeout=8.0)
            resp.raise_for_status()
            return {"ip": resp.text.strip()}
        except httpx.HTTPError as exc:
            raise DaemonError(ErrorInfo("network_error", True, f"public IP lookup failed: {exc}")) from exc
    if action == "health_check":
        online = False
        try:
            socket.getaddrinfo("connectivitycheck.gstatic.com", 80)
            with socket.create_connection(("connectivitycheck.gstatic.com", 80), timeout=3):
                online = True
        except OSError:
            online = False
        return {"online": online}
    raise DaemonError(ErrorInfo("unknown_action", False, f"net_ops has no action '{action}'"))
