# CODE-02 — Merged Master Plan

Combines:
1. **The Code-02 rebuild roadmap** (core → voice → routines → agents → companions)
2. **Zero Two Rust/Qdrant spec** (`zero_two_core_architecture_plan.txt` +
   `zero_two_vector_memory_specification.txt`, detailed in
   [`RUST_QDRANT_PLAN.md`](RUST_QDRANT_PLAN.md))
3. **Reverse-engineering discoveries** from OpenJarvis, DEWARAJ/JARVIS,
   AbuZar Jarvis (Flutter), AbuZar Ultron, modelscope-ultron,
   NastyRunner13/Ultron, Avinashb722/Jarvis, the original Code-02,
   the local `02` project, and thevoidkernel's Ultron build video.
   (frostihk/Ultron excluded: untrusted binary, no source.)

## Target architecture

```
┌─ Python frontend (unchanged contract) ──────────────────────────┐
│ HUD (PySide6) · Voice (Whisper ears / Emma voice) · Orchestrator │
│ fast paths · LLM tool loop · Blueprint · Arena                   │
└──────────────┬───────────────────────────────────────────────────┘
               │ IPC frames {id, target_daemon, action, timestamp, payload}
               │ errors    {code, retryable, message}
┌──────────────▼───────────────────────────────────────────────────┐
│ Daemons (Python modules now → Rust binaries later, same frames)  │
│  sys_control · fs_ops · net_ops · memory_engine                  │
└──────┬───────────────────────────────────┬──────────────────────┘
       │ TCP loopback → named pipes        │ REST
       ▼                                   ▼
  Windows OS hooks                    Qdrant (native binary)
  proc/files/windows/net              collections (below)
       ▲
  Ollama: bonsai-2:9b now → user's Qwen3.5-9B Fable GGUF later
          (Modelfile.example, CODE02_OLLAMA_MODEL — no code change)
```

## Combined phases

### Phase 1 — Clean core + spine + HUD + Arena + tests ✅ DONE
New `code02/` package; old Code-02 archived in `legacy/` (incl. its
unauthenticated API — never run). Tool registry SAFE/CONFIRM/BLOCKED,
SQLite memory, workspace jail + undo, SSRF-checked web, platform detect.
**RE sources:** `02` spine (main), NastyRunner Blueprint hash/diff + Arena.

### Phase 2 — Voice ✅ DONE
Whisper ears (faster-whisper `base.en`, beam-3 + Silero VAD) with Vosk
fallback; RMS VAD recorder; wake word "02" + mishearing variants;
**direct mode** (mouse side-button = push-to-talk, no wake word needed);
30 s follow-up window refreshed by any speech; barge-in with echo guard;
TTS chain Edge Emma (natural young female) → Piper → Kokoro-ONNX →
pyttsx3; gapless pre-synthesized sentence pipeline; mouse side buttons
toggle listening. Debug log at `data/logs/voice-debug.log`.
**RE sources:** `02` voice stack (Vosk/VAD/wake), AbuZar Ultron
(openWakeWord laziness, echo-by-measurement idea, proactive gating),
video (MIC ACTIVE pattern), DEWARAJ (browser-voice lessons — superseded).

### Phase 3 — IPC protocol + daemon interfaces (Python first)
Frame/error dataclasses (`code02/ipc.py`), in-process daemon modules
behind the same interface, orchestrator tools routed through clients,
graceful fallback when a daemon is down.
- `sys_control`: open_app, list_windows, focus_window, process info
  (port of original Code-02 `automation/windows.py` + `linux.py` concepts)
- `fs_ops`: workspace-jail list/read/write/stat (from tools.py today)
- `net_ops`: connectivity, port probe, public-IP check
  (port of original `cybersecurity` port-scan/phishing/hash as actions)
- `memory_engine`: Qdrant client (Phase 4)
**RE sources:** user spec §2/§5; OpenJarvis registries; DEWARAJ single
authoritative gate (one vocabulary only — the anti-drift lesson);
Avinash anti-patterns as guardrails (no shell=True, no god classes).

### Phase 4 — Qdrant memory engine (user spec, local mode)
Native Qdrant binary (31 MB, `tools/qdrant/`), no Docker/server ops.
Collections with payload indexes **before** ingestion:
`conversational_memory`, `system_telemetry`, `workflow_procedures`;
payload `{session_id, daemon_source, timestamp, category, content,
confidence_score, decay_weight}`. Dense (`nomic-embed-text`, 274 MB —
approved <1 GB) + sparse (BM25) hybrid via RRF fusion; scalar
quantization + on-disk memmap config; consolidated dedup-merge worker
(cos>0.92, decay pruning); snapshots to `data/snapshots/`;
semantic cache (cos>0.97, time/news excluded).
SQLite remains the exact store; Qdrant is the semantic layer.
Memory auto-classification into the 6 types (modelscope lesson):
`preference, error_recovery, correction, pattern, knowledge, life`.
L0 snippets → L1 → full fetch on top of search (modelscope).
Persona export/import: `SOUL.md`/`USER.md`/`AGENT.md` section-merge
(AbuZar Jarvis Hermes files + modelscope harness merge).
**RE sources:** user spec §3–4; modelscope (tiering, crystallization
gates, fingerprint incremental sync of chat logs); OpenJarvis
(knowledge RAG backends, fact extraction service).

### Phase 5 — Routines + morning digest + proactive engine
Scheduler (once/daily/weekly/monthly/interval/idle/startup) with
quiet hours + grace windows (from `02` routines engine);
**morning digest** wedge (OpenJarvis): scheduled spoken briefing from
calendar/news/tasks — sections → sources → LLM narrative → Emma voice;
proactive suggestions split *code decides when, LLM decides what*
(AbuZar Ultron), declarative rules with per-day dedup + voice yes/no
(AbuZar Jarvis), interpretable frequency-based suggestions (Avinash);
multi-command splitting + slot follow-ups ("open X and then Y…")
(DEWARAJ/Avinash); council-with-veto for deep/high-stakes queries —
researcher→builder→red-team→safety(veto)→synthesis, no-consensus =
show both sides (DEWARAJ); budgeted missions that **pause on
confirmation** and resume (DEWARAJ), planner verify-and-repair (`02`).
Macro learning v1: successful tool sequences recorded as
`workflow_procedures` points (feeds Phase 4 collection).

### Phase 6 — Rust daemons + full desktop/browser control
Cargo workspace `daemons/` (windows-gnu toolchain): `zt-common`
(frames, TCP→named-pipe transport, spawn_blocking, structured errors),
then `zt-fs-ops`, `zt-sys-control`, `zt-net-ops`, `zt-memory-engine`
(Qdrant REST). Lifecycle: `start-daemons.ps1`, health checks,
watchdog restart with backoff, Windows Scheduled Tasks at logon
(the Windows systemd). Desktop control from `02` + AbuZar
ghost_pilot lessons (pyautogui exists today): screenshot, UIA tree
observe→think→act with recovery loop (scroll/wait/back rotation,
AbuZar Jarvis), **browser via CDP approved-sites only** (port of
`02/browser/`: allowlist, sensitive-field refusal, never auto-submit).
Vision hook: screenshot→model description when a vision model is
configured (none downloaded by default; user's future model may serve).
Lockdown protocol (video): sleep + camera snapshot → Telegram alert.

### Phase 6.5 — Presence: clap-to-wake + startup auto-launch (from video review 2026-12-29)
Borrowed from Mr. Likely Gaming's JARVIS build (clap trigger + Startup
folder .bat) and Ale Stone's local-first JARVIS-Demo framing:
- **Clap-to-wake**: background double-clap detector (sounddevice +
  envelope transient detection, debounce/guard) → launches HUD if
  closed, or arms listening if open. Runs only when enabled
  (`CODE02_CLAP_WAKE=true`); false-positive guarded (min peak,
  inter-clap window, cooldown).
- **Startup auto-launch**: `tools/install-autostart.ps1` plants a
  Startup-folder shortcut to `tools/launch-02.vbs` (engines-up check
  included), uninstall via `-Remove`. Mirrors the video's .bat but
  reuses our proven launcher.
**RE sources:** Mr. Likely Gaming JARVIS-1121 tutorial (clap_start.py
pattern, shell:startup .bat); Ale Stone JARVIS-Demo (local privacy).

### Phase 7 — Skills, crystallization, companions, plugins
- **Skills as tools, dual format** (OpenJarvis): TOML step pipelines +
  `SKILL.md` frontmatter, catalog tool, signature/injection scan
  before enabling downloads; auto-discovery `TOOL`/`PLUGIN` dicts with
  never-raise validation (AbuZar Ultron loader pattern)
- **Skill crystallization** (modelscope): clusters of ≥5 related
  telemetry/workflow points → synthesized skill → provenance check
  (separate review, ≥0.8 grounded, 0 contradictions) → publish only if
  strictly better; every outcome logged (EvolutionRecord)
- **Macro replay** (AbuZar Jarvis): recorded action sequences replayed
  token-free, evicted on failure, relearned
- **Failure memory** (NastyRunner): dead-end postmortems reviewed
  before new attempts; merge/kill thresholds for self-changes
- **Phone companion**: notification-inbox triage (prioritized spoken
  summary, draft-never-send), floating overlay copilot concepts,
  Telegram remote with **owner pairing on explicit user action**
  (never first-sender auto-pair — AbuZar Ultron lesson), QR remote
  link (video) with expiring tokens, localhost/LAN auth always
- **Council/agents** (DEWARAJ + `02` org): specialist agents as
  Blueprint configs scored in Arena before promotion

## RE discoveries → where they land (checklist)

| Discovery (source) | Phase |
|---|---|
| Single TOML/env config + presets (OpenJarvis) | 1 ✅ (env) presets P7 |
| Decorator registries engines/agents/tools (OpenJarvis) | 1 ✅ |
| Complexity routing + failover cooldown + cache (DEWARAJ) | 1 ✅ |
| One permission vocabulary, no governance drift (DEWARAJ cautionary tale) | 1 ✅ guardrail |
| Single-flight turns, barge-in epochs (DEWARAJ) | 1–2 ✅ |
| Hash-chained audit concept (DEWARAJ) | 3 (ipc telemetry) |
| Council grounded veto + dissent surfacing (DEWARAJ) | 5 |
| Mission pause-on-confirm + budgets (DEWARAJ, `02`) | 5 |
| TOOL auto-discovery, unforgeable confirm tokens (AbuZar Ultron) | 3/6 (destructive ops) |
| Model ladder per-error cooldowns (AbuZar Ultron) | 1 ✅ router |
| Memory prompt budgeting: identity + index + on-demand recall (AbuZar Ultron, `02`) | 1 ✅ 4 (Qdrant recall) |
| Viseme lip-sync avatar (AbuZar Ultron) | cosmetic, backlog |
| UIA observe→think→act + recovery engine (AbuZar Jarvis) | 6 |
| Macro record/replay + evict-on-failure (AbuZar Jarvis) | 7 |
| Notification inbox triage, draft-never-send (AbuZar Jarvis) | 7 |
| Hermes SOUL/USER/AGENT.md files (AbuZar Jarvis) | 4 |
| Proactive rules + dedup + voice confirm (AbuZar Jarvis) | 5 |
| L0/L1/full tiered retrieval (modelscope) | 1 ✅ snippets, 4 full |
| Auto-classify memory types + dedup-merge + decay (modelscope) | 4 |
| Skill crystallization w/ provenance gates (modelscope) | 7 |
| Fingerprint incremental chat-log sync (modelscope) | 4 |
| Blueprint hash/diff + Arena + failure memory (NastyRunner) | 1 ✅, 7 |
| Deterministic-first routing, multi-command + slot filling (Avinash) | 1 ✅, 5 |
| ADB phone mirroring *concept* (Avinash) — proper listener app instead | 7 |
| Anti-patterns: god classes, committed secrets, shell=True, auth theater (Avinash/AbuZar) | guardrails, always |
| Morning digest wedge (OpenJarvis) | 5 |
| Connectors: one OAuth → Gmail/Calendar/Tasks (OpenJarvis) | 7 |
| Traces/telemetry SQLite from day one (OpenJarvis) | 1 ✅ actions log, 4 telemetry coll. |
| Layered sandbox: AST → Docker → CDP (OpenJarvis, `02`) | 6 |
| Windows service via scheduled task (OpenJarvis) | 6 lifecycle |
| Platform detect + Linux/Windows automation concepts (Code-02 orig.) | 1 ✅ detect, 3/6 port |
| Cybersecurity module: port scan/phishing/hash (Code-02 orig.) | 3 net_ops |
| Installer argv-only single copy (Code-02 orig. x3 → 1) | 6 sys_control |
| QR phone remote + lockdown protocol (video) | 5/6, 7 |
| Hermes Gadget SDK (Adolanium): physical ESP32/Pi gadget — **hold TALK button, release to send** (no wake word — explicitly "wake-word activation is not included"); pairing-code flow (approve code on device), on-screen approval cards for agent actions, ready/listening/thinking/speaking state screens. Firmware/Hermes-specific, but validates hold-to-talk as the proven pattern and gives the secure pairing design for the phone companion | 2 ✅ (hold-to-talk), 7 (pairing/approvals) |
| Hot-load new capability by voice (video) — confirm-gated + scanned, never raw exec | 7 |
| User spec: frames, structured errors, collections, indexes, quantization, snapshots, watchdog | 3, 4, 6 |

## Guardrails (never again)
- No shell/arbitrary-code tool; LLM-generated code never execs directly
- No committed secrets/state; state lives in `data/` (gitignored)
- No unauthenticated network surfaces; loopback + tokens only
- No fabricated data presented as real (fake telemetry = bug)
- One vocabulary per concept (permissions, memory, planning)
- Every phase: tests first-class, Arena score must not regress

## Downloads budget (user-approved, each <1 GB)
| Item | Size | Phase |
|---|---|---|
| windows-gnu Rust toolchain | ~300 MB | 6 (0 in annex) |
| Qdrant native binary | 31 MB | 4 |
| nomic-embed-text (Ollama) | 274 MB | 4 |
| crates.io deps | ~100–200 MB | 6 |
| **Total** | **<1 GB** | |

LLM model: none downloaded — user's own Qwen3.5-9B Fable GGUF later
via `Modelfile.example` → `CODE02_OLLAMA_MODEL`.

## Status
- Phase 1 ✅ · Phase 2 ✅ · Phase 3 ✅ · Phase 4 ✅ (Qdrant) ·
  Phase 5 ✅ (routines + digest + proactive + multi-command) ·
  Phase 6 ✅ (Rust daemons + screen/vision hooks + lockdown) ·
  Phase 6.5 ✅ (clap-to-wake + autostart) ·
  Phase 7 ✅ core (skills, macro replay, failure memory;
  phone companion = design stub, pairing protocol specified)
- Tests: 153 passing. Arena: 6/6.
