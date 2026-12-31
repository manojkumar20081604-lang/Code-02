"""Background fact extraction tests (stubbed router, no live LLM)."""
import threading
import time

from code02.fact_extract import FactExtractor, FactExtractionService, _parse_facts
from code02.providers import LLMResponse


class StubRouter:
    def __init__(self, content):
        self.content = content
        self.calls = 0

    def chat(self, messages, tools, user_text="", think=None):
        self.calls += 1
        return LLMResponse(content=self.content)


def test_parse_facts_json_objects():
    out = _parse_facts('[{"key":"name","value":"Manoj"},{"key":"likes","value":"tamil songs"}]')
    assert out == [("name", "Manoj"), ("likes", "tamil songs")]


def test_parse_facts_empty_and_garbage():
    assert _parse_facts("[]") == []
    assert _parse_facts("no json here") == []
    assert _parse_facts("") == []
    assert _parse_facts("<tool_call>broken") == []


def test_extractor_never_raises():
    class Boom:
        def chat(self, *a, **kw):
            raise RuntimeError("down")

    assert FactExtractor(Boom()).extract("my name is Manoj and I love anime") == []


def test_service_stores_facts_in_background(tmp_path):
    from code02.memory import Memory

    mem = Memory(tmp_path / "f.db")
    mem.init()
    router = StubRouter('[{"key":"name","value":"Manoj Kumar"}]')
    svc = FactExtractionService(mem, router)
    svc.start()
    try:
        svc.submit("My name is Manoj Kumar, I am an engineer", "Nice to meet you!")
        deadline = time.time() + 5
        while time.time() < deadline and not mem.list_facts():
            time.sleep(0.05)
        assert mem.list_facts().get("name") == "Manoj Kumar"
    finally:
        svc.stop()
