"""Built-in tools. File tools are jailed to workspace/; writes are
CONFIRM-gated and journaled for undo. Web reads reject private/loopback
addresses and re-check redirects (SSRF-lite, same contract as `02`)."""
from __future__ import annotations

import ast
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import wave
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_plus, urlencode, urlparse

import httpx

from .config import settings
from .ipc import DaemonError, get_default_client
from .platform_detect import detect_os, platform_label
from .security_text import wrap_untrusted
from .tools_registry import Permission, Tool, ToolResult, ResultStatus


def _now_text() -> str:
    return datetime.now().strftime("%A, %d %B %Y %H:%M:%S")


# -- safe calculator (AST whitelist, no eval) ---------------------------
_ALLOWED_NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant,
                  ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
                  ast.Pow, ast.USub, ast.UAdd, ast.Load)


def _safe_calculate(expression: str) -> str:
    """Evaluate arithmetic by walking the AST (never eval): bool
    constants rejected, exponent/result magnitudes bounded."""
    if len(expression) > 200:
        raise ValueError("expression too long")
    tree = ast.parse(expression, mode="eval")

    def ev(node):
        if isinstance(node, ast.Constant):
            if type(node.value) not in (int, float):  # exact type excludes bool
                raise ValueError("only numeric constants allowed")
            if abs(node.value) > 1e12:
                raise ValueError("number too large")
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            value = ev(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp):
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow):
                if abs(right) > 12 or abs(left) > 1e6:
                    raise ValueError("exponent too large")
                result = left ** right
            elif isinstance(node.op, ast.Add):
                result = left + right
            elif isinstance(node.op, ast.Sub):
                result = left - right
            elif isinstance(node.op, ast.Mult):
                result = left * right
            elif isinstance(node.op, ast.Div):
                if right == 0:
                    raise ValueError("division by zero")
                result = left / right
            elif isinstance(node.op, ast.FloorDiv):
                if right == 0:
                    raise ValueError("division by zero")
                result = left // right
            elif isinstance(node.op, ast.Mod):
                if right == 0:
                    raise ValueError("division by zero")
                result = left % right
            else:
                raise ValueError(f"disallowed operator: {type(node.op).__name__}")
            if not math.isfinite(result) or abs(result) > 1e15:
                raise ValueError("result too large")
            return result
        raise ValueError(f"disallowed element: {type(node).__name__}")

    value = ev(tree.body)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)


# -- workspace jail + undo journal ---------------------------------------
def _workspace() -> Path:
    path = settings.workspace_dir
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _jail(relative: str) -> Path:
    target = (_workspace() / relative).resolve()
    if _workspace() not in target.parents and target != _workspace():
        raise ValueError("path escapes workspace")
    return target


def _backup(relative: str) -> Path | None:
    """Back up a workspace file under backups/<stamp-uuid>/<relpath> so
    undo restores the exact subdirectory and same-second writes never
    collide."""
    source = _jail(relative)
    if not source.is_file():
        return None
    rel = source.relative_to(_workspace())
    stamp = f"{int(time.time() * 1000):013d}-{uuid.uuid4().hex[:8]}"
    dest = settings.data_dir / "backups" / stamp / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, dest)
    return dest


# -- web ------------------------------------------------------------------
def _public_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("only http/https URLs with a host are allowed")
    host = parsed.hostname
    if host in ("localhost",) or host.endswith(".local"):
        raise ValueError("loopback/local hosts are not allowed")
    ip = None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None  # hostname, not an IP literal
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved):
        raise ValueError("private/loopback addresses are not allowed")
    if ip is None:
        # Resolve the hostname and check every answer — blocks DNS
        # rebinding names like localtest.me that point at 127.0.0.1.
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                       proto=socket.IPPROTO_TCP)
        except (socket.gaierror, UnicodeError):
            infos = []  # unresolvable here; the fetch itself will fail honestly
        for info in infos:
            try:
                resolved = ipaddress.ip_address(info[4][0])
            except (ValueError, IndexError):
                continue
            if resolved.is_private or resolved.is_loopback or resolved.is_link_local \
                    or resolved.is_reserved or resolved.is_multicast:
                raise ValueError(f"host {host} resolves to a non-public address")
    return url


def _web_search(query: str) -> str:
    url = "https://www.bing.com/search?" + urlencode({"format": "rss", "q": query})
    resp = httpx.get(url, timeout=15.0, follow_redirects=True,
                     headers={"User-Agent": "Mozilla/5.0 CODE-02"})
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    items = []
    for item in root.iter("item"):
        title = item.findtext("title", "").strip()
        link = item.findtext("link", "").strip()
        desc = re.sub(r"<[^>]+>", "", item.findtext("description", "")).strip()
        if title and link:
            items.append(f"- {title}\n  {link}\n  {desc[:240]}")
        if len(items) >= 6:
            break
    if not items:
        return "No results found."
    return wrap_untrusted("web search results", "\n".join(items))


def _read_web_page(url: str, max_chars: int = 8000) -> str:
    current = _public_url(url)
    if not _approved_host(current):
        raise ValueError(
            f"host '{urlparse(current).hostname}' is not in the approved-sites "
            "allowlist (browser browsing is restricted by design)")
    for _ in range(5):
        resp = httpx.get(current, timeout=20.0, follow_redirects=False,
                         headers={"User-Agent": "Mozilla/5.0 CODE-02"})
        if resp.is_redirect:
            location = resp.headers.get("location", "")
            if not location:
                raise ValueError("redirect without location")
            current = _public_url(location if location.startswith("http") else
                                  f"{urlparse(current).scheme}://{urlparse(current).netloc}{location}")
            continue
        resp.raise_for_status()
        html = resp.text
        break
    else:
        raise ValueError("too many redirects")
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return wrap_untrusted("web page", text[:max_chars])


# -- open app / website -----------------------------------------------------
def _app_key(name: str) -> str:
    """Normalize spoken app names: 'chrome browser' -> 'chrome',
    'the Firefox app' -> 'firefox'."""
    key = name.strip().lower().rstrip(".!?")
    key = re.sub(r"^(?:the|my)\s+", "", key)
    key = re.sub(r"\s+(browser|app|window)$", "", key)
    return key.strip()


_KNOWN_SITES = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
}

_WIN_APP_PATHS = {
    "firefox": [r"C:\Program Files\Mozilla Firefox\firefox.exe",
                r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe"],
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "code": [r"C:\Program Files\Microsoft VS Code\Code.exe"],
    "vscode": [r"C:\Program Files\Microsoft VS Code\Code.exe"],
    "spotify": [r"C:\Users\Public\Desktop\Spotify.exe"],
    "notepad": [r"C:\Windows\System32\notepad.exe"],
    "calculator": [r"C:\Windows\System32\calc.exe"],
    "explorer": [r"C:\Windows\explorer.exe"],
}


_app_index_cache: dict | None = None


def _app_index() -> dict:
    """Discover installed apps once (cached):
    Windows: Get-StartApps (incl. Store apps) + registry App Paths +
    %LOCALAPPDATA%\\Programs exes. Linux: .desktop files.
    Values: ('exe', path) | ('shell', AppsFolder AppID)."""
    global _app_index_cache
    if _app_index_cache is not None:
        return _app_index_cache
    index: dict[str, tuple[str, str]] = {}
    try:
        if sys.platform.startswith("win"):
            # Start Menu / Store apps (Get-StartApps is the complete list)
            try:
                out = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "Get-StartApps | ConvertTo-Json -Compress"],
                    capture_output=True, text=True, timeout=10)
                entries = json.loads(out.stdout or "[]")
                if isinstance(entries, dict):
                    entries = [entries]
                for entry in entries:
                    app_name = str(entry.get("Name", "")).strip()
                    app_id = str(entry.get("AppID", "")).strip()
                    if app_name and app_id:
                        index.setdefault(_app_key(app_name), ("shell", app_id))
            except Exception:
                pass
            # Registry App Paths: exe name -> full path
            try:
                import winreg

                for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                    for sub in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths",
                                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"):
                        try:
                            key = winreg.OpenKey(hive, sub)
                        except OSError:
                            continue
                        i = 0
                        while True:
                            try:
                                sub_name = winreg.EnumKey(key, i)
                            except OSError:
                                break
                            try:
                                with winreg.OpenKey(key, sub_name) as sk:
                                    path, _kind = winreg.QueryValueEx(sk, "")
                                if path:
                                    index.setdefault(_app_key(sub_name), ("exe", path))
                                    index.setdefault(_app_key(Path(path).stem), ("exe", path))
                            except OSError:
                                pass
                            i += 1
            except Exception:
                pass
            # Per-user Programs (Discord, VS Code user install, ...)
            base = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs"
            if base.is_dir():
                for exe in base.glob("*/*.exe"):
                    index.setdefault(_app_key(exe.stem), ("exe", str(exe)))
        else:
            for app_dir in (Path("/usr/share/applications"),
                            Path.home() / ".local" / "share" / "applications"):
                if not app_dir.is_dir():
                    continue
                for desktop in app_dir.glob("*.desktop"):
                    try:
                        name = exec_line = None
                        for line in desktop.read_text(encoding="utf-8", errors="ignore").splitlines():
                            if line.startswith("Name="):
                                name = line[5:].strip()
                            elif line.startswith("Exec="):
                                exec_line = line[5:].strip()
                        if name and exec_line:
                            binary = exec_line.split()[0].strip("%")
                            index.setdefault(_app_key(name), ("exe", binary))
                    except OSError:
                        continue
    except Exception:
        pass
    if index:  # cache only successful discovery; retry next call if empty
        _app_index_cache = index
    return index


def _resolve_app(name: str):
    """Return ('url', url) | ('exe', path) | ('shell', appid) | None."""
    key = _app_key(name)
    if key in _KNOWN_SITES:
        return ("url", _KNOWN_SITES[key])
    if key.startswith(("http://", "https://")):
        return ("url", key)
    if not key:
        return None
    index = _app_index()
    if key in index:
        return index[key]
    candidates = [key]
    if sys.platform.startswith("win") and "." not in key:
        candidates.append(key + ".exe")
    for cand in candidates:
        found = shutil.which(cand)
        if found:
            return ("exe", found)
    if sys.platform.startswith("win"):
        for path in _WIN_APP_PATHS.get(key, []):
            if Path(path).is_file():
                return ("exe", path)
    # Fuzzy: known app/site word inside the phrase ("chrome" in
    # "google chrome", "youtube in it", "open chrome please").
    words = key.split()
    for site, url in _KNOWN_SITES.items():
        if site in words:
            return ("url", url)
    fuzzy = [k for k in index if k and (k in words or k in key or key in k)]
    if fuzzy:
        fuzzy.sort(key=lambda k: (len(k), k))
        return index[fuzzy[0]]
    for app, exe in _APP_EXE.items():
        if app in words:
            found = shutil.which(exe) or shutil.which(app)
            if found:
                return ("exe", found)
            for path in _WIN_APP_PATHS.get(app, []):
                if Path(path).is_file():
                    return ("exe", path)
    return None


def _launch_app(name: str) -> str:
    resolved = _resolve_app(name)
    if resolved is None:
        return f"FAILED: I don't know how to open '{name}' on this PC. Try an installed app name like Firefox, Chrome, Notepad, or YouTube."
    kind, target = resolved
    if kind == "url":
        webbrowser.open(target)
        return f"Opened {name} in your browser."
    if kind == "shell":  # Windows Store / Start-Menu app
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{target}"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return f"Opened {name}."
    subprocess.Popen([target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return f"Opened {name}."


def _list_apps_impl(limit: int = 60) -> str:
    names = sorted(_app_index().keys())
    if not names:
        return "FAILED: no installed apps discovered on this PC."
    shown = names[:limit]
    suffix = f"\n... and {len(names) - limit} more" if len(names) > limit else ""
    return "Apps I can open:\n" + "\n".join(f"- {n}" for n in shown) + suffix


def _net_via_daemon() -> str | ToolResult:
    try:
        health = get_default_client().call("net_ops", "health_check", {})
        ip = get_default_client().call("net_ops", "public_ip", {})
        return f"Internet: {'online' if health.get('online') else 'OFFLINE'}. Public IP: {ip.get('ip', 'unknown')}."
    except DaemonError as exc:
        return _daemon_failed(exc)


def _probe_via_daemon(host: str = "127.0.0.1", ports=None) -> str | ToolResult:
    try:
        result = get_default_client().call(
            "net_ops", "port_probe", {"host": host, "ports": ports or [80, 443, 8000, 11434]})
        open_ports = result.get("open", [])
        return f"Open ports on {host}: {open_ports if open_ports else 'none'}."
    except DaemonError as exc:
        return _daemon_failed(exc)


def _close_windows_matching(token: str) -> int:
    """Polite WM_CLOSE to every visible window whose title contains token.
    Returns how many windows were asked to close."""
    needle = token.strip().lower()
    if sys.platform.startswith("win"):
        import win32con
        import win32gui

        closed = 0

        def _cb(hwnd, _extra):
            nonlocal closed
            if win32gui.IsWindowVisible(hwnd) and needle in win32gui.GetWindowText(hwnd).lower():
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
                closed += 1
            return True

        win32gui.EnumWindows(_cb, None)
        return closed
    found = shutil.which("wmctrl")
    if found:
        proc = subprocess.run([found, "-c", token], capture_output=True, text=True, timeout=10)
        return 1 if proc.returncode == 0 else 0
    return 0


_APP_EXE = {
    "chrome": "chrome.exe", "firefox": "firefox.exe", "notepad": "notepad.exe",
    "code": "Code.exe", "vscode": "Code.exe", "spotify": "Spotify.exe",
    "calculator": "CalculatorApp.exe",
}


def _close_app_impl(name: str) -> str:
    token = _app_key(name)
    if not token:
        return "FAILED: no app name given."
    closed = _close_windows_matching(token)
    if closed == 0:
        # No matching window (maybe the app never opened, or title differs):
        # fall back to terminating by executable name.
        exe = _APP_EXE.get(token)
        killed = 0
        if exe:
            try:
                import psutil

                for proc in psutil.process_iter(["name"]):
                    if (proc.info["name"] or "").lower() == exe.lower():
                        proc.terminate()
                        killed += 1
            except Exception:
                killed = 0
        if killed:
            return f"Closed {name} ({killed} process(es) terminated)."
        return f"FAILED: no window or process found for '{name}'."
    time.sleep(1.2)
    remaining = _close_windows_matching(token)
    if remaining:
        # Polite close refused — stop the processes by exe name.
        exe = _APP_EXE.get(token, "")
        try:
            import psutil

            for proc in psutil.process_iter(["name"]):
                if exe and (proc.info["name"] or "").lower() == exe.lower():
                    proc.terminate()
        except Exception:
            pass
        return f"Closed {name} (forced after polite close refused)."
    return f"Closed {name}."


def _login_first_profile_impl() -> str:
    _close_app_impl("chrome")
    time.sleep(0.8)
    resolved = _resolve_app("chrome")
    if resolved is None or resolved[0] != "exe":
        return "FAILED: Chrome not found on this PC."
    subprocess.Popen([resolved[1], "--profile-directory=Default"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return ("Opened Chrome with your first profile (Default). "
            "If it asks you to sign in, that profile has no saved Google login.")


def _close_via_daemon(name: str) -> str | ToolResult:
    try:
        return get_default_client().call("sys_control", "close_app", {"name": name})["text"]
    except DaemonError as exc:
        if exc.info.code == "transport_error":
            return _close_app_impl(name)
        return _daemon_failed(exc)


def _login_first_profile_via_daemon() -> str | ToolResult:
    try:
        return get_default_client().call("sys_control", "login_first_profile", {})["text"]
    except DaemonError as exc:
        if exc.info.code == "transport_error":
            return _login_first_profile_impl()
        return _daemon_failed(exc)


def _daemon_failed(exc: DaemonError) -> ToolResult:
    return ToolResult(ResultStatus.FAILED, exc.info.message)


def _open_via_daemon(name: str) -> str | ToolResult:
    try:
        get_default_client().call("sys_control", "open_app", {"name": name})
        return f"Opened {name}."
    except DaemonError as exc:
        if exc.info.code == "transport_error":
            return _launch_app(name)
        return _daemon_failed(exc)


def _list_windows_via_daemon() -> str | ToolResult:
    try:
        return get_default_client().call("sys_control", "list_windows", {})["text"]
    except DaemonError as exc:
        if exc.info.code == "transport_error":
            return _list_windows()
        return _daemon_failed(exc)


def _focus_window_via_daemon(title: str) -> str | ToolResult:
    try:
        return get_default_client().call("sys_control", "focus_window", {"title": title})["text"]
    except DaemonError as exc:
        if exc.info.code == "transport_error":
            return _focus_window(title)
        return _daemon_failed(exc)


def _list_apps_via_daemon() -> str | ToolResult:
    try:
        return get_default_client().call("sys_control", "list_apps", {})["text"]
    except DaemonError as exc:
        if exc.info.code == "transport_error":
            return _list_apps_impl()
        return _daemon_failed(exc)


# -- computer control (mouse/keyboard/screen/windows) ----------------------
# Voice-initiated = user consent (no confirmation dialogs, per owner
# request). pyautogui FAILSAFE stays ON: slam mouse to a screen corner
# to abort any automation instantly. Coordinates are validated against
# the real screen size before acting.
def _pyautogui():
    try:
        import pyautogui
    except ImportError as exc:
        raise RuntimeError("pyautogui not installed (pip install pyautogui)") from exc
    pyautogui.FAILSAFE = True
    return pyautogui


def _check_xy(x: int, y: int) -> tuple[int, int]:
    pag = _pyautogui()
    width, height = pag.size()
    x, y = int(x), int(y)
    if not (0 <= x < width and 0 <= y < height):
        raise ValueError(f"coordinates ({x},{y}) outside screen {width}x{height}")
    return x, y


def _take_screenshot() -> str:
    pag = _pyautogui()
    shots = settings.data_dir / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    path = shots / datetime.now().strftime("screen-%Y%m%d-%H%M%S.png")
    pag.screenshot(str(path))
    return f"Screenshot saved to {path} ({path.stat().st_size // 1024} KB)."


# Approved-sites browser allowlist (Phase 6, from `02/browser/`):
# read_web_page may only fetch these hosts (plus their subdomains).
# Everything else is refused honestly — no open-web browsing by tools.
APPROVED_HOSTS = (
    "en.wikipedia.org", "wikipedia.org",
    "docs.python.org", "python.org",
    "developer.mozilla.org", "mozilla.org",
    "github.com", "raw.githubusercontent.com",
    "stackoverflow.com", "news.bbc.com", "bbc.com",
    "www.bing.com", "bing.com",
    "www.google.com", "google.com",
    "economictimes.indiatimes.com", "indiatimes.com",
    "thehindu.com", "ndtv.com",
)


def _approved_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == a or host.endswith("." + a) for a in APPROVED_HOSTS)


def _observe_screen() -> str:
    """Phase 6 observe step: visible windows + fresh screenshot.
    The vision hook (describe_screen) narrates it when a vision
    model is configured; without one this stays factual text."""
    wins = _list_windows()
    shot = _take_screenshot()
    return f"Visible windows:\n{wins}\n{shot}"


def _ocr_image(path) -> str:
    """Windows built-in OCR (en-US/en-GB ship with Windows 11) via
    tools/ocr.ps1. No downloads. Returns recognized text or ''."""
    import subprocess as _sp

    script = settings.root / "tools" / "ocr.ps1"
    if not script.is_file():
        return ""
    try:
        proc = _sp.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(script), str(path)],
            capture_output=True, text=False, timeout=120)
        if proc.returncode == 0 and proc.stdout:
            # PowerShell emits UTF-8; decoding as cp1252 crashes on
            # smart quotes/₹/emoji in OCR text (live UnicodeDecodeError).
            return proc.stdout.decode("utf-8", errors="replace").strip()
    except Exception:
        pass
    return ""


def _read_screen() -> str:
    """Read the screen's TEXT via Windows OCR (works today, no model
    download). She reads what's written; images/layout she still
    cannot see — describe_screen is honest about that distinction."""
    shots = settings.data_dir / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    path = shots / datetime.now().strftime("read-%Y%m%d-%H%M%S.png")
    try:
        pag = _pyautogui()
        pag.screenshot(str(path))
    except Exception as exc:
        return f"FAILED: screenshot failed ({exc})."
    text = _ocr_image(path)
    if not text:
        return (f"Screenshot saved to {path}, but no readable text was found "
                "(blank/dark screen, or OCR unavailable).")
    return f"Screen text (OCR): {text[:1500]}"


def _describe_screen(question: str = "") -> str:
    """Vision hook: screenshot -> model description when configured
    (CODE02_VISION_MODEL via Ollama). Without a vision model she
    falls back to OCR text-reading — honest, never fabricated.
    No model is downloaded."""
    import base64 as _b64

    shots = settings.data_dir / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    path = shots / datetime.now().strftime("describe-%Y%m%d-%H%M%S.png")
    try:
        pag = _pyautogui()
        pag.screenshot(str(path))
    except Exception as exc:
        return f"FAILED: screenshot failed ({exc})."
    model = (getattr(settings, "vision_model", "") or "").strip()
    if not model:
        ocr_text = _ocr_image(path)
        if ocr_text:
            return (f"I can't see images yet (no vision model), but I can read "
                    f"the screen text: {ocr_text[:1200]}")
        return (f"Screenshot saved to {path} ({path.stat().st_size // 1024} KB). "
                "No vision model configured and no readable text found — "
                "set CODE02_VISION_MODEL (e.g. llava) for image understanding. "
                "I won't guess what's on screen.")
    try:
        import httpx as _httpx

        prompt = question.strip() or "Describe what is on this screen briefly."
        resp = _httpx.post(
            f"{settings.ollama_host.rstrip('/')}/api/generate",
            json={"model": model, "prompt": prompt,
                  "images": [_b64.b64encode(path.read_bytes()).decode("ascii")]},
            timeout=120.0)
        resp.raise_for_status()
        text = (resp.json() or {}).get("response", "").strip()
        return text or "FAILED: vision model returned nothing."
    except Exception as exc:  # noqa: BLE001
        return f"FAILED: vision model call failed ({exc}). Screenshot: {path}"


def _lockdown() -> str:
    """Video lockdown protocol: lock the workstation + snapshot."""
    shot = ""
    try:
        shot = _take_screenshot()
    except Exception:
        shot = "screenshot failed"
    locked = False
    try:
        if sys.platform.startswith("win"):
            import ctypes

            locked = bool(ctypes.windll.user32.LockWorkStation())
        else:
            import shutil as _sh
            import subprocess as _sp

            for cmd in (["loginctl", "lock-session"], ["qdbus", "org.freedesktop.ScreenSaver",
                                                      "/ScreenSaver", "Lock"]):
                if _sh.which(cmd[0]):
                    locked = _sp.run(cmd, capture_output=True, timeout=10).returncode == 0
                    break
    except Exception:
        locked = False
    return (f"Lockdown: workstation {'locked' if locked else 'NOT locked (call failed)'}. "
            f"Snapshot before lock: {shot}")


def _list_windows() -> str:
    if sys.platform.startswith("win"):
        import win32gui

        titles: list[str] = []

        def _cb(hwnd, _extra):
            if win32gui.IsWindowVisible(hwnd):
                title = win32gui.GetWindowText(hwnd).strip()
                if title:
                    titles.append(title)
            return True

        win32gui.EnumWindows(_cb, None)
        return "\n".join(f"- {t}" for t in titles[:40]) or "No visible windows."
    found = shutil.which("wmctrl")
    if found:
        out = subprocess.run([found, "-l"], capture_output=True, text=True, timeout=10)
        return out.stdout.strip() or "No visible windows."
    return "FAILED: window listing needs wmctrl on Linux (or run on Windows)."


def _focus_window(title: str) -> str:
    needle = title.strip().lower()
    if sys.platform.startswith("win"):
        import win32gui

        matches: list[int] = []

        def _cb(hwnd, _extra):
            if win32gui.IsWindowVisible(hwnd) and needle in win32gui.GetWindowText(hwnd).lower():
                matches.append(hwnd)
            return True

        win32gui.EnumWindows(_cb, None)
        if not matches:
            return f"FAILED: no window containing '{title}'."
        win32gui.SetForegroundWindow(matches[0])
        return f"Focused window containing '{title}'."
    found = shutil.which("wmctrl")
    if found:
        proc = subprocess.run([found, "-a", title], capture_output=True, text=True, timeout=10)
        return "Focused window." if proc.returncode == 0 else f"FAILED: no window containing '{title}'."
    return "FAILED: focusing windows needs wmctrl on Linux (or run on Windows)."


def _mouse_move(x: int, y: int) -> str:
    pag = _pyautogui()
    x, y = _check_xy(x, y)
    pag.moveTo(x, y)
    return f"Moved mouse to ({x},{y})."


def _mouse_click(x: int, y: int, button: str = "left", clicks: int = 1) -> str:
    pag = _pyautogui()
    x, y = _check_xy(x, y)
    if button not in ("left", "right", "middle"):
        return "FAILED: button must be left, right or middle."
    pag.click(x, y, clicks=int(clicks), button=button)
    return f"Clicked ({x},{y}) {button} x{int(clicks)}."


def _type_text(text: str) -> str:
    if len(text) > 2000:
        return "FAILED: text too long (max 2000 chars)."
    pag = _pyautogui()
    pag.typewrite(text, interval=0.02)
    return f"Typed {len(text)} chars."


def _press_key(keys: str) -> str:
    pag = _pyautogui()
    parts = [p.strip().lower() for p in keys.split("+") if p.strip()]
    if not parts:
        return "FAILED: no key given."
    if len(parts) == 1:
        pag.press(parts[0])
    else:
        pag.hotkey(*parts)
    return f"Pressed {'+'.join(parts)}."


def _scroll_at(x: int, y: int, clicks: int = 3) -> str:
    pag = _pyautogui()
    x, y = _check_xy(x, y)
    pag.scroll(int(clicks), x=x, y=y)
    return f"Scrolled {int(clicks)} at ({x},{y})."


# -- music playback (yt-dlp + ffmpeg + sounddevice) ------------------------
_music_stop = threading.Event()
_music_thread: threading.Thread | None = None


def _play_music_samples(data, rate: int, _started: threading.Event | None = None) -> bool:
    """Play music samples; returns True only if audio actually started
    (stream active within 1s). Callers must not claim 'Playing' on
    False — live bug: repeated 'Playing X' with silence."""
    started = _started if _started is not None else threading.Event()
    try:
        import sounddevice as sd

        sd.play(data, samplerate=rate)

        def _watch() -> None:
            for _ in range(20):
                if _music_stop.is_set():
                    return
                stream = sd.get_stream()
                if stream is not None and stream.active:
                    started.set()
                    return
                time.sleep(0.05)

        threading.Thread(target=_watch, daemon=True).start()
        while True:
            if _music_stop.is_set():
                sd.stop()
                return started.is_set()
            stream = sd.get_stream()
            if stream is None or not stream.active:
                return started.is_set()
            started.set()
            time.sleep(0.05)
    except Exception:
        return False


def _halt_music() -> None:
    _music_stop.set()
    try:
        import sounddevice as sd

        sd.stop()
    except Exception:
        pass


def _download_song(query: str) -> Path | None:
    """yt-dlp search + download best audio as WAV (ffmpeg converts).
    Per-query cache: replaying the same song is instant."""
    music_dir = settings.data_dir / "music"
    music_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")[:60] or "song"
    cached = music_dir / f"cache-{slug}.wav"
    if cached.is_file() and cached.stat().st_size > 1000:
        return cached
    for old in music_dir.glob("song-*"):
        try:
            old.unlink()
        except OSError:
            pass
    try:
        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None
    template = str(music_dir / "song-%(id)s.%(ext)s")
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "-x",
           "--audio-format", "wav", "--ffmpeg-location", ffmpeg_exe,
           "-o", template, f"ytsearch1:{query}"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=240)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    wavs = sorted(music_dir.glob("song-*.wav"), key=lambda p: p.stat().st_mtime)
    if not wavs:
        return None
    try:
        shutil.copy2(wavs[-1], cached)
        return cached
    except OSError:
        return wavs[-1]


def _play_song_impl(query: str) -> str:
    global _music_thread
    _halt_music()
    path = _download_song(query)
    if path is None:
        from urllib.parse import quote_plus

        webbrowser.open("https://www.youtube.com/results?search_query=" + quote_plus(query))
        return f"Couldn't play directly — opened YouTube search for {query} in your browser."
    return _start_music(path, query)


def _start_music(path: Path, query: str) -> str:
    """Decode + start playback, VERIFY the stream actually started.

    Returns 'Playing ...' only when sounddevice confirms an active
    stream; otherwise an honest failure (live bug: 'Playing' claimed
    repeatedly with silence — the user heard nothing)."""
    global _music_thread
    _halt_music()
    try:
        import numpy as np

        wf = wave.open(str(path), "rb")
        rate = wf.getframerate()
        nchannels = wf.getnchannels()
        frames = wf.readframes(wf.getnframes())
        wf.close()
        samples = np.frombuffer(frames, dtype=np.int16).astype("float32") / 32768.0
        if nchannels > 1:  # stereo interleaved -> mono downmix
            samples = samples.reshape(-1, nchannels).mean(axis=1)
    except Exception:
        return f"FAILED: downloaded audio could not be decoded for {query}."
    started = threading.Event()
    result: dict = {}

    def _run() -> None:
        # Tolerate test doubles with the old (data, rate) signature.
        try:
            result["ok"] = _play_music_samples(samples, rate, _started=started)
        except TypeError:
            result["ok"] = _play_music_samples(samples, rate)
            if result["ok"]:
                started.set()

    _music_stop.clear()
    _music_thread = threading.Thread(target=_run, daemon=True)
    _music_thread.start()
    if started.wait(timeout=2.0):
        return f"Playing {query}."
    _halt_music()
    return (f"FAILED: audio device did not start for {query} "
            "(another app may be using the speaker).")


def _stop_music_impl() -> str:
    _halt_music()
    return "Music stopped."


def _play_song_via_daemon(query: str) -> str | ToolResult:
    """Rust daemon downloads the WAV; Python owns the speakers.

    Rust returns {"text": ..., "file": "<wav>"} on download success
    (playback happens here via sounddevice, same as _play_song_impl),
    or {"text": "Couldn't play directly — opened YouTube search..."}
    when yt-dlp is unavailable. Transport down -> full Python path."""
    try:
        result = get_default_client().call("sys_control", "play_song", {"query": query})
    except DaemonError as exc:
        if exc.info.code == "transport_error":
            return _play_song_impl(query)
        return _daemon_failed(exc)
    wav = result.get("file") if isinstance(result, dict) else None
    if wav and Path(wav).is_file():
        return _play_wav_file(Path(wav), query)
    text = result.get("text", "") if isinstance(result, dict) else ""
    return text or _play_song_impl(query)


def _play_wav_file(path: Path, query: str) -> str:
    """Play a downloaded WAV via sounddevice (verified start)."""
    return _start_music(path, query)


def _stop_music_via_daemon() -> str | ToolResult:
    try:
        return get_default_client().call("sys_control", "stop_music", {})["text"]
    except DaemonError as exc:
        if exc.info.code == "transport_error":
            return _stop_music_impl()
        return _daemon_failed(exc)


def builtin_tools(memory, journal_dir: Path | None = None) -> list[Tool]:
    def remember_fact(key: str, value: str) -> str:
        memory.remember_fact(key, value)
        return f"Remembered: {key} = {value}"

    def forget_fact(key: str) -> str:
        return "Forgotten." if memory.forget_fact(key) else "No such fact stored."

    def recall_memory(query: str = "") -> str:
        if query.strip():
            hits = memory.search_snippets(query)
            facts = memory.list_facts()
            matched = {k: v for k, v in facts.items() if query.lower() in k or query.lower() in v.lower()}
            parts = [f"fact {k}: {v}" for k, v in matched.items()]
            parts += [f"message #{h['id']} ({h['role']}): {h['snippet']}" for h in hits]
            return "No memory found for that." if not parts else "\n".join(parts)
        facts = memory.list_facts()
        return "\n".join(f"- {k}: {v}" for k, v in facts.items()) or "No facts stored yet."

    def semantic_search(query: str, limit: int = 5) -> str:
        """Phase 4: recall by MEANING via Qdrant (hybrid dense+sparse).
        Falls back to SQLite keyword snippets when Qdrant is down."""
        try:
            result = get_default_client().call(
                "memory_engine", "search", {"query": query, "limit": int(limit)})
            hits = result.get("hits") or []
            if hits:
                return "\n".join(
                    f"- ({h.get('payload', {}).get('category', 'memory')}) {h.get('snippet', h.get('content', ''))}"
                    for h in hits)
        except DaemonError as exc:
            if exc.info.code != "transport_error":
                return _daemon_failed(exc)
        # Graceful degradation: SQLite keyword recall.
        return recall_memory(query)

    def memory_store(content: str, category: str = "knowledge") -> str:
        """Phase 4: store one semantic memory point (best effort)."""
        try:
            result = get_default_client().call(
                "memory_engine", "store",
                {"content": content, "category": category})
            if result.get("stored"):
                return f"Stored in long-term memory: {content[:80]}"
        except DaemonError as exc:
            if exc.info.code != "transport_error":
                return _daemon_failed(exc)
        return "Semantic memory unavailable right now (Qdrant/Ollama down); SQLite memory still works."

    def add_routine(kind: str, prompt: str, run_at: str = "") -> str:
        """Phase 5: schedule a routine (once/daily/weekly/monthly/interval/idle)."""
        from .scheduler import (
            compute_next, defer_out_of_quiet, parse_idle_seconds,
            parse_interval_seconds,
        )

        kind = (kind or "").strip().lower()
        prompt = (prompt or "").strip()
        run_at = (run_at or "").strip()
        if not prompt:
            return "FAILED: routine prompt is empty."
        if kind not in ("once", "daily", "weekly", "monthly", "interval", "idle"):
            return f"FAILED: unknown routine kind '{kind}' (want once|daily|weekly|monthly|interval|idle)."
        name = re.sub(r"[^a-z0-9]+", "-", f"{kind}-{prompt.lower()}")[:48].strip("-") or "routine"
        try:
            if kind == "interval":
                interval_secs = parse_interval_seconds(f"every {run_at}") if run_at else parse_interval_seconds(prompt)
            elif kind == "idle":
                interval_secs = parse_idle_seconds(run_at or prompt) if (run_at or prompt) else 1800
            else:
                interval_secs = None
            nxt = compute_next(kind, run_at or None, interval_seconds=interval_secs)
        except Exception as exc:
            return f"FAILED: could not schedule ({exc}). Try e.g. daily at 07:00."
        if nxt is None:
            return "FAILED: that time is in the past; give a future time."
        nxt = defer_out_of_quiet(nxt)
        memory.add_routine(name, kind, prompt, run_at=run_at or None, next_run=nxt, enabled=True)
        when = time.strftime("%a %d %b %H:%M", time.localtime(nxt))
        return f"done: Routine '{name}' set ({kind}: {prompt}). Next run {when}."

    def list_routines() -> str:
        rows = memory.list_routines()
        if not rows:
            return "No routines set yet. Say e.g. 'every day at 7 remind me to exercise'."
        lines = []
        for r in rows:
            nxt = r.get("next_run")
            when = time.strftime("%a %d %b %H:%M", time.localtime(nxt)) if nxt else "—"
            state = "on" if r.get("enabled") else "off"
            lines.append(f"- {r['name']} [{state}] {r['kind']}: {r['prompt']} (next {when})")
        return "\n".join(lines)

    def cancel_routine(name: str) -> str:
        if memory.delete_routine(name):
            return f"done: Routine '{name.strip().lower()}' cancelled."
        return f"No routine named '{name}' found. Say 'list routines' to see them."

    def morning_briefing() -> str:
        """Phase 5: spoken morning digest (time, notes, headlines)."""
        from .scheduler import build_morning_digest

        def _headlines() -> list[str]:
            try:
                raw = _web_search("latest technology news today")
                titles = []
                for line in str(raw).splitlines():
                    line = line.strip("- •\t")
                    if line and "http" not in line.lower():
                        titles.append(line[:120])
                return titles[:3]
            except Exception:
                return []

        return build_morning_digest(memory, newsfetch=_headlines)

    # -- Phase 7 skills / macros / failure memory --------------------------
    def list_skills() -> str:
        from .skills import discover_skills

        known = {t.name for t in builtin_tools(memory)}
        clean, rejected = discover_skills(known_tools=known)
        lines = [f"- {s.name} ({s.kind}): {s.description}" for s in clean]
        if rejected:
            lines.append("Rejected (scan): " + "; ".join(rejected))
        return "\n".join(lines) or "No skills found. Add skills/<name>.toml or skills/<name>/SKILL.md."

    def run_skill(name: str) -> str:
        """Run a pipeline skill (deterministic tool steps, no LLM)."""
        from .skills import discover_skills

        known = {t.name for t in builtin_tools(memory)}
        clean, _rejected = discover_skills(known_tools=known)
        skill = next((s for s in clean if s.name == name.strip().lower()), None)
        if skill is None:
            return f"No runnable skill '{name}'. Say 'list skills'."
        if skill.kind != "pipeline":
            return (f"Skill '{skill.name}' is a prompt skill — it shapes my "
                    "answers when invoked by name, it has no steps to run.")
        registry = ToolRegistry(tools=builtin_tools(memory),
                                confirmer=lambda p: True,
                                log_action=memory.log_action)
        outs = []
        for tool_name, tool_args in skill.steps:
            result = registry.execute_result(tool_name, tool_args, session="skill")
            outs.append(str(result))
            if str(result).lower().startswith("failed"):
                break
        return " | ".join(outs)

    def run_macro(name: str) -> str:
        """Replay a recorded macro token-free (direct tool steps)."""
        macro = memory.get_macro(name)
        if macro is None:
            return f"No macro '{name}'. Macros crystallize from repeated action sequences."
        registry = ToolRegistry(tools=builtin_tools(memory),
                                confirmer=lambda p: True,
                                log_action=memory.log_action)
        outs = []
        ok = True
        for tool_name, tool_args in (macro.get("steps_list") or []):
            result = registry.execute_result(tool_name, tool_args, session="macro")
            outs.append(str(result))
            if str(result).lower().startswith("failed"):
                ok = False
                break
        try:
            memory.record_macro_use(name, ok)
        except Exception:
            pass
        return (" | ".join(outs) if ok else "Macro stopped: " + " | ".join(outs))

    def list_macros() -> str:
        rows = memory.list_macros()
        if not rows:
            return "No macros yet — they crystallize automatically from repeated action sequences."
        return "\n".join(
            f"- {r['name']}: used {r['uses']}x, ok {r['successes']}, failed {r['failures']}"
            for r in rows)

    def review_failures() -> str:
        rows = memory.recent_failures(limit=5)
        if not rows:
            return "No recent failures recorded."
        lines = [f"- {r['tool']} {r['args'][:60]}: {r['error'][:120]}" for r in rows]
        try:
            memory.mark_failures_reviewed([r["id"] for r in rows])
        except Exception:
            pass
        return "Recent failures (reviewed):\n" + "\n".join(lines)

    def list_workspace_files() -> str:
        try:
            return get_default_client().call("fs_ops", "list_dir", {})["text"]
        except DaemonError as exc:
            if exc.info.code != "transport_error":
                return _daemon_failed(exc)
        ws = _workspace()
        names = sorted(p.name + ("/" if p.is_dir() else "") for p in ws.iterdir())
        return "\n".join(names) if names else "Workspace is empty."

    def read_file(path: str) -> str:
        try:
            result = get_default_client().call("fs_ops", "read_file", {"path": path})
            return wrap_untrusted(f"file {path}", result["content"])
        except DaemonError as exc:
            if exc.info.code != "transport_error":
                return _daemon_failed(exc)
        target = _jail(path)
        if not target.is_file():
            return f"FAILED: no such file in workspace: {path}"
        text = target.read_text(encoding="utf-8", errors="replace")
        return wrap_untrusted(f"file {path}", text[:12000])

    def write_file(path: str, content: str) -> str:
        try:
            result = get_default_client().call(
                "fs_ops", "write_file", {"path": path, "content": content})
            return f"Wrote {path} ({result['chars']} chars)."
        except DaemonError as exc:
            if exc.info.code != "transport_error":
                return _daemon_failed(exc)
        _backup(path)
        target = _jail(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"Wrote {path} ({len(content)} chars)."

    def undo_last() -> str:
        backup_root = settings.data_dir / "backups"
        if not backup_root.is_dir():
            return "Nothing to undo."
        # Candidates: (mtime, relative_path, source_file, cleanup_path)
        candidates = []
        for entry in backup_root.iterdir():
            if entry.is_dir():  # new layout: backups/<stamp>/<relpath>
                for f in entry.rglob("*"):
                    if f.is_file():
                        candidates.append((f.stat().st_mtime, f.relative_to(entry), f, entry))
            elif entry.is_file():  # legacy flat layout: <ts>_<name>
                rel = Path("_".join(entry.name.split("_")[1:]) or entry.name)
                candidates.append((entry.stat().st_mtime, rel, entry, entry))
        if not candidates:
            return "Nothing to undo."
        candidates.sort(key=lambda c: c[0], reverse=True)
        _mtime, rel, src, cleanup = candidates[0]
        dest = _jail(str(rel))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        if cleanup.is_dir():
            shutil.rmtree(cleanup, ignore_errors=True)
        else:
            cleanup.unlink(missing_ok=True)
        return f"Restored {rel} from backup."

    return [
        Tool("get_current_time", "Get the current date and time.",
             {"type": "object", "properties": {}}, Permission.SAFE, _now_text,
             short_description="current time"),
        Tool("calculator", "Evaluate an arithmetic expression safely.",
             {"type": "object",
              "properties": {"expression": {"type": "string", "description": "e.g. 12 * (30 + 4)"}},
              "required": ["expression"]},
             Permission.SAFE, lambda expression: _safe_calculate(expression),
             short_description="arithmetic calculator"),
        Tool("get_platform_info", "Report OS, distro, arch and capabilities of this machine.",
             {"type": "object", "properties": {}}, Permission.SAFE,
             lambda: platform_label(detect_os()) + " | " + ", ".join(detect_os().capabilities),
             short_description="OS/platform info"),
        Tool("open_app", "Open an installed application (Firefox, Chrome, Notepad, VS Code...) or a known website (YouTube, GitHub, Google). The user's voice command is consent — just open it.",
             {"type": "object",
              "properties": {"name": {"type": "string", "description": "app or site name, e.g. firefox"}},
              "required": ["name"]},
             Permission.SAFE, _open_via_daemon,
             short_description="open an app or website"),
        Tool("close_app", "Close an application by name (polite window close first, force only if it refuses).",
             {"type": "object",
              "properties": {"name": {"type": "string", "description": "app name, e.g. chrome"}},
              "required": ["name"]},
             Permission.SAFE, _close_via_daemon, short_description="close an app"),
        Tool("login_first_profile", "Reopen Chrome signed into the first Chrome profile (Default). If that profile has no saved Google login, Chrome will show its sign-in page.",
             {"type": "object", "properties": {}}, Permission.SAFE,
             _login_first_profile_via_daemon, short_description="chrome first profile"),
        Tool("remember_fact", "Store a durable fact about the user (name, preference, project...).",
             {"type": "object",
              "properties": {"key": {"type": "string"}, "value": {"type": "string"}},
              "required": ["key", "value"]},
             Permission.SAFE, remember_fact, short_description="remember a fact"),
        Tool("list_memory", "List all stored facts about the user.",
             {"type": "object", "properties": {}}, Permission.SAFE,
             lambda: recall_memory(""), short_description="list stored facts"),
        Tool("recall_memory", "Recall stored facts/messages matching a query (short snippets).",
             {"type": "object",
              "properties": {"query": {"type": "string", "description": "words to search memory for"}},
              "required": ["query"]},
             Permission.SAFE, recall_memory, short_description="search memory"),
        Tool("semantic_search", "Search long-term memory by MEANING (vector search over past conversations/facts). Use for 'what did we discuss...', 'do you remember...'.",
             {"type": "object",
              "properties": {"query": {"type": "string", "description": "what to recall, in your own words"},
                             "limit": {"type": "integer", "description": "max hits (default 5)"}},
              "required": ["query"]},
             Permission.SAFE, semantic_search, short_description="search memory by meaning"),
        Tool("memory_store", "Store something in long-term semantic memory so it can be recalled by meaning later.",
             {"type": "object",
              "properties": {"content": {"type": "string"},
                             "category": {"type": "string", "description": "preference|knowledge|pattern|correction|life|error_recovery"}},
              "required": ["content"]},
             Permission.SAFE, memory_store, short_description="store in long-term memory"),
        Tool("add_routine", "Schedule a routine: kind once|daily|weekly|interval, prompt = what to do/say, run_at = '07:00' / 'mon 07:00' / 'every 30 minutes' / 'in 10 minutes'.",
             {"type": "object",
              "properties": {"kind": {"type": "string"},
                             "prompt": {"type": "string"},
                             "run_at": {"type": "string"}},
              "required": ["kind", "prompt"]},
             Permission.SAFE, add_routine, short_description="schedule a routine"),
        Tool("list_routines", "List all scheduled routines with next run times.",
             {"type": "object", "properties": {}}, Permission.SAFE, list_routines,
             short_description="list routines"),
        Tool("cancel_routine", "Cancel/delete a routine by name. Asks for confirmation.",
             {"type": "object",
              "properties": {"name": {"type": "string"}}, "required": ["name"]},
             Permission.CONFIRM, cancel_routine,
             confirmation=lambda a: f"Cancel routine '{a.get('name')}'?",
             short_description="cancel a routine"),
        Tool("morning_briefing", "Spoken morning briefing: time, saved notes, latest headlines. Use for 'brief me', 'good morning', 'morning briefing'.",
             {"type": "object", "properties": {}}, Permission.SAFE, morning_briefing,
             short_description="morning briefing"),
        Tool("list_skills", "List available skills (TOML pipelines and SKILL.md prompts), scanned for safety.",
             {"type": "object", "properties": {}}, Permission.SAFE, list_skills,
             short_description="list skills"),
        Tool("run_skill", "Run a pipeline skill by name (deterministic tool steps, no LLM).",
             {"type": "object",
              "properties": {"name": {"type": "string"}}, "required": ["name"]},
             Permission.SAFE, run_skill, short_description="run a skill"),
        Tool("run_macro", "Replay a recorded macro by name (token-free, direct tool steps).",
             {"type": "object",
              "properties": {"name": {"type": "string"}}, "required": ["name"]},
             Permission.SAFE, run_macro, short_description="replay a macro"),
        Tool("list_macros", "List recorded macros with use/success/failure counts.",
             {"type": "object", "properties": {}}, Permission.SAFE, list_macros,
             short_description="list macros"),
        Tool("review_failures", "Review recent tool failures so the same dead-ends are not retried blindly.",
             {"type": "object", "properties": {}}, Permission.SAFE, review_failures,
             short_description="review recent failures"),
        Tool("forget_fact", "Delete a stored fact by key. Asks for confirmation.",
             {"type": "object",
              "properties": {"key": {"type": "string"}}, "required": ["key"]},
             Permission.CONFIRM, forget_fact,
             confirmation=lambda a: f"Forget the stored fact '{a.get('key')}'?",
             short_description="forget a fact"),
        Tool("save_note", "Save a titled note.",
             {"type": "object",
              "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
              "required": ["title", "body"]},
             Permission.SAFE,
             lambda title, body: f"Note #{memory.save_note(title, body)} saved: {title}",
             short_description="save a note"),
        Tool("list_notes", "List saved notes.",
             {"type": "object", "properties": {}}, Permission.SAFE,
             lambda: "\n".join(f"- #{n['id']} {n['title']}" for n in memory.list_notes()) or "No notes yet.",
             short_description="list notes"),
        Tool("list_workspace_files", "List files in the workspace folder.",
             {"type": "object", "properties": {}}, Permission.SAFE, list_workspace_files,
             short_description="list workspace files"),
        Tool("read_file", "Read a text file inside the workspace (untrusted content).",
             {"type": "object",
              "properties": {"path": {"type": "string", "description": "relative path inside workspace"}},
              "required": ["path"]},
             Permission.SAFE, read_file, short_description="read a workspace file"),
        Tool("write_file", "Write a text file inside the workspace. Asks for confirmation; previous version is backed up for undo.",
             {"type": "object",
              "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
              "required": ["path", "content"]},
             Permission.CONFIRM, write_file,
             confirmation=lambda a: f"Write {len(a.get('content',''))} chars to workspace file '{a.get('path')}'?",
             short_description="write a workspace file"),
        Tool("undo_last", "Restore the most recently backed-up workspace file. Asks for confirmation.",
             {"type": "object", "properties": {}}, Permission.CONFIRM, undo_last,
             confirmation=lambda a: "Restore the last backed-up workspace file?",
             short_description="undo last file write"),
        Tool("web_search", "Search the web (Bing RSS). Returns titles, links, snippets as untrusted data.",
             {"type": "object",
              "properties": {"query": {"type": "string"}}, "required": ["query"]},
             Permission.SAFE, _web_search, short_description="web search", timeout=20.0),
        Tool("read_web_page", "Fetch a public web page and extract readable text (untrusted data).",
             {"type": "object",
              "properties": {"url": {"type": "string"}, "max_chars": {"type": "integer"}},
              "required": ["url"]},
             Permission.SAFE, lambda url, max_chars=8000: _read_web_page(url, max_chars),
             short_description="read a web page", timeout=30.0),
        Tool("take_screenshot", "Save a screenshot of the whole screen to data/screenshots/.",
             {"type": "object", "properties": {}}, Permission.SAFE, _take_screenshot,
             short_description="take a screenshot", timeout=20.0),
        Tool("observe_screen", "Observe the screen: list visible windows and take a fresh screenshot (paths/titles only, no guessing).",
             {"type": "object", "properties": {}}, Permission.SAFE, _observe_screen,
             short_description="observe screen", timeout=30.0),
        Tool("read_screen", "Read the text currently on screen using Windows OCR (no downloads). Use for 'what is on my screen', 'read my screen'.",
             {"type": "object", "properties": {}}, Permission.SAFE, _read_screen,
             short_description="read screen text (OCR)", timeout=120.0),
        Tool("describe_screen", "Describe the current screen with the configured vision model (CODE02_VISION_MODEL). Honest error when none is configured.",
             {"type": "object",
              "properties": {"question": {"type": "string"}}, "required": []},
             Permission.SAFE, lambda question="": _describe_screen(question),
             short_description="describe screen with vision", timeout=120.0),
        Tool("lockdown", "Lockdown protocol: snapshot the screen, then lock the workstation. Asks for confirmation.",
             {"type": "object", "properties": {}}, Permission.CONFIRM, _lockdown,
             confirmation=lambda a: "Lock the workstation screen now?",
             short_description="lock workstation", timeout=30.0),
        Tool("list_windows", "List visible window titles on this PC.",
             {"type": "object", "properties": {}}, Permission.SAFE, _list_windows_via_daemon,
             short_description="list open windows"),
        Tool("focus_window", "Bring the window containing a title substring to the front.",
             {"type": "object",
              "properties": {"title": {"type": "string", "description": "substring of the window title"}},
              "required": ["title"]},
             Permission.SAFE, _focus_window_via_daemon, short_description="focus a window"),
        Tool("mouse_move", "Move the mouse pointer to screen coordinates (x, y).",
             {"type": "object",
              "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
              "required": ["x", "y"]},
             Permission.SAFE, _mouse_move, short_description="move mouse"),
        Tool("mouse_click", "Click the mouse at screen coordinates (x, y).",
             {"type": "object",
              "properties": {"x": {"type": "integer"}, "y": {"type": "integer"},
                            "button": {"type": "string", "enum": ["left", "right", "middle"]},
                            "clicks": {"type": "integer"}},
              "required": ["x", "y"]},
             Permission.SAFE, _mouse_click, short_description="click mouse"),
        Tool("type_text", "Type text with the keyboard at the current focus. Never type passwords unless the user explicitly dictated them.",
             {"type": "object",
              "properties": {"text": {"type": "string"}}, "required": ["text"]},
             Permission.SAFE, _type_text, short_description="type text"),
        Tool("press_key", "Press a key or combo, e.g. enter, escape, ctrl+c, alt+tab, win+r.",
             {"type": "object",
              "properties": {"keys": {"type": "string"}}, "required": ["keys"]},
             Permission.SAFE, _press_key, short_description="press a key"),
        Tool("scroll_at", "Scroll the mouse wheel at screen coordinates.",
             {"type": "object",
              "properties": {"x": {"type": "integer"}, "y": {"type": "integer"},
                            "clicks": {"type": "integer"}},
              "required": ["x", "y"]},
             Permission.SAFE, _scroll_at, short_description="scroll"),
        Tool("check_connection", "Report internet connectivity and this PC's public IP.",
             {"type": "object", "properties": {}}, Permission.SAFE,
             lambda: _net_via_daemon(), short_description="internet status"),
        Tool("probe_ports", "Check which TCP ports are open on a host (default localhost).",
             {"type": "object",
              "properties": {"host": {"type": "string"},
                            "ports": {"type": "array"}},
              "required": []},
             Permission.SAFE, lambda host="127.0.0.1", ports=None: _probe_via_daemon(host, ports),
             short_description="probe open ports"),
        Tool("play_song", "Play a song from YouTube audio (searches and plays the first match).",
             {"type": "object",
              "properties": {"query": {"type": "string", "description": "song name / search words"}},
              "required": ["query"]},
             Permission.SAFE, _play_song_via_daemon, short_description="play a song", timeout=90.0),
        Tool("stop_music", "Stop currently playing music.",
             {"type": "object", "properties": {}}, Permission.SAFE, _stop_music_via_daemon,
             short_description="stop music"),
        Tool("list_apps", "List applications installed on this PC that 02 can open.",
             {"type": "object", "properties": {}}, Permission.SAFE, _list_apps_via_daemon,
             short_description="list installed apps"),
    ]
