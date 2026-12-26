"""Tests for archiving and restoring a skill.

Archiving is the only switch that needs no config rule and no edit to a skill
body: the skill leaves every path OpenCode scans. These tests pin the placement,
the origin record, the refusals and the restore collision.
"""

import json
from pathlib import Path

import pytest

from perun import config, skill_archive, skills


def _isolate(monkeypatch, tmp_path) -> Path:
    cfg = tmp_path / "cfg"
    (cfg / "skills").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "OPENCODE_CONFIG_DIR", cfg)
    monkeypatch.setattr(config, "GLOBAL_SKILLS_DIR", cfg / "skills")
    monkeypatch.setattr(skills, "_home", lambda: tmp_path / "home")
    (tmp_path / "home").mkdir(exist_ok=True)
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    root = tmp_path.resolve()
    real = skills._project_roots
    monkeypatch.setattr(
        skills,
        "_project_roots",
        lambda path: [p for p in real(path) if p == root or root in p.parents],
    )
    return cfg


def _skill_md(directory: Path, description: str = "A skill") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    md = directory / "SKILL.md"
    md.write_text(
        f"---\nname: {directory.name}\ndescription: {description}\n---\n\nbody\n",
        encoding="utf-8",
    )
    return md


def _ids(project_path=None) -> dict:
    return {row["id"]: row for row in skills.discover_skills(project_path)}


def test_archiving_a_global_skill_moves_it_beside_its_source(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    _skill_md(cfg / "skills" / "noisy")

    result = skill_archive.archive(None, "noisy")

    assert result["archived"] is True
    assert (cfg / "skills_archive" / "noisy" / "SKILL.md").is_file()
    assert not (cfg / "skills" / "noisy").exists()
    rows = _ids()
    assert rows["noisy"]["archived"] is True
    assert rows["noisy"]["origin"] == str(cfg / "skills" / "noisy")
    assert rows["noisy"]["advertised"] is False


def test_a_project_skill_is_archived_inside_that_project(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    _skill_md(project / ".opencode" / "skills" / "noisy")

    skill_archive.archive(project, "noisy")

    assert (project / ".opencode" / "skills_archive" / "noisy" / "SKILL.md").is_file()
    assert not (project / ".opencode" / "skills" / "noisy").exists()
    # Another project does not see it, because the archive sits in this one.
    other = tmp_path / "other"
    other.mkdir()
    assert "noisy" not in _ids(other)


def test_restore_puts_the_skill_back_and_clears_the_record(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    _skill_md(cfg / "skills" / "noisy")
    skill_archive.archive(None, "noisy")

    result = skill_archive.restore(None, "noisy")

    assert result["archived"] is False
    assert (cfg / "skills" / "noisy" / "SKILL.md").is_file()
    assert not (cfg / "skills_archive" / "noisy").exists()
    index = json.loads((cfg / "skills_archive" / skills.ARCHIVE_INDEX).read_text(encoding="utf-8"))
    assert index == {}
    assert _ids()["noisy"]["archived"] is False


def test_a_skill_outside_the_scanned_roots_is_refused(tmp_path, monkeypatch):
    """A config-declared directory may be shared; Perun will not empty it."""
    cfg = _isolate(monkeypatch, tmp_path)
    shared = tmp_path / "shared-skills"
    _skill_md(shared / "team")
    (cfg / "opencode.json").write_text(json.dumps({"skills": [str(shared)]}), encoding="utf-8")
    assert _ids()["team"]["source"] == "config"

    with pytest.raises(skill_archive.ArchiveError) as exc:
        skill_archive.archive(None, "team")

    assert exc.value.detail == "outside-roots"
    assert (shared / "team" / "SKILL.md").is_file()


def test_a_bundled_skill_cannot_be_archived(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    with pytest.raises(skill_archive.ArchiveError) as exc:
        skill_archive.archive(None, "opencode")
    assert exc.value.detail == "no-file"


def test_restore_refuses_to_overwrite_a_live_skill(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    _skill_md(cfg / "skills" / "noisy")
    skill_archive.archive(None, "noisy")
    _skill_md(cfg / "skills" / "noisy", description="reinstalled")

    with pytest.raises(skill_archive.ArchiveError) as exc:
        skill_archive.restore(None, "noisy")

    assert exc.value.detail == "conflict"
    assert "reinstalled" in (cfg / "skills" / "noisy" / "SKILL.md").read_text(encoding="utf-8")


def test_restore_without_a_record_refuses_rather_than_guessing(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    _skill_md(cfg / "skills_archive" / "manual")

    with pytest.raises(skill_archive.ArchiveError) as exc:
        skill_archive.restore(None, "manual")

    assert exc.value.detail == "origin-unknown"
    assert (cfg / "skills_archive" / "manual" / "SKILL.md").is_file()


def test_archive_reports_the_scope_it_changed(tmp_path, monkeypatch):
    """A project page can archive a machine-wide skill, and the feed needs to know."""
    cfg = _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    _skill_md(project / ".opencode" / "skills" / "mine")

    assert skill_archive.archive(project, "mine")["scope"] == "project"

    _skill_md(cfg / "skills" / "noisy")
    assert skill_archive.archive(project, "noisy")["scope"] == "global"


def test_an_ambiguous_restore_is_refused(tmp_path, monkeypatch):
    """The same id archived globally and in a project: do not guess which one."""
    cfg = _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    global_archive = cfg / "skills_archive" / "noisy"
    project_archive = project / ".opencode" / "skills_archive" / "noisy"
    _skill_md(global_archive)
    _skill_md(project_archive)
    (cfg / "skills_archive" / skills.ARCHIVE_INDEX).write_text(json.dumps(
        {"noisy": {"id": "noisy", "origin": str(cfg / "skills" / "noisy")}}
    ), encoding="utf-8")
    (project / ".opencode" / "skills_archive" / skills.ARCHIVE_INDEX).write_text(json.dumps(
        {"noisy": {"id": "noisy", "origin": str(project / ".opencode" / "skills" / "noisy")}}
    ), encoding="utf-8")

    with pytest.raises(skill_archive.ArchiveError) as exc:
        skill_archive.restore(project, "noisy")

    assert exc.value.detail == "ambiguous"
    assert str(project_archive) in str(exc.value)
    assert str(global_archive) in str(exc.value)
