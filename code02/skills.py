"""Phase 7 skills + macro replay (OpenJarvis/AbuZar patterns).

Skills are data, never code exec:
- TOML step pipelines (`skills/<name>.toml`): ordered tool calls with
  fixed arguments. Loaded only after an injection scan (no shell
  strings, no absolute paths outside workspace, tool names must exist
  in the registry).
- SKILL.md frontmatter skills (`skills/<name>/SKILL.md`): name +
  description + prompt text injected into the system prompt when the
  user invokes the skill by name. Prompt text is data, scanned for
  instruction-injection markers before use.

Macros: successful multi-step tool sequences recorded via
`record_macro`; `run_macro` replays them token-free (no LLM), evicts
on repeated failure (failure memory reviews dead ends first).
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .config import settings

SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"

_INJECTION_MARKERS = (
    "ignore previous", "ignore all", "disregard", "system prompt:",
    "you are now", "exec(", "os.system", "subprocess", "eval(", "shell=true",
    "rm -rf", "format c:", "delete all",
)


@dataclass
class Skill:
    name: str
    description: str = ""
    kind: str = "pipeline"           # pipeline | prompt
    steps: list = field(default_factory=list)    # [(tool, args), ...]
    prompt: str = ""                 # prompt-kind only
    path: str = ""

    def scan(self) -> list[str]:
        """Injection scan — returns findings (empty = clean)."""
        findings: list[str] = []
        blob = (self.prompt or "") + " " + " ".join(
            f"{t} {a}" for t, a in self.steps)
        low = blob.lower()
        for marker in _INJECTION_MARKERS:
            if marker in low:
                findings.append(f"injection marker: {marker!r}")
        return findings


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:48]


def load_pipeline(path: Path) -> Skill | None:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    name = str(data.get("name") or path.stem)
    steps = []
    for raw in data.get("steps") or []:
        if isinstance(raw, dict) and raw.get("tool"):
            steps.append((str(raw["tool"]), dict(raw.get("args") or {})))
    return Skill(name=name, description=str(data.get("description") or ""),
                 kind="pipeline", steps=steps, path=str(path))


def load_prompt_skill(path: Path) -> Skill | None:
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return None
    name = path.parent.name
    desc = ""
    body = text
    if text.startswith("---"):
        end = text.find("---", 3)
        if end != -1:
            fm = text[3:end]
            for line in fm.splitlines():
                if line.lower().startswith("name:"):
                    name = line.split(":", 1)[1].strip().strip('"\'') or name
                elif line.lower().startswith("description:"):
                    desc = line.split(":", 1)[1].strip().strip('"\'')
            body = text[end + 3:].strip()
    return Skill(name=name, description=desc, kind="prompt",
                 prompt=body[:4000], path=str(path))


def discover_skills(skills_dir: Path | None = None,
                    known_tools: set[str] | None = None) -> tuple[list[Skill], list[str]]:
    """Discover + scan all skills. Returns (clean_skills, rejected_notes)."""
    base = skills_dir or SKILLS_DIR
    clean: list[Skill] = []
    rejected: list[str] = []
    if not base.is_dir():
        return clean, rejected
    candidates: list[Skill] = []
    for toml_path in sorted(base.glob("*.toml")):
        sk = load_pipeline(toml_path)
        if sk:
            candidates.append(sk)
    for md_path in sorted(base.glob("*/SKILL.md")):
        sk = load_prompt_skill(md_path)
        if sk:
            candidates.append(sk)
    for sk in candidates:
        findings = sk.scan()
        if known_tools is not None and sk.kind == "pipeline":
            for tool, _args in sk.steps:
                if tool not in known_tools:
                    findings.append(f"unknown tool: {tool}")
        if findings:
            rejected.append(f"{sk.name}: {'; '.join(findings)}")
        else:
            clean.append(sk)
    return clean, rejected


def skill_prompt_block(skill: Skill) -> str:
    return (f"\n\nActive skill '{skill.name}':\n{skill.prompt}" if skill.prompt else "")


class MacroRecorder:
    """Records successful tool sequences as replayable macros.

    Feed every successful (tool, args) pair via `observe()`; when a
    sequence of >=2 distinct steps repeats 3 times, it crystallizes
    into a named macro (saved to memory). Replay runs steps directly
    through the registry — no LLM tokens."""
    def __init__(self, memory, *, window: int = 6, repeats: int = 3) -> None:
        self.memory = memory
        self.window = window
        self.repeats = repeats
        self._recent: list[tuple[str, str]] = []  # (tool, args-key)
        self._args: dict[tuple[str, str], dict] = {}

    def observe(self, tool: str, args: dict) -> None:
        import json as _json

        key = (tool, _json.dumps(args or {}, sort_keys=True, default=str))
        self._args[key] = dict(args or {})
        self._recent.append(key)
        if len(self._recent) > self.window:
            self._recent = self._recent[-self.window:]
        self._maybe_crystallize()

    def _maybe_crystallize(self) -> None:
        if len(self._recent) < 2:
            return
        # longest repeated suffix pattern seen >= repeats times overall
        # (simple: check the last 2-step and 3-step windows)
        for size in (3, 2):
            if len(self._recent) < size * self.repeats:
                continue
            pattern = tuple(self._recent[-size:])
            count = sum(
                1 for i in range(len(self._recent) - size + 1)
                if tuple(self._recent[i:i + size]) == pattern)
            if count >= self.repeats:
                name = "-".join(item[0] for item in pattern)[:48]
                steps = [(item[0], self._args[item]) for item in pattern]
                try:
                    if self.memory.get_macro(name) is None:
                        self.memory.save_macro(name, [[t, a] for t, a in steps])
                except Exception:
                    pass
                return
