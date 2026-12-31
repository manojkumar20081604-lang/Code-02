"""Environment-driven settings. No secrets in code; keys come from env/.env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if not (value.startswith(('"', "'"))):
            value = value.split(" #", 1)[0].strip()  # drop inline comment
        os.environ.setdefault(key.strip(), value.strip('"').strip("'"))


_load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


@dataclass
class Settings:
    root: Path = ROOT
    # provider selection
    provider: str = field(default_factory=lambda: _env("CODE02_PROVIDER", "auto"))
    ollama_host: str = field(default_factory=lambda: _env("OLLAMA_HOST", "http://localhost:11434"))
    ollama_model: str = field(default_factory=lambda: _env("CODE02_OLLAMA_MODEL", "llama3.1:8b"))
    # local llama.cpp server (HF GGUF; OpenAI-compatible, no API key needed)
    llama_url: str = field(default_factory=lambda: _env("CODE02_LLAMA_URL", "http://127.0.0.1:8080/v1"))
    llama_model: str = field(default_factory=lambda: _env("CODE02_LLAMA_MODEL", "qwen3.5-9b-uncensored"))
    temperature: float = 0.3
    max_steps: int = 6
    # Phase 4 semantic memory (Qdrant + nomic-embed-text). Local-only.
    qdrant_url: str = field(default_factory=lambda: _env("CODE02_QDRANT_URL", "http://127.0.0.1:6333"))
    embed_model: str = field(default_factory=lambda: _env("CODE02_EMBED_MODEL", "nomic-embed-text"))
    semantic_memory: bool = field(
        default_factory=lambda: _env("CODE02_SEMANTIC_MEMORY", "true").lower()
        not in ("false", "0", "no"))
    # Phase 6 vision hook: Ollama vision model name (empty = disabled,
    # describe_screen stays honest instead of guessing). No download.
    vision_model: str = field(default_factory=lambda: _env("CODE02_VISION_MODEL", ""))
    # paths (created on demand, gitignored)
    data_dir: Path = field(default_factory=lambda: ROOT / "data")
    workspace_dir: Path = field(default_factory=lambda: ROOT / "workspace")
    assets_dir: Path = field(default_factory=lambda: ROOT / "assets")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "code02.db"

    @property
    def snapshots_dir(self) -> Path:
        return self.data_dir / "snapshots"

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"

    @property
    def vosk_model_dir(self) -> Path:
        return self.models_dir / "vosk-model-small-en-us-0.15"

    @property
    def piper_model(self) -> Path:
        return self.models_dir / "en_US-amy-medium.onnx"

    @property
    def mic_device(self) -> int | None:
        raw = _env("MIC_DEVICE")
        try:
            return int(raw) if raw else None
        except ValueError:
            return None

    wake_word: str = "02"
    wake_required: bool = field(
        default_factory=lambda: _env("CODE02_WAKE_REQUIRED", "true").lower()
        not in ("false", "0", "no"))
    # STT backend: auto (faster-whisper -> vosk) | faster-whisper | vosk
    stt_backend: str = field(default_factory=lambda: _env("CODE02_STT_BACKEND", "auto").lower())
    whisper_model: str = field(default_factory=lambda: _env("CODE02_WHISPER_MODEL", "base.en"))
    # TTS chain (Real Human Companion spec): edge -> kokoro -> piper -> pyttsx3.
    # Default voice: en-US-JennyNeural (neutral English). Emma stays
    # available via CODE02_EDGE_VOICE=en-GB-EmmaNeural etc.
    tts_backend: str = field(default_factory=lambda: _env("CODE02_TTS", "auto").lower())
    edge_voice: str = field(default_factory=lambda: _env("CODE02_EDGE_VOICE", "en-US-JennyNeural"))
    kokoro_voice: str = field(default_factory=lambda: _env("CODE02_KOKORO_VOICE", "af_heart"))
    # Seconds after a voice command during which the next utterance needs
    # no wake word (conversational follow-up). 0 disables.
    followup_seconds: float = field(
        default_factory=lambda: _env_float("CODE02_FOLLOWUP_SECONDS", 30))

    @property
    def whisper_dir(self) -> Path:
        return self.models_dir / "whisper"

    @property
    def kokoro_dir(self) -> Path:
        return self.models_dir / "kokoro"

    @property
    def kokoro_model(self) -> Path:
        return self.kokoro_dir / "kokoro-v1.0.int8.onnx"

    @property
    def kokoro_voices(self) -> Path:
        return self.kokoro_dir / "voices-v1.0.bin"

    @property
    def avatar_path(self) -> Path:
        return self.assets_dir / "avatar-02.jpg"

    def api_key(self, env_name: str) -> str:
        return _env(env_name)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
