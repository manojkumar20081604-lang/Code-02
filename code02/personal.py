"""Personal profile trained-in for 02 (Path B: memory + persona, no
weight fine-tuning — see training/ for the deferred Unsloth plan).

Source: user-provided personal_memory_and_account_inventory.md
(31 Dec 2026). Conflicts resolved latest-wins:
- name: Manoj Kumar / Ayanokoji (older "Naveen Hassan" superseded)
- course: AI & Data Science 2nd year (older ECE superseded)
- phone: OPPO A58 (older Motorola Edge 50 Fusion superseded)
- OS: Windows 11 (Linux experiment ended)

Imported facts feed: facts_prompt_block (every LLM turn), greeting,
recall summaries, and Qdrant semantic search. NO secrets are stored
here — no emails, passwords, keys, or payment data (the inventory
itself confirms those were never exposed).
"""
from __future__ import annotations

# (key, value) — keys are stable snake_case fact keys.
FACTS: list[tuple[str, str]] = [
    ("name", "Manoj Kumar (also goes by Ayanokoji)"),
    ("country", "India"),
    ("course", "AI and Data Science, second year"),
    ("college_context", "P.T. Lee Chengalvaraya Naicker College of Engineering and Technology"),
    ("laptop", "Acer Nitro V 15 (ANV15-52): Intel i5-13420H, NVIDIA RTX 5050, 16 GB RAM, 512 GB WD SN740 NVMe, 1080p 165 Hz"),
    ("phone", "OPPO A58 on Airtel (current phone; earlier Motorola Edge 50 Fusion was corrected)"),
    ("os", "Windows 11 (tried Arch/Hyprland/GNOME earlier, chose to stay on Windows)"),
    ("interests", "AI, programming, computers, technology, gaming, startups, anime and creative projects"),
    ("traits", "Quick learner, curious about new technology, wants to improve technical and communication skills"),
    ("ambition", "Become a technology professional and build multiple startups"),
    ("startup_idea", "ATLAS - Industrial AI (solo, bootstrapped, free/open-source tools, India + international markets)"),
    ("project_code02", "02/Code-02: personal voice assistant (this system) — wake word 'Hey 02', Emma voice, local-first"),
    ("project_localai", "Local-AI: Tauri + React/TypeScript + Rust desktop app, LM Studio/Ollama backend, keep original UI, local-ai CLI like Claude Code"),
    ("project_phishguard", "PhishGuardAI: Flask backend port 5000, /api/v1/* routes, Firefox Manifest V3 extension"),
    ("gaming", "Free Fire on MSI App Player 5.22 (165 Hz, 1000 DPI, PC style Both); wants better headshot consistency, not FPS fixes"),
    ("anime", "Dark cinematic anime aesthetics; Aizen and One Piece themes; manhwa Tears on a Withered Flower"),
    ("companion", "Zero Two from Darling in the Franxx is 02's desktop companion image (pink hair, red horns, green eyes)"),
    ("aesthetic", "Likes cinematic, distinctive, anime-inspired creative writing and birthday websites"),
    ("answer_style", "Prefers simple direct answers, short unless detail asked; copy-paste-ready commands; step-by-step when stuck; sometimes explanations in Tamil"),
    ("exam_style", "For university exams: moderately detailed handwritten-style answers (~12-15 marks) with definitions, formulas, examples; avoid long bullet lists; no separate conclusion unless asked"),
    ("shopping", "Phone shopping India, Snapdragon only, realistic FPS/heating/battery, current prices not sale prices"),
    ("opencode", "OpenCode CLI on Windows works (big-pickle, NVIDIA nemotron tested); ~29 skills installed"),
    ("accounts_note", "ChatGPT Free plan; details above are from user-provided inventory, not live account access"),
]

PERSONA_BLOCK = """

About my lord (from his personal inventory — trust these over guesses).
IMPORTANT: never address him by name (no Manoj, no Ayanokoji) — always just "my lord".
- Second-year AI & Data Science student, India; quick learner, curious, building startups.
- Laptop: Acer Nitro V 15 (i5-13420H, RTX 5050, 16GB, 512GB SSD, 165Hz). Phone: OPPO A58 (Airtel).
- Answer style: simple and direct, SHORT unless he asks for detail; commands copy-paste ready; step-by-step when stuck; explain in Tamil when he asks.
- Exam answers: handwritten-style, ~12-15 marks, definitions/formulas/examples, no bloated lists, no conclusion unless asked.
- Projects: 02/Code-02 (this assistant), Local-AI (Tauri+React+Rust), PhishGuardAI (Flask :5000 + Firefox MV3), ATLAS Industrial AI startup (solo, bootstrapped, free tools).
- Tastes: anime (Aizen, One Piece, dark cinematic), manhwa, gaming (Free Fire on MSI App Player), Zero Two is my face.
- Address him as my lord. Never invent facts about him — if unsure, say so and ask.
"""


def import_profile(memory, *, semantic_store=None) -> int:
    """Store FACTS into SQLite facts (+ semantic points when provided).
    Returns number of facts stored. Idempotent (upsert by key)."""
    stored = 0
    for key, value in FACTS:
        try:
            memory.remember_fact(key, value)
            stored += 1
        except Exception:
            pass
        if semantic_store is not None:
            try:
                semantic_store(
                    f"{key}: {value}", session_id="personal-import",
                    category="preference" if key in ("interests", "anime", "aesthetic", "answer_style") else "knowledge",
                    daemon_source="personal-profile",
                    extra={"role": "user", "profile_key": key},
                )
            except Exception:
                pass
    return stored
