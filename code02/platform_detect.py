"""Cross-platform OS detection (adapted from Code-02 core/platform/detect.py).

Neutral by design: no platform is treated as automatically 'full power';
capabilities are descriptive only. Safety decisions live in the tool
registry (SAFE/CONFIRM/BLOCKED), never in OS detection.
"""
from __future__ import annotations

import platform
import sys
from dataclasses import dataclass
from enum import Enum


class OSType(str, Enum):
    WINDOWS = "windows"
    LINUX = "linux"
    MACOS = "macos"
    UNKNOWN = "unknown"


@dataclass
class OSInfo:
    os_type: OSType
    distro: str | None
    version: str
    arch: str
    hostname: str
    python_version: str
    capabilities: list[str]


def _detect_distro() -> str | None:
    import os

    for marker, name in (
        ("/etc/arch-release", "arch"),
        ("/etc/fedora-release", "fedora"),
        ("/etc/redhat-release", "redhat"),
        ("/etc/SuSE-release", "suse"),
        ("/etc/debian_version", "debian"),
    ):
        if os.path.exists(marker):
            return name
    try:
        with open("/etc/os-release", encoding="utf-8", errors="ignore") as fh:
            text = fh.read().lower()
        for needle, name in (
            ("arch", "arch"), ("ubuntu", "ubuntu"), ("fedora", "fedora"),
            ("red hat", "redhat"), ("opensuse", "suse"), ("debian", "debian"),
        ):
            if needle in text:
                return name
    except OSError:
        pass
    return None


def detect_os() -> OSInfo:
    system = platform.system().lower()
    if system == "windows":
        os_type, distro = OSType.WINDOWS, None
        caps = ["chat", "memory", "logging", "file_operations", "process_info",
                "powershell_automation", "winget_install"]
    elif system == "linux":
        os_type, distro = OSType.LINUX, _detect_distro()
        caps = ["chat", "memory", "logging", "file_operations", "process_info",
                "bash_automation", "service_management", "package_management"]
    elif system == "darwin":
        os_type, distro = OSType.MACOS, None
        caps = ["chat", "memory", "logging", "file_operations", "process_info"]
    else:
        os_type, distro = OSType.UNKNOWN, None
        caps = ["chat", "memory", "logging"]
    return OSInfo(
        os_type=os_type,
        distro=distro,
        version=platform.release(),
        arch=platform.machine(),
        hostname=platform.node(),
        python_version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        capabilities=caps,
    )


def platform_label(info: OSInfo | None = None) -> str:
    info = info or detect_os()
    return f"{info.os_type.value}/{info.distro}" if info.distro else info.os_type.value
