"""Tests for creating a skill from the dashboard.

Block, archive and restore all need a skill that already exists; this is the only
path that writes one. These tests pin where it lands, the id rules that keep it
inside the skills directory, the collision refusals and the cleanup after a
failed write.
"""

from pathlib import Path

import pytest

from perun import config, skill_archive, skill_create, skills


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


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    return project


def _rows(project_path=None) -> dict:
    return {row["id"]: row for row in skills.discover_skills(project_path)}


def test_a_project_skill_lands_where_opencode_scans_it(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = _project(tmp_path)

    result = skill_create.create(project, "release-notes", "Write release notes", "Body text")

    md = project / ".opencode" / "skills" / "release-notes" / "SKILL.md"
    assert result["path"] == str(md)
    assert result["scope"] == "project"
    assert md.is_file()
    row = _rows(project)["release-notes"]
    assert row["description"] == "Write release notes"
    assert row["source"] == "project"
    assert row["advertised"] is True
    assert row["autoinvoke"] is True
    assert "Body text" in md.read_text(encoding="utf-8")


def test_a_global_skill_lands_in_the_global_skills_directory(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)

    result = skill_create.create(None, "noisy", "Says too much", scope="global")

    md = cfg / "skills" / "noisy" / "SKILL.md"
    assert result["path"] == str(md)
    assert md.is_file()
    assert _rows()["noisy"]["source"] == "global"


@pytest.mark.parametrize("bad", ["", "  ", "../evil", "Has Space", "UPPER", "a/b", "-dash", ".dot"])
def test_an_id_that_cannot_be_a_directory_is_refused(tmp_path, monkeypatch, bad):
    cfg = _isolate(monkeypatch, tmp_path)

    with pytest.raises(skill_create.SkillCreateError) as exc:
        skill_create.create(_project(tmp_path), bad, "A description")

    assert exc.value.status == 400
    assert exc.value.detail == "bad-id"
    assert list((cfg / "skills").iterdir()) == []


def test_a_description_is_required(tmp_path, monkeypatch):
    """OpenCode does not advertise a skill without one, so it would be invisible."""
    _isolate(monkeypatch, tmp_path)

    with pytest.raises(skill_create.SkillCreateError) as exc:
        skill_create.create(_project(tmp_path), "quiet", "   ")

    assert exc.value.detail == "no-description"
    assert not (tmp_path / "proj" / ".opencode" / "skills" / "quiet").exists()


def test_a_project_scope_without_a_project_is_refused(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)

    with pytest.raises(skill_create.SkillCreateError) as exc:
        skill_create.create(None, "orphan", "A description")

    assert exc.value.detail == "no-project"


def test_an_existing_id_is_refused_by_name(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = _project(tmp_path)
    skill_create.create(project, "taken", "First", "original body")

    with pytest.raises(skill_create.SkillCreateError) as exc:
        skill_create.create(project, "taken", "Second", "new body")

    assert exc.value.status == 409
    assert exc.value.detail == "already-exists"
    md = project / ".opencode" / "skills" / "taken" / "SKILL.md"
    assert str(md) in str(exc.value)
    assert "original body" in md.read_text(encoding="utf-8")


def test_an_archived_skill_still_holds_its_id(tmp_path, monkeypatch):
    """Restore would collide, so the id is not free just because it is archived."""
    _isolate(monkeypatch, tmp_path)
    project = _project(tmp_path)
    skill_create.create(project, "parked", "A description")
    skill_archive.archive(project, "parked")

    with pytest.raises(skill_create.SkillCreateError) as exc:
        skill_create.create(project, "parked", "A description again")

    assert exc.value.detail == "already-exists"
    assert "archived" in str(exc.value)


def test_a_global_id_is_not_quietly_shadowed_by_a_project_skill(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = _project(tmp_path)
    skill_create.create(None, "shared", "Global one", scope="global")

    with pytest.raises(skill_create.SkillCreateError) as exc:
        skill_create.create(project, "shared", "Project one")

    assert exc.value.detail == "already-exists"


def test_a_failed_write_leaves_no_directory_behind(tmp_path, monkeypatch):
    """A half-skill on a scanned path is worse than no skill."""
    _isolate(monkeypatch, tmp_path)
    project = _project(tmp_path)

    def boom(md, text):
        raise OSError("disk full")

    monkeypatch.setattr(skill_create, "_write_text", boom)

    with pytest.raises(skill_create.SkillCreateError) as exc:
        skill_create.create(project, "doomed", "A description")

    assert exc.value.status == 500
    assert not (project / ".opencode" / "skills" / "doomed").exists()


def test_a_description_with_quotes_and_colons_survives_the_front_matter(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = _project(tmp_path)
    description = 'Ask "why" first: it saves a rewrite'

    skill_create.create(project, "ask-why", description)

    assert _rows(project)["ask-why"]["description"] == description


def test_a_multiline_description_is_collapsed_rather_than_truncated(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = _project(tmp_path)

    skill_create.create(project, "wrapped", "First line\nsecond line")

    assert _rows(project)["wrapped"]["description"] == "First line second line"


def test_an_ignored_path_is_reported_as_local_only(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = _project(tmp_path)
    monkeypatch.setattr(skill_create.git, "is_ignored", lambda p: True)

    result = skill_create.create(project, "untracked", "A description")

    assert result["ignored"] is True
    assert "this machine only" in result["warning"]
