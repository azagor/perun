"""Process liveness: a terminated process is not alive, however its pid looks.

The dashboard showed a project "WORKING" with no window behind it because
``registry._pid_alive()`` treated a successful ``OpenProcess`` as proof of life.
On Windows a terminated process keeps its kernel object alive while any handle to
it is still open — and ``subprocess`` keeps exactly such a handle — so a closed
TUI terminal stayed "running" forever and the run reconciler never swept its row.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from perun import registry

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows process objects")


@windows_only
def test_a_finished_process_whose_handle_is_still_open_is_dead():
    """The reproduction: ``Popen`` holds the handle, so the object survives the exit.

    This is the state the tracker is in right after a TUI terminal closes: the
    process has exited, the pid cannot be reused yet because the object still
    exists, and ``OpenProcess`` still succeeds. Only the object's signalled state
    tells the truth.
    """
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=60)
    # The Popen handle is deliberately still open here: closing it would destroy the
    # process object and hide the bug. It is released when *proc* is collected.
    assert registry.pid_alive(proc.pid) is False


@windows_only
def test_a_running_process_is_alive():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert registry.pid_alive(proc.pid) is True
    finally:
        proc.kill()
        proc.wait(timeout=30)


def test_a_pid_that_never_existed_is_dead():
    assert registry.pid_alive(0) is False
    assert registry.pid_alive(-1) is False
    assert registry.pid_alive(0x7FFFFFF0) is False
