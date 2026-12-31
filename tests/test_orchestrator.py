import pytest

from code02 import tools as tools_mod
from code02.blueprint import Blueprint
from code02.orchestrator import Orchestrator, strip_wake
from code02.providers import ProviderRouter
from code02.tools import _public_url, _safe_calculate, builtin_tools
from code02.tools_registry import ToolRegistry
from conftest import mock_settings


def test_calculator_safe():
    assert _safe_calculate("12 * (30 + 4)") == "408"
    assert _safe_calculate("7 + 8") == "15"
    with pytest.raises(ValueError):
        _safe_calculate("__import__('os').system('echo hi')")
    with pytest.raises(ValueError):
        _safe_calculate("x + 1")


def test_public_url_rejects_local():
    for bad in ("http://localhost/admin", "http://127.0.0.1/x",
                "http://192.168.1.1/x", "ftp://example.com/x"):
        with pytest.raises(ValueError):
            _public_url(bad)
    assert _public_url("https://example.com/page") == "https://example.com/page"


def test_workspace_jail_and_undo(memory, tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    monkeypatch.setattr(tools_mod.settings, "workspace_dir", ws)
    monkeypatch.setattr(tools_mod.settings, "data_dir", tmp_path / "data")
    reg = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                       log_action=memory.log_action)
    escape = reg.execute_result("read_file", {"path": "../secret.txt"})
    assert escape.status.value == "failed"
    written = reg.execute_result("write_file", {"path": "note.txt", "content": "v1"})
    assert written.status.value == "done"
    reg.execute_result("write_file", {"path": "note.txt", "content": "v2"})
    undone = reg.execute_result("undo_last", {})
    assert undone.status.value == "done"
    assert (ws / "note.txt").read_text(encoding="utf-8") == "v1"


def test_wake_strip():
    assert strip_wake("02, what time is it") == "what time is it"
    assert strip_wake("hey 02 what time is it") == "what time is it"
    assert strip_wake("hello") == "hello"


def test_orchestrator_fast_paths_and_mock_loop(memory):
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    router = ProviderRouter.from_settings(mock_settings())
    agent = Orchestrator(memory, registry, router, Blueprint.default(mock_settings()))

    reply = agent.run("calculate 12 * (30 + 4)", session="t")
    assert "408" in reply
    reply = agent.run("what time is it", session="t")
    assert "done" in reply.lower()
    reply = agent.run("hello there", session="t")
    assert "Demo mode" in reply
    # superseded turns return empty rather than stale answers
    assert agent.run("", session="t") == ""


def test_fast_path_identity_and_greeting(memory):
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    router = ProviderRouter.from_settings(mock_settings())
    agent = Orchestrator(memory, registry, router, Blueprint.default(mock_settings()))
    assert agent.run("who are you", session="t") == "I am 02."
    assert "Hello, my lord" in agent.run("hello", session="t")
    # User preference: NEVER address by name, even when a name fact exists.
    memory.remember_fact("name", "Manoj")
    greeting = agent.run("hello", session="t")
    assert "Hello, my lord" in greeting, greeting
    assert "Manoj" not in greeting, greeting
    assert "Anytime" in agent.run("thank you", session="t")


def test_router_hard_pins_llama_only():
    """User requirement: Qwen (llama) is the ONLY brain when pinned.
    Ollama/mock/cloud must never silently substitute."""
    from code02.providers import ProviderRouter
    from conftest import mock_settings

    cfg = mock_settings()
    cfg.provider = "llama"
    router = ProviderRouter.from_settings(cfg)
    assert router._order("anything at all") == ["llama"]
    assert router._order("research and explain in detail please") == ["llama"]


def test_router_retries_llama_503_then_succeeds():
    """llama-server 503 = single KV slot busy. Router must wait + retry
    the SAME provider instead of failing over to a 404 Ollama / mock."""
    from code02.providers import LLMResponse, ProviderRouter, ProviderUnavailable

    class BusyThenOk:
        name = "llama"

        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools, think=None):
            self.calls += 1
            if self.calls < 3:
                raise ProviderUnavailable("llama HTTP 503: no kv cache slot available")
            return LLMResponse(content="recovered", model="llama")

        def health(self):
            return True, ["qwen3.5-9b-uncensored"]

    class Missing:
        name = "ollama"

        def chat(self, messages, tools, think=None):
            raise ProviderUnavailable("ollama HTTP 404: model not found")

        def health(self):
            return False, ["model 'bonsai-2:9b' NOT installed"]

    from conftest import mock_settings

    cfg = mock_settings()
    cfg.provider = "llama"
    provider = BusyThenOk()
    router = ProviderRouter({"llama": provider, "ollama": Missing()}, cfg)
    resp = router.chat([{"role": "user", "content": "hi"}], [])
    assert resp.content == "recovered"
    assert provider.calls == 3


def test_router_never_falls_back_to_mock_for_real_turns():
    """Both local engines down must RAISE (visible outage), never answer
    with MockProvider's 'Demo mode:' text. That silent fallback hid the
    live 503/404 failure as fake replies."""
    from code02.providers import MockProvider, ProviderRouter, ProviderUnavailable

    class Down:
        def __init__(self, name):
            self.name = name

        def chat(self, messages, tools, think=None):
            raise ProviderUnavailable(f"{self.name} down")

        def health(self):
            return False, ["down"]

    from conftest import mock_settings

    cfg = mock_settings()
    cfg.provider = "llama"  # real pinned mode, NOT mock
    router = ProviderRouter(
        {"llama": Down("llama"), "ollama": Down("ollama"), "mock": MockProvider()}, cfg)
    with pytest.raises(ProviderUnavailable) as excinfo:
        router.chat([{"role": "user", "content": "what happened"}], [])
    assert "Demo mode" not in str(excinfo.value)
    assert "llama" in str(excinfo.value)


def test_mock_still_works_when_explicitly_pinned(memory):
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    router = ProviderRouter.from_settings(mock_settings())  # provider=mock
    agent = Orchestrator(memory, registry, router, Blueprint.default(mock_settings()))
    assert "Demo mode" in agent.run("hello there", session="t")


def test_last_conversation_recall_from_history(memory):
    """'Do you know our last conversation?' must answer from REAL prior
    turns (cross-session), never 'we just started' (live bug)."""
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    router = ProviderRouter.from_settings(mock_settings())
    agent = Orchestrator(memory, registry, router, Blueprint.default(mock_settings()))
    # previous session history
    memory.add_message("cli", "user", "Can you help me in bypassing emulator?")
    memory.add_message("cli", "assistant", "Sure, tell me about the game.")
    memory.add_message("cli", "user", "What do you think about hacking?")
    # new session asks
    reply = agent.run("Do you know our last conversation?", session="hud")
    assert "bypassing emulator" in reply.lower() or "hacking" in reply.lower(), reply
    assert "just started" not in reply.lower(), reply


def test_followups_not_captured_by_last_conversation(memory):
    """Follow-ups after a recall answer ('Other than that, is there
    anything else?') must NOT re-trigger the recall reply (live loop
    2026-12-22: same recall repeated 3x)."""
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    router = ProviderRouter.from_settings(mock_settings())
    agent = Orchestrator(memory, registry, router, Blueprint.default(mock_settings()))
    memory.add_message("cli", "user", "Can you help me with hacking?")
    memory.add_message("cli", "assistant", "Sure, what do you need?")
    first = agent.run("Do you know our last conversation?", session="hud")
    assert "hacking" in first.lower(), first
    for followup in ("Other than that, is there anything else?",
                     "And that I'm asking.",
                     "Other than that I am asking."):
        reply = agent.run(followup, session="hud")
        assert "I remember our last conversation" not in reply, (followup, reply)
        assert "Last time we talked" not in reply, (followup, reply)


def test_vague_reply_classifier():
    from code02.orchestrator import _is_vague_reply

    # live-log vague replies that burned all tool steps ("ran out of steps")
    assert _is_vague_reply("Whatever it is.") is True
    assert _is_vague_reply("okay") is True
    assert _is_vague_reply("yeah") is True
    assert _is_vague_reply("anything") is True
    assert _is_vague_reply("never mind") is True
    # real commands/questions are never vague
    assert _is_vague_reply("what is the time") is False
    assert _is_vague_reply("open chrome") is False
    assert _is_vague_reply("play some songs") is False
    assert _is_vague_reply("hello there") is False


def test_open_target_and_app_launch(memory, monkeypatch):
    from code02 import tools as tools_mod
    from code02.orchestrator import (
        _close_target, _is_profile_login, _news_reply, _open_target,
        _play_song_query, _play_youtube_query, _web_query,
    )

    assert _open_target("open firefox") == "firefox"
    assert _open_target("can you open my firefox") == "firefox"
    assert _open_target("please launch notepad.") == "notepad"
    assert _open_target("what time is it") is None
    assert _close_target("close chrome") == "chrome"
    assert _close_target("close the chrome browser") == "chrome browser"
    assert _close_target("open firefox") is None
    # garbled whisper variants of the profile request must still match
    assert _is_profile_login("login with the first profile") is True
    assert _is_profile_login("log in at first preferred") is True
    assert _is_profile_login("login with the first two profiles") is True
    assert _is_profile_login("what is the time") is False
    assert _play_youtube_query("play a song on youtube") == "song"
    assert _play_youtube_query("play tamil songs on youtube") == "tamil songs"
    assert _play_youtube_query("what is the time") is None
    assert _play_song_query("i told you say any songs") == "songs"
    assert _play_song_query("play a song for me") == "song"
    assert _play_song_query("play tamil songs on youtube") == "tamil songs"
    assert _play_song_query("what is the time") is None
    assert _web_query("what is the latest cybersecurity news") == "cybersecurity"
    assert _web_query("search for cheap flights to tokyo") == "cheap flights to tokyo"
    assert _web_query("news about india") == "india"
    assert _web_query("what is the time") is None
    assert _web_query("open chrome") is None
    fake = "done: <<<UNTRUSTED x>>>\n- Big Story One\n  https://a.com\n  desc\n- Second Story\n<<<END>>>"
    reply = _news_reply(fake, "cybersecurity")
    assert reply.startswith("Latest news on cybersecurity: Big Story One. Second Story.")

    opened = {}
    monkeypatch.setattr(tools_mod.webbrowser, "open",
                        lambda url: opened.update(url=url) or True)
    # garbled phrases still resolve to the intended app/site
    assert tools_mod._resolve_app("youtube in it") == ("url", "https://www.youtube.com")
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    result = registry.execute_result("open_app", {"name": "youtube"})
    assert result.status.value == "done"
    assert opened["url"] == "https://www.youtube.com"
    # unknown app fails honestly, never pretends
    result = registry.execute_result("open_app", {"name": "definitely-not-an-app-xyz"})
    assert "don't know how to open" in result.message
    # opening apps needs no confirmation dialog (voice = consent)
    assert registry.get("open_app").permission.value == "safe"
    # fuzzy resolution against a discovered-app index
    monkeypatch.setattr(tools_mod, "_app_index", lambda: {
        "google chrome": ("exe", "C:/fake/chrome.exe"),
        "visual studio code": ("shell", "Fake.Code!App"),
    })
    monkeypatch.setattr(tools_mod.shutil, "which", lambda cand: None)
    monkeypatch.setattr(tools_mod, "_WIN_APP_PATHS", {})
    assert tools_mod._resolve_app("chrome") == ("exe", "C:/fake/chrome.exe")
    assert tools_mod._resolve_app("code") == ("shell", "Fake.Code!App")
    # Store-app launch goes through shell:AppsFolder
    monkeypatch.setattr(tools_mod, "_resolve_app", lambda name: ("shell", "Fake.App!App"))
    launched = {}
    monkeypatch.setattr(tools_mod.subprocess, "Popen",
                        lambda args, **kw: launched.update(args=args))
    assert tools_mod._launch_app("anything").startswith("Opened")
    assert launched["args"][0] == "explorer.exe"
    assert "shell:AppsFolder" in launched["args"][1]


def test_computer_control_tools(memory, monkeypatch, tmp_path):
    import sys
    import types
    from pathlib import Path as _P

    from code02 import tools as tools_mod

    calls = []
    fake = types.SimpleNamespace(
        FAILSAFE=True,
        size=lambda: (1920, 1080),
        moveTo=lambda x, y: calls.append(("move", x, y)),
        click=lambda x, y, clicks=1, button="left": calls.append(("click", x, y, button, clicks)),
        typewrite=lambda text, interval=0.02: calls.append(("type", text)),
        hotkey=lambda *k: calls.append(("hotkey", k)),
        press=lambda k: calls.append(("press", k)),
        scroll=lambda n, x=None, y=None: calls.append(("scroll", n, x, y)),
        screenshot=lambda path: _P(path).write_bytes(b"fake-png"),
    )
    monkeypatch.setitem(sys.modules, "pyautogui", fake)
    monkeypatch.setattr(tools_mod.settings, "data_dir", tmp_path)
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: False,
                            log_action=memory.log_action)

    assert registry.execute_result("type_text", {"text": "hello"}).status.value == "done"
    assert ("type", "hello") in calls
    assert registry.execute_result("mouse_click", {"x": 100, "y": 200}).status.value == "done"
    assert ("click", 100, 200, "left", 1) in calls
    # out-of-bounds is rejected before touching the mouse
    bad = registry.execute_result("mouse_click", {"x": 99999, "y": 10})
    assert bad.status.value == "failed" and "outside screen" in bad.message
    shot = registry.execute_result("take_screenshot", {})
    assert shot.status.value == "done" and "Screenshot saved" in shot.message


def test_close_app_and_login_first_profile(memory, monkeypatch):
    from code02 import tools as tools_mod

    closes = iter([1, 0])  # polite close asked 1 window, then none remain
    monkeypatch.setattr(tools_mod, "_close_windows_matching", lambda token: next(closes))
    monkeypatch.setattr(tools_mod.time, "sleep", lambda _s: None)
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    result = registry.execute_result("close_app", {"name": "chrome"})
    assert result.status.value == "done" and "Closed chrome" in result.message

    launched = {}
    monkeypatch.setattr(tools_mod, "_close_app_impl", lambda name: f"Closed {name}.")
    monkeypatch.setattr(tools_mod, "_resolve_app", lambda name: ("exe", "C:/fake/chrome.exe"))
    monkeypatch.setattr(tools_mod.subprocess, "Popen",
                        lambda args, **kw: launched.update(args=args))
    result = registry.execute_result("login_first_profile", {})
    assert result.status.value == "done"
    assert "--profile-directory=Default" in launched["args"]


def test_play_song_downloads_and_plays(memory, monkeypatch, tmp_path):
    import time as _time
    import wave as _wave

    from code02 import tools as tools_mod

    wav_path = tmp_path / "song-test.wav"
    with _wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(22050)
        wf.writeframes(b"\x00\x00" * 4410)
    monkeypatch.setattr(tools_mod, "_download_song", lambda q: wav_path)
    played = {}
    def _fake_play(data, rate, _started=None):
        played.update(rate=rate, n=len(data))
        if _started is not None:
            _started.set()
        return True

    monkeypatch.setattr(tools_mod, "_play_music_samples", _fake_play)
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    result = registry.execute_result("play_song", {"query": "test song"})
    assert result.status.value == "done" and "Playing test song" in result.message
    deadline = _time.time() + 3
    while _time.time() < deadline and "rate" not in played:
        _time.sleep(0.05)
    assert played["rate"] == 22050 and played["n"] == 4410
    stop = registry.execute_result("stop_music", {})
    assert stop.status.value == "done" and "stopped" in stop.message.lower()


def test_audit_regressions(memory, monkeypatch, tmp_path):
    import socket as _socket

    from code02 import tools as tools_mod
    from code02.orchestrator import extract_complete_sentences
    from code02.tools import _public_url, _safe_calculate, _web_search

    # decimals are not sentence boundaries (streaming TTS)
    sentences, rest = extract_complete_sentences("Pi is 3.14 exactly. Next one is here")
    assert sentences == ["Pi is 3.14 exactly."]
    assert rest == " Next one is here"

    # calculator: bool rejected, exponent bounded, normal math fine
    for bad in ("True * 2", "9**9**9", "1/0"):
        try:
            _safe_calculate(bad)
            raise AssertionError(f"{bad} should have raised")
        except ValueError:
            pass
    assert _safe_calculate("2**10") == "1024"
    assert _safe_calculate("12 * (30 + 4)") == "408"

    # SSRF: hostname resolving to loopback is blocked
    monkeypatch.setattr(tools_mod.socket, "getaddrinfo",
                        lambda *a, **kw: [(2, 1, 6, "", ("127.0.0.1", 8080))])
    try:
        _public_url("http://localtest.me:8080/")
        raise AssertionError("localtest.me should be blocked")
    except ValueError:
        pass

    # web search query is properly encoded (& cannot split params)
    captured = {}

    class _Resp:
        text = "<rss><channel></channel></rss>"

        def raise_for_status(self):
            pass

    def _fake_get(url, **kw):
        captured["url"] = url
        return _Resp()

    monkeypatch.setattr(tools_mod.httpx, "get", _fake_get)
    _web_search("fish & chips")
    assert "fish+%26+chips" in captured["url"]


def test_backup_collision_and_subdir_undo(memory, monkeypatch, tmp_path):
    from code02 import tools as tools_mod

    monkeypatch.setattr(tools_mod.settings, "workspace_dir", tmp_path / "ws")
    monkeypatch.setattr(tools_mod.settings, "data_dir", tmp_path / "data")
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    ws = tmp_path / "ws"
    registry.execute_result("write_file", {"path": "sub/note.txt", "content": "v1"})
    registry.execute_result("write_file", {"path": "sub/note.txt", "content": "v2"})
    registry.execute_result("write_file", {"path": "sub/note.txt", "content": "v3"})
    backups = list((tmp_path / "data" / "backups").glob("*"))
    assert len(backups) >= 2  # same-second writes did not collide
    registry.execute_result("undo_last", {})
    assert (ws / "sub" / "note.txt").read_text(encoding="utf-8") == "v2"
    assert not (ws / "note.txt").exists()  # restored into sub/, not root
    registry.execute_result("undo_last", {})
    assert (ws / "sub" / "note.txt").read_text(encoding="utf-8") == "v1"


def test_superseded_turn_leaves_no_orphan(memory):
    from code02.providers import LLMResponse

    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    agent = Orchestrator(memory, registry, None, Blueprint.default(mock_settings()))

    class BumpRouter:
        def chat(self, messages, tools, user_text="", think=None):
            agent._epoch += 1  # simulate a newer turn superseding this one
            return LLMResponse(content="late answer")

        def chat_stream(self, messages, tools, user_text="", on_delta=None, think=None):
            return self.chat(messages, tools, user_text, think=think)

    agent.router = BumpRouter()
    reply = agent.run("some open question here", session="orphan")
    assert reply == ""
    assert memory.recent("orphan") == []


def test_empty_reply_retries_no_think(memory):
    """Voice turns must pass think=False (bonsai's silent chain-of-thought
    stall measured at ~25s with empty content; no-think answers ~0.3s).
    The no-tools retry must carry think=False explicitly."""
    from code02.providers import LLMResponse

    seen = {}

    class ThinkRouter:
        def chat(self, messages, tools, user_text="", think=None):
            seen.setdefault("think_values", []).append(think)
            if tools:
                return LLMResponse(content="")
            return LLMResponse(content="Fast answer.")

        def chat_stream(self, messages, tools, user_text="", on_delta=None, think=None):
            seen.setdefault("think_values", []).append(think)
            resp = self.chat(messages, tools, user_text, think=think)
            if on_delta and resp.content:
                on_delta(resp.content)
            return resp

    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    agent = Orchestrator(memory, registry, ThinkRouter(),
                         Blueprint.default(mock_settings()))
    # voice path (streaming): first call no-think, retry no-think
    reply = agent.run("some open question here", session="t")
    assert reply == "Fast answer."
    assert all(v is False for v in seen["think_values"]), seen


def test_llama_stream_passes_thinking_off(monkeypatch):
    """llama.cpp translates think=False to chat_template_kwargs.

    Streaming must actually hit the endpoint with stream=True — before
    this fix every pinned-llama turn waited for the FULL completion
    (measured 2.6s) instead of first-token (~0.4s)."""
    import json as _json

    import httpx

    from code02.providers import LlamaCppProvider

    seen = {}

    class FakeResp:
        def raise_for_status(self):
            pass

        def iter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"Hello "}}]}'
            yield 'data: {"choices":[{"delta":{"content":"there"}}]}'
            yield "data: [DONE]"

    class FakeStream:
        def __enter__(self):
            return FakeResp()

        def __exit__(self, *a):
            return False

    def fake_stream(method, url, json=None, headers=None, timeout=None):
        seen["url"] = url
        seen["json"] = dict(json or {})
        return FakeStream()

    monkeypatch.setattr(httpx, "stream", fake_stream)
    provider = LlamaCppProvider("http://127.0.0.1:8080/v1", "qwen3.5-9b-uncensored")
    deltas = []
    resp = provider.chat_stream(
        [{"role": "user", "content": "hi"}], [], deltas.append, think=False)
    assert seen["json"]["stream"] is True
    assert seen["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert deltas == ["Hello ", "there"]
    assert resp.content == "Hello there"


def test_empty_reply_retries_without_tools(memory):
    from code02.providers import LLMResponse

    class FlakyRouter:
        def chat(self, messages, tools, user_text="", think=None):
            if tools:
                return LLMResponse(content="")
            return LLMResponse(content="Recovered answer.")

        def chat_stream(self, messages, tools, user_text="", on_delta=None, think=None):
            resp = self.chat(messages, tools, user_text, think=think)
            if on_delta and resp.content:
                on_delta(resp.content)
            return resp

    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    agent = Orchestrator(memory, registry, FlakyRouter(),
                         Blueprint.default(mock_settings()))
    reply = agent.run("some open question here", session="t")
    assert reply == "Recovered answer."


def test_fast_path_natural_time_and_spoken_calc(memory):
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    router = ProviderRouter.from_settings(mock_settings())
    agent = Orchestrator(memory, registry, router, Blueprint.default(mock_settings()))
    # natural phrasings that must NOT fall through to the slow LLM
    assert "done" in agent.run("how is the time", session="t").lower()
    assert "done" in agent.run("what is your time now", session="t").lower()
    assert "done" in agent.run("what is the date today", session="t").lower()
    assert "360" in agent.run("calculate 12 times 30", session="t")


def test_streaming_sentences_reach_callback(memory):
    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    router = ProviderRouter.from_settings(mock_settings())
    agent = Orchestrator(memory, registry, router, Blueprint.default(mock_settings()))
    collected: list[str] = []
    agent.on_sentence = collected.append
    reply = agent.run("hello there", session="t")
    assert reply
    assert collected, "streaming sentences never reached the callback"
    assert "Demo mode" in " ".join(collected)
