"""One-time voice downloads (local models, ~105 MB total):
- Vosk small English model (same source the `02` project uses)
- Piper en_US-lessac-medium voice (+config json)

  python -m code02.voice_setup
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import httpx

from .config import settings

VOSK_MODEL = "vosk-model-small-en-us-0.15"
VOSK_URL = f"https://alphacephei.com/vosk/models/{VOSK_MODEL}.zip"
PIPER_BASE = ("https://huggingface.co/rhasspy/piper-voices/resolve/main/"
              "en/en_US/amy/medium/en_US-amy-medium")
PIPER_FILES = (PIPER_BASE + ".onnx", PIPER_BASE + ".onnx.json")


def _download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {url} -> {dest}")
    with httpx.stream("GET", url, follow_redirects=True, timeout=300.0) as response:
        response.raise_for_status()
        with dest.open("wb") as handle:
            for chunk in response.iter_bytes():
                handle.write(chunk)
    print(f"  done ({dest.stat().st_size / 1e6:.1f} MB)")


def download_vosk(force: bool = False) -> Path:
    target = settings.vosk_model_dir
    if target.is_dir() and any(target.iterdir()) and not force:
        print(f"Vosk model already present: {target}")
        return target
    archive = settings.models_dir / f"{VOSK_MODEL}.zip"
    _download(VOSK_URL, archive)
    with zipfile.ZipFile(archive) as bundle:
        dest_root = settings.models_dir.resolve()
        for member in bundle.infolist():
            target = (dest_root / member.filename).resolve()
            if target != dest_root and dest_root not in target.parents:
                raise ValueError(f"unsafe zip entry: {member.filename}")
        bundle.extractall(dest_root)
    archive.unlink()
    if not target.is_dir():
        raise RuntimeError(f"Vosk model was not extracted to {target}")
    print(f"Vosk model ready: {target}")
    return target


def download_piper(force: bool = False) -> Path:
    dest = settings.piper_model
    config = Path(str(dest) + ".json")
    if dest.is_file() and config.is_file() and not force:
        print(f"Piper voice already present: {dest}")
        return dest
    _download(PIPER_FILES[0], dest)
    _download(PIPER_FILES[1], config)
    print(f"Piper voice ready: {dest}")
    return dest


def download_whisper() -> None:
    """Warm the faster-whisper model cache (base.en, ~140 MB, int8 CPU)."""
    from faster_whisper import WhisperModel

    print(f"Warming faster-whisper model {settings.whisper_model} ...")
    WhisperModel(settings.whisper_model, device="cpu", compute_type="int8",
                 download_root=str(settings.whisper_dir))
    print("Whisper model ready.")


def download_kokoro(force: bool = False) -> None:
    """Kokoro-82M ONNX int8 + voices (optional natural offline voice)."""
    base = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1"
    for url, dest in (
        (f"{base}/kokoro-v1.0.int8.onnx", settings.kokoro_model),
        (f"{base}/voices-v1.0.bin", settings.kokoro_voices),
    ):
        if dest.is_file() and not force:
            print(f"Kokoro file present: {dest}")
            continue
        _download(url, dest)


def main() -> int:
    try:
        download_vosk()
        download_piper()
        download_kokoro()
        download_whisper()
    except Exception as exc:  # noqa: BLE001
        print(f"Download failed: {exc}")
        return 1
    print("Voice models ready. Test speech: python -m code02.voice_setup --say test")
    return 0


if __name__ == "__main__":
    if "--say" in sys.argv:
        from .voice import VoiceEngine

        engine = VoiceEngine()
        ok = engine.speak("Hello boss. CODE-02 voice is online.")
        print("spoke:", ok)
        sys.exit(0 if ok else 1)
    sys.exit(main())
