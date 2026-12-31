"""SQLite memory: conversations, core facts, notes, action log.

One store (unlike the old Code-02's three competing ones), with the
modelscope-style tiering at read time:
- L0: search returns short snippets only (cheap context)
- full: get_message() fetches the complete text on demand
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SNIPPET_CHARS = 200


class Memory:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _db(self):
        """Transaction (commit/rollback) + guaranteed close."""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY, session TEXT, role TEXT,
                    content TEXT, ts REAL);
                CREATE TABLE IF NOT EXISTS facts (
                    id INTEGER PRIMARY KEY, key TEXT UNIQUE, value TEXT, ts REAL);
                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY, title TEXT, body TEXT, ts REAL);
                CREATE TABLE IF NOT EXISTS actions (
                    id INTEGER PRIMARY KEY, session TEXT, tool TEXT,
                    arguments TEXT, result TEXT, status TEXT, ts REAL);
                CREATE TABLE IF NOT EXISTS routines (
                    id INTEGER PRIMARY KEY, name TEXT UNIQUE, kind TEXT,
                    prompt TEXT, run_at TEXT, next_run REAL, enabled INTEGER,
                    last_run REAL, created REAL);
                CREATE TABLE IF NOT EXISTS routine_runs (
                    id INTEGER PRIMARY KEY, routine_id INTEGER, ts REAL,
                    status TEXT, detail TEXT);
                CREATE TABLE IF NOT EXISTS proactive_log (
                    id INTEGER PRIMARY KEY, rule TEXT, ts REAL,
                    suggestion TEXT, accepted INTEGER);
                CREATE TABLE IF NOT EXISTS failure_memory (
                    id INTEGER PRIMARY KEY, tool TEXT, args TEXT, error TEXT,
                    ts REAL, reviewed INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS macros (
                    id INTEGER PRIMARY KEY, name TEXT UNIQUE, steps TEXT,
                    uses INTEGER DEFAULT 0, successes INTEGER DEFAULT 0,
                    failures INTEGER DEFAULT 0, created REAL);
                """
            )

    # -- conversations -------------------------------------------------
    def add_message(self, session: str, role: str, content: str) -> int:
        with self._lock, self._db() as conn:
            cur = conn.execute(
                "INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)",
                (session, role, content, time.time()),
            )
            return int(cur.lastrowid)

    def delete_message(self, message_id: int) -> bool:
        with self._lock, self._db() as conn:
            cur = conn.execute("DELETE FROM messages WHERE id=?", (message_id,))
            return cur.rowcount > 0

    def recent(self, session: str, limit: int = 20) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT role, content FROM messages WHERE session=? ORDER BY id DESC LIMIT ?",
                (session, limit),
            ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    # Sessions that are diagnostics/tests, never real conversations.
    _NON_CONVERSATION_SESSIONS = ("smoke-llama", "llama-smoke", "hud-diag", "diag", "test", "arena")

    def previous_conversation(self, current_session: str, limit: int = 12) -> list[dict]:
        """Most recent real turns from BEFORE the current launch.

        Sessions like 'hud' persist across restarts, so 'before this
        session' is meaningless. Instead: find this session's latest
        long idle gap (>10 min between consecutive messages = she was
        closed); turns before the gap are the previous conversation,
        turns after it are this launch. No gap -> the last `limit`
        real turns overall (excluding diag/test sessions)."""
        with self._db() as conn:
            sess_rows = conn.execute(
                "SELECT id, ts FROM messages WHERE session=? ORDER BY id",
                (current_session,),
            ).fetchall()
            cutoff_id = None
            gap_start = None
            for a, b in zip(sess_rows, sess_rows[1:]):
                if (b["ts"] or 0) - (a["ts"] or 0) > 600:
                    gap_start, cutoff_id = a["ts"], b["id"]  # latest gap wins
            if cutoff_id is not None:
                rows = conn.execute(
                    "SELECT role, content, ts, session FROM messages WHERE id < ? "
                    "ORDER BY id DESC LIMIT 200",
                    (cutoff_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT role, content, ts, session FROM messages ORDER BY id DESC LIMIT 200"
                ).fetchall()
        out = []
        for r in rows:  # newest first; keep real conversations only
            sess = (r["session"] or "").lower()
            if sess in self._NON_CONVERSATION_SESSIONS or sess.startswith(("smoke", "diag", "test")):
                continue
            out.append({"role": r["role"], "content": r["content"], "ts": r["ts"]})
            if len(out) >= limit:
                break
        return list(reversed(out))

    def search_snippets(self, query: str, limit: int = 5) -> list[dict]:
        """L0 tier: metadata + short snippets, never full text."""
        words = [w for w in query.lower().split() if len(w) > 2][:6]
        if not words:
            return []
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, role, content, ts FROM messages ORDER BY id DESC LIMIT 500"
            ).fetchall()
        hits = []
        for row in rows:
            text = row["content"].lower()
            if any(w in text for w in words):
                snippet = row["content"]
                if len(snippet) > SNIPPET_CHARS:
                    snippet = snippet[:SNIPPET_CHARS] + "…"
                hits.append({"id": row["id"], "role": row["role"], "snippet": snippet})
            if len(hits) >= limit:
                break
        return hits

    def get_message(self, message_id: int) -> dict | None:
        """Full tier: fetch one complete message by id."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT id, role, content FROM messages WHERE id=?", (message_id,)
            ).fetchone()
        return dict(row) if row else None

    # -- facts ----------------------------------------------------------
    def remember_fact(self, key: str, value: str) -> None:
        with self._lock, self._db() as conn:
            conn.execute(
                "INSERT INTO facts(key, value, ts) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                (key.strip().lower(), value.strip(), time.time()),
            )

    def list_facts(self) -> dict[str, str]:
        with self._db() as conn:
            rows = conn.execute("SELECT key, value FROM facts ORDER BY key").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def facts_prompt_block(self, limit: int = 40) -> str:
        facts = list(self.list_facts().items())[:limit]
        if not facts:
            return "Known facts about the user: (none stored yet)"
        lines = "\n".join(f"- {k}: {v}" for k, v in facts)
        return f"Known facts about the user:\n{lines}"

    def forget_fact(self, key: str) -> bool:
        with self._lock, self._db() as conn:
            cur = conn.execute("DELETE FROM facts WHERE key=?", (key.strip().lower(),))
            return cur.rowcount > 0

    # -- notes ----------------------------------------------------------
    def save_note(self, title: str, body: str) -> int:
        with self._lock, self._db() as conn:
            cur = conn.execute(
                "INSERT INTO notes(title, body, ts) VALUES (?,?,?)",
                (title.strip(), body.strip(), time.time()),
            )
            return int(cur.lastrowid)

    def list_notes(self, limit: int = 20) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, title, body FROM notes ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # -- action log -----------------------------------------------------
    def log_action(self, session: str, tool: str, arguments: dict, result: str, status: str) -> None:
        with self._lock, self._db() as conn:
            conn.execute(
                "INSERT INTO actions(session, tool, arguments, result, status, ts) "
                "VALUES (?,?,?,?,?,?)",
                (session, tool, json.dumps(arguments, default=str)[:2000],
                 result[:2000], status, time.time()),
            )

    def clear_session(self, session: str) -> None:
        with self._lock, self._db() as conn:
            conn.execute("DELETE FROM messages WHERE session=?", (session,))

    # -- routines (Phase 5 scheduler store) ---------------------------------
    def add_routine(self, name: str, kind: str, prompt: str,
                    run_at: str | None = None, next_run: float | None = None,
                    enabled: bool = True) -> int:
        with self._lock, self._db() as conn:
            cur = conn.execute(
                "INSERT OR REPLACE INTO routines(name, kind, prompt, run_at, next_run, enabled, created) "
                "VALUES (?,?,?,?,?,?,?)",
                (name.strip().lower(), kind.strip().lower(), prompt.strip(),
                 run_at, next_run, 1 if enabled else 0, time.time()),
            )
            return int(cur.lastrowid)

    def list_routines(self, enabled_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM routines"
        if enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY COALESCE(next_run, 9e18)"
        with self._db() as conn:
            rows = conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def get_routine(self, name: str) -> dict | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM routines WHERE name=?", (name.strip().lower(),)).fetchone()
        return dict(row) if row else None

    def set_routine_next(self, routine_id: int, next_run: float | None,
                         last_run: float | None = None, enabled: bool | None = None) -> None:
        sets = ["next_run=?"]
        args: list = [next_run]
        if last_run is not None:
            sets.append("last_run=?")
            args.append(last_run)
        if enabled is not None:
            sets.append("enabled=?")
            args.append(1 if enabled else 0)
        args.append(routine_id)
        with self._lock, self._db() as conn:
            conn.execute(f"UPDATE routines SET {', '.join(sets)} WHERE id=?", args)

    def delete_routine(self, name: str) -> bool:
        with self._lock, self._db() as conn:
            cur = conn.execute("DELETE FROM routines WHERE name=?", (name.strip().lower(),))
            return cur.rowcount > 0

    def due_routines(self, now_ts: float) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM routines WHERE enabled=1 AND next_run IS NOT NULL "
                "AND next_run <= ? ORDER BY next_run", (now_ts,)).fetchall()
        return [dict(r) for r in rows]

    def log_routine_run(self, routine_id: int, status: str, detail: str = "") -> None:
        with self._lock, self._db() as conn:
            conn.execute(
                "INSERT INTO routine_runs(routine_id, ts, status, detail) VALUES (?,?,?,?)",
                (routine_id, time.time(), status, detail[:1000]),
            )

    # -- activity / proactive (Phase 5) --------------------------------------
    def last_activity_ts(self) -> float | None:
        with self._db() as conn:
            row = conn.execute("SELECT MAX(ts) AS t FROM messages").fetchone()
        return row["t"] if row and row["t"] is not None else None

    def log_proactive(self, rule: str, suggestion: str, accepted: bool | None = None) -> int:
        with self._lock, self._db() as conn:
            cur = conn.execute(
                "INSERT INTO proactive_log(rule, ts, suggestion, accepted) VALUES (?,?,?,?)",
                (rule, time.time(), suggestion[:500], None if accepted is None else (1 if accepted else 0)),
            )
            return int(cur.lastrowid)

    def proactive_suggested_today(self, rule: str) -> bool:
        import datetime as _dt

        start = _dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self._db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM proactive_log WHERE rule=? AND ts>=?",
                (rule, start)).fetchone()
        return bool(row and row["n"] > 0)

    def tool_frequency(self, days: int = 7) -> dict[str, int]:
        """Tool call counts (actions table) — frequency-based suggestions."""
        cutoff = time.time() - days * 86400
        with self._db() as conn:
            rows = conn.execute(
                "SELECT tool, COUNT(*) AS n FROM actions WHERE ts>=? GROUP BY tool",
                (cutoff,)).fetchall()
        return {r["tool"]: int(r["n"]) for r in rows}

    def favorite_open_target(self) -> str | None:
        """Most frequently opened app name (for habit suggestions)."""
        import re as _re

        with self._db() as conn:
            rows = conn.execute(
                "SELECT arguments FROM actions WHERE tool='open_app' ORDER BY id DESC LIMIT 200"
            ).fetchall()
        counts: dict[str, int] = {}
        for r in rows:
            try:
                name = (json.loads(r["arguments"] or "{}") or {}).get("name", "")
            except Exception:
                continue
            key = _re.sub(r"\s+", " ", str(name).strip().lower())
            if key:
                counts[key] = counts.get(key, 0) + 1
        if not counts:
            return None
        return max(counts.items(), key=lambda kv: kv[1])[0]

    def hour_tool_frequency(self) -> dict[tuple[int, str], int]:
        """(hour24, tool) -> count, for 'you usually open X around now'.

        ts is REAL epoch seconds — must use datetime(ts,'unixepoch',...)
        (bare strftime on a REAL treats it as a Julian day: wrong hour)."""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT CAST(strftime('%H', datetime(ts, 'unixepoch', 'localtime')) AS INTEGER) AS h, "
                "tool, COUNT(*) AS n FROM actions GROUP BY h, tool").fetchall()
        return {(int(r["h"]), r["tool"]): int(r["n"]) for r in rows}

    # -- failure memory (Phase 7) ----------------------------------------------
    def log_failure(self, tool: str, args: str, error: str) -> None:
        with self._lock, self._db() as conn:
            conn.execute(
                "INSERT INTO failure_memory(tool, args, error, ts) VALUES (?,?,?,?)",
                (tool, args[:500], error[:1000], time.time()),
            )

    def recent_failures(self, tool: str | None = None, limit: int = 5) -> list[dict]:
        sql = "SELECT * FROM failure_memory"
        args: tuple = ()
        if tool:
            sql += " WHERE tool=?"
            args = (tool,)
        sql += " ORDER BY id DESC LIMIT ?"
        with self._db() as conn:
            rows = conn.execute(sql, (*args, limit)).fetchall()
        return [dict(r) for r in rows]

    def mark_failures_reviewed(self, ids: list[int]) -> None:
        if not ids:
            return
        with self._lock, self._db() as conn:
            conn.executemany("UPDATE failure_memory SET reviewed=1 WHERE id=?",
                             [(i,) for i in ids])

    # -- macros (Phase 7 record/replay) -----------------------------------------
    def save_macro(self, name: str, steps: list) -> int:
        with self._lock, self._db() as conn:
            cur = conn.execute(
                "INSERT INTO macros(name, steps, created) VALUES (?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET steps=excluded.steps",
                (name.strip().lower(), json.dumps(steps), time.time()),
            )
            return int(cur.lastrowid)

    def get_macro(self, name: str) -> dict | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM macros WHERE name=?", (name.strip().lower(),)).fetchone()
        if not row:
            return None
        out = dict(row)
        try:
            out["steps_list"] = json.loads(out.get("steps") or "[]")
        except Exception:
            out["steps_list"] = []
        return out

    def list_macros(self) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute("SELECT id, name, uses, successes, failures FROM macros ORDER BY name").fetchall()
        return [dict(r) for r in rows]

    def record_macro_use(self, name: str, success: bool) -> None:
        col = "successes" if success else "failures"
        with self._lock, self._db() as conn:
            conn.execute(
                f"UPDATE macros SET uses=uses+1, {col}={col}+1 WHERE name=?",
                (name.strip().lower(),),
            )

    def delete_macro(self, name: str) -> bool:
        with self._lock, self._db() as conn:
            cur = conn.execute("DELETE FROM macros WHERE name=?", (name.strip().lower(),))
            return cur.rowcount > 0
