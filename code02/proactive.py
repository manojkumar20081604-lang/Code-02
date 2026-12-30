"""Phase 5 proactive suggestions (AbuZar Ultron / AbuZar Jarvis pattern).

Split responsibility: CODE decides when (deterministic rules over
action history), LLM decides phrasing (optional, falls back to a
template). Every suggestion is logged and deduped per day per rule,
and requires a spoken yes/no before acting — she never nags, never
acts unasked.

Rules (code-side):
- habit:   tool used >=5x in last 7 days AND usually around this hour
            (>=60% of its uses in hour±1) -> "Usually you <verb> around
            now — shall I?"
- idle:    user idle >=30 min and it is daytime -> gentle check-in
            (once per day max, quiet hours respected by caller)
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime


@dataclass
class Suggestion:
    rule: str
    text: str          # spoken prompt ending with a yes/no question
    action: str        # tool-call prompt to run on 'yes' (e.g. 'open chrome')
    tool_hint: str = ""


_TOOL_VERB = {
    "open_app": "open an app", "play_song": "play a song",
    "web_search": "search the web", "get_current_time": "check the time",
    "take_screenshot": "take a screenshot", "list_windows": "check open windows",
    "close_app": "close an app", "focus_window": "focus a window",
}


def habit_suggestions(memory, now: datetime | None = None) -> list[Suggestion]:
    """Frequency+hour habits from the actions table. Pure/read-only."""
    now = now or datetime.now()
    try:
        week = memory.tool_frequency(days=7)
        hour_map = memory.hour_tool_frequency()
    except Exception:
        return []
    out: list[Suggestion] = []
    for tool, count in sorted(week.items(), key=lambda kv: -kv[1]):
        if count < 5:
            continue
        window = sum(hour_map.get(((now.hour + d) % 24, tool), 0) for d in (-1, 0, 1))
        if window < max(3, count * 0.5):
            continue
        verb = _TOOL_VERB.get(tool, f"use {tool}")
        rule = f"habit-{tool}"
        try:
            if memory.proactive_suggested_today(rule):
                continue
        except Exception:
            pass
        # Most-used argument for open_app habits (e.g. chrome) if known.
        action = ""
        if tool == "open_app":
            action = "open chrome"  # generic; refined by memory search below
            try:
                fav = memory.favorite_open_target()
            except Exception:
                fav = None
            if fav:
                action = f"open {fav}"
        elif tool == "play_song":
            action = "play tamil songs"
        out.append(Suggestion(
            rule=rule,
            text=f"You usually {verb} around this time, my lord. Shall I?",
            action=action,
            tool_hint=tool,
        ))
    return out


def maybe_suggest(memory, *, narrator=None, now: datetime | None = None) -> Suggestion | None:
    """One suggestion max (highest habit first). Logs the suggestion
    (deduped daily) and returns it for the HUD to speak + await yes/no.
    `narrator(text)->str` optionally rephrases via LLM."""
    now = now or datetime.now()
    # Quiet hours: never suggest at night.
    if now.hour >= 23 or now.hour < 7:
        return None
    suggestions = habit_suggestions(memory, now=now)
    if not suggestions:
        return None
    sug = suggestions[0]
    if narrator is not None:
        try:
            phrased = narrator(sug.text)
            if phrased and str(phrased).strip():
                sug.text = str(phrased).strip()
        except Exception:
            pass
    try:
        memory.log_proactive(sug.rule, sug.text, accepted=None)
    except Exception:
        pass
    return sug


def interpret_yes_no(text: str) -> bool | None:
    """Map a voice reply to True/False/None(unclear)."""
    low = (text or "").strip().lower().strip(".!?")
    if low in ("yes", "yeah", "yep", "sure", "ok", "okay", "go ahead",
               "do it", "please do", "yes please", "affirmative"):
        return True
    if low in ("no", "nope", "nah", "never mind", "nevermind", "stop",
               "don't", "dont", "not now", "later", "negative"):
        return False
    if low.startswith(("yes", "yeah", "sure")):
        return True
    if low.startswith(("no", "nah", "not")):
        return False
    return None
