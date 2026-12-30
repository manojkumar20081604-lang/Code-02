"""Phase 5 scheduler + digest tests (pure, no live services)."""
from datetime import datetime, timedelta

import pytest

from code02.scheduler import (
    RoutineScheduler, build_morning_digest, compute_next, defer_out_of_quiet,
    in_quiet_hours, parse_interval_seconds, parse_routine_command,
)


def test_compute_next_daily():
    now = datetime(2026, 12, 22, 6, 0)
    nxt = compute_next("daily", "07:00", now=now)
    assert datetime.fromtimestamp(nxt) == datetime(2026, 12, 22, 7, 0)
    nxt2 = compute_next("daily", "07:00", now=datetime(2026, 12, 22, 8, 0))
    assert datetime.fromtimestamp(nxt2) == datetime(2026, 12, 23, 7, 0)


def test_compute_next_weekly():
    now = datetime(2026, 12, 22, 10, 0)  # Tuesday
    nxt = compute_next("weekly", "monday 09:00", now=now)
    assert datetime.fromtimestamp(nxt).weekday() == 0
    assert datetime.fromtimestamp(nxt) > now


def test_compute_next_once_in_minutes():
    now = datetime(2026, 12, 22, 10, 0)
    nxt = compute_next("once", "in 30 minutes", now=now)
    assert nxt - now.timestamp() == pytest.approx(1800, abs=2)


def test_compute_next_interval_and_bad():
    now = datetime(2026, 12, 22, 10, 0)
    assert compute_next("interval", None, now=now, interval_seconds=90) - now.timestamp() == pytest.approx(90, abs=2)
    with pytest.raises(ValueError):
        compute_next("bogus", "07:00", now=now)


def test_quiet_hours_defer():
    assert in_quiet_hours(datetime(2026, 12, 22, 2, 0)) is True
    assert in_quiet_hours(datetime(2026, 12, 22, 23, 30)) is True
    assert in_quiet_hours(datetime(2026, 12, 22, 12, 0)) is False
    night = datetime(2026, 12, 22, 2, 0).timestamp()
    deferred = defer_out_of_quiet(night)
    assert datetime.fromtimestamp(deferred) == datetime(2026, 12, 22, 7, 0)
    day = datetime(2026, 12, 22, 12, 0).timestamp()
    assert defer_out_of_quiet(day) == day


def test_parse_interval_and_routine_commands():
    assert parse_interval_seconds("every 30 minutes") == 1800
    assert parse_interval_seconds("every 2 hours") == 7200
    d = parse_routine_command("every day at 07:00 remind me to exercise")
    assert d is not None and d["kind"] == "daily" and d["run_at"] == "07:00"
    w = parse_routine_command("every monday at 09:00 open youtube")
    assert w is not None and w["kind"] == "weekly"
    o = parse_routine_command("in 10 minutes remind me about the call")
    assert o is not None and o["kind"] == "once"
    i = parse_routine_command("every 30 minutes tell me the time")
    assert i is not None and i["kind"] == "interval"
    # ordinary questions are NOT routines
    assert parse_routine_command("what is the time") is None
    assert parse_routine_command("open chrome please") is None


class _FakeMemory:
    def __init__(self):
        self.routines = []
        self.runs = []

    def due_routines(self, now_ts):
        return [r for r in self.routines if r.get("enabled", 1) and r.get("next_run") is not None and r["next_run"] <= now_ts]

    def set_routine_next(self, rid, next_run, last_run=None, enabled=None):
        for r in self.routines:
            if r["id"] == rid:
                r["next_run"] = next_run
                if last_run is not None:
                    r["last_run"] = last_run
                if enabled is not None:
                    r["enabled"] = 1 if enabled else 0

    def log_routine_run(self, rid, status, detail=""):
        self.runs.append((rid, status, detail))


def test_scheduler_fires_and_reschedules_once():
    import time as _time

    mem = _FakeMemory()
    mem.routines.append({"id": 1, "name": "once-test", "kind": "once",
                         "prompt": "hello", "run_at": "in 1 minutes",
                         "next_run": _time.time() - 60, "enabled": 1})
    fired = []

    def _fire(routine):
        fired.append(routine["name"])
        return "done reply"

    sched = RoutineScheduler(mem, _fire)
    out = sched.tick_once()
    assert out and fired == ["once-test"]
    assert mem.routines[0]["enabled"] == 0  # one-shot disables itself
    assert mem.runs and mem.runs[0][1] == "ok"


def test_scheduler_daily_reschedules_future():
    mem = _FakeMemory()
    nxt = compute_next("daily", "07:00", now=datetime.now() - timedelta(days=1))
    mem.routines.append({"id": 2, "name": "daily-test", "kind": "daily",
                         "prompt": "brief me", "run_at": "07:00",
                         "next_run": nxt, "enabled": 1})
    sched = RoutineScheduler(mem, lambda r: "briefing")
    sched.tick_once()
    assert mem.routines[0]["next_run"] > nxt  # pushed forward


def test_digest_honest_without_data(tmp_path):
    from code02.memory import Memory

    mem = Memory(tmp_path / "d.db")
    mem.init()
    text = build_morning_digest(mem)
    assert "Good morning" in text
    assert "No saved notes" in text
    assert "No headlines" in text


def test_monthly_and_idle_kinds():
    now = datetime(2026, 12, 22, 10, 0)
    nxt = compute_next("monthly", "15th at 09:00", now=now)
    assert datetime.fromtimestamp(nxt) == datetime(2027, 1, 15, 9, 0)
    nxt2 = compute_next("monthly", "25th at 09:00", now=now)
    assert datetime.fromtimestamp(nxt2) == datetime(2026, 12, 25, 9, 0)
    assert compute_next("idle", None, now=now, interval_seconds=1800) - now.timestamp() == 1800


def test_parse_monthly_and_idle_commands():
    m = parse_routine_command("every month on the 15th at 09:00 pay the bill")
    assert m is not None and m["kind"] == "monthly", m
    i = parse_routine_command("when i am idle for 30 minutes remind me to stretch")
    assert i is not None and i["kind"] == "idle", i


def test_digest_with_notes_and_headlines(tmp_path):
    from code02.memory import Memory

    mem = Memory(tmp_path / "d.db")
    mem.init()
    mem.save_note("Gym plan", "leg day")
    text = build_morning_digest(mem, newsfetch=lambda: ["Big story one", "Second story"])
    assert "Gym plan" in text
    assert "Big story one" in text
    assert "No headlines" not in text
