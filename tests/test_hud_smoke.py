import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from code02.config import settings  # noqa: E402
from code02.hud import HudWindow  # noqa: E402


def test_hud_constructs_with_avatar(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "workspace_dir", tmp_path / "workspace")
    app = QApplication.instance() or QApplication([])
    from code02.app import build_agent

    agent, _mem = build_agent(confirmer=lambda p: False, provider="mock")
    window = HudWindow(agent)
    try:
        assert window.windowTitle() == "CODE-02"
        assert settings.avatar_path.is_file()
        assert not window._avatar._pixmap.isNull()
        assert window._command_input is not None
        assert window._log_view is not None
        assert window._mic_combo.count() >= 1
        # Regression: submitting must actually run the worker thread
        # (invokeMethod on a non-Slot silently no-ops -> busy forever).
        window._command_input.setText("calculate 12 * (30 + 4)")
        window._submit()
        import time as _time

        deadline = _time.time() + 8.0
        while _time.time() < deadline and window._busy:
            app.processEvents()
            _time.sleep(0.05)
        assert window._busy is False, "worker never finished the turn"
        assert "408" in window._last_reply
    finally:
        window.close()
        app.processEvents()
