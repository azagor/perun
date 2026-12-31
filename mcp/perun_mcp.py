#!/usr/bin/env python3
"""Perun MCP server — expose the overseer to any OpenCode project.

Installed globally by ``python -m perun install`` so *every* project inherits
these tools without per-project configuration. The server is deliberately
thin: it just forwards to the Perun package (registry, memory, orchestrator).

Tools
-----
``perun_list_projects``  List every registered project.
``perun_project_info``   Details + recent activity for one project.
``perun_create_project`` Register/scaffold/clone a project.
``perun_update_project`` Rename, retag, or set model/agent, or write instructions.
``perun_delete_project`` Remove a project from the registry (files kept).
``perun_discover``       Rescan the configured roots for projects.
``perun_memory_search``  Search facts + indexed docs (this or all projects).
``perun_memory_store``   Store a durable fact (global or project scope).
``perunchat_room_memory`` Search PerunChat room memory (transcripts + durable facts).
``perun_context``        Retrieve context docs — keys, or the context for a task.
``perun_secret``         Read/write a named secret from the encrypted store.
``perun_docs_index``     (Re)index a project's docs into the vector store.
``perun_get_instructions`` Read a project's custom instructions (effective or a specific file).
``perun_set_instructions`` Set a project's custom instructions in ``.perun/instructions/*.md``.
``perun_list_instruction_files`` List project-local instruction Markdown files.
``perun_grep``           Fast regex content search across a project (ripgrep + fallback).
``perun_ast_grep``       Structural code search across a project (ast-grep + fallback).
``perun_global_grep``    Fast regex content search across *all* registered projects.
``perun_global_ast_grep`` Structural code search across *all* registered projects.
``perun_unified_search``  Unified cross-project search: vector memory + grep + ast-grep.
``perun_file_exists``    Check whether one or more paths exist.
``perun_list_directory`` List entries in a directory.
``perun_read_file``      Read a text file with line numbers.
``perun_get_manifest``   Read a project's perun.md manifest (data + body).
``perun_set_manifest``   Write a project's perun.md manifest.
``perun_list_checks``    List the operator-declared checks for a project.
``perun_run_check``      Run one declared check (exit code + output).
``perun_verify_proposal`` Verify an executed proposal's script, after the operator confirms.
``perun_start_session``  Start an agent run in a project (returns run id).
``perun_ask``            Run a prompt in a project and wait for the reply.
``perun_run_status``     Status / output of a run.
``perun_telegram_send``  Send a message to the configured Telegram chat.

Most tools accept an optional ``project`` (slug or path). When omitted, the
project is resolved from the current working directory.
"""

from __future__ import annotations

import functools
import logging
import os
import threading
import time

# FastMCP prints a startup banner and, with it, queries PyPI for a newer
# version. Both sit on the stdio handshake path that MCP clients time out, so
# neither may run: the banner is suppressed here and again in ``mcp.run``, and
# the update check is disabled outright (it is a network call with its own
# timeout inside a 60 s budget).
os.environ.setdefault("FASTMCP_SHOW_SERVER_BANNER", "false")
os.environ.setdefault("FASTMCP_SHOW_CLI_BANNER", "false")
os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")

import json
import sys
from pathlib import Path

# Everything below this line is the client's handshake latency, so it is
# measured and recorded (``perun mcp-health`` reads it) instead of guessed at.
_STARTUP_BEGAN = time.monotonic()

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fastmcp import Context, FastMCP  # noqa: E402

from perun import checks, config, context, control, db, discovery, grep, handbook, mcp_health, memory, orchestrator, projects, registry, secret_store  # noqa: E402

mcp = FastMCP("Perun")

# Diagnostics only: stderr is not the JSON-RPC stream, so a debug line is safe.
LOG = logging.getLogger("perun.mcp")

#: Set once the schema reconcile has run — including a failed one, because no
#: tool path reconciles it afterwards. ``_db_init_seconds`` is what it cost and
#: the startup record carries any failure, which is where it becomes visible.
_DB_READY = threading.Event()
_db_init_seconds = 0.0

#: A schema reconcile can lose a race with another Perun process's write lock.
#: Three short attempts cover that, and they happen off the handshake path.
_SCHEMA_ATTEMPTS = 3
_SCHEMA_RETRY_SECONDS = 1.0

# Nothing slow may block the stdio handshake. OpenCode fails the connect after
# 60 s, ``fastmcp`` alone costs several seconds to import, and every SQLite
# statement waits up to the 30 s busy timeout — so the schema work moves to the
# daemon thread below instead of running before the server can answer
# ``initialize``. The one case that stays synchronous is a brand-new home: there
# is no schema at all yet, no other process can hold a lock on it, and a tool
# call would otherwise hit a missing table.
if not config.DB_PATH.exists():
    _started = time.monotonic()
    db.init_db()
    _db_init_seconds = time.monotonic() - _started
    _DB_READY.set()


def _prepare_in_background(ready_at: float) -> None:
    # Every location starts its own MCP server and they all write this one
    # record, so each write carries this run's identity: a record left by a
    # concurrent process is replaced, not merged into. The identity goes in
    # first, and again with the schema numbers, for the same reason.
    identity = {
        "version": _perun_version(),
        "total_seconds": round(ready_at - _STARTUP_BEGAN, 3),
        "pid": os.getpid(),
        "python": sys.executable,
    }
    # Record the import cost first: it is what the client's connect deadline
    # actually competes with, and it must not be lost if the schema reconcile
    # then blocks on another process's write lock. The schema fields are cleared
    # so a run that is torn down before they are measured cannot inherit the
    # previous process's numbers.
    mcp_health.record_startup({
        **identity,
        "db_init_seconds": None,
        "db_init_error": "",
        "prepared_at": "",
    })
    # Reconcile the schema next: every tool needs it, and it is the one step
    # that can wait on another process's write lock. A transient lock is worth
    # retrying here, because a failure would otherwise leave this process on an
    # old schema for its whole life — no tool path reconciles it again.
    global _db_init_seconds
    db_error = ""
    if not _DB_READY.is_set():
        started = time.monotonic()
        for attempt in range(1, _SCHEMA_ATTEMPTS + 1):
            try:
                db.init_db()
            except Exception as exc:  # pragma: no cover - a lock holder
                db_error = f"{type(exc).__name__}: {exc}"[:200]
                LOG.warning("schema reconcile failed at MCP start "
                            "(attempt %d/%d): %s", attempt, _SCHEMA_ATTEMPTS,
                            db_error)
                if attempt < _SCHEMA_ATTEMPTS:
                    time.sleep(_SCHEMA_RETRY_SECONDS)
                continue
            db_error = ""
            break
        _db_init_seconds = time.monotonic() - started
        _DB_READY.set()
    # Recorded even when the home was created synchronously at import, so a
    # brand-new install still reports what the schema cost. The identity fields
    # come again so a concurrent start's record is replaced, not merged into.
    mcp_health.record_startup({
        **identity,
        "db_init_seconds": round(_db_init_seconds, 3),
        "db_init_error": db_error,
        "prepared_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
    })
    # The orchestrator (control plane) must exist for every tool call, so a brand
    # new machine with no projects can still be talked to. Registration is
    # idempotent and best-effort.
    try:
        control.ensure()
    except Exception:  # pragma: no cover - never block the MCP server from starting
        pass
    # Index the handbook so `perun_context` works on a machine that never re-ran
    # the installer. Content-hash based: after the first run this is a few small
    # SELECTs and no embedding calls.
    try:
        handbook.ensure_indexed()
    except Exception:  # pragma: no cover - never block the MCP server from starting
        pass


# Shared orchestrator for MCP-initiated runs so they live in the same in-memory
# event bus and can be observed/cancelled consistently.
_ORCH: orchestrator.Orchestrator | None = None


def _mcp_orchestrator() -> orchestrator.Orchestrator:
    global _ORCH
    if _ORCH is None:
        _ORCH = orchestrator.Orchestrator(config.Settings.load())
    return _ORCH


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _cwd_within(path: str) -> bool:
    """Whether the caller's working directory is inside *path*.

    The only identity an MCP caller has is its working directory, so it is also
    the boundary for a hidden project: ``perun`` (the control plane) is reachable
    from a session inside its own checkout and nowhere else.
    """
    try:
        cwd = Path.cwd().resolve()
        root = Path(path).resolve()
    except (OSError, ValueError):
        return False
    return cwd == root or root in cwd.parents


def _visible(project: dict | None) -> dict | None:
    """Hidden projects are scoped to their own directory, not to the machine."""
    if project and project.get("hidden") and not _cwd_within(
            str(project.get("path") or "")):
        return None
    return project


def _project_any(project: str | None = None, slug: str = "") -> dict | None:
    """The same lookup under either name.

    Tools here take ``project=`` and some take ``slug=`` (``update_project``,
    ``delete_project``). An agent that has just used one signature reaches for it
    again, and a rejected call is a whole round-trip per guess, so both spellings are
    accepted and the canonical one is named in each docstring.
    """
    return _resolve_project(project or (slug or None))


def _resolve_project(project: str | None) -> dict | None:
    if project:
        p = registry.get_project(project) or registry.get_project_by_path(project)
        return _visible(p)
    # Walk up from cwd looking for a registered path. Hidden projects are
    # included on purpose: the cwd is inside them, which is the access rule.
    try:
        cur = Path.cwd()
    except OSError:
        return None
    projects = registry.list_projects(include_hidden=True)
    by_path = {}
    for p in projects:
        try:
            by_path[os.path.normcase(os.path.abspath(p["path"]))] = p
        except Exception:
            continue
    for candidate in [cur, *cur.parents]:
        key = os.path.normcase(str(candidate))
        if key in by_path:
            return by_path[key]
    return None


def _project_line(p: dict) -> str:
    tag = "  [orchestrator]" if p.get("is_control") else ""
    return (f"{p['slug']}  —  {p['name']} ({p['kind']})"
            f"  [{p['path']}]{tag}")


def _normalize_project_instruction_filename(filename: str) -> tuple[str | None, str]:
    """Validate and normalize a project-local instruction filename.

    Rejects empty names, special directory entries (``.``, ``..``), and any
    path containing ``/`` or ``\\``. Ensures the filename ends with ``.md``.
    Returns ``(normalized_filename, "")`` on success or ``(None, error_msg)``.
    """
    filename = (filename or "").strip()
    if not filename:
        return None, "[perun] filename is required"
    # Segment-level traversal detection: after normalizing separators the name
    # must be exactly one non-special segment.
    parts = filename.replace("\\", "/").split("/")
    if len(parts) != 1 or parts[0] in ("", ".", ".."):
        return None, "[perun] filename must be a single safe name (no path separators or parent-directory references) ending in .md"
    if not filename.lower().endswith(".md"):
        return None, "[perun] filename must end in .md"
    return filename, ""


def _project_instruction_file_path(project: dict, filename: str) -> tuple[Path | None, str]:
    """Return the validated absolute path for a project-local instruction file."""
    normalized, error = _normalize_project_instruction_filename(filename)
    if error:
        return None, error
    root = Path(project["path"]).resolve()
    path = (root / orchestrator.PROJECT_INSTRUCTIONS_DIR / normalized).resolve()
    try:
        if not path.is_relative_to(root):
            raise ValueError("path escapes project root")
    except ValueError:
        return None, "[perun] filename must resolve inside the project directory"
    return path, ""


def _safe_int(value, name: str, min_val: int | None = None,
              max_val: int | None = None) -> tuple[int | None, str]:
    """Coerce ``value`` to int and optionally clamp between bounds.

    Returns ``(int_value, "")`` on success or ``(None, "[perun] ...")``.
    """
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None, f"[perun] {name} must be an integer"
    if min_val is not None and v < min_val:
        return None, f"[perun] {name} must be at least {min_val}"
    if max_val is not None and v > max_val:
        return None, f"[perun] {name} must be at most {max_val}"
    return v, ""


def _validate_projects_list(projects) -> tuple[list | None, str]:
    """Accept ``None`` or a list of slugs; reject other types.

    Returns ``(None, "")`` when the caller omitted the filter, and the list
    otherwise, so an explicit empty list stays distinguishable from "no
    filter" (an empty list means "no projects to search").
    """
    if projects is None:
        return None, ""
    if not isinstance(projects, list):
        return None, "[perun] projects must be a list of slugs or omitted"
    return projects, ""


# --------------------------------------------------------------------------- #
# Filesystem helpers (safe scoped access for the confined execute runtime)
# --------------------------------------------------------------------------- #
_MAX_READ_LINES = 2000          # hard upper bound for perun_read_file
_MAX_READ_BYTES = 2 * 1024 * 1024  # 2 MiB per read


def _allowed_filesystem_roots() -> list[Path]:
    """Return the roots agents may read through the MCP filesystem tools.

    Includes every registered project path, the Perun home/config trees, and
    the Perun runtime source tree so docs and context files are reachable.
    """
    roots: list[Path] = [
        config.HOME.resolve(),
        config.REPO_ROOT.resolve(),
        config.OPENCODE_CONFIG_DIR.resolve(),
        config.INSTRUCTIONS_DIR.resolve(),
    ]
    try:
        for p in registry.list_projects():
            path = p.get("path")
            if path:
                roots.append(Path(path).resolve())
    except Exception:
        pass
    return roots


def _is_path_within_allowed_roots(path: Path) -> bool:
    """True if ``path`` resolves inside at least one allowed root."""
    try:
        resolved = path.resolve()
    except (OSError, ValueError):
        return False
    for root in _allowed_filesystem_roots():
        try:
            if resolved == root or resolved.is_relative_to(root):
                return True
        except ValueError:
            continue
    return False


def _validate_readable_path(path_str: str) -> tuple[Path | None, str]:
    """Validate a user-supplied path for read access.

    Rejects empty strings, traversal outside allowed roots, and paths that do
    not exist. Returns ``(path, "")`` on success.
    """
    path_str = (path_str or "").strip()
    if not path_str:
        return None, "[perun] path is required"
    path = Path(path_str)
    # Reject obvious traversal before resolving.
    try:
        # Resolve with strict=False so non-existent final components can be
        # reported cleanly; parent resolution still catches "../etc/passwd".
        resolved = path.resolve(strict=False)
    except (OSError, ValueError) as exc:
        return None, f"[perun] invalid path: {exc}"
    if not _is_path_within_allowed_roots(resolved):
        return None, "[perun] path is outside the allowed read scope"
    if not resolved.exists():
        return None, f"[perun] path does not exist: {path_str}"
    return resolved, ""


def _validate_directory_path(path_str: str) -> tuple[Path | None, str]:
    """Validate a user-supplied directory path for listing."""
    path, error = _validate_readable_path(path_str)
    if error:
        return None, error
    if not path.is_dir():
        return None, f"[perun] not a directory: {path_str}"
    return path, ""


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
#: Budget cache: ``{ts, values}``. See ``_budget_chars()``.
_BUDGET_CACHE: dict = {"ts": 0.0, "values": {}}


def _budget_chars(name: str, default: int) -> int:
    """One of the two output budgets, cached for a few seconds.

    MCP tools can be called in bursts; reading ``config.json`` per call is
    needless file I/O, and a 5 s cache still applies a Settings change promptly.
    """
    now = time.time()
    values: dict[str, int] = _BUDGET_CACHE["values"]
    if now - float(_BUDGET_CACHE["ts"]) > 5.0:
        values = {}
        try:
            s = config.Settings.load()
            values = {
                "context_tool_budget_chars": max(
                    1000, int(getattr(s, "context_tool_budget_chars", 20000) or 20000)),
                "context_memory_budget_chars": max(
                    1000, int(getattr(s, "context_memory_budget_chars", 6000) or 6000)),
            }
        except Exception:
            pass
        _BUDGET_CACHE.update(ts=now, values=values)
    return int(values.get(name, default))


def _truncate(text: str, limit: int, what: str = "output") -> str:
    if not isinstance(text, str) or len(text) <= limit:
        return text
    omitted = len(text) - limit
    return (text[:limit].rstrip()
            + f"\n\n[perun] {what} truncated at {limit} chars; {omitted} more "
              "characters omitted. Narrow the query (include/max_results/project) "
              "or read the file for exact content.")


def _budgeted(fn):
    """Cap a search tool's output so one result set cannot flood the prompt."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return _truncate(fn(*args, **kwargs),
                         _budget_chars("context_tool_budget_chars", 20000))
    return wrapper


def _budgeted_memory(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return _truncate(fn(*args, **kwargs),
                         _budget_chars("context_memory_budget_chars", 6000),
                         "memory results")
    return wrapper


@mcp.tool
def perun_list_projects() -> str:
    """List every OpenCode project registered with Perun.

    Returns one line per project: slug, name, kind, and path. The project whose
    path contains the current working directory is marked with ``→``.
    """
    projects = registry.list_projects()
    if not projects:
        return ("[perun] No projects registered yet. Run "
                "`python -m perun discover` to scan your project roots.")
    here = _resolve_project(None)
    lines = [f"[perun] {len(projects)} project(s):"]
    for p in projects:
        mark = "→ " if here and p["id"] == here["id"] else "  "
        sessions = p.get("session_count", 0)
        facts = p.get("memory_count", 0)
        lines.append(f"{mark}{_project_line(p)}"
                     f"  (sessions={sessions}, facts={facts})")
    return "\n".join(lines)


@mcp.tool
def perun_project_info(project: str | None = None, slug: str = "") -> str:
    """Details for one project: counts, model/agent, and recent activity.

    Args:
        project: Project slug or absolute path. Omit to use the current
            working directory's project. ``slug`` is accepted as the same
            argument (this tool's sibling `perun_delete_project` calls it that).
    """
    p = _project_any(project, slug)
    if not p:
        target = project or slug or os.getcwd()
        return (f"[perun] No project found for '{target}'. Try "
                "`perun_list_projects`.")
    detail = registry.get_project(p["slug"]) or p
    stats = memory.stats(p["id"])
    lines = [
        f"[perun] {detail['name']} ({detail['slug']})",
        f"  path:        {detail['path']}",
        f"  kind:        {detail['kind']}",
        f"  description: {detail.get('description') or '(none)'}",
        f"  model:       {detail.get('model') or '(default)'}",
        f"  agent:       {detail.get('agent') or '(default)'}",
        f"  sessions:    {detail.get('session_count', 0)}",
        f"  memory:      facts={stats.get('facts_project', 0)}, "
        f"doc_chunks={stats.get('chunks', 0)}",
    ]
    recent = registry.list_activity(p["id"], limit=5)
    if recent:
        lines.append("  recent activity:")
        for a in recent:
            lines.append(f"    - [{a['kind']}] {a['message']}")
    return "\n".join(lines)


@mcp.tool
def perun_create_project(name: str = "", path: str = "", method: str = "existing",
                         clone_url: str = "", root: str = "", bootstrap: bool = True,
                         description: str = "", tags: str = "", model: str = "",
                         agent: str = "", instructions: str = "",
                         git_init: bool = False, git_remote: str = "",
                         git_branch: str = "", index_docs: bool = False,
                         confirm: bool = False) -> str:
    """Create, scaffold, or clone a project and register it with Perun.

    Args:
        name: Project name (defaults to the folder/repo name).
        path: Absolute target path. Required for ``new``; optional for ``clone``
            when ``root`` is given (the folder is named after the project).
        method: ``existing`` (register a folder that already exists — default),
            ``new`` (create the folder, optionally bootstrap a starter project),
            or ``clone`` (clone ``clone_url`` into ``path``).
        clone_url: Git URL for ``method="clone"``.
        root: Base directory to place the project under when ``path`` is empty.
        bootstrap: For ``new``, scaffold AGENTS.md + docs + .opencode.
        description/tags/model/agent/instructions: Optional project metadata.
            ``instructions`` is written to ``.perun/instructions/default.md``.
        git_init/git_remote/git_branch: Optional git configuration.
        index_docs: Index the project's docs into Perun's memory immediately.
        confirm: Required for ``method="clone"``: cloning fetches code from an
            arbitrary remote onto this machine.
    """
    if (method or "").strip().lower() == "clone" or (clone_url or "").strip():
        if not confirm:
            return ("[perun] Refused: pass confirm=True to clone a remote "
                    "repository onto this machine.")
    try:
        result = projects.create(
            method=method, name=name, path=path, clone_url=clone_url, root=root,
            bootstrap=bootstrap, description=description, tags=tags, model=model,
            agent=agent, instructions=instructions, git_init=git_init,
            git_remote=git_remote, git_branch=git_branch, index_docs=index_docs,
        )
    except projects.ProjectError as exc:
        return f"[perun] Could not create project: {exc}"
    p = result["project"]
    verb = "Created" if result.get("created") else "Updated"
    return (f"[perun] {verb} project `{p['slug']}` ({p['name']}) at {p['path']}.\n"
            f"  git: {'repo' if result.get('git', {}).get('is_repo') else 'no repo'}")


@mcp.tool
def perun_update_project(slug: str = "", name: str = "", description: str = "",
                         tags: str = "", model: str = "", agent: str = "",
                         agent_models: str = "", color: str = "",
                         instructions: str = "", project: str = "") -> str:
    """Update a project's registry metadata (empty fields are left unchanged).

    Args:
        slug: The project slug to update (``project`` is accepted as the same
            argument, as every other project tool spells it).
        name/description/tags/model/agent/color: New values (omit to keep).
        agent_models: JSON string with a map of agent id → model id (e.g.
            ``{\"plan\":\"provider/model\",\"build\":\"provider/other\"}``).
            Pass ``{}`` to clear per-agent defaults; an empty string leaves them
            unchanged.
        instructions: New custom instructions for the project's sessions, written
            to ``.perun/instructions/default.md``.
    """
    from perun import orchestrator

    p = _project_any(project, slug)
    if not p:
        return f"[perun] No such project: {project or slug}"
    fields: dict[str, Any] = {}
    for key, value in (("name", name), ("description", description),
                       ("tags", tags), ("model", model), ("agent", agent),
                       ("color", color)):
        if value:
            fields[key] = value
    if agent_models:
        try:
            parsed = json.loads(agent_models)
            if isinstance(parsed, dict):
                fields["agent_models"] = parsed
            else:
                return f"[perun] agent_models must be a JSON object, got {type(parsed).__name__}"
        except Exception as exc:
            return f"[perun] agent_models is not valid JSON: {exc}"
    previous_agent_models = p.get("agent_models")
    if not isinstance(previous_agent_models, dict):
        previous_agent_models = {}
    opencode_note = ""
    if fields:
        registry.update_project(slug, **fields)
        if "model" in fields or "agent" in fields or "agent_models" in fields:
            # Mirror into the project's opencode.json so the TUI honors it too.
            updated = registry.get_project(slug) or p
            cfg_result = projects.sync_opencode_config(
                updated, previous_agent_models=previous_agent_models)
            if cfg_result.get("warning"):
                opencode_note = f" (opencode.json: {cfg_result['warning']})"
            elif cfg_result.get("action") in ("created", "updated"):
                opencode_note = " (opencode.json updated)"
    wrote_instructions = bool(
        orchestrator.write_project_instruction_file(p["path"], instructions)
    )
    if not fields and not wrote_instructions:
        return f"[perun] Nothing to update for {slug}."
    registry.log_activity(p["id"], "config", "Project updated via MCP")
    changed = sorted(fields) + (["instructions"] if wrote_instructions else [])
    return f"[perun] Updated {slug}: {', '.join(changed)}.{opencode_note}"


@mcp.tool
def perun_delete_project(slug: str = "", confirm: bool = False, project: str = "") -> str:
    """Remove a project from the Perun registry. **Files on disk are kept.**

    Destructive: the registry entry, its sessions/runs, and its Perun memory are
    removed. The directory itself is never touched. Requires ``confirm=True``.

    Args:
        slug: The project slug to remove (``project`` is accepted as the same
            argument).
        confirm: Must be ``True`` — guards against accidental deletions.
    """
    p = _project_any(project, slug)
    if not p:
        return f"[perun] No such project: {project or slug}"
    if control.is_control(p):
        return "[perun] Refused: the Perun orchestrator project cannot be removed."
    if not confirm:
        return (f"[perun] Refused: pass confirm=True to delete `{slug}`. Files at "
                f"{p['path']} are NOT deleted — only the registry entry and memory.")
    registry.delete_project(slug)
    return (f"[perun] Removed `{slug}` from the registry. Files at {p['path']} "
            "were left untouched.")


@mcp.tool
def perun_discover(roots: str = "", max_depth: int = 1, index: bool = False,
                   confirm: bool = False) -> str:
    """Rescan the configured project roots and register anything found.

    Args:
        roots: Comma-separated roots to scan. Omit for the configured roots.
        max_depth: How deep to recurse (default 1).
        index: Also index each discovered project's docs.
        confirm: Required when ``roots`` is given, since scanning outside the
            configured roots registers arbitrary directories as projects.
    """
    root_list = [r.strip() for r in roots.split(",") if r.strip()] or None
    if root_list and not confirm:
        return ("[perun] Refused: pass confirm=True to scan roots outside the "
                "configured list (they would be registered as projects).")
    settings = config.Settings.load()
    result = discovery.discover_and_sync(root_list or list(settings.roots),
                                         max_depth=max_depth)
    created = result.get("created", [])
    updated = result.get("updated", [])
    if index:
        for slug in [*created, *updated]:
            p = registry.get_project(slug)
            if p:
                try:
                    memory.index_project_docs(p["id"])
                except Exception:  # pragma: no cover - indexing is best-effort
                    pass
    return (f"[perun] Scanned {result.get('scanned', 0)} candidate(s): "
            f"{len(created)} created ({', '.join(created) or 'none'}), "
            f"{len(updated)} updated ({', '.join(updated) or 'none'}).")


@mcp.tool
@_budgeted_memory
def perun_memory_search(query: str = "", project: str | None = None, k: int = 5,
                        all_projects: bool = False, slug: str = "",
                        q: str = "", limit: int = 0) -> str:
    """Search Perun's unified memory (facts + indexed docs) across projects.

    Use this for questions whose answer may live in *another* project's docs or
    in previously stored facts.

    Args:
        query: Natural-language question or keywords (``q`` is accepted as the
            same argument).
        project: Project slug/path to scope the search. Omit for the current
            project. ``slug`` is accepted as the same argument.
        k: Maximum number of results (1-8). ``limit`` is accepted as the same
            argument and wins when both are given.
        all_projects: Search the document store across every project.
    """
    query = query or q
    if not query:
        return "[perun] A `query` is required (keywords or a question)."
    if limit:
        k = limit
    k, error = _safe_int(k, "k", min_val=1, max_val=8)
    if error:
        return error
    p = _project_any(project, slug)
    results = memory.unified_search(query, p["id"] if p else 0, k=k,
                                    all_projects=all_projects)
    if not results:
        return "[perun] No matching memory."
    out = []
    for i, r in enumerate(results, 1):
        tag = "DOC" if r.get("source_type") == "doc" else "FACT"
        where = r.get("source_file") or r.get("topic") or ""
        preview = " ".join((r.get("content") or "").split())[:300]
        out.append(f"[{i}] {tag} score={r.get('score')} project={r.get('project_id')} {where}\n    {preview}")
        if r.get("paths"):
            out.append(f"    paths: {', '.join(r['paths'])}")
    return "\n".join(out)


@mcp.tool
def perun_memory_store(content: str, project: str | None = None,
                       global_scope: bool = False, topic: str = "general",
                       kind: str = "note", valid_to: str = "") -> str:
    """Store a durable fact in Perun's unified memory.

    Args:
        content: The fact to remember (one atomic statement per call).
        project: Project slug/path to scope the fact to.
        global_scope: Store as a global fact visible to every project.
        topic: Optional topic bucket (default "general").
        kind: rule|decision|note|log (rule/decision are candidates for prefetch).
        valid_to: Optional ISO-8601 expiry; after this the fact is invisible to search.
    """
    if project:
        p = _resolve_project(project)
        if not p:
            # Never fall back to a global fact for a project the caller named
            # (a typo, or a hidden project outside its own directory).
            return (f"[perun] No accessible project {project!r} from this "
                    "directory; nothing stored.")
    else:
        p = _resolve_project(None)
    scope = "global" if global_scope else ("project" if p else "global")
    pid = 0 if scope == "global" else (p["id"] if p else 0)
    res = memory.remember(content, project_id=pid, scope=scope, topic=topic,
                          source="mcp", kind=kind, valid_to=valid_to)
    if not res.get("ok"):
        return f"[perun] Not stored: {res.get('reason')}"
    if res.get("duplicate"):
        return "[perun] Already remembered (duplicate)."
    if res.get("merged"):
        return f"[perun] Merged near-duplicate into id={res['id']} (score={res.get('score')})."
    return f"[perun] Stored ({scope} scope, id={res['id']})."


@mcp.tool
def perun_memory_forget(fact_id: int) -> str:
    """Delete one fact by its id."""
    res = memory.forget(fact_id)
    if res.get("removed"):
        return f"[perun] Forgot fact {fact_id}."
    return f"[perun] No fact {fact_id} to remove."


@mcp.tool
def perun_memory_supersede(fact_id: int, content: str, topic: str = "general",
                           kind: str = "", valid_to: str = "") -> str:
    """Replace an existing fact with a new version, preserving its id."""
    res = memory.supersede(fact_id, content, topic=topic, kind=kind, valid_to=valid_to)
    if not res.get("ok"):
        return f"[perun] Not superseded: {res.get('reason')}"
    return f"[perun] Superseded fact {fact_id} (id preserved)."


@mcp.tool
@_budgeted_memory
def perunchat_room_memory(query: str, room: str, k: int = 5) -> str:
    """Search the memory of one PerunChat room.

    Returns transcripts and durable facts from the room, scoped by the room id.
    Use this when a participant references something that happened earlier in
    the conversation or when you need context beyond the most recent messages.

    Args:
        query: Natural-language question or keywords about the room history.
        room: The PerunChat room id (e.g. ``pub:global:general`` or ``grp:myproject:chat``).
            ``grp:`` rooms resolve to their bound project scope; all other rooms
            default to the reserved ``project_id=-1`` scope.
        k: Maximum number of entries to return (1-8).
    """
    k, error = _safe_int(k, "k", min_val=1, max_val=8)
    if error:
        return error
    if not room:
        return "[perun] room id is required."
    # Project rooms store under the real project id; public/private rooms use -1.
    pid = -1
    if room.startswith("grp:"):
        try:
            chat = registry.get_project_chat_by_room(room)
            if chat:
                proj = registry.get_project(chat.get("project_id"))
                if proj:
                    pid = int(proj["id"])
        except Exception:
            pass
    results = memory.search_room_facts(query, room_id=room, project_id=pid, top_k=k)
    if not results:
        return "[perun] No matching room memory."
    out = []
    for i, r in enumerate(results, 1):
        meta = r.get("meta") or {}
        sender = meta.get("sender") or "?"
        ttype = meta.get("type") or "fact"
        ts = r.get("ts", "")[:19]
        preview = " ".join((r.get("content") or "").split())[:300]
        out.append(f"[{i}] {ts} {sender} ({ttype}) score={r.get('score')}\n    {preview}")
    return "\n".join(out)


@mcp.tool
def perun_context(topic: str = "", project: str | None = None,
                  k: int = 3, mode: str = "auto") -> str:
    """Retrieve Perun context: reference docs, the key inventory, or the
    context for the task at hand.

    **Call this first when you start work in a Perun-managed project.** Pass a
    short description of *what you are about to do* and Perun resolves it into
    the reference material that task needs — build commands, server access,
    key files, project conventions, the MCP tool surface. You do not have to
    know which document holds the answer, and you should not guess.

    Args:
        topic: A context key ("handbook.build"), an anchor label
            ("CODEMAP", "Technical documentation"), or — most usefully — a
            description of what you are about to do.
        project: Project slug/path to scope to. Omit for the current project.
        k: Maximum number of documents to return (1-8).
        mode: "auto" (exact key -> anchor label/doc -> key substring ->
            semantic), "exact" (exact key or anchor label only), or "list"
            (the inventory of available keys).

    Anchor labels resolve through the project's ``perun.md`` manifest. If the
    anchored file is indexed, the matching section is returned; otherwise a
    small stub names the file and tells you how to fetch it.
    """
    k, error = _safe_int(k, "k", min_val=1, max_val=8)
    if error:
        return error
    mode = (mode or "auto").strip().lower()
    if mode not in ("auto", "exact", "list"):
        return "[perun] mode must be one of: auto, exact, list"
    p = _resolve_project(project)
    # The background preparer may still be indexing (startup must not block on
    # it); this is idempotent and, after the first run, a few small SELECTs.
    try:
        handbook.ensure_indexed()
    except Exception:  # pragma: no cover - a lookup still works without it
        pass
    try:
        hits = context.search(topic, project_id=p["id"] if p else 0, k=k, mode=mode)
    except Exception as exc:  # pragma: no cover - defensive
        return f"[perun] context lookup failed: {exc}"
    if mode == "list":
        return context.render_inventory(hits)
    return context.render_hits(hits)


@mcp.tool
def perun_secret(name: str = "", action: str = "get", value: str = "",
                 hint: str = "", scope: str = "auto",
                 project: str | None = None) -> str:
    """Read or write a named secret from Perun's encrypted secret store.

    Secrets live *outside* every prompt. A project file tells you the **name**
    of a secret; you fetch the value here, only when a task actually needs it.
    The value is encrypted at rest (Fernet), and the master password is
    protected with Windows DPAPI, bound to the current user.

    Use ``action="list"`` to see the available secret names and their hints —
    the listing never contains values.

    Args:
        name: The secret name, e.g. "deploy-token" or "ssh/prod-key".
        action: "get" (default), "set", "list" or "delete".
        value: The new value — for action="set" only.
        hint: A short, non-sensitive description of the secret.
        scope: "auto" (project scope when a project is resolved, else global),
            "global" or "project".
        project: Project slug/path to scope to. Omit for the current project.
    """
    action = (action or "get").strip().lower()
    if action not in ("get", "set", "list", "delete"):
        return "[perun] action must be one of: get, set, list, delete"
    p = _resolve_project(project)
    pid = int(p["id"]) if p else 0

    if action == "list":
        rows = secret_store.list_secrets(project_id=pid)
        if not rows:
            return "[perun] no secrets stored."
        out = ["[perun] secrets (names only):"]
        for r in rows:
            scope_txt = f"{r['scope']}" + (f":{r['project_id']}" if r["scope"] == "project" else "")
            hint_txt = f" — {r['hint']}" if r["hint"] else ""
            out.append(f"  - {r['name']} [{scope_txt}]{hint_txt}")
        return "\n".join(out)

    if action == "set":
        if not name or not value:
            return "[perun] set needs both a name and a value"
        use_scope = (scope or "auto").strip().lower()
        if use_scope == "auto":
            use_scope = "project" if pid else "global"
        if use_scope not in ("global", "project"):
            return "[perun] scope must be one of: auto, global, project"
        res = secret_store.set_secret(name, value, scope=use_scope,
                                      project_id=pid, hint=hint)
        if not res.get("ok"):
            return f"[perun] could not store the secret: {res.get('reason')}" \
                   + (f" ({res['hint']})" if res.get("hint") else "")
        return f"[perun] stored '{res['name']}' in {res['scope']} scope."

    if action == "delete":
        removed = secret_store.delete_secret(name, project_id=pid)
        return (f"[perun] deleted '{secret_store.normalize_name(name)}'."
                if removed else f"[perun] no secret named '{name}'.")

    # action == "get"
    if not name:
        return "[perun] get needs a name (or use action=\"list\")"
    row = secret_store.get_secret(name, project_id=pid)
    if row is None:
        return f"[perun] no secret named '{name}'."
    if row.get("error"):
        return f"[perun] {row['error']}"
    return (f"[perun] secret '{row['name']}' ({row['scope']} scope)\n"
            f"{(row['hint'] + chr(10)) if row['hint'] else ''}"
            f"{row['value']}")


@mcp.tool
def perun_docs_index(project: str | None = None) -> str:
    """(Re)index a project's docs (CODEMAP/CHANGELOG/TECHNICAL/README) for search.

    Args:
        project: Project slug/path. Omit for the current project.
    """
    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    res = memory.index_project_docs(p["id"])
    if not res.get("ok"):
        return f"[perun] Index failed: {res.get('reason')}"
    return (f"[perun] Indexed {res.get('chunks', 0)} chunk(s) from "
            f"{len(res.get('files', []))} file(s): {', '.join(res.get('files', []))}")


@mcp.tool
def perun_get_instructions(project: str | None = None, filename: str = "") -> str:
    """Read the custom instructions stored for a project.

    Instructions are scoped to a single project and are injected into every new
    agent session started in that project. If ``filename`` is omitted, the
    effective combined instructions from ``.perun/instructions/*.md`` are
    returned. If ``filename`` is given, that specific file is returned.

    Args:
        project: Project slug/path. Omit for the current project.
        filename: Optional project-local instruction filename to read.
    """
    from perun import orchestrator

    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    filename = (filename or "").strip()
    if filename:
        path, error = _project_instruction_file_path(p, filename)
        if error:
            return error
        if not path.exists():
            return f"[perun] Instruction file not found: {path.name}"
        name, enabled, body = orchestrator._load_project_instruction_file(path)
        return (f"[perun] Instruction file {path.name} for {p['slug']} "
                f"(enabled={enabled}):\n---\nname: {name}\nenabled: {enabled}\n---\n\n{body}")
    blocks = orchestrator._project_instruction_blocks(p)
    if not blocks:
        return f"[perun] No custom instructions set for {p['slug']}."
    return f"[perun] Effective instructions for {p['slug']}:\n\n" + "\n\n".join(blocks)


@mcp.tool
def perun_set_instructions(instructions: str,
                           filename: str = "",
                           enabled: bool = True,
                           project: str | None = None,
                           confirm: bool = False) -> str:
    """Set the custom instructions for a project.

    Writes ``instructions`` to ``.perun/instructions/<filename>`` (default
    ``default.md``) with YAML front matter.  Pass an empty ``instructions`` string
    to clear the file.

    Args:
        instructions: The full instruction text. Pass an empty string to clear.
        filename: Optional ``.perun/instructions/<filename>`` file to write.
        enabled: Front-matter enabled flag when writing by filename (default True).
        project: Project slug/path. Omit for the current project.
        confirm: Must be ``True``. Instructions are durable and are injected into
            every *new* session of the project, so this deliberately cannot
            happen as a side effect of reading file content.
    """
    from perun import orchestrator

    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    filename = (filename or "").strip()
    if not filename:
        filename = "default.md"
    path, error = _project_instruction_file_path(p, filename)
    if error:
        return error
    if not confirm:
        return ("[perun] Refused: pass confirm=True to change "
                f"`.perun/instructions/{path.name}` — instructions apply to every "
                "new session of this project.")
    name = path.stem
    text = orchestrator._build_frontmatter({"name": name, "enabled": enabled}) + f"{instructions}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    registry.log_activity(p["id"], "config", f"Instruction file {path.name} saved")
    if not instructions.strip():
        return f"[perun] Cleared instruction file {path.name} for {p['slug']}."
    return f"[perun] Wrote instruction file {path.name} for {p['slug']} ({len(instructions)} chars)."


@mcp.tool
def perun_list_instruction_files(project: str | None = None) -> str:
    """List project-local instruction Markdown files for a project.

    Args:
        project: Project slug/path. Omit for the current project.
    """
    from perun import orchestrator

    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    files = orchestrator._project_instruction_files(p)
    if not files:
        return f"[perun] No instruction files for {p['slug']}."
    lines = [f"[perun] Instruction files for {p['slug']}:"]
    for path in files:
        name, enabled, body = orchestrator._load_project_instruction_file(path)
        lines.append(f"  - {path.name}: {name} (enabled={enabled}, {len(body)} chars)")
    return "\n".join(lines)


@mcp.tool
@_budgeted
def perun_grep(pattern: str, project: str | None = None,
               case_sensitive: bool = True, whole_word: bool = False,
               include: str = "", max_results: int = 50) -> str:
    """Search file contents in a project with ripgrep (or a Python fallback).

    Args:
        pattern: POSIX/ripgrep regex.
        project: Project slug/path. Omit for the current project.
        case_sensitive: False to ignore case.
        whole_word: True to match whole words only.
        include: Optional glob filter (e.g. "*.py").
        max_results: Maximum matches to return (1-200).
    """
    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    if not (pattern or "").strip():
        return "[perun] pattern is required"
    max_results, error = _safe_int(max_results, "max_results", min_val=1, max_val=200)
    if error:
        return error
    result = grep.rg_search(
        pattern, p["path"],
        case_sensitive=case_sensitive, whole_word=whole_word,
        include=include or None, max_results=max_results,
    )
    if not result.get("ok"):
        return f"[perun] search failed: {result.get('error')}"
    matches = result.get("matches", [])
    if not matches:
        return "[perun] No matches."
    lines = [f"{m['file']}:{m['line']}:{m['column']}  {m['text']}" for m in matches]
    return "[perun] Matches:\n" + "\n".join(lines) + f"\n\n(tool={result.get('tool')}, total={len(matches)})"


@mcp.tool
@_budgeted
def perun_ast_grep(rule: str, project: str | None = None,
                   max_results: int = 50) -> str:
    """Structural code search in a project with ast-grep (or a Python fallback).

    Args:
        rule: An ast-grep rule, e.g. "$F($$$ARGS)" or a YAML rule.
        project: Project slug/path. Omit for the current project.
        max_results: Maximum matches to return (1-200).
    """
    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    if not (rule or "").strip():
        return "[perun] rule is required"
    max_results, error = _safe_int(max_results, "max_results", min_val=1, max_val=200)
    if error:
        return error
    result = grep.ast_grep_search(rule, p["path"], max_results=max_results)
    if not result.get("ok"):
        return f"[perun] search failed: {result.get('error')}"
    matches = result.get("matches", [])
    if not matches:
        return "[perun] No matches."
    lines = [f"{m['file']}:{m['line']}:{m['column']}  {m['text']}" for m in matches]
    return "[perun] Matches:\n" + "\n".join(lines) + f"\n\n(tool={result.get('tool')}, total={len(matches)})"


@mcp.tool
@_budgeted
def perun_global_grep(pattern: str, projects: list[str] | None = None,
                      case_sensitive: bool = True, whole_word: bool = False,
                      include: str = "", max_results: int = 20) -> str:
    """Regex content search across *all* registered projects (or a subset).

    Args:
        pattern: POSIX/ripgrep regex.
        projects: Optional list of project slugs to restrict the search.
        case_sensitive: False to ignore case.
        whole_word: True to match whole words only.
        include: Optional glob filter (e.g. "*.py").
        max_results: Maximum total matches to return (default 20, max 200).
    """
    if not (pattern or "").strip():
        return "[perun] pattern is required"
    max_results, error = _safe_int(max_results, "max_results", min_val=1, max_val=200)
    if error:
        return error
    projects, error = _validate_projects_list(projects)
    if error:
        return error
    all_projects = registry.list_projects()
    if projects is not None:
        allowed = {p.strip().lower() for p in projects if isinstance(p, str) and p.strip()}
        all_projects = [p for p in all_projects if p["slug"].lower() in allowed]
    if not all_projects:
        return "[perun] No projects to search."
    result = grep.rg_search_global(
        pattern, all_projects,
        case_sensitive=case_sensitive, whole_word=whole_word,
        include=include or None, max_results=max_results,
    )
    if not result.get("ok"):
        return f"[perun] search failed: {result.get('error')}"
    matches = result.get("matches", [])
    if not matches:
        return "[perun] No matches."
    lines = [f"{m.get('project','?')}/{m['file']}:{m['line']}:{m['column']}  {m['text']}" for m in matches]
    return "[perun] Matches:\n" + "\n".join(lines) + f"\n\n(tool={result.get('tool')}, projects={result.get('projects_searched')}, total={len(matches)})"


@mcp.tool
@_budgeted
def perun_global_ast_grep(rule: str, projects: list[str] | None = None,
                          max_results: int = 20) -> str:
    """Structural code search across *all* registered projects (or a subset).

    Args:
        rule: An ast-grep rule, e.g. "$F($$$ARGS)" or a YAML rule.
        projects: Optional list of project slugs to restrict the search.
        max_results: Maximum total matches to return (default 20, max 200).
    """
    if not (rule or "").strip():
        return "[perun] rule is required"
    max_results, error = _safe_int(max_results, "max_results", min_val=1, max_val=200)
    if error:
        return error
    projects, error = _validate_projects_list(projects)
    if error:
        return error
    all_projects = registry.list_projects()
    if projects is not None:
        allowed = {p.strip().lower() for p in projects if isinstance(p, str) and p.strip()}
        all_projects = [p for p in all_projects if p["slug"].lower() in allowed]
    if not all_projects:
        return "[perun] No projects to search."
    result = grep.ast_grep_search_global(rule, all_projects, max_results=max_results)
    if not result.get("ok"):
        return f"[perun] search failed: {result.get('error')}"
    matches = result.get("matches", [])
    if not matches:
        return "[perun] No matches."
    lines = [f"{m.get('project','?')}/{m['file']}:{m['line']}:{m['column']}  {m['text']}" for m in matches]
    return "[perun] Matches:\n" + "\n".join(lines) + f"\n\n(tool={result.get('tool')}, projects={result.get('projects_searched')}, total={len(matches)})"


@mcp.tool
@_budgeted
def perun_unified_search(
    query: str = "",
    pattern: str = "",
    rule: str = "",
    projects: list[str] | None = None,
    memory: bool = True,
    grep: bool = True,
    ast_grep: bool = True,
    max_results: int = 20,
    max_memory: int = 6,
) -> str:
    """Unified search across all projects: vector memory + global grep + ast-grep.

    This is the preferred Perun search tool. Use it after consulting CODEMAP.

    Args:
        query: Natural-language query for semantic/conceptual memory search.
        pattern: Optional POSIX regex for global grep.
        rule: Optional ast-grep rule for structural search.
        projects: Optional project slugs to restrict the search.
        memory: Enable vector memory search (default True).
        grep: Enable global regex search when pattern is given (default True).
        ast_grep: Enable global structural search when rule is given (default True).
        max_results: Maximum code-level results to return (default 20, max 200).
        max_memory: Maximum memory results to return (default 6, clamped 1-50).

    Returns:
        Compact, ranked results with source attribution.
    """
    from perun import search as search_mod
    max_results, error = _safe_int(max_results, "max_results", min_val=1, max_val=200)
    if error:
        return error
    max_memory, error = _safe_int(max_memory, "max_memory", min_val=1, max_val=50)
    if error:
        return error
    projects, error = _validate_projects_list(projects)
    if error:
        return error
    result = search_mod.unified_search(
        query=query,
        pattern=pattern,
        rule=rule,
        projects=projects,
        use_memory=memory,
        use_grep=grep,
        use_ast_grep=ast_grep,
        max_code=max_results,
        max_memory=max_memory,
    )
    if not result.get("ok"):
        return f"[perun] search failed: {result.get('error')}"
    lines = [f"Tools used: {', '.join(result.get('tools_used', []))}",
             f"Projects searched: {result.get('projects_searched', 0)}", ""]
    if result.get("memory"):
        lines.append("Memory matches:")
        for m in result["memory"]:
            lines.append(f"  {m['project']}/{m.get('file','')}#{m.get('section','')}  {m['text']}")
    if result.get("code"):
        lines.append("Code matches:")
        for m in result["code"]:
            lines.append(f"  {m['project']}/{m['file']}:{m['line']}:{m['column']}  {m['text']}")
    return "\n".join(lines)


@mcp.tool
def perun_file_exists(paths: list[str]) -> str:
    """Check whether one or more paths exist within the allowed read scope.

    Args:
        paths: List of absolute or project-relative paths.
    """
    if not isinstance(paths, list) or not paths:
        return "[perun] paths must be a non-empty list"
    results = []
    for raw in paths:
        path, error = _validate_readable_path(raw)
        if error:
            results.append(f"{raw}: {error}")
        else:
            kind = "dir" if path.is_dir() else "file" if path.is_file() else "other"
            results.append(f"{raw}: exists ({kind})")
    return "[perun] File existence:\n" + "\n".join(results)


@mcp.tool
def perun_list_directory(path: str) -> str:
    """List entries in a directory within the allowed read scope.

    Args:
        path: Absolute directory path.
    """
    directory, error = _validate_directory_path(path)
    if error:
        return error
    try:
        entries = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        return f"[perun] could not list directory: {exc}"
    lines = [f"[perun] {len(entries)} entries in {path}:", ""]
    for entry in entries:
        marker = "d" if entry.is_dir() else "f" if entry.is_file() else "?"
        lines.append(f"  [{marker}] {entry.name}")
    return "\n".join(lines)


@mcp.tool
def perun_read_file(path: str, offset: int = 1, limit: int = 200) -> str:
    """Read a text file with line numbers.

    Args:
        path: Absolute path to a text file within the allowed read scope.
        offset: 1-based starting line (default 1).
        limit: Maximum lines to return (default 200, max 2000).
    """
    file_path, error = _validate_readable_path(path)
    if error:
        return error
    if not file_path.is_file():
        return f"[perun] not a file: {path}"
    offset, error = _safe_int(offset, "offset", min_val=1)
    if error:
        return error
    limit, error = _safe_int(limit, "limit", min_val=1, max_val=_MAX_READ_LINES)
    if error:
        return error
    try:
        size = file_path.stat().st_size
        if size > _MAX_READ_BYTES:
            return f"[perun] file too large ({size} bytes; max {_MAX_READ_BYTES})"
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"[perun] could not read file: {exc}"
    lines = text.splitlines()
    total = len(lines)
    start = offset - 1
    end = min(start + limit, total)
    if start >= total:
        return f"[perun] file has {total} lines; offset {offset} is out of range"
    numbered = [f"{i + 1}: {lines[i]}" for i in range(start, end)]
    header = f"[perun] {path} (lines {offset}-{end} of {total})"
    return header + "\n" + "\n".join(numbered)


@mcp.tool
def perun_get_manifest(project: str | None = None) -> str:
    """Read a project's Perun manifest (perun.md front matter + body).

    Args:
        project: Project slug/path. Omit for the current project.
    """
    import json as _json

    from perun import manifest
    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    snap = manifest.load(p["path"])
    if not snap["found"]:
        return (f"[perun] No manifest for {p['slug']}. Create one with "
                "`perun_set_manifest`, or generate one from the dashboard.")
    lines = [f"[perun] Manifest for {p['slug']} ({snap['path']}):"]
    lines.append(_json.dumps(snap["data"], indent=2, ensure_ascii=False))
    if snap["body"].strip():
        lines.append("--- body ---")
        lines.append(snap["body"].strip()[:4000])
    if snap["warnings"]:
        lines.append("warnings: " + "; ".join(snap["warnings"]))
    return "\n".join(lines)


@mcp.tool
def perun_set_manifest(data: dict, body: str = "", project: str | None = None,
                       confirm: bool = False) -> str:
    """Write a project's Perun manifest (perun.md).

    Args:
        data: The front-matter mapping (name, tags, docs, commands, anchors, …).
        body: Optional Markdown body shown as the project overview.
        project: Project slug/path. Omit for the current project.
        confirm: Must be ``True``. A manifest can seed durable instructions that
            are injected into every new session, so writing one cannot happen as
            a side effect.
    """
    from perun import manifest, projects, registry
    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    if not confirm:
        return ("[perun] Refused: pass confirm=True to write "
                f"`{p['path']}/perun.md` — a manifest can carry instructions that "
                "apply to every new session.")
    try:
        target = manifest.save(p["path"], data or {}, body or "")
    except manifest.ManifestError as exc:
        return f"[perun] Could not write manifest: {exc}"
    projects.sync_manifest(p)
    registry.log_activity(p["id"], "config", "Manifest updated via MCP")
    return f"[perun] Wrote manifest for {p['slug']} ({target})."


@mcp.tool
def perun_list_checks(project: str | None = None) -> str:
    """List the operator-declared checks for a project.

    A check is a named command the operator approved for unattended execution
    (``perun checks add <project> <name> "<command>"``). Checks live in Perun's
    own store, never in the project tree, so no proposal or room message can add
    one.

    Args:
        project: Project slug/path. Omit for the current project.
    """
    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    declared = checks.list_checks(p["id"])
    if not declared:
        return (f"[perun] No checks declared for {p['slug']}. The operator can add "
                "one with `perun checks add <project> <name> \"<command>\"`.")
    lines = [f"[perun] Checks for {p['slug']}:"]
    for check in declared:
        bits = [check["command"], f"{check['timeout_seconds']}s"]
        if check["pin_path"]:
            bits.append(f"pinned {check['pin_sha256'][:12]}")
        if check.get("env"):
            bits.append("env " + ",".join(sorted(check["env"])))
        last = check.get("last_status")
        if last:
            bits.append(f"last {last} ({check.get('last_exit_code')})")
        lines.append(f"  {check['name']}: " + ", ".join(bits))
    return "\n".join(lines)


@mcp.tool
def perun_run_check(name: str, project: str | None = None) -> str:
    """Run one operator-declared check and report its exit code and output.

    Only a declared name is accepted: this tool never takes a command, so it
    cannot be used to run arbitrary shell. A pinned check is refused when its
    reviewed file changed.

    Args:
        name: The check name (see ``perun_list_checks``).
        project: Project slug/path. Omit for the current project.
    """
    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    try:
        result = checks.run_declared(
            p, name, requester="mcp", trigger="mcp",
            max_timeout=checks.MCP_MAX_TIMEOUT,
        )
    except checks.CheckBusy as exc:
        return f"[perun] {exc}; try again when it finishes."
    except checks.CheckError as exc:
        return f"[perun] {exc}"
    return checks.format_result(result)


@mcp.tool
def perun_verify_proposal(proposal_id: str, target: str = "",
                          wait_seconds: int = 120, project: str | None = None,
                          ctx: Context = None) -> str:
    """Run an executed proposal's approved script, after the operator confirms.

    This is the one ad-hoc path: the command is *derived* from an approved
    script target (``.py``, ``.ps1``, ``.sh``, ``.bat``, ``.cmd``), never from
    free text in the proposal. The operator sees the exact command and the
    file's sha256, and the run is refused if the file changed after they
    answered. Nothing runs when they decline or do not answer.

    Args:
        proposal_id: The proposal to verify (it must be ``executed``).
        target: Optional target path when the proposal has several scripts.
        wait_seconds: How long to wait for the operator (default 120).
        project: Project slug/path. Omit to use the proposal's project.
    """
    from perun import action_proposals, attention

    proposal = action_proposals.get(proposal_id)
    if not proposal:
        return f"[perun] No such proposal: {proposal_id}"
    # A hidden project is scoped to its own checkout: never let the proposal id
    # be a side door around `_visible()`.
    p = _resolve_project(project) or _visible(
        registry.get_project(proposal["project_id"]))
    if not p or int(p["id"]) != int(proposal["project_id"]):
        return "[perun] That proposal belongs to a project this session cannot access."
    try:
        derived = checks.derive_proposal_verification(p, proposal, target)
    except checks.CheckError as exc:
        return f"[perun] Cannot verify: {exc}"

    session_id = _attention_session_id(ctx)

    def accepted(answer: str) -> bool:
        return str(answer).strip().lower() in {
            "run", "run it", "yes", "approve", "ok"}

    def run(confirmation_id: str) -> str:
        # The claim is atomic: a second tool call that saw the same answer cannot
        # run the script twice.
        if not checks.claim_confirmation(confirmation_id):
            return "[perun] Not run: that confirmation was already used."
        try:
            result = checks.run_proposal_verification(
                p, proposal, target=target, expected_sha256=derived["sha256"],
                requester=session_id or "mcp", trigger="proposal-verify",
                max_timeout=checks.MCP_MAX_TIMEOUT,
            )
        except checks.CheckBusy as exc:
            checks.release_confirmation(confirmation_id)
            return f"[perun] Not run: {exc}"
        except checks.CheckError as exc:
            return f"[perun] Not run: {exc}"
        return checks.format_result(result)

    # Reuse the earlier card. The room's tool call has a short wait window; when
    # the operator answers after it closed, the next call must not ask again.
    confirmation = checks.get_confirmation(
        int(p["id"]), proposal_id, derived["target"], derived["sha256"])
    if confirmation:
        item = (registry.get_attention(int(confirmation["attention_id"]))
                if confirmation.get("attention_id") else None)
        if item is None:
            checks.drop_confirmation(confirmation["id"])
        elif item["state"] == "open":
            answer = attention.wait(
                item["id"], max(30, min(int(wait_seconds or 120), 600)))
            if answer is None:
                return (f"[perun] Not run: still waiting for the operator "
                        f"(att_{item['id']}). Call perun_await_operator({item['id']}) "
                        "to wait again; the same card stays valid.")
            if not accepted(answer):
                return f"[perun] Not run: the operator chose '{answer}'."
            return run(confirmation["id"])
        else:
            answer = str(item.get("answer") or "")
            if not answer:
                # The card expired or was withdrawn without an answer: drop it
                # and ask once more.
                checks.drop_confirmation(confirmation["id"])
            elif not accepted(answer):
                return f"[perun] Not run: the operator chose '{answer}'."
            else:
                return run(confirmation["id"])

    # The card belongs to this OpenCode session when we have one; a tool call
    # from a room reply always does. Without it, fall back to the project room so
    # the operator can still answer (the card is what gates the run).
    if session_id:
        target_kind, target_id = "session", session_id
    else:
        chat = registry.get_project_chat(int(p["id"])) or {}
        room_id = str(chat.get("room_id") or "").strip()
        if not room_id:
            return ("[perun] Verification needs the operator's confirmation, but "
                    "this call has no session and the project has no chat room. "
                    "Ask the operator to run a declared check instead.")
        target_kind, target_id = "room", room_id
    question = (
        "Run this delivered script once?\n"
        f"  command: {derived['display']}\n"
        f"  target:  {derived['target']} ({derived['size']} bytes)\n"
        f"  sha256:  {derived['sha256']}\n"
        "Perun refuses if the file changes after you answer."
    )
    item = attention.request(
        p, target_kind, target_id, "check", question,
        options=[{"id": "run", "label": "Run it"},
                 {"id": "cancel", "label": "Cancel"}],
        ref={"session_id": session_id, "proposal_id": proposal_id,
             "sha256": derived["sha256"]},
        dedupe_key=registry.attention_dedupe_key(
            target_kind, target_id, "check",
            f"{proposal_id}:{derived['sha256']}"),
    )
    if item is None:
        return ("[perun] Could not record the confirmation request "
                "(attention store unavailable).")
    confirmation = checks.record_confirmation(
        int(p["id"]), proposal_id, derived["target"], derived["sha256"], item["id"])
    answer = attention.wait(item["id"], max(30, min(int(wait_seconds or 120), 600)))
    if answer is None:
        return (f"[perun] Not run: waiting for the operator (att_{item['id']}). "
                f"Call perun_await_operator({item['id']}) to wait again; the same "
                "card stays valid.")
    if not accepted(answer):
        return f"[perun] Not run: the operator chose '{answer}'."
    return run(confirmation["id"])


@mcp.tool
def perun_start_session(prompt: str, project: str | None = None,
                        model: str = "", agent: str = "",
                        session: str = "") -> str:
    """Start an OpenCode agent run in a project (non-blocking).

    Returns a run id; poll it with ``perun_run_status``.

    Args:
        prompt: The instruction for the target project's agent.
        project: Project slug/path. Omit for the current project.
        model: Optional model override.
        agent: Optional agent override.
        session: Optional OpenCode session id to continue.
    """
    p = _resolve_project(project)
    if not p:
        return "[perun] No project resolved; pass `project`."
    orch = _mcp_orchestrator()
    try:
        run = orch.start_run(p["slug"], prompt, model=model, agent=agent,
                             opencode_session_id=session)
    except ValueError as exc:
        return f"[perun] Could not start run: {exc}"
    return (f"[perun] Started run {run['run_uid']} in {p['slug']}. "
            f"Poll with perun_run_status(run_id='{run['run_uid']}').")


@mcp.tool
def perun_ask(prompt: str, project: str | None = None, model: str = "",
              agent: str = "", session: str = "", timeout: int = 1800,
              slug: str = "") -> str:
    """Run a prompt in a project's agent and wait for the reply.

    Args:
        prompt: Question/instruction for the agent.
        project: Project slug/path. Omit for the current project. ``slug`` is
            accepted as the same argument.
        model: Optional model override.
        agent: Optional agent override.
        session: Optional OpenCode session id to continue.
        timeout: Seconds to wait (default 1800).
    """
    p = _project_any(project, slug)
    if not p:
        return "[perun] No project resolved; pass `project`."
    orch = _mcp_orchestrator()
    result = orch.run_and_wait(p["slug"], prompt, timeout=timeout, model=model,
                               agent=agent, opencode_session_id=session)
    run = result.get("run") or {}
    reply = (result.get("reply") or run.get("output") or "").strip()
    status = run.get("status", "?")
    if status != "done" and not reply:
        return f"[perun] Run {status} in {p['slug']}: {(run.get('error') or '')[:800]}"
    return f"[{p['slug']}] {reply or '(no reply)'}"


@mcp.tool
def perun_run_status(run_id: str) -> str:
    """Status and (partial) output of a Perun agent run.

    Args:
        run_id: The run id returned by ``perun_start_session``.
    """
    run = registry.get_run(run_id)
    if not run:
        return f"[perun] No such run: {run_id}"
    proj = registry.get_project(run["project_id"])
    lines = [
        f"[perun] run {run_id}",
        f"  project: {proj['slug'] if proj else run['project_id']}",
        f"  status:  {run['status']}",
        f"  exit:    {run.get('exit_code')}",
    ]
    if run.get("error"):
        lines.append(f"  error:   {run['error'][:500]}")
    out = (run.get("output") or "").strip()
    if out:
        lines.append("  output:")
        lines.append(out[:2000])
    return "\n".join(lines)


def _current_run() -> tuple[dict | None, str]:
    """The run this process belongs to, and how it was found (or why it was not).

    Perun launches a run's terminal with ``PERUN_RUN_UID`` in its environment, and
    every descendant - ``opencode``, and this MCP server under it - inherits it. That
    is exact. The fallback is a guess with a reason: one live run in the project
    answers, and several do not, because reporting another agent's spend as this
    session's is worse than asking for a ``run_id``.
    """
    uid = str(os.environ.get("PERUN_RUN_UID", "") or "").strip()
    if uid:
        run = registry.get_run(uid)
        if run:
            return run, "by PERUN_RUN_UID"
    project = _resolve_project(None)
    if not project:
        return None, "no project for this directory"
    live = [r for r in registry.list_runs(project_id=int(project["id"]), limit=10)
            if str(r.get("status") or "") == "running"]
    if len(live) == 1:
        return live[0], "as this project's only live run"
    if len(live) > 1:
        names = ", ".join(str(r.get("run_uid")) for r in live[:4])
        return None, (f"{len(live)} runs are live in this project ({names}); pass "
                      "run_id - guessing would report another agent's spend")
    return None, "this project has no live run"


def _usage_model_lines(raw: str) -> list[str]:
    """The per-model breakdown, as lines, from whatever shape the snapshot stored."""
    try:
        models = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return []
    if not isinstance(models, dict):
        return []
    out: list[str] = []
    for name, entry in list(models.items())[:6]:
        entry = entry if isinstance(entry, dict) else {}
        tin = int(entry.get("tokens_in") or entry.get("input") or 0)
        tout = int(entry.get("tokens_out") or entry.get("output") or 0)
        cost = entry.get("cost_usd") or entry.get("cost") or 0
        line = f"    {name}: {tin:,} in / {tout:,} out"
        try:
            line += f", ${float(cost):.4f}" if float(cost or 0) else ""
        except (TypeError, ValueError):
            pass
        out.append(line)
    return out


@mcp.tool
def perun_usage(run_id: str = "", hours: int = 24) -> str:
    """What this session has spent - tokens, cache reads, dollars - and the roll-up.

    Read this instead of guessing at an endpoint when a question is "how much is this
    costing". It needs no call to the OpenCode service: Perun records the snapshot on
    the session row (``tokens_in``/``tokens_out``/``cache_read``/``cost_usd``), and
    this tool reads it.

    Args:
        run_id: A run uid from ``perun_start_session``. Omit for the run this session
            belongs to (``PERUN_RUN_UID``, else the newest live run of this project).
        hours: Window for the machine-wide and per-project roll-up (default 24).
    """
    run, why = (registry.get_run(run_id), "by run id") if run_id else _current_run()
    if run_id and not run:
        return f"[perun] No such run: {run_id}"

    lines: list[str] = []
    session: dict = {}
    if not run:
        lines.append(f"[perun] No run is attributable to this session ({why}), so there "
                     "is no per-session line. The roll-ups below are still real.")
    else:
        pk = run.get("session_pk")
        session = (registry.get_session(int(pk)) if pk else None) or {}
        if not session:
            oc_sid = str(run.get("opencode_session_id") or "").strip()
            if oc_sid:
                session = registry.find_session_by_opencode(
                    int(run.get("project_id") or 0), oc_sid) or {}
        project = registry.get_project(int(run.get("project_id") or 0)) or {}
        lines.append(f"[perun] run {run.get('run_uid')} ({project.get('slug', '?')}, "
                     f"{run.get('surface') or 'headless'}, {run.get('status')}), matched {why}")
        lines.append(f"  started:  {run.get('started_at') or '-'}")
        lines.append(f"  model:    {run.get('model') or '-'}   agent: {run.get('agent') or '-'}")
        if not session:
            lines.append("  session:  no session row, so nothing is metered yet")
        else:
            lines.append(f"  session:  {session.get('opencode_session_id') or '?'}")
            lines.append(f"  tokens:   {int(session.get('tokens_in') or 0):,} in / "
                         f"{int(session.get('tokens_out') or 0):,} out")
            lines.append(f"  cache:    {int(session.get('cache_read') or 0):,} read")
            lines.append(f"  cost:     ${float(session.get('cost_usd') or 0):.4f}")
            complete = bool(session.get("usage_complete"))
            lines.append(f"  captured: {session.get('usage_at') or 'never'}"
                         f"   messages: {int(session.get('usage_messages') or 0):,}"
                         f"   complete: {'yes' if complete else 'NO - a partial snapshot'}")
            lines.extend(_usage_model_lines(str(session.get("usage_models") or "")))
            if not complete:
                lines.append("  note:     a partial snapshot still under-counts; Perun "
                             "re-reads it on its next pass")

    try:
        window = max(1, int(hours))
    except (TypeError, ValueError):
        window = 24
    pid = int(run.get("project_id") or 0) if run else 0
    total = registry.usage_totals(window)
    lines.append(f"  last {window}h, machine: {int(total.get('sessions') or 0)} session(s), "
                 f"{int(total.get('tokens_in') or 0):,} in / "
                 f"{int(total.get('tokens_out') or 0):,} out, "
                 f"${float(total.get('cost_usd') or 0):.2f}"
                 + (f" ({int(total.get('incomplete') or 0)} partial)"
                    if total.get("incomplete") else ""))
    if pid:
        mine = registry.usage_totals(window, project_id=pid)
        lines.append(f"  last {window}h, this project: {int(mine.get('sessions') or 0)} session(s), "
                     f"${float(mine.get('cost_usd') or 0):.2f}")
    return "\n".join(lines)


@mcp.tool
def perun_telegram_send(text: str, chat_id: str = "") -> str:
    """Send a Telegram message to a chat allowed by Perun's configuration.

    The target must be one of the configured chats (``config.json``
    ``telegram_allowed_chats`` / ``TELEGRAM_CHAT_ID``). An arbitrary ``chat_id``
    is rejected: otherwise an agent tricked by file content could use this as an
    exfiltration channel to any Telegram user.

    Args:
        text: Message body (Markdown allowed).
        chat_id: Optional override; must be on the allowed list.
    """
    import httpx
    settings = config.Settings.load()
    token, chats = settings.telegram()
    if not token:
        return "[perun] No Telegram token configured (settings or TELEGRAM_BOT_TOKEN)."
    if not chats:
        return ("[perun] No chat id configured — pair a chat with the bridge "
                "(dashboard → Telegram) before sending messages.")
    if chat_id and chat_id not in chats:
        return ("[perun] Refused: chat_id is not in the configured allow-list "
                f"({', '.join(chats)}). Add it in the dashboard under Telegram.")
    target = chat_id or chats[0]
    try:
        with httpx.Client(timeout=30.0) as client:
            res = client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": target, "text": text,
                      "disable_web_page_preview": True},
            ).json()
    except Exception as exc:
        return f"[perun] Telegram send failed: {exc}"
    return "[perun] Sent." if res.get("ok") else f"[perun] Telegram error: {res.get('description')}"


# --------------------------------------------------------------------------- #
# Operator inbox (needs a human)
# --------------------------------------------------------------------------- #
def _attention_session_id(ctx: "Context | None") -> str:
    """The OpenCode session id OpenCode attaches to an MCP tool call.

    OpenCode sends ``_meta["ai.opencode/sessionID"]`` on session-scoped calls;
    FastMCP lifts that block onto ``ctx.request_context.meta``.  It is an opaque
    correlation value, never an authorization signal (per the MCP docs).
    """
    if ctx is None:
        return ""
    try:
        meta = (ctx.request_context.meta or {})
    except Exception:
        return ""
    return str(meta.get("ai.opencode/sessionID") or "").strip()


def _attention_fmt_pending(item: dict) -> str:
    return (f"[perun] No answer yet (att_{item['id']}). The question is still open; "
            f"call perun_await_operator({item['id']}) to wait again, or continue "
            "without it.")


@mcp.tool
def perun_ask_operator(question: str, options: list[str] | None = None,
                       project: str | None = None, wait_seconds: int = 120,
                       ctx: Context = None) -> str:
    """Ask the operator (the human) and wait briefly for their answer.

    Use this instead of ending a turn with an open question: the question is
    pushed to the operator's Telegram (and the dashboard), and their reply is
    returned here as the tool result — so it lands in *this* session, even when
    several sessions are waiting at once.

    Returns the answer, or a handle (``att_<id>``) when nobody answered within
    ``wait_seconds``. Call ``perun_await_operator`` with that id to wait again
    without asking a second time.
    """
    from perun import attention

    text = (question or "").strip()
    if not text:
        return "[perun] A question is required."
    if len(text) > 2000:
        return "[perun] Question too long (max 2000 characters)."
    wait = max(30, min(int(wait_seconds or 120), 600))

    session_id = _attention_session_id(ctx)
    proj = _resolve_project(project)
    if proj is None and session_id:
        try:
            from perun import opencode_api

            info = opencode_api.default_api().session(session_id) or {}
            directory = str((info.get("location") or {}).get("directory") or "")
            proj = attention.project_for_location(directory) if directory else None
        except Exception:
            proj = None
    if proj is None:
        return ("[perun] Could not resolve a project for this question; pass "
                "`project=\"<slug>\"` explicitly.")

    opts = [{"id": str(i + 1), "label": str(o)} for i, o in enumerate(options or [])]
    # Options stay in ``options`` (a choice is a button on every surface); the
    # question text is what the operator reads, not a second copy of the list.
    item = attention.request(
        proj, "session", session_id or f"unknown:{os.getpid()}", "ask", text,
        options=opts,
        ref={"session_id": session_id, "session_title": ""},
        dedupe_key=registry.attention_dedupe_key(
            "session", session_id or f"unknown:{os.getpid()}", "ask", text),
    )
    if item is None:
        return "[perun] Could not record the question (attention store unavailable)."

    answer = attention.wait(item["id"], wait)
    if answer is None:
        return _attention_fmt_pending(item)
    return answer or "[perun] The operator answered without text."


@mcp.tool
def perun_await_operator(attention_id: int, wait_seconds: int = 120,
                         ctx: "Context | None" = None) -> str:
    """Wait again on a question already asked with ``perun_ask_operator``."""
    from perun import attention

    item = registry.get_attention(attention_id)
    if not item:
        return f"[perun] No attention item {attention_id}."
    if item["state"] != "open":
        return str(item.get("answer") or f"[perun] That item is {item['state']}.")

    wait = max(30, min(int(wait_seconds or 120), 600))
    answer = attention.wait(item["id"], wait)
    if answer is None:
        return _attention_fmt_pending(item)
    return answer or "[perun] The operator answered without text."


@mcp.tool
def perun_attention_list(state: str = "open", limit: int = 20) -> str:
    """List items waiting on the operator (or recent closed ones)."""
    wanted = (state or "open").strip().lower()
    if wanted == "open":
        items = registry.open_attention(limit=max(1, min(int(limit), 100)), state="open")
    else:
        items = []
        for s in ("answered", "approved", "rejected", "expired", "cancelled",
                  "undeliverable"):
            items.extend(registry.open_attention(
                limit=max(1, min(int(limit), 100)), state=s))
        items.sort(key=lambda item: item["id"], reverse=True)
        items = items[: max(1, min(int(limit), 100))]
    if not items:
        return "[perun] Nothing is waiting on the operator."
    lines = [
        f"att_{i['id']}  {i['target_kind']}  {i['state']}  "
        f"{(i.get('question') or '')[:70]}"
        for i in items
    ]
    return "[perun] Operator inbox:\n" + "\n".join(lines)


def _restore_plain_tool_names() -> None:
    """Keep the module-level tool names callable under FastMCP 2.x.

    ``@mcp.tool`` returns a ``FunctionTool`` wrapper instead of the function.
    The MCP server uses its own registry, so rebinding these globals to the
    underlying callables only restores the importable API that tests and
    internal callers have always used. The wrapper is detected by shape, not by
    class name, so a FastMCP rename cannot silently disable this.
    """
    for name, obj in list(globals().items()):
        fn = getattr(obj, "fn", None)
        if (callable(fn) and hasattr(obj, "run")
                and hasattr(obj, "parameters")):
            globals()[name] = fn


_restore_plain_tool_names()


def main() -> None:
    # Timestamp only: the startup record itself is written from the preparation
    # thread, so no file I/O sits in front of the handshake this client times out.
    ready_at = time.monotonic()
    # Started here, not at import: the module is also imported by tests and by
    # `perun/handbook.py` to render the tool reference, and those must not leave
    # a thread writing to the database.
    threading.Thread(target=_prepare_in_background, args=(ready_at,),
                     name="perun-mcp-prepare", daemon=True).start()
    mcp.run(show_banner=False)


def _perun_version() -> str:
    try:
        from perun import __version__
    except Exception:  # pragma: no cover - the package is importable above
        return ""
    return str(__version__)


if __name__ == "__main__":
    main()
