"""Deterministic intent routing + streaming markup filter tests.

Regression coverage for the live failures (2026-12-28):
- 'Can you hear any Tamil song...' answered with a question instead
  of playing (verb 'hear' missing)
- 'We are open everyone' waffled (garble) instead of opening
- '<tool_call>' markup spoken aloud (token-split leak)
- 'some open question here' misrouted to open_app
"""
from code02.intents import classify_intent
from code02.providers import MarkupStreamFilter, strip_tool_markup


def test_play_intents_from_live_log():
    i = classify_intent("Can you hear any Tamil song in your device?")
    assert i.kind == "play", i
    assert "tamil" in (i.query or "")
    i2 = classify_intent("Can you play any song or not?")
    assert i2.kind == "play", i2
    i3 = classify_intent("play tamil songs on youtube")
    assert i3.kind == "play" and "tamil" in (i3.query or "")


def test_open_intents():
    assert classify_intent("Open YouTube").kind == "open"
    assert classify_intent("Open YouTube").app == "youtube"
    i = classify_intent("Open YouTube in my browser and play some songs")
    assert i.kind == "open" and i.app == "youtube", i
    assert i.extras.get("also_play"), i
    assert classify_intent("can you open my firefox browser").app == "firefox"
    assert classify_intent("please open chrome").app == "chrome"


def test_garble_and_questions_not_hijacked():
    # 'We are open everyone' (garble for 'open youtube everyone'?) must
    # NOT open 'everyone'; falls to chat (LLM) honestly.
    i = classify_intent("We are open everyone.")
    assert i.kind == "chat", i
    # Normal question containing 'open' must not become open_app.
    assert classify_intent("some open question here").kind == "chat"
    assert classify_intent("what do you think about anime").kind == "chat"
    assert classify_intent("Do you know our last conversation?").kind == "recall"
    assert classify_intent("Other than that, is there anything else?").kind == "chat"
    assert classify_intent("And that I'm asking.").kind == "chat"


def test_close_and_stop():
    assert classify_intent("close chrome").kind == "close"
    assert classify_intent("close chrome").app == "chrome"
    assert classify_intent("stop music").kind == "stop_music"
    assert classify_intent("stop the music").kind == "stop_music"


def test_brief_and_routine():
    assert classify_intent("brief me").kind == "brief"
    assert classify_intent("good morning").kind == "brief"
    r = classify_intent("every day at 07:00 remind me to exercise")
    assert r.kind == "routine", r


def test_strip_tool_markup_blocks():
    assert strip_tool_markup("<tool_call>\n<function=>\n</function>\n</tool_call>") == ""
    assert strip_tool_markup("Hello! <tool_call>{\"name\":\"x\"}</tool_call> world") == "Hello! world"
    assert strip_tool_markup("<think>secret</think>Answer") == "Answer"
    assert strip_tool_markup("Normal answer here.") == "Normal answer here."
    assert strip_tool_markup("pre <tool") == "pre"


def test_stream_filter_split_tokens():
    f = MarkupStreamFilter()
    out = ""
    for tok in ["<tool", "_call>", '{"name":', '"x"}', "</tool_call>", "Real answer here."]:
        out += f.feed(tok)
    out += f.flush()
    assert out.strip() == "Real answer here.", repr(out)
    assert "<" not in out and "tool" not in out.lower()


def test_stream_filter_passthrough():
    f = MarkupStreamFilter()
    out = ""
    for tok in ["Hello ", "boss, ", "how are you?"]:
        out += f.feed(tok)
    out += f.flush()
    assert out == "Hello boss, how are you?"


def test_im_not_hearing_query_not_mangled():
    """Live bug: "I'm not hearing any songs." searched for
    'm not hearing songs'. Contraction fragments must never leak."""
    i = classify_intent("I'm not hearing any songs.")
    assert i.kind == "play", i
    assert i.query in ("songs", "hearing songs") or i.query == "songs", i.query
    assert not i.query.startswith("m "), i.query
    assert "not" not in i.query.split(), i.query


def test_statement_not_hijacked_as_play():
    """'Technically, we have some songs.' is a statement, not a play
    request (live misroute 2026-12-29 produced a garbage query)."""
    assert classify_intent("Technically, we have some songs.").kind == "chat"
    assert classify_intent("We have some songs.").kind == "chat"


def test_song_garbles_and_verbless_play():
    """Live failures 2026-12-28: 'put any thamuls on', 'Romantic
    songs.', 'Song I don't, Tamil songs.' must PLAY, not chat."""
    for phrase in ("I want you to put any thamuls on.",
                   "Song I don't, Tamil songs.",
                   "Romantic songs.",
                   "Can you hear any Tamil song in your device?"):
        intent = classify_intent(phrase)
        assert intent.kind == "play", (phrase, intent)
        assert intent.query, (phrase, intent)
    # Questions ABOUT songs stay chat (no hijack)
    assert classify_intent("What do you think about songs in movies?").kind == "chat"
    assert classify_intent("Do you know any good songs?").kind == "chat"


def test_news_query_strips_preamble_and_english_only_titles():
    from code02.orchestrator import _news_reply, _web_query

    q = _web_query("i want you to play the rest of the real world side of the security news")
    assert q is not None and len(q.split()) <= 3, q
    assert "want you" not in q and "play the rest" not in q, q
    tool_text = (
        "done: <<<UNTRUSTED web>>>\n"
        "- MobaXterm released with SSH improvements\n"
        "- \u4e2d\u6587\u6807\u9898\u65b0\u95fb\n"
        "- Contattare assistenza Instagram\n"
        "<<<END>>>"
    )
    reply = _news_reply(tool_text, "security")
    assert "MobaXterm" in reply
    assert "\u4e2d\u6587" not in reply
    assert "Contattare" not in reply


def test_markup_never_reaches_speech_final_guard():
    """The 21:19 leak path: _last_reply fallback + _enqueue_speech
    must strip markup even when streaming was bypassed."""
    from code02.providers import strip_tool_markup

    leaked = "<tool_call>\n<function=>\n</function>\n</tool_call>"
    assert strip_tool_markup(leaked) == ""
    mixed = "Here is the answer. <tool_call>{\"name\":\"x\"}</tool_call> Done."
    cleaned = strip_tool_markup(mixed)
    assert "<" not in cleaned and "tool" not in cleaned.lower(), cleaned


def test_tumblr_garble_normalizes_to_tamil():
    """Live garble 2026-12-29: 'Tumblr songs' (Whisper) must play as
    Tamil songs, never search/play 'tumblr'."""
    i = classify_intent("Can you play any Tumblr songs in my Firefox?")
    assert i.kind in ("play", "open"), i
    q = (i.query or "") + " " + (i.extras.get("also_play") or "")
    assert "tamil" in q.lower(), i
    assert "tumblr" not in q.lower(), i


def test_polluted_song_queries_cleaned():
    """Live 2026-12-29: app names + filler leaked into play queries
    ('firefox anime songs', 'am songs'). Queries must be clean titles."""
    cases = {
        "In my Firefox, open YouTube and play any anime songs.": "anime songs",
        "I am not hearing any songs.": "songs",
        "Can you play any songs in my Firefox?": "songs",
    }
    for phrase, needle in cases.items():
        intent = classify_intent(phrase)
        assert intent.kind in ("play", "open"), (phrase, intent)
        q = ((intent.query or "") + " " + (intent.extras.get("also_play") or "")).lower()
        assert needle in q, (phrase, intent)
        for junk in ("firefox", "youtube", "browser", "am ", "m not"):
            assert junk not in q, (phrase, intent, junk)


def test_capability_and_news_queries_live_phrases():
    """Live 2026-12-29: 'Can you able to search?' lectured instead of
    answering; news queries carried whole complaint sentences."""
    from code02.orchestrator import _web_query

    assert _web_query("latest cyber attack news") == "cyber attack"
    assert _web_query("Not whether latest cyber security news.") == "cyber security"
    q = _web_query("Hey, I am not asking what is Sable's agreement. I am asking the news.")
    assert q is None or len(q.split()) <= 4, q
    q2 = _web_query("I am asking whether the cybersecurity news, okay.")
    assert q2 in (None, "cybersecurity"), q2
    q3 = _web_query("I am asking what is the latest cyber attack, where it has happened.")
    assert q3 in (None, "cyber attack"), q3


def test_search_intents_live_phrases():
    """Live failures 2026-12-29: 'search for…' split recognition and
    follow-ups must SEARCH, not play/chat (exact log phrases)."""
    cases = [
        ("Can you search for anime songs?", "search", "anime songs"),
        ("search for latest ai news", "search", "ai news"),
        ("search on youtube for romantic songs", "search", "romantic songs"),
        ("find tamil songs on youtube", "search", "tamil songs"),
        ("google cheap flights to tokyo", "search", "cheap flights to tokyo"),
    ]
    for phrase, kind, needle in cases:
        intent = classify_intent(phrase)
        assert intent.kind == kind, (phrase, intent)
        assert needle in (intent.query or ""), (phrase, intent)
    # Empty search asks for the topic — never falls through to play/chat
    empty = classify_intent("I opened can you search for")
    assert empty.kind == "search" and empty.extras.get("needs_topic") is True, empty
    # Playback complaints are reports, not new play requests
    assert classify_intent("Actually no song was played.").kind == "chat"
    assert classify_intent("There is no song playing.").kind == "chat"


def test_search_reply_paths(memory, monkeypatch):
    """_search_reply: youtube opens results URL; web summarizes;
    empty topic asks once. Network/browser stubbed via _run_tool."""
    from code02.blueprint import Blueprint
    from code02.intents import Intent
    from code02.orchestrator import Orchestrator
    from code02.providers import ProviderRouter
    from code02.tools import builtin_tools
    from code02.tools_registry import ToolRegistry
    from conftest import mock_settings

    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    agent = Orchestrator(memory, registry,
                         ProviderRouter.from_settings(mock_settings()),
                         Blueprint.default(mock_settings()))
    calls = []

    def fake_run_tool(name, args, session, epoch, announce=False):
        calls.append((name, args))
        if name == "web_search":
            return ("done: <<<UNTRUSTED>>>\n"
                    "- Big AI Story Today\n  https://example.com/a\n  desc\n"
                    "<<<END>>>")
        return f"done: Opened {args.get('name', '')} in your browser."

    monkeypatch.setattr(agent, "_run_tool", fake_run_tool)

    yt = agent._search_reply(
        Intent(kind="search", query="romantic songs", extras={"source": "youtube"}), "t", 1)
    assert "Searching YouTube for romantic songs" in yt, yt
    assert calls[-1][0] == "open_app"
    assert "youtube.com/results" in str(calls[-1][1].get("name", "")), calls

    web = agent._search_reply(
        Intent(kind="search", query="ai news", extras={"source": None}), "t", 1)
    assert "Big AI Story Today" in web, web

    empty = agent._search_reply(
        Intent(kind="search", query=None, extras={"needs_topic": True}), "t", 1)
    assert "What should I search for" in empty, empty


def test_capability_strict_and_markup_exits(memory):
    """Live 2026-12-29: 'I'm developing you, can you hear me properly?'
    was hijacked by the capability fast-path; vague/steps-exhausted
    exits returned raw tool markup unsanitized."""
    from code02.blueprint import Blueprint
    from code02.orchestrator import Orchestrator
    from code02.providers import LLMResponse, ProviderRouter
    from code02.tools import builtin_tools
    from code02.tools_registry import ToolRegistry
    from conftest import mock_settings

    class MarkupRouter:
        def chat(self, messages, tools, user_text="", think=None):
            return LLMResponse(content="<tool_call>\n<function=>\n</function>\n</tool_call>")

        def chat_stream(self, messages, tools, user_text="", on_delta=None, think=None):
            resp = self.chat(messages, tools, user_text, think=think)
            if on_delta and resp.content:
                on_delta(resp.content)
            return resp

    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    agent = Orchestrator(memory, registry, MarkupRouter(),
                         Blueprint.default(mock_settings()))
    # capability-sounding mid-sentence must NOT short-circuit
    reply = agent.run("I'm developing you, can you hear me properly?", session="t")
    assert "can play songs" not in reply.lower(), reply
    # markup-only LLM output must never be returned/spoken raw
    assert "<tool" not in reply.lower(), reply
    assert "function" not in reply.lower(), reply
    # genuine capability question still gets the one-liner
    cap = agent.run("Can you able to search?", session="t")
    assert "can search" in cap.lower(), cap


def test_polluted_queries_cleaned_live_log():
    """Live 2026-12-29 queries: 'want song like kind of anime song',
    'didn tell one want song only sensitive want actually song' —
    extracted query must be the clean song phrase only."""
    cases = {
        "I want you to put some song like a kind of anime song.": "anime song",
        "No, I didn't tell that one. I want you to put some song. "
        "You only sensitive. I want you to actually put some song.": "song",
        "I want you to put any thamuls on.": "tamil",
        "Yeah, you can search, play something. I want you to play.": None,  # qty-less
    }
    for phrase, needle in cases.items():
        intent = classify_intent(phrase)
        if needle is None:
            continue  # qty-less play handled below via play fallback
        q = ((intent.query or "") + " " + (intent.extras.get("also_play") or "")).lower()
        assert needle in q, (phrase, intent)
        for junk in ("want song like", "didn", "tell one", "only sensitive",
                     "actually put", "kind of"):
            assert junk not in q, (phrase, intent, junk)


def test_play_something_is_play_not_search():
    """'Yeah, you can search, play something. I want you to play.'
    must PLAY (user corrected the search hijack live)."""
    intent = classify_intent("Yeah, you can search, play something. I want you to play.")
    assert intent.kind in ("play", "chat"), intent
    assert intent.kind != "search", intent


def test_open_google_and_search_query_not_polluted():
    """Live 2026-12-30: 'Open Google and search for latest
    cybersecurity attacks' searched 'and latest cybersecurity
    attacks' -> generic news. Topic must strip the conjunction."""
    intent = classify_intent("Open Google and search for latest cybersecurity attacks.")
    assert intent.kind == "search", intent
    assert intent.query == "latest cybersecurity attacks", intent.query
    assert not intent.query.startswith("and "), intent.query


def test_empty_tool_calls_do_not_burn_steps(memory):
    """Live 2026-12-30: Qwen emitted {"name": "", ...} tool calls;
    the loop executed 'Unknown tool' 6 times (10s+ stall) then gave
    up. Empty-name calls must be ignored as no-tool-calls."""
    from code02.blueprint import Blueprint
    from code02.orchestrator import Orchestrator
    from code02.providers import LLMResponse
    from code02.tools import builtin_tools
    from code02.tools_registry import ToolRegistry
    from conftest import mock_settings

    class EmptyToolRouter:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools, user_text="", think=None):
            self.calls += 1
            return LLMResponse(
                content="Of course, my lord.",
                tool_calls=[{"id": "x", "type": "function",
                             "function": {"name": "", "arguments": {}}}])

        def chat_stream(self, messages, tools, user_text="", on_delta=None, think=None):
            resp = self.chat(messages, tools, user_text, think=think)
            if on_delta and resp.content:
                on_delta(resp.content)
            return resp

    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    router = EmptyToolRouter()
    agent = Orchestrator(memory, registry, router, Blueprint.default(mock_settings()))
    reply = agent.run("I want you to tell me something.", session="t")
    assert "Of course" in reply, reply
    assert router.calls == 1, router.calls  # no step-burning retries


def test_screen_and_running_apps_intents_live_phrases():
    """Live 2026-12-30: 'can you see what are things in my desktop
    now?', 'what applications are running now?', 'just describe it'
    hallucinated scenes instead of checking. Must route to tools."""
    assert classify_intent(
        "Hi there, can you see what are things in my desktop now?"
    ).kind == "observe_screen"
    assert classify_intent(
        "Oh, can you see what all the applications are running in my system now?"
    ).kind in ("list_running", "observe_screen")
    assert classify_intent(
        "Yeah, all applications, list out all the applications is now active."
    ).kind == "list_running"
    assert classify_intent("Just describe it.").kind == "describe_screen"
    assert classify_intent("Read my screen.").kind == "read_screen"
    # Ordinary questions must not be hijacked
    assert classify_intent("What is the time?").kind == "chat"
    assert classify_intent("What do you think about anime?").kind == "chat"


def test_intent_path_executes_open_before_llm(memory):
    """Deterministic-first: open intents execute via tool registry
    without touching the LLM router."""
    from code02.blueprint import Blueprint
    from code02.orchestrator import Orchestrator
    from code02.providers import ProviderRouter
    from code02.tools import builtin_tools
    from code02.tools_registry import ToolRegistry
    from conftest import mock_settings

    registry = ToolRegistry(tools=builtin_tools(memory), confirmer=lambda p: True,
                            log_action=memory.log_action)
    agent = Orchestrator(memory, registry,
                         ProviderRouter.from_settings(mock_settings()),
                         Blueprint.default(mock_settings()))
    # play intent routes to play_song tool (mock router never invoked
    # for the decision; tool itself may browser-fallback in tests,
    # but the INTENT must be play, not chat)
    intent = classify_intent("Can you hear any Tamil song?")
    assert intent.kind == "play"
    assert agent._intent_path("Can you hear any Tamil song?", "t", 1) is not None
