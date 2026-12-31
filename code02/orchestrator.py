"""Single-loop orchestrator.

Flow: wake-word strip -> deterministic fast paths (time/calc/platform)
-> LLM tool loop (<= max_steps, repeat-call guard, cancel flag)
-> save conversation. Single-flight: a newer user turn supersedes a
stale running turn instead of answering twice (DEWARAJ pattern).
Events are reported via on_event(kind, payload) for the HUD/CLI:
kinds: state, log, tool, reply.
"""
from __future__ import annotations

import re
import threading
from typing import Callable

from .blueprint import Blueprint
from .providers import ProviderRouter, ProviderUnavailable

EventFn = Callable[[str, str], None]

_WAKE_RE = re.compile(r"^\s*(?:hey\s+|hi\s+|hello\s+)?(02|zero\s*two|o2)[,:\s]+", re.IGNORECASE)


def strip_wake(text: str) -> str:
    return _WAKE_RE.sub("", text).strip()


def _web_query(low: str) -> str | None:
    """Route news/web questions to the search tool deterministically:
    'latest cybersecurity news', 'search for flights', 'news about X'.

    Command preambles are stripped first ('i want you to play the rest
    of the security news' must search 'security', not the sentence —
    live garble 2026-12-28). Negative corrections keep only the tail:
    'hey, i am not asking what is X. i am asking the news' and
    'not whether latest cyber security news' must search the topic,
    never the whole complaint sentence (live 2026-12-29)."""
    text = (low or "").strip().lower().rstrip(".!?")
    # Negative correction: the LAST 'asking' clause wins
    # ('... i am not asking what is X. i am asking the news' -> 'news';
    # anchoring on the first 'asking' kept the complaint as query).
    asking_hits = list(re.finditer(r"\basking\b", text))
    if asking_hits and re.search(r"\bnot\b", text[: asking_hits[-1].end()]):
        tail = text[asking_hits[-1].end():].strip(" ,.")
        text = re.sub(r"^(?:the|whether)\s+", "", tail)
    elif re.match(r"^(?:not|no)\b", text):
        text = re.sub(r"^(?:not|no)\s+(?:whether\s+)?", "", text)
    # 'i am asking whether the cybersecurity news' / 'i am asking what
    # is the latest ... attack ... where it has happened' -> topic tail.
    text = re.sub(r"^(?:hey\s*,?\s*)?(?:i am asking|i m asking|asking)\s+(?:whether\s+|what is\s+(?:the\s+)?|about\s+)?", "", text)
    text = re.sub(r"\bwhere (?:it|has|have|did)\b.*$", "", text).strip(" ,")
    # Bare topic-before-news with no pattern anchor:
    # 'cybersecurity news, okay' -> 'cybersecurity'
    text = re.sub(r",?\s*(?:okay|ok)\s*$", "", text)
    # Explicit searches are already clean — never mangle them.
    if not re.match(r"^(?:search for|google|look up)\b", text):
        # Strip command filler around news phrasing only:
        # 'i want you to play the rest of the real world side of the
        #  security news' -> 'security news'
        text = re.sub(
            r"^(?:i want you to|please|can you|tell me|give me|show me|"
            r"read me|play|tell|give|show|read|find|look for|get)\b[\s\S]*?"
            r"(?=(?:the\s+)?(?:latest|current|recent)\b|news\b|\w[\w ]*?\s+news$)",
            "", text)
        text = re.sub(r"\b(?:rest|remaining|real world side|full|complete|play)\b", " ", text)
        text = re.sub(r"\s+", " ", text).strip(" ,")
    patterns = [
        r"(?:latest|current|recent)\s+(.+?)(?:\s+news)?$",
        r"(?:search for|google|look up)\s+(.+)$",
        r"news\s+(?:about|on)\s+(.+)$",
        r"headlines(?:\s+(?:about|on|for)\s+(.+))?$",
        r"(.+?)\s+news$",
        r"^([a-z][a-z ]{2,40}?)\s+news$",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            query = match.group(1).strip() if match.lastindex else ""
            query = re.sub(r"\s+news$", "", query).strip()
            query = re.sub(r"^(the|a|an)\s+", "", query)
            # Drop dangling filler/complaint prefixes any pass left:
            # 'i am asking whether the cybersecurity' -> 'cybersecurity'
            query = re.sub(
                r"^(?:i\s+am\s+asking\s+(?:whether\s+|what\s+is\s+)?"
                r"|asking\s+(?:whether\s+)?|whether\s+|what\s+is\s+(?:the\s+)?"
                r"|of\s+the\s+|the\s+|of\s+)+", "", query)
            query = re.sub(r"\s+", " ", query).strip()
            if query and "file" not in query and len(query) >= 3:
                return query
    return None


def _news_reply(tool_text: str, topic: str) -> str:
    """Build a speakable headlines reply from web_search tool output.
    English-only titles are spoken (Bing RSS often returns non-English
    results — reading them aloud was the live 'fake news' complaint);
    the rest stay in the activity log."""
    titles = []
    for line in tool_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") and not stripped.startswith("- http"):
            titles.append(stripped[2:].strip())

    _NON_ENGLISH_WORDS = {
        # Italian/Spanish/French function words (present in the live
        # Bing RSS results — all-ASCII, so the ratio check passes them)
        "contattare", "assistenza", "messaggi", "numero", "cosa", "sono",
        "della", "delle", "degli", "come", "perche", "perché", "notizie",
        "ultime", "accesso", "account", "password", "recuperare",
        "kontakt", "hilfe", "anmelden", "noticias", "últimas", "cuenta",
        "les", "des", "une", "avec", "pour", "dans", "est", "sont",
    }

    def _looks_english(t: str) -> bool:
        letters = [c for c in t if c.isalpha()]
        if not letters:
            return False
        ascii_ratio = sum(1 for c in letters if ord(c) < 128) / len(letters)
        if ascii_ratio <= 0.85:
            return False
        words = {w.strip(".,:;!?\"'()[]").lower() for w in t.split()}
        return not (words & _NON_ENGLISH_WORDS)

    # Dictionary/definition results ('ATTACK Definition & Meaning') are
    # never news — reading them aloud was the live complaint.
    def _is_dictionary(t: str) -> bool:
        low_t = t.lower()
        return any(k in low_t for k in (
            "definition & meaning", "definition and meaning",
            "meaning - cambridge", "merriam-webster",
            "english meaning", "pronunciation",
        ))

    titles = [t for t in titles if t and _looks_english(t) and not _is_dictionary(t)][:4]
    display_topic = topic.strip() or "that"
    if not titles:
        return (f"I found news about {display_topic}, but the top results weren't in English, "
                "so I won't read them aloud. Full links are in the activity log.")
    joined = ". ".join(t.rstrip(".") for t in titles)
    return f"Latest news on {display_topic}: {joined}. Full links are in the activity log."


def _calc_expression(low: str) -> str | None:
    """Extract a calculator expression from natural phrasing, including
    spoken operators: 'calculate 12 times 30', 'what is 5 plus 5'."""
    match = re.search(r"(?:calculate|compute)\s+(.+)$", low) \
        or re.search(r"what is\s+([0-9].*)$", low)
    expr_text = match.group(1) if match else None
    if not expr_text:
        m2 = re.search(r"([0-9][0-9+\-*/(). ]*"
                       r"(?:times|plus|minus|divided by|multiplied by)"
                       r"[0-9+\-*/(). ]*)", low)
        expr_text = m2.group(1) if m2 else None
    if not expr_text:
        return None
    expr = expr_text
    for word, sym in (("divided by", "/"), ("multiplied by", "*"), ("times", "*"),
                      ("multiply", "*"), ("plus", "+"), ("minus", "-"), ("divided", "/")):
        expr = re.sub(rf"\b{word}\b", sym, expr)
    # Reject if letters survive operator-word removal: "100 dollars in
    # rupees" is a knowledge question, not arithmetic — never hijack it.
    residue = re.sub(r"[^0-9+\-*/(). ]", "", expr)
    if re.search(r"[a-z]", expr) and residue.strip() != expr.strip().strip(" "):
        # letters remain that are not part of the expression itself
        if re.search(r"[a-z]{2,}", re.sub(r"[+\-*/().0-9 ]", "", expr)):
            return None
    expr = residue.strip()
    if not any(ch.isdigit() for ch in expr):
        return None
    if not re.fullmatch(r"[0-9+\-*/(). ]+", expr):
        return None
    return expr


def extract_complete_sentences(buffer: str) -> tuple[list[str], str]:
    """Split off finished sentences; keep the partial tail buffered.
    Decimals like 3.14 are not sentence boundaries."""
    sentences: list[str] = []
    pos = 0
    for match in re.finditer(r"[^.!?]+(?:\.\d+[^.!?]*)*[.!?]+", buffer):
        sent = match.group(0).strip()
        if sent:
            sentences.append(sent)
        pos = match.end()
    return sentences, buffer[pos:]


def _open_target(low: str) -> str | None:
    """'open firefox' / 'can you open my firefox' -> 'firefox'.
    Also mid-sentence ('we are open everyone' garble, 'please open x')."""
    text = low.strip().rstrip(".!?")
    match = re.match(
        r"^(?:hey 02[,\s]+)?(?:can you\s+|please\s+)?(?:open|launch|start)\s+"
        r"(?:my\s+|the\s+)?(.+)$", text)
    if match:
        return match.group(1).strip() or None
    # Mid-sentence open ONLY for known app/site words ("... open
    # youtube ...") — free-form capture misroutes questions like
    # "some open question here" into open_app (regression test).
    _OPEN_WORDS = (
        "youtube", "google", "github", "chrome", "firefox", "notepad",
        "spotify", "calculator", "explorer", "code", "vscode", "whatsapp",
        "telegram", "discord", "steam", "settings",
    )
    m2 = re.search(r"\b(?:open|launch|start)\s+(?:my\s+|the\s+)?([a-z][a-z0-9 ]{0,30})$", text)
    if m2:
        target = m2.group(1).strip()
        first = target.split()[0] if target else ""
        if first in _OPEN_WORDS:
            return first
    return None


def _play_youtube_query(low: str) -> str | None:
    """'play a song on youtube' / 'play tamil songs on youtube' -> query."""
    match = re.search(r"play\s+(?:a\s+|some\s+|any\s+)?(.+?)\s+on\s+youtube", low)
    return match.group(1).strip() if match else None


def _play_song_query(low: str) -> str | None:
    """'play tamil songs on youtube' / 'i told you say any songs' /
    'can you hear any tamil song' -> query. Broader verb set (hear/
    listen/put) so natural phrasings route to playback, not chat."""
    yt = _play_youtube_query(low)
    if yt:
        return yt
    if ("song" in low or "music" in low) and any(
            v in low for v in ("play", "player", "say", "sing", "hear",
                               "listen", "put", "open")):
        stop = {"i", "told", "you", "play", "player", "say", "sing", "hear",
                "listen", "put", "open", "a", "any", "some", "on", "youtube",
                "for", "me", "the", "please", "can", "to", "in", "it", "that",
                "this", "your", "d", "device"}
        words = [w for w in re.findall(r"[a-z0-9]+", low) if w not in stop]
        return " ".join(words) or None
    return None


def _close_target(low: str) -> str | None:
    """'close chrome' / 'can you close the chrome browser' -> 'chrome'."""
    match = re.match(r"^(?:hey 02[,\s]+)?(?:can you\s+|please\s+)?close\s+"
                     r"(?:my\s+|the\s+)?(.+)$", low.strip().rstrip(".!?"))
    return match.group(1).strip() if match else None


_VAGUE_REPLIES = {
    "whatever", "whatever it is", "anything", "anything is fine", "okay",
    "ok", "yeah", "yes", "no", "sure", "fine", "nothing", "never mind",
    "nevermind", "forget it", "don't care", "dont care", "doesn't matter",
    "doesnt matter", "either", "both", "surprise me", "your choice",
    "you decide", "up to you", "i don't know", "i dont know", "no idea",
    "not sure", "maybe", "perhaps",
}


def _is_vague_reply(text: str) -> bool:
    """True for content-free conversational replies that must get a
    short clarifying answer, never a tool-loop guess ("whatever it is",
    "okay", "yeah"). Live-log: these burned all 6 tool steps."""
    clean = re.sub(r"[^a-z0-9' ]", " ", (text or "").lower())
    clean = re.sub(r"\s+", " ", clean).strip()
    if clean in _VAGUE_REPLIES:
        return True
    return len(clean.split()) <= 2 and clean in _VAGUE_REPLIES


def _is_profile_login(low: str) -> bool:
    """'login with the first profile' — also common Whisper garbles
    ('first preferred', 'first two profiles')."""
    return bool(
        re.search(r"first\s+(?:\w+\s+)?(?:profiles?|preferred|preference)\b", low)
        and re.search(r"(login|log in|sign in)", low)
    )


class Orchestrator:
    def __init__(self, memory, registry, router: ProviderRouter,
                 blueprint: Blueprint | None = None, on_event: EventFn | None = None) -> None:
        self.memory = memory
        self.registry = registry
        self.router = router
        self.blueprint = blueprint or Blueprint()
        self.on_event = on_event or (lambda kind, payload: None)
        self._epoch = 0
        self._lock = threading.Lock()
        self.cancel_event = threading.Event()
        self.on_sentence: Callable[[str], None] | None = None  # streaming TTS hook
        # Phase 7 macro crystallization (best-effort; see skills.py).
        try:
            from .skills import MacroRecorder

            self._macro_recorder = MacroRecorder(memory)
        except Exception:
            self._macro_recorder = None
        # Background fact extraction (OpenJarvis MemoryService pattern):
        # durable facts distilled by Qwen AFTER the turn, never on-path.
        self._fact_service = None
        try:
            from .fact_extract import FactExtractionService

            self._fact_service = FactExtractionService(memory, router)
            self._fact_service.start()
        except Exception:
            self._fact_service = None

    # -- events ---------------------------------------------------------
    def _state(self, state: str) -> None:
        self.on_event("state", state)

    def _log(self, text: str) -> None:
        self.on_event("log", text)

    # -- main entry -------------------------------------------------------
    def run(self, text: str, session: str = "cli") -> str:
        with self._lock:
            self._epoch += 1
            my_epoch = self._epoch
        self.cancel_event.clear()
        user_text = strip_wake(text)
        if not user_text:
            return ""
        memory = self.memory
        user_msg_id = memory.add_message(session, "user", user_text)
        self._log(f"You: {user_text}")

        # Multi-command sequencing FIRST ("open X and then play Y,
        # then tell me the time"): split, execute each deterministic
        # part in order, report honestly per step.
        reply = self._multi_command_path(user_text, session, my_epoch)
        # Deterministic intent routing (OpenJarvis pattern):
        # open/play/close/stop/brief/routine never reach the LLM.
        if reply is None:
            reply = self._intent_path(user_text, session, my_epoch)
        if reply is None:
            reply = self._fast_path(user_text, session, my_epoch)
        if reply is None:
            try:
                reply = self._llm_loop(user_text, session, my_epoch)
            except ProviderUnavailable as exc:
                reply = f"I couldn't reach any model right now. {exc}"
            except Exception as exc:  # noqa: BLE001 - honest failure, never crash the loop
                reply = f"Something went wrong while answering: {exc}"

        if my_epoch != self._epoch:
            memory.delete_message(user_msg_id)  # no orphan user turns
            return ""  # superseded by a newer turn
        memory.add_message(session, "assistant", reply)
        self._index_semantic(session, user_text, "user", user_msg_id)
        self._index_semantic(session, reply, "assistant", None)
        # Background fact extraction (never blocks the reply).
        if self._fact_service is not None:
            try:
                self._fact_service.submit(user_text, reply)
            except Exception:
                pass
        self._state("IDLE")
        self.on_event("reply", reply)
        return reply

    # -- Phase 4 semantic memory (best-effort, never blocks a turn) -------
    def _index_semantic(self, session: str, content: str, role: str,
                        message_id: int | None) -> None:
        if not getattr(self.memory, "_semantic_enabled", True):
            return
        if not content or len(content.strip()) < 4:
            return

        def _work() -> None:
            try:
                from .ipc import get_default_client

                get_default_client().call("memory_engine", "store", {
                    "content": content[:4000],
                    "session_id": session,
                    "category": "knowledge",
                    "daemon_source": "orchestrator",
                    "message_id": message_id,
                    "extra": {"role": role},
                })
            except Exception:
                pass  # Qdrant down: SQLite remains authoritative

        threading.Thread(target=_work, daemon=True).start()

    def _semantic_context(self, session: str, query: str) -> str:
        """Top semantic hits for this question, as a system-prompt block.
        Empty string when memory is disabled/down or no hits.

        Skipped entirely for greetings/short social turns (no recall
        value, pure latency) and strictly time-boxed: semantic recall
        must never stall answering (live 39s turn 2026-12-28)."""
        low = (query or "").strip().lower()
        words = low.split()
        # Social/greeting turns have zero recall value — skip regardless
        # of length ("Hi there, can you hear me?" is 6 words and was
        # stalling 16s on embeddings, measured live).
        _social = (
            "hi there", "hello", "hey there", "can you hear", "how are you",
            "good morning", "good evening", "good afternoon", "thank you",
            "thanks", "bye", "goodbye",
        )
        if any(p in low for p in _social):
            return ""
        if len(words) < 4:
            return ""
        # Vague/short conversational turns ("tell me something") have
        # no recall value either — semantic search there cost 6s live.
        try:
            if _is_vague_reply(query):
                return ""
        except Exception:
            pass
        try:
            import concurrent.futures

            from .ipc import get_default_client

            def _search():
                return get_default_client().call("memory_engine", "search", {
                    "query": query, "session_id": session, "limit": 4,
                })

            # Hard time-box WITHOUT joining the worker on timeout:
            # ThreadPoolExecutor.__exit__ waits for the stuck embed,
            # silently defeating the budget (measured live: 6s).
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                future = ex.submit(_search)
                result = future.result(timeout=3.0)
            finally:
                ex.shutdown(wait=False)
            hits = result.get("hits") or []
        except Exception:
            return ""
        if not hits:
            return ""
        lines = "\n".join(f"- {h.get('snippet', '')}" for h in hits if h.get("snippet"))
        return f"\n\nRelevant long-term memories (semantic recall):\n{lines}" if lines else ""

    # -- deterministic intent routing (OpenJarvis pattern) -----------------
    def _multi_command_path(self, user_text: str, session: str, epoch: int) -> str | None:
        """'open youtube and then play tamil songs, then tell me the time'.

        Splits on sequence markers, classifies each part independently,
        executes deterministic parts in order. Conversational parts go
        to the LLM once with full context. Returns None when the text
        is a single command (normal routing handles it)."""
        try:
            from .intents import split_multi_command
        except Exception:
            return None
        parts = split_multi_command(user_text)
        if len(parts) < 2:
            return None
        results: list[str] = []
        conversational: list[str] = []
        for part in parts:
            if epoch != self._epoch or self.cancel_event.is_set():
                return ""
            handled = self._intent_path(part, session, epoch)
            if handled is None:
                handled = self._fast_path(part, session, epoch)
            if handled is None:
                conversational.append(part)
            else:
                results.append(handled.strip())
        if not results and not conversational:
            return None
        if conversational:
            try:
                extra = self._llm_loop(" ".join(conversational), session, epoch)
                if extra:
                    results.append(extra.strip())
            except Exception:
                pass
        return " ".join(r for r in results if r).strip() or None

    def _intent_path(self, user_text: str, session: str, epoch: int) -> str | None:
        """Execute a classified intent directly. None = conversational,
        fall through to fast paths / LLM. Verified launches: open_app
        results are checked (window/process truth), never assumed."""
        try:
            from .intents import classify_intent
        except Exception:
            return None
        intent = classify_intent(user_text)
        if intent.kind == "chat":
            return None
        if intent.kind == "routine":
            routine = intent.extras.get("routine") or {}
            result = self._run_tool("add_routine", routine, session, epoch)
            clean = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", result).strip()
            return clean[0].upper() + clean[1:] if clean else result
        if intent.kind == "brief":
            return self._run_tool("morning_briefing", {}, session, epoch)
        if intent.kind == "recall":
            return self._last_conversation_reply(session)
        if intent.kind == "search":
            return self._search_reply(intent, session, epoch)
        if intent.kind == "stop_music":
            return self._run_tool("stop_music", {}, session, epoch)
        if intent.kind == "observe_screen":
            result = self._run_tool("observe_screen", {}, session, epoch)
            clean = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", result or "").strip()
            return clean if clean else "I couldn't check the screen right now."
        if intent.kind == "read_screen":
            result = self._run_tool("read_screen", {}, session, epoch)
            clean = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", result or "").strip()
            # Spoken screen text must stay short — full OCR is long.
            text = clean
            if len(text) > 700:
                text = text[:700].rsplit(" ", 1)[0] + "…"
            return text if text else "I couldn't read any text on the screen."
        if intent.kind == "describe_screen":
            result = self._run_tool("describe_screen", {}, session, epoch)
            clean = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", result or "").strip()
            return clean if clean else "I can't describe the screen right now."
        if intent.kind == "list_running":
            result = self._run_tool("list_windows", {}, session, epoch)
            clean = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", result or "").strip()
            lines = [l.strip("- ").strip() for l in clean.splitlines() if l.strip()]
            if not lines:
                return "No application windows are visible right now."
            joined = "; ".join(lines[:12])
            return f"Running now: {joined}." + (f" And {len(lines) - 12} more." if len(lines) > 12 else "")
        if intent.kind == "close" and intent.app:
            return self._run_tool("close_app", {"name": intent.app}, session, epoch)
        if intent.kind == "play" and intent.query:
            return self._run_tool("play_song", {"query": intent.query}, session, epoch)
        if intent.kind == "open" and intent.app:
            opened = self._run_tool("open_app", {"name": intent.app}, session, epoch)
            also = intent.extras.get("also_play")
            if also:
                played = self._run_tool("play_song", {"query": also}, session, epoch)
                return f"{opened} {played}".strip()
            return opened
        return None

    def _search_reply(self, intent, session: str, epoch: int) -> str:
        """Execute a search intent. YouTube -> open results page in the
        default browser; web -> Bing results summarized (English
        titles, like news). Empty topic asks once — never guesses."""
        from urllib.parse import quote_plus

        topic = (intent.query or "").strip()
        source = (intent.extras or {}).get("source")
        if intent.extras.get("needs_topic") or not topic:
            return "What should I search for, my lord?"
        if source == "youtube":
            url = "https://www.youtube.com/results?search_query=" + quote_plus(topic)
            # Reuse the verified browser-direct open path.
            opened = self._run_tool("open_app", {"name": url}, session, epoch)
            clean = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", opened or "").strip()
            return f"Searching YouTube for {topic}. {clean}".strip()
        result = self._run_tool("web_search", {"query": topic}, session, epoch)
        return _news_reply(result, topic)

    # -- deterministic fast paths -----------------------------------------
    def _last_conversation_reply(self, session: str) -> str:
        """Answer 'do you know our last conversation?' from REAL stored
        turns (cross-session) — never from the LLM's current window,
        which just says 'we just started' (live bug 2026-12-22)."""
        try:
            # Latest real exchange before this launch (gap-anchored in
            # Memory.previous_conversation), junk-filtered below.
            turns = self.memory.previous_conversation(session, limit=30)
        except Exception:
            turns = []
        user_turns = [t for t in turns if t.get("role") == "user"]
        # Junk that must never be replayed as "our conversation":
        # mock/demo replies, engine errors, clock answers, empty rows,
        # and profanity-only test shouts. Summarize topics instead of
        # reading raw transcript lines back (felt sick / robotic).
        _junk = (
            "mock reply", "demo mode", "couldn't reach any model",
            "all providers unavailable", "i couldn't reach", "winerror",
            "done: ", "unverified:", "failed:",
            "calculate 12", "hello there",  # test-suite probes in old history
        )

        def _is_junk(content: str) -> bool:
            low = (content or "").lower().strip()
            if not low or len(low) < 4:
                return True
            if any(j in low for j in _junk):
                return True
            if re.fullmatch(r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday)[,\s].*", low):
                return True  # bare clock answer
            if "fuck" in low or "shit" in low:
                return True  # profanity tests are not conversation topics
            return False

        user_turns = [t for t in user_turns if not _is_junk(t.get("content", ""))]
        if not user_turns:
            return ("I don't have an earlier conversation saved yet, my lord. "
                    "Everything we discussed just now is remembered from here on.")
        # Human summary: topics + at most 3 real user lines, paraphrased
        # short. Never dump raw transcript (that read like a robot log).
        lines = []
        for t in user_turns[-3:]:
            text = (t.get("content") or "").strip().replace("\n", " ")
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) > 110:
                text = text[:110] + "…"
            if text:
                lines.append(text.rstrip("."))
        topics = []
        seen = set()
        # Topics from the SAME recent real lines we quote (not ancient
        # history) so the summary never contradicts the quotes.
        for t in user_turns[-3:]:
            low = (t.get("content") or "").lower()
            for key in ("anime", "hacking", "song", "music", "youtube", "chrome",
                        "firefox", "time", "news", "game", "emulator", "code"):
                if key in low and key not in seen:
                    seen.add(key)
                    topics.append(key)
        topic_text = f" You asked about {', '.join(topics)}." if topics else ""
        if lines:
            joined = "; ".join(f'"{line}"' for line in lines)
            return ("Yes, my lord, I remember. Last time we talked about "
                    + (", ".join(topics) if topics else "a few things") + ". "
                    + f"You asked: {joined}.")
        return "Yes, my lord, I remember our last conversation." + topic_text

    def _fast_path(self, text: str, session: str, epoch: int) -> str | None:
        low = text.lower().strip()
        clean_low = re.sub(r"[.!?]+$", "", low).strip()
        # instant social answers — never wait on the LLM for these
        if re.fullmatch(r"(hi|hello|hey|hi 02|hello 02|hey 02)", clean_low):
            when = self._run_tool("get_current_time", {}, session, epoch)
            when = re.sub(r"^(done|unverified|failed):\s*", "", when).strip()
            # Never address by name (user preference) — always my lord.
            greeting = "Hello, my lord."
            return f"{greeting} It is {when}." if when else greeting
        # Capability checks get ONE short line, never a lecture
        # (live: 'Can you able to search?' produced a 10s+ monologue
        # the user had to interrupt with 'keep it simple').
        # STRICT: the capability verb must be the MAIN verb — sentences
        # merely containing 'can you hear' mid-clause ('I'm developing
        # you, can you hear me properly?') are NOT capability checks.
        _cap = re.match(
            r"^(?:hey 02[,\s]+)?(?:can you|could you|are you able to|you able to|"
            r"can you able to|could you able to)\s+(?:able\s+to\s+)?"
            r"(search|play|open|hear|listen)\b", low)
        if _cap and not re.search(
                r"\b(search for|play\s+(?:a|any|some)\b.+?\s+(song|songs|music)"
                r"|open\s+(?:my|the|youtube|chrome|firefox))\b", low):
            verb = _cap.group(1)
            if verb == "search":
                return "Yes, my lord, I can search. Just tell me what to find."
            if verb in ("play", "hear", "listen"):
                return "Yes, my lord, I can play songs. Just tell me which one."
            return "Yes, my lord, I can do that. Tell me what you need."
        if "who are you" in low or "your name" in low or "what are you" in low:
            return ("I am 02.")
        if clean_low.startswith(("thank you", "thanks")):
            return "Anytime, boss."
        if clean_low in ("bye", "goodbye", "bye 02", "goodbye 02"):
            return "Goodbye, boss. Standing by."
        # Phase 5: morning briefing on demand ("brief me", "good morning")
        if re.search(r"\b(brief me|morning briefing|good morning|daily briefing)\b", low):
            return self._run_tool("morning_briefing", {}, session, epoch)
        # Phase 5: routine scheduling by voice ("every day at 7 ...",
        # "in 10 minutes remind me ...", "every monday at 9 ...")
        from .scheduler import parse_routine_command

        routine = parse_routine_command(low)
        if routine is not None:
            result = self._run_tool("add_routine", routine, session, epoch)
            clean = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", result).strip()
            return clean[0].upper() + clean[1:] if clean else result
        if re.search(r"\b(list|show|what are my)\s+routines?\b", low) or low.strip() in (
                "list routines", "my routines"):
            return self._run_tool("list_routines", {}, session, epoch)
        # Last-conversation recall: deterministic from stored turns.
        # STRICT pattern (must name conversation/chat/talk + recall verb)
        # — loose 'last time we' matched follow-ups like "Other than
        # that, is there anything else?" and looped the same recall.
        if re.search(r"\b(last|previous|past|earlier)\s+(conversation|chat|talk|discussion)\b", low) \
                and any(w in low for w in ("know", "remember", "recall", "what", "about", "tell", "think")):
            return self._last_conversation_reply(session)
        # time/date in natural phrasings: "what is your time now",
        # "how is the time", "what is the date today" — never hit the LLM.
        if "date" in low or ("time" in low and any(
                w in low for w in ("what", "how", "current", "now", "tell"))):
            return self._run_tool("get_current_time", {}, session, epoch)
        calc_expr = _calc_expression(low)
        if calc_expr:
            return self._run_tool("calculator", {"expression": calc_expr}, session, epoch)
        web_q = _web_query(low)
        if web_q:
            result = self._run_tool("web_search", {"query": web_q}, session, epoch)
            return _news_reply(result, web_q)
        if re.search(r"\b(what time|current time|date and time)\b", low):
            return self._run_tool("get_current_time", {}, session, epoch)
        if "platform" in low or "which os" in low or "operating system" in low:
            return self._run_tool("get_platform_info", {}, session, epoch)
        if low.strip() in ("stop music", "stop song", "stop the music", "stop playing") \
                or low.startswith("stop music") or low.startswith("stop the music"):
            return self._run_tool("stop_music", {}, session, epoch)
        # Open BEFORE play: "Open YouTube in my browser and play some
        # songs" must open the app/site, not hijack into play_song
        # (live bug: every open+play phrasing became a music search tab).
        open_name = _open_target(low)
        if open_name:
            # Strip trailing "… and play …" / "in my browser" so the
            # target resolves cleanly ("youtube in my browser and play
            # some songs" -> "youtube").
            target = re.sub(
                r"\s+(and\s+play|in\s+(my|the)\s+browser|in\s+browser).*$",
                "", open_name).strip()
            # If the user ALSO asked to play music, open first, then play.
            song_query = _play_song_query(low)
            opened = self._run_tool(
                "open_app", {"name": target or open_name}, session, epoch)
            if song_query:
                played = self._run_tool(
                    "play_song", {"query": song_query}, session, epoch)
                return f"{opened} {played}".strip()
            return opened
        song_query = _play_song_query(low)
        if song_query:
            return self._run_tool("play_song", {"query": song_query}, session, epoch)
        if "first profile" in low and ("login" in low or "sign in" in low or "profile" in low):
            return self._run_tool("login_first_profile", {}, session, epoch)
        if _is_profile_login(low):
            return self._run_tool("login_first_profile", {}, session, epoch)
        close_name = _close_target(low)
        if close_name:
            if close_name in ("window", "this window", "it", "that"):
                return "Tell me which app to close, like: close Chrome."
            if close_name in ("tab", "this tab", "current tab", "chrome tab"):
                self._run_tool("focus_window", {"title": "chrome"}, session, epoch)
                return self._run_tool("press_key", {"keys": "ctrl+w"}, session, epoch)
            return self._run_tool("close_app", {"name": close_name}, session, epoch)
        return None

    # -- LLM tool loop ------------------------------------------------------
    def _llm_loop(self, user_text: str, session: str, epoch: int) -> str:
        self._state("THINKING")
        history = self.memory.recent(session, limit=6)
        # Active prompt skills (invoked by name in the user text).
        skill_block = ""
        try:
            from .skills import discover_skills, skill_prompt_block

            _known = {t.name for t in self.registry.tools}
            _clean, _rej = discover_skills(known_tools=_known)
            for _sk in _clean:
                if _sk.kind == "prompt" and _sk.name.lower() in user_text.lower():
                    skill_block += skill_prompt_block(_sk)
        except Exception:
            skill_block = ""
        # Personal persona (Path-B 'training': inventory facts + style).
        try:
            from .personal import PERSONA_BLOCK

            _persona = PERSONA_BLOCK
        except Exception:
            _persona = ""
        system_content = (self.blueprint.system_prompt + "\n\n"
                          + self.memory.facts_prompt_block()
                          + _persona
                          + self._semantic_context(session, user_text)
                          + skill_block)
        messages: list[dict] = [
            {"role": "system", "content": system_content},
        ]
        messages.extend(history[:-1])  # recent() already ends with current user msg
        messages.append({"role": "user", "content": user_text})
        # Vague/short replies ("whatever it is", "okay", "yeah") must be
        # answered conversationally — never sent into the tool loop where
        # the model guesses actions and burns all steps (live-log loop).
        if _is_vague_reply(user_text):
            try:
                from .providers import strip_tool_markup

                resp = self.router.chat(messages, [], user_text=user_text, think=False)
                vague = strip_tool_markup(resp.content or "")
            except Exception:  # noqa: BLE001 - fall back to a canned line
                vague = ""
            if vague:
                if self.on_sentence:
                    from .voice import chunk_sentences

                    for sent in chunk_sentences(vague):
                        self.on_sentence(sent)
                return vague
            return "Got it. What would you like me to do?"
        tools = self.registry.definitions(short=True, query=user_text, limit=8)
        called: set[tuple[str, str]] = set()
        stream_buffer = ""

        from .providers import MarkupStreamFilter, strip_tool_markup

        _markup_filter = MarkupStreamFilter()

        def _on_delta(delta: str) -> None:
            nonlocal stream_buffer
            # Streaming-safe: holds back partial '<tool...' fragments so
            # split tokens can never reassemble into spoken markup
            # (OpenJarvis boundary-sanitization pattern).
            delta = _markup_filter.feed(delta or "")
            if not delta:
                return
            stream_buffer += delta
            sentences, stream_buffer = extract_complete_sentences(stream_buffer)
            if self.on_sentence:
                for sent in sentences:
                    clean = strip_tool_markup(sent)
                    if clean:
                        self.on_sentence(clean)

        for _step in range(self.blueprint.parameters.get("max_steps", 6) or 6):
            if epoch != self._epoch or self.cancel_event.is_set():
                return ""
            # Voice/streaming turns: no-think (reasoning stall measured at
            # ~25s with empty content; answers in ~0.3s). Tool rounds keep
            # default thinking; the empty-content retry below backstops it.
            if self.on_sentence:
                response = self.router.chat_stream(
                    messages, tools, user_text=user_text, on_delta=_on_delta,
                    think=False)
            else:
                response = self.router.chat(
                    messages, tools, user_text=user_text, think=False)
            # Empty-name tool calls (Qwen glitch: {"name": "", ...}) are
            # NOT tool calls — executing them burns all 6 steps on
            # 'Unknown tool' (live: 'I want you to tell me.' -> 10s+ stall).
            _real_calls = [
                c for c in (response.tool_calls or [])
                if ((c.get("function") or {}).get("name") or "").strip()
            ]
            if not _real_calls:
                from .providers import strip_tool_markup

                content = strip_tool_markup(response.content or "")
                if not content.strip():
                    # Bonsai sometimes returns empty content when tool
                    # schemas are attached — one retry without tools, with
                    # thinking off (validated: answer in ~0.3s instead of
                    # a silent 25s chain-of-thought stall).
                    retry = self.router.chat(
                        [messages[0], {"role": "user", "content": user_text}], [],
                        think=False)
                    content = strip_tool_markup(retry.content or "")
                    if self.on_sentence and content.strip():
                        from .voice import chunk_sentences

                        for sent in chunk_sentences(content):
                            self.on_sentence(sent)
                        stream_buffer = ""
                # Flush any held-back partial markup fragment, then tail.
                _flushed = _markup_filter.flush()
                if _flushed:
                    stream_buffer += _flushed
                if self.on_sentence and stream_buffer.strip():
                    tail = strip_tool_markup(stream_buffer.strip())
                    if tail:
                        self.on_sentence(tail)
                    stream_buffer = ""
                if not content.strip():
                    return "I heard you, but I could not form an answer. Please ask again."
                return content
            self._state("WORKING")
            messages.append({
                "role": "assistant", "content": response.content or None,
                "tool_calls": _real_calls,
            })
            for call in _real_calls:
                if epoch != self._epoch or self.cancel_event.is_set():
                    return ""
                fn = call.get("function", {})
                name = fn.get("name", "")
                args = fn.get("arguments", {}) or {}
                key = (name, str(sorted(args.items())))
                if key in called:
                    result_text = f"failed: '{name}' already called with same arguments in this turn."
                else:
                    called.add(key)
                    result_text = self._run_tool(name, args, session, epoch, announce=True)
                messages.append({
                    "role": "tool", "tool_call_id": call.get("id", ""),
                    "content": result_text,
                })
            self._state("THINKING")
        # Steps exhausted: answer plainly from the conversation instead
        # of erroring out (the tool loop was guessing on vague input).
        try:
            from .providers import strip_tool_markup

            final = self.router.chat(messages, [], user_text=user_text, think=False)
            content = strip_tool_markup(final.content or "")
        except Exception:  # noqa: BLE001
            content = ""
        if content:
            if self.on_sentence:
                from .voice import chunk_sentences

                for sent in chunk_sentences(content):
                    self.on_sentence(sent)
            return content
        return "I tried a few things but got stuck. Could you tell me exactly what you'd like?"

    def _run_tool(self, name: str, args: dict, session: str, epoch: int, announce: bool = False) -> str:
        if not (name or "").strip():
            return "failed: empty tool name (model glitch ignored)"
        self._log(f"02: calling tool > {name}({args})")
        self.on_event("tool", name)
        result = self.registry.execute_result(name, args, session=session)
        self._log(f"[{name}] {result}")
        # Phase 7: failure memory + macro observation (best-effort).
        try:
            text = str(result)
            if text.lower().startswith("failed"):
                self.memory.log_failure(name, str(args)[:300], text[:300])
            else:
                recorder = getattr(self, "_macro_recorder", None)
                if recorder is not None:
                    recorder.observe(name, dict(args or {}))
        except Exception:
            pass
        if epoch != self._epoch:
            return ""
        return str(result)
