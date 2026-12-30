"""Clap-to-wake (Phase 6.5, borrowed from the Mr. Likely JARVIS build).

Double-clap detection on the mic envelope: two sharp transients
within a short window trigger `on_wake`. Pure DSP core
(`ClapDetector`) is unit-tested without a microphone; the listener
thread is best-effort (any audio error enrolls silence, never raises).

Guards against false positives:
- transient must exceed a peak threshold (real claps are loud;
  measured user speech peaks 0.25+, claps typically higher/sharper)
- sharp attack required (fast rise vs slow speech swell)
- inter-clap window 0.12–0.6s, refractory 1.5s after a trigger
- speaks only when enabled (CODE02_CLAP_WAKE, default on)
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

SAMPLE_RATE = 16000
CHUNK_MS = 20
CHUNK_SIZE = int(SAMPLE_RATE * CHUNK_MS / 1000)


def clap_enabled() -> bool:
    return os.environ.get("CODE02_CLAP_WAKE", "true").lower() not in ("false", "0", "no")


@dataclass
class ClapDetector:
    """Envelope-fed double-clap detector (pure, clock-injectable).

    Threshold raised 0.35 -> 0.50 after live false-triggers: loud
    speech syllables (peaks 0.35-0.50) were double-transienting.
    Real handclaps at conversational distance measure well above
    speech; tune via CODE02_CLAP_PEAK if your room/mic differs."""

    peak_threshold: float = float(os.environ.get("CODE02_CLAP_PEAK", "0.50"))
    attack_ratio: float = 2.6         # vs rolling median-ish baseline
    min_gap: float = 0.12             # seconds between the two claps
    max_gap: float = 0.60
    refractory: float = 1.5           # seconds after a trigger

    _baseline: float = field(default=0.02, init=False)
    _last_transient: float = -1e18
    _pending_since: float | None = None
    _cooldown_until: float = 0.0

    def feed(self, rms: float, now: float) -> bool:
        """Feed one chunk's RMS. Returns True exactly on double-clap."""
        # Slow baseline tracking (speech raises it gradually; claps spike).
        if rms < self._baseline * 1.5:
            self._baseline = max(rms, self._baseline * 0.98)
        is_transient = (
            rms >= self.peak_threshold
            and rms >= self._baseline * self.attack_ratio
            and now - self._last_transient >= 0.08  # debounce within one clap burst
        )
        if not is_transient:
            if self._pending_since is not None and now - self._pending_since > self.max_gap:
                self._pending_since = None  # single clap expired
            return False
        self._last_transient = now
        if now < self._cooldown_until:
            return False
        if self._pending_since is None:
            self._pending_since = now
            return False
        gap = now - self._pending_since
        self._pending_since = None
        if self.min_gap <= gap <= self.max_gap:
            self._cooldown_until = now + self.refractory
            return True
        # Too soon / too late: treat this transient as a fresh first clap.
        self._pending_since = now
        return False


class ClapListener:
    """Background mic thread feeding a ClapDetector -> on_wake callback."""

    def __init__(self, on_wake: Callable[[], None], device: int | None = None) -> None:
        self.on_wake = on_wake
        self.device = device
        self.detector = ClapDetector()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error = ""

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        if not clap_enabled():
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self) -> None:
        try:
            import numpy as np
            import sounddevice as sd
        except Exception as exc:  # noqa: BLE001 - best-effort feature
            self._last_error = f"clap listener deps missing: {exc}"
            return
        try:
            with sd.RawInputStream(
                samplerate=SAMPLE_RATE, blocksize=CHUNK_SIZE, dtype="int16",
                channels=1, device=self.device,
            ) as stream:
                while not self._stop.is_set():
                    data, _ = stream.read(CHUNK_SIZE)
                    chunk = np.frombuffer(data, dtype=np.int16).copy()
                    if len(chunk) == 0:
                        continue
                    rms = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2))) / 32768.0
                    if self.detector.feed(rms, time.monotonic()):
                        try:
                            self.on_wake()
                        except Exception:
                            pass
        except Exception as exc:  # noqa: BLE001 - never crash the app
            self._last_error = f"clap listener stopped: {exc}"
