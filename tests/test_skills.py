"""Tests for perun.skills discovery.

The inventory is what the dashboard shows and what a task may name, so every
claim is checked against a path. The regression these replace: the module
asserted three "builtin" skills that had been moved to ``skills_archive`` (so
OpenCode could not see them) and omitted the two OpenCode actually ships.
"""

import json
from pathlib import Path

from perun import config, skills


def _skill_md(directory: Path, *, name: str = "", description: str = "A skill", extra: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    body = f"---\nname: {name or directory.name}\ndescription: {description}\n{extra}---\n\nthe body\n"
    md = directory / "SKILL.md"
    md.write_text(body, encoding="utf-8")
    return md


def _isolate(monkeypatch, tmp_path, *, config_dir: Path | None = None) -> None:
    """Point every global source at empty temp dirs so tests see only fixtures."""
    cfg = config_dir or (tmp_path / "cfg")
    cfg.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "OPENCODE_CONFIG_DIR", cfg)
    monkeypatch.setattr(config, "GLOBAL_SKILLS_DIR", cfg / "skills")
    # A developer with OPENCODE_CONFIG exported would otherwise change what the
    # inventory reads (and break the read-counting test).
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.setattr(skills, "_home", lambda: tmp_path / "home")
    (tmp_path / "home").mkdir(exist_ok=True)
    # Ancestor scanning is real behaviour, but the real ancestors of a temp dir
    # belong to the developer's machine. Keep the chain inside tmp_path so a
    # stray ~/.claude/skills cannot decide a test.
    root = tmp_path.resolve()
    real_roots = skills._project_roots

    def _bounded(project_path):
        return [p for p in real_roots(project_path) if p == root or root in p.parents]

    monkeypatch.setattr(skills, "_project_roots", _bounded)


def test_builtin_tools_use_the_documented_names():
    names = {t["name"] for t in skills.BUILTIN_TOOLS}
    assert {"read", "write", "edit", "shell", "patch"} <= names
    # The old names shipped for a version that no longer exists.
    assert "bash" not in names
    assert "lsp" not in names


def test_no_skill_is_invented_without_a_path(tmp_path, monkeypatch):
    """A hardcoded list used to advertise skills that had been archived away."""
    _isolate(monkeypatch, tmp_path)
    ids = {s["id"] for s in skills.discover_skills(project_path=None)}
    assert "code-audit" not in ids
    assert "android-design-guidelines" not in ids
    assert "find-skills" not in ids
    # Only the bundled pair has no path, and it is labelled as such.
    for entry in skills.discover_skills(project_path=None):
        if not entry["path"]:
            assert entry["source"] in ("bundled", "catalog")


def test_bundled_skills_are_reported_as_bundled(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    rows = {s["id"]: s for s in skills.discover_skills(project_path=None)}
    bundled = {i for i, s in rows.items() if s["source"] == "bundled"}
    assert bundled == {"opencode", "report"}
    assert rows["opencode"]["advertised"] is True


def test_discover_skills_global_and_flat(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    _skill_md(config.GLOBAL_SKILLS_DIR / "test-skill")
    (config.GLOBAL_SKILLS_DIR / "flat-skill.md").write_text(
        "---\nname: Flat\ndescription: a flat skill\n---\nbody\n", encoding="utf-8"
    )
    rows = {s["id"]: s for s in skills.discover_skills(project_path=None)}
    assert rows["test-skill"]["source"] == "global"
    assert rows["flat-skill"]["advertised"] is True


def test_skill_id_is_path_derived_and_name_is_display_only(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    _skill_md(config.GLOBAL_SKILLS_DIR / "git-release", name="Git Release")
    rows = {s["id"]: s for s in skills.discover_skills(project_path=None)}
    assert "git-release" in rows
    # ``name`` stays the id because a task emits /<name>, and OpenCode resolves ids.
    assert rows["git-release"]["name"] == "git-release"
    assert rows["git-release"]["display_name"] == "Git Release"


def test_project_skill_shadows_a_global_one(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    _skill_md(config.GLOBAL_SKILLS_DIR / "dup", description="global copy")
    _skill_md(tmp_path / ".opencode" / "skills" / "dup", description="project copy")
    rows = {s["id"]: s for s in skills.discover_skills(project_path=tmp_path)}
    assert rows["dup"]["source"] == "project"
    assert rows["dup"]["description"] == "project copy"


def test_compat_directories_are_discovered(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    _skill_md(tmp_path / "home" / ".claude" / "skills" / "claude-skill")
    rows = {s["id"]: s for s in skills.discover_skills(project_path=None)}
    assert rows["claude-skill"]["source"] == "compat"


def test_archived_skill_is_listed_as_not_advertised(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    _skill_md(config.OPENCODE_CONFIG_DIR / "skills_archive" / "old-skill")
    rows = {s["id"]: s for s in skills.discover_skills(project_path=None)}
    assert rows["old-skill"]["archived"] is True
    assert rows["old-skill"]["advertised"] is False


def test_autoinvoke_false_still_lists_the_skill_but_hides_it(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    _skill_md(
        config.GLOBAL_SKILLS_DIR / "quiet",
        extra="metadata:\n  opencode/autoinvoke: false\n",
    )
    rows = {s["id"]: s for s in skills.discover_skills(project_path=None)}
    assert rows["quiet"]["autoinvoke"] is False
    assert rows["quiet"]["advertised"] is False


def test_autoinvoke_true_beats_disable_model_invocation(tmp_path, monkeypatch):
    """The documented precedence: opencode/autoinvoke wins when both are set.

    Reading them the other way round hid a skill the model is offered.
    """
    _isolate(monkeypatch, tmp_path)
    _skill_md(
        config.GLOBAL_SKILLS_DIR / "both-on",
        extra="metadata:\n  opencode/autoinvoke: true\ndisable-model-invocation: true\n",
    )
    rows = {s["id"]: s for s in skills.discover_skills(project_path=None)}
    assert rows["both-on"]["autoinvoke"] is True
    assert rows["both-on"]["advertised"] is True


def test_autoinvoke_false_beats_an_allowing_alias(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    _skill_md(
        config.GLOBAL_SKILLS_DIR / "both-off",
        extra="metadata:\n  opencode/autoinvoke: false\ndisable-model-invocation: false\n",
    )
    rows = {s["id"]: s for s in skills.discover_skills(project_path=None)}
    assert rows["both-off"]["advertised"] is False


def test_a_skill_above_the_project_is_found(tmp_path, monkeypatch):
    """OpenCode searches project sources from the current directory to the root."""
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "a" / "b" / "proj"
    project.mkdir(parents=True)
    _skill_md(tmp_path / ".opencode" / "skills" / "shared")
    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["shared"]["source"] == "project"
    assert rows["shared"]["advertised"] is True


def test_the_nearest_directory_wins_on_a_duplicate_id(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "a" / "proj"
    project.mkdir(parents=True)
    _skill_md(tmp_path / ".opencode" / "skills" / "dup", description="ancestor copy")
    _skill_md(project / ".opencode" / "skills" / "dup", description="project copy")
    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["dup"]["description"] == "project copy"


def test_a_project_compatibility_source_is_found(tmp_path, monkeypatch):
    """`.claude/skills` beside the project, not only under the user's home."""
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "a" / "proj"
    project.mkdir(parents=True)
    _skill_md(project / ".claude" / "skills" / "from-claude")
    _skill_md(project / ".agents" / "skills" / "from-agents")
    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["from-claude"]["source"] == "compat"
    assert rows["from-agents"]["source"] == "compat"


def test_a_global_agents_skill_outranks_a_project_claude_one(tmp_path, monkeypatch):
    """The two compatibility groups are sequential, not one tier.

    OpenCode registers every `.claude` source (home, then ancestors) before any
    `.agents` source, so a global `.agents` skill wins over a project-local
    `.claude` one. The intuitive "project beats global" rule is wrong here, and
    reading them the other way round would report a path OpenCode never loads.
    """
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "a" / "proj"
    project.mkdir(parents=True)
    home = tmp_path / "home"
    _skill_md(home / ".agents" / "skills" / "dup", description="global agents")
    _skill_md(project / ".claude" / "skills" / "dup", description="project claude")
    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["dup"]["description"] == "global agents"


def test_the_global_opencode_directory_outranks_project_compatibility(tmp_path, monkeypatch):
    """`~/.config/opencode/skills` is registered after both compatibility groups.

    So it wins even against a skill sitting in the project's own `.claude` tree -
    the least intuitive step of the documented order.
    """
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "a" / "proj"
    project.mkdir(parents=True)
    _skill_md(config.GLOBAL_SKILLS_DIR / "dup", description="global opencode")
    _skill_md(project / ".claude" / "skills" / "dup", description="project claude")
    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["dup"]["description"] == "global opencode"


def test_a_project_skill_still_beats_the_global_opencode_directory(tmp_path, monkeypatch):
    """The step above must not be read as "global always wins"."""
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "a" / "proj"
    project.mkdir(parents=True)
    _skill_md(config.GLOBAL_SKILLS_DIR / "dup", description="global opencode")
    _skill_md(project / ".opencode" / "skills" / "dup", description="project opencode")
    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["dup"]["description"] == "project opencode"


def test_a_config_in_an_ancestor_contributes_skills(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "a" / "proj"
    project.mkdir(parents=True)
    team = tmp_path / "team-skills"
    _skill_md(team / "from-ancestor-config")
    (tmp_path / "opencode.json").write_text(
        json.dumps({"skills": [str(team)]}), encoding="utf-8"
    )
    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["from-ancestor-config"]["source"] == "config"


def test_skill_permission_deny_hides_the_skill(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    _skill_md(config.GLOBAL_SKILLS_DIR / "blocked")
    (tmp_path / "opencode.json").write_text(
        json.dumps({"permissions": [{"action": "skill", "resource": "*", "effect": "allow"},
                                    {"action": "skill", "resource": "blocked", "effect": "deny"}]}),
        encoding="utf-8",
    )
    rows = {s["id"]: s for s in skills.discover_skills(project_path=tmp_path)}
    assert rows["blocked"]["permission"] == "deny"
    assert rows["blocked"]["advertised"] is False


def test_skill_permission_ask_keeps_it_advertised(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    _skill_md(config.GLOBAL_SKILLS_DIR / "asking")
    (tmp_path / "opencode.json").write_text(
        json.dumps({"permissions": [{"action": "skill", "resource": "ask*", "effect": "ask"}]}),
        encoding="utf-8",
    )
    rows = {s["id"]: s for s in skills.discover_skills(project_path=tmp_path)}
    assert rows["asking"]["permission"] == "ask"
    assert rows["asking"]["advertised"] is True


def test_config_skills_array_adds_a_local_source(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    extra = tmp_path / "team-skills"
    _skill_md(extra / "from-config")
    (tmp_path / "opencode.json").write_text(json.dumps({"skills": ["./team-skills"]}), encoding="utf-8")
    rows = {s["id"]: s for s in skills.discover_skills(project_path=tmp_path)}
    assert rows["from-config"]["source"] == "config"


def test_http_skill_catalog_is_reported_not_guessed(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    (tmp_path / "opencode.json").write_text(
        json.dumps({"skills": ["https://example.com/opencode/skills/"]}), encoding="utf-8"
    )
    rows = skills.discover_skills(project_path=tmp_path)
    catalog = [r for r in rows if r["source"] == "catalog"]
    assert len(catalog) == 1
    assert catalog[0]["advertised"] is None
    assert catalog[0]["catalogs"] == ["https://example.com/opencode/skills/"]


def test_a_config_that_cannot_be_parsed_is_reported_not_ignored(tmp_path, monkeypatch):
    """A silently empty config hides every skill it declares."""
    _isolate(monkeypatch, tmp_path)
    (tmp_path / "opencode.json").write_text('{"skills": ["./team"],}', encoding="utf-8")
    assert skills.config_warnings(tmp_path) == []

    (tmp_path / "opencode.json").write_text('{"skills": ["./team"] // trailing', encoding="utf-8")
    warnings = skills.config_warnings(tmp_path)
    assert len(warnings) == 1
    assert "could not be parsed" in warnings[0]
    assert "opencode.json" in warnings[0]


def test_a_readable_config_produces_no_warnings(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    (tmp_path / "opencode.jsonc").write_text(
        '{\n  // team skills\n  "skills": ["./team"],\n}\n', encoding="utf-8"
    )
    assert skills.config_warnings(tmp_path) == []


def test_a_config_that_cannot_be_read_is_reported(tmp_path, monkeypatch):
    """A file that exists but raises on read hides just as much as a bad one."""
    _isolate(monkeypatch, tmp_path)
    target = tmp_path / "opencode.json"
    target.write_text('{"skills": []}', encoding="utf-8")
    real = Path.read_text

    def guarded(self, *a, **kw):
        if self == target:
            raise PermissionError(13, "denied")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", guarded)
    warnings = skills.config_warnings(tmp_path)
    assert len(warnings) == 1
    assert "could not be read" in warnings[0]
    assert "opencode.json" in warnings[0]


def test_one_inventory_reads_each_config_once(tmp_path, monkeypatch):
    """The list and its warnings share a read instead of parsing each file twice.

    Measured before this: three reads of every config per /api/skills request
    (catalogs, permission rules, warnings).
    """
    _isolate(monkeypatch, tmp_path)
    (tmp_path / "opencode.json").write_text('{"skills": [], "permissions": []}', encoding="utf-8")
    (config.OPENCODE_CONFIG_DIR / "opencode.json").write_text("{}", encoding="utf-8")

    reads: list[str] = []
    real = Path.read_text

    def counting(self, *a, **kw):
        reads.append(str(self))
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", counting)
    documents = skills.read_config_documents(tmp_path)
    skills.discover_skills(tmp_path, documents=documents)
    skills.config_warnings(tmp_path, documents=documents)

    expected = {str(tmp_path / "opencode.json"), str(config.OPENCODE_CONFIG_DIR / "opencode.json")}
    assert len(reads) == len(expected), reads
    assert set(reads) == expected


def test_a_rule_in_the_dot_opencode_config_is_applied(tmp_path, monkeypatch):
    """The highest-precedence project config was not read at all before this.

    A rule written there decided nothing in the inventory, so the page could
    report a skill as available while OpenCode refused to load it.
    """
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    (project / ".opencode").mkdir(parents=True)
    (project / ".opencode" / "opencode.json").write_text(
        '{"permissions": [{"action": "skill", "resource": "noisy", "effect": "deny"}]}',
        encoding="utf-8",
    )
    _skill_md(project / ".opencode" / "skills" / "noisy")

    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["noisy"]["permission"] == "deny"
    assert rows["noisy"]["advertised"] is False


def test_a_far_ancestor_dot_opencode_config_outranks_a_nearer_direct_one(tmp_path, monkeypatch):
    """Measured, not documented: the two config groups are sequential.

    OpenCode resolves every direct ``opencode.json(c)`` first and every
    ``.opencode/opencode.json(c)`` second, so an ancestor's ``.opencode`` file
    beats the project's own direct file. Reading them as one per-directory tier
    would report the opposite permission.
    """
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "a" / "proj"
    project.mkdir(parents=True)
    (tmp_path / "a" / ".opencode").mkdir(parents=True)
    (tmp_path / "a" / ".opencode" / "opencode.json").write_text(
        '{"permissions": [{"action": "skill", "resource": "dup", "effect": "allow"}]}',
        encoding="utf-8",
    )
    (project / "opencode.json").write_text(
        '{"permissions": [{"action": "skill", "resource": "dup", "effect": "deny"}]}',
        encoding="utf-8",
    )
    _skill_md(project / ".opencode" / "skills" / "dup")

    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["dup"]["permission"] == "allow"
    assert rows["dup"]["advertised"] is True


def test_a_dot_opencode_config_contributes_skill_directories(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    (project / ".opencode").mkdir(parents=True)
    catalog = tmp_path / "team-skills"
    _skill_md(catalog / "team-one")
    (project / ".opencode" / "opencode.json").write_text(
        json.dumps({"skills": [str(catalog)]}), encoding="utf-8"
    )

    rows = {s["id"]: s for s in skills.discover_skills(project)}
    assert rows["team-one"]["source"] == "config"


def test_a_dot_opencode_config_can_declare_the_perun_mcp_server(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    (project / ".opencode").mkdir(parents=True)
    (project / ".opencode" / "opencode.json").write_text(
        '{"mcp": {"servers": {"perun": {"type": "local"}}}}', encoding="utf-8"
    )

    names = {t["name"] for t in skills.discover_tools(project_path=project)}
    assert "perun_grep" in names


def test_a_broken_dot_opencode_config_is_reported(tmp_path, monkeypatch):
    """It hides just as much as a broken direct config, and now it says so."""
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    (project / ".opencode").mkdir(parents=True)
    (project / ".opencode" / "opencode.json").write_text("{oops", encoding="utf-8")

    warnings = skills.config_warnings(project)
    assert len(warnings) == 1
    assert ".opencode" in warnings[0]


def test_the_opencode_config_environment_path_is_read(tmp_path, monkeypatch):
    """OpenCode reads OPENCODE_CONFIG *in addition* to the global config.

    Perun writes a global block through that file when the variable is set, so
    the reader has to see it or the badge contradicts the file it just wrote.
    """
    _isolate(monkeypatch, tmp_path)
    override = tmp_path / "override.json"
    override.write_text(
        '{"permissions": [{"action": "skill", "resource": "envblocked", "effect": "deny"}]}',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCODE_CONFIG", str(override))
    _skill_md(tmp_path / ".opencode" / "skills" / "envblocked")

    rows = {s["id"]: s for s in skills.discover_skills(tmp_path)}
    assert rows["envblocked"]["permission"] == "deny"
    assert rows["envblocked"]["advertised"] is False


def test_permission_scopes_name_the_config_that_decided(tmp_path, monkeypatch):
    """A block is attributable: the page can say global or this project.

    It also pins the order once more -- the project's own config is applied
    after the global one, so its allow wins here.
    """
    _isolate(monkeypatch, tmp_path)
    (config.OPENCODE_CONFIG_DIR / "opencode.json").write_text(
        json.dumps({"permissions": [{"action": "skill", "resource": "both", "effect": "deny"}]}),
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    (project / ".opencode").mkdir(parents=True)
    (project / ".opencode" / "opencode.json").write_text(
        json.dumps({"permissions": [{"action": "skill", "resource": "both", "effect": "allow"}]}),
        encoding="utf-8",
    )
    _skill_md(project / ".opencode" / "skills" / "both")

    row = {s["id"]: s for s in skills.discover_skills(project)}["both"]
    assert row["permission"] == "allow"
    assert row["permission_scopes"]["global"]["effect"] == "deny"
    assert str(config.OPENCODE_CONFIG_DIR) in row["permission_scopes"]["global"]["file"]
    assert row["permission_scopes"]["project"]["effect"] == "allow"
    assert str(project) in row["permission_scopes"]["project"]["file"]


def test_a_global_block_leaves_the_project_scope_empty(tmp_path, monkeypatch):
    """Empty means "no rule here", which is not the same claim as "allowed"."""
    _isolate(monkeypatch, tmp_path)
    (config.OPENCODE_CONFIG_DIR / "opencode.json").write_text(
        json.dumps({"permissions": [{"action": "skill", "resource": "noisy", "effect": "deny"}]}),
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    _skill_md(project / ".opencode" / "skills" / "noisy")

    row = {s["id"]: s for s in skills.discover_skills(project)}["noisy"]
    assert row["permission"] == "deny"
    assert row["permission_scopes"]["global"]["effect"] == "deny"
    assert row["permission_scopes"]["project"] == {"effect": "", "file": ""}


def test_perun_mcp_tools_appear_only_when_the_server_is_configured(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    names = {t["name"] for t in skills.discover_tools(project_path=tmp_path)}
    assert "perun_grep" not in names

    (tmp_path / "opencode.json").write_text(
        json.dumps({"mcp": {"servers": {"perun": {"type": "local", "command": ["python"]}}}}),
        encoding="utf-8",
    )
    assert skills.perun_mcp_configured(project_path=tmp_path) is True
    names = {t["name"] for t in skills.discover_tools(project_path=tmp_path)}
    assert "perun_grep" in names


def test_discover_tools_reads_both_tool_spellings(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    for dirname in ("tool", "tools"):
        directory = tmp_path / ".opencode" / dirname
        directory.mkdir(parents=True)
        directory.joinpath(f"{dirname}-made.ts").write_text("export default tool({});\n", encoding="utf-8")
    names = {t["name"] for t in skills.discover_tools(project_path=tmp_path)}
    assert {"tool-made", "tools-made"} <= names


def test_discover_tools_project_local(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    tools_dir = tmp_path / ".opencode" / "tools"
    tools_dir.mkdir(parents=True)
    tools_dir.joinpath("database.ts").write_text(
        "export default tool({ description: 'Query DB' });\n", encoding="utf-8"
    )
    result = skills.discover_tools(project_path=str(tmp_path))
    names = {t["name"] for t in result}
    assert "database" in names
    assert "read" in names  # built-in still present


def test_discover_tools_ignores_non_tool_files(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    tools_dir = tmp_path / ".opencode" / "tools"
    tools_dir.mkdir(parents=True)
    tools_dir.joinpath("readme.md").write_text("not a tool", encoding="utf-8")
    names = {t["name"] for t in skills.discover_tools(project_path=str(tmp_path))}
    assert "readme" not in names


def test_discover_tools_multiple_exports(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    tools_dir = tmp_path / ".opencode" / "tools"
    tools_dir.mkdir(parents=True)
    tools_dir.joinpath("math.ts").write_text(
        "export const add = tool(...);\nexport const multiply = tool(...);\n", encoding="utf-8"
    )
    names = {t["name"] for t in skills.discover_tools(project_path=str(tmp_path))}
    assert "math_add" in names
    assert "math_multiply" in names


def test_builtin_tools_name_the_action_that_gates_them(tmp_path, monkeypatch):
    """write/edit/patch share one action, so the page can say so."""
    _isolate(monkeypatch, tmp_path)
    rows = {t["name"]: t for t in skills.discover_tools(project_path=tmp_path)}

    assert rows["write"]["action"] == "edit"
    assert rows["edit"]["action"] == "edit"
    assert rows["patch"]["action"] == "edit"
    assert set(rows["write"]["shared_with"]) == {"edit", "patch"}
    assert rows["shell"]["blockable"] is True
    # The Skills tab owns the skill action; a blanket rule there would disable
    # every skill rather than one tool.
    assert rows["skill"]["blockable"] is False


def test_a_blanket_tool_deny_is_reported_on_the_row(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    (config.OPENCODE_CONFIG_DIR / "opencode.json").write_text(
        json.dumps({"permissions": [{"action": "shell", "resource": "*", "effect": "deny"}]}),
        encoding="utf-8",
    )

    rows = {t["name"]: t for t in skills.discover_tools(project_path=tmp_path)}

    assert rows["shell"]["permission"] == "deny"
    assert rows["read"]["permission"] == ""


def test_a_narrow_rule_does_not_read_as_a_disabled_tool(tmp_path, monkeypatch):
    """`shell: git push *` restricts one command; it does not switch shell off."""
    _isolate(monkeypatch, tmp_path)
    (config.OPENCODE_CONFIG_DIR / "opencode.json").write_text(
        json.dumps({"permissions": [{"action": "shell", "resource": "git push *", "effect": "deny"}]}),
        encoding="utf-8",
    )

    rows = {t["name"]: t for t in skills.discover_tools(project_path=tmp_path)}

    assert rows["shell"]["permission"] == ""


def test_mcp_and_plugin_tools_carry_no_switch(tmp_path, monkeypatch):
    """Their action is unverifiable or owned by the plugin, so no switch."""
    _isolate(monkeypatch, tmp_path)
    (config.OPENCODE_CONFIG_DIR / "opencode.json").write_text(
        json.dumps({"mcp": {"servers": {"perun": {"type": "local"}}}}), encoding="utf-8"
    )
    tool_dir = config.OPENCODE_CONFIG_DIR / "tool"
    tool_dir.mkdir(parents=True)
    (tool_dir / "custom.ts").write_text("export default tool({})", encoding="utf-8")

    rows = {t["name"]: t for t in skills.discover_tools(project_path=tmp_path)}

    assert rows["perun_grep"]["blockable"] is False
    assert rows["perun_grep"]["action"] == ""
    assert rows["perun_grep"]["note"]
    assert rows["custom"]["blockable"] is False

def test_archivable_is_reported_with_the_reason_it_is_not(tmp_path, monkeypatch):
    """The page offered Archive for rows the service can only refuse."""
    _isolate(monkeypatch, tmp_path)
    _skill_md(tmp_path / "cfg" / "skills" / "plain")
    _skill_md(tmp_path / "cfg" / "skills" / "group" / "nested")
    shared = tmp_path / "shared"
    _skill_md(shared / "team")
    (tmp_path / "cfg" / "opencode.json").write_text(
        json.dumps({"skills": [str(shared)]}), encoding="utf-8"
    )

    rows = {row["id"]: row for row in skills.discover_skills(None)}

    assert rows["plain"]["archivable"] is True
    assert rows["plain"]["archive_note"] == ""
    assert rows["nested"]["archivable"] is False
    assert "nested below its scanned root" in rows["nested"]["archive_note"]
    assert rows["team"]["archivable"] is False
    assert "shared" in rows["team"]["archive_note"]
    assert rows["opencode"]["archivable"] is False
    assert "no file on disk" in rows["opencode"]["archive_note"]


def test_a_skill_directory_declared_globally_is_not_project_local(tmp_path, monkeypatch):
    """A global config entry outside the project chain stays machine-wide, even
    though a project asked for the list."""
    import tempfile

    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    shared = Path(tempfile.mkdtemp(prefix="perun-shared-"))
    _skill_md(shared / "team")
    (tmp_path / "cfg" / "opencode.json").write_text(
        json.dumps({"skills": [str(shared)]}), encoding="utf-8"
    )
    own = project / "own-skills"
    _skill_md(own / "mine")
    (project / "opencode.json").write_text(
        json.dumps({"skills": [str(own)]}), encoding="utf-8"
    )

    try:
        rows = {row["id"]: row for row in skills.discover_skills(project)}

        assert rows["team"]["project_local"] is False
        assert rows["mine"]["project_local"] is True
    finally:
        import shutil
        shutil.rmtree(shared, ignore_errors=True)


def test_perun_mcp_tools_are_read_from_the_server_module(tmp_path):
    """The five-entry snapshot hid thirty tools a session actually has."""
    module = tmp_path / "fake_mcp.py"
    module.write_text(
        "class MCP:\n"
        "    def tool(self, fn=None, **kwargs):\n"
        "        return fn if fn else (lambda f: f)\n"
        "mcp = MCP()\n"
        "\n"
        "@mcp.tool\n"
        "def perun_alpha() -> str:\n"
        '    """Alpha tool.\n'
        "\n"
        '    Longer text that is not the advert.\n'
        '    """\n'
        "    return ''\n"
        "\n"
        "@mcp.tool(name='beta')\n"
        "def perun_beta() -> str:\n"
        "    return ''\n"
        "\n"
        "def helper() -> None:\n"
        "    return None\n",
        encoding="utf-8",
    )

    rows = skills.perun_mcp_tools(module)

    assert [row["name"] for row in rows] == ["perun_alpha", "perun_beta"]
    assert rows[0]["description"] == "Alpha tool."
    assert rows[1]["description"] == ""


def test_a_missing_mcp_server_falls_back_to_the_known_names(tmp_path):
    rows = skills.perun_mcp_tools(tmp_path / "nope.py")
    assert {row["name"] for row in rows} == {row["name"] for row in skills.PERUN_MCP_TOOLS}


def test_the_real_mcp_server_contributes_more_than_the_old_snapshot():
    if not Path(config.MCP_SERVER).is_file():
        import pytest
        pytest.skip("no MCP server in this checkout")
    assert len(skills.perun_mcp_tools()) > len(skills.PERUN_MCP_TOOLS)


def test_a_config_with_an_inline_comment_reads_like_the_writer_reads_it(tmp_path, monkeypatch):
    """Two JSONC parsers disagreed: the inventory called the file invalid while
    the writer could edit it, so the page showed no rules at all."""
    _isolate(monkeypatch, tmp_path)
    _skill_md(tmp_path / "cfg" / "skills" / "quiet")
    (tmp_path / "cfg" / "opencode.json").write_text(
        '{\n  // the operator denies it\n'
        '  "permissions": [{"action": "skill", "resource": "quiet", "effect": "deny"}] // here\n'
        "}\n",
        encoding="utf-8",
    )

    rows = {row["id"]: row for row in skills.discover_skills(None)}

    assert rows["quiet"]["permission"] == "deny"
    assert skills.config_warnings(None) == []


def test_tool_rows_explain_a_scope_override(tmp_path, monkeypatch):
    _isolate(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    _write = lambda p, d: (p.parent.mkdir(parents=True, exist_ok=True),
                           p.write_text(json.dumps(d), encoding="utf-8"))
    _write(tmp_path / "cfg" / "opencode.json",
           {"permissions": [{"action": "shell", "resource": "*", "effect": "deny"}]})
    _write(project / ".opencode" / "opencode.json",
           {"permissions": [{"action": "shell", "resource": "*", "effect": "allow"}]})

    rows = {row["name"]: row for row in skills.discover_tools(project)}

    assert rows["shell"]["permission"] == "allow"
    assert rows["shell"]["permission_scopes"]["global"]["effect"] == "deny"
    assert rows["shell"]["permission_scopes"]["project"]["effect"] == "allow"
