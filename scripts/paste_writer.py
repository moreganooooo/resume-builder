"""
paste_writer.py — Lets any chat app stand in for the API, by copy and paste.

For someone with no key, no quota left, or a chat app that writes better. The
answer goes through the same checks as one from the API, so where it came from
doesn't matter.
"""

import json
import shutil
import subprocess  # nosec B404 -- fixed commands, no shell
import sys

import cli_art

_COPY = (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["clip.exe"])
_PASTE = (
    ["pbpaste"],
    ["wl-paste"],
    ["xclip", "-selection", "clipboard", "-o"],
    ["powershell.exe", "-command", "Get-Clipboard"],
)
SKIP = "s"


def _tool(options) -> list[str] | None:
    return next((cmd for cmd in options if shutil.which(cmd[0])), None)


def available() -> bool:
    """Needs a person at the keyboard and a clipboard this can reach."""
    return bool(sys.stdin.isatty() and _tool(_COPY) and _tool(_PASTE))


def _copy(text: str) -> None:
    subprocess.run(  # nosec B603
        _tool(_COPY) or [], input=text.encode("utf-8"), check=True, timeout=10
    )


def _paste() -> str:
    done = subprocess.run(  # nosec B603
        _tool(_PASTE) or [], capture_output=True, check=True, timeout=10
    )
    return done.stdout.decode("utf-8", errors="replace")


def prompt(system: str, contents: str, schema: dict) -> str:
    return (
        f"{system}\n\n{contents}\n\n=== HOW TO ANSWER ===\n"
        "Reply with one JSON object in a code block and nothing else. It must "
        f"follow this schema:\n{json.dumps(schema, ensure_ascii=False)}"
    )


def ask(system: str, contents: str, schema: dict) -> str | None:
    """The chat app's answer as text, or None when the person skips."""
    question = prompt(system, contents, schema)
    try:
        _copy(question)
        cli_art.print_literal(
            "\n  The question is on your clipboard.\n"
            "    1. Start a new chat in any chat app and paste it in.\n"
            "    2. Copy the whole reply.\n"
            "    3. Come back here and press Enter.\n"
            "  It includes your first name, town and work history, and the job "
            "posting, but not your email or phone number."
        )
        while True:
            typed = input(
                f"  Press Enter when the reply is copied, or {SKIP} to skip: "
            )
            if typed.strip().lower() == SKIP:
                return None
            reply = _paste()
            if reply.strip() == question.strip():
                cli_art.print_literal("  That's still the question. Copy the reply.")
                continue
            # Chat apps like to add a sentence before or after the answer.
            answer = reply[reply.find("{") : reply.rfind("}") + 1]
            if _is_answer(answer, schema):
                return answer
            cli_art.print_literal(
                "  That isn't a complete answer. Copy the whole reply, from the "
                "first { to the last }."
            )
    except (EOFError, OSError, subprocess.SubprocessError):
        return None


def _is_answer(answer: str, schema: dict) -> bool:
    try:
        found = json.loads(answer)
    except ValueError:
        return False
    return isinstance(found, dict) and all(k in found for k in schema["required"])
