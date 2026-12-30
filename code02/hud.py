"""CODE-02 HUD — recreation of the reference Ultron-style interface
from the build video: black/red, avatar head in HUD rings center,
telemetry left, red activity log right, caption bottom-left,
MICROPHONE ACTIVE button bottom-right. Everything is wired to the
real orchestrator: logs stream from on_event, telemetry is live
(psutil), CONFIRM tools pop a real dialog, INTERRUPT cancels the run.
"""
from __future__ import annotations

import queue
import random
import re
import shutil
import sys
import threading
import time
from collections import deque
from pathlib import Path

try:
    import psutil
except Exception:  # noqa: BLE001
    psutil = None  # type: ignore

from PySide6.QtCore import QObject, QRect, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QComboBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from .config import settings
from .platform_detect import platform_label
from .voice import VoiceEngine, VoiceUnavailable, is_barge_in, looks_actionable

DARK = "#040404"
PANEL = "#0a0507"
RED = "#ff1f3d"
GREEN = "#3fe081"
AMBER = "#ffb02e"

STATE_COLORS = {
    "IDLE": ("#8b8b96", "AWAITING DIRECTIVE"),
    "LISTENING": (GREEN, "LISTENING"),
    "THINKING": (AMBER, "NEURAL CONNECTION // ANALYZING SEQUENCE"),
    "WORKING": (RED, "EXECUTING DIRECTIVE"),
    "SPEAKING": (RED, "SPEAKING"),
    "ERROR": (RED, "ERROR"),
}


class AvatarWidget(QWidget):
    """Center stage: rotating HUD rings + circular 02 portrait.

    Rings rotate continuously (faster while active), the portrait
    breathes, and the waveform under it dances with _level.
    Clicking the avatar triggers the mic shortcut.
    """

    clicked = Signal()

    def __init__(self, image_path: Path, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(420, 420)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pixmap = QPixmap(str(image_path)) if Path(image_path).is_file() else QPixmap()
        self._scaled_cache: tuple[int, int, QPixmap] | None = None  # avoid rescaling every paint (CPU burn)
        self._level = 0.4  # waveform energy 0..1
        self._angle = 0
        self._active = False
        self._hover = False
        self._pulse = False
        self._accent = QColor(255, 31, 61)
        self._mx = 0.0  # mouse parallax -1..1
        self._my = 0.0
        self._glitch_until = 0.0
        # drifting ambient particles (unit-square coords)
        self._particles = [
            (random.random(), random.random(), random.uniform(0.0006, 0.0022), random.uniform(1.0, 2.6))
            for _ in range(46)
        ]

    def set_level(self, level: float) -> None:
        self._level = max(0.05, min(1.0, level))
        self.update()

    def set_active(self, active: bool) -> None:
        self._active = active

    def set_accent(self, color: QColor) -> None:
        self._accent = color
        self.update()

    def tick_anim(self) -> None:
        self._angle = (self._angle + (3 if self._active else 1)) % 360
        moved = []
        for x, y, speed, size in self._particles:
            y -= speed * (2.2 if self._pulse else 1.0)
            if y < -0.02:
                y, x = 1.02, random.random()
            moved.append((x, y, speed, size))
        self._particles = moved
        self.update()

    def mousePressEvent(self, _event) -> None:  # noqa: N802
        self.clicked.emit()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        rect = self.rect()
        self._mx = ((event.position().x() / max(rect.width(), 1)) - 0.5) * 2
        self._my = ((event.position().y() / max(rect.height(), 1)) - 0.5) * 2
        self.update()

    def enterEvent(self, _event) -> None:  # noqa: N802
        self._hover = True

    def leaveEvent(self, _event) -> None:  # noqa: N802
        self._hover = False
        self._mx = self._my = 0.0

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt naming)
        import math

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        accent = self._accent
        accent.setAlpha(255)
        cx, cy = self.width() // 2, self.height() // 2
        base = min(self.width(), self.height())
        # drifting ambient particles
        for px, py, _speed, size in self._particles:
            dot = QColor(accent)
            dot.setAlpha(70 if self._active else 38)
            painter.setPen(dot)
            painter.drawPoint(int(px * self.width()), int(py * self.height()))
        # mouse parallax shifts the whole stage a few px
        ox, oy = int(self._mx * 10), int(self._my * 8)
        cx += ox
        cy += oy
        for radius, alpha, dashed in ((0.48, 90, False), (0.42, 70, True), (0.36, 45, False)):
            ring = QColor(accent)
            ring.setAlpha(alpha)
            pen = QPen(ring)
            pen.setWidth(1)
            if dashed:
                pen.setDashPattern([6, 5])
            painter.setPen(pen)
            r = base * radius
            painter.drawEllipse(int(cx - r), int(cy - r), int(2 * r), int(2 * r))
        # tick marks at cardinal points
        painter.setPen(QPen(accent))
        for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
            painter.drawLine(
                int(cx + dx * base * 0.48 - dx * 7), int(cy + dy * base * 0.48 - dy * 7),
                int(cx + dx * base * 0.48 + dx * 7), int(cy + dy * base * 0.48 + dy * 7),
            )
        # rotating arc segments (spin faster while active)
        painter.setBrush(Qt.NoBrush)
        arc_r = base * 0.44
        for i in range(3):
            arc = QColor(accent)
            arc.setAlpha(210 if self._active else 110)
            pen = QPen(arc)
            pen.setWidth(3 if self._active else 2)
            painter.setPen(pen)
            painter.drawArc(
                QRect(int(cx - arc_r), int(cy - arc_r), int(2 * arc_r), int(2 * arc_r)),
                int(((self._angle + i * 120) % 360) * 16), 55 * 16,
            )
        # avatar clipped to circle (breathing + pulse + hover scale + glitch)
        amp = 0.05 if self._pulse else 0.02
        breathe = 1.0 + (amp * math.sin(self._angle * 0.12) if (self._active or self._pulse) else 0.0)
        if self._hover:
            breathe *= 1.03
        img_r = base * 0.34 * breathe
        glitch_x = random.randint(-7, 7) if time.time() < self._glitch_until else 0
        if not self._pixmap.isNull():
            painter.save()
            from PySide6.QtGui import QPainterPath

            path = QPainterPath()
            path.addEllipse(int(cx - img_r), int(cy - img_r), int(2 * img_r), int(2 * img_r))
            painter.setClipPath(path)
            cache_key = (max(1, int(2 * img_r)), max(1, int(2 * img_r)))
            if self._scaled_cache is None or self._scaled_cache[:2] != cache_key:
                scaled = self._pixmap.scaled(
                    cache_key[0], cache_key[1], Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
                )
                self._scaled_cache = (cache_key[0], cache_key[1], scaled)
            else:
                scaled = self._scaled_cache[2]
            x = int(cx - scaled.width() / 2) + glitch_x
            y = int(cy - scaled.height() / 2)
            painter.drawPixmap(x, y, scaled)
            painter.restore()
            border = QColor(accent)
            border.setAlpha(170)
            painter.setPen(QPen(border))
            painter.drawEllipse(int(cx - img_r), int(cy - img_r), int(2 * img_r), int(2 * img_r))
        else:
            painter.setPen(QPen(accent))
            painter.drawText(int(cx - 40), int(cy), "02")
        # waveform bars under the portrait (gradient-ish by height)
        bars = 21
        for i in range(bars):
            h = 6 + self._level * 22 * abs((i - bars // 2) / (bars // 2) - 0.4) * random.uniform(0.4, 1.0)
            x = int(cx - bars * 6 + i * 12)
            bar_color = QColor(accent)
            bar_color.setAlpha(160 + int(95 * min(h / 28.0, 1.0)))
            painter.fillRect(x, int(cy + base * 0.40 - h / 2), 5, int(h), bar_color)


class Sparkline(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(56)
        self.values: deque[float] = deque([0.2] * 40, maxlen=40)

    def push(self, value: float) -> None:
        self.values.append(value)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(GREEN)))
        w, h = max(self.width() - 8, 10), max(self.height() - 8, 10)
        points = []
        for i, v in enumerate(self.values):
            x = 4 + (w * i / max(len(self.values) - 1, 1))
            y = 4 + (1 - min(v, 1.0)) * h
            points.append((x, y))
        for a, b in zip(points, points[1:]):
            painter.drawLine(int(a[0]), int(a[1]), int(b[0]), int(b[1]))


# (actionable/barge helpers live in voice.py — pure, no Qt dependency)


def _side_button_pressed(get_state) -> bool:
    """True while either mouse side button (VK_XBUTTON1/2) is held."""
    return any(get_state(vk) & 0x8000 for vk in (0x05, 0x06))


def _poll_hold_until_release(get_state, is_active, monotonic, sleep) -> str:
    """Poll a hold-to-talk button until release (pure/testable core).

    Phase 1 waits (max 2s) until the button is seen held — the press that
    started the hold. Phase 2 waits for it to go up. `is_active()` returns
    False when recording ended another way (stop set, window closed, loop
    thread finished) so the watcher never lingers past its hold.
    Returns "released" | "never_down" | "inactive".
    """
    deadline = monotonic() + 2.0
    seen_down = False
    while is_active():
        if _side_button_pressed(get_state):
            seen_down = True
            break
        if monotonic() > deadline:
            return "never_down"
        sleep(0.02)
    if not seen_down:
        return "inactive"
    while is_active():
        if not _side_button_pressed(get_state):
            return "released"
        sleep(0.05)
    return "inactive"


class AgentWorker(QObject):
    reply_ready = Signal(str)
    log_line = Signal(str)
    state_changed = Signal(str)
    confirm_request = Signal(str)
    finished = Signal()

    def __init__(self, agent) -> None:
        super().__init__()
        self.agent = agent
        self._confirm_loop = None
        self.confirm_result = False
        agent.on_event = self._on_event
        # Registry confirmer from the worker thread -> GUI dialog.
        agent.registry.confirmer = self._confirm_from_worker

    def _on_event(self, kind: str, payload: str) -> None:
        if kind == "log":
            self.log_line.emit(payload)
        elif kind == "state":
            self.state_changed.emit(payload)
        elif kind == "reply":
            self.reply_ready.emit(payload)

    def _confirm_from_worker(self, prompt: str) -> bool:
        from PySide6.QtCore import QEventLoop

        self.confirm_request.emit(prompt)
        loop = QEventLoop()
        self._confirm_loop = loop
        loop.exec()
        self._confirm_loop = None
        return self.confirm_result

    def resolve_confirm(self, value: bool) -> None:
        self.confirm_result = value
        if self._confirm_loop is not None:
            self._confirm_loop.quit()

    @Slot(str)
    def run_turn(self, text: str) -> None:
        done = threading.Event()

        def _watchdog() -> None:
            waited = 0
            while not done.wait(10):
                waited += 10
                self.log_line.emit(f"[watchdog] still working... {waited}s (thinking)")
                try:
                    _ve = getattr(self.agent, "_voice_engine", None)
                    if _ve is not None:
                        _ve.debug(f"watchdog: turn still running after {waited}s text={text!r}")
                except Exception:
                    pass

        threading.Thread(target=_watchdog, daemon=True).start()
        try:
            self.agent.run(text, session="hud")
        finally:
            done.set()
            self.finished.emit()


class HudWindow(QMainWindow):
    voice_heard = Signal(str)
    voice_failed = Signal(str)
    voice_state = Signal(str)
    voice_log = Signal(str)
    voice_partial = Signal(str)  # live captions while speaking
    clap_wake = Signal()  # double-clap detected (Phase 6.5)

    def __init__(self, agent, voice: VoiceEngine | None = None) -> None:
        super().__init__()
        self.setWindowTitle("CODE-02")
        self.resize(1500, 920)
        self.agent = agent
        self.voice = voice or VoiceEngine()
        self._worker = AgentWorker(agent)
        agent.on_sentence = self._enqueue_speech  # streaming TTS hook
        self._thread = QThread()
        self._worker.moveToThread(self._thread)
        self._thread.start()
        self._worker.finished.connect(self._on_turn_done)
        self._worker.reply_ready.connect(self._set_caption)
        self._worker.log_line.connect(self._append_log)
        self._worker.state_changed.connect(self._set_state)
        self._worker.confirm_request.connect(self._ask_confirm)
        self._warm_brain_thread()
        self._busy = False
        self._last_net: int | None = None
        self._state_name = "IDLE"
        self._caption_full = ""
        self._caption_pos = 0
        self._history: list[str] = []
        self._history_idx: int | None = None
        self._boot_time = time.time()
        self._theme_idx = 0
        self._wake_stop = threading.Event()
        self._wake_thread: threading.Thread | None = None
        self._batch_cancel = threading.Event()
        self._direct_next = threading.Event()
        self._ptt_stop = threading.Event()  # hold-to-talk release signal
        self._speaking = threading.Event()
        self._speech_stop = threading.Event()
        self._closed = threading.Event()
        self._voice_mode = False
        self._always_thread: threading.Thread | None = None
        self._always_stop = threading.Event()
        self._turn_from_voice = False
        self._pending_cmds: list[str] = []
        self._speech_gen = 0  # bumped on barge/submit: stale chunks dropped
        self._synth_queue: queue.Queue = queue.Queue()
        self._play_queue: queue.Queue = queue.Queue()
        self._speech_worker: threading.Thread | None = None
        self._synth_worker: threading.Thread | None = None
        self._streamed_texts: list[str] = []
        self._last_reply = ""
        self.voice_heard.connect(self._on_voice_heard)
        self.voice_failed.connect(self._on_voice_failed)
        self.voice_state.connect(self._set_state)
        self.voice_log.connect(self._append_log)
        self.voice_partial.connect(self._on_voice_partial)
        self.clap_wake.connect(self._on_clap_wake)
        self._build_ui()
        threading.Thread(target=self._warm_app_index, daemon=True).start()
        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self._tick_clock)
        self._clock_timer.start(1000)
        self._tele_timer = QTimer(self)
        self._tele_timer.timeout.connect(self._tick_telemetry)
        self._tele_timer.start(1000)
        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._anim_tick)
        self._anim_timer.start(50)
        self.setAcceptDrops(True)
        self._boot_sequence()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)  # catches mouse side buttons anywhere

    # -- construction -----------------------------------------------------
    def _build_ui(self) -> None:
        self.setStyleSheet(
            f"QMainWindow{{background:{DARK}}} QLabel{{color:#d8d8d8}}"
            "QPlainTextEdit{background:#0a0507;border:1px solid #22060b;color:#ff8296;"
            "font-family:Consolas,monospace;font-size:12px}"
            "QLineEdit{background:#0b0b0e;border:1px solid #33222a;border-radius:9px;"
            "color:#fff;padding:10px 14px}"
            "QPushButton{border-radius:9px;font-weight:700}"
            "QProgressBar{height:7px;background:#1d1d22;border:none;border-radius:3px;text-align:left}"
        )
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # top bar — column widths mirror the body below (left 240 /
        # center stretch / right 400) so CODE-02 centers over the
        # avatar column, not the full window (screenshot misalignment).
        top = QWidget()
        top_layout = QHBoxLayout(top)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(0)
        self._sys_label = QLabel("SYS.CODE02 // CORE ONLINE")
        self._sys_label.setStyleSheet("color:#5c0f1c;font-family:Consolas;font-size:12px")
        self._sys_label.setFixedWidth(240)
        self._brand_label = QLabel("CODE-02")
        self._brand_label.setStyleSheet(f"color:{RED};font-size:24px;font-weight:800;letter-spacing:8px")
        self._brand_label.setAlignment(Qt.AlignCenter)
        self._clock_label = QLabel("")
        self._clock_label.setStyleSheet(f"color:{RED};font-family:Consolas;font-size:15px;font-weight:700")
        self._clock_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._clock_label.setFixedWidth(400)
        top_layout.addWidget(self._sys_label)
        top_layout.addWidget(self._brand_label, stretch=1)
        top_layout.addWidget(self._clock_label)
        root.addWidget(top)

        body = QHBoxLayout()
        root.addLayout(body)

        # left telemetry
        left = QWidget()
        left.setFixedWidth(240)
        lv = QVBoxLayout(left)
        lv.addWidget(self._header("LIVE TELEMETRY"))
        self._meters: dict[str, tuple[QProgressBar, QLabel]] = {}
        meter_colors = {"CPU": RED, "MEM": RED, "NET": GREEN, "GPU": RED, "TEMP": AMBER}
        for key in ("CPU", "MEM", "NET", "GPU", "TEMP"):
            head_row = QHBoxLayout()
            name = QLabel(key)
            name.setStyleSheet("font-family:Consolas;font-size:11px;color:#9a9aa2")
            value = QLabel("—")
            value.setStyleSheet(f"font-family:Consolas;font-size:11px;color:{meter_colors[key]};font-weight:700")
            head_row.addWidget(name)
            head_row.addStretch()
            head_row.addWidget(value)
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setTextVisible(False)
            bar.setStyleSheet(
                "QProgressBar{background:#1d1d22;border:none;border-radius:3px}"
                f"QProgressBar::chunk{{background:{meter_colors[key]};border-radius:3px}}"
            )
            self._meters[key] = (bar, value)
            lv.addLayout(head_row)
            lv.addWidget(bar)
            lv.addSpacing(8)
        self._spark = Sparkline()
        lv.addWidget(self._spark)
        proc_toggle = QPushButton("TOP PROCESSES")
        proc_toggle.setStyleSheet("text-align:left;background:#141419;border:1px solid #2a2a34;"
                                  "color:#9a9aa6;padding:6px 10px;font-size:11px")
        proc_toggle.clicked.connect(self._toggle_processes)
        lv.addWidget(proc_toggle)
        self._proc_view = QPlainTextEdit()
        self._proc_view.setReadOnly(True)
        self._proc_view.setFixedHeight(104)
        self._proc_view.setStyleSheet("QPlainTextEdit{background:#0a0a0c;border:1px solid #1e1e24;"
                                      "color:#9fe8bb;font-family:Consolas;font-size:11px}")
        self._proc_view.setVisible(False)
        lv.addWidget(self._proc_view)
        self._status_label = QLabel(
            f"PROVIDER {settings.provider.upper()}\nVOICE READY\nPLATFORM {platform_label().upper()}")
        self._status_label.setStyleSheet("font-family:Consolas;font-size:11.5px;color:#8fae9c;line-height:1.6")
        lv.addWidget(self._status_label)
        lv.addWidget(self._header("MIC DEVICE"))
        self._mic_combo = QComboBox()
        self._mic_combo.setStyleSheet(
            "QComboBox{background:#141419;border:1px solid #2a2a34;color:#d8d8d8;padding:6px;font-size:11px}"
            "QComboBox QAbstractItemView{background:#141419;color:#d8d8d8;selection-background-color:#5c0f1c}")
        self._populate_mic_devices()
        self._mic_combo.currentIndexChanged.connect(self._on_mic_device_changed)
        lv.addWidget(self._mic_combo)
        lv.addStretch()
        mini = QHBoxLayout()
        self._mic_mini = QLabel("MIC\n—")
        self._mic_mini.setAlignment(Qt.AlignCenter)
        self._mic_mini.setStyleSheet("background:#0a1410;border:1px solid #14402a;border-radius:8px;"
                                     "color:#3fe081;font-family:Consolas;font-size:11px;padding:7px")
        self._sec_mini = QLabel("SEC\nGUARDED")
        self._sec_mini.setAlignment(Qt.AlignCenter)
        self._sec_mini.setStyleSheet("background:#170a0e;border:1px solid #4d1020;border-radius:8px;"
                                     "color:#ff5c74;font-family:Consolas;font-size:11px;padding:7px")
        mini.addWidget(self._mic_mini)
        mini.addWidget(self._sec_mini)
        lv.addLayout(mini)
        body.addWidget(left)

        # center stage
        center = QWidget()
        cv = QVBoxLayout(center)
        self._neural_label = QLabel("NEURAL CONNECTION")
        self._neural_label.setAlignment(Qt.AlignCenter)
        self._neural_label.setStyleSheet(f"color:{AMBER};font-family:Consolas;letter-spacing:3px;font-size:12px")
        cv.addWidget(self._neural_label)
        self._avatar = AvatarWidget(settings.avatar_path)
        cv.addWidget(self._avatar, stretch=1)
        self._state_label = QLabel("● AWAITING DIRECTIVE")
        self._state_label.setAlignment(Qt.AlignCenter)
        self._state_label.setStyleSheet("font-family:Consolas;font-size:16px;font-weight:800;letter-spacing:4px;color:#8b8b96;margin-top:10px")
        cv.addWidget(self._state_label)
        cv.addStretch(1)
        caption_box = QVBoxLayout()
        cap_head = QLabel("RESPONSE // 02")
        cap_head.setStyleSheet(f"color:{AMBER};font-family:Consolas;font-size:11px;font-weight:800;letter-spacing:2px")
        self._caption = QLabel("Say the wake word “02”, type a command, or press LISTEN. "
                               "Dangerous actions always ask you first.")
        self._caption.setWordWrap(True)
        self._caption.setStyleSheet("background:#08080a;border:1px solid #2a0a11;border-radius:10px;padding:12px;color:#cfcfd6")
        caption_box.addWidget(cap_head)
        caption_box.addWidget(self._caption)
        cv.addLayout(caption_box)
        # quick-action chips (one click = one ready-made directive)
        chips = QHBoxLayout()
        for label, prompt in (
            ("CALCULATE", "calculate 12 * (30 + 4)"),
            ("TIME", "what time is it"),
            ("PLATFORM", "which platform am i on"),
            ("HELLO 02", "hello 02"),
        ):
            chip = QPushButton(label)
            chip.setStyleSheet("background:#141419;border:1px solid #33222a;color:#ff8fa3;"
                               "border-radius:8px;padding:6px 12px;font-size:11px;font-weight:700")
            chip.clicked.connect(lambda _checked=False, p=prompt: self._quick(p))
            chips.addWidget(chip)
        chips.addStretch()
        cv.addLayout(chips)
        body.addWidget(center, stretch=1)

        # right panel
        right = QWidget()
        right.setFixedWidth(400)
        rv = QVBoxLayout(right)
        rv.addWidget(self._header("ACTIVITY LOG"))
        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        rv.addWidget(self._log_view, stretch=1)
        self._drop_label = QLabel("FILE UPLOAD\nDrag & drop — copied into workspace/")
        self._drop_label.setAlignment(Qt.AlignCenter)
        self._drop_label.setStyleSheet("border:1.5px dashed #4d1020;border-radius:10px;color:#c95f74;padding:14px")
        rv.addWidget(self._drop_label)
        cmd_row = QHBoxLayout()
        self._command_input = QLineEdit()
        self._command_input.setPlaceholderText("Command 02 or ask anything...")
        self._command_input.returnPressed.connect(self._submit)
        interrupt = QPushButton("INTERRUPT")
        interrupt.setStyleSheet(f"background:#2a1c07;border:1px solid #6b4a10;color:{AMBER};padding:10px 14px")
        interrupt.clicked.connect(self._interrupt)
        cmd_row.addWidget(self._command_input, stretch=1)
        cmd_row.addWidget(interrupt)
        rv.addLayout(cmd_row)
        # Dedicated SEARCH control (user request): type a topic and
        # search instantly — bypasses all voice routing entirely.
        search_row = QHBoxLayout()
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("🔍 Search the web or YouTube…")
        self._search_input.returnPressed.connect(self._run_search_control)
        search_web_btn = QPushButton("WEB")
        search_web_btn.setStyleSheet(f"background:#07150d;border:1.5px solid #1e9e4f;color:{GREEN};"
                                     "padding:9px 12px;font-size:12px;font-weight:700")
        search_web_btn.clicked.connect(lambda: self._run_search_control("web"))
        search_yt_btn = QPushButton("YOUTUBE")
        search_yt_btn.setStyleSheet(f"background:#170a0e;border:1.5px solid #6b1020;color:#ff8fa3;"
                                    "padding:9px 12px;font-size:12px;font-weight:700")
        search_yt_btn.clicked.connect(lambda: self._run_search_control("youtube"))
        search_row.addWidget(self._search_input, stretch=1)
        search_row.addWidget(search_web_btn)
        search_row.addWidget(search_yt_btn)
        rv.addLayout(search_row)
        self._mic_button = QPushButton("LISTEN — PUSH TO TALK")
        self._mic_button.setStyleSheet(
            f"background:#07150d;border:1.5px solid #1e9e4f;color:{GREEN};padding:14px;font-size:14px;letter-spacing:2px")
        self._mic_button.pressed.connect(self._ptt_start)
        self._mic_button.released.connect(self._ptt_release)
        self._always_btn = QPushButton("ALWAYS LISTEN: OFF")
        self._always_btn.setStyleSheet("background:#141419;border:1px solid #6b4a10;color:#ffb02e;"
                                       "padding:9px;font-size:12px;letter-spacing:2px")
        self._always_btn.clicked.connect(self._toggle_always_listen)
        rv.addWidget(self._always_btn)
        rv.addWidget(self._mic_button)
        self._pulse_btn = QPushButton("PULSE MODE: OFF")
        self._pulse_btn.setStyleSheet("background:#141419;border:1px solid #6b4a10;color:#ffb02e;"
                                       "padding:9px;font-size:12px;letter-spacing:2px")
        self._pulse_btn.clicked.connect(self._toggle_pulse)
        rv.addWidget(self._pulse_btn)
        body.addWidget(right)

        self._tick_clock()
        self._tick_telemetry()
        self._avatar.clicked.connect(self._cycle_theme)
        self._command_input.installEventFilter(self)
        self._search_input.installEventFilter(self)

    def _run_search_control(self, source: str = "web") -> None:
        """SEARCH button/box: deterministic search, no voice routing.

        Typed topic -> web_search (spoken headlines) or YouTube search
        page in Chrome. This is the reliable path when voice phrasing
        is ambiguous — the user always has direct control."""
        topic = self._search_input.text().strip()
        if not topic:
            self._append_log("[search] type a topic first, then press WEB or YOUTUBE")
            self._search_input.setFocus()
            return
        if self._busy:
            self._append_log("[search] busy — wait for the current answer")
            return
        self._search_input.clear()
        if source == "youtube":
            from urllib.parse import quote_plus

            url = "https://www.youtube.com/results?search_query=" + quote_plus(topic)
            self._command_input.setText(f"open {url}")
            self._submit(from_voice=False)
            self._append_log(f"[search] YouTube: {topic}")
        else:
            self._command_input.setText(f"search for {topic}")
            self._submit(from_voice=False)
            self._append_log(f"[search] web: {topic}")

    def _populate_mic_devices(self) -> None:
        try:
            import sounddevice as sd

            default_in = sd.default.device[0]
            for i, dev in enumerate(sd.query_devices()):
                if dev["max_input_channels"] > 0:
                    self._mic_combo.addItem(f"[{i}] {dev['name']}", i)
                    if i == default_in:
                        self._mic_combo.setCurrentIndex(self._mic_combo.count() - 1)
        except Exception:
            self._mic_combo.addItem("default input", None)

    def _on_mic_device_changed(self, _index: int) -> None:
        device_id = self._mic_combo.currentData()
        self.voice.set_mic_device(int(device_id) if device_id is not None else None)
        self._append_log(f"[voice] mic -> {self.voice.device_label()} (test: say a full sentence)")

    @staticmethod
    def _warm_app_index() -> None:
        """Build the installed-apps index off-thread (PowerShell lookup
        can take seconds; first open_app must not pay it)."""
        try:
            from .tools import _app_index

            _app_index()
        except Exception:
            pass

    def _header(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setStyleSheet(f"color:{RED};font-size:11px;font-weight:800;letter-spacing:2.5px;"
                            "border-bottom:1px solid #22060b;padding-bottom:6px")
        return label

    # -- brain warm-up (first question must not pay the model load) -----
    def _warm_brain_thread(self) -> None:
        def _warm() -> None:
            try:
                self.voice_log.emit("[warm] loading brain into GPU/memory...")
                # think=False: default thinking on Qwen holds the single
                # llama slot for tens of seconds and starves the first
                # real turn (live hang 2026-12-22: heard, then silence).
                self.agent.router.chat(
                    [{"role": "user", "content": "hi"}], [], think=False)
                self.voice_log.emit("[warm] brain ready")
            except Exception as exc:  # noqa: BLE001 - warm is best-effort
                self.voice_log.emit(f"[warm] skipped ({exc})")

        threading.Thread(target=_warm, daemon=True).start()

    # -- timers -------------------------------------------------------------
    def _tick_clock(self) -> None:
        self._clock_label.setText(time.strftime("%H:%M:%S"))
        uptime = int(time.time() - self._boot_time)
        self._sys_label.setText(
            f"SYS.CODE02 // CORE ONLINE\nUPTIME {uptime // 60:02d}:{uptime % 60:02d}")

    def _tick_telemetry(self) -> None:
        if psutil is None:
            return
        cpu = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory().percent
        self._set_meter("CPU", cpu, f"{cpu:.0f}%")
        self._set_meter("MEM", mem, f"{mem:.0f}%")
        self._spark.push(cpu / 100.0)
        net = psutil.net_io_counters()
        if self._last_net is not None and net is not None:
            delta = (net.bytes_sent + net.bytes_recv) - self._last_net
            self._set_meter("NET", min(delta / 1024 / 1024 * 4, 100), f"{delta/1024:.0f} KB/s")
        self._last_net = (net.bytes_sent + net.bytes_recv) if net else 0
        # GPU temp is best-effort (NVIDIA only); honest "-" otherwise.
        gpu_text, gpu_val = "—", 0
        try:
            import pynvml  # type: ignore

            pynvml.nvmlInit()
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            gpu_val = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
            gpu_text = f"{gpu_val}°C"
        except Exception:
            pass
        self._set_meter("GPU", gpu_val, gpu_text)
        self._set_meter("TEMP", gpu_val, gpu_text)
        if self._proc_view.isVisible():
            self._refresh_processes()

    def _refresh_processes(self) -> None:
        if psutil is None:
            return
        try:
            procs = []
            for proc in psutil.process_iter(["name", "cpu_percent"]):
                try:
                    name = proc.info["name"] or "?"
                    if name == "System Idle Process":
                        continue
                    procs.append((proc.info["cpu_percent"], name))
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            procs.sort(reverse=True)
            lines = [f"{name:<18} {cpu:5.1f}%" for cpu, name in procs[:6]]
            self._proc_view.setPlainText("TOP CPU PROCESSES\n" + "\n".join(lines))
        except Exception:
            pass

    def _set_meter(self, key: str, value: float, text: str) -> None:
        bar, label = self._meters[key]
        bar.setValue(int(max(0, min(100, value))))
        label.setText(text)

    # -- agent wiring ---------------------------------------------------------
    def _append_log(self, line: str) -> None:
        import html as _html

        if "failed" in line.lower():
            self._avatar._glitch_until = time.time() + 0.35
        stamp = time.strftime("%H:%M:%S")
        if line.startswith("You:"):
            color = "#ffffff"
        elif line.startswith("02:"):
            color = AMBER
        elif "done" in line:
            color = GREEN
        elif line.startswith("["):
            color = "#ff8296"
        else:
            color = "#ff8296"
        self._log_view.appendHtml(
            f'<span style="color:#62626f">[{stamp}]</span> '
            f'<span style="color:{color}">{_html.escape(line)}</span>'
        )
        bar = self._log_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _set_caption(self, text: str) -> None:
        if text:
            self._last_reply = text
            self._caption_full = text
            self._caption_pos = 0
            self._caption.setText("")

    def _on_voice_partial(self, text: str) -> None:
        """Live caption while the user speaks (Vosk partial, display-only):
        show words as spoken; the final Whisper text replaces it on release."""
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._caption_full = f'You: "{cleaned}" …'
        self._caption_pos = len(self._caption_full)
        self._caption.setText(self._caption_full)

    def _anim_tick(self) -> None:
        self._avatar.tick_anim()
        # typewriter effect for replies (with blinking block cursor)
        if self._caption_pos < len(self._caption_full):
            self._caption_pos = min(len(self._caption_full), self._caption_pos + 4)
            cursor = "_" if (self._caption_pos < len(self._caption_full)
                             and int(time.time() * 2) % 2 == 0) else ""
            self._caption.setText(self._caption_full[: self._caption_pos] + cursor)
        # waveform energy follows state / pulse mode
        if self._avatar._pulse:
            import math

            self._avatar.set_level(0.55 + 0.45 * math.sin(time.time() * 7))
        elif self._state_name in ("LISTENING", "SPEAKING", "WORKING", "THINKING"):
            self._avatar.set_level(random.uniform(0.35, 1.0))
        else:
            self._avatar.set_level(max(0.08, self._avatar._level * 0.9))

    def _boot_sequence(self) -> None:
        lines = [
            "[boot] neural link established",
            "[boot] security guard armed — confirmations ON",
            "[boot] telemetry online",
            "[boot] interface ready. Awaiting directive, boss.",
        ]
        for i, line in enumerate(lines):
            QTimer.singleShot(350 * (i + 1), lambda t=line: self._append_log(t))
        QTimer.singleShot(
            350 * (len(lines) + 1),
            lambda: self._set_caption("CODE-02 online. All systems nominal. Say the word, boss."),
        )
        # She speaks FIRST when turned on (Hermes-gadget ready chime,
        # spoken): one short greeting via the normal speech pipeline.
        # Uses the saved name when known; barge-in/hold interrupts it.
        QTimer.singleShot(350 * (len(lines) + 2), self._greet_on_boot)

    def _greet_on_boot(self) -> None:
        try:
            name = ""
            try:
                name = (self.agent.memory.list_facts().get("name") or "").strip()
            except Exception:
                name = ""
            greeting = (f"Hello {name}, my lord. I am 02. All systems online. "
                        "Say the word, and I am yours.") if name else (
                "Hello, my lord. I am 02. All systems online. "
                "Say the word, and I am yours.")
            self._set_caption(greeting)
            self._enqueue_speech(greeting)
            self.voice.debug(f"boot greeting: {greeting!r}")
        except Exception:
            pass  # voice down: caption already shows the greeting

    THEMES = (
        (255, 31, 61, "CRIMSON"),
        (255, 105, 180, "PINK"),
        (64, 200, 255, "CYAN"),
        (255, 190, 60, "GOLD"),
    )

    def _cycle_theme(self) -> None:
        self._theme_idx = (self._theme_idx + 1) % len(self.THEMES)
        r, g, b, name = self.THEMES[self._theme_idx]
        self._avatar.set_accent(QColor(r, g, b))
        hex_color = f"#{r:02x}{g:02x}{b:02x}"
        self._brand_label.setStyleSheet(
            f"color:{hex_color};font-size:24px;font-weight:800;letter-spacing:8px")
        self._append_log(f"[theme] accent -> {name} (click 02 again to cycle)")

    def _toggle_pulse(self) -> None:
        self._avatar._pulse = not self._avatar._pulse
        self._pulse_btn.setText(f"PULSE MODE: {'ON' if self._avatar._pulse else 'OFF'}")
        self._append_log(f"[pulse] {'engaged — feel the beat' if self._avatar._pulse else 'released'}")

    def _quick(self, prompt: str) -> None:
        self._command_input.setText(prompt)
        self._submit()

    def _toggle_processes(self) -> None:
        self._proc_view.setVisible(not self._proc_view.isVisible())

    def eventFilter(self, source, event) -> bool:  # noqa: N802 (Qt naming)
        from PySide6.QtCore import QEvent

        # Mouse side buttons (forward = XButton2, back = XButton1) toggle
        # the wake-word listening loop from anywhere in the window.
        if event.type() == QEvent.Type.MouseButtonPress:
            button = getattr(event, "button", lambda: None)()
            x1 = getattr(Qt.MouseButton, "XButton1", None)
            x2 = getattr(Qt.MouseButton, "XButton2", None)
            if button in (x1, x2) and button is not None:
                self._ptt_start(via_side=True)
                return True
        if event.type() == QEvent.Type.MouseButtonRelease:
            button = getattr(event, "button", lambda: None)()
            x1 = getattr(Qt.MouseButton, "XButton1", None)
            x2 = getattr(Qt.MouseButton, "XButton2", None)
            if button in (x1, x2) and button is not None:
                self._ptt_release()
                return True
        cmd_input = getattr(self, "_command_input", None)
        if cmd_input is not None and source is cmd_input and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self._history:
                if self._history_idx is None:
                    self._history_idx = len(self._history)
                if key == Qt.Key.Key_Up:
                    self._history_idx = max(0, self._history_idx - 1)
                else:
                    self._history_idx = min(len(self._history), self._history_idx + 1)
                idx = self._history_idx
                self._command_input.setText(self._history[idx] if idx < len(self._history) else "")
                return True
        return super().eventFilter(source, event)

    def _set_state(self, state: str) -> None:
        self._state_name = state.upper()
        color, label = STATE_COLORS.get(self._state_name, STATE_COLORS["IDLE"])
        self._state_label.setStyleSheet(
            f"font-family:Consolas;font-size:16px;font-weight:800;letter-spacing:4px;color:{color}")
        self._state_label.setText(f"● {label if self._state_name in STATE_COLORS else state.upper()}")
        active = self._state_name in ("LISTENING", "SPEAKING", "WORKING", "THINKING")
        self._avatar.set_active(active)
        neural = {
            "LISTENING": "VOICE LINK ACTIVE",
            "THINKING": "NEURAL CONNECTION // ANALYZING SEQUENCE",
            "WORKING": "EXECUTING DIRECTIVE // TOOL UPLINK",
            "SPEAKING": "VOICE OUTPUT // SPEAKING",
        }.get(self._state_name, "NEURAL CONNECTION")
        self._neural_label.setText(neural)
        # Push-to-talk button mirrors state: STOP while active, LISTEN when idle
        button = getattr(self, "_mic_button", None)
        if button is not None:
            if self._state_name == "IDLE":
                button.setText("LISTEN — PUSH TO TALK")
                button.setStyleSheet(
                    f"background:#07150d;border:1.5px solid #1e9e4f;color:{GREEN};padding:14px;font-size:14px;letter-spacing:2px")
                if getattr(self, "_mic_mini", None) is not None:
                    self._mic_mini.setText("MIC\n—")
            elif self._state_name == "LISTENING":
                button.setText("LISTENING… RELEASE TO SEND")
                button.setStyleSheet(
                    f"background:#2a1c07;border:1.5px solid #6b4a10;color:{AMBER};padding:14px;font-size:14px;letter-spacing:2px")
                if getattr(self, "_mic_mini", None) is not None:
                    self._mic_mini.setText("MIC\nOPEN")

    def _ask_confirm(self, prompt: str) -> None:
        answer = QMessageBox.question(
            self, "CODE-02 — Confirmation needed", prompt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        self._worker.resolve_confirm(answer == QMessageBox.StandardButton.Yes)

    def _submit(self, from_voice: bool = False) -> None:
        text = self._command_input.text().strip()
        if not text or self._busy:
            return
        self._turn_from_voice = from_voice
        self._streamed_texts = []
        self._speech_stop.clear()  # new turn = new speech intent
        self._speech_gen += 1  # invalidate any stale queued speech
        self._command_input.clear()
        if not self._history or self._history[-1] != text:
            self._history.append(text)
        self._history_idx = None
        self._busy = True
        self._set_state("THINKING")
        from PySide6.QtCore import QMetaObject, Q_ARG

        QMetaObject.invokeMethod(self._worker, "run_turn", Qt.ConnectionType.QueuedConnection,
                                 Q_ARG(str, text))

    def _on_turn_done(self) -> None:
        self._busy = False
        self.voice.debug(
            f"turn done from_voice={self._turn_from_voice} reply={self._last_reply[:100]!r}")
        # Barge-in questions queued while busy run next, in order.
        if self._pending_cmds:
            pending = self._pending_cmds.pop(0)
            self._command_input.setText(pending)
            self._submit(from_voice=True)
            return
        # Speak if THIS question came by voice — even if the user has
        # since stopped listening with the side button. Stopping the
        # wake loop never cancels an already-asked question's answer.
        # Streaming turns already spoke sentence-by-sentence; only
        # enqueue here when nothing streamed (fast paths / typed path).
        if self._turn_from_voice and self._last_reply:
            if not self._streamed_texts:
                from .providers import strip_tool_markup
                from .voice import chunk_sentences

                text = strip_tool_markup(self._last_reply)
                text = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", text)
                text = text.replace("Tool result:", "").strip()
                for chunk in chunk_sentences(text):
                    self._enqueue_speech(chunk)
        else:
            self._set_state("IDLE")
            try:
                import winsound

                winsound.MessageBeep()
            except Exception:
                pass

    def _enqueue_speech(self, text: str) -> None:
        """Thread-safe: queue one spoken chunk (called from orchestrator
        worker thread during streaming, and from GUI on turn done).

        FINAL speech guard: markup is stripped here no matter which
        path produced the text — streamed, fast-path, or turn-done
        fallback (the 21:19 leak bypassed the stream filter via
        `_last_reply`). Markup-only chunks are dropped, never spoken."""
        from .providers import strip_tool_markup

        cleaned = strip_tool_markup(text or "")
        cleaned = re.sub(r"^(done|unverified|failed|ask|started):\s*", "", cleaned).strip()
        if not cleaned or not any(c.isalnum() for c in cleaned):
            return
        try:  # her voice takes priority over background music
            from .tools import _halt_music

            _halt_music()
        except Exception:
            pass
        self._streamed_texts.append(cleaned)
        self._synth_queue.put((self._speech_gen, cleaned))
        if self._synth_worker is None or not self._synth_worker.is_alive():
            self._synth_worker = threading.Thread(
                target=self._synth_worker_loop, daemon=True)
            self._synth_worker.start()
        if self._speech_worker is None or not self._speech_worker.is_alive():
            self._speech_worker = threading.Thread(
                target=self._speech_worker_loop, daemon=True)
            self._speech_worker.start()

    def _synth_worker_loop(self) -> None:
        """Producer: synthesize ahead so playback never waits on TTS.
        Items carry the speech generation; stale generations (from
        before a barge-in) are dropped instead of spoken."""
        while True:
            try:
                gen, text = self._synth_queue.get(timeout=0.4)
            except queue.Empty:
                if self._closed.is_set():
                    return
                continue
            if gen != self._speech_gen:
                continue
            samples = self.voice.synthesize_samples(text)
            self._play_queue.put((gen, samples, text))

    def _speech_worker_loop(self) -> None:
        """Consumer: play synthesized chunks back-to-back (gapless)."""
        while True:
            try:
                gen, samples, text = self._play_queue.get(timeout=0.4)
            except queue.Empty:
                if self._closed.is_set():
                    return
                if not self._busy:
                    try:
                        self.voice_state.emit("LISTENING" if self._voice_mode else "IDLE")
                    except RuntimeError:
                        return
                continue
            if gen != self._speech_gen:
                continue  # stale chunk from before a barge-in: never play it
            self._speaking.set()
            if self._speech_stop.is_set():
                # Barge-in drain happened; drop this chunk silently.
                # _submit() clears the flag for the next turn's speech.
                self._speaking.clear()
                continue
            try:
                self.voice_log.emit(f"[voice] speaking: {text[:60]}")
                self.voice_state.emit("SPEAKING")
            except RuntimeError:
                self._speaking.clear()
                return  # window destroyed (shutdown)
            if samples is not None:
                self.voice.play_samples(samples[0], samples[1], stop_event=self._speech_stop)
            else:
                self.voice.speak(text, stop_event=self._speech_stop)
            self._speaking.clear()

    def _drain_speech(self) -> None:
        self._speech_gen += 1  # invalidate in-flight synth/play chunks
        self._speech_stop.set()
        self.voice.stop_speaking()
        for q in (self._synth_queue, self._play_queue):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    def _interrupt(self) -> None:
        self.agent.cancel_event.set()
        self._drain_speech()
        try:
            from .tools import _halt_music

            _halt_music()
        except Exception:
            pass
        self._append_log("[interrupt] cancellation requested")

    # -- voice hold-to-talk (Hermes Gadget style) -------------------------
    # Press/hold side button (or LISTEN button): record while held.
    # Release: submit. Mic open ONLY during hold — no wake loop, no
    # background listening, no echo commands possible. Pressing again
    # while she talks/thinks interrupts her first.
    def _ptt_start(self, via_side: bool = False) -> None:
        if self._always_thread is not None and self._always_thread.is_alive():
            # Always-listen is on: a hold press turns it OFF first (and
            # interrupts her if she's answering) — then records normally.
            self._stop_always_listen()
            self._always_btn.setText("ALWAYS LISTEN: OFF")
            self._append_log("[voice] always-listen OFF (hold-to-talk pressed)")
            self.voice.debug("always listen stopped via hold-to-talk")
        if self._wake_thread is not None and self._wake_thread.is_alive():
            return  # already recording this hold
        if not self.voice.available():
            reason = self.voice.unavailable_reason()
            self._set_caption(reason)
            self._append_log(f"[voice] {reason}")
            return
        if self._busy or self._speaking.is_set():
            self.agent.cancel_event.set()
            self._drain_speech()
            self._append_log("[voice] interrupted — listening to you")
        self._ptt_stop = threading.Event()
        self._wake_stop = threading.Event()  # clear stale stop for _on_voice_heard guard
        self._voice_mode = True
        self._mic_button.setText("LISTENING… RELEASE TO SEND")
        self._mic_button.setStyleSheet(
            f"background:#2a1c07;border:1.5px solid #6b4a10;color:{AMBER};padding:14px;font-size:14px;letter-spacing:2px")
        self._mic_mini.setText("MIC\\nOPEN")
        self._set_caption("Listening… speak now, release when done.")
        self._append_log(f"[voice] mic {self.voice.device_label()} | stt {self.voice.backend_name()}")
        self._append_log("[voice] hold-to-talk: speak now, release to send")
        self.voice.debug("push-to-talk started")
        threading.Thread(target=self.voice.warm_up, daemon=True).start()
        self._set_state("LISTENING")
        stop = self._ptt_stop
        self._wake_thread = threading.Thread(
            target=self._ptt_loop, args=(stop,), daemon=True)
        self._wake_thread.start()
        # Physical side-button release is not reliably delivered by Qt on
        # Windows, so poll it — but ONLY for side-button holds. A UI-button
        # hold must not be watched (side button is up → instant stop).
        if via_side and sys.platform.startswith("win"):
            threading.Thread(
                target=self._watch_side_button,
                args=(stop, self._wake_thread), daemon=True).start()

    def _watch_side_button(self, stop: threading.Event, loop_thread) -> None:
        """Poll XBUTTON1/2 for this hold: release = end utterance now."""
        try:
            import ctypes

            get_state = ctypes.windll.user32.GetAsyncKeyState
        except Exception:
            return

        def _active() -> bool:
            return (not stop.is_set() and not self._closed.is_set()
                    and loop_thread.is_alive())

        outcome = _poll_hold_until_release(
            get_state, _active, time.monotonic, time.sleep)
        if outcome == "released":
            self.voice.debug("push-to-talk released (polled)")
            stop.set()
        elif outcome == "never_down":
            self.voice.debug("push-to-talk watcher: never saw button down (tap?)")

    def _ptt_release(self) -> None:
        self.voice.debug("push-to-talk released")
        self._ptt_stop.set()

    def _ptt_loop(self, stop: threading.Event) -> None:
        try:
            text = self.voice.listen_one_shot(
                stop_event=stop,
                on_event=lambda kind, msg: self.voice_log.emit(f"[ear] {msg}"),
                on_partial=lambda partial: self.voice_partial.emit(partial),
            )
            if text and text.strip():
                self.voice_heard.emit(text.strip())
        except VoiceUnavailable as exc:
            self.voice_failed.emit(str(exc))
        except RuntimeError:
            return  # window destroyed (shutdown) — exit quietly
        except Exception as exc:  # noqa: BLE001
            self.voice_failed.emit(f"Voice error: {exc}")
        finally:
            try:
                self.voice_state.emit("THINKING" if self._busy else "IDLE")
            except RuntimeError:
                pass

    def _on_voice_heard(self, text: str) -> None:
        self.voice.debug(
            f"command received: {text!r} busy={self._busy} speaking={self._speaking.is_set()}")
        # Echo hard-drop: mic was opened while she was speaking (barge /
        # race) — her own captured voice must never become a command.
        # Peak check mirrors is_barge_in's echo band (her speaker echo
        # peaks ~0.05-0.10; real user speech 0.25+).
        if self._speaking.is_set():
            peak = getattr(self.voice, "last_peak", 0.0)
            if peak < 0.18:
                self._append_log(f"[ear] dropped echo while speaking: {text!r} (peak {peak:.3f})")
                self.voice.debug(f"dropped echo while speaking: {text!r} peak={peak:.3f}")
                return
        # Stop was pressed while this was captured: only real directives
        # survive — statement fragments ("I don't know.") never queue.
        if self._wake_stop.is_set() and not looks_actionable(text):
            self._append_log(f"[ear] dropped non-command after stop: {text!r}")
            self.voice.debug(f"dropped non-actionable after stop: {text!r}")
            return
        # Barge-in queueing: in always-listen, never overlap answers or
        # cancel her mid-speech. Queue quietly; _on_turn_done runs it
        # next. (Hold-to-talk keeps instant interrupt via _ptt_start.)
        if self._busy or self._speaking.is_set():
            always_on = (self._always_thread is not None
                         and self._always_thread.is_alive())
            if always_on:
                self._pending_cmds.append(text)
                self._append_log("[ear] queued (always-listen) — will ask next")
                self.voice.debug(f"queued while speaking/busy: {text!r}")
                return
            if self._speaking.is_set():
                self._drain_speech()
                self._append_log("[barge-in] stopped speaking — listening to you")
            self.agent.cancel_event.set()
            self._pending_cmds.append(text)
            self._append_log("[barge-in] current task cancelled; your new question is queued")
            return
        self._command_input.setText(text)
        self._submit(from_voice=True)

    # -- always-listen conversation mode ---------------------------------
    # Toggle ON: keep listening turn after turn (no wake word needed,
    # mic closed while she answers — sequential loop). Toggle OFF
    # (or hold-to-talk start): stops cleanly.
    def _toggle_always_listen(self) -> None:
        if self._always_thread is not None and self._always_thread.is_alive():
            self._stop_always_listen()
            self._append_log("[voice] always-listen OFF")
            self.voice.debug("always listen stopped via button")
            self._always_btn.setText("ALWAYS LISTEN: OFF")
            if not self._busy and not self._speaking.is_set():
                self._set_state("IDLE")
            return
        if not self.voice.available():
            reason = self.voice.unavailable_reason()
            self._set_caption(reason)
            self._append_log(f"[voice] {reason}")
            return
        # Interrupt any current hold-to-talk recording first.
        self._ptt_stop.set()
        self._ptt_release()
        self._always_stop = threading.Event()
        self._voice_mode = True
        self._always_btn.setText("ALWAYS LISTEN: ON — CLICK TO STOP")
        self._mic_mini.setText("MIC\nOPEN")
        self._set_caption("Always listening… just talk. Click ALWAYS LISTEN to stop.")
        self._append_log("[voice] always-listen ON — speak anytime, no wake word, mic closes while she answers")
        self.voice.debug("always listen started")
        threading.Thread(target=self.voice.warm_up, daemon=True).start()
        stop = self._always_stop
        self._always_thread = threading.Thread(
            target=self._always_loop, args=(stop,), daemon=True)
        self._always_thread.start()
        self._set_state("LISTENING")

    def _stop_always_listen(self) -> None:
        self._always_stop.set()
        if self._always_thread is not None:
            self._always_thread.join(timeout=2.0)
            if not self._always_thread.is_alive():
                self._always_thread = None
        self._voice_mode = False
        self._mic_mini.setText("MIC\n—")

    def _maybe_offer_suggestion(self) -> None:
        """Phase 5 proactive: at most one habit suggestion per idle
        moment, deduped daily in memory. Never while busy/speaking."""
        if getattr(self, "_pending_suggestion", None) is not None:
            return
        if self._busy or self._speaking.is_set():
            return
        try:
            from .proactive import maybe_suggest

            sug = maybe_suggest(self.agent.memory)
            if sug is not None:
                self._pending_suggestion = sug
        except Exception:
            self._pending_suggestion = None

    def _turn_active(self) -> bool:
        """Busy / speaking / speech queued / synthesis in flight.
        The consumer clears _speaking right after play_samples returns,
        but the device buffer can still carry ~0.3s of her voice — the
        extra 0.4s settle in _always_loop covers that echo tail."""
        return (self._busy or self._speaking.is_set()
                or not self._play_queue.empty()
                or not self._synth_queue.empty())

    def _always_loop(self, stop: threading.Event) -> None:
        try:
            while not stop.is_set() and not self._closed.is_set():
                # Hard gate: never open the mic while a turn/speech is in
                # flight (the earlier echo bug: "Hey! What's up?" came
                # back as "Voila" and she answered herself).
                while not stop.is_set() and not self._closed.is_set() and self._turn_active():
                    time.sleep(0.2)
                if stop.is_set() or self._closed.is_set():
                    break
                # Proactive check BEFORE listening: offering a habit
                # suggestion costs no mic time when none applies.
                self._maybe_offer_suggestion()
                if getattr(self, "_pending_suggestion", None) is not None:
                    # Speak the offer, then go straight to listening for
                    # the yes/no (the loop below handles the reply).
                    for _chunk in [self._pending_suggestion.text]:
                        self._enqueue_speech(_chunk)
                    while not stop.is_set() and not self._closed.is_set() and self._turn_active():
                        time.sleep(0.2)
                    if not stop.is_set() and not self._closed.is_set():
                        time.sleep(0.4)
                self._speaking_at_listen_start = self._speaking.is_set()
                text = self.voice.listen_once(
                    require_wake=False, stop_event=stop,
                    on_event=lambda kind, msg: self.voice_log.emit(f"[ear] {msg}"),
                )
                if stop.is_set() or self._closed.is_set():
                    break
                if text and text.strip():
                    from .voice import is_too_short_fragment

                    if is_too_short_fragment(text):
                        self.voice_log.emit(f"[ear] dropped short fragment: {text!r}")
                        self.voice.debug(f"dropped short fragment: {text!r}")
                        continue
                    # Proactive suggestion pending: this utterance is the
                    # yes/no answer, never a new command.
                    pending_sug = getattr(self, "_pending_suggestion", None)
                    if pending_sug is not None:
                        from .proactive import interpret_yes_no

                        verdict = interpret_yes_no(text)
                        self._pending_suggestion = None
                        if verdict is True and pending_sug.action:
                            self.voice_heard.emit(pending_sug.action)
                        elif verdict is False:
                            self.voice_log.emit("[proactive] declined")
                        else:
                            # Unclear reply: treat as a normal command.
                            self.voice_heard.emit(text.strip())
                        while not stop.is_set() and not self._closed.is_set() and self._turn_active():
                            time.sleep(0.2)
                        continue
                    # Sequential: mic stays closed until her turn + speech
                    # fully end (+ settle so her echo tail can't re-trigger).
                    self.voice_heard.emit(text.strip())
                    while not stop.is_set() and not self._closed.is_set() and self._turn_active():
                        time.sleep(0.2)
                    if not stop.is_set() and not self._closed.is_set():
                        time.sleep(0.4)
        except VoiceUnavailable as exc:
            self.voice_failed.emit(str(exc))
        except RuntimeError:
            return  # window destroyed (shutdown) — exit quietly
        except Exception as exc:  # noqa: BLE001
            self.voice_failed.emit(f"Voice error: {exc}")
        finally:
            try:
                if not self._busy and not self._speaking.is_set():
                    self.voice_state.emit("IDLE")
            except RuntimeError:
                pass

    def _on_voice_failed(self, message: str) -> None:
        self._append_log(f"[voice] {message}")
        self._set_caption(message)
        self._voice_mode = False
        self._wake_thread = None
        self._mic_button.setText("LISTEN — PUSH TO TALK")
        self._mic_button.setStyleSheet(
            f"background:#07150d;border:1.5px solid #1e9e4f;color:{GREEN};padding:14px;font-size:14px;letter-spacing:2px")
        self._mic_mini.setText("MIC\n—")
        self._set_state("IDLE")

    # -- drag & drop ------------------------------------------------------------
    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        for url in event.mimeData().urls():
            source = Path(url.toLocalFile())
            if not source.is_file():
                continue
            dest = settings.workspace_dir / source.name
            if dest.exists():
                answer = QMessageBox.question(
                    self, "Overwrite?", f"{source.name} already exists in workspace. Overwrite?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes:
                    continue
            settings.ensure_dirs()
            if dest.exists():
                try:
                    from .tools import _backup

                    _backup(dest.name)  # journaled: undoable via undo_last
                except Exception:
                    pass
            shutil.copy2(source, dest)
            self._append_log(f"[upload] {source.name} -> workspace/{source.name}")
        event.acceptProposedAction()

    # -- Phase 6.5 clap-to-wake ----------------------------------------------
    def _start_clap_listener(self) -> None:
        """Double-clap anywhere -> wake 02 (video-inspired presence).

        Listener thread emits `clap_wake`; the slot brings the window
        forward and arms always-listen so you can just talk next.
        Best-effort: mic errors never break the HUD."""
        try:
            from .clap_wake import ClapListener, clap_enabled

            if not clap_enabled():
                self._append_log("[clap] wake disabled (CODE02_CLAP_WAKE=false)")
                return
            self._clap_listener = ClapListener(
                on_wake=lambda: self.clap_wake.emit(),
                device=self.voice._effective_mic_device())
            if self._clap_listener.start():
                self._append_log("[clap] double-clap wake armed — clap twice anytime")
            else:
                self._append_log("[clap] wake not started (disabled or no mic)")
        except Exception as exc:  # noqa: BLE001
            self._append_log(f"[clap] skipped ({exc})")

    def _on_clap_wake(self) -> None:
        # Never fight an active hold-to-talk recording or always-listen
        # turn: loud syllables in normal speech false-trigger the
        # detector (live log: clap during PTT chopped sentences and
        # flipped modes). Clap only wakes from idle/background.
        ptt_active = (getattr(self, "_wake_thread", None) is not None
                      and self._wake_thread.is_alive())
        if ptt_active:
            self.voice.debug("clap ignored (hold-to-talk recording in progress)")
            return
        self.voice.debug("clap wake detected")
        self._append_log("[clap] wake!")
        try:
            self.show()
            self.raise_()
            self.activateWindow()
        except Exception:
            pass
        # Interrupt current speech/turn, then arm always-listen so the
        # next thing the user says is their command.
        if self._busy or self._speaking.is_set():
            self.agent.cancel_event.set()
            self._drain_speech()
        always_on = (getattr(self, "_always_thread", None) is not None
                     and self._always_thread.is_alive())
        if not always_on:
            self._toggle_always_listen()
        self._set_caption("Yes, my lord. I am listening.")

    # -- Phase 5 routines ---------------------------------------------------
    def _start_scheduler(self) -> None:
        """Fire due routines through the orchestrator; speak replies.

        Runs in its own thread; the orchestrator serializes turns, so a
        routine firing mid-conversation queues behind the current turn
        (epoch supersede handles conflicts honestly)."""
        try:
            from .scheduler import RoutineScheduler

            def _fire(routine: dict) -> str:
                prompt = (routine.get("prompt") or "").strip()
                if not prompt:
                    return ""
                self.voice_log.emit(f"[routine] {routine.get('name')}: {prompt}")
                reply = self.agent.run(prompt, session="routines")
                text = (reply or "").strip()
                if text:
                    from .voice import chunk_sentences

                    for chunk in chunk_sentences(text):
                        self._enqueue_speech(chunk)
                return text

            self._scheduler = RoutineScheduler(self.agent.memory, _fire)
            self._scheduler.start()
            self._append_log("[scheduler] routines online")
        except Exception as exc:  # noqa: BLE001 - scheduler is best-effort
            self._append_log(f"[scheduler] skipped ({exc})")

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closed.set()
        self._always_stop.set()
        self._ptt_stop.set()
        sched = getattr(self, "_scheduler", None)
        if sched is not None:
            try:
                sched.stop()
            except Exception:
                pass
        clap = getattr(self, "_clap_listener", None)
        if clap is not None:
            try:
                clap.stop()
            except Exception:
                pass
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._wake_stop.set()
        self.agent.cancel_event.set()
        self._thread.quit()
        self._thread.wait(3000)
        super().closeEvent(event)


def run_hud(agent) -> None:
    import sys

    from PySide6.QtWidgets import QApplication

    app = QApplication(sys.argv[:1])
    window = HudWindow(agent)
    window.show()
    window._start_scheduler()
    window._start_clap_listener()
    app.exec()
