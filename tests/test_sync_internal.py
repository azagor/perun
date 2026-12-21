"""Regression tests for the private repo's internal-sync helper.

The helper is version-controlled in ``perun_internal/tools/`` (it moves that
repo's own content) and is absent from a public clone, so these tests skip
there and run in the workspace where the internal overlay lives.

What they pin: the copy is an **overlay**. A destination file the source does
not have survives, because ``perun_internal`` holds documents the public
workspace never ships. The old implementation mirrored each directory
(``rmtree`` + ``copytree``), so a single reverse sync deleted them.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT_CANDIDATES = (
    Path(__file__).resolve().parent.parent.parent / "perun_internal" / "tools" / "sync-internal.py",
    Path(__file__).resolve().parent.parent / "tools" / "sync-internal.py",
)
SCRIPT = next((p for p in SCRIPT_CANDIDATES if p.exists()), SCRIPT_CANDIDATES[0])

pytestmark = pytest.mark.skipif(
    not SCRIPT.exists(),
    reason="the sync helper lives in perun_internal/tools/ and is absent on a clean clone")


def _tool():
    name = "perun_sync_internal"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # ``dataclasses`` resolves the defining module through ``sys.modules``
    # while the class body is being processed, so register before exec.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def repos(tmp_path):
    public = tmp_path / "perun"
    internal = tmp_path / "perun_internal"
    for repo in (public, internal):
        (repo / "docs").mkdir(parents=True)
        (repo / ".perun").mkdir()
        (repo / "docs" / "CHANGELOG.md").write_text("old\n", encoding="utf-8")
        (repo / ".perun" / "context-map.json").write_text("{}\n", encoding="utf-8")
    # Material that exists only in the private repo.
    (internal / "docs" / "AUDIT_2026-11-01.md").write_text("audit\n", encoding="utf-8")
    # A workspace change to carry back.
    (public / "docs" / "CHANGELOG.md").write_text("newer\n", encoding="utf-8")
    return public, internal


def _run(monkeypatch, *args):
    tool = _tool()
    monkeypatch.setattr(sys, "argv", ["sync-internal.py", *args])
    return tool.main()


def test_reverse_sync_overwrites_changes_and_keeps_internal_only_files(
        monkeypatch, repos, capsys):
    public, internal = repos
    rc = _run(monkeypatch, "--reverse", "--force",
              "--public", str(public), "--internal", str(internal))
    out = capsys.readouterr().out

    assert rc == 0
    assert (internal / "docs" / "CHANGELOG.md").read_text(encoding="utf-8") == "newer\n"
    assert (internal / "docs" / "AUDIT_2026-11-01.md").exists(), (
        "a reverse sync deleted a file that only perun_internal had")
    assert "kept" in out and "AUDIT_2026-11-01.md" in out


def test_the_copy_is_idempotent(monkeypatch, repos, capsys):
    public, internal = repos
    args = ("--reverse", "--force", "--public", str(public), "--internal", str(internal))
    _run(monkeypatch, *args)
    capsys.readouterr()
    _run(monkeypatch, *args)

    assert "0 added, 0 updated" in capsys.readouterr().out


def test_dry_run_reports_without_writing(monkeypatch, repos, capsys):
    public, internal = repos
    rc = _run(monkeypatch, "--reverse", "--force", "--dry-run",
              "--public", str(public), "--internal", str(internal))
    out = capsys.readouterr().out

    assert rc == 0
    assert "updated" in out and "CHANGELOG.md" in out
    assert (internal / "docs" / "CHANGELOG.md").read_text(encoding="utf-8") == "old\n"
    assert "nothing was written" in out


def test_prune_is_explicit_and_lists_what_it_removes(monkeypatch, repos, capsys):
    public, internal = repos
    audit = internal / "docs" / "AUDIT_2026-11-01.md"

    rc = _run(monkeypatch, "--reverse", "--force", "--prune", "--dry-run",
              "--public", str(public), "--internal", str(internal))
    out = capsys.readouterr().out
    assert rc == 0
    assert "removed" in out and "AUDIT_2026-11-01.md" in out
    assert audit.exists(), "a dry run deleted a file"

    _run(monkeypatch, "--reverse", "--force", "--prune",
         "--public", str(public), "--internal", str(internal))
    assert not audit.exists(), "--prune is the only mode that may delete"


def test_an_unconfirmed_prompt_aborts(monkeypatch, repos, capsys):
    public, internal = repos
    monkeypatch.setattr("builtins.input", lambda *a, **k: "n")
    rc = _run(monkeypatch, "--reverse",
              "--public", str(public), "--internal", str(internal))

    assert rc == 1
    assert (internal / "docs" / "CHANGELOG.md").read_text(encoding="utf-8") == "old\n"


def test_identical_roots_and_missing_repos_are_refused(monkeypatch, repos, capsys):
    public, internal = repos
    assert _run(monkeypatch, "--reverse", "--force",
                "--public", str(public), "--internal", str(public)) == 2
    capsys.readouterr()

    assert _run(monkeypatch, "--reverse", "--force",
                "--public", str(public), "--internal", str(public / "nope")) == 2
    assert "not found" in capsys.readouterr().err
