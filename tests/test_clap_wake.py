"""Clap-to-wake detector tests (synthetic envelopes, no mic)."""
from code02.clap_wake import ClapDetector


def _feed(det: ClapDetector, envelope: list[tuple[float, float]]) -> list[bool]:
    return [det.feed(rms, t) for rms, t in envelope]


def test_double_clap_triggers():
    det = ClapDetector()
    env = [(0.01, 0.0), (0.02, 0.1), (0.70, 0.30), (0.05, 0.40), (0.72, 0.55)]
    out = _feed(det, env)
    assert out[-1] is True
    assert out.count(True) == 1


def test_loud_speech_no_trigger():
    """Live false-trigger: loud speech syllables (0.38-0.49 peaks)
    must not double-transient into a wake."""
    det = ClapDetector()
    env = [(0.05, 0.0), (0.42, 0.15), (0.10, 0.30), (0.48, 0.45), (0.12, 0.6)]
    assert _feed(det, env).count(True) == 0


def test_single_clap_no_trigger():
    det = ClapDetector()
    env = [(0.01, 0.0), (0.60, 0.2), (0.02, 0.4), (0.01, 1.0)]
    assert _feed(det, env).count(True) == 0


def test_slow_speech_no_trigger():
    det = ClapDetector()
    env = [(0.05, 0.0), (0.10, 0.2), (0.18, 0.4), (0.25, 0.6), (0.20, 0.8), (0.10, 1.0)]
    assert _feed(det, env).count(True) == 0


def test_quiet_room_no_trigger():
    det = ClapDetector()
    env = [(0.005, i * 0.1) for i in range(30)]
    assert _feed(det, env).count(True) == 0


def test_gap_too_wide_no_trigger():
    det = ClapDetector()
    env = [(0.60, 0.0), (0.02, 0.5), (0.60, 1.2)]
    assert _feed(det, env).count(True) == 0


def test_refractory_blocks_triple_spam():
    det = ClapDetector()
    env = [(0.60, 0.0), (0.62, 0.30), (0.60, 0.55), (0.62, 0.80)]
    out = _feed(det, env)
    assert out.count(True) == 1  # second trigger suppressed by cooldown


def test_enabled_env(monkeypatch):
    from code02.clap_wake import clap_enabled

    monkeypatch.setenv("CODE02_CLAP_WAKE", "false")
    assert clap_enabled() is False
    monkeypatch.setenv("CODE02_CLAP_WAKE", "true")
    assert clap_enabled() is True
    monkeypatch.delenv("CODE02_CLAP_WAKE", raising=False)
    assert clap_enabled() is True  # default on
