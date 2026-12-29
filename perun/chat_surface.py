"""Which surface opens a project's chat: a terminal, VS Code, or the OpenCode app.

Perun can start a chat in three places, and which one is right belongs to the
project, not to the dashboard:

``tui``
    A terminal Perun opens and tracks (the original path: ``runs.standalone``
    with a ``PERUN_RUN_UID`` marker, so Stop closes that window).
``vscode``
    The VS Code companion's terminal, which only exists while the project is
    linked (``ide.vscode_linked``).
``app``
    The OpenCode desktop app. Perun creates the session exactly as it does for
    a terminal, records it as a run with ``surface='app'``, and the app's own
    plugin opens that session's tab. Nothing is spawned here: the app is the
    operator's, so Stop interrupts the turn instead of killing a process.

Resolution is deliberately ordered and total:

1. the project's own ``chat_surface`` (an empty value means "inherit");
2. the legacy VS Code link — a project linked with ``launch_mode ==
   "vscode-terminal"`` has been asking for that surface since v0.14, and an
   upgrade must not move it to a terminal;
3. the machine-wide ``Settings.default_chat_surface``;
4. ``tui``.

A surface that cannot work right now degrades to ``tui`` **with a reason** — a
linked-but-unlinked VS Code or a missing app must produce a sentence, never a
Run button that silently does nothing. The module stays free of I/O so the rules
are unit-tested; :func:`available` is the only filesystem probe and the caller
passes its answer in.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Mapping

#: The values ``projects.chat_surface`` and ``Settings.default_chat_surface``
#: may hold. ``""`` is "inherit" and is never a resolved surface.
SURFACES = ("tui", "vscode", "app")

#: What every downgrade and every empty configuration ends at.
DEFAULT_SURFACE = "tui"

#: The executable's name, used to find the app and to attribute its window.
APP_PROCESS = "opencode-desktop.exe"

#: Inputs accepted from stored projects/settings. The historical
#: ``ide.launch_mode`` spellings are here so a linked project keeps working
#: without a migration.
_ALIASES = {
    "": "",
    "tui": "tui",
    "terminal": "tui",
    "external-terminal": "tui",
    "vscode": "vscode",
    "vscode-terminal": "vscode",
    "app": "app",
    "desktop": "app",
    "desktop-app": "app",
    "opencode": "app",
    "opencode-app": "app",
}


def normalize(value: Any) -> str:
    """A stored value as a surface, or ``""`` when it names none."""
    return _ALIASES.get(str(value or "").strip().lower(), "")


def app_path() -> str:
    """The installed OpenCode desktop executable, or ``""``.

    ``PERUN_APP_EXE`` wins (a per-user install, a relocated build, or a test),
    then the per-user install directory, then ``PATH``. Deliberately no
    registry or shortcut lookup: launching an uninstaller stub found in a
    Start-menu folder would be worse than reporting the app missing.
    """
    explicit = os.environ.get("PERUN_APP_EXE", "").strip()
    if explicit and Path(explicit).is_file():
        return str(Path(explicit))
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        candidate = Path(local) / "Programs" / "ai.opencode.desktop" / APP_PROCESS
        if candidate.is_file():
            return str(candidate)
    found = shutil.which(APP_PROCESS) or shutil.which("opencode-desktop")
    return found or ""


def available() -> bool:
    """Whether the desktop app can be opened on this machine."""
    return bool(app_path())


def resolve(project: Mapping[str, Any] | None,
            default_surface: str = DEFAULT_SURFACE, *,
            app_available: bool = True) -> dict[str, Any]:
    """The surface a project's chat opens in, and why.

    Returns ``{"surface", "source", "reason"}``. ``source`` is where the value
    came from (``project``, ``legacy``, ``default`` or ``fallback``) so the UI
    can say "inherited from Settings" instead of guessing; ``reason`` is empty
    unless a preference had to be downgraded.
    """
    project = project or {}
    ide = project.get("ide")
    if not isinstance(ide, Mapping):
        ide = {}
    linked = bool(ide.get("vscode_linked"))

    # The legacy link is only a *default*: an explicit project value above it
    # always wins, and it never overrides an inherited settings value.
    legacy = ""
    if linked and normalize(ide.get("launch_mode")) == "vscode":
        legacy = "vscode"

    for raw, source in (
        (project.get("chat_surface"), "project"),
        (legacy, "legacy"),
        (default_surface, "default"),
    ):
        surface = normalize(raw)
        if not surface:
            continue
        if surface == "vscode" and not linked:
            return {"surface": "tui", "source": source,
                    "reason": "VS Code is not linked for this project"}
        if surface == "app" and not app_available:
            return {"surface": "tui", "source": source,
                    "reason": "the OpenCode app is not installed"}
        return {"surface": surface, "source": source, "reason": ""}
    return {"surface": DEFAULT_SURFACE, "source": "fallback", "reason": ""}
