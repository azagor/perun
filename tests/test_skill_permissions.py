"""Tests for the skill permission writer.

Disabling a skill is not a switch OpenCode has: it is a ``skill`` permission rule
in a config document, and which document decides the scope. These tests pin the
write, the idempotency, the precedence refusal and the backup/comment rules.
"""

import json
from pathlib import Path

import pytest

from perun import config, opencode_config, skill_permissions, skills


def _isolate(monkeypatch, tmp_path) -> Path:
    """Point every global and ancestor source inside *tmp_path*."""
    cfg = tmp_path / "cfg"
    cfg.mkdir(parents=True, exist_ok=True)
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


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _rules(path: Path) -> list:
    return _read(path).get("permissions") or []


def test_blocking_writes_a_deny_into_the_global_config(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    result = skill_permissions.write_permission(
        None, "noisy", effect="deny", scope="global", reload=False
    )

    target = cfg / "opencode.json"
    assert result["changed"] is True
    assert result["path"] == str(target)
    assert _rules(target) == [{"action": "skill", "resource": "noisy", "effect": "deny"}]
    assert result["scopes"]["global"]["effect"] == "deny"
    assert result["scopes"]["project"] == {"effect": "", "file": ""}


def test_blocking_twice_changes_nothing(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    first = skill_permissions.write_permission(
        None, "noisy", effect="deny", scope="global", reload=False
    )
    second = skill_permissions.write_permission(
        None, "noisy", effect="deny", scope="global", reload=False
    )

    assert first["changed"] is True
    assert second["changed"] is False
    assert second["summary"] == "already blocked"
    assert len(_rules(cfg / "opencode.json")) == 1


def test_a_project_block_creates_the_dot_opencode_config(tmp_path, monkeypatch):
    """No project config: the file OpenCode resolves last is created, with a schema."""
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    project.mkdir()

    result = skill_permissions.write_permission(
        project, "noisy", effect="deny", scope="project", reload=False
    )

    target = project / ".opencode" / "opencode.json"
    assert result["created"] is True
    data = _read(target)
    assert data["$schema"] == "https://opencode.ai/config.json"
    assert data["permissions"][0]["resource"] == "noisy"


def test_the_rule_goes_into_the_highest_precedence_project_config(tmp_path, monkeypatch):
    """A direct file would be outranked by .opencode, so the rule must not live there."""
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    _write(project / "opencode.json", {"permissions": []})
    _write(project / ".opencode" / "opencode.json", {"permissions": []})

    result = skill_permissions.write_permission(
        project, "noisy", effect="deny", scope="project", reload=False
    )

    assert result["path"] == str(project / ".opencode" / "opencode.json")
    assert _rules(project / ".opencode" / "opencode.json")[0]["effect"] == "deny"
    assert _rules(project / "opencode.json") == []


def test_unblocking_removes_the_rule_it_wrote(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    skill_permissions.write_permission(None, "noisy", effect="deny", scope="global", reload=False)
    result = skill_permissions.write_permission(
        None, "noisy", effect="allow", scope="global", reload=False
    )

    assert result["changed"] is True
    assert result["summary"] == "removed the block"
    assert _rules(cfg / "opencode.json") == []


def test_unblocking_in_a_project_overrides_a_global_block(tmp_path, monkeypatch):
    """Measured: the project document is resolved after the global one."""
    cfg = _isolate(monkeypatch, tmp_path)
    skill_permissions.write_permission(None, "noisy", effect="deny", scope="global", reload=False)
    project = tmp_path / "proj"
    project.mkdir()

    result = skill_permissions.write_permission(
        project, "noisy", effect="allow", scope="project", reload=False
    )

    assert result["summary"] == "allowed here"
    assert result["scopes"]["global"]["effect"] == "deny"
    assert result["scopes"]["project"]["effect"] == "allow"
    assert _rules(cfg / "opencode.json")[0]["effect"] == "deny"
    assert _rules(project / ".opencode" / "opencode.json")[0]["effect"] == "allow"


def test_unblocking_globally_is_refused_when_a_project_still_denies(tmp_path, monkeypatch):
    """A global allow cannot beat a project deny, so refuse instead of doing nothing."""
    cfg = _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    _write(
        project / ".opencode" / "opencode.json",
        {"permissions": [{"action": "skill", "resource": "noisy", "effect": "deny"}]},
    )

    with pytest.raises(skill_permissions.PermissionWriteError) as exc:
        skill_permissions.write_permission(
            project, "noisy", effect="allow", scope="global", reload=False
        )

    assert exc.value.status == 409
    assert exc.value.detail == "still-blocked"
    assert not (cfg / "opencode.json").exists()


def test_a_commented_config_is_refused_then_written_with_force(tmp_path, monkeypatch):
    """Option A: warn and convert, never silently drop the comments."""
    cfg = _isolate(monkeypatch, tmp_path)
    target = cfg / "opencode.json"
    target.write_text('{\n  // keep the cheap model\n  "model": "x/y",\n}\n', encoding="utf-8")

    with pytest.raises(skill_permissions.PermissionWriteError) as exc:
        skill_permissions.write_permission(None, "noisy", effect="deny", scope="global", reload=False)
    assert exc.value.status == 409
    assert exc.value.detail == "comments"
    assert "keep the cheap model" in target.read_text(encoding="utf-8")

    result = skill_permissions.write_permission(
        None, "noisy", effect="deny", scope="global", force=True, reload=False
    )

    assert result["changed"] is True
    data = _read(target)
    assert data["model"] == "x/y"
    assert data["permissions"][0]["resource"] == "noisy"


def test_unrelated_permissions_and_odd_entries_are_preserved(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    _write(
        cfg / "opencode.json",
        {
            "permissions": [
                {"action": "shell", "resource": "rm *", "effect": "ask"},
                "a string entry we do not understand",
                {"action": "skill", "resource": "other", "effect": "ask"},
            ]
        },
    )

    skill_permissions.write_permission(None, "noisy", effect="deny", scope="global", reload=False)

    kept = _rules(cfg / "opencode.json")
    assert kept[0] == {"action": "shell", "resource": "rm *", "effect": "ask"}
    assert kept[1] == "a string entry we do not understand"
    assert kept[2] == {"action": "skill", "resource": "other", "effect": "ask"}
    assert kept[3]["resource"] == "noisy"


def test_a_non_list_permissions_value_is_refused(tmp_path, monkeypatch):
    """A V1-shaped object must not be clobbered by a list."""
    cfg = _isolate(monkeypatch, tmp_path)
    _write(cfg / "opencode.json", {"permissions": {"shell": "ask"}})

    with pytest.raises(skill_permissions.PermissionWriteError) as exc:
        skill_permissions.write_permission(None, "noisy", effect="deny", scope="global", reload=False)

    assert exc.value.detail == "permissions-not-a-list"
    assert _read(cfg / "opencode.json")["permissions"] == {"shell": "ask"}


def test_the_backup_goes_to_the_perun_home_tree(tmp_path, monkeypatch):
    """Never beside the file: a project config may be a tracked repository file."""
    cfg = _isolate(monkeypatch, tmp_path)
    backups_dir = tmp_path / "backups"
    monkeypatch.setattr(
        skill_permissions.backups, "backup_dir", lambda label: backups_dir / label
    )
    _write(cfg / "opencode.json", {"permissions": []})

    skill_permissions.write_permission(None, "noisy", effect="deny", scope="global", reload=False)

    copies = list((backups_dir / "opencode-config").glob("*"))
    assert copies, "no backup was taken"
    assert not list(cfg.glob("*perun-backup*"))


def test_a_tool_action_writes_one_blanket_rule(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)

    result = skill_permissions.write_permission(
        None, "*", effect="deny", scope="global", action="shell", reload=False
    )

    assert result["changed"] is True
    assert result["action"] == "shell"
    assert _rules(cfg / "opencode.json") == [
        {"action": "shell", "resource": "*", "effect": "deny"}
    ]
    assert result["scopes"]["global"]["effect"] == "deny"


def test_a_tool_rule_leaves_skill_rules_alone(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    skill_permissions.write_permission(None, "noisy", effect="deny", scope="global", reload=False)
    skill_permissions.write_permission(
        None, "*", effect="deny", scope="global", action="shell", reload=False
    )

    skills_rule = {"action": "skill", "resource": "noisy", "effect": "deny"}
    assert skills_rule in _rules(cfg / "opencode.json")

    skill_permissions.write_permission(
        None, "*", effect="allow", scope="global", action="shell", reload=False
    )
    rules = _rules(cfg / "opencode.json")
    assert skills_rule in rules
    assert not [r for r in rules if isinstance(r, dict) and r.get("action") == "shell"]


def test_an_unmapped_action_is_refused(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    with pytest.raises(skill_permissions.PermissionWriteError):
        skill_permissions.write_permission(
            None, "*", effect="deny", scope="global", action="mcp_thing", reload=False
        )

def test_a_config_git_ignores_is_reported_as_local_only(tmp_path, monkeypatch):
    """A rule in an ignored .opencode/ works here and a clone never sees it."""
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(skill_permissions.git, "is_ignored", lambda path: True)

    result = skill_permissions.write_permission(
        None, "noisy", effect="deny", scope="global", reload=False
    )

    assert result["ignored"] is True
    assert "ignored by git" in result["warning"]


def test_a_tracked_config_document_carries_no_warning(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(skill_permissions.git, "is_ignored", lambda path: False)

    result = skill_permissions.write_permission(
        None, "noisy", effect="deny", scope="global", reload=False
    )

    assert result["ignored"] is False
    assert result["warning"] == ""

def test_unblocking_leaves_a_wildcard_rule_and_allows_only_this_id(tmp_path, monkeypatch):
    """Deleting a `*` deny to unblock one id unblocked every other id it covered."""
    cfg = _isolate(monkeypatch, tmp_path)
    _write(
        cfg / "opencode.json",
        {"permissions": [{"action": "skill", "resource": "*", "effect": "deny"}]},
    )

    result = skill_permissions.write_permission(
        None, "noisy", effect="allow", scope="global", reload=False
    )

    rules = _rules(cfg / "opencode.json")
    assert rules[0] == {"action": "skill", "resource": "*", "effect": "deny"}
    assert rules[1] == {"action": "skill", "resource": "noisy", "effect": "allow"}
    assert result["summary"] == "allowed here, the broader rule is untouched"
    # The sibling the wildcard was written for keeps its decision.
    assert skills.permission_scopes(None, "other")["global"]["effect"] == "deny"
    assert skills.permission_scopes(None, "noisy")["global"]["effect"] == "allow"


def test_unblocking_leaves_a_prefix_rule_alone(tmp_path, monkeypatch):
    cfg = _isolate(monkeypatch, tmp_path)
    _write(
        cfg / "opencode.json",
        {"permissions": [{"action": "skill", "resource": "audit-*", "effect": "deny"}]},
    )

    skill_permissions.write_permission(None, "audit-one", effect="allow", scope="global", reload=False)

    assert _rules(cfg / "opencode.json")[0]["resource"] == "audit-*"
    assert skills.permission_scopes(None, "audit-one")["global"]["effect"] == "allow"
    assert skills.permission_scopes(None, "audit-two")["global"]["effect"] == "deny"


def test_unblocking_twice_does_not_grow_the_array(tmp_path, monkeypatch):
    """A broad rule keeps its allow, so a second click must not append another."""
    cfg = _isolate(monkeypatch, tmp_path)
    _write(
        cfg / "opencode.json",
        {"permissions": [{"action": "skill", "resource": "*", "effect": "deny"}]},
    )

    skill_permissions.write_permission(None, "noisy", effect="allow", scope="global", reload=False)
    second = skill_permissions.write_permission(
        None, "noisy", effect="allow", scope="global", reload=False
    )

    assert second["changed"] is False
    assert len(_rules(cfg / "opencode.json")) == 2


def test_a_project_rule_is_not_written_into_a_shared_ancestor_config(tmp_path, monkeypatch):
    """An ancestor config is shared by every project under it, so it is not "here"."""
    _isolate(monkeypatch, tmp_path)
    _write(tmp_path / "opencode.json", {"permissions": []})
    project = tmp_path / "proj"
    project.mkdir()

    result = skill_permissions.write_permission(
        project, "noisy", effect="deny", scope="project", reload=False
    )

    assert result["path"] == str(project / ".opencode" / "opencode.json")
    assert result["created"] is True
    assert _read(tmp_path / "opencode.json")["permissions"] == []
    assert _rules(project / ".opencode" / "opencode.json")[0]["effect"] == "deny"


def test_a_no_op_write_does_not_ask_opencode_to_reload(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(
        skill_permissions.opencode_config, "reload_opencode",
        lambda *a, **k: calls.append("reload") or {"ok": True},
    )

    skill_permissions.write_permission(None, "noisy", effect="deny", scope="global")
    skill_permissions.write_permission(None, "noisy", effect="deny", scope="global")

    assert calls == ["reload"]
