"""CODE-02 entry point.

  python main.py            CLI chat (default)
  python main.py --hud      Ultron-style HUD window
  python main.py --doctor   environment/provider check, then exit
  python main.py --arena    offline benchmark of the current blueprint
  python main.py --provider mock   deterministic offline brain (tests/demos)
"""
from __future__ import annotations

import argparse
import logging
import sys

from code02.app import build_agent, doctor_report
from code02.config import settings


def cli_confirm(prompt: str) -> bool:
    answer = input(f"[confirm] {prompt} [y/n] (n): ").strip().lower()
    return answer in ("y", "yes")


def run_cli(agent, memory, session: str, voice: bool) -> None:
    from rich.console import Console
    from rich.panel import Panel
    from rich.prompt import Prompt

    console = Console()
    console.print(Panel.fit(
        f"CODE-02 online. Provider: {settings.provider}\n"
        "Type 'exit' to quit. Wake word '02' is optional.",
        title="CODE-02", border_style="red"))

    voice_engine = None
    if voice:
        from code02.voice import VoiceEngine

        voice_engine = VoiceEngine()
        if not voice_engine.available():
            console.print("[red]Voice stack not installed yet — falling back to keyboard.[/red]")
            voice = False

    while True:
        try:
            if voice and voice_engine:
                console.print("[dim]Listening...[/dim]")
                try:
                    user_text = voice_engine.listen_batch(
                        on_event=lambda kind, msg: console.print(f"[dim][ear] {msg}[/dim]")
                        if kind == "heard" else None)
                except Exception as exc:  # noqa: BLE001
                    console.print(f"[red]Voice input failed: {exc}[/red]")
                    voice = False
                    continue
                console.print(f"[bold cyan]You:[/bold cyan] {user_text}")
            else:
                user_text = Prompt.ask("[bold cyan]You[/bold cyan]")
        except (KeyboardInterrupt, EOFError):
            console.print("\n[dim]Bye.[/dim]")
            break
        if user_text.strip().lower() in {"exit", "quit"}:
            break
        if not user_text.strip():
            continue
        try:
            reply = agent.run(user_text, session=session)
        except KeyboardInterrupt:
            agent.cancel_event.set()
            console.print("\n[yellow]Stopped.[/yellow]")
            continue
        if reply:
            console.print(Panel(reply, title="02", border_style="red"))
            if voice and voice_engine:
                voice_engine.speak(reply)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CODE-02 local assistant")
    parser.add_argument("--hud", action="store_true", help="launch the HUD window")
    parser.add_argument("--cli", action="store_true", help="force CLI (default)")
    parser.add_argument("--voice", action="store_true", help="voice loop (CLI mode)")
    parser.add_argument("--doctor", action="store_true", help="run diagnostics and exit")
    parser.add_argument("--arena", action="store_true", help="run offline Arena benchmark and exit")
    parser.add_argument("--provider", default=None,
                        help="provider pin: auto|magnitude|llama|ollama|mock|<cloud name>")
    parser.add_argument("--session", default="cli")
    parser.add_argument("--clear", action="store_true", help="clear this session's history first")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.provider:
        settings.provider = args.provider

    if args.arena:
        from code02.arena import run_arena

        result = run_arena(settings)
        print(f"Arena: {result['passed']}/{result['tasks']} passed "
              f"(score {result['score']:.0%}, blueprint {result['hash']})")
        for row in result["results"]:
            mark = "PASS" if row["passed"] else "FAIL"
            print(f"  [{mark}] {row['task']}: {row['detail']}")
        return 0 if result["score"] == 1.0 else 1

    confirmer = cli_confirm
    agent, memory = build_agent(confirmer=confirmer, provider=args.provider)

    if args.doctor:
        print(doctor_report(agent))
        return 0
    if args.clear:
        memory.clear_session(args.session)

    if args.hud:
        from code02.hud import run_hud

        run_hud(agent)
    else:
        run_cli(agent, memory, args.session, args.voice)
    return 0


if __name__ == "__main__":
    sys.exit(main())
