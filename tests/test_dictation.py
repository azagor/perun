"""Hex detection: read from disk, never launch anything, never raise."""

from __future__ import annotations

import json

import pytest

from perun import dictation


def _fake_hex(root, version="3.9.1", exe=True, cli=True):
    base = root / "hex"
    (base / "versions" / version).mkdir(parents=True)
    if exe:
        (base / "versions" / version / "hex.exe").write_bytes(b"MZ")
    if cli:
        (base / "bin").mkdir()
        (base / "bin" / "hex.com").write_bytes(b"MZ")
    (base / "current-version").write_text(version + "\n", encoding="utf-8")
    return base


def test_a_real_install_is_reported_with_its_executable_and_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("PERUN_HEX_ROOT", str(tmp_path / "hex"))
    base = _fake_hex(tmp_path)

    state = dictation.status()

    assert state["installed"] is True
    assert state["version"] == "3.9.1"
    assert state["exe"] == str(base / "versions" / "3.9.1" / "hex.exe")
    assert state["cli"] == str(base / "bin" / "hex.com")


def test_no_appdata_and_no_override_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.delenv("PERUN_HEX_ROOT", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)

    assert dictation.status() == {"installed": False, "version": "", "exe": "", "cli": ""}


def test_an_empty_support_folder_reads_as_not_installed(tmp_path, monkeypatch):
    monkeypatch.setenv("PERUN_HEX_ROOT", str(tmp_path / "hex"))
    (tmp_path / "hex").mkdir()

    assert dictation.status()["installed"] is False


def test_a_stale_receipt_whose_version_folder_is_gone_is_not_installed(tmp_path, monkeypatch):
    """`current-version` survives a manual delete; promising a shortcut would not."""
    monkeypatch.setenv("PERUN_HEX_ROOT", str(tmp_path / "hex"))
    base = _fake_hex(tmp_path)
    (base / "versions" / "3.9.1" / "hex.exe").unlink()

    state = dictation.status()

    assert state["installed"] is False
    assert state["version"] == "3.9.1", "the receipt is still reported, it is just not an install"


def test_a_receipt_that_names_a_path_is_never_followed(tmp_path, monkeypatch):
    """The version string names a directory, so it is validated like Hex's installer does."""
    monkeypatch.setenv("PERUN_HEX_ROOT", str(tmp_path / "hex"))
    base = _fake_hex(tmp_path)
    (base / "current-version").write_text("../../evil\n", encoding="utf-8")

    state = dictation.status()

    assert state["installed"] is False
    assert state["version"] == ""


def test_an_install_without_the_cli_still_counts(tmp_path, monkeypatch):
    """The GUI is the install; `bin\\hex.com` only matters for `hex mcp` later."""
    monkeypatch.setenv("PERUN_HEX_ROOT", str(tmp_path / "hex"))
    _fake_hex(tmp_path, cli=False)

    state = dictation.status()

    assert state["installed"] is True
    assert state["cli"] == ""


# --------------------------------------------------------------------------- #
# The Voice button: one fixed argv, four documented verbs, no shell
# --------------------------------------------------------------------------- #
class _Proc:
    def __init__(self, code=0, out="", err=""):
        self.returncode = code
        self.stdout = out
        self.stderr = err


def _fake_installed_hex(monkeypatch, proc=None):
    monkeypatch.setattr(dictation, "status", lambda: {
        "installed": True, "version": "3.9.1",
        "exe": "C:/hex/hex.exe", "cli": "C:/hex/hex.com",
    })
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return proc if proc is not None else _Proc(0, json.dumps({"version": 6, "status": "ok"}))

    monkeypatch.setattr(dictation.subprocess, "run", fake_run)
    return calls


def test_control_builds_one_fixed_argv(monkeypatch):
    calls = _fake_installed_hex(monkeypatch)

    res = dictation.control("start")

    assert res["ok"] is True
    argv, kwargs = calls[0]
    assert argv == ["C:/hex/hex.com", "dictation", "start", "--json"]
    assert "creationflags" in kwargs, "no console window for a command nobody is watching"
    assert kwargs.get("shell") is not True, "never a shell"


def test_control_refuses_a_verb_it_did_not_document(monkeypatch):
    """The verb list is the whole of the allowlist: nothing from a request is run."""
    _fake_installed_hex(monkeypatch)

    with pytest.raises(ValueError):
        dictation.control("rm -rf /")


def test_control_decodes_hex_as_utf8_whatever_the_locale(monkeypatch):
    """Hex answers in UTF-8; the locale codec would mangle it or raise."""
    calls = _fake_installed_hex(monkeypatch)

    dictation.control("start")

    _, kwargs = calls[0]
    assert kwargs.get("encoding") == "utf-8", kwargs
    assert kwargs.get("errors") == "replace", kwargs


def test_control_reports_a_hex_that_is_not_running(monkeypatch):
    _fake_installed_hex(monkeypatch, _Proc(3, err=json.dumps({
        "version": 6, "status": "error", "code": "not-running",
        "message": "Hex is not running; run `hex start`",
    })))

    res = dictation.control("start")

    assert res["ok"] is False
    assert res["code"] == "not-running"
    assert "not running" in res["message"]


def test_control_without_an_installed_hex_never_shells_out(monkeypatch):
    monkeypatch.setattr(dictation, "status", lambda: {
        "installed": False, "version": "", "exe": "", "cli": "",
    })

    def boom(*a, **k):  # pragma: no cover - must not run
        raise AssertionError("ran a CLI that is not installed")

    monkeypatch.setattr(dictation.subprocess, "run", boom)

    assert dictation.control("toggle")["code"] == "not-installed"
    assert dictation.launch()["code"] == "not-installed"


def test_control_degrades_when_hex_cannot_be_run(monkeypatch):
    _fake_installed_hex(monkeypatch)
    monkeypatch.setattr(dictation.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("denied")))

    res = dictation.control("stop")

    assert res["ok"] is False
    assert res["code"] == "unavailable"
    assert "denied" in res["message"]


def test_control_degrades_on_a_slow_hex(monkeypatch):
    _fake_installed_hex(monkeypatch)
    monkeypatch.setattr(
        dictation.subprocess, "run",
        lambda *a, **k: (_ for _ in ()).throw(dictation.subprocess.TimeoutExpired("hex", 1)),
    )

    res = dictation.control("stop")

    assert res["ok"] is False and res["code"] == "timeout"


def test_launch_opens_hex_and_says_so(monkeypatch):
    calls = _fake_installed_hex(monkeypatch)

    res = dictation.launch()

    assert res["ok"] is True and res["action"] == "launch"
    argv, _ = calls[0]
    assert argv == ["C:/hex/hex.com", "start", "--json"], "`hex start`, not a dictation verb"
