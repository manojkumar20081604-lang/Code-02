"""Local voice engine (Phase 2).

Ears (STT), primary = faster-whisper (SYSTRAN, MIT — reverse-engineered
for this phase): WhisperModel on CTranslate2 with int8 CPU compute,
models auto-downloaded from Hugging Face into data/models/whisper.
Fallback = Vosk small model (the proven `02` stack; faster-whisper's
DLLs were historically blocked by Windows Application Control on this
machine, so the Vosk path stays fully working).

Recording is shared: sounddevice mic -> RMS energy VAD (pre-roll,
1s silence end-pointing) -> one utterance -> STT backend -> wake-word
extraction ("02" + mishearing variants). Every transcript attempt and
the ambient level are reported via on_event so the HUD shows exactly
what she hears — no more silent deafness.

Mouth (TTS): Piper (en_US-lessac) -> Kokoro (if installed) -> pyttsx3.

Setup:  python -m code02.voice_setup
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .config import settings

SAMPLE_RATE = 16000
CHUNK_MS = 30
CHUNK_SIZE = int(SAMPLE_RATE * CHUNK_MS / 1000)
PRE_ROLL_CHUNKS = 16
SILENCE_SECONDS = 1.6


def _is_incomplete(text: str) -> bool:
    """True when a transcript ends mid-thought (conjunction/preposition/
    article, a cut-off fragment like 'Can we ro-', or a want/told/say
    + verb with no object yet) — recorder should keep going."""
    words = _normalize(text).split()
    if not words:
        return False
    # Cut-off word fragment (release chopped mid-word: 'ro-', 'r-').
    # Only true fragments count: 1-char tails, or a 2-char tail that is
    # not a complete common word ("me", "we", "us", "an" are complete).
    if len(words) >= 2 and len(words[-1]) == 1:
        return True
    if len(words) >= 2 and len(words[-1]) == 2 and words[-1] not in {
            "to", "of", "in", "on", "is", "it", "be", "do", "go", "up", "or",
            "me", "we", "us", "an", "am", "hi", "ok", "no",
    } and words[-2] in {"can", "you", "we", "i", "let", "lets"}:
        return True
    if words[-1] in {
        "and", "to", "of", "the", "a", "an", "in", "on", "for", "with",
        "about", "is", "are", "was", "will", "would", "told", "say", "said",
        "want", "like", "that", "this", "it", "but", "or",
    }:
        return True
    return len(words) >= 2 and words[-2] in {
        "want", "wants", "told", "say", "said", "like", "to", "gonna", "will",
    }


def chunk_sentences(text: str, max_chars: int = 90) -> list[str]:
    """Split reply into speakable chunks so speech can start on the
    first sentence while later ones synthesize (perceived latency).
    Quote-only fragments (`".`) are dropped — they make TTS fail."""
    parts = []
    for p in re.split(r"(?<=[.!?])\s+", text.strip()):
        p = p.strip().strip('"').strip()
        if p and any(c.isalnum() for c in p):
            parts.append(p)
    chunks: list[str] = []
    current = ""
    for part in parts:
        if len(part) > max_chars:  # hard-split very long sentences
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(part[i:i + max_chars] for i in range(0, len(part), max_chars))
        elif not current:
            current = part
        elif len(current) + 1 + len(part) <= max_chars:
            current += " " + part
        else:
            chunks.append(current)
            current = part
    if current:
        chunks.append(current)
    return chunks
MIN_SPEECH_SECONDS = 0.25
MAX_SECONDS = 15.0
DEFAULT_THRESHOLD = 0.008  # lowered from 02's 0.015; level heartbeats make it visible


def is_too_short_fragment(text: str) -> bool:
    """True for single-word/echo-fragment utterances that must never be
    submitted as commands in continuous listening ("What?", "Voila",
    "Yeah", "Okay"). Real commands are >=2 words ("Hi there", "Stop",
    "Play songs", "Thank you" handled by hallucination guard)."""
    words = _normalize(text).split()
    return len(words) < 2


def is_likely_hallucination(transcript: str, peak: float, seconds: float) -> bool:
    """Whisper invents 'Thank you.' on short quiet noise. Real speech
    from this mic peaks at 0.15+; these guards drop the ghosts."""
    text = _normalize(transcript)
    if peak < 0.03:
        return True  # below any real voice observed on this mic (0.046+)
    if seconds < 0.6 and peak < 0.06:
        return True
    if peak < 0.08 and (text in {
        "thank you", "thanks", "thank you very much", "you", "okay", "ok",
    } or text.startswith("thank")):
        return True
    if peak < 0.035 and len(text.split()) < 2:
        return True
    return False


def should_require_wake(required: bool, last_cmd_at: float | None,
                        now: float, window: float) -> bool:
    """Follow-up window: shortly after a voice command, the next
    utterance needs no wake word (natural conversation)."""
    if not required:
        return False
    if window <= 0 or last_cmd_at is None:
        return True
    return (now - last_cmd_at) > window


def clean_for_speech(text: str) -> str:
    """Strip written-style markup so TTS sounds like a person talking:
    no markdown, lists, code ticks, links, or status words read aloud.
    Symbols read out loud (pipes, ellipses) become natural pauses.
    Raw LLM tool markup (<tool_call>...) is removed entirely — Qwen
    sometimes emits it as content and it must never be spoken."""
    cleaned = text
    # Drop whole tool-call blocks first (content may wrap spoken text).
    cleaned = re.sub(r"<tool[_ ]?call>.*?</tool[_ ]?call>", " ", cleaned,
                     flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<tool[_ ]?call>.*$", " ", cleaned,
                     flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)  # any residual tags
    cleaned = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+", "link", cleaned)
    cleaned = re.sub(r"(\*\*|__)(.*?)\1", r"\2", cleaned)
    cleaned = re.sub(r"[*_`]", "", cleaned)
    cleaned = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*[-*]\s+", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*\d+\.\s+", "", cleaned)
    cleaned = cleaned.replace("|", ", ").replace("…", ".").replace("—", ", ")
    # Inline transcript labels ("02: done:", "You:") read like a log —
    # drop the label, keep the words.
    cleaned = re.sub(r"(?:^|[,.]\s*)(?:02|you)\s*:\s*(?:(?:done|unverified|failed|ask|started)\s*:\s*)?",
                     " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"\s+([,.!?])", r"\1", cleaned)
    cleaned = re.sub(r"([,.!?])\s*([,.!?])", r"\1", cleaned)
    return cleaned.strip()


def text_similarity(a: str, b: str) -> float:
    """Word-overlap ratio 0..1 (echo detection for barge-in)."""
    wa = set(_normalize(a).split())
    wb = set(_normalize(b).split())
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / max(len(wa), len(wb))

SETUP_HINT = "Run: python -m code02.voice_setup"

EventFn = Callable[[str, str], None]


class VoiceUnavailable(RuntimeError):
    pass


# -- wake-word logic (pure, unit-tested) ----------------------------------
def _normalize(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def wake_patterns(wake_word: str = "02") -> list[str]:
    normalized = _normalize(wake_word)
    patterns = {normalized, f"hey {normalized}", f"okay {normalized}"}
    if normalized in {"02", "2", "zero two"}:
        patterns.update({
            "02", "0 2", "zero two", "zero 2", "zero to", "zero too",
            "zero do", "zero due", "zero2", "0 to", "hey 0 to",
            "oh two", "oh 2", "oh do", "o two", "o 2", "o do", "o2", "hey o2",
        })
        patterns.update({f"hey {p}" for p in list(patterns)})
    return sorted((p for p in patterns if p), key=len, reverse=True)


def extract_command(transcript: str, wake_word: str = "02") -> str | None:
    """None = no wake word. '' = wake word only (listen for follow-up).
    Otherwise the command text after the wake word."""
    text = _normalize(transcript)
    if not text:
        return None
    for pattern in wake_patterns(wake_word):
        if text == pattern:
            return ""
        if text.startswith(f"{pattern} "):
            return text[len(pattern) + 1:].strip()
        if text.endswith(f" {pattern}"):
            return ""
        marker = f" {pattern} "
        index = text.find(marker)
        if index != -1:
            return text[index + len(marker):].strip()
    return None


_ACTION_WORDS = {
    "open", "close", "play", "stop", "start", "launch", "what", "who", "when",
    "where", "why", "how", "can", "will", "make", "take", "find", "search",
    "remind", "set", "turn", "show", "tell", "calculate", "login", "type",
    "press", "click", "remember", "forget", "check", "list", "focus",
}


def looks_actionable(text: str) -> bool:
    """A real directive/question vs a statement fragment ('I don't know.')."""
    if text.rstrip().endswith("?"):
        return True
    words = set(re.findall(r"[a-z']+", text.lower()))
    return bool(words & _ACTION_WORDS)


def is_barge_in(command: str, last_reply: str, peak: float) -> bool:
    """Accept a mid-speech interjection only if it is really the user:
    loud (peak >= 0.18; her speaker echo peaks ~0.05-0.10, the user
    0.25+), at least 3 words, and not a garbled copy of her own reply."""
    if len(command.split()) < 3:
        return False
    if peak < 0.18:
        return False
    return text_similarity(command, last_reply) <= 0.55


def wake_partial_match(partial: str, wake_word: str = "02") -> bool:
    """Streaming-gate check: True when a Vosk PARTIAL transcript starts
    with a wake variant. Start-anchored on purpose — her own reply
    mentioning '02' mid-sentence must never trigger the gate."""
    text = _normalize(partial)
    if not text:
        return False
    return any(
        text == pattern or text.startswith(f"{pattern} ")
        for pattern in wake_patterns(wake_word)
    )


class VoiceEngine:
    def __init__(self, cfg=None) -> None:
        self.cfg = cfg or settings
        self._vosk_model: Any = None
        self._whisper_model: Any = None
        self._whisper_failed = False
        self._kokoro: Any = None
        self._mic_override: int | None = None
        self._last_cmd_at: float | None = None
        self.last_peak: float = 0.0  # peak RMS of the latest utterance
        self.last_error = ""
        self._debug_path = self.cfg.data_dir / "logs" / "voice-debug.log"

    def debug(self, message: str) -> None:
        """Append one diagnostic line to data/logs/voice-debug.log."""
        try:
            self._debug_path.parent.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%H:%M:%S")
            with self._debug_path.open("a", encoding="utf-8") as fh:
                fh.write(f"{stamp} {message}\n")
        except Exception:
            pass

    # -- backend selection ----------------------------------------------------
    def _whisper_importable(self) -> bool:
        try:
            import faster_whisper  # noqa: F401

            return True
        except Exception:
            return False

    def backend_name(self) -> str:
        wanted = getattr(self.cfg, "stt_backend", "auto")
        if wanted in ("auto", "faster-whisper") and self._whisper_importable() \
                and not self._whisper_failed:
            return "faster-whisper"
        return "vosk"

    def unavailable_reason(self) -> str:
        # Recording always needs sounddevice+numpy, whatever the backend.
        try:
            import numpy  # noqa: F401
            import sounddevice  # noqa: F401
        except ImportError as exc:
            return f"voice deps missing ({exc}). {SETUP_HINT} (pip install -r requirements.txt)"
        if self.backend_name() == "faster-whisper":
            return ""  # model downloads itself on first load
        try:
            import vosk  # noqa: F401
        except ImportError as exc:
            return f"voice deps missing ({exc}). {SETUP_HINT} (pip install -r requirements.txt)"
        if not self.cfg.vosk_model_dir.is_dir():
            return f"Vosk model missing at {self.cfg.vosk_model_dir}. {SETUP_HINT}"
        return ""

    def available(self) -> bool:
        return not self.unavailable_reason()

    def set_mic_device(self, index: int | None) -> None:
        self._mic_override = index
        self.debug(f"mic device set to {index} ({self.device_label()})")

    def _effective_mic_device(self) -> int | None:
        return self._mic_override if self._mic_override is not None else self.cfg.mic_device

    def device_label(self) -> str:
        try:
            import sounddevice as sd

            device = self._effective_mic_device()
            if device is None:
                device = sd.default.device[0]
            name = sd.query_devices(device)["name"]
            return f"[{device}] {name}"
        except Exception as exc:  # noqa: BLE001
            return f"default input (query failed: {exc})"

    # -- models -----------------------------------------------------------------
    def arm_direct(self) -> None:
        """Side-button press = wake trigger: the next utterance needs
        no wake word (sets the follow-up window start)."""
        self._last_cmd_at = time.monotonic()
        self.debug("direct mode armed via button (no wake word needed)")

    def warm_up(self) -> None:
        """Pre-load the STT model in a background thread so the first
        question doesn't pay the load cost."""
        try:
            if self.backend_name() == "faster-whisper":
                self._get_whisper_model()
            else:
                self._get_vosk_model()
        except Exception:
            pass

    def _get_vosk_model(self):
        if self._vosk_model is None:
            from vosk import Model, SetLogLevel

            SetLogLevel(-1)
            self._vosk_model = Model(str(self.cfg.vosk_model_dir))
        return self._vosk_model

    def _get_whisper_model(self):
        if self._whisper_failed:
            raise VoiceUnavailable(f"faster-whisper unavailable: {self.last_error}")
        if self._whisper_model is None:
            try:
                from faster_whisper import WhisperModel

                self._whisper_model = WhisperModel(
                    self.cfg.whisper_model, device="cpu", compute_type="int8",
                    download_root=str(self.cfg.whisper_dir),
                )
            except Exception as exc:  # noqa: BLE001 - DLL load etc -> fall back to Vosk
                self._whisper_failed = True
                self.last_error = f"{type(exc).__name__}: {exc}"
                raise VoiceUnavailable(self.last_error) from exc
        return self._whisper_model

    # -- transcription ------------------------------------------------------------
    def _transcribe_vosk_audio(self, audio) -> str:
        from vosk import KaldiRecognizer

        recognizer = KaldiRecognizer(self._get_vosk_model(), SAMPLE_RATE)
        recognizer.AcceptWaveform(audio.tobytes())
        return str(json.loads(recognizer.FinalResult()).get("text", "")).strip()

    def _transcribe_whisper_audio(self, audio, peak=None) -> str:
        model = self._get_whisper_model()
        float_audio = audio.astype("float32") / 32768.0

        # Speed-tuned (measured on real captures): beam1. Hotwords +
        # vocabulary prompt are the OpenJarvis pattern (speech/
        # faster_whisper.py, #1301): hotwords fix mishearings of names
        # the user actually says ('Tamil' -> 'Tumblr'), ALWAYS paired
        # with vad_filter=True so hinted words can't hallucinate in
        # noise. Replay-proven on real captures 2026-12-29.
        def _run(language):
            kwargs: dict = {}
            try:
                from inspect import signature as _sig

                if "hotwords" in _sig(model.transcribe).parameters:
                    kwargs["hotwords"] = (
                        "Tamil songs, romantic songs, anime songs, movies, "
                        "mystery, love, YouTube, Chrome, Firefox, news, "
                        "latest releases, time"
                    )
                    kwargs["vad_filter"] = True
            except Exception:
                pass
            segments, _info = model.transcribe(
                float_audio, language=language, beam_size=1,
                vad_filter=kwargs.get("vad_filter", False),
                without_timestamps=True,
                condition_on_previous_text=False,
                initial_prompt="Hey 02, CODE-02 voice assistant. "
                               "Anime songs, Tamil songs, romantic songs, movies, "
                               "mystery, love, YouTube, Chrome, Firefox, news, "
                               "latest releases, time, joke.",
                no_speech_threshold=0.85,
                temperature=0,
                **({"hotwords": kwargs["hotwords"]} if "hotwords" in kwargs else {}),
            )
            return " ".join(seg.text for seg in segments).strip()

        text = _run("en")
        if not text and peak is not None and peak > 0.03:
            # Loud audio but empty English transcript: speech may contain
            # other-language words — one auto-detect retry. Skipped on
            # quiet audio (guaranteed ghost/timeout, not real speech).
            try:
                text = _run(None)
            except Exception:
                pass
        return text

    def _transcribe(self, audio, peak=None) -> str:
        if len(audio) == 0:
            return ""
        result = None
        if self.backend_name() == "faster-whisper":
            try:
                result = self._transcribe_whisper_audio(audio, peak)
            except VoiceUnavailable:
                result = None  # fall through to Vosk
        if result is None:
            result = self._transcribe_vosk_audio(audio)
        if peak is not None:
            self._save_capture(audio, result, peak)
        return result

    def transcribe_file(self, wav_path: Path) -> str:
        """Transcribe a wav file (smoke tests / debugging)."""
        if self.backend_name() == "faster-whisper":
            try:
                model = self._get_whisper_model()
                segments, _info = model.transcribe(
                    str(wav_path), language="en", beam_size=3, vad_filter=True,
                    without_timestamps=True,
                    condition_on_previous_text=False,
                    initial_prompt="Hey 02. This is CODE-02, a voice assistant. "
                                   "Anime, movies, songs, YouTube, Chrome, Firefox, "
                                   "WhatsApp, news, time, joke.",
                    no_speech_threshold=0.85,
                    temperature=0,
                )
                return " ".join(seg.text for seg in segments).strip()
            except VoiceUnavailable:
                pass
        wf = wave.open(str(wav_path), "rb")
        rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
        wf.close()
        from vosk import KaldiRecognizer

        recognizer = KaldiRecognizer(self._get_vosk_model(), rate)
        recognizer.AcceptWaveform(frames)
        return str(json.loads(recognizer.FinalResult()).get("text", "")).strip()

    # -- recording (energy VAD with level heartbeats) ------------------------------
    def _record_utterance(self, stop_event: threading.Event | None = None,
                          on_event: EventFn | None = None,
                          wait_timeout: float | None = None,
                          hold_mode: bool = False):
        import numpy as np
        import sounddevice as sd

        frames: list = []
        pre_roll: deque = deque(maxlen=PRE_ROLL_CHUNKS)
        speaking = False
        silence_chunks = 0
        started_at = time.monotonic()
        speech_started_at: float | None = None
        peak = 0.0
        last_level_log = 0.0
        try:
            with sd.RawInputStream(
                samplerate=SAMPLE_RATE, blocksize=CHUNK_SIZE, dtype="int16",
                channels=1, device=self._effective_mic_device(),
            ) as stream:
                while True:
                    if stop_event is not None and stop_event.is_set():
                        # Bounce guard: a release arriving in the first
                        # 0.4s (before speech starts) is a tap glitch —
                        # ignore it; the silence endpoint will end the
                        # utterance naturally instead.
                        if not speaking and time.monotonic() - started_at < 0.4:
                            pass
                        elif speaking and frames:
                            # Stop pressed mid-utterance: finish what was
                            # said (caller still answers it) — never discard.
                            break
                        else:
                            return np.zeros(0, dtype=np.int16), peak
                    data, _ = stream.read(CHUNK_SIZE)
                    chunk = np.frombuffer(data, dtype=np.int16).copy()
                    rms = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2))) / 32768.0
                    peak = max(peak, rms)
                    now = time.monotonic()
                    if not speaking:
                        pre_roll.append(chunk)
                        if wait_timeout is not None and now - started_at >= wait_timeout:
                            return np.zeros(0, dtype=np.int16), peak
                        # heartbeat: proves whether the mic hears anything
                        if on_event is not None and now - last_level_log > 2.0:
                            last_level_log = now
                            on_event("level", f"ambient peak {peak:.3f} (need > {DEFAULT_THRESHOLD:.3f})")
                        if rms >= DEFAULT_THRESHOLD:
                            speaking = True
                            speech_started_at = now
                            frames.extend(pre_roll)
                            pre_roll.clear()
                            silence_chunks = 0
                    else:
                        frames.append(chunk)
                        if rms >= DEFAULT_THRESHOLD:
                            silence_chunks = 0
                        else:
                            silence_chunks += 1
                            # Hold-to-talk: release is the endpoint — a
                            # mid-sentence pause while still holding must
                            # NOT submit early. MAX_SECONDS below remains
                            # the safety cap if release goes undetected.
                            if not hold_mode and silence_chunks * CHUNK_MS / 1000 >= SILENCE_SECONDS:
                                break
                        if speech_started_at is not None and now - speech_started_at >= MAX_SECONDS:
                            break
        except VoiceUnavailable:
            raise
        except Exception as exc:
            raise VoiceUnavailable(f"Microphone input failed: {exc}") from exc
        if not frames:
            return np.zeros(0, dtype=np.int16), peak
        audio = np.concatenate(frames)
        if len(audio) < SAMPLE_RATE * MIN_SPEECH_SECONDS:
            return np.zeros(0, dtype=np.int16), peak
        return audio, peak

    # -- public listen ---------------------------------------------------------------
    def listen_once(self, require_wake: bool | None = None,
                    stop_event: threading.Event | None = None,
                    on_event: EventFn | None = None,
                    ignore_followup: bool = False) -> str:
        """Block until the user speaks a command (honoring the wake word
        when required). Returns '' when stop_event is set. on_event
        receives ("level"|"heard"|"wake", message) diagnostics."""
        reason = self.unavailable_reason()
        if reason:
            raise VoiceUnavailable(reason)
        required = self.cfg.wake_required if require_wake is None else require_wake

        def emit(kind: str, msg: str) -> None:
            self.debug(f"{kind}: {msg}")
            if on_event is not None:
                on_event(kind, msg)

        emit("listen", f"start backend={self.backend_name()} device={self.device_label()} "
                       f"wake_required={required} threshold={DEFAULT_THRESHOLD}")
        effective_required = required if ignore_followup else should_require_wake(
            required, self._last_cmd_at, time.monotonic(), self.cfg.followup_seconds)
        if required and not effective_required:
            emit("listen", f"follow-up window active ({self.cfg.followup_seconds:.0f}s) - no wake word needed")
        while stop_event is None or not stop_event.is_set():
            audio, peak = self._record_utterance(stop_event, emit)
            if len(audio) == 0:
                if stop_event is not None and stop_event.is_set():
                    return ""
                continue
            # Short + quiet = click/fan noise: Whisper hallucinates
            # "Thank you." on these. Drop before transcribing.
            if len(audio) < SAMPLE_RATE * 0.6 and peak < 0.06:
                emit("ignore", f"short noise ignored (peak {peak:.3f})")
                continue
            transcript = self._transcribe(audio, peak)
            self.last_peak = peak
            emit("heard", f'heard: "{transcript}" (peak {peak:.3f})')
            if is_likely_hallucination(transcript, peak, len(audio) / SAMPLE_RATE):
                emit("ignore", f"hallucination-like fragment dropped: {transcript!r}")
                continue
            # Re-evaluate the follow-up window PER UTTERANCE (not just at
            # entry): speech we just heard refreshes the window for the
            # NEXT utterance, so a conversation never expires mid-flow.
            effective_now = required if ignore_followup else should_require_wake(
                required, self._last_cmd_at, time.monotonic(), self.cfg.followup_seconds)
            # NOTE: no window refresh here — only ACCEPTED commands (below)
            # refresh _last_cmd_at. Background audio (video/TV) must not
            # keep the no-wake window alive forever.
            if not effective_now:
                extracted = extract_command(transcript, self.cfg.wake_word)
                return extracted if extracted else transcript
            command = extract_command(transcript, self.cfg.wake_word)
            emit("wake", f"extract -> {command!r}")
            if command is None:
                continue
            emit("wake", "wake word matched")
            if command:
                self._last_cmd_at = time.monotonic()
                return command
            follow_up, _peak = self._record_utterance(stop_event, emit)
            heard = self._transcribe(follow_up, peak)
            emit("heard", f'heard: "{heard}"')
            self._last_cmd_at = time.monotonic()
            return heard
        return ""

    # -- streaming wake gate (Vosk partials) + unified command listen -----
    def _stream_partials(self, stop_event: threading.Event,
                         on_partial: Callable[[str], None]) -> None:
        """Second mic stream feeding Vosk partials for LIVE captions.

        Opens its own RawInputStream (sounddevice allows concurrent
        streams on the same device); emits growing partial text via
        on_partial. Display-only: never affects the final Whisper
        transcript. Exits quietly on any error or stop."""
        try:
            import sounddevice as sd
            from vosk import KaldiRecognizer

            recognizer = KaldiRecognizer(self._get_vosk_model(), SAMPLE_RATE)
            last = ""
            with sd.RawInputStream(
                samplerate=SAMPLE_RATE, blocksize=CHUNK_SIZE, dtype="int16",
                channels=1, device=self._effective_mic_device(),
            ) as stream:
                while not stop_event.is_set():
                    data, _ = stream.read(CHUNK_SIZE)
                    if recognizer.AcceptWaveform(data):
                        final = str(json.loads(
                            recognizer.FinalResult()).get("text", "")).strip()
                        if final and final != last:
                            last = final
                            on_partial(final)
                        try:
                            recognizer.Reset()
                        except Exception:
                            recognizer = KaldiRecognizer(
                                self._get_vosk_model(), SAMPLE_RATE)
                    else:
                        partial = str(json.loads(
                            recognizer.PartialResult()).get("partial", "")).strip()
                        if partial and partial != last:
                            last = partial
                            on_partial(partial)
        except Exception:
            return  # live captions are best-effort only

    def _vosk_available(self) -> bool:
        try:
            import vosk  # noqa: F401
            import sounddevice  # noqa: F401
        except Exception:
            return False
        return self.cfg.vosk_model_dir.is_dir()

    def _save_capture(self, audio, transcript: str, peak: float) -> None:
        """Persist each heard utterance (wav + index) for offline tuning
        (Voicebox Captures pattern): replay/garble analysis without
        live guessing. Best-effort, never raises."""
        try:
            if audio is None or len(audio) == 0 or not transcript.strip():
                return
            cap_dir = self.cfg.data_dir / "captures"
            cap_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
            wav_path = cap_dir / f"{stamp}.wav"
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(audio.tobytes())
            entry = {
                "ts": stamp, "file": wav_path.name, "transcript": transcript,
                "peak": round(float(peak), 3), "backend": self.backend_name(),
            }
            with (cap_dir / "index.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def listen_for_wake(self, stop_event: threading.Event | None = None,
                        on_event: EventFn | None = None):
        """Stream Vosk partials until the wake phrase starts a partial.

        Returns (woke, preroll_audio): preroll is the last ~3s of mic
        audio (includes the wake words + possibly the start of the
        command spoken in the same breath). Whisper only ever runs
        AFTER this gate — background/TV/echo audio never reaches it.
        """
        import numpy as np
        import sounddevice as sd
        from vosk import KaldiRecognizer

        emit = on_event or (lambda kind, msg: None)
        recognizer = KaldiRecognizer(self._get_vosk_model(), SAMPLE_RATE)
        ring: deque = deque(maxlen=100)  # ~3s of 30ms chunks
        peak = 0.0
        last_level_log = 0.0
        with sd.RawInputStream(
            samplerate=SAMPLE_RATE, blocksize=CHUNK_SIZE, dtype="int16",
            channels=1, device=self._effective_mic_device(),
        ) as stream:
            while stop_event is None or not stop_event.is_set():
                data, _ = stream.read(CHUNK_SIZE)
                chunk = np.frombuffer(data, dtype=np.int16).copy()
                ring.append(chunk)
                rms = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2))) / 32768.0
                peak = max(peak, rms)
                now = time.monotonic()
                if now - last_level_log > 2.0:
                    last_level_log = now
                    emit("level", f"gate ambient peak {peak:.3f} (need > {DEFAULT_THRESHOLD:.3f})")
                    peak = 0.0  # per-window peak, not a session-max
                if recognizer.AcceptWaveform(data):
                    text = str(json.loads(recognizer.FinalResult()).get("text", "")).strip()
                    if text and wake_partial_match(text, self.cfg.wake_word):
                        self.last_peak = peak
                        return True, (np.concatenate(ring) if ring else None)
                    peak = 0.0  # endpoint reached: reset for the next segment
                    try:
                        recognizer.Reset()
                    except Exception:
                        recognizer = KaldiRecognizer(self._get_vosk_model(), SAMPLE_RATE)
                else:
                    partial = str(json.loads(recognizer.PartialResult()).get("partial", "")).strip()
                    if partial and wake_partial_match(partial, self.cfg.wake_word):
                        self.last_peak = peak
                        return True, (np.concatenate(ring) if ring else None)
        return False, None

    def _listen_via_utterances(self, stop_event, emit, required: bool) -> str:
        """Fallback when Vosk gate is unavailable: utterance-batch
        wake extraction (the original listen_once logic)."""
        while stop_event is None or not stop_event.is_set():
            audio, peak = self._record_utterance(stop_event, emit)
            if len(audio) == 0:
                if stop_event is not None and stop_event.is_set():
                    return ""
                continue
            self.last_peak = peak
            transcript = self._transcribe(audio, peak)
            emit("heard", f'heard: "{transcript}" (peak {peak:.3f})')
            if is_likely_hallucination(transcript, peak, len(audio) / SAMPLE_RATE):
                emit("ignore", f"hallucination-like fragment dropped: {transcript!r}")
                continue
            if not required:
                self._last_cmd_at = time.monotonic()
                return transcript
            command = extract_command(transcript, self.cfg.wake_word)
            emit("wake", f"extract -> {command!r}")
            if command is None:
                continue
            emit("wake", "wake word matched")
            if command:
                self._last_cmd_at = time.monotonic()
                return command
            follow_up, _peak = self._record_utterance(stop_event, emit)
            heard = self._transcribe(follow_up, peak)
            emit("heard", f'heard: "{heard}"')
            self._last_cmd_at = time.monotonic()
            return heard
        return ""

    def _maybe_extend(self, transcript: str, peak: float, stop_event, emit):
        """Join continuations when a sentence trails off mid-thought."""
        extensions = 0
        while _is_incomplete(transcript) and extensions < 2:
            if stop_event is not None and stop_event.is_set():
                break
            extensions += 1
            emit("listen", "sentence continues — recording more...")
            extra, extra_peak = self._record_utterance(stop_event, emit)
            if len(extra) == 0:
                break
            peak = max(peak, extra_peak)
            self.last_peak = peak
            more = self._transcribe(extra, extra_peak)
            emit("heard", f'heard (continued): "{more}" (peak {extra_peak:.3f})')
            if more.strip():
                transcript = transcript.rstrip() + " " + more.strip()
        return transcript, peak

    def listen_command(self, stop_event: threading.Event | None = None,
                       on_event: EventFn | None = None,
                       on_wake: Callable[[], None] | None = None,
                       force_gate: bool = False) -> str:
        """One full voice turn: (gate | direct) -> record -> transcribe
        -> command text ('' when stopped). Used by HUD loop and CLI.

        - direct/follow-up: record immediately (side-button arm or a
          command within the follow-up window)
        - gate: Vosk-streaming wake detection first; Whisper only runs
          on audio after the gate fires (pre-roll included, so
          'Hey 02 what time is it' in one breath works)
        - force_gate: ignore follow-up (used while she is speaking,
          so her own echo can never become a command)
        """
        if not self.available() and not self._vosk_available():
            raise VoiceUnavailable(self.unavailable_reason())
        required = self.cfg.wake_required

        def emit(kind: str, msg: str) -> None:
            self.debug(f"{kind}: {msg}")
            if on_event is not None:
                on_event(kind, msg)

        if not self._vosk_available():
            return self._listen_via_utterances(stop_event, emit, required)

        while stop_event is None or not stop_event.is_set():
            direct = (not force_gate) and not should_require_wake(
                required, self._last_cmd_at, time.monotonic(), self.cfg.followup_seconds)
            if direct:
                audio, peak = self._record_utterance(stop_event, emit)
                if len(audio) == 0:
                    if stop_event is not None and stop_event.is_set():
                        return ""
                    continue
                self.last_peak = peak
                transcript = self._transcribe(audio, peak)
                emit("heard", f'heard: "{transcript}" (peak {peak:.3f})')
                if is_likely_hallucination(transcript, peak, len(audio) / SAMPLE_RATE):
                    emit("ignore", f"hallucination-like fragment dropped: {transcript!r}")
                    continue
                transcript, peak = self._maybe_extend(transcript, peak, stop_event, emit)
                self._last_cmd_at = time.monotonic()
                extracted = extract_command(transcript, self.cfg.wake_word)
                return extracted if extracted else transcript

            woke, preroll = self.listen_for_wake(stop_event, emit)
            if not woke:
                return ""
            emit("wake", "gate matched (vosk partial)")
            self._last_cmd_at = time.monotonic()
            if on_wake is not None:
                on_wake()
            audio, peak = self._record_utterance(stop_event, emit)
            import numpy as np

            combined = audio
            if preroll is not None and len(preroll):
                combined = np.concatenate([preroll, audio]) if len(audio) else preroll
                peak = max(peak, float(np.sqrt(np.mean(combined.astype(np.float32) ** 2))) / 32768.0
                           if len(combined) else peak)
            if len(combined) == 0:
                if stop_event is not None and stop_event.is_set():
                    return ""
                continue  # wake only, then silence: loop (now direct)
            self.last_peak = peak
            transcript = self._transcribe(combined, peak)
            emit("heard", f'heard: "{transcript}" (peak {peak:.3f})')
            if is_likely_hallucination(transcript, peak, len(combined) / SAMPLE_RATE):
                emit("ignore", f"hallucination-like fragment dropped: {transcript!r}")
                continue
            transcript, peak = self._maybe_extend(transcript, peak, stop_event, emit)
            extracted = extract_command(transcript, self.cfg.wake_word)
            return extracted if extracted else transcript
        return ""

    def listen_batch(self, stop_event: threading.Event | None = None,
                     on_event: EventFn | None = None) -> str:
        """Dexter-style sequential listen: record utterance -> transcribe
        -> wake extract, looping until a wake command appears.
        Non-wake speech (TV, echo, chatter) is silently discarded —
        this is the reliability core. Returns '' when stopped."""
        reason = self.unavailable_reason()
        if reason:
            raise VoiceUnavailable(reason)

        def emit(kind: str, msg: str) -> None:
            self.debug(f"{kind}: {msg}")
            if on_event is not None:
                on_event(kind, msg)

        return self._listen_via_utterances(stop_event, emit, required=True)

    def listen_one_shot(self, stop_event: threading.Event | None = None,
                        on_event: EventFn | None = None,
                        on_partial: Callable[[str], None] | None = None) -> str:
        """Push-to-talk: record ONE utterance, transcribe, return text.
        No wake word, no background listening — used by HUD side button
        and CLI voice loop. '' when stopped/empty/hallucination."""
        reason = self.unavailable_reason()
        if reason:
            raise VoiceUnavailable(reason)
        emit = on_event or (lambda kind, msg: None)

        def _emit(kind: str, msg: str) -> None:
            self.debug(f"{kind}: {msg}")
            emit(kind, msg)

        emit("listen", f"one-shot backend={self.backend_name()} device={self.device_label()}")
        # Live captions: Vosk partials stream WHILE recording so the HUD
        # shows words as spoken. Best-effort — final text is still
        # Whisper's (accurate) transcript on release.
        partial_thread: threading.Thread | None = None
        partial_stop = threading.Event()
        if on_partial is not None and self._vosk_available():
            partial_thread = threading.Thread(
                target=self._stream_partials, args=(partial_stop, on_partial),
                daemon=True)
            partial_thread.start()
        # A stop_event means push-to-talk: the user holds until done, so
        # release (not silence) ends the utterance.
        try:
            audio, peak = self._record_utterance(
                stop_event, _emit, wait_timeout=15,
                hold_mode=stop_event is not None)
        finally:
            partial_stop.set()
        if len(audio) == 0:
            return ""
        self.last_peak = peak
        transcript = self._transcribe(audio, peak)
        _emit("heard", f'heard: "{transcript}" (peak {peak:.3f})')
        if is_likely_hallucination(transcript, peak, len(audio) / SAMPLE_RATE):
            _emit("ignore", f"hallucination-like fragment dropped: {transcript!r}")
            return ""
        transcript, peak = self._maybe_extend(transcript, peak, stop_event, _emit)
        self._last_cmd_at = time.monotonic()
        extracted = extract_command(transcript, self.cfg.wake_word)
        return extracted if extracted else transcript

    # -- TTS ----------------------------------------------------------------------------
    def _piper_wav(self, text: str) -> Path | None:
        model = self.cfg.piper_model
        if not model.is_file():
            return None
        wav = Path(tempfile.gettempdir()) / f"code02-tts-{int(time.time()*1000)}.wav"
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "piper", "--model", str(model),
                 "--config", str(model) + ".json", "--output_file", str(wav)],
                input=text.encode("utf-8"), capture_output=True, timeout=60,
            )
            if proc.returncode == 0 and wav.is_file() and wav.stat().st_size > 1000:
                return wav
        except Exception:
            return None
        return None

    def synthesize_to_file(self, text: str, wav_path: Path) -> Path:
        wav = self._piper_wav(text)
        if wav is None:
            raise VoiceUnavailable(
                f"Piper unavailable (model at {self.cfg.piper_model} or piper-tts package). {SETUP_HINT}"
            )
        shutil.move(str(wav), str(wav_path))
        return wav_path

    def _play_samples(self, data, rate: int,
                      stop_event: threading.Event | None = None) -> bool:
        """Play float32 samples via sounddevice (interruptible)."""
        try:
            import sounddevice as sd

            sd.play(data, samplerate=rate)
            while True:
                if stop_event is not None and stop_event.is_set():
                    sd.stop()
                    return True
                stream = sd.get_stream()
                if stream is None or not stream.active:
                    break
                time.sleep(0.05)
            return True
        except Exception:
            return False

    def play_samples(self, data, rate: int,
                     stop_event: threading.Event | None = None) -> bool:
        return self._play_samples(data, rate, stop_event)

    def _play_wav(self, wav: Path, stop_event: threading.Event | None = None) -> bool:
        try:
            import numpy as np

            wf = wave.open(str(wav), "rb")
            rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
            wf.close()
            data = np.frombuffer(frames, dtype=np.int16).astype("float32") / 32768.0
            if self._play_samples(data, rate, stop_event):
                return True
        except Exception:
            pass
        try:
            import winsound

            winsound.PlaySound(str(wav), winsound.SND_FILENAME)  # sync is the default; no SND_SYNC constant in this Python
            return True
        except Exception:
            return False

    def stop_speaking(self) -> None:
        """Barge-in: halt any sounddevice playback immediately."""
        try:
            import sounddevice as sd

            sd.stop()
        except Exception:
            pass

    def _edge_samples(self, text: str):
        """Edge TTS -> (float32 samples, rate) or None (offline/failure)."""
        try:
            import asyncio

            import edge_tts
            import miniaudio
            import numpy as np
        except Exception:
            return None
        tmp_mp3 = Path(tempfile.gettempdir()) / f"code02-edge-{int(time.time()*1000)}.mp3"
        try:
            # Natural prosody: slightly slower + warmer pitch than the
            # flat default (which reads robotic, esp. on long replies).
            # Configurable via CODE02_EDGE_RATE / CODE02_EDGE_PITCH.
            import os as _os

            rate = _os.environ.get("CODE02_EDGE_RATE", "-8%")
            pitch = _os.environ.get("CODE02_EDGE_PITCH", "+4Hz")
            asyncio.run(edge_tts.Communicate(
                text, self.cfg.edge_voice, rate=rate, pitch=pitch).save(str(tmp_mp3)))
            decoded = miniaudio.decode_file(str(tmp_mp3), output_format=miniaudio.SampleFormat.SIGNED16)
            data = np.asarray(decoded.samples, dtype=np.float32) / 32768.0
            if decoded.nchannels > 1:  # Edge returns stereo; downmix to mono
                data = data.reshape(-1, decoded.nchannels).mean(axis=1)
            return data, decoded.sample_rate
        except Exception:
            return None
        finally:
            try:
                tmp_mp3.unlink(missing_ok=True)
            except OSError:
                pass

    def _speak_edge(self, text: str, stop_event: threading.Event | None = None) -> bool:
        samples = self._edge_samples(text)
        if samples is None:
            return False
        return self._play_samples(samples[0], samples[1], stop_event)

    def _kokoro_samples(self, text: str):
        """Kokoro-82M via ONNX -> (float32 samples, rate) or None.
        Accurate but slow on CPU (~9s/reply measured), late in chain."""
        if not self.cfg.kokoro_model.is_file() or not self.cfg.kokoro_voices.is_file():
            return None
        try:
            import numpy as np

            if self._kokoro is None:
                from kokoro_onnx import Kokoro

                self._kokoro = Kokoro(str(self.cfg.kokoro_model), str(self.cfg.kokoro_voices))
            samples, rate = self._kokoro.create(
                text, voice=self.cfg.kokoro_voice, lang="en-us", speed=1.0)
            return np.asarray(samples, dtype="float32"), rate
        except Exception:
            return None

    def _speak_kokoro_onnx(self, text: str, stop_event: threading.Event | None = None) -> bool:
        samples = self._kokoro_samples(text)
        if samples is None:
            return False
        return self._play_samples(samples[0], samples[1], stop_event)

    def synthesize_samples(self, text: str):
        """Synthesize speech to (float32 samples, rate) using the TTS
        chain (edge/piper/kokoro) WITHOUT playing — used by the HUD
        producer thread so playback is gapless. None if all fail."""
        text = clean_for_speech(text)
        if not text:
            return None
        for backend in self.tts_chain():
            result = None
            if backend == "edge":
                result = self._edge_samples(text)
            elif backend == "piper":
                wav = self._piper_wav(text)
                if wav is not None:
                    try:
                        import numpy as np

                        wf = wave.open(str(wav), "rb")
                        rate = wf.getframerate()
                        frames = wf.readframes(wf.getnframes())
                        wf.close()
                        result = (np.frombuffer(frames, dtype=np.int16).astype("float32") / 32768.0, rate)
                    except Exception:
                        result = None
                    try:
                        wav.unlink(missing_ok=True)
                    except OSError:
                        pass
            elif backend == "kokoro":
                result = self._kokoro_samples(text)
            if result is not None:
                self.debug(f"synth: {backend} OK text={text[:50]!r}")
                return result
            self.debug(f"synth: {backend} FAILED")
        return None

    def _speak_pyttsx3(self, text: str) -> bool:
        try:
            import pyttsx3

            engine = pyttsx3.init()
            engine.say(text)
            engine.runAndWait()
            return True
        except Exception:
            return False

    def tts_chain(self) -> list[str]:
        """Ordered TTS backends (Real Human Companion spec order):
        Edge (primary) -> Kokoro (local neural) -> Piper (fast offline)
        -> pyttsx3 (last resort). Fallback only on failure — never all
        engines at once."""
        mode = getattr(self.cfg, "tts_backend", "auto")
        return {
            "edge": ["edge", "kokoro", "piper", "pyttsx3"],
            "piper": ["piper", "kokoro", "pyttsx3"],
            "kokoro": ["kokoro", "piper", "pyttsx3"],
        }.get(mode, ["edge", "kokoro", "piper", "pyttsx3"])

    def speak(self, text: str, stop_event: threading.Event | None = None) -> bool:
        """Synthesize (chain) + play; pyttsx3 fallback. stop_event
        interrupts playback for barge-in. Text is cleaned for speech."""
        text = clean_for_speech(text)
        if not text:
            return False
        samples = self.synthesize_samples(text)
        if samples is not None:
            return self.play_samples(samples[0], samples[1], stop_event)
        result = self._speak_pyttsx3(text)
        self.debug(f"speak: pyttsx3 result={result}")
        return result
