"""The repair tool's in-use guard: it must find OpenCode, never itself.

The tool refuses `--apply` while OpenCode is running, and it decides that by
process name. Its own command line contains the word "opencode" - and so does the
shell that launches it - so a name match alone made the tool find *itself* and
refuse every `--apply` with "close the desktop app", for an app that was never
open. The self-exclusion string was also the file's pre-rename name, so it never
matched anything.
"""

from __future__ import annotations

import os
import sys
import types

from tools import cleanup_opencode_pytest_projects as cleanup


class _Proc:
    def __init__(self, pid: int, name: str, cmdline: list[str]) -> None:
        self.pid = pid
        self.info = {"name": name, "cmdline": cmdline}


def _fake_psutil(monkeypatch, procs):
    module = types.SimpleNamespace(process_iter=lambda attrs=None: list(procs))
    monkeypatch.setitem(sys.modules, "psutil", module)


def test_the_tool_does_not_find_itself(monkeypatch):
    me = _Proc(os.getpid(), "python.exe",
               [sys.executable, "C:/dev/perun/tools/cleanup_opencode_pytest_projects.py"])
    _fake_psutil(monkeypatch, [me])

    assert cleanup._running_opencode() == []


def test_the_shell_that_runs_the_script_is_not_mistaken_for_the_app(monkeypatch):
    shell = _Proc(4242, "pwsh.exe",
                  ["pwsh.exe", "-Command",
                   "python tools/cleanup_opencode_pytest_projects.py --apply"])
    _fake_psutil(monkeypatch, [shell])

    assert cleanup._running_opencode() == []


def test_a_real_opencode_process_is_still_reported(monkeypatch):
    app = _Proc(40308, "opencode-desktop.exe", ["opencode-desktop.exe"])
    terminal = _Proc(39096, "pwsh.exe", ["pwsh.exe", "-NoExit", "-Command", "opencode"])
    _fake_psutil(monkeypatch, [app, terminal])

    assert cleanup._running_opencode() == [
        "opencode-desktop.exe (pid 40308)",
        "pwsh.exe (pid 39096)",
    ]


def test_only_pytest_temp_directories_are_doomed(monkeypatch):
    assert cleanup._is_pytest_temp(r"C:\Users\x\AppData\Local\Temp\pytest-of-x\pytest-12\p0")
    assert cleanup._is_pytest_temp("pytest-of-x/pytest-3/p0")
    assert not cleanup._is_pytest_temp(r"C:\my_apps\perun")
    assert not cleanup._is_pytest_temp(r"C:\Users\x\Documents\pytest-of-notes")
