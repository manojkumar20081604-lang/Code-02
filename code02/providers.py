"""Multi-provider LLM layer.

Patterns borrowed from DEWARAJ (complexity-based routing + failover with
cooldown + response cache) and OpenJarvis (engine registry), hardened:
- Ollama and a local llama.cpp server (HF GGUF) are the local floor and
  need no key; boot never hard-requires any single vendor key.
- Cloud profiles (OpenAI-compatible) join the chain only when their
  env key is present.
- A provider that fails is rested (cooldown) instead of retried blindly.
- MockProvider is deterministic and offline — used by tests, the Arena,
  and `--provider mock` demos.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx


class ProviderUnavailable(RuntimeError):
    pass


_RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}


def _http_error_message(name: str, exc: httpx.HTTPError) -> str:
    """One-line, actionable provider error (status + model hint)."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        model_hint = ""
        try:
            body = (exc.response.text or "").strip().replace("\n", " ")
        except Exception:
            body = ""
        if status == 404:
            model_hint = " (404: model not installed/loaded on this engine)"
        elif status == 503:
            model_hint = " (503: engine busy/loading — a concurrent request is using its slot)"
        detail = f" {body[:180]}" if body else ""
        return f"{name} HTTP {status}{model_hint}: {exc}{detail}"
    return f"{name} request failed: {exc}"


_TOOL_MARKUP_RE = re.compile(r"<tool[_ >].*?(?:</tool[_ >][^>]*>|$)", re.IGNORECASE | re.DOTALL)
_THINK_RE = re.compile(r"<think>.*?</think>\s*|^.*?</think>\s*", re.IGNORECASE | re.DOTALL)
# Partial markup at buffer tail (streaming tokens): <tool, </tool_call, <fun...
_PARTIAL_MARKUP_TAIL = re.compile(
    r"<(?:/?t(?:o(?:o(?:l(?:[_ ][a-z_]*)?)?)?)?|/?f(?:u(?:n(?:c(?:t(?:i(?:o(?:n)?)?)?)?)?)?)?|/?[a-z_]*)$",
    re.IGNORECASE)


def strip_tool_markup(text: str) -> str:
    """Remove raw <tool_call>/<think> blocks leaked into content.

    OpenJarvis pattern (agents/_stubs.py `_strip_think_tags`): full
    blocks first, then leading reasoning before a bare close tag.
    If ONLY markup remains, returns '' so the orchestrator's no-tools
    retry produces a real answer. Partial trailing fragments
    ('<tool', '_call>') from token-split streams are also dropped."""
    if not text:
        return text
    cleaned = _THINK_RE.sub(" ", text)
    cleaned = _TOOL_MARKUP_RE.sub(" ", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = _PARTIAL_MARKUP_TAIL.sub(" ", cleaned)
    # Leftover fragments of split tags (_call>, tion=> ...) at edges
    cleaned = re.sub(r"(?:^|\s)(?:tool[_ ]?call|function=?|/function|/tool[_ ]?call)(?:\s|$)", " ", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()


class MarkupStreamFilter:
    """Stateful filter for streamed deltas: holds back any suffix that
    could be the start of a markup block until more tokens arrive, so
    split tokens ('<tool' + '_call>') can never leak to speech."""

    def __init__(self) -> None:
        self._held = ""
        self._in_block = False
        self._close_tag = "</tool_call>"

    def feed(self, delta: str) -> str:
        buf = self._held + (delta or "")
        self._held = ""
        out: list[str] = []
        i = 0
        while i < len(buf):
            if self._in_block:
                # Swallow until the matching close tag.
                close = buf.lower().find(self._close_tag, i)
                if close == -1:
                    self._held = buf[i:]
                    break
                i = close + len(self._close_tag)
                gt = buf.find(">", i)
                i = (gt + 1) if gt != -1 else len(buf)
                self._in_block = False
                continue
            idx = buf.find("<", i)
            if idx == -1:
                out.append(buf[i:])
                break
            out.append(buf[i:idx])
            rest = buf[idx:]
            low = rest.lower()
            if ">" not in rest:
                # Possible split tag start: hold it.
                self._held = rest
                break
            # Complete opening tag: is it a markup block?
            tag_end = rest.find(">")
            tag = rest[1:tag_end].strip().lower()
            if tag.startswith("tool") or tag == "think" or tag.startswith("function"):
                self._in_block = True
                self._close_tag = "</think>" if tag == "think" else "</tool_call>"
                if tag.startswith("function"):
                    self._close_tag = "</function>"
                i = idx + tag_end + 1
                continue
            # Ordinary tag (<b>, <br>): drop the tag, keep text after.
            i = idx + tag_end + 1
        joined = "".join(out)
        # Preserve single-space token boundaries (strip only markup):
        cleaned = _THINK_RE.sub(" ", joined)
        cleaned = _TOOL_MARKUP_RE.sub(" ", cleaned)
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        cleaned = _PARTIAL_MARKUP_TAIL.sub(" ", cleaned)
        return re.sub(r"[ \t]{2,}", " ", cleaned)

    def flush(self) -> str:
        held, self._held = self._held, ""
        return strip_tool_markup(held)


@dataclass
class LLMResponse:
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model: str = ""

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)

    def sanitized_content(self) -> str:
        return strip_tool_markup(self.content or "")


class Provider(Protocol):
    name: str

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
             think: bool | None = None) -> LLMResponse: ...
    def health(self) -> tuple[bool, list[str]]: ...


def _normalize_tool_calls(raw_calls: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for call in raw_calls or []:
        fn = call.get("function", {}) if isinstance(call, dict) else {}
        args = fn.get("arguments", {})
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except json.JSONDecodeError:
                args = {}
        out.append({
            "id": call.get("id", "") if isinstance(call, dict) else "",
            "type": "function",
            "function": {"name": fn.get("name", ""), "arguments": args if isinstance(args, dict) else {}},
        })
    return out


class OllamaProvider:
    name = "ollama"

    def __init__(self, host: str, model: str, timeout: float = 60.0) -> None:
        self.host = host.rstrip("/")
        self.model = model
        self.timeout = timeout

    def chat(self, messages, tools, think: bool | None = None) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model, "messages": messages, "stream": False,
            "options": {"temperature": 0.3, "num_predict": 256, "num_ctx": 2048},
            "keep_alive": "30m",  # stay resident: avoid 20s cold reloads
        }
        if tools:
            payload["tools"] = tools
        if think is not None:
            # Reasoning models (bonsai) otherwise spend the whole token
            # budget silently thinking (measured: 25s turn, empty final
            # content). think=False answers in ~0.3s. Only the orchestrator's
            # no-tools retry passes this — tool rounds keep default thinking.
            payload["think"] = think
        try:
            resp = httpx.post(f"{self.host}/api/chat", json=payload, timeout=self.timeout)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(_http_error_message("ollama", exc)) from exc
        message = (resp.json() or {}).get("message", {}) or {}
        return LLMResponse(
            content=message.get("content", "") or "",
            tool_calls=_normalize_tool_calls(message.get("tool_calls")),
            model=self.model,
        )

    def chat_stream(self, messages, tools, on_delta, think: bool | None = None) -> LLMResponse:
        """Stream tokens via on_delta(text); returns the final response.
        Lets the HUD start speaking the first sentence while the model
        is still generating the rest."""
        payload: dict[str, Any] = {
            "model": self.model, "messages": messages, "stream": True,
            "options": {"temperature": 0.3, "num_predict": 256, "num_ctx": 2048},
            "keep_alive": "30m",
        }
        if tools:
            payload["tools"] = tools
        if think is not None:
            payload["think"] = think
        content_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        try:
            with httpx.stream("POST", f"{self.host}/api/chat", json=payload,
                              timeout=self.timeout) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    message = chunk.get("message", {}) or {}
                    delta = message.get("content", "") or ""
                    if delta:
                        content_parts.append(delta)
                        on_delta(delta)
                    if message.get("tool_calls"):
                        tool_calls = _normalize_tool_calls(message["tool_calls"])
                    if chunk.get("done"):
                        break
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(_http_error_message("ollama", exc)) from exc
        return LLMResponse(content="".join(content_parts), tool_calls=tool_calls,
                           model=self.model)

    def health(self) -> tuple[bool, list[str]]:
        try:
            resp = httpx.get(f"{self.host}/api/tags", timeout=5.0)
            resp.raise_for_status()
            models = [m.get("name", "") for m in (resp.json() or {}).get("models", [])]
            if self.model and self.model not in models:
                return False, [f"model '{self.model}' NOT installed (have: {models or 'none'}) — chat will 404"]
            return True, models
        except Exception as exc:  # noqa: BLE001 - health must never raise
            return False, [str(exc)]


class OpenAICompatProvider:
    """Any OpenAI-compatible endpoint: OpenAI, Gemini, NVIDIA NIM,
    DeepSeek, Groq, OpenRouter... (base_url + api_key from env)."""

    def __init__(self, name: str, base_url: str, api_key: str, model: str, timeout: float = 60.0) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def _payload_extras(self, think: bool | None) -> dict[str, Any]:
        return {}

    def chat(self, messages, tools, think: bool | None = None) -> LLMResponse:
        # think is Ollama-only for clouds; subclasses may translate it.
        payload: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": 0.3}
        if tools:
            payload["tools"] = tools
        payload.update(self._payload_extras(think))
        try:
            resp = httpx.post(
                f"{self.base_url}/chat/completions", json=payload, timeout=self.timeout,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(_http_error_message(self.name, exc)) from exc
        choices = (resp.json() or {}).get("choices") or []
        message = (choices[0].get("message") if choices else {}) or {}
        return LLMResponse(
            content=message.get("content", "") or "",
            tool_calls=_normalize_tool_calls(message.get("tool_calls")),
            model=self.model,
        )

    def chat_stream(self, messages, tools, on_delta, think: bool | None = None) -> LLMResponse:
        """Stream SSE deltas via on_delta; the HUD speaks the first
        sentence while later ones generate (perceived latency)."""
        payload: dict[str, Any] = {
            "model": self.model, "messages": messages, "temperature": 0.3, "stream": True,
        }
        if tools:
            payload["tools"] = tools
        payload.update(self._payload_extras(think))
        content_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        try:
            with httpx.stream(
                "POST", f"{self.base_url}/chat/completions", json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=self.timeout,
            ) as resp:
                resp.raise_for_status()
                for raw in resp.iter_lines():
                    line = (raw or "").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    delta = (choices[0].get("delta") or {}) if choices else {}
                    text = delta.get("content", "") or ""
                    if text:
                        content_parts.append(text)
                        on_delta(text)
                    if delta.get("tool_calls"):
                        tool_calls = _normalize_tool_calls(delta["tool_calls"])
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(_http_error_message(self.name, exc)) from exc
        return LLMResponse(
            content="".join(content_parts), tool_calls=tool_calls, model=self.model)

    def health(self) -> tuple[bool, list[str]]:
        return bool(self.api_key), [self.model] if self.api_key else ["missing API key"]


class LlamaCppProvider(OpenAICompatProvider):
    """Local llama-server (llama.cpp) via its OpenAI-compatible API.

    No API key required. Translates CODE-02's `think` flag into Qwen's
    chat-template switch so reasoning models skip the silent CoT stall.
    """

    name = "llama"

    def __init__(self, base_url: str, model: str, timeout: float = 120.0) -> None:
        super().__init__("llama", base_url, "local", model, timeout)
        # llama-server serves ONE slot by default; overlapping requests
        # from this process (HUD + stray CLI) fail with HTTP 503
        # ("no kv cache slot available"). Serialize our own calls.
        self._slot_lock = threading.Lock()

    def _acquire_slot(self):
        return self._slot_lock

    def _payload_extras(self, think: bool | None) -> dict[str, Any]:
        if think is None:
            return {}
        return {"chat_template_kwargs": {"enable_thinking": bool(think)}}

    def health(self) -> tuple[bool, list[str]]:
        try:
            resp = httpx.get(f"{self.base_url}/models", timeout=3.0)
            resp.raise_for_status()
            models = [m.get("id", "") for m in (resp.json() or {}).get("data", [])]
            return True, models or [self.model]
        except Exception as exc:  # noqa: BLE001 - health must never raise
            return False, [str(exc)]


# name -> (base_url, env key, default model)
CLOUD_PROFILES: dict[str, tuple[str, str, str]] = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-4o-mini"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", "gemini-2.0-flash"),
    "nvidia": ("https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY", "meta/llama-3.3-70b-instruct"),
    "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", "deepseek-chat"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "llama-3.3-70b-versatile"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "openai/gpt-4o-mini"),
}

_COMPLEX_WORDS = {
    "research", "analyze", "analyse", "compare", "strategy", "code", "debug",
    "write", "plan", "summarize", "summarise", "explain", "design", "build",
}
_LIVE_WORDS = {"latest", "news", "today", "price", "weather", "breaking"}


def complexity_score(text: str) -> int:
    words = set(re.findall(r"[a-z]+", text.lower()))
    score = 1 + 2 * len(words & _COMPLEX_WORDS)
    if len(text) > 240:
        score += 2
    return min(score, 10)


class MockProvider:
    """Deterministic offline provider for tests/Arena/demos.

    Scripts tool use for time/calculator/platform requests, then answers
    from the tool result. Everything else gets a plain echo-style reply.
    """

    name = "mock"

    def __init__(self, model: str = "mock") -> None:
        self.model = model

    def chat(self, messages, tools, think: bool | None = None) -> LLMResponse:
        # If a tool result is present, answer from the last one.
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        if tool_msgs:
            last = str(tool_msgs[-1].get("content", ""))
            clean = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", last)
            return LLMResponse(content=clean.strip(), model=self.model)
        user_text = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                user_text = str(msg.get("content", ""))
                break
        low = user_text.lower()
        available = {t["function"]["name"] for t in (tools or [])}

        def call(name: str, args: dict) -> LLMResponse:
            return LLMResponse(
                tool_calls=[{"id": "mock-1", "type": "function",
                             "function": {"name": name, "arguments": args}}],
                model=self.model,
            )

        if "time" in low and "get_current_time" in available:
            return call("get_current_time", {})
        expr = re.search(r"(?:calculate|compute|what is)\s+([0-9+\-*/(). ]+)", low)
        if expr and "calculator" in available:
            return call("calculator", {"expression": expr.group(1).strip()})
        if "platform" in low and "get_platform_info" in available:
            return call("get_platform_info", {})
        return LLMResponse(
            content="Demo mode: I can tell the time, do calculations, and report "
                    "platform info. Start Ollama for full conversation.",
            model=self.model)

    def chat_stream(self, messages, tools, on_delta, think: bool | None = None) -> LLMResponse:
        response = self.chat(messages, tools, think=think)
        if response.content:
            on_delta(response.content)
        return response

    def health(self) -> tuple[bool, list[str]]:
        return True, [self.model]


def _is_busy_503(exc: Exception) -> bool:
    text = str(exc)
    return "503" in text or "no kv cache slot" in text.lower() or "service unavailable" in text.lower()


class ProviderRouter:
    """Routes by task + pins, fails over with cooldown, caches replies."""

    def __init__(self, profiles: dict[str, Provider], settings) -> None:
        self.profiles = profiles
        self.settings = settings
        self._cooldown_until: dict[str, float] = {}
        self._cache: dict[str, tuple[float, LLMResponse]] = {}
        self.pinned: str | None = None
        if settings.provider not in ("auto", ""):
            self.pinned = settings.provider
        self.last_used: str = ""

    @classmethod
    def from_settings(cls, settings) -> "ProviderRouter":
        profiles: dict[str, Provider] = {
            "ollama": OllamaProvider(settings.ollama_host, settings.ollama_model),
            "llama": LlamaCppProvider(settings.llama_url, settings.llama_model),
        }
        if settings.provider == "mock":
            profiles = {"mock": MockProvider()}
        else:
            # Mock is demo/test-only. It must NEVER silently answer a
            # real HUD/CLI turn when both local engines are down — that
            # masked the live 503/404 outage as "Demo mode:" replies.
            profiles["mock"] = MockProvider()
        for name, (base_url, env_key, model) in CLOUD_PROFILES.items():
            key = settings.api_key(env_key)
            if key:
                profiles[name] = OpenAICompatProvider(name, base_url, key, model)
        return cls(profiles, settings)

    def _order(self, user_text: str) -> list[str]:
        # HARD PIN (user requirement 2026-12-30): when pinned to llama,
        # Qwen via llama.cpp is the ONLY brain. No fallback to Ollama,
        # mock, or cloud — if llama-server is down the turn fails
        # honestly instead of silently changing models.
        if self.pinned == "llama" and "llama" in self.profiles:
            return ["llama"]
        if self.pinned and self.pinned in self.profiles:
            rest = [n for n in self.profiles if n != self.pinned]
            order = [self.pinned, *rest]
        else:
            score = complexity_score(user_text)
            local = [n for n in ("llama", "ollama") if n in self.profiles]
            cloud = [n for n in self.profiles if n not in ("llama", "ollama", "mock")]
            if score >= 6 and cloud:
                order = cloud + local
            elif score <= 3:
                order = local + cloud
            else:
                order = cloud + local if cloud else local
        if self.settings.provider == "mock":
            return ["mock"]
        # Local engines (llama.cpp / Ollama) are the floor; keep one reachable.
        # Mock is excluded unless explicitly pinned (--provider mock):
        # silently answering "Demo mode" hid real engine outages.
        real = [n for n in order if n in self.profiles and n != "mock"]
        return real or list(self.profiles)

    def _call_with_retry(self, provider, messages, tools, think) -> LLMResponse:
        """One provider call with llama busy-slot recovery.

        llama-server 503 = its single KV slot is busy (another turn is
        generating). Wait briefly and retry the SAME provider before
        failing over — with the slot lock held this only triggers for
        cross-process contention, which is exactly the live failure.
        Acquisition is TIMED: a stuck warm-up/other turn must fail over
        honestly after ~20s, never hang the HUD silently forever.
        """
        lock = getattr(provider, "_acquire_slot", None)
        ctx = lock() if lock is not None else None
        if ctx is not None and not ctx.acquire(timeout=20):
            raise ProviderUnavailable("llama slot busy >20s (warm-up or stuck turn held it)")
        try:
            for attempt in range(4):
                try:
                    if think is not None:
                        try:
                            return provider.chat(messages, tools, think=think)
                        except TypeError:
                            return provider.chat(messages, tools)
                    return provider.chat(messages, tools)
                except ProviderUnavailable as exc:
                    if _is_busy_503(exc) and attempt < 3:
                        time.sleep(0.6 * (attempt + 1))
                        continue
                    raise
            raise ProviderUnavailable("llama slot still busy after retries")
        finally:
            if ctx is not None:
                ctx.release()

    def _call_stream_with_retry(self, provider, messages, tools, user_text, on_delta, think) -> LLMResponse:
        lock = getattr(provider, "_acquire_slot", None)
        ctx = lock() if lock is not None else None
        if ctx is not None and not ctx.acquire(timeout=20):
            raise ProviderUnavailable("llama slot busy >20s (warm-up or stuck turn held it)")
        try:
            for attempt in range(4):
                streamed: list[str] = []

                def _tap(delta: str) -> None:
                    streamed.append(delta)
                    if on_delta is not None:
                        on_delta(delta)

                try:
                    if on_delta is not None and hasattr(provider, "chat_stream"):
                        try:
                            return provider.chat_stream(messages, tools, _tap, think=think)
                        except TypeError:
                            return provider.chat_stream(messages, tools, _tap)
                    if think is not None:
                        try:
                            response = provider.chat(messages, tools, think=think)
                        except TypeError:
                            response = provider.chat(messages, tools)
                    else:
                        response = provider.chat(messages, tools)
                    if on_delta is not None and response.content and not streamed:
                        on_delta(response.content)
                    return response
                except ProviderUnavailable as exc:
                    # Only retry if nothing was streamed yet (no double-speak).
                    if _is_busy_503(exc) and attempt < 3 and not streamed:
                        time.sleep(0.6 * (attempt + 1))
                        continue
                    raise
            raise ProviderUnavailable("llama slot still busy after retries")
        finally:
            if ctx is not None:
                ctx.release()

    def chat(self, messages, tools, user_text: str = "", think: bool | None = None) -> LLMResponse:
        live = bool(set(re.findall(r"[a-z]+", user_text.lower())) & _LIVE_WORDS)
        cache_key = hashlib.sha256(
            json.dumps(messages, sort_keys=True, default=str).encode()
            + f"|think={think}".encode()
        ).hexdigest()
        if not live:
            hit = self._cache.get(cache_key)
            if hit and hit[0] > time.monotonic():
                return hit[1]

        errors: list[str] = []
        for name in self._order(user_text):
            if time.monotonic() < self._cooldown_until.get(name, 0.0):
                continue
            provider = self.profiles[name]
            try:
                response = self._call_with_retry(provider, messages, tools, think)
            except ProviderUnavailable as exc:
                self._cooldown_until[name] = time.monotonic() + 60.0
                errors.append(f"{name}: {exc}")
                continue
            self.last_used = name
            if not live:
                if len(self._cache) > 128:
                    self._cache.clear()
                self._cache[cache_key] = (time.monotonic() + 120.0, response)
            return response
        raise ProviderUnavailable("All providers unavailable. " + " | ".join(errors))

    def chat_stream(self, messages, tools, user_text: str = "", on_delta=None,
                    think: bool | None = None) -> LLMResponse:
        """Streaming variant: providers with chat_stream stream tokens;
        others fall back to a single chat() delivered as one delta."""
        errors: list[str] = []
        for name in self._order(user_text):
            if time.monotonic() < self._cooldown_until.get(name, 0.0):
                continue
            provider = self.profiles[name]
            try:
                response = self._call_stream_with_retry(
                    provider, messages, tools, user_text, on_delta, think)
            except ProviderUnavailable as exc:
                self._cooldown_until[name] = time.monotonic() + 60.0
                errors.append(f"{name}: {exc}")
                continue
            self.last_used = name
            return response
        raise ProviderUnavailable("All providers unavailable. " + " | ".join(errors))

    def health(self) -> dict[str, tuple[bool, list[str]]]:
        return {name: p.health() for name, p in self.profiles.items()}
