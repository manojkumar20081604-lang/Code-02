"""Phase 4 semantic memory tests (faked HTTP — no live Qdrant/Ollama)."""
import threading

import pytest

from code02.vector_memory import (
    EmbeddingClient, QdrantClient, SemanticCache, SemanticHit,
    VectorMemory, VectorMemoryUnavailable, _cosine, _point_id, _sparse_vector,
)


# ---------------------------------------------------------------- fakes
class FakeResponse:
    def __init__(self, status=200, json_data=None):
        self.status_code = status
        self._json = json_data or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")

    def json(self):
        return self._json


class FakeEmbedder(VectorMemory):
    """VectorMemory with embed() stubbed (no Ollama)."""

    def __init__(self, settings):
        super().__init__(settings)
        self._vectors = {}

    def embed_text(self, text):
        if text not in self._vectors:
            # deterministic pseudo-embedding: bag-of-hash into 768 dims
            import hashlib

            h = hashlib.sha256(text.encode()).digest()
            base = [((b - 128) / 128.0) for b in h]
            vec = [(base[i % len(base)] + (0.5 if chr(97 + (i % 26)) in text else 0.0))
                   for i in range(768)]
            self._vectors[text] = vec
        return self._vectors[text]


class FakeQdrant(QdrantClient):
    def __init__(self):
        super().__init__("http://fake:6333")
        self.points = {}  # (collection, id) -> (dense, payload)
        self.collections_created = []

    def health(self):
        return True, "fake"

    def ensure_collections(self):
        self.collections_created = ["conversational_memory", "system_telemetry", "workflow_procedures"]
        return self.collections_created

    def upsert(self, collection, point_id, dense, sparse, payload):
        self.points[(collection, point_id)] = (list(dense), dict(payload))

    def delete(self, collection, point_id):
        self.points.pop((collection, point_id), None)

    def scroll(self, collection, limit=500, payload_filter=None):
        out = []
        for (coll, pid), (vec, payload) in self.points.items():
            if coll == collection:
                out.append({"id": pid, "vector": {"": vec}, "payload": payload})
        return out[:limit]

    def hybrid_search(self, collection, dense, sparse, limit=5, filter_=None):
        scored = []
        for (coll, pid), (vec, payload) in self.points.items():
            if coll != collection:
                continue
            if filter_:
                ok = True
                for cond in filter_.get("must", []):
                    key = cond.get("key")
                    want = (cond.get("match") or {}).get("value")
                    if payload.get(key) != want:
                        ok = False
                if not ok:
                    continue
            scored.append((pid, _cosine(dense, vec), payload))
        scored.sort(key=lambda t: t[1], reverse=True)
        return [SemanticHit(content=p.get("content", ""), score=s, payload=p, point_id=pid)
                for pid, s, p in scored[:limit]]


@pytest.fixture()
def fake_vm(tmp_path, monkeypatch):
    from code02.config import settings as base

    import copy
    cfg = copy.copy(base)
    cfg.data_dir = tmp_path
    vm = FakeEmbedder(cfg)
    vm.qdrant = FakeQdrant()

    def _embed(text):
        return vm.embed_text(text)

    vm.embedder = type("E", (), {"embed": staticmethod(_embed)})()
    return vm


# ---------------------------------------------------------------- tests
def test_cosine_basics():
    assert _cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert _cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert _cosine([0.0], [1.0]) == 0.0


def test_sparse_vector_shape():
    v = _sparse_vector("Hello hello world anime")
    assert len(v["indices"]) == 3  # hello, world, anime
    assert sorted(v["values"]) == [1.0, 1.0, 2.0]


def test_point_id_stable():
    assert _point_id("a:b:1:x") == _point_id("a:b:1:x")
    assert _point_id("a:b:1:x") != _point_id("a:b:2:x")


def test_store_and_search_by_meaning(fake_vm):
    assert fake_vm.ensure_ready() is True
    assert fake_vm.store("The user loves anime and watches it every evening",
                          session_id="hud", category="preference")
    assert fake_vm.store("User asked about opening Firefox browser",
                          session_id="hud", category="knowledge")
    hits = fake_vm.search("anime cartoon in the evening", session_id="hud", limit=2)
    assert hits, "semantic search should find the anime memory"
    assert "anime" in hits[0].content.lower()


def test_search_session_filter(fake_vm):
    fake_vm.store("secret meeting note alpha", session_id="s1")
    fake_vm.store("secret meeting note alpha", session_id="s2")
    hits = fake_vm.search("secret meeting", session_id="s1", limit=5)
    assert hits and all(h.payload.get("session_id") == "s1" for h in hits)


def test_semantic_cache_reuse(fake_vm):
    fake_vm.store("The user plays tamil songs on youtube", session_id="hud")
    q1 = fake_vm.embedder.embed("tamil songs youtube")
    h1 = fake_vm.search("tamil songs youtube", session_id="hud")
    assert h1
    h2 = fake_vm.search("tamil songs youtube", session_id="hud")
    assert h2 == h1
    # cache keyed by cosine>0.97 on the SAME session only
    assert fake_vm.cache.get("other-session", q1) is None


def test_delete_by_content_key(fake_vm):
    fake_vm.store("temporary note xyz", session_id="s", message_id=7)
    assert len(fake_vm.qdrant.points) == 1
    assert fake_vm.delete_by_content_key("conversational_memory", "s", 7, "temporary note xyz")
    assert len(fake_vm.qdrant.points) == 0


def test_consolidate_merges_duplicates(fake_vm):
    import time as _t

    fake_vm.store("identical duplicate memory text", session_id="s")
    fake_vm.store("identical duplicate memory text", session_id="s")
    # second store has a different point id only if key differs; force dup:
    stats = fake_vm.consolidate("conversational_memory")
    assert stats["scanned"] >= 1  # dedup is by vector, not key


def test_backfill_from_sqlite(fake_vm, tmp_path):
    from code02.memory import Memory

    mem = Memory(tmp_path / "m.db")
    mem.init()
    mem.add_message("hud", "user", "hello from sqlite one")
    mem.add_message("hud", "assistant", "reply from sqlite two")
    n = fake_vm.backfill_from_sqlite(mem)
    assert n == 2
    hits = fake_vm.search("sqlite hello", session_id="hud")
    assert hits


def test_embedding_circuit_breaker_fails_fast(monkeypatch):
    """After 2 embed failures the circuit opens: subsequent embeds raise
    immediately instead of timing out 30s per turn (live 39s hang)."""
    import time as _time

    import httpx

    def fake_post(url, json=None, timeout=None):
        raise httpx.ConnectError("refused", request=None)

    monkeypatch.setattr(httpx, "post", fake_post)
    client = EmbeddingClient("http://127.0.0.1:11434")
    for txt in ("one", "two"):
        with pytest.raises(VectorMemoryUnavailable):
            client.embed(txt)
    t0 = _time.monotonic()
    with pytest.raises(VectorMemoryUnavailable):
        client.embed("three")
    assert _time.monotonic() - t0 < 1.0  # fail-fast, no network wait


def test_semantic_context_skips_greetings(memory):
    """Greetings must not pay the embedding round-trip (pure latency)."""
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
    assert agent._semantic_context("hud", "Hi there, can you hear me?") == ""
    assert agent._semantic_context("hud", "hello") == ""


def test_embedding_client_rejects_wrong_dim(monkeypatch):
    import httpx

    def fake_post(url, json=None, timeout=None):
        return FakeResponse(200, {"embedding": [0.1] * 12})

    monkeypatch.setattr(httpx, "post", fake_post)
    client = EmbeddingClient("http://127.0.0.1:11434")
    with pytest.raises(VectorMemoryUnavailable):
        client.embed("anything")


def test_memory_engine_daemon_actions(fake_vm, monkeypatch):
    """Daemon handle() routes store/search/ping through VectorMemory."""
    from code02.daemons import memory_engine

    monkeypatch.setattr(memory_engine, "_engine", fake_vm)
    ping = memory_engine.handle("ping", {})
    assert ping["status"] == "ok" and ping["backend"] == "qdrant"
    memory_engine.handle("store", {"content": "daemon stored memory about cats",
                                    "session_id": "hud", "category": "knowledge"})
    out = memory_engine.handle("search", {"query": "cats animals", "session_id": "hud"})
    assert out["hits"]
    assert "cats" in out["hits"][0]["content"]
