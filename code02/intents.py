"""Deterministic voice-intent routing (OpenJarvis-inspired).

Pattern borrowed from OpenJarvis (agents/orchestrator.py function-
calling loop + _stubs.py boundary sanitization): never let free-form
LLM text decide *actions*. Common voice commands (open/play/close/
stop/brief/routine/time/news/calc/greeting/recall) are resolved to
structured intents by pure regex/keyword rules HERE, executed via
tools, and only conversational text reaches the LLM.

This replaces the ad-hoc fast-path cascade in orchestrator.py: one
`classify_intent()` maps transcript -> Intent, with explicit
priorities (OPEN > PLAY when "open ... and play", PLAY for bare
"youtube, play songs", etc.). Pure functions — unit-tested without
mic/LLM/daemons.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Words Whisper commonly garbles for app names (measured live).
_APP_ALIASES = {
    "youtube": "youtube", "utube": "youtube", "u tube": "youtube",
    "chrome": "chrome", "firefox": "firefox", "front box": "firefox",
    "frontbox": "firefox", "notepad": "notepad", "note pad": "notepad",
    "spotify": "spotify", "whatsapp": "whatsapp", "telegram": "telegram",
    "discord": "discord", "steam": "steam", "settings": "settings",
    "calculator": "calculator", "calc": "calculator",
    "explorer": "explorer", "file explorer": "explorer",
    "vscode": "vscode", "vs code": "vscode", "code": "vscode",
    "google": "google", "github": "github",
}

_OPEN_VERBS = ("open", "launch", "start", "run")
_PLAY_VERBS = ("play", "hear", "listen", "put", "sing", "say")
# Verbs that legitimately attach to 'open' phrasing ("open everyone" garble)
_OPEN_NOISE = {"everyone", "everything", "every", "one", "it", "that", "this", "me"}

_SONG_WORDS = ("song", "songs", "music", "melody", "tamil", "beats")
# Whisper garbles of 'tamil' / 'songs' measured live (2026-12-28).
_SONG_GARBLES = {"thamuls": "tamil songs", "thamul": "tamil", "tamels": "tamil songs",
                 "samgs": "songs", "sang": "song", "songsong": "songs"}
_SONG_STOP = {
    "i", "m", "told", "you", "play", "player", "say", "sing", "hear", "hearing",
    "listen", "put", "open", "a", "any", "some", "on", "youtube", "for", "me",
    "the", "please", "can", "to", "in", "it", "that", "this", "your", "d",
    "device", "and", "then", "with", "my", "browser", "not", "no", "dont",
    "don", "cant", "can", "really", "just", "answer", "question", "im",
}


def _norm(text: str) -> str:
    low = (text or "").lower().strip().rstrip(".!?")
    low = re.sub(r"\s+", " ", low)
    return low


def _alias_app(phrase: str) -> str | None:
    """Resolve a phrase to a canonical app/site via aliases + words."""
    low = _norm(phrase)
    if low in _APP_ALIASES:
        return _APP_ALIASES[low]
    for alias, canon in sorted(_APP_ALIASES.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(alias)}\b", low):
            return canon
    return None


@dataclass
class Intent:
    kind: str  # open|play|close|stop_music|brief|routine|time|news|calc|greeting|recall|chat
    app: str | None = None        # canonical app/site for open/close
    query: str | None = None      # song/news/calc payload
    prompt: str | None = None     # routine prompt text
    raw: str = ""
    extras: dict = field(default_factory=dict)


def _song_query(low: str) -> str | None:
    """Extract a playable query from song phrasing, or None.

    Verb is OPTIONAL when the utterance is song-shaped: bare mentions
    ('Romantic songs.', 'Song I don't, Tamil songs.', 'put any thamuls
    on') are play requests in context — asking back felt broken live."""
    # Garble normalization first ('thamuls' -> 'tamil songs').
    for garble, canon in _SONG_GARBLES.items():
        low = re.sub(rf"\b{garble}\b", canon, low)
    if not any(w in low for w in _SONG_WORDS):
        return None
    has_verb = any(v in low for v in _PLAY_VERBS)
    # Verb-less ONLY counts when the utterance is short/song-focused
    # (avoid hijacking 'what do you think about songs in movies?' and
    # statements like 'technically, we have some songs').
    words = low.split()
    song_focused = (
        not has_verb
        and len(words) <= 6
        and not any(w in low for w in ("what", "how", "why", "think", "know", "about",
                                      "technically", "actually", "basically"))
        and not re.search(r"\b(we|i|they|you)\s+(have|got|had)\b", low)
    )
    if not has_verb and not song_focused:
        return None
    # 'play X on youtube' / 'play X in youtube'
    m = re.search(r"\bplay\s+(?:a\s+|some\s+|any\s+)?(.+?)\s+(?:on|in)\s+youtube\b", low)
    if m:
        return m.group(1).strip()
    # Split contractions first ("i'm" -> "i m", "don't" -> "don t") so
    # fragments can't leak into the search query (live: "m not...").
    low = low.replace("'", " ")
    words = [w for w in re.findall(r"[a-z0-9]+", low) if w not in _SONG_STOP]
    joined = " ".join(words).strip()
    joined = re.sub(r"\b[mt]\b", " ", joined)
    joined = re.sub(r"\s+", " ", joined).strip()
    return joined or "songs"


def _open_phrase(low: str) -> tuple[str | None, str | None]:
    """Find an explicit open request. Returns (app, remainder_after_app).

    Handles: 'open youtube', 'can you open my firefox browser and play
    songs', 'open youtube in my browser', 'we are open everyone'
    (garble -> None: 'everyone' is noise, not an app).
    """
    # anchored open at start (classic)
    m = re.match(
        r"^(?:hey 02[,\s]+)?(?:can you\s+|please\s+)?(?:open|launch|start|run)\s+"
        r"(?:my\s+|the\s+)?(.+)$", low)
    candidates: list[str] = []
    if m:
        candidates.append(m.group(1).strip())
    # mid-sentence open
    m2 = re.search(r"\b(?:open|launch|start|run)\s+(?:my\s+|the\s+)?(.+)$", low)
    if m2 and m2.group(1).strip() not in candidates:
        candidates.append(m2.group(1).strip())
    for cand in candidates:
        # Strip trailing connectors: 'youtube in my browser and play songs'
        core = re.sub(r"\s+(?:in|on)\s+(?:my\s+|the\s+)?browser\b.*$", "", cand).strip()
        core = re.sub(r"\s+and\s+(?:play|playing|put).*$", "", core).strip()
        core = core.strip()
        if not core or core.split()[0] in _OPEN_NOISE:
            continue
        app = _alias_app(core)
        if app:
            # remainder = text after the app mention (for combined play)
            return app, cand
        # Unknown explicit target after 'open' at sentence start: keep raw
        # as app so the launcher can fuzzy-resolve / fail honestly.
        if m and cand:
            return cand.split()[0], cand
    return None, None


def classify_intent(text: str) -> Intent:
    """Map a transcript to a deterministic intent. Pure & total:
    unknown/conversational input -> Intent(kind='chat')."""
    raw = text or ""
    low = _norm(raw)

    # --- routine scheduling (delegated parser; needs scheduler) ---
    try:
        from .scheduler import parse_routine_command

        routine = parse_routine_command(low)
    except Exception:
        routine = None
    if routine is not None:
        return Intent(kind="routine", prompt=routine.get("prompt"),
                      query=routine.get("run_at"), raw=raw,
                      extras={"routine": routine})

    # --- morning briefing ---
    if re.search(r"\b(brief me|morning briefing|good morning|daily briefing)\b", low):
        return Intent(kind="brief", raw=raw)

    # --- last-conversation recall (strict) ---
    if re.search(r"\b(last|previous|past|earlier)\s+(conversation|chat|talk|discussion)\b", low) \
            and any(w in low for w in ("know", "remember", "recall", "what", "about", "tell", "think")):
        return Intent(kind="recall", raw=raw)

    # --- stop music (before play/open: 'stop' wins) ---
    if re.search(r"\bstop\s+(the\s+)?(music|song|playing)\b", low) or low in (
            "stop music", "stop song", "stop the music", "stop playing"):
        return Intent(kind="stop_music", raw=raw)

    # --- close (before open/play: 'close chrome' must not open) ---
    m_close = re.search(r"\bclose\s+(?:my\s+|the\s+)?(.+)$", low)
    if m_close and not re.search(r"\b(open|launch)\b", low):
        target = m_close.group(1).strip()
        app = _alias_app(target) or target.split()[0]
        return Intent(kind="close", app=app, raw=raw)

    # --- play (checked BEFORE bare/open hosts: 'play tamil songs on
    # youtube' is PLAY, not open-youtube; explicit 'open youtube and
    # play songs' still opens first via _open_phrase below) ---
    song_q = _song_query(low)
    app, _remainder = _open_phrase(low)
    has_open_verb = bool(re.search(r"\b(open|launch|start|run)\b", low))
    if song_q and not has_open_verb:
        return Intent(kind="play", query=song_q, raw=raw)
    if app is not None:
        intent = Intent(kind="open", app=app, raw=raw)
        if song_q:
            intent.extras["also_play"] = song_q
        return intent

    # --- play ---
    if song_q:
        return Intent(kind="play", query=song_q, raw=raw)

    # --- bare site/app shout: 'youtube' / 'chrome, play songs' ---
    bare = _alias_app(low)
    if bare and len(low.split()) <= 4 and not any(
            w in low for w in ("what", "how", "why", "when", "think", "know")):
        return Intent(kind="open", app=bare, raw=raw)

    return Intent(kind="chat", raw=raw)
