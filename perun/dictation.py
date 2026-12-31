"""Local dictation for the orchestrator chat, through Hex when it is installed.

Hex (``anomalyco/hex``, free and MIT-licensed) is a global dictation app: hold a
shortcut, speak, and it types into whichever field has focus. That means the
composer of Perun's orchestrator chat needs no audio code of its own - it needs to
know whether the app is here, and, when the operator clicks the button Perun
draws, to ask Hex for a dictation and then leave the cursor in the composer so the
transcript lands where the question is.

What Perun will not do is guess. Hex's Windows install is per user and
self-updating: ``%APPDATA%\\hex`` holds ``current-version`` (the string its own
updater reads), ``versions\\<version>\\hex.exe`` (the app) and ``bin\\hex.com``
(the console entry point, which is also what ``hex mcp`` runs). Detection reads
exactly what the updater reads and never launches anything to ask - and it is
allowed to fail: no ``%APPDATA%``, a half-removed install, a stale receipt after a
manual delete all read as "not installed".

macOS and Linux installs are not detected. That is the same deliberate gap as
``chat_surface.app_path()``: Perun has no measured location for them, and a guessed
path is a wrong answer with a plausible shape.

``control()`` is the one place Perun executes a third-party binary for the
dashboard, so the argv is built here from a fixed verb list and nothing else
travels: no shell, no path from the request, no arguments. Exit codes are Hex's own
(the CLI documents 0 done, 1 refused, 2 usage, 3 not running), and a missing or
slow Hex degrades to a sentence the composer can show.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

APP = "hex"
APP_FOLDER = "hex"
EXE_NAME = "hex.exe"
CLI_NAME = "hex.com"
VERSION_FILE = "current-version"

#: The verbs Perun may pass to `hex dictation`, and nothing else: the argv is
#: built from this list, so no request can reach a shell or add an argument.
ACTIONS = ("start", "stop", "toggle", "cancel")

CONTROL_TIMEOUT = 30.0
LAUNCH_TIMEOUT = 90.0

# Hex's own installer validates the version the same way before it uses the
# string to name a directory, so anything else is not a receipt we wrote.
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,127}$")


def root() -> Path | None:
    """Hex's support directory, or ``None`` when this platform has no known one."""
    override = os.environ.get("PERUN_HEX_ROOT", "").strip()
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA", "").strip()
    if not appdata:
        return None
    return Path(appdata) / APP_FOLDER


def _version(base: Path) -> str:
    try:
        text = (base / VERSION_FILE).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text if _VERSION_RE.match(text) else ""


def status() -> dict[str, Any]:
    """``{installed, version, exe, cli}`` - read from disk, never from a launch.

    ``installed`` means the executable the receipt names is really there, so a
    stale ``current-version`` after a manual delete reads as "not installed"
    instead of promising a button that cannot work.
    """
    base = root()
    out: dict[str, Any] = {"installed": False, "version": "", "exe": "", "cli": ""}
    if base is None:
        return out
    name = _version(base)
    if not name:
        return out
    exe = base / "versions" / name / EXE_NAME
    cli = base / "bin" / CLI_NAME
    out["version"] = name
    out["exe"] = str(exe) if exe.is_file() else ""
    out["cli"] = str(cli) if cli.is_file() else ""
    out["installed"] = bool(out["exe"])
    return out


def _no_window() -> int:
    """Never flash a console window for a command nobody is waiting on."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _parse_reply(proc: "subprocess.CompletedProcess[str]") -> dict[str, Any]:
    """Hex answers with a versioned JSON object - on stdout, or on stderr when it refuses."""
    for blob in (proc.stdout, proc.stderr):
        try:
            parsed = json.loads(blob or "")
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _run(cli: str, argv: list[str], timeout: float) -> dict[str, Any]:
    """Run the CLI with an argv Perun built, and turn every failure into a sentence."""
    try:
        proc = subprocess.run(
            [cli, *argv],
            capture_output=True,
            # Hex answers in UTF-8; `text=True` alone would decode with the locale
            # codec (cp1252 here), which turns a message into mojibake and raises
            # UnicodeDecodeError on a byte cp1252 leaves undefined - a ValueError
            # that would escape the two handlers below and become a 500.
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_no_window(),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": "timeout", "message": "Hex did not answer in time."}
    except OSError as exc:
        return {"ok": False, "code": "unavailable", "message": f"could not run Hex: {exc}"}

    reply = _parse_reply(proc)
    code = str(reply.get("code") or "")
    message = str(reply.get("message") or "")
    if proc.returncode == 3 or code == "not-running":
        return {"ok": False, "code": "not-running",
                "message": message or "Hex is not running."}
    return {"ok": proc.returncode == 0,
            "code": code or ("ok" if proc.returncode == 0 else "failed"),
            "message": message}


def control(action: str, *, timeout: float = CONTROL_TIMEOUT) -> dict[str, Any]:
    """Ask Hex for a dictation, as its own shortcut would.

    ``start`` is idempotent - the CLI says repeating a command changes nothing - so
    a composer holding the wrong idea of the state still cannot start two
    recordings, and ``stop`` on an idle Hex is a no-op rather than an error.
    """
    if action not in ACTIONS:
        raise ValueError(f"unknown dictation action: {action!r}")
    cli = status()["cli"]
    if not cli:
        return {"ok": False, "action": action, "code": "not-installed",
                "message": "Hex is not installed."}
    out = _run(cli, ["dictation", action, "--json"], timeout)
    out["action"] = action
    return out


def launch(*, timeout: float = LAUNCH_TIMEOUT) -> dict[str, Any]:
    """Open Hex so a dictation can start (`hex start`, which waits until it answers).

    Only ever reached by an explicit click: ``dictation`` never launches the app,
    so without this a cold machine would answer "Hex is not running" and nothing
    more. Opening it can take a moment and a window appears; the composer puts the
    cursor back afterwards.
    """
    cli = status()["cli"]
    if not cli:
        return {"ok": False, "action": "launch", "code": "not-installed",
                "message": "Hex is not installed."}
    out = _run(cli, ["start", "--json"], timeout)
    out["action"] = "launch"
    return out
