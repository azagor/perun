"""Whether a local dictation tool is installed, so the chat can say so.

Hex (``anomalyco/hex``, free and MIT-licensed) is not an integration Perun can
write code against: it is a global dictation app, and the text it types lands in
whichever field has focus. So Perun's side of it is *not doing anything* - and
saying so once, in the place where it is useful: the composer of the orchestrator
chat, which is a plain ``<textarea>`` and therefore a perfectly good dictation
target already.

What Perun needs is detection that is allowed to fail. No Hex, no ``%APPDATA%``,
a half-removed install, a receipt naming a version whose folder is gone: none of
those may raise, and none may turn the dashboard's health poll into a walk of a
136 MB install.

Hex's Windows install is per user and self-updating. ``%APPDATA%\\hex`` holds
``current-version`` (the string its own updater reads),
``versions\\<version>\\hex.exe`` (the app), ``bin\\hex.com`` (the console entry
point, which is also what ``hex mcp`` runs) and ``install.json`` (the receipt:
``{"app": "hex", "method": "direct"}``). Detection reads exactly what the updater
reads and never launches anything - starting the app to ask what version it is
would cost more than the answer is worth, and would not work in a service.

macOS and Linux installs are not detected. That is the same deliberate gap as
``chat_surface.app_path()``: Perun has no measured location for them, and a
guessed path is a wrong answer with a plausible shape.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

APP = "hex"
APP_FOLDER = "hex"
EXE_NAME = "hex.exe"
CLI_NAME = "hex.com"
VERSION_FILE = "current-version"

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
    instead of promising a panel that cannot open.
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
