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
# Whisper garbles of 'tamil' / 'songs' measured live (2026-12-28/29).
_SONG_GARBLES = {"thamuls": "tamil songs", "thamul": "tamil", "tamels": "tamil songs",
                 "tumblr": "tamil", "thumbles": "tamil songs", "thumbles": "tamil songs",
                 "samgs": "songs", "sang": "song", "songsong": "songs"}
_SONG_STOP = {
    "i", "m", "am", "is", "are", "was", "were", "told", "you", "play",
    "player", "say", "sing", "hear", "hearing", "listen", "put", "open",
    "a", "any", "some", "on", "youtube", "for", "me", "the", "please",
    "can", "could", "to", "in", "it", "that", "this", "your", "d",
    "device", "and", "then", "with", "my", "browser", "not", "no", "dont",
    "don", "cant", "really", "just", "answer", "question", "im", "able",
    # Command filler inside the anchor span (live queries):
    # 'want song like kind of anime song',
    # 'song only sensitive want actually song'
    "want", "wants", "like", "kind", "of", "only", "sensitive", "actually",
    "didn", "didnt", "tell", "one", "youre", "something", "anything",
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


_SEARCH_FILLER = {
    "search", "find", "look", "up", "for", "me", "please", "can", "you",
    "the", "a", "an", "any", "some", "show", "tell", "give", "get", "on",
    "in", "about", "web", "google", "internet", "online",
}
_SEARCH_SOURCES = ("youtube", "google", "bing", "web", "internet", "online")


def _search_request(low: str) -> Intent | None:
    """Deterministic web/YouTube search extraction.

    Handles explicit forms and the live split-recognition failure:
    - 'search for anime songs'
    - 'search on youtube for romantic songs'
    - 'find tamil songs on youtube'
    - 'google latest ai news'
    - 'I opened can you search for' (+ follow-up handled by caller/chat)

    Returns kind='search' even when the topic is empty
    (extras['needs_topic']=True) so the orchestrator asks ONE clarifying
    question instead of falling through to a play/chat misroute.
    Complaints ('no song playing', 'not hearing any songs') are NOT
    searches — they are handled by the play path / chat elsewhere.
    """
    text = _norm(low)
    # Complaints about playback are not search requests.
    if re.search(r"\b(no|not|never|isn t|isnt|can t|cant|can not|cannot)\b[^.]{0,40}\b(song|songs|music|playing|play)\b", text) \
            and not re.search(r"\b(search|find|look up|google)\b", text):
        return None
    # Dual phrasing 'you can search, play something. i want you to
    # play': the PLAY clause wins (live hijack: searched the web for
    # 'play something i want to play' instead of playing).
    if re.search(r"\bplay\s+(something|anything|some\s+song|a\s+song)\b", text) \
            and re.search(r"\b(i want you to play|put\s+(?:some|a|any))\b", text):
        return None

    source = None
    for cand in _SEARCH_SOURCES:
        if re.search(rf"\b{cand}\b", text):
            source = cand
            break

    m = re.search(
        r"\b(?:search|find|look\s+up|google|browse)\b\s*"
        r"(?:(?:on|in|via)\s+(?:youtube|google|bing|the\s+web|web)\s+)?"
        r"(?:for\s+)?(.+)$",
        text,
    )
    has_search_verb = bool(m)
    # 'search youtube for X' / 'search in youtube for X'
    m2 = re.search(r"\bsearch\s+(?:on\s+|in\s+)?(?:youtube|google|bing)\s+for\s+(.+)$", text)
    if m2:
        topic = m2.group(1).strip()
        return Intent(kind="search", query=topic or None, raw=text,
                      extras={"source": source or "youtube", "needs_topic": not bool(topic)})
    if not has_search_verb:
        # 'X on youtube' search-shaped only with a find/search verb;
        # bare 'play X on youtube' is handled by play below.
        return None

    topic = (m.group(1) if m else "").strip()
    # Strip source words from the topic tail.
    topic = re.sub(r"\b(?:on|in)\s+(?:youtube|google|bing|the\s+web|web)\s*$", "", topic).strip()
    # Leading conjunctions/filler from compound phrasing must not leak
    # into the query ('open google and search for latest cyber attacks'
    # -> 'latest cyber attacks', not 'and latest cyber attacks').
    topic = re.sub(r"^(?:and\s+|then\s+|for\s+|about\s+|the\s+|a\s+|an\s+)+", "", topic).strip()
    # Drop a leading 'and' left by source consumption ('google and ...').
    topic = re.sub(r"^and\s+", "", topic).strip()
    words = [w for w in re.findall(r"[a-z0-9']+", topic) if w not in _SEARCH_FILLER]
    topic = " ".join(words).strip()
    return Intent(
        kind="search",
        query=topic or None,
        raw=text,
        extras={"source": source, "needs_topic": not bool(topic)},
    )


def _song_query(low: str) -> str | None:
    """Extract a playable query from song phrasing, or None.

    Verb is OPTIONAL when the utterance is song-shaped: bare mentions
    ('Romantic songs.', 'Song I don't, Tamil songs.', 'put any thamuls
    on') are play requests in context — asking back felt broken live.

    Never hijacks complaints/statements about playback failure:
    'no song playing', 'actually no song was played',
    'there is no song playing' are reports, not new play requests."""
    # Garble normalization first ('thamuls' -> 'tamil songs').
    for garble, canon in _SONG_GARBLES.items():
        low = re.sub(rf"\b{garble}\b", canon, low)
    # Playback complaints/reports are not new requests:
    # 'no song was played', 'there is no song playing',
    # 'actually no song was played'. (Bare 'i'm not hearing any
    # songs' IS a retry request and still plays via has_verb below,
    # with the cleaned query 'songs'.)
    if re.search(r"\b(no|never)\s+(song|songs|music)\s+(was|is|were)\b", low) \
            or re.search(r"\bthere is no\b.*\b(song|songs|music|playing)\b", low) \
            or re.search(r"\bactually no\b", low):
        return None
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
    # Extract the SONG PHRASE itself, dropping every command-filler
    # word around it (live queries were 'want song like kind of anime
    # song' / 'didn tell one want song only sensitive...'). Keep the
    # span from the first song-ish word (genre/title) to the last
    # song/music word, minus stopwords.
    low = low.replace("'", " ")
    for _app in ("youtube", "firefox", "chrome", "spotify", "browser"):
        low = re.sub(rf"\b{_app}\b", " ", low)
    tokens = re.findall(r"[a-z0-9]+", low)
    # Anchor span: first..last token that is song-ish or a known genre word.
    _genre = {"tamil", "romantic", "anime", "love", "sad", "melody", "beats",
              "hindi", "telugu", "malayalam", "kannada", "english", "old",
              "new", "latest", "best", "top", "hit", "hits"}
    anchor_idx = [i for i, w in enumerate(tokens)
                  if w in _SONG_WORDS or w in _genre]
    if anchor_idx:
        span = tokens[anchor_idx[0]: anchor_idx[-1] + 1]
    else:
        span = tokens
    words = [w for w in span if w not in _SONG_STOP]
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


def split_multi_command(text: str) -> list[str]:
    """Split 'open X and then play Y, then tell me the time' into
    ordered sub-commands (DEWARAJ/Avinash multi-command pattern).

    Only splits on explicit sequence markers (and then / then / after
    that / followed by / and play) — ordinary 'and' inside titles is
    untouched. Returns [text] when no split applies."""
    low = (text or "").strip()
    if not low:
        return []
    parts = re.split(r"\s+(?:and\s+then|then|after\s+that|followed\s+by)\s+", low, flags=re.I)
    if len(parts) == 1:
        # 'open youtube and play songs' pattern
        m = re.search(r"^(.+?)\s+and\s+(play\s+.+)$", low, flags=re.I)
        if m:
            return [m.group(1).strip(), m.group(2).strip()]
        return [low]
    return [p.strip(" ,") for p in parts if p.strip(" ,")]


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

    # --- screen / running-apps observation (before search/play):
    # 'can you see what are things in my desktop now',
    # 'what apps are running now', 'just describe it' (after a screen
    # question). Without this, Qwen hallucinates a scene description
    # instead of checking (live log 2026-12-30).
    if re.search(r"\b(screen|desktop|display)\b", low) and \
            re.search(r"\b(see|look|show|read|describe|what|which|tell)\b", low):
        # 'read my screen' explicitly wants OCR text; generic 'see what
        # is on my desktop' wants windows + text.
        if re.search(r"\bread\b", low):
            return Intent(kind="read_screen", raw=raw)
        return Intent(kind="observe_screen", raw=raw)
    if re.search(r"\b(applications?|apps?|programs?)\b", low) and \
            re.search(r"\b(running|active|open|now|currently|list)\b", low):
        return Intent(kind="list_running", raw=raw)
    if re.search(r"\bjust describe it\b", low) or re.search(r"\bdescribe (it|what you see|the screen)\b", low):
        return Intent(kind="describe_screen", raw=raw)

    # --- search (before play/open: 'search for anime songs' must
    # search, not play; 'search youtube for X' opens YouTube search) ---
    search_intent = _search_request(low)
    if search_intent is not None:
        return search_intent

    # --- news questions (fallback AFTER explicit search):
    # 'when did the last cyber attack happen?', 'what happened in the
    # news today'. Must SEARCH — answering from memory hallucinates
    # (live: 'happened just moments ago' + invented emulator story).
    if re.search(r"\b(news|headlines|latest)\b", low) and \
            re.search(r"\b(when|what|where|happened|attack|today|latest|recent)\b", low):
        topic = low
        topic = re.sub(r"^(?:.*?)(?:when did|what is|what was|where did|"
                       r"tell me about|i am asking)\s+", "", topic)
        topic = re.sub(r"\b(the\s+)?(last|latest|recent|current)\b", " ", topic)
        topic = re.sub(r"\b(happen|happened|occur|occurred)\b.*$", "", topic)
        topic = re.sub(r"\b(news|headlines)\b", " ", topic)
        topic = re.sub(r"\b(when|what|where|did|does|is|was|were|the|a|an)\b", " ", topic)
        topic = re.sub(r"\s+", " ", topic).strip(" ,")
        return Intent(kind="search", query=topic or None, raw=raw,
                      extras={"source": None, "needs_topic": not bool(topic),
                              "news": True})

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
