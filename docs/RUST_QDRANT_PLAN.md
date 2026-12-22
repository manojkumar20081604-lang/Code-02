# Zero Two — Rust Daemons + Qdrant Implementation Plan (adapted for Windows)

Source specs: `zero_two_core_architecture_plan.txt`, `zero_two_vector_memory_specification.txt`
(user-authored). This file is the executable plan for `Projects/Code-02`.

## Verified environment (2026-12-11)

| Item | State |
|---|---|
| Rust | ✅ 1.100.1 installed, host `x86_64-pc-windows-msvc` |
| MSVC linker (`link.exe`) | ❌ absent (no Visual Studio) → build via **windows-gnu toolchain** (`rustup toolchain install stable-x86_64-pc-windows-gnu`, bundles MinGW gcc/ld, <1 GB — approved) |
| Docker | ❌ absent → Qdrant runs as **native Windows binary** |
| Qdrant | latest `v1.20.3`, asset `qdrant-x86_64-pc-windows-msvc.zip` (**31 MB**) |
| Python | 3.11.6, `socket.AF_UNIX` **unavailable** → IPC transport = TCP loopback now, named pipes later |
| Ollama models | `bonsai-2:9b` (local), `glm-5.3-flash:cloud` — embeddings via `nomic-embed-text` pull (274 MB, <1 GB — approved) |
| Future LLM | user's own `Qwen3.5-9B-...-Q5_K_S.gguf` via `Modelfile.example` → `CODE02_OLLAMA_MODEL` |

## Architecture target

```
Python frontend (existing, Phase 1 per spec — unchanged)
  HUD / voice / orchestrator
        │  IPC frames: {id, target_daemon, action, timestamp, payload}
        │  errors:     {code, retryable, message}
        ▼
┌──────────────┬──────────────┬──────────────┬──────────────────┐
│ sys_control  │   fs_ops     │   net_ops    │  memory_engine   │
│ Rust daemon  │ Rust daemon  │ Rust daemon  │ Rust daemon      │
│ proc/open/   │ jail read/   │ ping/health/ │ → Qdrant REST    │
│ windows      │ write/stat   │ ports        │ (hybrid search)  │
└──────────────┴──────────────┴──────────────┴────────┬─────────┘
                                              Qdrant (native binary)
                                              127.0.0.1:6333 REST / 6334 gRPC
                                              collections:
                                                conversational_memory
                                                system_telemetry
                                                workflow_procedures
```

Transport today: **TCP loopback, one port per daemon** (7701 sys_control,
7702 fs_ops, 7703 net_ops, 7704 memory_engine), newline-delimited JSON
frames. Named pipes (`\\.\pipe\zerotwo.<daemon>`) replace TCP later on
Windows without changing the frame protocol. Linux equivalent: AF_UNIX
via `cfg(unix)` — same code, `#[cfg]` transport selection.

## Stages (each ends working + tested)

### Stage 0 — Toolchain + Qdrant (downloads, approved)
- `rustup toolchain install stable-x86_64-pc-windows-gnu`
- Download Qdrant binary → `tools/qdrant/`, data in `data/qdrant/`
- `ollama pull nomic-embed-text`
- Start Qdrant, health-check `/collections`

### Stage 1 — IPC protocol in Python (no behavior change yet)
- `code02/ipc.py`: `Frame`, `DaemonError` (`code`, `retryable`, `message`),
  `DaemonClient` (TCP transport, request-id multiplexing, timeouts),
  in-process fallback transport with identical interface
- Python daemon modules behind the same interface:
  `sys_control` (open_app/list_windows/focus from tools.py),
  `fs_ops` (workspace jail read/write/list/stat),
  `net_ops` (public-IP check, port probe, ping),
  `memory_engine` (Qdrant client, see Stage 2)
- Orchestrator tools route via clients; in-process fallback if a daemon
  is down (graceful degradation, structured error surfaced honestly)

### Stage 2 — Qdrant memory engine (spec §2–4)
- Create 3 collections **with payload indexes first**
  (`category`, `daemon_source`, `session_id` keyword; `timestamp` integer)
- Point payload: `session_id`, `daemon_source`, `timestamp`, `category`
  (`preference|action_log|error_recovery|knowledge`), `content`,
  `confidence_score`, `decay_weight`
- Vectors: dense `nomic-embed-text` (768-dim) + sparse (BM25-style)
  → Qdrant query fusion (RRF). Scalar quantization + `on_disk=True`
  (memmap) in collection config
- `semantic_search` tool (top-k, filters by category/daemon),
  `memory_store` tool; SQLite stays the exact/factual store,
  Qdrant is the semantic layer (modelscope L0/L1 pattern on top)
- **Consolidation worker** (background thread): cosine >0.92 duplicates
  merged (keep newest, decay-weight bump), low-decay old points pruned
- **Snapshots**: Qdrant snapshot API → `data/snapshots/` (fallback: dir copy)
- **Semantic cache**: in-memory recent query embeddings; cosine >0.97
  on same session returns cached answer (time/news queries excluded)

### Stage 3 — Rust daemons (spec §2–3, §5)
Workspace `daemons/` (Cargo):
- `zt-common`: frame/error types (serde), TCP line server, `spawn_blocking`
  offload, structured error mapping
- `zt-fs-ops`: jail-enforced list/read/write/stat/copy (workspace root arg)
- `zt-sys-control`: process list, open app by name (Windows), window focus
- `zt-net-ops`: ping/connectivity, TCP port probe, public-IP echo check
- `zt-memory-engine`: Qdrant REST client (upsert/search/delete/snapshot)
- Each: `tokio` listener, per-connection task, graceful SIGTERM/Ctrl-C drain,
  `RUST_LOG` tracing, `/health`-style `ping` action
- `cargo test` per crate; Python integration test talks to real binaries

### Stage 4 — Lifecycle (spec §5, Windows-adapted systemd)
- `tools/start-daemons.ps1`: starts Qdrant + 4 daemons, health-checks,
  writes PID/log files under `data/logs/`
- Optional: Windows Scheduled Tasks (at-logon) registering each daemon
  with restart-on-failure; supervisor loop in Python restarts crashed
  daemons (watchdog, backoff) and logs structured events to
  `system_telemetry`
- Stop script drains gracefully, no orphan sockets

### Stage 5 — Cutover
- Orchestrator tools default to Rust daemons (env `CODE02_DAEMON_TRANSPORT=tcp|inprocess`)
- Python daemon modules remain as fallback + reference
- README/STATUS updated; full test suite incl. daemon integration
  (skipped cleanly when binaries/Qdrant absent)

## Non-goals (this plan)
- No LLM/model downloads beyond `nomic-embed-text` (274 MB) — user's
  future Qwen3.5-9B Fable GGUF plugs in via `Modelfile.example`
- No Docker (native Qdrant binary instead)
- No bincode yet: JSON frames first (debuggable); bincode feature-flagged
  later behind the same protocol
- No cloud anything: Qdrant + daemons are loopback-only

## Risks / honest notes
- windows-gnu toolchain builds: some crates need `gcc` from the toolchain
  (bundled) — pure-Rust crates chosen to avoid C build scripts where possible
- Bonsai LLM slowness is unchanged by this plan (separate problem;
  fast paths + streaming already mitigate perceived latency)
- Qdrant local server process must be running for semantic memory;
  without it, memory falls back to SQLite keyword search (existing behavior)
