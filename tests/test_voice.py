"""Pure wake-word logic + honest-unavailable behavior (no mic access
when the model/deps are missing — listen must fail before opening
any audio stream)."""
import threading

import pytest

from code02.config import settings
from code02.voice import (
    VoiceEngine, VoiceUnavailable, _is_incomplete, chunk_sentences,
    clean_for_speech, extract_command, is_likely_hallucination,
    should_require_wake, text_similarity, wake_partial_match,
)


@pytest.mark.parametrize("transcript,expected", [
    ("02 what time is it", "what time is it"),
    ("hey 02 open notepad", "open notepad"),
    ("zero two tell me a joke", "tell me a joke"),
    ("oh two what is the date", "what is the date"),
    ("o2calculate 5 plus 5", None),  # glued variants intentionally not matched
    ("02", ""),
    ("hey zero two", ""),
    ("hey 0 to what time is it", "what time is it"),
    ("hello there friend", None),
    ("", None),
    ("please 02 stop that", "stop that"),
])
def test_extract_command(transcript, expected):
    assert extract_command(transcript) == expected


def test_engine_unavailable_without_model(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "stt_backend", "vosk")
    engine = VoiceEngine()
    assert engine.available() is False
    assert "voice_setup" in engine.unavailable_reason()
    with pytest.raises(VoiceUnavailable):
        engine.listen_once(stop_event=threading.Event())


def test_should_require_wake_followup_window():
    now = 1000.0
    # no previous command -> wake required
    assert should_require_wake(True, None, now, 20) is True
    # recent command -> follow-up, no wake needed
    assert should_require_wake(True, now - 5, now, 20) is False
    # expired window -> wake required again
    assert should_require_wake(True, now - 25, now, 20) is True
    # window disabled -> always required
    assert should_require_wake(True, now - 1, now, 0) is True
    # explicit no-wake mode stays no-wake
    assert should_require_wake(False, None, now, 20) is False


def test_tts_chain_modes(monkeypatch):
    engine = VoiceEngine()
    monkeypatch.setattr(settings, "tts_backend", "auto")
    assert engine.tts_chain()[0] == "edge"
    monkeypatch.setattr(settings, "tts_backend", "piper")
    assert engine.tts_chain() == ["piper", "kokoro", "pyttsx3"]
    monkeypatch.setattr(settings, "tts_backend", "kokoro")
    assert engine.tts_chain()[0] == "kokoro"


def test_looks_actionable():
    from code02.voice import looks_actionable

    assert looks_actionable("I don't know.") is False
    assert looks_actionable("thank you") is False
    assert looks_actionable("open chrome") is True
    assert looks_actionable("what is the time") is True
    assert looks_actionable("stop the music") is True


def test_barge_in_gate():
    from code02.voice import is_barge_in

    reply = "Hello boss. It is Friday, 11 December 2026 20:25:58."
    # her own echo, garbled by the mic (peak ~0.10) — rejected
    assert is_barge_in("You are experiencing this.", reply, peak=0.100) is False
    # short fragments rejected
    assert is_barge_in("stop now", reply, peak=0.35) is False
    # echo of her reply rejected even when loud-ish
    assert is_barge_in("It is Friday, 11 December 2026 20:25:58", reply, peak=0.30) is False
    # real user interjection: loud, dissimilar, full question — accepted
    assert is_barge_in("stop what is the time", reply, peak=0.35) is True


def test_clean_for_speech_strips_markup():
    dirty = "done: **Hello** boss.\n- check `this` out\n1. visit https://example.com/x now"
    cleaned = clean_for_speech(dirty)
    assert "**" not in cleaned and "`" not in cleaned
    assert "https://" not in cleaned
    assert cleaned == "Hello boss. check this out visit link now"
    assert clean_for_speech("failed: something broke") == "something broke"
    # robot-feel symbols become pauses, never read aloud (live screenshot)
    assert clean_for_speech("You: hello | 02: done: 408…") == "hello 408."
    assert "|" not in clean_for_speech("a | b")
    assert "…" not in clean_for_speech("wait…")


def test_is_incomplete():
    assert _is_incomplete("I told you the")
    assert _is_incomplete("what do you think of")
    assert _is_incomplete("I want to open")
    assert not _is_incomplete("what is the time")
    assert not _is_incomplete("open chrome")
    assert not _is_incomplete("")


def test_side_button_pressed_polling():
    from code02.hud import _side_button_pressed

    assert _side_button_pressed(lambda vk: -32768 if vk == 0x06 else 0) is True
    assert _side_button_pressed(lambda vk: -32768 if vk == 0x05 else 0) is True
    assert _side_button_pressed(lambda vk: 0) is False
    assert _side_button_pressed(lambda vk: 1) is False  # tapped-before bit only


def test_wake_partial_match():
    assert wake_partial_match("hey zero two what is")
    assert wake_partial_match("02")
    assert wake_partial_match("hey 02")
    assert not wake_partial_match("hello boss it is friday")
    # her own reply mentioning the name mid-sentence must not trigger
    assert not wake_partial_match("code zero two voice is online")
    assert not wake_partial_match("")


def test_listen_command_gate_then_record(monkeypatch):
    import numpy as np

    engine = VoiceEngine()
    engine._last_cmd_at = None
    monkeypatch.setattr(engine, "_vosk_available", lambda: True)
    monkeypatch.setattr(
        engine, "listen_for_wake",
        lambda stop_event=None, on_event=None: (True, np.zeros(16000, dtype=np.int16)))
    monkeypatch.setattr(
        engine, "_record_utterance",
        lambda stop_event=None, on_event=None: (np.zeros(16000, dtype=np.int16), 0.3))
    monkeypatch.setattr(engine, "_transcribe", lambda audio, peak=None: "Hey 02, what is the time?")
    assert engine.listen_command() == "what is the time"


def test_listen_command_direct_skips_gate(monkeypatch):
    import time as _time

    import numpy as np

    engine = VoiceEngine()
    engine._last_cmd_at = _time.monotonic()  # inside follow-up window
    monkeypatch.setattr(engine, "_vosk_available", lambda: True)

    def _gate_must_not_run(*a, **kw):
        raise AssertionError("gate ran during direct follow-up")

    monkeypatch.setattr(engine, "listen_for_wake", _gate_must_not_run)
    monkeypatch.setattr(
        engine, "_record_utterance",
        lambda stop_event=None, on_event=None: (np.zeros(16000, dtype=np.int16), 0.3))
    monkeypatch.setattr(engine, "_transcribe", lambda audio, peak=None: "open youtube")
    assert engine.listen_command() == "open youtube"


def test_listen_batch_discards_non_wake(monkeypatch):
    import numpy as np

    engine = VoiceEngine()
    engine._last_cmd_at = None
    monkeypatch.setattr(engine, "unavailable_reason", lambda: "")
    heard_seq = iter([
        (np.zeros(16000, dtype=np.int16), 0.30),  # noise/TV utterance
        (np.zeros(16000, dtype=np.int16), 0.30),  # wake + command
    ])
    monkeypatch.setattr(engine, "_record_utterance",
                        lambda stop_event=None, on_event=None, **kw: next(heard_seq))
    texts = iter(["some television dialogue", "Hey 02, what is the time?"])
    monkeypatch.setattr(engine, "_transcribe", lambda audio, peak=None: next(texts))
    assert engine.listen_batch() == "what is the time"


def test_listen_one_shot(monkeypatch):
    import numpy as np

    engine = VoiceEngine()
    monkeypatch.setattr(
        engine, "_record_utterance",
        lambda stop_event=None, on_event=None, **kw: (np.zeros(16000, dtype=np.int16), 0.3))
    monkeypatch.setattr(engine, "_transcribe", lambda audio, peak=None: "what is the time")
    monkeypatch.setattr(engine, "unavailable_reason", lambda: "")
    assert engine.listen_one_shot() == "what is the time"
    # hallucination guard: quiet ghost returns empty, never a command
    monkeypatch.setattr(
        engine, "_record_utterance",
        lambda stop_event=None, on_event=None, **kw: (np.zeros(16000, dtype=np.int16), 0.02))
    monkeypatch.setattr(engine, "_transcribe", lambda audio, peak=None: "Thank you.")
    assert engine.listen_one_shot() == ""


def test_listen_one_shot_live_partial_callback(monkeypatch):
    """Live captions: on_partial must be wired through to the partial
    streamer (Vosk partials shown WHILE speaking; Whisper still decides
    the final text). Streamer is stubbed — no mic needed."""
    import threading

    import numpy as np

    engine = VoiceEngine()
    streamed = []
    monkeypatch.setattr(engine, "_vosk_available", lambda: True)

    def fake_stream(stop_event, on_partial):
        on_partial("hello can")
        on_partial("hello can you help")

    monkeypatch.setattr(engine, "_stream_partials", fake_stream)
    monkeypatch.setattr(
        engine, "_record_utterance",
        lambda stop_event=None, on_event=None, **kw: (np.zeros(16000, dtype=np.int16), 0.3))
    monkeypatch.setattr(engine, "_transcribe", lambda audio, peak=None: "Hello, can you help me?")
    monkeypatch.setattr(engine, "unavailable_reason", lambda: "")
    result = engine.listen_one_shot(
        stop_event=threading.Event(), on_partial=streamed.append)
    assert result == "Hello, can you help me?"
    assert streamed == ["hello can", "hello can you help"]


def test_listen_one_shot_hold_mode_flag(monkeypatch):
    """Push-to-talk (stop_event given) must record in hold_mode: release
    ends the utterance, silence must not cut a held sentence short."""
    import threading

    import numpy as np

    engine = VoiceEngine()
    captured = {}

    def fake_record(stop_event=None, on_event=None, wait_timeout=None, hold_mode=False):
        captured["hold_mode"] = hold_mode
        return np.zeros(16000, dtype=np.int16), 0.3

    monkeypatch.setattr(engine, "_record_utterance", fake_record)
    monkeypatch.setattr(engine, "_transcribe", lambda audio, peak=None: "what is the time")
    monkeypatch.setattr(engine, "unavailable_reason", lambda: "")
    assert engine.listen_one_shot(stop_event=threading.Event()) == "what is the time"
    assert captured["hold_mode"] is True
    assert engine.listen_one_shot() == "what is the time"
    assert captured["hold_mode"] is False


def test_poll_hold_until_release():
    from code02.hud import _poll_hold_until_release

    class Clock:
        def __init__(self):
            self.t = 0.0

        def monotonic(self):
            return self.t

        def sleep(self, s):
            self.t += s

    # released: button down for the first polls, then up
    clock = Clock()
    polls = {"n": 0}

    def get_state(vk):
        polls["n"] += 1
        return -32768 if polls["n"] <= 4 else 0

    assert _poll_hold_until_release(get_state, lambda: True, clock.monotonic, clock.sleep) == "released"

    # never down: 2s deadline passes
    clock = Clock()
    assert _poll_hold_until_release(lambda vk: 0, lambda: True, clock.monotonic, clock.sleep) == "never_down"

    # inactive from the start (stop already set / window closed): return at once
    clock = Clock()
    assert _poll_hold_until_release(lambda vk: -32768, lambda: False, clock.monotonic, clock.sleep) == "inactive"

    # goes inactive mid-hold (Qt release set stop first): inactive, no hang
    clock = Clock()
    state = {"active": True, "n": 0}

    def get_state2(vk):
        state["n"] += 1
        if state["n"] > 6:
            state["active"] = False
        return -32768

    assert _poll_hold_until_release(get_state2, lambda: state["active"], clock.monotonic, clock.sleep) == "inactive"


def test_env_float_guard(monkeypatch):
    from code02.config import _env_float

    monkeypatch.setenv("CODE02_TEST_FLOAT", "abc")
    assert _env_float("CODE02_TEST_FLOAT", 30) == 30
    monkeypatch.setenv("CODE02_TEST_FLOAT", "2.5")
    assert _env_float("CODE02_TEST_FLOAT", 30) == 2.5


def test_save_capture_writes_wav_and_index(tmp_path, monkeypatch):
    import json as _json

    import numpy as np

    from code02.config import settings as _settings

    monkeypatch.setattr(_settings, "data_dir", tmp_path)
    engine = VoiceEngine()
    engine._save_capture(np.zeros(16000, dtype=np.int16), "open youtube", 0.3)
    wavs = list((tmp_path / "captures").glob("*.wav"))
    assert len(wavs) == 1
    lines = (tmp_path / "captures" / "index.jsonl").read_text(encoding="utf-8").splitlines()
    entry = _json.loads(lines[-1])
    assert entry["transcript"] == "open youtube" and entry["peak"] == 0.3


def test_hallucination_guard():
    # quiet short ghosts (the recurring false "Thank you.")
    assert is_likely_hallucination("Thank you.", peak=0.018, seconds=1.2) is True
    assert is_likely_hallucination("Thanks.", peak=0.011, seconds=2.0) is True
    assert is_likely_hallucination("anything", peak=0.02, seconds=0.3) is True
    # echo fragments of her own voice (quiet, garbled)
    assert is_likely_hallucination("Thank you for having me.", peak=0.039, seconds=1.5) is True
    assert is_likely_hallucination("anything at all today", peak=0.02, seconds=2.0) is True
    assert is_likely_hallucination("Stu.", peak=0.036, seconds=1.0) is False
    assert is_likely_hallucination("Stu.", peak=0.020, seconds=1.0) is True
    # real speech is loud — never filtered
    assert is_likely_hallucination("Thank you.", peak=0.30, seconds=1.2) is False
    assert is_likely_hallucination("what time is it", peak=0.05, seconds=1.5) is False
    assert is_likely_hallucination("Bye.", peak=0.046, seconds=1.0) is False


def test_too_short_fragment_filter():
    from code02.voice import is_too_short_fragment

    # live-log fragments that must never become commands (2026-12-22)
    assert is_too_short_fragment("What?") is True
    assert is_too_short_fragment("Voila") is True
    assert is_too_short_fragment("Yeah") is True
    assert is_too_short_fragment("Okay.") is True
    assert is_too_short_fragment("") is True
    # real commands pass
    assert is_too_short_fragment("Hi there") is False
    assert is_too_short_fragment("Thank you") is False
    assert is_too_short_fragment("What are you?") is False
    assert is_too_short_fragment("Play some songs") is False


def test_chunk_sentences_groups_and_splits():
    chunks = chunk_sentences("Hello boss. I am 02. This is a longer sentence that keeps going and going here.")
    assert chunks
    assert all(len(c) <= 90 for c in chunks)
    assert " ".join(chunks).startswith("Hello boss")
    long = chunk_sentences("x" * 200)
    assert len(long) >= 3 and all(len(c) <= 90 for c in long)


def test_text_similarity_echo_detection():
    assert text_similarity("done it is three pm now", "done it is three pm now today") > 0.55
    assert text_similarity("what is the weather today", "it is three pm now") < 0.55
    assert text_similarity("", "anything") == 0.0


def test_backend_name_is_a_known_engine():
    assert VoiceEngine().backend_name() in ("faster-whisper", "vosk")


def test_whisper_speed_params(monkeypatch):
    """Hearing latency fix: beam1 + vad off + short prompt (measured
    ~3.6s vs ~4.3-6s on real captures, identical transcripts)."""
    import numpy as np

    engine = VoiceEngine()
    seen = {}

    class FakeModel:
        def transcribe(self, audio, **kw):
            seen.update(kw)
            return [type("S", (), {"text": "hello there"})()], None

    monkeypatch.setattr(engine, "_get_whisper_model", lambda: FakeModel())
    audio = np.zeros(16000, dtype=np.int16)
    assert engine._transcribe_whisper_audio(audio, peak=0.3) == "hello there"
    assert seen["beam_size"] == 1
    assert seen["vad_filter"] is False
    # Vocabulary-rich prompt (replay-proven: 'Tumblr' -> 'Tamil' fix).
    assert "Tamil songs" in seen["initial_prompt"]
    assert "Firefox" in seen["initial_prompt"]


def test_autodetect_retry_skipped_when_quiet(monkeypatch):
    """Empty English transcript on QUIET audio must NOT burn a second
    auto-detect Whisper pass (pure latency + ghost risk). Loud audio
    still gets the retry."""
    import numpy as np

    engine = VoiceEngine()
    runs = {"n": 0}

    class FakeModel:
        def transcribe(self, audio, **kw):
            runs["n"] += 1
            return [], None

    monkeypatch.setattr(engine, "_get_whisper_model", lambda: FakeModel())
    audio = np.zeros(16000, dtype=np.int16)
    assert engine._transcribe_whisper_audio(audio, peak=0.001) == ""  # quiet: 1 pass
    assert runs["n"] == 1
    assert engine._transcribe_whisper_audio(audio, peak=0.4) == ""  # loud: retry allowed
    assert runs["n"] == 3


def test_synthesize_requires_piper_model(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    engine = VoiceEngine()
    with pytest.raises(VoiceUnavailable):
        engine.synthesize_to_file("hello", tmp_path / "out.wav")
