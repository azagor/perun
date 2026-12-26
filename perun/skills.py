"""Discover the OpenCode skills and tools that will actually reach an agent.

The inventory is what the dashboard shows and what a project task is allowed to
name, so it has to be **measured, not asserted**. Skills are scanned from every
source OpenCode documents, lowest precedence first, and a later source wins on a
duplicate id (the same rule OpenCode applies):

    bundled < .claude sources < .agents sources < ~/.config/opencode/skills
            < project .opencode/skills < explicit ``skills`` entries in
              opencode.json

The two compatibility groups each cover the user's home and then every ancestor
of the project, farthest first, so the nearest directory wins *within* a group.
They are sequential, not one tier: a global ``.agents`` skill outranks a
project-local ``.claude`` one, and both sit below ``~/.config/opencode/skills``.
That is the order OpenCode documents, and it is not the intuitive one, so the
tests pin it rather than trusting this paragraph.

Config documents are read the same way -- measured, not assumed: the global
file, then a pass over every ancestor's direct ``opencode.json(c)`` from the
filesystem root down, then a second pass over ``.opencode/opencode.json(c)`` in
that order. So a far ancestor's ``.opencode`` file outranks a nearer direct one,
and the project's own ``.opencode`` config is the highest project source.

Everything the old module claimed from a hardcoded list is derived from a file
path here, or reported as ``bundled``/``archived`` with no path at all. That
matters: it used to advertise three skills that had been moved to
``skills_archive`` (invisible to OpenCode) and omit the two OpenCode ships.

A skill's **id** is path-derived; it is what the ``skill`` tool loads and what a
prompt names as ``@<id>``, while the frontmatter ``name`` is only a display
label. ``metadata.opencode/autoinvoke``
(or ``disable-model-invocation``) and a ``skill`` permission rule decide whether
the model is told about it at all, so both are reported as ``advertised``.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover - PyYAML is a declared dependency
    yaml = None  # type: ignore

from . import config, opencode_config


# OpenCode skill IDs are path-derived. The documented portable pattern is
# ``^[a-z0-9]+(-[a-z0-9]+)*$``, but v2 does not enforce it, so discovery reports
# whatever the directory is named rather than hiding a skill OpenCode would load.

# Perun's own archive for a skill that was switched off by moving its directory
# out of a scanned source. It lives beside the global skills so a restore is a
# move back, and it is never scanned by OpenCode.
ARCHIVE_DIRNAME = "skills_archive"
#: Records where an archived skill came from, so Restore can put it back.
ARCHIVE_INDEX = ".perun-archive.json"

# Compatibility sources OpenCode reads in addition to its own directories: the
# global pair, plus the same pair in each ancestor of the project. The order
# matters: later roots win on a duplicate id.
COMPAT_DIRS: tuple[tuple[str, ...], ...] = ((".claude", "skills"), (".agents", "skills"))

# Skills shipped inside OpenCode itself. They have no path on disk, cannot be
# removed or edited, and can only be hidden with a ``skill`` permission rule.
# This list is a snapshot: re-check it when the OpenCode version changes, and
# prefer a disk skill over a bundled one with the same id.
BUNDLED_SKILLS: tuple[dict[str, Any], ...] = (
    {
        "id": "opencode",
        "description": "Use this skill for any question about OpenCode itself, including how OpenCode works, "
        "using or configuring it, migrating between versions, troubleshooting it, developing plugins or "
        "integrations, and contributing to the OpenCode codebase. Also use it for OpenCode agents, commands, "
        "skills, tools, permissions, MCP servers, providers, models, themes, keybinds, formatters, the CLI, "
        "TUI, desktop app, and web app.",
    },
    {
        "id": "report",
        "description": "Use when the user wants to report an OpenCode issue or bug. Collect standard "
        "diagnostics, add user-specific reproduction context, and publish the issue with GitHub CLI.",
    },
)

# The documented built-in tool set. ``lsp``/``apply_patch``/``bash`` are gone on
# purpose: the current OpenCode calls them ``patch`` and ``shell`` and no longer
# documents an ``lsp`` tool, so listing the old names would put tools in the
# dashboard that an agent is never offered.
#
# There is no ``opencode debug tools`` to measure this against (0.22.x has
# ``debug agents|config|paths|...`` only), so it is a hand-checked snapshot: a
# name a build does not offer yields a switch that does nothing, which is why the
# image tool appears under both the name this build uses and the documented one.
BUILTIN_TOOLS: list[dict[str, Any]] = [
    {"name": "read", "description": "Read a file or a non-recursive directory listing."},
    {"name": "write", "description": "Create or overwrite a text file."},
    {"name": "edit", "description": "Replace text in an existing file."},
    {"name": "patch", "description": "Apply a multi-file patch."},
    {"name": "grep", "description": "Search file contents with a regular expression."},
    {"name": "glob", "description": "Find file paths from a glob pattern."},
    {"name": "shell", "description": "Run a command in the host shell."},
    {"name": "webfetch", "description": "Fetch one HTTP(S) URL."},
    {"name": "websearch", "description": "Search the selected web search provider."},
    {"name": "generate_image", "description": "Generate or edit an image (experimental)."},
    {"name": "experimental_image_generate", "description": "Generate or edit an image (experimental; current build name)."},
    {"name": "question", "description": "Ask the user a question."},
    {"name": "skill", "description": "Load an agent skill by id."},
    {"name": "subagent", "description": "Start a child session with a subagent."},
    {"name": "execute", "description": "Run JavaScript in Code Mode against the tool catalogue."},
    {"name": "browser", "description": "Control the browser attached by the desktop app."},
]

# Perun's MCP server contributes whatever it actually registers, so the rows are
# read from the server module instead of being listed here. This file used to
# carry a five-entry snapshot of a thirty-seven-tool server: the Tools tab then
# hid thirty tools a session really has, which is the same failure as a skill the
# inventory cannot see.
PERUN_MCP_TOOLS: list[dict[str, Any]] = [
    {"name": "perun_grep", "description": "Fast regex content search across a project."},
    {"name": "perun_ast_grep", "description": "Structural code search across a project."},
    {"name": "perun_global_grep", "description": "Regex content search across all registered projects."},
    {"name": "perun_global_ast_grep", "description": "Structural search across all registered projects."},
    {"name": "perun_unified_search", "description": "Vector memory + grep + ast-grep in one search."},
]
#: Used only when the server module cannot be parsed, so the page degrades to the
#: list it always had rather than to an empty one.
_PERUN_MCP_FALLBACK = PERUN_MCP_TOOLS
_MCP_TOOLS_CACHE: dict[str, Any] = {"key": None, "rows": []}


def _decorator_registers_tool(node: ast.AST) -> bool:
    target = node.func if isinstance(node, ast.Call) else node
    name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
    return name == "tool"


def perun_mcp_tools(server_path: str | Path | None = None) -> list[dict[str, Any]]:
    """``(name, description)`` for every tool Perun's MCP server registers.

    Parsed with ``ast`` -- never imported, never executed -- and cached by
    ``(path, mtime)`` so a dashboard request does not re-parse an 80 KB module.
    A decorator counts when its trailing name is ``tool``, which is how both
    ``@mcp.tool`` and ``@mcp.tool(...)`` register one.
    """
    path = Path(server_path) if server_path else Path(config.MCP_SERVER)
    try:
        stat = path.stat()
    except OSError:
        return [dict(row) for row in _PERUN_MCP_FALLBACK]
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if _MCP_TOOLS_CACHE.get("key") == key:
        return [dict(row) for row in _MCP_TOOLS_CACHE["rows"]]
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return [dict(row) for row in _PERUN_MCP_FALLBACK]
    rows: list[dict[str, Any]] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(_decorator_registers_tool(d) for d in node.decorator_list):
            continue
        doc = (ast.get_docstring(node) or "").strip().splitlines()
        rows.append({"name": node.name, "description": doc[0].strip() if doc else ""})
    if not rows:
        return [dict(row) for row in _PERUN_MCP_FALLBACK]
    _MCP_TOOLS_CACHE.update({"key": key, "rows": rows})
    return [dict(row) for row in rows]

_TOOL_SUFFIXES = (".ts", ".js", ".mjs")

#: A custom tool file is scanned for export names, never executed. One cap for
#: both the scan and the memory it costs.
_TOOL_FILE_READ_LIMIT = 200_000


# ----------------------------------------------------------------- reading ---
def _home() -> Path:
    """The user home a compatibility source hangs off (patched in tests)."""
    return Path.home()


def _project_roots(project_path: str | Path | None) -> list[Path]:
    """The project and its ancestors, farthest first.

    OpenCode searches project sources "from the current directory to the
    filesystem root", and a later source wins on a duplicate id — so the chain
    is walked root-first and the nearest directory is applied last.
    """
    if not project_path:
        return []
    base = Path(project_path).expanduser().resolve()
    chain = [base, *base.parents]
    chain.reverse()
    return chain


def path_is_global_source(path: str | Path) -> bool:
    """Whether *path* lives in a machine-wide source.

    The global skills directory, the global config tree it sits in, and the home
    compatibility directories (``~/.claude``, ``~/.agents``) are machine-wide. A
    project's own tree is not, **even when the project lives under the home
    directory** -- which is the common case, and exactly why "is it under home"
    cannot be the test: it would call every project skill global.
    """
    try:
        target = Path(path).expanduser().resolve()
    except OSError:
        return False
    home = _home()
    roots = [config.GLOBAL_SKILLS_DIR, config.OPENCODE_CONFIG_DIR]
    roots.extend(home.joinpath(*parts) for parts in COMPAT_DIRS)
    for root in roots:
        try:
            resolved = Path(root).expanduser().resolve()
        except OSError:
            continue
        if target == resolved or resolved in target.parents:
            return True
    return False


def _env_config_path() -> Path | None:
    """The ``OPENCODE_CONFIG`` document, when OpenCode would read one."""
    override = (os.environ.get("OPENCODE_CONFIG") or "").strip()
    if not override:
        return None
    path = Path(override).expanduser().resolve()
    return path if path.is_file() else None


def _global_document_paths() -> set[Path]:
    """Documents that come from the user's global config rather than the project."""
    paths = {
        (config.OPENCODE_CONFIG_DIR / name).resolve()
        for name in ("opencode.json", "opencode.jsonc")
    }
    env = _env_config_path()
    if env is not None:
        paths.add(env)
    return paths


def _config_documents(project_path: str | Path | None) -> list[Path]:
    """opencode.json(c) files that can contribute skills, lowest priority first.

    The order is measured against OpenCode's resolver, and it is not the obvious
    one: the global config comes first, then a pass over every ancestor's direct
    ``opencode.json(c)`` from the filesystem root down, and only then a second
    pass over ``.opencode/opencode.json(c)`` in the same order. A later document
    wins on a conflict, so a **far ancestor's** ``.opencode`` config outranks a
    **nearer direct** one -- the two groups are sequential, not one tier.

    ``OPENCODE_CONFIG`` is appended after the global file rather than replacing
    it, because that is what OpenCode does; reading it here is what keeps a
    global block written there visible to the inventory.
    """
    out: list[Path] = []

    def _add(base: Path) -> None:
        for name in ("opencode.json", "opencode.jsonc"):
            path = base / name
            if path.is_file() and path not in out:
                out.append(path)

    _add(config.OPENCODE_CONFIG_DIR)
    override = _env_config_path()
    if override is not None and all(override != seen.resolve() for seen in out):
        out.append(override)
    chain = _project_roots(project_path)
    for root in chain:  # direct configs, farthest ancestor first
        _add(root)
    project_dir = config.PROJECT_SKILLS_DIR.parent
    for root in chain:  # then .opencode configs, farthest ancestor first
        _add(root / project_dir)
    return out


def _parse_config(text: str) -> dict[str, Any] | None:
    """Parse one config document, or ``None`` when even the lenient pass fails.

    Delegates to :func:`opencode_config.parse_text` on purpose: the writer already
    parses a JSONC document there, and an inventory that called a commented file
    invalid while the writer edited it would report a rule that is not the one on
    disk.
    """
    try:
        return opencode_config.parse_text(text)
    except ValueError:
        return None


def _read_config(path: Path) -> tuple[dict[str, Any], str]:
    """``(config, status)`` where status is ``""``, ``"unreadable"`` or ``"invalid"``."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}, "unreadable"
    parsed = _parse_config(text)
    if parsed is None:
        return {}, "invalid"
    return parsed, ""


#: One config document as ``(path, parsed, status)``.
ConfigDocument = tuple[Path, dict[str, Any], str]


def read_config_documents(project_path: str | Path | None = None) -> list[ConfigDocument]:
    """Every config that could contribute, each read exactly once.

    One inventory needs the same documents for its catalogs, its permission
    rules and its warnings. Reading them once is what keeps a single request
    from parsing every file three times.
    """
    return [(doc, *_read_config(doc)) for doc in _config_documents(project_path)]


def config_warnings(
    project_path: str | Path | None = None,
    *,
    documents: list[ConfigDocument] | None = None,
) -> list[str]:
    """Config files that exist but could not be read or parsed.

    A config that silently yields nothing hides the skills, permissions and MCP
    servers it declares, so the dashboard is told instead of being shown a
    shorter, more confident inventory.
    """
    docs = read_config_documents(project_path) if documents is None else documents
    warnings: list[str] = []
    for doc, _data, status in docs:
        if status == "unreadable":
            warnings.append(f"{doc} exists but could not be read; its skills, permissions and MCP servers are not applied")
        elif status == "invalid":
            warnings.append(f"{doc} could not be parsed; its skills, permissions and MCP servers are not applied")
    return warnings


def _front_matter(text: str) -> dict[str, Any]:
    """The YAML front matter of a SKILL.md, or an empty mapping."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    body: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        body.append(line)
    else:
        return {}
    if not yaml:
        return {}
    try:
        data = yaml.safe_load("\n".join(body)) or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _autoinvoke(data: dict[str, Any]) -> bool:
    """Whether the frontmatter lets OpenCode advertise this skill to the model.

    ``opencode/autoinvoke`` wins when both switches are present — that is what
    the documented precedence says, and getting it backwards hides a skill the
    model is in fact offered.
    """
    metadata = data.get("metadata") or {}
    if isinstance(metadata, dict) and "opencode/autoinvoke" in metadata:
        return metadata.get("opencode/autoinvoke") is not False
    return data.get("disable-model-invocation") is not True


def _read_skill(md: Path, *, skill_id: str, source: str, project_local: bool) -> dict[str, Any] | None:
    """One skill entry, or ``None`` when the file is not a usable skill."""
    try:
        text = md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    data = _front_matter(text)
    if not data and not text.startswith("---"):
        # A flat markdown file with no front matter is still a skill body.
        data = {}
    description = str(data.get("description") or "").strip()
    display = str(data.get("name") or "").strip() or skill_id
    return {
        "id": skill_id,
        # ``name`` is the id on purpose: a task emits ``/<name>`` and OpenCode
        # resolves an id, not the label. ``display_name`` carries the label.
        "name": skill_id,
        "display_name": display,
        "description": description,
        "path": str(md),
        "source": source,
        "project_local": project_local,
        "builtin": source == "bundled",
        "archived": source == "archived",
        "autoinvoke": _autoinvoke(data),
    }


def _scan_root(root: Path, *, source: str, project_local: bool, depth: int = 0) -> list[dict[str, Any]]:
    """Skills under one source root, following OpenCode's layout rules.

    A root may hold flat ``*.md`` skills and/or ``<dir>/SKILL.md`` skills nested
    up to six levels. A directory that contains ``SKILL.md`` is one skill and is
    not searched further.
    """
    out: list[dict[str, Any]] = []
    if depth > 6 or not root.is_dir():
        return out
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return out
    for path in entries:
        if path.name.startswith(".") or path.name == "node_modules":
            continue
        if path.is_dir():
            md = path / "SKILL.md"
            if md.is_file():
                entry = _read_skill(md, skill_id=path.name, source=source, project_local=project_local)
                if entry:
                    out.append(entry)
                continue
            # A grouping directory: only its own SKILL.md children count.
            out.extend(_scan_root(path, source=source, project_local=project_local, depth=depth + 1))
            continue
        if depth == 0 and path.suffix.lower() == ".md" and path.name != "SKILL.md":
            entry = _read_skill(path, skill_id=path.stem, source=source, project_local=project_local)
            if entry:
                out.append(entry)
    return out


def _resolve_skill_source(entry: str, project_path: str | Path | None) -> tuple[Path | None, str]:
    """Resolve one ``skills`` config entry to a local root, or flag a catalog."""
    value = str(entry or "").strip()
    if not value:
        return None, ""
    if value.startswith(("http://", "https://")):
        return None, "catalog"
    path = Path(value).expanduser()
    if not path.is_absolute():
        # Documented: relative entries resolve against the active working
        # directory, not the config file.
        path = (Path(project_path) if project_path else Path.cwd()) / path
    return path, "config"


def _all_permission_rules(
    documents: list[ConfigDocument],
) -> list[tuple[str, str, str, Path]]:
    """``(action, resource, effect, document)`` for every rule, in order."""
    rules: list[tuple[str, str, str, Path]] = []
    for doc, data, _status in documents:
        for rule in data.get("permissions") or []:
            if not isinstance(rule, dict):
                continue
            effect = str(rule.get("effect") or "").lower()
            if effect not in ("allow", "ask", "deny"):
                continue
            rules.append((
                str(rule.get("action") or ""),
                str(rule.get("resource") or "*"),
                effect,
                doc,
            ))
    return rules


def _action_effects(documents: list[ConfigDocument]) -> dict[str, str]:
    """The last blanket (``resource: "*"``) effect per action.

    A tool's rule is written with ``*`` so it applies to every call, so that is
    what the inventory reads back. A narrower rule (``shell: git push *``) is a
    real restriction but not a disabled tool, and is deliberately not shown as
    one.
    """
    effects: dict[str, str] = {}
    for action, resource, effect, _doc in _all_permission_rules(documents):
        if resource == "*":
            effects[action] = effect
    return effects


def _permission_rules(documents: list[ConfigDocument]) -> list[tuple[str, str, Path]]:
    """``skill`` permission rules in evaluation order (last match wins).

    Each rule keeps the document it came from, so the page can say which config
    decided a skill instead of only that some rule did.
    """
    return [(resource, effect, doc)
            for action, resource, effect, doc in _all_permission_rules(documents)
            if action == "skill"]


def _permission_effect(rules: Iterable[tuple[str, str, Path]], skill_id: str) -> str:
    effect = ""
    for pattern, value, _doc in rules:
        if fnmatch.fnmatchcase(skill_id, pattern):
            effect = value
    return effect


def _empty_scopes() -> dict[str, dict[str, str]]:
    return {"global": {"effect": "", "file": ""}, "project": {"effect": "", "file": ""}}


def _permission_scopes(
    rules: Iterable[tuple[str, str, Path]],
    skill_id: str,
    global_paths: set[Path],
) -> dict[str, dict[str, str]]:
    """The deciding rule in each config scope, and the file it lives in.

    An empty ``effect`` means that scope has no matching rule. The resolved
    ``permission`` stays the last match across both scopes, which is what
    OpenCode applies; this only explains where it came from, so "blocked
    globally, allowed here" can be shown instead of a bare boolean.
    """
    scopes = _empty_scopes()
    for pattern, value, doc in rules:
        if not fnmatch.fnmatchcase(skill_id, pattern):
            continue
        scope = "global" if doc.resolve() in global_paths else "project"
        scopes[scope] = {"effect": value, "file": str(doc)}
    return scopes


def permission_rules(
    project_path: str | Path | None = None,
    *,
    action: str = "skill",
) -> list[tuple[str, str, Path]]:
    """Every rule for one permission action, in evaluation order (last match wins).

    Public because the dashboard writes rules as well as reading them, and a
    decision about *where* a rule went must come from the same order the
    inventory reports.
    """
    documents = read_config_documents(project_path)
    return [(resource, effect, doc)
            for name, resource, effect, doc in _all_permission_rules(documents)
            if name == action]


def config_scope(document: str | Path) -> str:
    """``"global"`` for a user-level config document, ``"project"`` otherwise."""
    return "global" if Path(document).resolve() in _global_document_paths() else "project"


def skill_permission_scopes(
    project_path: str | Path | None,
    skill_id: str,
) -> dict[str, dict[str, str]]:
    """The per-scope permission state for one id, read fresh from disk."""
    return permission_scopes(project_path, skill_id)


def permission_scopes(
    project_path: str | Path | None,
    resource: str,
    *,
    action: str = "skill",
) -> dict[str, dict[str, str]]:
    """The per-scope decision for one action and resource, read fresh from disk."""
    return _permission_scopes(
        permission_rules(project_path, action=action),
        str(resource),
        _global_document_paths(),
    )


def source_roots(project_path: str | Path | None = None) -> list[Path]:
    """Every directory Perun scans for skills — the global and project sources.

    Config-declared directories are deliberately absent: Perun will not move a
    file it does not own, and a shared team directory is exactly that.
    """
    roots: list[Path] = []

    def add(path: Path) -> None:
        try:
            resolved = path.expanduser().resolve()
        except OSError:  # pragma: no cover - a broken link is simply not a root
            return
        if resolved not in roots:
            roots.append(resolved)

    home = _home()
    for parts in COMPAT_DIRS:
        add(home.joinpath(*parts))
        for root in _project_roots(project_path):
            add(root.joinpath(*parts))
    add(config.GLOBAL_SKILLS_DIR)
    for root in _project_roots(project_path):
        add(root / config.PROJECT_SKILLS_DIR)
    return roots


def archive_roots(project_path: str | Path | None = None) -> list[Path]:
    """The archive beside each scanned root: ``<parent>/skills_archive``."""
    out: list[Path] = []
    for root in source_roots(project_path):
        archive = root.parent / ARCHIVE_DIRNAME
        if archive not in out:
            out.append(archive)
    return out


def skill_unit(path: str | Path) -> Path:
    """The thing a skill *is* on disk: its directory, or a flat ``.md`` file."""
    manifest = Path(path)
    return manifest.parent if manifest.name == "SKILL.md" else manifest


def _archivable(entry: dict[str, Any], scanned: set[Path]) -> tuple[bool, str]:
    """``(can archive, why not)`` for one live row.

    Archive moves a unit out of the directory Perun scans, so the row itself has
    to say when that is impossible: a bundled skill has no file, a config-declared
    directory may be shared by everyone, a symlink is the thing Perun refuses to
    follow, and a grouped skill sits *below* its scanned root. The dashboard used
    to offer the button for all four and then show a refusal, which reads as a bug
    in the page rather than a limit of the operation.
    """
    if not entry.get("path"):
        return False, "this skill has no file on disk, so there is nothing to move; block it instead"
    unit = skill_unit(str(entry["path"]))
    if unit.is_symlink():
        return False, "this skill is a link; move the link yourself"
    try:
        parent = unit.parent.resolve()
    except OSError:
        return False, "the skill's directory cannot be resolved"
    if parent in scanned:
        return True, ""
    if entry.get("source") == "config":
        return False, ("a config document declares this directory, and it may be shared, "
                       "so Perun will not move a file out of it; block it instead")
    return False, ("this skill is nested below its scanned root, so Perun will not move it "
                   "out; block it instead")


def _archive_index(root: Path) -> dict[str, Any]:
    """``name -> {origin, id}`` for one archive root, or an empty mapping."""
    path = root / ARCHIVE_INDEX
    if not path.is_file():
        # Checked first so an inventory that counts reads does not see one for a
        # file that is usually absent.
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def archived_skills(project_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Everything sitting in an archive, including rows a live skill shadows.

    ``discover_skills()`` hides an archived skill when a live one has the same id,
    because that is what OpenCode loads. Restore needs to see it anyway: the
    archive is what the user is asking about, and "unknown skill" would be wrong.
    """
    return _archived_entries(project_path)


def project_config_documents(project_path: str | Path | None) -> list[Path]:
    """The project's own config documents, lowest to highest precedence."""
    if not project_path:
        return []
    global_paths = _global_document_paths()
    return [p for p in _config_documents(project_path) if p.resolve() not in global_paths]


def own_project_config_documents(project_path: str | Path | None) -> list[Path]:
    """The project's config documents that live **inside the project itself**.

    A config in an ancestor counts as a project document by precedence, but it is
    shared by every project under it: a rule written there applies to all of them
    while the page that wrote it says "this project". Only the project's own tree
    can hold a per-project rule without that blast radius, and a created
    ``.opencode/opencode.json`` still outranks an ancestor's rule because it is the
    last project source OpenCode resolves.
    """
    if not project_path:
        return []
    try:
        base = Path(project_path).expanduser().resolve()
    except OSError:
        return []
    out: list[Path] = []
    for path in project_config_documents(project_path):
        try:
            parent = path.parent.resolve()
        except OSError:
            continue
        if parent == base or base in parent.parents:
            out.append(path)
    return out


def project_config_path(project_path: str | Path) -> Path:
    """Where a project config should be created when it has none.

    ``.opencode/opencode.json`` rather than the repository root: it is the
    highest-precedence project config OpenCode resolves, so a rule written there
    is not overridden by a direct file, and it leaves a hand-written
    ``opencode.json`` alone.
    """
    return Path(project_path).expanduser().resolve() / config.PROJECT_SKILLS_DIR.parent / "opencode.json"


def _bundled_entry(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["id"],
        "display_name": row["id"],
        "description": str(row.get("description") or ""),
        "path": "",
        "source": "bundled",
        "project_local": False,
        "builtin": True,
        "archived": False,
        "autoinvoke": True,
    }


def _archived_entries(project_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Skills Perun parked in an archive: present on disk, discoverable nowhere.

    The archive sits beside the source it came from (``<parent>/skills_archive``),
    so a project's archived skill stays in that project and a global one stays
    global. The origin is read from the archive's own index, which is what makes
    a restore possible after a restart.
    """
    out: list[dict[str, Any]] = []
    for root in archive_roots(project_path):
        index = _archive_index(root)
        # The archive sits beside its source, so its location is the scope: beside
        # the global skills it is machine-wide, beside a project's it is that
        # project's -- including when the project itself lives under the home dir.
        project_local = not path_is_global_source(root)
        for entry in _scan_root(root, source="archived", project_local=project_local):
            meta = index.get(skill_unit(Path(entry["path"])).name) or {}
            entry.update({
                "archive_root": str(root),
                "origin": str(meta.get("origin") or ""),
            })
            out.append(entry)
    return out


# ---------------------------------------------------------------- skills ----
def discover_skills(
    project_path: str | Path | None = None,
    *,
    documents: list[ConfigDocument] | None = None,
) -> list[dict[str, Any]]:
    """Every skill OpenCode could see for *project_path*, plus what is archived.

    Each entry carries ``source`` (bundled/compat/global/project/config/archived),
    the ``permission`` effect that applies to it, and ``advertised`` — the single
    flag that answers "will the model be told this exists?".

    *documents* is ``read_config_documents()`` when a caller needs the same files
    for something else too (the warnings beside this list), so a request parses
    each config once instead of twice.
    """
    found: dict[str, dict[str, Any]] = {}

    def _add(entries: Iterable[dict[str, Any]]) -> None:
        for entry in entries:
            found[entry["id"]] = entry  # later source wins, as in OpenCode

    # 1. bundled (lowest precedence)
    _add(_bundled_entry(row) for row in BUNDLED_SKILLS)

    # 2 + 3. compatibility directories: global, then the project chain
    home = _home()
    chain = _project_roots(project_path)
    for parts in COMPAT_DIRS:
        _add(_scan_root(home.joinpath(*parts), source="compat", project_local=False))
        for root in chain:
            _add(_scan_root(root.joinpath(*parts), source="compat", project_local=True))

    # 4. the global OpenCode skills directory
    _add(_scan_root(config.GLOBAL_SKILLS_DIR, source="global", project_local=False))

    # 5. the project's own skills directories, farthest ancestor first
    for root in chain:
        _add(_scan_root(root / config.PROJECT_SKILLS_DIR, source="project", project_local=True))

    # 6. explicit ``skills`` entries in opencode.json (highest precedence)
    documents = (
        read_config_documents(project_path) if documents is None else documents
    )
    global_paths = _global_document_paths()
    catalogs: list[str] = []
    for doc, data, _status in documents:
        # The scope belongs to the document that declared the directory, not to the
        # directory's location: a global `skills` entry is machine-wide even when it
        # points inside the project's own tree.
        from_global_doc = doc.resolve() in global_paths
        for value in data.get("skills") or []:
            root, kind = _resolve_skill_source(str(value), project_path)
            if kind == "catalog":
                catalogs.append(str(value))
            elif root is not None:
                _add(_scan_root(root, source="config", project_local=not from_global_doc))

    rules = _permission_rules(documents)
    scanned = {p.resolve() for p in source_roots(project_path)}
    live = []
    for entry in found.values():
        effect = _permission_effect(rules, entry["id"])
        advertised = bool(entry["description"]) and entry["autoinvoke"] and effect != "deny"
        archivable, archive_note = _archivable(entry, scanned)
        live.append({
            **entry,
            "permission": effect,
            "permission_scopes": _permission_scopes(rules, entry["id"], global_paths),
            "advertised": advertised,
            "archivable": archivable,
            "archive_note": archive_note,
        })

    # Archived skills are listed after the live ones and are never advertised;
    # a live skill with the same id wins, because that is what OpenCode loads.
    archived = [a for a in _archived_entries(project_path) if a["id"] not in found]
    for entry in archived:
        entry.update({
            "permission": "",
            "advertised": False,
            "permission_scopes": _empty_scopes(),
            "archivable": False,
            "archive_note": "",
        })

    rows = sorted(live, key=lambda e: (e["id"], e["source"])) + sorted(archived, key=lambda e: e["id"])
    if catalogs:
        # A URL catalog cannot be enumerated without fetching it, so say so
        # instead of pretending it contributes nothing.
        rows.append({
            "id": "",
            "name": "",
            "display_name": catalogs[0],
            "description": "HTTP skills catalog — contents are fetched by OpenCode, not listed here.",
            "path": "",
            "source": "catalog",
            "project_local": False,
            "builtin": False,
            "archived": False,
            "autoinvoke": True,
            "permission": "",
            "permission_scopes": _empty_scopes(),
            "advertised": None,
            "catalogs": catalogs,
        })
    return rows


# ----------------------------------------------------------------- tools ----
def _tool_name_from_path(path: Path) -> str:
    return path.stem


def _export_names(text: str) -> list[str]:
    """Cheap scan for ``export default`` and ``export const name = tool(...)`` exports."""
    names: list[str] = []
    for line in text.splitlines():
        if re.search(r"^\s*export\s+default\b", line):
            names.append("default")
            continue
        m = re.match(r"^\s*export\s+(?:const\s+)?(\w+)\s*=", line)
        if m:
            names.append(m.group(1))
    return names


def perun_mcp_configured(
    project_path: str | Path | None = None,
    *,
    documents: list[ConfigDocument] | None = None,
) -> bool:
    """Whether a ``perun`` MCP server is declared in any config we can read."""
    docs = read_config_documents(project_path) if documents is None else documents
    for _doc, data, _status in docs:
        mcp = data.get("mcp") or {}
        if isinstance(mcp, dict):
            servers = mcp.get("servers") if isinstance(mcp.get("servers"), dict) else mcp
            if isinstance(servers, dict) and "perun" in servers:
                return True
    return False


#: Which permission action gates each built-in tool. Several tools share one
#: action, so blocking "write" is really blocking `edit`, and the page must say
#: so instead of implying three independent switches. `skill` is deliberately
#: absent: the Skills tab owns that action, and a `*` rule there would disable
#: every skill rather than one tool.
TOOL_ACTIONS: dict[str, str] = {
    "read": "read",
    "write": "edit",
    "edit": "edit",
    "patch": "edit",
    "glob": "glob",
    "grep": "grep",
    "shell": "shell",
    "webfetch": "webfetch",
    "websearch": "websearch",
    "generate_image": "generate_image",
    "experimental_image_generate": "generate_image",
    "question": "question",
    "subagent": "subagent",
    "execute": "execute",
    "browser": "browser",
}

#: Actions Perun will write a blanket rule for, from the Tools tab.
BLOCKABLE_ACTIONS: tuple[str, ...] = tuple(sorted(set(TOOL_ACTIONS.values())))


def discover_tools(
    project_path: str | Path | None = None,
    *,
    documents: list[ConfigDocument] | None = None,
) -> list[dict[str, Any]]:
    """Every tool an agent can be offered, with where it comes from.

    Built-ins are the documented name set, Perun's search tools appear only when
    its MCP server is actually configured, and custom tools are found under the
    project and global ``tool``/``tools`` directories — both spellings, because
    builds have shipped with each.

    A built-in also carries the permission ``action`` that gates it, whether
    Perun will write a rule for it, and the effect that resolves today. MCP and
    plugin tools carry none of that: their action names are either derived from a
    server id Perun cannot verify, or owned by the plugin that asserts them, so
    the page must not offer a switch that would do nothing.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    docs = read_config_documents(project_path) if documents is None else documents
    effects = _action_effects(docs)
    all_rules = _all_permission_rules(docs)
    global_paths = _global_document_paths()
    scope_cache: dict[str, dict[str, dict[str, str]]] = {}

    def _scopes_for(action: str) -> dict[str, dict[str, str]]:
        """The deciding rule in each scope for one action (a blanket rule is ``*``)."""
        if action not in scope_cache:
            scope_cache[action] = _permission_scopes(
                [(r, e, d) for a, r, e, d in all_rules if a == action], "*", global_paths
            )
        return scope_cache[action]

    def _entry(tool: dict[str, Any], source: str, builtin: bool, project_local: bool) -> dict[str, Any]:
        action = TOOL_ACTIONS.get(tool["name"], "") if builtin else ""
        if not action:
            if not builtin:
                why = ("an MCP tool's action is derived from its server id, which Perun cannot "
                       "verify" if source == "mcp" else
                       "a plugin tool enforces the permissions it asserts")
            else:
                why = ("Perun controls this action per skill on the Skills tab, not with a "
                       "blanket rule that would disable every skill")
            return {
                **tool, "source": source, "builtin": builtin, "project_local": project_local,
                "action": "", "blockable": False, "permission": "", "note": why,
                "shared_with": [], "permission_scopes": _empty_scopes(),
            }
        shared = [name for name, act in TOOL_ACTIONS.items()
                  if act == action and name != tool["name"]]
        return {
            **tool, "source": source, "builtin": True, "project_local": project_local,
            "action": action, "blockable": True,
            "permission": effects.get(action, ""), "note": "", "shared_with": shared,
            "permission_scopes": _scopes_for(action),
        }

    for t in BUILTIN_TOOLS:
        if t["name"] in seen:
            continue
        seen.add(t["name"])
        out.append(_entry(t, "builtin", True, False))

    if perun_mcp_configured(project_path, documents=docs):
        for t in perun_mcp_tools():
            if t["name"] in seen:
                continue
            seen.add(t["name"])
            out.append(_entry(t, "mcp", False, False))

    def _collect(root: Path, *, project_local: bool) -> None:
        if not root.is_dir():
            return
        for path in sorted(root.iterdir(), key=lambda p: p.name):
            if not (path.is_file() and path.suffix in _TOOL_SUFFIXES):
                continue
            base = _tool_name_from_path(path)
            names: list[str] = []
            try:
                # A tool file is scanned for exports, not loaded: a cap keeps one
                # runaway bundle from being read whole on every dashboard request.
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    text = handle.read(_TOOL_FILE_READ_LIMIT)
                extra = _export_names(text)
                # Detect a default export so the file itself becomes a tool.
                has_default = "default" in extra or base in extra
                named = [e for e in extra if e not in ("default", "tool", base)]
                if has_default:
                    names.append(base)
                for n in named:
                    names.append(f"{base}_{n}")
                # If no recognizable exports, fall back to the file name.
                if not names:
                    names.append(base)
            except OSError:
                names = [base]
            for name in names:
                if name in seen:
                    continue
                seen.add(name)
                out.append(_entry({
                    "name": name,
                    "description": f"Custom tool from {path.name}.",
                    "path": str(path),
                }, "project" if project_local else "global", False, project_local))

    if project_path:
        for dirname in ("tool", "tools"):
            _collect(Path(project_path) / ".opencode" / dirname, project_local=True)
    for dirname in ("tool", "tools"):
        _collect(config.OPENCODE_CONFIG_DIR / dirname, project_local=False)
    return out
