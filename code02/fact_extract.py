"""Background fact extraction (OpenJarvis MemoryService pattern).

After each exchange, a daemon worker asks Qwen (the ONLY brain — hard
pinned) to distill durable user facts (name, preferences, projects)
and stores them via memory.remember_fact. Runs NEVER on the turn
path: queue.submit() returns immediately; every failure degrades to
'no facts'. This is what makes 'my name is X' remembered without
the user having to say 'remember this'.
"""
from __future__ import annotations

import json
import queue
import re
import threading

_SYSTEM = (
    "You extract durable, long-term facts about the user from one exchange. "
    "Good facts: name, preferences, tastes (songs/movies/food), projects, "
    "places, relationships. Ignore one-off tasks and small talk.\n"
    'Respond with ONLY a JSON array of objects: [{"key":"short_key","value":"fact"}]. '
    "If nothing is worth remembering, respond []."
)

_MAX_FACTS = 3
_MAX_CHARS = 200


def _parse_facts(content: str) -> list[tuple[str, str]]:
    if not content:
        return []
    m = re.search(r"\[.*\]", content, re.DOTALL)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except Exception:
        return []
    out: list[tuple[str, str]] = []
    if isinstance(data, list):
        for item in data[:_MAX_FACTS]:
            if isinstance(item, dict) and item.get("key") and item.get("value"):
                key = re.sub(r"[^a-z0-9_]+", "_", str(item["key"]).lower()).strip("_")[:40]
                val = str(item["value"]).strip()[:_MAX_FACTS * 70]
                if key and val:
                    out.append((key, val))
            elif isinstance(item, str) and item.strip():
                words = item.strip().split()
                key = re.sub(r"[^a-z0-9_]+", "_", " ".join(words[:3]).lower()).strip("_")[:40] or "fact"
                out.append((key, item.strip()[:_MAX_CHARS]))
    return out


class FactExtractor:
    """Qwen-backed extraction. Never raises."""

    def __init__(self, router) -> None:
        self._router = router

    def extract(self, user_text: str, assistant_text: str = "") -> list[tuple[str, str]]:
        user_text = (user_text or "").strip()
        if not user_text or len(user_text) < 8:
            return []
        exchange = f"User: {user_text}"
        if assistant_text and assistant_text.strip():
            exchange += f"\nAssistant: {assistant_text.strip()[:400]}"
        try:
            resp = self._router.chat(
                [{"role": "system", "content": _SYSTEM},
                 {"role": "user", "content": exchange}],
                [], user_text=user_text, think=False)
            from .providers import strip_tool_markup

            return _parse_facts(strip_tool_markup(resp.content or ""))
        except Exception:
            return []


class FactExtractionService:
    """Queue + worker thread (OpenJarvis MemoryService lifecycle)."""

    def __init__(self, memory, router, *, max_queue: int = 64) -> None:
        self._memory = memory
        self._extractor = FactExtractor(router)
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, max_queue))
        self._thread: threading.Thread | None = None
        self._running = threading.Event()

    def start(self) -> None:
        if self._running.is_set():
            return
        self._running.set()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="fact-extractor")
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._running.clear()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def submit(self, user_text: str, assistant_text: str = "") -> None:
        if not self._running.is_set():
            return
        try:
            self._queue.put_nowait((user_text, assistant_text))
        except queue.Full:
            pass  # drop under load; facts are best-effort

    def _loop(self) -> None:
        while self._running.is_set():
            try:
                item = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if item is None:
                break
            user_text, assistant_text = item
            try:
                for key, value in self._extractor.extract(user_text, assistant_text):
                    try:
                        self._memory.remember_fact(key, value)
                    except Exception:
                        pass
            except Exception:
                pass  # extraction must never crash the worker
