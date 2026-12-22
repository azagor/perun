"""Regression tests for the release-script changelog promotion."""

from __future__ import annotations

import datetime
import json
import sys

import pytest

import tools.release as release


def _write_changelog(tmp_path, text: str):
    docs = tmp_path / "docs"
    docs.mkdir()
    path = docs / "CHANGELOG.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_bump_version_sources_updates_all_shipped_versions(tmp_path, monkeypatch):
    """The release must keep __init__, pyproject, installer, and CODEMAP in sync."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    (tmp_path / "perun").mkdir()
    (tmp_path / "perun" / "__init__.py").write_text(
        '__version__ = "0.1.0"\n', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "perun"\nversion = "0.1.0"\n', encoding="utf-8")
    (tmp_path / "installer").mkdir()
    (tmp_path / "installer" / "PerunSetup.iss").write_text(
        '#define MyAppVersion "0.1.0"\n', encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "CODEMAP.md").write_text(
        'Package docstring + `__version__` (`"0.1.0"`).\n', encoding="utf-8")

    release.bump_version_sources("1.2.3")

    assert '__version__ = "1.2.3"' in (
        tmp_path / "perun" / "__init__.py").read_text(encoding="utf-8")
    assert 'version = "1.2.3"' in (
        tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert '#define MyAppVersion "1.2.3"' in (
        tmp_path / "installer" / "PerunSetup.iss").read_text(encoding="utf-8")
    assert '`"1.2.3"`' in (
        tmp_path / "docs" / "CODEMAP.md").read_text(encoding="utf-8")


def test_changelog_rewrite_keeps_lf_line_endings(tmp_path, monkeypatch):
    """The release must not leave CRLF in the working tree on Windows.

    ``Path.write_text`` translates ``\\n`` to ``os.linesep``, so every release used
    to write the changelog (and the technical docs, and CODEMAP) as CRLF even
    though ``.gitattributes`` commits them as LF. ``git status`` then showed them
    modified with an empty diff, and exact-string edits against those files failed.
    """
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    path = tmp_path / "docs" / "CHANGELOG.md"
    path.parent.mkdir()
    path.write_bytes(b"# Perun - Changelog\n\n## Unreleased\n\n### Added\n\n- New thing\n")

    release.changelog_unreleased_to_version("0.9.0")

    assert b"\r\n" not in path.read_bytes()


def test_changelog_moves_unreleased_body_into_new_version(tmp_path, monkeypatch):
    """Unreleased entries must end up under the new version, not a new Unreleased."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    path = _write_changelog(tmp_path, """# Perun — Changelog

## Unreleased

### Added

- New thing

## v0.8.34

*Released 2026-10-29.*

### Fixed

- Old thing
""")
    release.changelog_unreleased_to_version("0.9.0")
    text = path.read_text(encoding="utf-8")
    today = datetime.date.today().strftime("%Y-%m-%d")
    assert f"## v0.9.0\n\n*Released {today}.*" in text
    unreleased, version = text.split("## v0.9.0", 1)
    assert "New thing" not in unreleased
    assert "New thing" in version
    assert "Old thing" in version
    assert release.UNRELEASED_PLACEHOLDER in unreleased


def test_changelog_empty_unreleased_creates_version_section(tmp_path, monkeypatch):
    """An empty Unreleased section still creates a clean version section."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    path = _write_changelog(tmp_path, """# Perun — Changelog

## Unreleased

_No unreleased changes yet._

## v0.8.34

*Released 2026-10-29.*
""")
    release.changelog_unreleased_to_version("0.9.0")
    text = path.read_text(encoding="utf-8")
    assert release.UNRELEASED_PLACEHOLDER in text
    assert "## v0.9.0" in text
    version_block = text.split("## v0.9.0", 1)[1].split("## v0.8.34", 1)[0]
    assert release.UNRELEASED_PLACEHOLDER not in version_block


def test_changelog_is_idempotent_for_existing_version(tmp_path, monkeypatch):
    """Re-running the same release must not rewrite the file."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    original = """# Perun — Changelog

## Unreleased

_No unreleased changes yet._

## v0.9.0

*Released 2026-10-29.*
"""
    path = _write_changelog(tmp_path, original)
    release.changelog_unreleased_to_version("0.9.0")
    assert path.read_text(encoding="utf-8") == original


def test_docs_gate_checks_traceability_and_anchors(tmp_path, monkeypatch):
    """A tag is immutable, so CODEMAP drift must fail the release first."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    calls = []
    monkeypatch.setattr(release, "run",
                        lambda cmd, cwd=None, check=True, **kw: calls.append(cmd))

    release.docs_gate()

    assert [c[3:] for c in calls] == [["docs", "audit", "perun"],
                                      ["validate-docs", "perun"]]
    assert all(c[:3] == [sys.executable, "-m", "perun"] for c in calls)


def test_docs_gate_shows_what_the_audit_found(tmp_path, monkeypatch):
    """A silent "[OK]" beside a captured report tells the operator nothing."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    echoed = []
    monkeypatch.setattr(release, "run",
                        lambda cmd, cwd=None, check=True, echo=False: echoed.append(echo))

    release.docs_gate()

    assert echoed == [True, True]


def test_docs_gate_aborts_the_release_when_an_issue_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "PUBLIC", tmp_path)

    def failing(cmd, cwd=None, check=True, **kw):
        raise SystemExit(1)

    monkeypatch.setattr(release, "run", failing)

    with pytest.raises(SystemExit):
        release.docs_gate()


def test_the_test_step_echoes_the_suite_and_passes_no_quiet_flag(monkeypatch):
    """v0.22.1's log said "Running test suite..." and then nothing.

    ``run()`` captured stdout and only printed it on failure, so the summary pytest
    had just produced was discarded. The step now asks for ``echo`` and runs
    ``TEST_COMMAND`` unchanged — no extra ``-q`` (pytest.ini sets one already, and
    ``-qq`` suppresses the summary line).
    """
    calls = []
    monkeypatch.setattr(release, "run",
                        lambda cmd, cwd=None, check=True, **kw: calls.append((cmd, kw)))

    release.run_tests()

    assert len(calls) == 1
    cmd, kw = calls[0]
    assert cmd == release.TEST_COMMAND
    assert kw.get("echo") is True
    assert "-q" not in cmd and "--quiet" not in cmd


def test_run_echo_forwards_the_commands_own_output(capfd):
    """The real helper, not a stub: a child's stdout must reach the caller's.

    ``capfd``, not ``capsys``: the child writes to the process's stdout file
    descriptor, bypassing Python's ``sys.stdout`` — which is precisely why echoing
    has to be done by not capturing, and why the release log shows the summary.
    """
    release.run([sys.executable, "-c", "print('2451 passed, 10 skipped')"], echo=True)

    assert "2451 passed, 10 skipped" in capfd.readouterr().out


def test_run_echo_still_aborts_on_a_failing_command():
    """Echoing must not turn a failed suite into a green-looking release."""
    with pytest.raises(SystemExit):
        release.run([sys.executable, "-c", "import sys; sys.exit(3)"], echo=True)


def test_the_release_does_not_silence_the_test_summary():
    """pytest.ini already sets ``-q``; a second one is ``-qq`` and hides the counts.

    v0.22.0's release log said "Running test suite..." and then nothing, which is
    exactly the report a release should not produce.
    """
    assert "-q" not in release.TEST_COMMAND
    assert "--quiet" not in release.TEST_COMMAND
    assert "tests/" in release.TEST_COMMAND


def test_sync_script_prefers_the_private_repo_and_falls_back_to_the_workspace(
        tmp_path, monkeypatch):
    """The helper lives in perun_internal/tools/; the old workspace path still works."""
    public = tmp_path / "perun"
    internal = tmp_path / "perun_internal"
    (internal / "tools").mkdir(parents=True)
    (public / "tools").mkdir(parents=True)
    monkeypatch.setattr(release, "PUBLIC", public)
    monkeypatch.setattr(release, "INTERNAL", internal)

    with pytest.raises(SystemExit) as exc:
        release.sync_script()
    assert "sync-internal.py" in str(exc.value)

    workspace_copy = public / "tools" / "sync-internal.py"
    workspace_copy.write_text("legacy\n", encoding="utf-8")
    assert release.sync_script() == workspace_copy

    private_copy = internal / "tools" / "sync-internal.py"
    private_copy.write_text("canonical\n", encoding="utf-8")
    assert release.sync_script() == private_copy, (
        "the version-controlled copy in perun_internal must win")


def test_release_refuses_without_the_owner_workspace_marker(tmp_path, monkeypatch, capsys):
    """The private marker keeps the control project visible on the owner's dashboard."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)

    assert release.check_owner_marker() is False
    err = capsys.readouterr().err
    assert "owner-workspace" in err
    assert "sync-internal.py" in err


def test_release_accepts_the_owner_workspace_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    marker = tmp_path / ".perun" / "owner-workspace"
    marker.parent.mkdir(parents=True)
    marker.write_text("owner\n", encoding="utf-8")

    assert release.check_owner_marker() is True


def test_verify_internal_marker_requires_the_synced_copy(tmp_path, monkeypatch, capsys):
    """The reverse sync must leave the private marker in perun_internal."""
    monkeypatch.setattr(release, "INTERNAL", tmp_path)

    assert release.verify_internal_marker() is False
    assert "did not survive" in capsys.readouterr().err

    marker = tmp_path / ".perun" / "owner-workspace"
    marker.parent.mkdir(parents=True)
    marker.write_text("owner\n", encoding="utf-8")
    assert release.verify_internal_marker() is True

def test_a_duplicate_unreleased_section_is_refused(tmp_path, monkeypatch):
    """The exact shape that shipped v0.22.6 with empty release notes.

    The body is promoted from the first Unreleased section, so a duplicate leaves
    the real entries stranded and the version section empty.
    """
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    original = """# Perun - Changelog

## Unreleased

_No unreleased changes yet._

## Unreleased

### Fixed

- The real entry
"""
    path = _write_changelog(tmp_path, original)

    with pytest.raises(SystemExit) as exc:
        release.changelog_unreleased_to_version("0.9.0")

    assert "two '## Unreleased' sections in a row" in str(exc.value)
    assert path.read_text(encoding="utf-8") == original


def test_a_historical_stray_unreleased_heading_does_not_block_a_release(tmp_path, monkeypatch):
    """The real changelog carries an empty ## Unreleased from the v0.7 era.

    Only a *split* section is ambiguous; a duplicate far below it is history and
    must not stop every future release.
    """
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    path = _write_changelog(tmp_path, """# Perun - Changelog

## Unreleased

### Fixed

- New note

## v0.8.34

*Released 2026-10-29.*

## Unreleased

## v0.7.20 - 2026-10-21

- Ancient note
""")

    release.changelog_unreleased_to_version("0.9.0")

    text = path.read_text(encoding="utf-8")
    unreleased, version = text.split("## v0.9.0", 1)
    assert "New note" not in unreleased
    assert "New note" in version
    assert "Ancient note" in text


def test_bundling_refuses_a_release_that_has_no_notes(tmp_path, monkeypatch):
    """The gate runs before the changelog move, so this is where an empty one shows."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    (tmp_path / "perun").mkdir()
    _write_changelog(tmp_path, """# Perun - Changelog

## v0.9.0

*Released 2026-12-22.*
""")

    with pytest.raises(SystemExit) as exc:
        release.write_bundled_release_notes(version="0.9.0")

    assert "no notes for v0.9.0" in str(exc.value)
    assert not (tmp_path / "perun" / "release_notes.json").exists()


def test_bundling_writes_notes_for_the_released_version(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    (tmp_path / "perun").mkdir()
    _write_changelog(tmp_path, """# Perun - Changelog

## v0.9.0

*Released 2026-12-22.*

### Fixed

- A real note
""")

    release.write_bundled_release_notes(version="0.9.0")

    data = json.loads((tmp_path / "perun" / "release_notes.json").read_text(encoding="utf-8"))
    assert data["releases"][0]["version"] == "0.9.0"
    assert "A real note" in data["releases"][0]["body"]

def test_an_empty_unreleased_section_blocks_the_release_before_any_write(tmp_path, monkeypatch):
    """A rerun cannot clear a half-written release, so refuse up front.

    v0.22.7's guard fired after the version sources and the changelog had been
    rewritten; the promoted empty `## v0.22.7` section then made every rerun skip
    the promotion and fail at bundling, so the tree needed a manual revert.
    """
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    path = _write_changelog(tmp_path, """# Perun - Changelog

## Unreleased

_No unreleased changes yet._

## v0.8.0

- old note
""")
    before = path.read_bytes()

    with pytest.raises(SystemExit) as exc:
        release.preflight_release_notes()

    assert "nothing to promote" in str(exc.value)
    assert path.read_bytes() == before


def test_the_preflight_accepts_a_real_unreleased_body(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    _write_changelog(tmp_path, """# Perun - Changelog

## Unreleased

### Fixed

- A real note

## v0.8.0

- old note
""")

    assert release.preflight_release_notes() is None


def test_the_preflight_refuses_a_split_unreleased_section(tmp_path, monkeypatch):
    """The same shape the promotion guard refuses, caught before any write."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    _write_changelog(tmp_path, """# Perun - Changelog

## Unreleased

_No unreleased changes yet._

## Unreleased

- real entry
""")

    with pytest.raises(SystemExit) as exc:
        release.preflight_release_notes()

    assert "two '## Unreleased' sections in a row" in str(exc.value)

def test_main_refuses_before_bumping_the_version(tmp_path, monkeypatch):
    """The ordering is the point: a refusal must not leave a half-written tree."""
    monkeypatch.setattr(release, "PUBLIC", tmp_path)
    monkeypatch.setattr(release, "INTERNAL", tmp_path / "internal")
    (tmp_path / ".git").mkdir()
    (tmp_path / "internal" / ".git").mkdir(parents=True)
    _write_changelog(tmp_path, """# Perun - Changelog

## Unreleased

_No unreleased changes yet._
""")
    monkeypatch.setattr(release, "_require_monotonic", lambda version: None)
    monkeypatch.setattr(release, "check_owner_marker", lambda: True)
    monkeypatch.setattr(release, "repo_is_clean", lambda repo: True)

    bumped = []
    monkeypatch.setattr(release, "bump_version_sources", lambda version: bumped.append(version))
    monkeypatch.setattr(sys, "argv", ["release.py", "0.9.0", "a summary"])

    with pytest.raises(SystemExit):
        release.main()

    assert bumped == []