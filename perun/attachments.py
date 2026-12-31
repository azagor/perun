"""Pick a file for the chat, and hand its *path* back (no clipboard, no upload).

An image pasted into a terminal session travels through the OS clipboard as a
bitmap, and a busy TUI reports ``Clipboard read timed out.`` instead of attaching
it. A path is plain text: it pastes reliably, and the agent opens the file itself -
the only route that behaves the same in a short session and a very long one. A
browser cannot learn an absolute path from a file input (Chromium exposes only the
name), so the local server opens the operating system's own dialog and returns what
the operator chose. Nothing is read, copied or uploaded here: only the name of a file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

PICK_TIMEOUT = 90.0

#: One dialog at a time. The read blocks a thread-pool worker until the operator
#: answers, so a second click must not open a second window (and a third worker).
_LOCK = threading.Lock()

#: What the dialog offers. Images first because that is the case this exists for,
#: then the formats an agent opens by path just as well.
FILTERS = (
    "Files (*.png;*.jpg;*.jpeg;*.gif;*.webp;*.pdf;*.txt;*.log;*.md;*.csv;*.json)",
    "Images (*.png;*.jpg;*.jpeg;*.gif;*.webp)",
    "All files (*)",
)

_PS = r"""
Add-Type -AssemblyName System.Windows.Forms | Out-Null
$d = New-Object System.Windows.Forms.OpenFileDialog
$d.Title = 'Choose a file to hand to the agent'
$d.Filter = '__FILTERS__'
$d.CheckFileExists = $true
$d.Multiselect = $false
if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
    [Console]::Out.Write($d.FileName)
}
"""


def _script() -> str:
    """The dialog script. Plain replacement, because PowerShell is full of `{}`."""
    return _PS.replace("__FILTERS__", "|".join(FILTERS))


def _shell() -> str:
    for name in ("pwsh", "powershell"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _run_dialog(argv: list[str], timeout: float) -> str:
    proc = subprocess.run(
        argv, capture_output=True, text=True, timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return (proc.stdout or "").strip()


def pick_file(timeout: float = PICK_TIMEOUT, *, runner: Any = None) -> dict[str, Any]:
    """Open the OS file dialog and return the chosen absolute path.

    ``runner`` exists so the route can be tested without a window: it is handed the
    argv and must return the chosen path (or an empty string for "cancelled"). Every
    failure is a sentence, because the operator reads it in the composer.
    """
    if os.name != "nt":
        return {"ok": False,
                "reason": "a file dialog is Windows-only here; paste the file's path"}
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "reason": "a file dialog is already open"}
    try:
        return _pick(timeout, runner)
    finally:
        _LOCK.release()


def _pick(timeout: float, runner: Any) -> dict[str, Any]:
    """The dialog itself, with the single-flight lock already held by the caller."""
    script = _script()
    try:
        if runner is not None:
            chosen = str(runner(script) or "")
        else:
            shell = _shell()
            if not shell:
                return {"ok": False,
                        "reason": "no PowerShell here to show the file dialog"}
            chosen = _run_dialog([shell, "-NoProfile", "-STA", "-Command", script], timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "the file dialog was not answered in time"}
    except OSError as exc:
        return {"ok": False, "reason": f"could not show the file dialog: {exc}"}

    chosen = chosen.strip().strip('"')
    if not chosen:
        return {"ok": False, "reason": "cancelled", "cancelled": True}
    path = Path(chosen)
    if not path.is_file():
        return {"ok": False, "reason": f"that is not a file any more: {chosen}"}
    return {"ok": True, "path": str(path), "name": path.name}


if __name__ == "__main__":  # pragma: no cover - manual aid
    print(pick_file(), file=sys.stderr)
