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
