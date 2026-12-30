"""Phase 5 scheduler + morning digest.

Routines are stored in SQLite (`routines` table) so they survive
restarts. Kinds:
  once     — fire once at run_at ("2026-12-28 07:00" or "in 30 minutes")
  daily    — every day at run_at time-of-day ("07:00")
  weekly   — every week on run_at ("mon 07:00" / "monday 07:00")
  monthly  — every month on day N at HH:MM ("1st at 09:00", "monthly on the 15th at 09:00")
  interval — every N minutes/hours from now ("every 30 minutes")
  idle     — fire when the user has been idle N minutes ("when i am idle for 30 minutes ...")

Quiet hours (default 23:00–07:00): due routines defer to the end of
quiet hours (grace window) instead of firing at night and waking you.
The morning digest is a deterministic briefing (time + notes +
headlines) with an optional LLM narration pass — never fabricated:
missing sections say so honestly.
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta

_KINDS = ("once", "daily", "weekly", "monthly", "interval", "idle")
_WEEKDAYS = {"mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2,
             "wednesday": 2, "thu": 3, "thursday": 3, "fri": 4, "friday": 4,
             "sat": 5, "saturday": 5, "sun": 6, "sunday": 6}

QUIET_START_HOUR = 23
QUIET_END_HOUR = 7


def _parse_hm(text: str) -> tuple[int, int]:
    m = re.search(r"(\d{1,2}):(\d{2})", text or "")
    if not m:
        raise ValueError(f"expected HH:MM time in {text!r}")
    h, mi = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise ValueError(f"invalid time {text!r}")
    return h, mi


def compute_next(kind: str, run_at: str | None, *, now: datetime | None = None,
                 interval_seconds: float | None = None) -> float | None:
    """Next fire epoch for a routine. None = never (past one-shot)."""
    now = now or datetime.now()
    kind = (kind or "").strip().lower()
    if kind == "interval":
        secs = float(interval_seconds or 0)
        if secs <= 0:
            raise ValueError("interval needs seconds > 0")
        return now.timestamp() + secs
    if kind == "idle":
        secs = float(interval_seconds or 0)
        if secs <= 0:
            raise ValueError("idle needs idle_seconds > 0")
        return now.timestamp() + secs
    if kind == "monthly":
        # run_at: "15th at 09:00" / "1st 09:00" / "monthly on the 15th at 09:00" / "15 09:00"
        text = (run_at or "").lower()
        m_day = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\b", text)
        if not m_day:
            raise ValueError(f"monthly needs a day-of-month in {run_at!r}")
        day = int(m_day.group(1))
        if not (1 <= day <= 31):
            raise ValueError(f"day-of-month out of range: {day}")
        h, mi = _parse_hm(run_at or "")
        cand = now.replace(day=min(day, 28), hour=h, minute=mi, second=0, microsecond=0)
        if cand <= now:
            # next month, same day (clamped to month length)
            import calendar as _cal

            y, mo = (now.year + (now.month // 12), 1) if now.month == 12 else (now.year, now.month + 1)
            last = _cal.monthrange(y, mo)[1]
            cand = now.replace(year=y, month=mo, day=min(day, last),
                               hour=h, minute=mi, second=0, microsecond=0)
        return cand.timestamp()
    if kind == "daily":
        h, mi = _parse_hm(run_at or "")
        cand = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=1)
        return cand.timestamp()
    if kind == "weekly":
        low = (run_at or "").lower()
        wd = None
        for name, idx in _WEEKDAYS.items():
            if re.search(rf"\b{name}\b", low):
                wd = idx
                break
        if wd is None:
            raise ValueError(f"weekly needs a weekday in {run_at!r}")
        h, mi = _parse_hm(run_at)
        days_ahead = (wd - now.weekday()) % 7
        cand = (now + timedelta(days=days_ahead)).replace(
            hour=h, minute=mi, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=7)
        return cand.timestamp()
    if kind == "once":
        text = (run_at or "").strip().lower()
        m = re.search(r"in\s+(\d+)\s*(minute|min|hour|hrs?|second|sec)s?\b", text)
        if m:
            n = int(m.group(1))
            unit = m.group(2)
            secs = n * (3600 if unit.startswith("h") else 60 if unit.startswith("min") else 1)
            return now.timestamp() + secs
        # ISO-ish datetimes
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                return datetime.strptime(run_at.strip(), fmt).timestamp()
            except (ValueError, AttributeError):
                pass
        # bare time-of-day today/tomorrow
        h, mi = _parse_hm(run_at or "")
        cand = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=1)
        return cand.timestamp()
    raise ValueError(f"unknown routine kind {kind!r} (want {_KINDS})")


def in_quiet_hours(dt: datetime) -> bool:
    return dt.hour >= QUIET_START_HOUR or dt.hour < QUIET_END_HOUR


def defer_out_of_quiet(ts: float) -> float:
    """If ts falls in quiet hours, move it to quiet-end (07:00)."""
    try:
        dt = datetime.fromtimestamp(ts)
    except (OSError, OverflowError, ValueError):
        return ts  # absurd timestamps (tests/fakes): leave untouched
    if not in_quiet_hours(dt):
        return ts
    end = dt.replace(hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0)
    if end <= dt:  # evening -> next morning
        end += timedelta(days=1)
    try:
        return end.timestamp()
    except (OSError, OverflowError, ValueError):
        return ts


def parse_interval_seconds(text: str) -> float:
    """'every 30 minutes' / 'every 2 hours' / 'every 90 seconds' -> seconds."""
    m = re.search(r"every\s+(\d+)\s*(minute|min|hour|hrs?|second|sec)s?\b", text or "", re.I)
    if not m:
        raise ValueError(f"no interval in {text!r}")
    n = int(m.group(1))
    unit = m.group(2).lower()
    return float(n * (3600 if unit.startswith("h") else 60 if unit.startswith("min") else 1))


def parse_idle_seconds(text: str) -> float:
    """'idle for 30 minutes' / 'when i am idle 30 minutes' -> seconds."""
    m = re.search(r"idle\s+(?:for\s+)?(\d+)\s*(minute|min|hour)s?\b", text or "", re.I)
    if not m:
        m = re.search(r"idle\s+(\d+)\s*(minute|min|hour)s?\b", text or "", re.I)
    if not m:
        raise ValueError(f"no idle duration in {text!r}")
    n = int(m.group(1))
    unit = m.group(2).lower()
    return float(n * (3600 if unit.startswith("h") else 60))


class RoutineScheduler:
    """Background thread: fires due routines via a callback.

    The callback receives (routine_dict, reply_text) where reply_text is
    the orchestrator's spoken answer. Scheduler never crashes the app:
    every fire is logged to routine_runs and rescheduled honestly.
    """

    def __init__(self, memory, fire, *, tick_seconds: float = 20.0) -> None:
        self.memory = memory
        self.fire = fire  # callable(routine: dict) -> reply str
        self.tick_seconds = tick_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(self.tick_seconds):
            try:
                self.tick_once()
            except Exception:
                pass  # scheduler must never die silently in the app loop

    def _is_idle_now(self, routine: dict, now_ts: float) -> bool:
        """Idle routines fire only when the user has been inactive
        (no messages in any session) for the requested duration."""
        try:
            secs = parse_idle_seconds(routine.get("run_at") or routine.get("prompt") or "")
        except Exception:
            return True  # unparseable: don't block forever
        try:
            last = self.memory.last_activity_ts()
        except Exception:
            return False
        if last is None:
            return True  # never active — idle already
        return (now_ts - last) >= secs

    def tick_once(self) -> list[dict]:
        """Fire every due routine once; returns fired rows."""
        fired = []
        now_ts = time.time()
        for routine in self.memory.due_routines(now_ts):
            # Idle routines: due only when actually idle; else re-check soon.
            if (routine.get("kind") or "").lower() == "idle" \
                    and not self._is_idle_now(routine, now_ts):
                self.memory.set_routine_next(int(routine["id"]), now_ts + 30)
                continue
            # Quiet-hours deferral: reschedule to 07:00, don't fire.
            deferred = defer_out_of_quiet(float(routine["next_run"]))
            if deferred > now_ts:
                self.memory.set_routine_next(int(routine["id"]), deferred)
                continue
            status, detail = "ok", ""
            try:
                reply = self.fire(routine)
                detail = str(reply or "")[:300]
            except Exception as exc:  # noqa: BLE001 - logged, never raised
                status, detail = "failed", f"{type(exc).__name__}: {exc}"
            self.memory.log_routine_run(int(routine["id"]), status, detail)
            self.memory.set_routine_next(int(routine["id"]), None, last_run=time.time())
            self._reschedule(routine)
            fired.append(routine)
        return fired

    def _reschedule(self, routine: dict) -> None:
        kind = (routine.get("kind") or "").lower()
        rid = int(routine["id"])
        try:
            if kind == "once":
                self.memory.set_routine_next(rid, None, enabled=False)
            elif kind in ("daily", "weekly", "monthly"):
                nxt = compute_next(kind, routine.get("run_at"))
                self.memory.set_routine_next(rid, defer_out_of_quiet(nxt) if nxt else None)
            elif kind == "interval":
                secs = parse_interval_seconds(routine.get("run_at") or routine.get("prompt") or "")
                self.memory.set_routine_next(rid, time.time() + secs)
            elif kind == "idle":
                # Re-arm: next_run = when idle window would elapse;
                # tick_once re-checks actual idleness before firing.
                secs = parse_idle_seconds(routine.get("run_at") or routine.get("prompt") or "")
                self.memory.set_routine_next(rid, time.time() + secs)
        except Exception:
            self.memory.set_routine_next(rid, None, enabled=False)


def build_morning_digest(memory, *, narrator=None, newsfetch=None) -> str:
    """Deterministic spoken briefing. Sections with no data say so.

    narrator: optional callable(text) -> str adding an LLM intro/outro.
    newsfetch: optional callable() -> list[str] headlines (injected in
    tests; production passes the web-search tool output).
    """
    now = datetime.now()
    name = ""
    try:
        name = (memory.list_facts().get("name") or "").strip()
    except Exception:
        name = ""
    hello = f"Good morning, my lord." if not name else f"Good morning, {name}, my lord."
    parts = [hello, f"It is {now.strftime('%A, %d %B %Y, %I:%M %p')}."]

    # Notes (real saved notes only)
    try:
        notes = memory.list_notes(limit=5)
    except Exception:
        notes = []
    if notes:
        titles = "; ".join(n.get("title", "") for n in notes if n.get("title"))
        parts.append(f"You have {len(notes)} saved note{'s' if len(notes) != 1 else ''}: {titles}.")
    else:
        parts.append("No saved notes.")

    # Headlines (injected fetcher; honest when unavailable)
    headlines: list[str] = []
    if newsfetch is not None:
        try:
            headlines = [str(h).strip() for h in (newsfetch() or []) if str(h).strip()][:3]
        except Exception:
            headlines = []
    if headlines:
        parts.append("Headlines: " + ". ".join(headlines) + ".")
    else:
        parts.append("No headlines fetched just now.")

    facts_count = 0
    try:
        facts_count = len(memory.list_facts())
    except Exception:
        facts_count = 0
    if facts_count:
        parts.append(f"I remember {facts_count} fact{'s' if facts_count != 1 else ''} about you.")
    parts.append("Say the word, my lord, and I am yours.")

    text = " ".join(parts)
    if narrator is not None:
        try:
            narrated = narrator(text)
            if narrated and str(narrated).strip():
                return str(narrated).strip()
        except Exception:
            pass
    return text


def parse_routine_command(text: str) -> dict | None:
    """Parse voice/text routine commands. Returns dict or None.

    Examples:
      'remind me at 7 in the morning to take medicine'
      'every day at 7 run the morning briefing'
      'every monday at 9 open youtube'
      'every 30 minutes tell me the time'
      'in 10 minutes remind me about the call'
    """
    low = (text or "").lower().strip()
    # idle: 'when i am idle for 30 minutes ...' / 'idle for 30 minutes ...'
    if re.search(r"\bidle\b", low) and re.search(r"\d+\s*(minute|min|hour)", low):
        try:
            secs = parse_idle_seconds(low)
        except ValueError:
            return None
        prompt = re.sub(r".*?\bidle\s+(?:for\s+)?\d+\s*(?:minutes?|mins?|hours?|hrs?)\b[, ]*",
                        "", low).strip()
        prompt = re.sub(r"^(?:when\s+i\s+am\s+|when\s+you\s+see\s+me\s+|remind me\s+)", "", prompt).strip()
        return {"kind": "idle", "run_at": f"idle for {int(secs // 60)} minutes",
                "prompt": prompt or "check in with me"}
    # monthly: 'every month on the 15th at 09:00 ...' / 'monthly on the 1st ...'
    m_month_day = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\b", low)
    time_m0 = re.search(r"\b(\d{1,2}:\d{2})\b", low)
    if re.search(r"\bmonthly\b|\bevery\s+month\b", low) and m_month_day and time_m0:
        prompt = re.sub(r".*?\b\d{1,2}:\d{2}\b[, ]*", "", low).strip()
        prompt = re.sub(r"\bmonthly\b|\bevery\s+month\b", "", prompt).strip(" ,")
        prompt = re.sub(r"\bon\s+the\s+\d+(?:st|nd|rd|th)\b", "", prompt).strip(" ,")
        return {"kind": "monthly", "run_at": f"{m_month_day.group(1)}th at {time_m0.group(1)}",
                "prompt": prompt or low}
    # interval
    if re.search(r"\bevery\s+\d+\s*(minute|min|hour|second)", low):
        try:
            secs = parse_interval_seconds(low)
        except ValueError:
            return None
        prompt = re.sub(r".*?\bevery\s+\d+\s*(?:minutes?|mins?|hours?|hrs?|seconds?|secs?)\b[, ]*", "", low).strip()
        return {"kind": "interval", "run_at": f"every {int(secs)} seconds",
                "prompt": prompt or low}
    # weekly
    m = re.search(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tue|wed|thu|fri|sat|sun)\b", low)
    time_m = re.search(r"\b(\d{1,2}:\d{2})\b", low)
    if m and time_m:
        prompt = re.sub(r".*?\b(?:at\s+)?\d{1,2}:\d{2}\b[, ]*", "", low).strip()
        prompt = re.sub(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tue|wed|thu|fri|sat|sun)\b[, ]*", "", prompt).strip()
        return {"kind": "weekly", "run_at": f"{m.group(1)} {time_m.group(1)}",
                "prompt": prompt or low}
    # daily
    if re.search(r"\bevery\s+day\b", low) and time_m:
        prompt = re.sub(r".*?\b(?:at\s+)?\d{1,2}:\d{2}\b[, ]*", "", low).strip()
        prompt = re.sub(r"\bevery\s+day\b[, ]*", "", prompt).strip()
        return {"kind": "daily", "run_at": time_m.group(1), "prompt": prompt or low}
    # once: 'in N minutes ...' or 'at HH:MM ...'
    m_in = re.search(r"\bin\s+\d+\s*(minute|min|hour|second)", low)
    if m_in:
        spec = low[m_in.start():]
        prompt = low[:m_in.start()].strip(" ,") or low[m_in.end():].strip(" ,")
        return {"kind": "once", "run_at": spec, "prompt": prompt or low}
    if time_m and any(w in low for w in ("remind", "at", "schedule", "routine")):
        prompt = re.sub(r".*?\b(?:at\s+)?\d{1,2}:\d{2}\b[, ]*", "", low).strip()
        return {"kind": "once", "run_at": time_m.group(1), "prompt": prompt or low}
    return None
