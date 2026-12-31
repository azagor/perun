"""Hex detection: read from disk, never launch anything, never raise."""

from __future__ import annotations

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
