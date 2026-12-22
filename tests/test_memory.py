from code02.memory import SNIPPET_CHARS


def test_fact_roundtrip_and_forget(memory):
    memory.remember_fact("Name", "Manoj")
    memory.remember_fact("project", "CODE-02")
    facts = memory.list_facts()
    assert facts["name"] == "Manoj"
    assert "name: Manoj" in memory.facts_prompt_block()
    assert memory.forget_fact("name") is True
    assert "name" not in memory.list_facts()
    assert memory.forget_fact("name") is False


def test_fact_upsert(memory):
    memory.remember_fact("city", "Delhi")
    memory.remember_fact("city", "Mumbai")
    assert memory.list_facts() == {"city": "Mumbai"}


def test_snippets_are_short_full_is_exact(memory):
    long_text = "zorblax " + ("word " * 200)
    memory.add_message("s1", "user", long_text)
    snippets = memory.search_snippets("zorblax")
    assert len(snippets) == 1
    assert len(snippets[0]["snippet"]) <= SNIPPET_CHARS + 1
    full = memory.get_message(snippets[0]["id"])
    assert full["content"] == long_text


def test_recent_order_and_clear(memory):
    memory.add_message("s1", "user", "hello")
    memory.add_message("s1", "assistant", "hi there")
    recent = memory.recent("s1")
    assert [m["content"] for m in recent] == ["hello", "hi there"]
    memory.clear_session("s1")
    assert memory.recent("s1") == []


def test_notes_and_action_log(memory):
    note_id = memory.save_note("idea", "build the HUD")
    notes = memory.list_notes()
    assert notes[0]["id"] == note_id and notes[0]["title"] == "idea"
    memory.log_action("s1", "calculator", {"expression": "1+1"}, "done: 2", "done")


def test_delete_message(memory):
    msg_id = memory.add_message("s1", "user", "temporary")
    assert isinstance(msg_id, int) and msg_id > 0
    assert memory.get_message(msg_id)["content"] == "temporary"
    assert memory.delete_message(msg_id) is True
    assert memory.get_message(msg_id) is None
    assert memory.delete_message(msg_id) is False
