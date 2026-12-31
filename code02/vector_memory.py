"""Phase 4 semantic memory: Qdrant-backed vector layer (user spec).

SQLite (`memory.py`) stays the exact/factual store. This module is the
*semantic* layer: every stored message/fact is embedded (nomic-embed-
text via Ollama, 768-dim) and indexed in Qdrant with a BM25-style
sparse companion for hybrid RRF search. Recall by *meaning*: "what
did we discuss about that cartoon?" finds the anime conversation.

Design rules (from spec + modelscope lessons):
- Graceful degradation: Qdrant/Ollama down -> Memory falls back to
  SQLite keyword search. Nothing here ever crashes a turn.
- Payload indexes are created BEFORE any ingestion.
- Consolidation: cosine >0.92 duplicates merge (keep newest),
  low-decay stale points prune. Background thread, opt-in.
- Semantic cache: repeated near-identical RECALL queries in a session
  return the cached ranking (time/news excluded — they're live data).
- Snapshots go to data/snapshots/ via Qdrant's snapshot API.

Collections (spec §3): conversational_memory (messages+facts),
system_telemetry (actions), workflow_procedures (Phase 5 macros).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

COLLECTIONS = ("conversational_memory", "system_telemetry", "workflow_procedures")
DENSE_DIM = 768
EMBED_MODEL = "nomic-embed-text"

# BM25-ish sparse tokenizer: lowercase alphanumeric words, len>=2.
_SPARSE_RE = re.compile(r"[a-z0-9][a-z0-9']+|[a-z0-9]")


def _sparse_tokens(text: str) -> list[str]:
    return [t for t in _SPARSE_RE.findall((text or "").lower()) if len(t) >= 2]


def _sparse_vector(text: str) -> dict:
    counts = Counter(_sparse_tokens(text))
    return {
        "indices": [abs(hash(t)) % 2_000_003 for t in counts],  # deterministic-ish bucket
        "values": [float(counts[t]) for t in counts],
    }


def _point_id(key: str) -> str:
    """Stable Qdrant point id (uuid-format) from a content key."""
    return str(uuid.UUID(hashlib.md5(key.encode("utf-8")).hexdigest()))


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na > 0 and nb > 0 else 0.0


@dataclass
class SemanticHit:
    content: str
    score: float
    payload: dict = field(default_factory=dict)
    point_id: str = ""

    def snippet(self, chars: int = 240) -> str:
        text = self.content
        return text if len(text) <= chars else text[:chars] + "…"


class VectorMemoryUnavailable(RuntimeError):
    pass


class EmbeddingClient:
    """nomic-embed-text via Ollama /api/embeddings (with a tiny cache).

    Latency guards (live hang 2026-12-28: every turn waited 30s+ for a
    timed-out embed while the CPU was saturated):
    - short read timeout (6s) — semantic recall must never stall a turn
    - circuit breaker: after 2 consecutive failures, fail fast for 60s
      (SQLite/keyword memory takes over) instead of timing out per turn
    """

    def __init__(self, host: str, model: str = EMBED_MODEL, timeout: float = 6.0) -> None:
        self.host = host.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._cache: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._fail_count = 0
        self._circuit_open_until = 0.0

    def embed(self, text: str) -> list[float]:
        key = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                return hit
            if time.monotonic() < self._circuit_open_until:
                raise VectorMemoryUnavailable("embeddings circuit open (recent failures; failing fast)")
        try:
            try:
                resp = httpx.post(
                    f"{self.host}/api/embeddings",
                    json={"model": self.model, "prompt": text},
                    timeout=self.timeout,
                )
                resp.raise_for_status()
            except httpx.TimeoutException:
                # Cold model load can exceed 6s under CPU load (measured
                # 11.3s first embed, then 2.2s warm). One patient retry
                # absorbs the load; stead-state turns stay fast.
                resp = httpx.post(
                    f"{self.host}/api/embeddings",
                    json={"model": self.model, "prompt": text},
                    timeout=30.0,
                )
                resp.raise_for_status()
            vec = (resp.json() or {}).get("embedding") or []
        except httpx.HTTPError as exc:
            with self._lock:
                self._fail_count += 1
                if self._fail_count >= 2:
                    self._circuit_open_until = time.monotonic() + 60.0
            raise VectorMemoryUnavailable(f"embeddings unreachable: {exc}") from exc
        if len(vec) != DENSE_DIM:
            raise VectorMemoryUnavailable(f"unexpected embedding dim {len(vec)} (want {DENSE_DIM})")
        with self._lock:
            self._fail_count = 0
            self._circuit_open_until = 0.0
            if len(self._cache) > 512:
                self._cache.clear()
            self._cache[key] = vec
        return vec


class QdrantClient:
    """Minimal REST client: collections, upsert, hybrid query, snapshots."""

    def __init__(self, base_url: str = "http://127.0.0.1:6333", timeout: float = 30.0) -> None:
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    # -- health / collections --------------------------------------------
    def health(self) -> tuple[bool, str]:
        try:
            resp = httpx.get(f"{self.base}/", timeout=5.0)
            resp.raise_for_status()
            data = resp.json() or {}
            return True, str(data.get("version", "?"))
        except Exception as exc:  # noqa: BLE001 - health must never raise
            return False, str(exc)

    def ensure_collections(self) -> list[str]:
        created = []
        for name in COLLECTIONS:
            resp = httpx.get(f"{self.base}/collections/{name}", timeout=10.0)
            if resp.status_code == 404:
                body = {
                    "vectors": {
                        "size": DENSE_DIM,
                        "distance": "Cosine",
                        "on_disk": True,
                    },
                    "sparse_vectors": {
                        "sparse": {"index": {"on_disk": True}},
                    },
                    "quantization_config": {
                        "scalar": {"type": "int8", "always_ram": False},
                    },
                    "hnsw_config": {"on_disk": True, "m": 16, "ef_construct": 100},
                }
                put = httpx.put(f"{self.base}/collections/{name}", json=body, timeout=15.0)
                put.raise_for_status()
                created.append(name)
            elif resp.status_code == 200:
                created.append(name)
            else:
                resp.raise_for_status()
        # Payload indexes BEFORE ingestion (spec): keyword + integer ts.
        for name in COLLECTIONS:
            for field_name, schema in (
                ("category", "keyword"),
                ("daemon_source", "keyword"),
                ("session_id", "keyword"),
                ("timestamp", "integer"),
            ):
                httpx.put(
                    f"{self.base}/collections/{name}/index",
                    json={"field_name": field_name, "field_schema": schema},
                    timeout=10.0,
                )
        return created

    # -- upsert / delete ---------------------------------------------------
    def upsert(self, collection: str, point_id: str, dense: list[float],
               sparse: dict, payload: dict) -> None:
        body = {
            "points": [{
                "id": point_id,
                "vector": {"": dense, "sparse": sparse},
                "payload": payload,
            }]
        }
        resp = httpx.put(f"{self.base}/collections/{collection}/points",
                         params={"wait": "true"}, json=body, timeout=self.timeout)
        resp.raise_for_status()

    def delete(self, collection: str, point_id: str) -> None:
        resp = httpx.post(
            f"{self.base}/collections/{collection}/points/delete",
            params={"wait": "true"},
            json={"points": [point_id]},
            timeout=self.timeout,
        )
        resp.raise_for_status()

    def scroll(self, collection: str, limit: int = 500,
               payload_filter: dict | None = None) -> list[dict]:
        body: dict[str, Any] = {"limit": limit, "with_payload": True, "with_vector": True}
        if payload_filter:
            body["filter"] = payload_filter
        resp = httpx.post(f"{self.base}/collections/{collection}/points/scroll",
                          json=body, timeout=self.timeout)
        resp.raise_for_status()
        result = (resp.json() or {}).get("result") or {}
        return result.get("points") or []

    # -- hybrid search -----------------------------------------------------
    def hybrid_search(self, collection: str, dense: list[float], sparse: dict,
                      limit: int = 5, filter_: dict | None = None) -> list[SemanticHit]:
        prefetch: list[dict] = [
            {"query": dense, "using": "", "limit": max(limit * 4, 20)},
            {"query": sparse, "using": "sparse", "limit": max(limit * 4, 20)},
        ]
        if filter_:
            for p in prefetch:
                p["filter"] = filter_
        body = {
            "prefetch": prefetch,
            "query": {"fusion": "rrf"},
            "limit": limit,
            "with_payload": True,
        }
        resp = httpx.post(f"{self.base}/collections/{collection}/points/query",
                          json=body, timeout=self.timeout)
        resp.raise_for_status()
        result = (resp.json() or {}).get("result") or {}
        hits = []
        for point in result.get("points") or []:
            payload = point.get("payload") or {}
            hits.append(SemanticHit(
                content=str(payload.get("content", "")),
                score=float(point.get("score", 0.0)),
                payload=payload,
                point_id=str(point.get("id", "")),
            ))
        return hits

    # -- snapshots ---------------------------------------------------------
    def snapshot(self, collection: str, dest_dir: Path) -> Path | None:
        """Qdrant snapshot for one collection into dest_dir (best effort)."""
        try:
            resp = httpx.post(f"{self.base}/collections/{collection}/snapshots",
                              timeout=120.0)
            resp.raise_for_status()
            snap = ((resp.json() or {}).get("result") or {})
            name = snap.get("name") or ""
            if not name:
                return None
            dl = httpx.get(
                f"{self.base}/collections/{collection}/snapshots/{name}",
                timeout=300.0)
            dl.raise_for_status()
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / f"{collection}-{name}"
            dest.write_bytes(dl.content)
            return dest
        except Exception:
            return None


class SemanticCache:
    """In-memory recent-query cache: near-identical recall questions in
    the same session reuse the previous ranking (spec cos>0.97).
    Live queries (time/news) are never routed here by callers."""

    def __init__(self, maxsize: int = 32) -> None:
        self._entries: list[tuple[str, list[float], list[SemanticHit]]] = []
        self._lock = threading.Lock()
        self._maxsize = maxsize

    def get(self, session: str, query_vec: list[float]) -> list[SemanticHit] | None:
        with self._lock:
            for sess, vec, hits in list(self._entries):
                if sess == session and _cosine(vec, query_vec) > 0.97:
                    return hits
        return None

    def put(self, session: str, query_vec: list[float], hits: list[SemanticHit]) -> None:
        with self._lock:
            self._entries.append((session, list(query_vec), list(hits)))
            if len(self._entries) > self._maxsize:
                self._entries = self._entries[-self._maxsize:]


class VectorMemory:
    """Semantic layer over Qdrant. All methods degrade gracefully."""

    def __init__(self, settings) -> None:
        self.settings = settings
        self.qdrant = QdrantClient(getattr(settings, "qdrant_url", "http://127.0.0.1:6333"))
        # Embed model from settings (CODE02_EMBED_MODEL, default nomic-embed-text).
        self.embedder = EmbeddingClient(
            settings.ollama_host,
            model=getattr(settings, "embed_model", EMBED_MODEL))
        self.cache = SemanticCache()
        self._ready = False
        self._collections_ensured = False
        self._ready_lock = threading.Lock()
        self._consolidate_thread: threading.Thread | None = None
        self._stop = threading.Event()

    # -- lifecycle ---------------------------------------------------------
    def ensure_ready(self) -> bool:
        with self._ready_lock:
            if self._ready:
                return True
            ok, _ver = self.qdrant.health()
            if not ok:
                return False
            # Collections/indexes are created ONCE per process — re-PUTting
            # 12 indexes on every turn cost ~6s (measured live).
            if not self._collections_ensured:
                try:
                    self.qdrant.ensure_collections()
                except Exception:
                    return False
                self._collections_ensured = True
            self._ready = True
            return True

    def healthy(self) -> bool:
        return self.qdrant.health()[0]

    # -- store -------------------------------------------------------------
    def store(self, content: str, *, session_id: str = "", category: str = "knowledge",
              daemon_source: str = "frontend", collection: str = "conversational_memory",
              confidence: float = 1.0, decay_weight: float = 1.0,
              message_id: int | None = None, extra: dict | None = None) -> bool:
        """Embed + upsert one memory. False when the stack is down."""
        if not content or not content.strip():
            return False
        if not self.ensure_ready():
            return False
        try:
            dense = self.embedder.embed(content)
        except VectorMemoryUnavailable:
            return False
        payload: dict[str, Any] = {
            "content": content,
            "session_id": session_id,
            "daemon_source": daemon_source,
            "timestamp": int(time.time()),
            "category": category,
            "confidence_score": float(confidence),
            "decay_weight": float(decay_weight),
        }
        if message_id is not None:
            payload["message_id"] = int(message_id)
        if extra:
            payload.update(extra)
        key = f"{collection}:{session_id}:{message_id or ''}:{hashlib.sha256(content.encode()).hexdigest()[:16]}"
        try:
            self.qdrant.upsert(collection, _point_id(key), dense, _sparse_vector(content), payload)
            return True
        except Exception:
            return False

    # -- search ------------------------------------------------------------
    def search(self, query: str, *, session_id: str | None = None, limit: int = 5,
               collection: str = "conversational_memory",
               category: str | None = None) -> list[SemanticHit]:
        if not self.ensure_ready():
            return []
        try:
            dense = self.embedder.embed(query)
        except VectorMemoryUnavailable:
            return []
        if session_id is not None:
            cached = self.cache.get(session_id, dense)
            if cached is not None:
                return cached[:limit]
        filter_: dict | None = None
        conditions = []
        if session_id:
            conditions.append({"key": "session_id", "match": {"value": session_id}})
        if category:
            conditions.append({"key": "category", "match": {"value": category}})
        if conditions:
            filter_ = {"must": conditions}
        try:
            hits = self.qdrant.hybrid_search(
                collection, dense, _sparse_vector(query), limit=limit, filter_=filter_)
        except Exception:
            return []
        if session_id is not None:
            self.cache.put(session_id, dense, hits)
        return hits

    def delete_by_content_key(self, collection: str, session_id: str,
                              message_id: int | None, content: str) -> bool:
        key = f"{collection}:{session_id}:{message_id or ''}:{hashlib.sha256(content.encode()).hexdigest()[:16]}"
        try:
            self.qdrant.delete(collection, _point_id(key))
            return True
        except Exception:
            return False

    # -- consolidation -------------------------------------------------------
    def consolidate(self, collection: str = "conversational_memory") -> dict:
        """Merge cos>0.92 duplicates (keep newest), prune decay<0.05 Depot."""
        stats = {"merged": 0, "pruned": 0, "scanned": 0}
        if not self.ensure_ready():
            return stats
        try:
            points = self.qdrant.scroll(collection, limit=2000)
        except Exception:
            return stats
        stats["scanned"] = len(points)
        vectors: list[tuple[str, list[float], dict]] = []
        for p in points:
            vec = (p.get("vector") or {}).get("") or []
            if len(vec) == DENSE_DIM:
                vectors.append((str(p.get("id", "")), vec, p.get("payload") or {}))
        now = int(time.time())
        remove: list[str] = []
        for i in range(len(vectors)):
            pid_i, vec_i, pay_i = vectors[i]
            # decay pruning: idle >180 days with default weight
            ts = int(pay_i.get("timestamp") or now)
            decay = float(pay_i.get("decay_weight") or 1.0)
            if decay < 0.05 and (now - ts) > 180 * 86400:
                remove.append(pid_i)
                stats["pruned"] += 1
                continue
            for j in range(i + 1, len(vectors)):
                pid_j, vec_j, pay_j = vectors[j]
                if _cosine(vec_i, vec_j) > 0.92:
                    # keep the newer one
                    ts_i = int(pay_i.get("timestamp") or 0)
                    ts_j = int(pay_j.get("timestamp") or 0)
                    drop = pid_j if ts_i >= ts_j else pid_i
                    if drop not in remove:
                        remove.append(drop)
                        stats["merged"] += 1
                    if drop == pid_i:
                        break
        for pid in remove:
            try:
                self.qdrant.delete(collection, pid)
            except Exception:
                pass
        return stats

    def start_consolidation_worker(self, interval_seconds: float = 3600.0) -> None:
        if self._consolidate_thread is not None and self._consolidate_thread.is_alive():
            return

        def _loop() -> None:
            while not self._stop.wait(interval_seconds):
                for coll in COLLECTIONS:
                    try:
                        self.consolidate(coll)
                    except Exception:
                        pass

        self._consolidate_thread = threading.Thread(target=_loop, daemon=True)
        self._consolidate_thread.start()

    def stop(self) -> None:
        self._stop.set()

    # -- snapshots -----------------------------------------------------------
    def snapshot_all(self, dest_dir: Path) -> list[Path]:
        out: list[Path] = []
        for coll in COLLECTIONS:
            got = self.qdrant.snapshot(coll, dest_dir)
            if got is not None:
                out.append(got)
        return out

    # -- backfill from SQLite --------------------------------------------------
    def backfill_from_sqlite(self, memory, session: str | None = None) -> int:
        """Index existing SQLite messages/facts (idempotent point ids)."""
        if not self.ensure_ready():
            return 0
        count = 0
        try:
            with memory._db() as conn:
                rows = conn.execute(
                    "SELECT id, session, role, content FROM messages ORDER BY id"
                ).fetchall()
        except Exception:
            return 0
        for row in rows:
            msg_session = row["session"] if session is None else session
            if self.store(
                row["content"], session_id=msg_session, category="knowledge",
                daemon_source="sqlite-backfill", message_id=int(row["id"]),
                extra={"role": row["role"]},
            ):
                count += 1
        return count
