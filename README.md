# CODE-02

A local-first desktop AI assistant for Windows and Linux — one clean
core, one memory, one safety system.

CODE-02 v5 is a rebuild: the repo's original v3 generations (four
parallel REPLs, an unauthenticated Flask API, broken daemon/launchers)
are archived unchanged in [`legacy/`](legacy/README.md) — **do not run
them**. The live project is the `code02/` package at the root, built
from the proven spine of the sibling `02` project plus patterns
reverse-engineered from OpenJarvis, DEWARAJ/JARVIS, AbuZar's
Ultron/Jarvis, modelscope-ultron and NastyRunner13/Ultron.

## Run

```bash
py -m venv .venv
.venv\Scripts\activate        # Windows; Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env        # optional: cloud keys / provider pin
```

```bash
python main.py                # CLI chat (default)
python main.py --hud          # Ultron-style HUD window (02 avatar center)
python main.py --doctor       # platform + provider diagnostics
python main.py --arena        # offline benchmark of the current blueprint
python main.py --provider mock    # deterministic offline brain (no Ollama needed)
```

Ollama is the local floor (`http://localhost:11434`, model from
`CODE02_OLLAMA_MODEL`). Cloud profiles (OpenAI/Gemini/NVIDIA/DeepSeek/
Groq/OpenRouter) join automatically when their env key is present;
routing is complexity-based with failover + cooldown, and no single
vendor key is ever required at boot.

## Architecture

| Piece | File | Origin |
|---|---|---|
| Tool registry SAFE/CONFIRM/BLOCKED, validation, timeouts, audit log | `code02/tools_registry.py` | `02` spine |
| SQLite memory (conversations, facts, notes, actions; L0 snippets → full fetch) | `code02/memory.py` | `02` + modelscope tiering |
| Provider router (complexity routing, failover/cooldown, cache) | `code02/providers.py` | DEWARAJ + OpenJarvis |
| Blueprint (serializable agent config, content hash, diff) | `code02/blueprint.py` | NastyRunner13 |
| Arena (offline deterministic benchmark; score must stay 1.0) | `code02/arena.py` | NastyRunner13 |
| Single-loop orchestrator (fast paths → LLM tool loop, single-flight, cancel) | `code02/orchestrator.py` | `02` + DEWARAJ |
| Built-in tools (workspace-jail files + undo, safe calculator, web w/ SSRF checks) | `code02/tools.py` | `02` |
| Cross-platform OS detection | `code02/platform_detect.py` | Code-02 v3 `core/platform` |
| HUD (telemetry, avatar states, activity log, confirm dialogs, mic, drag&drop) | `code02/hud.py` | reference Ultron HUD video |
| Voice seam (honest unavailable until local stack lands) | `code02/voice.py` | — |

Safety contract: the model can never approve its own CONFIRM actions;
file tools are jailed to `workspace/`; writes are backed up for undo;
web/file content is wrapped as untrusted data; there is intentionally
no shell or arbitrary-code tool.

## Using your own model (GGUF)

CODE-02 talks to Ollama, so any Ollama model works — including a
custom GGUF you import yourself:

```bash
# 1. put your .gguf next to Modelfile.example (edit its FROM path)
ollama create fable-02 -f Modelfile.example
# 2. point CODE-02 at it in .env
CODE02_OLLAMA_MODEL=fable-02
```

Until then the default local brain is whatever `CODE02_OLLAMA_MODEL`
names in `.env` (currently `bonsai-2:9b` on the dev machine).
Time/calculation/platform/greeting questions never touch the LLM
(deterministic fast paths), so they answer instantly regardless of
model speed.

### Running a Hugging Face GGUF directly (llama.cpp, no Ollama)

The `llama` provider talks to a local `llama-server` (OpenAI-compatible)
serving a GGUF straight from the repo root:

```powershell
powershell -File tools\llama-server.ps1 start   # serves the GGUF on 127.0.0.1:8080
python main.py --provider llama
```

`.env` keys: `CODE02_LLAMA_URL` (default `http://127.0.0.1:8080/v1`) and
`CODE02_LLAMA_MODEL` (must match `llama-server --alias`).
`tools\llama-server.ps1 status|stop` manage the server.

### Qwen4 35B-A3B Uncensored via Magnitude (streams from SSD)

The `magnitude` provider talks to the local [Magnitude](https://magnitude.dev)
service, which runs Hugging Face models too large for 16 GB RAM by streaming
experts from the SSD. Install the CLI once, then pull the model:

```powershell
irm https://magnitude.dev/install.ps1 | iex    # CLI only, installs in ~/.magnitude
magnitude models pull "AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF:IQ2_XS"
powershell -File tools\magnitude.ps1 start      # serves on 127.0.0.1:10100
python main.py --provider magnitude
```

`.env` keys: `CODE02_MAGNITUDE_URL` (default
`http://127.0.0.1:10100/inference/v1`) and `CODE02_MAGNITUDE_MODEL` (an exact
ID from `http://127.0.0.1:10100/inference/v1/models`).
`tools\magnitude.ps1 status|stop` manage the service. Stop `llama-server`
first: the 35B model and Qwen 3.5 both want the GPU.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

## Status / phases

See [docs/MASTER_PLAN.md](docs/MASTER_PLAN.md) — the merged roadmap
(rebuild phases + Rust/Qdrant spec + reverse-engineering findings):

- [x] Phase 1 — clean core + spine + HUD + Arena + tests
- [x] Phase 2 — voice: wake word "02" + VAD + TTS chain (Whisper ears, Emma voice)
- [x] Phase 3 — IPC protocol + daemon interfaces (Python; TCP server live, in-process default)
- [ ] Phase 4 — Qdrant memory engine (collections, hybrid search, consolidation)
- [ ] Phase 5 — routines/scheduling + morning digest + proactive engine
- [ ] Phase 6 — Rust daemons + desktop/browser control + lifecycle
- [ ] Phase 7 — skills/crystallization + phone companion + plugins
