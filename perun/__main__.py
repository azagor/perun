"""Perun command-line interface.

Usage::

    python -m perun serve [--host H] [--port P] [--reload] [--bridge] [--open]
    python -m perun open [--port P] [--wait S]
    python -m perun stop [--timeout S] [--force]
    python -m perun restart [--host H] [--port P] [--bridge] [--open] [--foreground] [--timeout S] [--force]
    python -m perun bridge
    python -m perun discover [--roots a;b] [--index]
    python -m perun projects
    python -m perun add <name> <path> [--model M] [--agent A] [--agent-models JSON]
    python -m perun project-roots [--list] [--add NAME PATH] [--remove NAME]
    python -m perun context list|get|search|sync|map|index|verify|stats|dedupe [--project SLUG]
    python -m perun secret list|get|set|delete|password|status
    python -m perun status [--json]
    python -m perun encrypt-config [--password PWD]
    python -m perun remember <text> [--project SLUG] [--global] [--topic T]
    python -m perun recall <query> [--project SLUG] [--k N] [--all]
    python -m perun index <slug> [--all]
    python -m perun run <slug> [prompt] [--model M] [--agent A] [--title T] [--wait]
    python -m perun import-legacy-memory [--path P]
    python -m perun backfill-docs [slug] [--all]
    python -m perun validate-docs [slug] [--all]
    python -m perun refresh-deps [slug] [--all]
    python -m perun dependencies <slug> [--impact] [--json]
    python -m perun deploy-plan <slug> [--changed FILE ...] [--include-auto] [--json]
    python -m perun install [--uninstall] [--machine]
    python -m perun mcp
    python -m perun mcp-health [--all | --directory DIR] [--server NAME]
                               [--fix] [--selftest] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

try:
    from . import (checks, config, context, daemon, db, discovery, handbook,
                   memory, project_roots, registry, secret_store)
    from . import secrets as crypto
    from . import updater
except ModuleNotFoundError as _exc:  # a runtime dependency is not installed
    _missing = _exc.name or "unknown"
    _req = Path(__file__).resolve().parent.parent / "requirements.txt"
    print(f"[perun] missing Python package: {_missing}", file=sys.stderr)
    if _missing == "perun" or _missing.startswith("perun."):
        print("[perun] the Perun installation looks incomplete; reinstall or repair it",
              file=sys.stderr)
    elif _req.exists():
        print(f'[perun] install it with: "{sys.executable}" -m pip install -r "{_req}"',
              file=sys.stderr)
    else:
        print(f'[perun] install it with: "{sys.executable}" -m pip install {_missing}',
              file=sys.stderr)
    raise SystemExit(1) from _exc


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _ensure() -> None:
    db.init_db()
    config.ensure_dirs()


def _force_utf8_stdio() -> None:
    """Make stdout/stderr tolerate non-ASCII text on legacy Windows consoles.

    The default console encoding on Windows is often ``cp1252``; printing a
    retrieved memory excerpt that contains a character such as ``→`` would then
    raise ``UnicodeEncodeError``. Reconfiguring to UTF-8 (replacing what the
    console cannot render) keeps the CLI's output robust. Best-effort: some
    streams (pytest capture, redirected handles) do not support reconfiguring.
    """

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _roots(arg: str | None) -> list[str]:
    if not arg:
        return config.Settings.load().roots
    sep = ";" if ";" in arg else os.pathsep
    return [p.strip() for p in arg.split(sep) if p.strip()]


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_serve(args: argparse.Namespace) -> int:
    _ensure()
    if not daemon.HAS_PSUTIL:
        # Degrade, don't crash: process-tree tracking and the port check lose
        # precision without psutil, and every run/TUI window is still stoppable.
        print("[perun] warning: psutil is not installed; process tracking and"
              " port checks are limited.")
        print(f"[perun]          install it with: {sys.executable} -m pip install -r"
              " requirements.txt")
    settings = config.Settings.load()
    existing = daemon.is_another_perun_running(settings)
    if existing:
        print(f"[perun] already running on PID {existing} (http://{settings.host}:{settings.port})")
        print("[perun] use 'perun restart' to replace it or 'perun stop' to stop it")
        return 1
    daemon.write_pid()
    # Record the effective launch flags so a later `perun restart` can replay
    # them (e.g. --bridge) instead of silently dropping configuration.
    run_argv = ["serve"]
    if args.host:
        run_argv += ["--host", str(args.host)]
    if args.port:
        run_argv += ["--port", str(args.port)]
    if args.reload:
        run_argv += ["--reload"]
    if args.bridge:
        run_argv += ["--bridge"]
    open_browser = bool(getattr(args, "open", False))
    if open_browser:
        run_argv += ["--open"]
    try:
        daemon.record_run(run_argv)
    except OSError as exc:
        # Degrade, don't block: without a record a later `perun restart` falls
        # back to flag-only behavior (the pre-v0.7.10 status quo).
        print(f"[perun] warning: could not record launch flags for restart: {exc}")
    try:
        if args.bridge:
            _start_bridge_thread()
        if open_browser:
            # Off-thread: a slow import/migration must never delay binding, and
            # the browser must open only once the dashboard actually answers.
            _open_dashboard_when_ready(
                args.port or settings.port,
                host=args.host or settings.host,
            )
        from .server import serve

        serve(host=args.host, port=args.port, reload=args.reload)
    except Exception as exc:
        # If the server fails to bind (or crashes on startup), clear the PID
        # file so it doesn't falsely claim we are running.
        daemon.clear_pid()
        raise
    finally:
        daemon.clear_pid()
    return 0


def _open_dashboard_when_ready(
    port: int,
    *,
    host: str | None = None,
    timeout: float = 120.0,
    no_browser: bool | None = None,
) -> threading.Thread:
    """Open the dashboard in the browser once it actually answers.

    Runs off the server thread so a slow start never delays binding. A blind
    ``Start-Sleep`` used to race the server, so the operator landed on a
    connection-refused page and had to refresh by hand; this waits for a
    served ``/api/health`` request or gives up without opening a dead tab.
    """

    def _run() -> None:
        url = daemon.dashboard_url(host, port)
        if not daemon.probe_supported():
            print(
                f"[perun] httpx is not installed, so readiness cannot be "
                f"checked - open {url} yourself",
                flush=True,
            )
            return
        if not daemon.wait_until_ready(port, host=host, timeout=timeout):
            print(
                f"[perun] dashboard did not answer on {url} within "
                f"{timeout:g}s - not opening a browser",
                flush=True,
            )
            return
        suppress = (
            bool(os.environ.get("PERUN_NO_BROWSER"))
            if no_browser is None else bool(no_browser)
        )
        if suppress:
            print(f"[perun] dashboard ready at {url}", flush=True)
            return
        import webbrowser

        try:
            opened = webbrowser.open(url)
        except Exception:  # pragma: no cover - headless/broken desktop
            opened = False
        if not opened:
            print(f"[perun] dashboard ready - open {url}", flush=True)

    thread = threading.Thread(
        target=_run, name="perun-open-dashboard", daemon=True)
    thread.start()
    return thread


def cmd_open(args: argparse.Namespace) -> int:
    """Wait for the dashboard to answer, then open it in the browser.

    Exit codes: ``0`` the dashboard answered (opened, or the URL printed when
    no browser is available/wanted); ``1`` it never answered, so nothing was
    opened; ``2`` readiness could not be checked at all (``httpx`` missing), so
    the caller must not read the answer as "nothing is there". Callers
    (``Perun.cmd``) rely on that split to decide whether to start a server of
    their own.
    """
    _ensure()
    settings = config.Settings.load()
    port = int(args.port or settings.port)
    wait = 90.0 if args.wait is None else float(args.wait)
    url = daemon.dashboard_url(settings.host, port)
    if not daemon.probe_supported():
        print(
            f"[perun] httpx is not installed, so readiness cannot be checked "
            f"- open {url} yourself",
            flush=True,
        )
        return 2
    if not daemon.wait_until_ready(port, host=settings.host, timeout=wait):
        print(
            f"[perun] the dashboard on {url} did not answer within "
            f"{wait:g}s - not opening a browser",
            flush=True,
        )
        return 1
    suppress = (
        bool(os.environ.get("PERUN_NO_BROWSER"))
        if args.no_browser is None else bool(args.no_browser)
    )
    if suppress:
        print(url, flush=True)
        return 0
    import webbrowser

    try:
        opened = webbrowser.open(url)
    except Exception:  # pragma: no cover - headless/broken desktop
        opened = False
    if not opened:
        print(f"[perun] dashboard ready - open {url}", flush=True)
    return 0


def _active_run_count(settings: "config.Settings") -> int | None:
    """How many agent runs the live server reports, or ``None`` if unknown.

    Read-only loopback call; a missing/unreachable server must never block a
    stop or restart.
    """
    try:
        url = f"http://{settings.host}:{settings.port}/api/runs/active"
        with urllib.request.urlopen(url, timeout=2.0) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        # Standalone TUI runs outlive Perun, so they do not block a restart.
        value = payload.get("blocking", payload.get("count", 0))
        return int(value or 0)
    except Exception:
        return None


def _refuse_under_active_runs(settings: "config.Settings", force: bool) -> bool:
    """Return True when the caller should abort (runs active and no --force)."""
    active = _active_run_count(settings)
    if active and not force:
        print(
            f"[perun] {active} agent run(s) are still active; stopping now would "
            "interrupt them (the chat is notified on the next start)."
        )
        print("[perun] wait for them to finish, or re-run with --force.")
        return True
    return False


def cmd_stop(args: argparse.Namespace) -> int:
    """Stop the running Perun server."""
    settings = config.Settings.load()
    existing = daemon.is_another_perun_running(settings)
    if existing is None:
        print("[perun] not running")
        return 0
    if _refuse_under_active_runs(settings, force=bool(getattr(args, "force", False))):
        return 1
    print(f"[perun] stopping PID {existing}...")
    if daemon.stop(existing, timeout=args.timeout):
        daemon.clear_pid()
        print("[perun] stopped")
        return 0
    if args.force:
        if daemon.kill(existing):
            daemon.clear_pid()
            print("[perun] killed")
            return 0
    print("[perun] failed to stop gracefully; use --force")
    return 1


def _recorded_flag_value(recorded: list[str], flag: str) -> str | None:
    """Return the value following *flag* in a recorded argv, or None.

    A token that itself looks like a flag is never treated as a value: a
    hand-edited record such as ``["serve", "--host", "--port", "8760"]`` must
    not yield ``--host --port``, which the replacement would fail to parse.
    """
    try:
        i = recorded.index(flag)
    except ValueError:
        return None
    if i + 1 >= len(recorded):
        return None
    value = recorded[i + 1]
    return None if value.startswith("--") else value


def _recorded_port(recorded: list[str]) -> int | None:
    """Return the recorded ``--port`` value as an int, or None."""
    raw = _recorded_flag_value(recorded, "--port")
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def cmd_restart(args: argparse.Namespace) -> int:
    """Gracefully stop the running server, then start a new one.

    The replacement replays the previous server's recorded launch flags
    (``--host``/``--port``/``--reload``/``--bridge``; explicit flags here win),
    and runs detached by default so a restart issued from a shell, script, or
    CI step survives that shell's exit; pass ``--foreground`` to watch the new
    server's logs instead.
    """
    settings = config.Settings.load()
    existing = daemon.is_another_perun_running(settings)
    if existing and _refuse_under_active_runs(
        settings, force=bool(getattr(args, "force", False))
    ):
        return 1
    if existing:
        print(f"[perun] stopping existing server (PID {existing})...")
        if not daemon.stop(existing, timeout=args.timeout):
            if args.force:
                if not daemon.kill(existing):
                    print(f"[perun] could not kill PID {existing}; check permissions")
                    return 1
            else:
                print("[perun] failed to stop gracefully; use --force")
                return 1
        daemon.clear_pid()
        print("[perun] stopped")

    # Replay the previous server's recorded launch flags so a plain restart
    # does not silently drop configuration (bridges, reload mode, host/port).
    recorded = daemon.read_recorded_argv() or []
    if not args.host:
        args.host = _recorded_flag_value(recorded, "--host")
    if not args.port:
        args.port = _recorded_port(recorded)
    args.bridge = bool(args.bridge or "--bridge" in recorded)
    args.reload = bool(args.reload or "--reload" in recorded)
    args.open = bool(getattr(args, "open", False) or "--open" in recorded)

    if args.foreground:
        print("[perun] starting server (foreground; Ctrl+C to stop)...")
        return cmd_serve(args)

    # Detached by default. An attached server is killed when the shell that
    # launched it exits (including non-interactive shells such as CI steps or
    # agent harnesses timing out), which silently took the bridges down.
    # ``--detach`` is kept as a no-op for backward compatibility.
    argv = [sys.executable, "-m", "perun", "serve"]
    if args.host:
        argv.extend(["--host", args.host])
    if args.port:
        argv.extend(["--port", str(args.port)])
    if args.bridge:
        argv.append("--bridge")
    if args.reload:
        argv.append("--reload")
    if args.open:
        argv.append("--open")
    new_pid = daemon.start_detached(argv)
    daemon.write_pid_for(new_pid)
    print(f"[perun] started detached server (PID {new_pid})")
    return 0


# Process-lifetime references for the in-process Telegram bridge. The lock must
# stay alive so its named-mutex handle is never released early (see
# ``_start_bridge_thread``), and the thread reference lets a second call detect
# that the bridge is already up in this process.
_BRIDGE_LOCK = None
_BRIDGE_THREAD = None
_IN_PROCESS_BRIDGE = None


def _start_bridge_thread() -> None:
    """Start the Telegram bridge in-process, at most once per *machine*.

    The bridge is a **singleton**: ``getUpdates`` allows only one consumer per
    bot token, so two pollers fight with HTTP 409s. We guard against duplicates
    in three layers:

    1. Process-level: do not start a second thread in the same dashboard process.
    2. Machine-level: :class:`perun.telegram.PidLock` (named mutex on Windows)
       prevents another ``perun bridge``/``PerunBridge`` task from racing us.
    3. Network-level: Telegram returns HTTP 409 if another poller is active; the
       bridge loop backs off rather than fighting.

    If no Telegram token is configured, the bridge is silently skipped. If the
    lock is already held, we log that the bridge is already running elsewhere
    and do not start a second poller.
    """
    global _BRIDGE_LOCK, _BRIDGE_THREAD, _IN_PROCESS_BRIDGE

    from .orchestrator import Orchestrator
    from .telegram import PerunTelegramBridge, _setup_logging, PidLock

    if _BRIDGE_THREAD is not None and _BRIDGE_THREAD.is_alive():
        print("[perun] telegram bridge already running in this process")
        return

    settings = config.Settings.load()
    token, allowed = settings.telegram()
    if not token:
        print("[perun] no telegram token configured; bridge not started")
        return

    _setup_logging(config.LOGS_DIR / "telegram.log")
    lock = PidLock(config.HOME / "telegram.pid")
    if not lock.acquire():
        print("[perun] telegram bridge already running; not starting a second one")
        return
    # Keep the lock referenced for the whole process lifetime. PidLock owns a
    # Windows named-mutex handle; if the object were garbage-collected the
    # handle could close and a later `perun bridge` could acquire the same name,
    # producing a second poller.
    _BRIDGE_LOCK = lock
    bridge = PerunTelegramBridge(Orchestrator(settings), token=token, allowed=allowed)
    _IN_PROCESS_BRIDGE = bridge
    _BRIDGE_THREAD = threading.Thread(target=bridge.run, daemon=True, name="perun-telegram")
    _BRIDGE_THREAD.start()
    print("[perun] telegram bridge started in-process")


def reload_in_process_bridge() -> dict[str, Any]:
    """Reload the in-process bridge with the current settings token.

    Returns ``{reloaded: true}`` when the bridge was updated, otherwise
    ``{reloaded: false, reason: ...}``. This lets the dashboard apply a new
    token/password without closing the window.
    """
    global _BRIDGE_THREAD, _IN_PROCESS_BRIDGE
    settings = config.Settings.load()
    token, allowed = settings.telegram()
    if not token:
        return {"reloaded": False, "reason": "no telegram token configured"}

    if _IN_PROCESS_BRIDGE is None or (_BRIDGE_THREAD is None) or not _BRIDGE_THREAD.is_alive():
        return {"reloaded": False, "reason": "no in-process bridge"}

    _IN_PROCESS_BRIDGE.update_token(token)
    _IN_PROCESS_BRIDGE.allowed = allowed
    return {"reloaded": True}


def start_or_reload_in_process_bridge() -> dict[str, Any]:
    """Start the in-process bridge if it is not running, otherwise reload it.

    Used after a password unlock so the bridge picks up the newly available
    decrypted token. Returns ``{started: true}`` or ``{reloaded: true}``.
    """
    global _IN_PROCESS_BRIDGE
    if _IN_PROCESS_BRIDGE is None:
        _start_bridge_thread()
        return {"started": _IN_PROCESS_BRIDGE is not None}
    return reload_in_process_bridge()


def cmd_bridge(args: argparse.Namespace) -> int:
    _ensure()
    from .orchestrator import Orchestrator
    from .telegram import run_bridge

    return run_bridge(Orchestrator())


def cmd_discover(args: argparse.Namespace) -> int:
    _ensure()
    roots = _roots(args.roots)
    result = discovery.discover_and_sync(roots, max_depth=args.depth)
    if args.index:
        for slug in result.get("created", []) + result.get("updated", []):
            proj = registry.get_project(slug)
            if proj:
                memory.index_project_docs(proj["id"])
                _index_codemap_outline(
                    proj["id"], Path(proj["path"]), proj["slug"],
                    proj.get("name") or proj["slug"])
    _print({k: v for k, v in result.items() if k != "found"})
    return 0


def cmd_projects(args: argparse.Namespace) -> int:
    _ensure()
    for p in registry.list_projects():
        fav = "*" if p.get("favorite") else " "
        print(f"{fav} {p['slug']:<24} {p['kind']:<9} {p['path']}")
    return 0


def _check_project_line(project: dict[str, Any], check: dict[str, Any]) -> str:
    bits = [f"{check['timeout_seconds']:>4}s", check["command"]]
    if check.get("pin_path"):
        bits.append(f"pin {check['pin_path']}@{check['pin_sha256'][:12]}")
    if check.get("env"):
        bits.append("env " + ",".join(sorted(check["env"])))
    if check.get("last_status"):
        bits.append(f"last {check['last_status']} ({check.get('last_exit_code')})")
    return f"{project['slug']:<20} {check['name']:<20} " + "  ".join(bits)


def cmd_checks(args: argparse.Namespace) -> int:
    _ensure()
    action = args.checks_action or "list"
    slug = (getattr(args, "project", "") or "").strip()
    if not slug and action == "list":
        rows = [(p, c) for p in registry.list_projects()
                for c in checks.list_checks(p["id"])]
        if not rows:
            print("no checks declared; add one with: "
                  "perun checks add <project> <name> \"<command>\"")
            return 0
        for project, check in rows:
            print(_check_project_line(project, check))
        return 0
    project = registry.get_project(slug) if slug else None
    if not project:
        print(f"error: no such project: {slug or '(none)'}")
        return 1

    if action == "list":
        rows = checks.list_checks(project["id"])
        if not rows:
            print(f"no checks declared for {project['slug']}")
            return 0
        for check in rows:
            print(_check_project_line(project, check))
        return 0

    if action == "add":
        env: dict[str, str] = {}
        for item in getattr(args, "env", None) or []:
            if "=" not in item:
                print(f"error: --env must be KEY=VALUE, not {item!r}")
                return 1
            key, value = item.split("=", 1)
            env[key.strip()] = value
        try:
            check = checks.declare(
                project, args.name, args.command, cwd=args.cwd,
                timeout_seconds=args.timeout, pin=args.pin, env=env,
                created_by=os.environ.get("USERNAME") or "operator",
            )
        except checks.CheckError as exc:
            print(f"error: {exc}")
            return 1
        print(f"declared '{check['name']}' for {project['slug']} "
              f"({check['timeout_seconds']}s)")
        return 0

    if action == "remove":
        if checks.remove(project["id"], args.name):
            print(f"removed '{args.name}' from {project['slug']}")
            return 0
        print(f"error: no check named '{args.name}' in {project['slug']}")
        return 1

    if action == "run":
        try:
            result = checks.run_declared(project, args.name, requester="cli",
                                         trigger="cli")
        except (checks.CheckError, checks.CheckBusy) as exc:
            print(f"error: {exc}")
            return 1
        print(checks.format_result(result, max_output=checks.MAX_OUTPUT))
        return 0 if result.get("status") == "ok" else 1

    if action == "history":
        rows = checks.history(project["id"], args.name or "", limit=args.limit)
        if not rows:
            print("no check runs recorded")
            return 0
        for row in rows:
            print(f"#{row['id']:<6} {row['created_at'][:19]}  "
                  f"{row['check_name']:<20} {row['source']:<9} "
                  f"{row['status']:<9} exit={row['exit_code']}  "
                  f"{int(row['duration_ms']) / 1000:.1f}s")
        return 0

    print(f"error: unknown checks action: {action}")
    return 1


def cmd_agent_catalog(args: argparse.Namespace) -> int:
    """Custody for third-party agent rosters Perun does not install."""
    from . import agent_assignments, agent_catalog

    action = getattr(args, "catalog_action", "") or "status"
    slug = (getattr(args, "project", "") or "").strip()
    project = registry.get_project(slug) if slug else None
    if slug and not project:
        print(f"error: no such project: {slug}")
        return 1
    path = str(project["path"]) if project else ""

    try:
        if action == "status":
            data = agent_catalog.status(path, measure=not getattr(args, "no_measure", False))
            if getattr(args, "json", False):
                _print(data)
                return 0
            index = data["index"]
            if index["available"]:
                print(f"roster: {index['agents']} agents in {len(index['divisions'])} divisions "
                      f"({index['commit'][:12]})")
            else:
                print(f"roster: unavailable ({index['error']})")
            slots = data["slots"]
            registered = slots.get("registered")
            budget = (f"{registered}/{slots['limit']} registered"
                      if registered is not None else f"{slots['installed']} installed")
            if registered is not None and registered >= slots["limit"]:
                budget += " (at the ceiling; narrow a division before adding more)"
            print(f"budget: {budget} · {slots['installed_global']} global, "
                  f"{slots['installed_project']} project")
            if slots.get("unregistered"):
                print("  installed but not registered: " + ", ".join(slots["unregistered"]))
            counts = data["counts"]
            print(f"custody: {counts['adopted']} adopted, {counts['modified']} modified, "
                  f"{counts['candidate']} to adopt, {counts['unlisted']} unlisted")
            marks = {"adopted": "ok", "modified": "edit", "candidate": "new", "unlisted": "gone"}
            for entry in data["agents"]:
                print(f"  {marks.get(entry['state'], '?'):<5} {entry['division']:<18} "
                      f"{entry['slug']:<34} {entry['state']}")
            print("install: " + data["upstream"]["hint"])
            return 0

        if action == "adopt":
            result = agent_catalog.adopt(args.paths or None, path)
            for adopted in result["adopted"]:
                print(f"adopted {adopted}")
            for skip in result["skipped"]:
                print(f"skipped {skip['path']}: {skip['reason']}")
            print(f"{len(result['adopted'])} adopted, {len(result['skipped'])} skipped")
            return 0

        if action == "limit":
            result = agent_catalog.set_limit(args.value)
            print(f"agent ceiling set to {result['limit']}")
            return 0

        if action == "available":
            data = agent_catalog.available(getattr(args, "division", "") or "", path or None)
            if getattr(args, "json", False):
                _print(data)
                return 0
            for division, meta in sorted(data["divisions"].items()):
                print(f"  {division:<20} {meta.get('count', 0):>3}  {meta.get('label', '')}")
            for agent in data["agents"]:
                mark = "*" if agent["installed"] else " "
                print(f"{mark} {agent['division']:<18} {agent['slug']}")
            return 0

        if action == "install":
            scope = "project" if slug else "global"
            result = agent_catalog.install(
                args.divisions, args.agents, scope=scope,
                project_path=path or None,
                limit=getattr(args, "limit", 0) or None)
            for target in result["installed"]:
                print(f"installed {target}")
            for skip in result["skipped"]:
                print(f"skipped {skip['path']}: {skip['reason']}")
            print(f"{result['count']} installed ({result['commit'][:12]}), "
                  f"{result['skipped_count']} skipped")
            return 0

        if action == "assign":
            result = agent_assignments.assign(args.slugs, args.to,
                                              limit=getattr(args, "limit", 0) or None)
            for target in result["assigned"]:
                print(f"assigned {target}")
            for skip in result["skipped"]:
                print(f"skipped {skip['path']}: {skip['reason']}")
            print(f"{result['count']} assigned to {result['target']}")
            return 0

        if action == "unassign":
            result = agent_assignments.unassign(args.slugs, args.to)
            for gone in result["removed"]:
                print(f"unassigned {gone}")
            for keep in result["skipped"]:
                print(f"kept {keep['path']}: {keep['reason']}")
            print(f"{result['count']} removed from {result['target']}")
            return 0

        if action == "preflight":
            result = agent_catalog.preflight(path)
            print(result["message"])
            for target in result["will_overwrite"]:
                print(f"  overwrite {target}")
            if result["backup_first"]:
                print("run `perun agent-catalog backup` first — the installer keeps no copy")
            return 0

        if action == "backup":
            result = agent_catalog.backup_modified(path)
            for copy in result["copies"]:
                print(f"backed up {copy['path']} -> {copy['backup'] or '(failed)'}")
            print(f"{result['count']} file(s) backed up")
            return 0

        if action == "accept":
            result = agent_catalog.accept(args.path)
            print(f"accepted {result['path']} ({result['sha256'][:12]})")
            return 0

        if action == "forget":
            result = agent_catalog.forget(args.path)
            print(f"forgot {result['forgotten']} (the file is untouched)")
            return 0

        if action == "installed":
            data = agent_catalog.installed(path or None)
            if getattr(args, "json", False):
                _print(data)
                return 0
            for row in data["agents"]:
                print(f"{row['state']:<8} {row['division']:<18} {row['slug']}")
            print(f"{data['count']} installed")
            return 0

        if action == "remove":
            if getattr(args, "path", "") and not getattr(args, "division", ""):
                raw = args.path
                if os.sep not in raw and (not os.altsep or os.altsep not in raw):
                    result = agent_assignments.remove_slug(
                        raw[:-3] if raw.endswith(".md") else raw,
                        backup_first=not getattr(args, "no_backup", False))
                    print(f"removed {result['slug']} ({result['count']} file(s), "
                          f"{result['skipped_count']} kept)")
                    return 0
            if getattr(args, "division", ""):
                plan = agent_catalog.remove_many(
                    division=args.division, project_path=path or None,
                    backup_first=not getattr(args, "no_backup", False),
                    dry_run=True)
                if getattr(args, "dry_run", False):
                    for target in plan["would_remove"]:
                        print(f"would remove {target}")
                    print(f"{len(plan['would_remove'])} agent(s) would be removed")
                    return 0
                if not getattr(args, "yes", False):
                    print(f"refusing to remove {len(plan['would_remove'])} agent(s) "
                          f"without --yes (or preview them with --dry-run)")
                    return 1
                result = agent_catalog.remove_many(
                    division=args.division, project_path=path or None,
                    backup_first=not getattr(args, "no_backup", False))
                for gone in result["removed"]:
                    print(f"removed {gone}")
                for keep in result["skipped"]:
                    print(f"kept {keep['path']}: {keep['reason']}")
                print(f"{result['count']} removed, {result['skipped_count']} kept")
                return 0
            if not getattr(args, "path", ""):
                print("error: give a path, or --division <name>")
                return 1
            result = agent_catalog.remove(args.path,
                                          backup_first=not getattr(args, "no_backup", False))
            print(f"removed {result['removed']}"
                  + (f" (backup: {result['backup']})" if result["backup"] else ""))
            return 0

        if action == "promote":
            result = agent_catalog.promote(args.path, getattr(args, "mode", "all"))
            print(f"{result['path']} now uses mode: {result['mode']}")
            return 0

        if action == "team":
            result = agent_catalog.team_file(args.divisions, getattr(args, "limit", 0) or None)
            if getattr(args, "out", ""):
                Path(args.out).write_text(result["text"], encoding="utf-8", newline="\n")
                print(f"{result['count']} agents -> {args.out}")
            else:
                print(result["text"], end="")
            return 0
    except agent_catalog.CatalogError as exc:
        print(f"error: {exc}")
        return 1
    except OSError as exc:
        print(f"error: {exc}")
        return 1

    print(f"error: unknown action: {action}")
    return 1


def cmd_add(args: argparse.Namespace) -> int:
    _ensure()
    path = os.path.abspath(args.path)
    agent_models: dict[str, str] | None = None
    if args.agent_models:
        import json
        try:
            parsed = json.loads(args.agent_models)
            if not isinstance(parsed, dict):
                raise ValueError("agent_models must be a JSON object")
            agent_models = parsed
        except Exception as exc:
            print(f"error: --agent-models is not a valid JSON object: {exc}")
            return 1
    existing = registry.get_project_by_path(path)
    if existing:
        project = registry.update_project(
            existing["slug"], name=args.name,
            model=args.model or "", agent=args.agent or "",
            agent_models=agent_models,
        )
        _print({"ok": True, "created": False, "project": project})
        return 0
    project = registry.add_project(args.name, path, model=args.model or "",
                                   agent=args.agent or "",
                                   agent_models=agent_models)
    if model_or_agent_or_agent_models(args.model, args.agent, agent_models):
        try:
            projects.sync_opencode_config(project)
        except Exception:
            pass
    registry.log_activity(project["id"], "discover", "Project registered via CLI")
    _print({"ok": True, "created": True, "project": project})
    return 0


def model_or_agent_or_agent_models(model: str, agent: str,
                                   agent_models: dict[str, str] | None) -> bool:
    """Whether any model/agent override is set."""
    return bool(model or agent or agent_models)


def cmd_status(args: argparse.Namespace) -> int:
    _ensure()
    projects = registry.list_projects()
    stats = memory.stats()
    try:
        from .telegram import PidLock
        bridge_running = PidLock.is_held(config.HOME / "telegram.pid")
    except Exception:
        bridge_running = None
    try:
        from . import installer
        bridge_task = installer.bridge_task_status()
    except Exception:
        bridge_task = None
    payload = {
        "home": str(config.HOME),
        "db": str(config.DB_PATH),
        "db_exists": config.DB_PATH.exists(),
        "projects": len(projects),
        "memory": stats,
        "bridge_running": bridge_running,
        "bridge_task": bridge_task,
    }
    if getattr(args, "json", False):
        _print(payload)
    else:
        # Human-readable summary for the console.
        print(f"home:       {payload['home']}")
        print(f"db:         {payload['db']} (exists={payload['db_exists']})")
        print(f"projects:   {payload['projects']}")
        print(f"memory:     {payload['memory']}")
        print(f"bridge:     {payload['bridge_running']}")
        if payload.get("bridge_task"):
            task = payload["bridge_task"]
            print(f"bridge task: exists={task.get('exists')} raw_ok={task.get('raw_ok')}"
                  f" cmd=\"{task.get('command')}\" args=\"{task.get('arguments')}\"")
    return 0


def cmd_encrypt_config(args: argparse.Namespace) -> int:
    """Encrypt sensitive values in config.json using PERUN_PASSWORD or a prompt."""
    _ensure()
    from . import secrets as _secrets
    password = args.password or _secrets._password() or _secrets.prompt_password()
    settings = config.Settings.load()
    changed = []
    token = settings.telegram_token
    if token and not _secrets.is_encrypted(token):
        settings.telegram_token = _secrets.encrypt_value(token, password)
        changed.append("telegram_token")
    if changed:
        settings.save()
        print(f"[perun] encrypted {', '.join(changed)}")
    else:
        print("[perun] nothing to encrypt")
    return 0


def cmd_global_instructions(args: argparse.Namespace) -> int:
    _ensure()
    from . import orchestrator

    if args.clear:
        # Delete every instruction file *before* re-seeding, so the default
        # guidance block always survives a clear.
        for f in orchestrator._instruction_files():
            f.unlink()
        orchestrator._seed_default_instructions()
        print("[perun] all custom global instruction files cleared; the default block was re-seeded")
        return 0
    orchestrator._seed_default_instructions()
    if args.text:
        default_path = config.INSTRUCTIONS_DIR / "custom.md"
        text = (
            "---\nname: Custom guidance\nscope: all_projects\nenabled: true\n---\n\n"
            + args.text + "\n"
        )
        default_path.write_text(text, encoding="utf-8")
        print(f"[perun] global instructions written to {default_path}")
        return 0
    files = orchestrator._instruction_files()
    if not files:
        print("[perun] no custom global instruction files; the default block is active")
        return 0
    for f in files:
        name, scope, enabled, body = orchestrator._load_instruction_file(f)
        status = "enabled" if enabled else "disabled"
        print(f"\n--- {name} ({f.name}) [{scope}] {status} ---\n{body}\n")
    return 0


def cmd_remember(args: argparse.Namespace) -> int:
    _ensure()
    project = registry.get_project(args.project) if args.project else None
    scope = "global" if args.global_scope else ("project" if project else "global")
    pid = 0 if scope == "global" else (project["id"] if project else 0)
    res = memory.remember(args.text, project_id=pid, scope=scope,
                          topic=args.topic, source="cli",
                          kind=getattr(args, "kind", "note"),
                          valid_to=getattr(args, "valid_to", ""))
    _print(res)
    return 0 if res.get("ok") else 1


def cmd_forget(args: argparse.Namespace) -> int:
    _ensure()
    res = memory.forget(args.fact_id)
    _print(res)
    return 0 if res.get("ok") else 1


def cmd_supersede(args: argparse.Namespace) -> int:
    _ensure()
    res = memory.supersede(args.fact_id, args.text,
                           topic=args.topic,
                           kind=getattr(args, "kind", ""),
                           valid_to=getattr(args, "valid_to", ""))
    _print(res)
    return 0 if res.get("ok") else 1


def cmd_memory_stats(args: argparse.Namespace) -> int:
    _ensure()
    project = registry.get_project(args.project) if args.project else None
    pid = project["id"] if project else None
    stats = memory.stats(pid)
    if getattr(args, "json", False):
        _print(stats)
        return 0
    print(f"facts total:      {stats.get('facts_total', 0)}")
    print(f"facts global:     {stats.get('facts_global', 0)}")
    if pid is not None:
        print(f"facts project:    {stats.get('facts_project', 0)}")
    print(f"facts embedded:   {stats.get('facts_embedded', 0)}")
    print(f"facts pending:    {stats.get('facts_pending_embed', 0)}")
    print(f"facts expired:    {stats.get('facts_expired', 0)}")
    print(f"chunks total:     {stats.get('chunks_total', 0)}")
    print(f"chunks pending:   {stats.get('chunks_pending_embed', 0)}")
    print(f"ollama ok:        {stats.get('ollama_ok', False)}")
    by_kind = stats.get("facts_by_kind", {})
    if by_kind:
        print("facts by kind:")
        for k, n in sorted(by_kind.items()):
            print(f"  {k:12s} {n}")
    top = stats.get("facts_top_hits", [])
    if top:
        print("top hits:")
        for f in top[:5]:
            print(f"  [{f.get('hit_count', 0)}] {f.get('content', '')[:80]}")
    last = stats.get("last_reembed")
    if last:
        print(f"last re-embed:    {last.get('ts', '')} facts={last.get('facts', 0)} chunks={last.get('chunks', 0)}")
    return 0


def cmd_memory_list(args: argparse.Namespace) -> int:
    _ensure()
    project = registry.get_project(args.project) if args.project else None
    pid = project["id"] if project else None
    facts = memory.recent_facts(pid, limit=args.limit)
    kind_filter = (args.kind or "").strip().lower()
    rows = []
    for f in facts:
        k = f.get("kind") or "note"
        if kind_filter and k != kind_filter:
            continue
        rows.append(f)
    if getattr(args, "json", False):
        _print(rows)
        return 0
    if not rows:
        print("no facts")
        return 0
    for f in rows:
        print(f"[{f['id']:5d}] {f.get('kind','note'):8s} {f.get('scope','global'):7s} hits={f.get('hit_count',0):3d} "
              f"{f.get('topic','general'):12s} {f['content'][:100]}")
    return 0


def cmd_memory_repair(args: argparse.Namespace) -> int:
    _ensure()
    res = memory.reembed_missing(limit=args.limit)
    _print(res)
    return 0 if res.get("ok") else 1


def cmd_recall(args: argparse.Namespace) -> int:
    _ensure()
    project = registry.get_project(args.project) if args.project else None
    results = memory.unified_search(
        args.query, project["id"] if project else 0, k=args.k,
        all_projects=args.all,
    )
    if not results:
        print("(no results)")
        return 0
    for i, r in enumerate(results, 1):
        tag = "DOC" if r.get("source_type") == "doc" else "FACT"
        where = r.get("source_file") or r.get("topic") or ""
        preview = " ".join((r.get("content") or "").split())[:220]
        print(f"[{i}] {tag} score={r.get('score')} {where}")
        print(f"    {preview}")
    return 0


def cmd_index(args: argparse.Namespace) -> int:
    _ensure()
    if args.all:
        total = 0
        for p in registry.list_projects():
            res = memory.index_project_docs(p["id"])
            total += res.get("chunks", 0)
            print(f"  {p['slug']}: {res.get('chunks', 0)} chunk(s)")
        print(f"indexed {total} chunk(s) across {len(registry.list_projects())} project(s)")
        return 0
    project = registry.get_project(args.slug)
    if not project:
        print(f"no such project: {args.slug}")
        return 1
    res = memory.index_project_docs(project["id"])
    outline_key = _index_codemap_outline(
        project["id"], Path(project["path"]), project["slug"],
        project.get("name") or project["slug"])
    if outline_key:
        res["codemap_outline_key"] = outline_key
    _print(res)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Start an OpenCode session for a project.

    If no prompt is supplied, Perun sends a default starter prompt so the session
    is opened in the project's scope immediately.
    """
    _ensure()
    from .orchestrator import Orchestrator

    project = registry.get_project(args.slug)
    if not project:
        print(f"no such project: {args.slug}")
        return 1
    orch = Orchestrator()
    prompt = (args.prompt or "").strip()
    kwargs = {"model": args.model or "", "agent": args.agent or "",
              "title": args.title or ""}
    if args.wait:
        final = orch.run_and_wait(args.slug, prompt, **kwargs)
        run = final["run"]
        print(f"[perun] run {run['run_uid']} finished for {args.slug} [{run.get('status')}]")
        if final["reply"]:
            print(final["reply"])
        return 0 if run.get("status") == "done" else 1
    run = orch.start_run(args.slug, prompt, **kwargs)
    print(f"[perun] run {run['run_uid']} started for {args.slug}")
    _print({"ok": True, "run": run})
    return 0


def cmd_import_legacy(args: argparse.Namespace) -> int:
    _ensure()
    _print(memory.import_legacy_memory(args.path))
    return 0


def cmd_backfill_docs(args: argparse.Namespace) -> int:
    """Create missing scaffold docs/manifest for one or all projects."""
    _ensure()
    from . import scaffold

    targets = _resolve_project_targets(args.slug, args.all)
    if targets is None:
        return 1

    total_created: list[str] = []
    for proj in targets:
        try:
            created = scaffold.backfill(proj["path"], proj.get("name") or "")
        except Exception as exc:  # pragma: no cover - defensive
            print(f"{proj['slug']}: error — {exc}")
            continue
        if created:
            print(f"{proj['slug']}: created {', '.join(created)}")
            total_created.extend(f"{proj['slug']}/{c}" for c in created)
            # Re-sync the manifest when it was created or enriched so the
            # dashboard's Manifest tab reflects the new docs/anchors at once.
            if any(str(c).startswith("perun.md") for c in created):
                try:
                    from . import projects as _projects
                    _projects.sync_manifest(proj)
                except Exception:  # pragma: no cover - best effort
                    pass
        else:
            print(f"{proj['slug']}: nothing to create")
    print(f"backfill complete — {len(total_created)} file(s) created")
    return 0


def _is_owner() -> bool:
    """Best-effort check that this process owns Perun's data directory.

    On Windows Perun is currently single-user per machine, so we default to
    True. On Unix we compare the data directory's uid to the process uid.
    """
    try:
        st = config.HOME.stat()
    except Exception:
        return False
    if sys.platform == "win32":
        return True
    try:
        return st.st_uid == os.getuid()
    except AttributeError:
        return True


def _resolve_project_targets(slug: str | None, all_projects: bool) -> list[dict[str, Any]] | None:
    """Resolve a CLI project argument into a list of project dicts."""
    if all_projects:
        # Maintenance commands (audit, backfill, validate, refresh-deps) should
        # operate on every project the owner can see, including the hidden
        # control project on this machine.
        targets = registry.list_projects(include_hidden=_is_owner())
        if not targets:
            print("no projects registered")
            return []
        return targets
    if not slug:
        proj = registry.get_project_by_path(os.getcwd())
        if not proj:
            print("no project specified and none found in the current directory")
            return None
        return [proj]
    proj = registry.get_project(slug)
    if not proj:
        print(f"no such project: {slug}")
        return None
    return [proj]


def cmd_validate_docs(args: argparse.Namespace) -> int:
    """Validate perun.md manifests for stale docs/anchors."""
    _ensure()
    from . import scaffold

    targets = _resolve_project_targets(args.slug, args.all)
    if targets is None:
        return 1

    issues = 0
    for proj in targets:
        try:
            result = scaffold.validate_manifest(proj["path"])
        except Exception as exc:  # pragma: no cover - defensive
            print(f"{proj['slug']}: error — {exc}")
            continue
        if result.get("reason"):
            print(f"{proj['slug']}: {result['reason']}")
            issues += 1
        elif result["missing_docs"] or result["missing_anchors"]:
            print(f"{proj['slug']}:")
            for m in result["missing_docs"]:
                print(f"  missing doc: {m}")
            for m in result["missing_anchors"]:
                print(f"  missing anchor: {m}")
            issues += len(result["missing_docs"]) + len(result["missing_anchors"])
        else:
            print(f"{proj['slug']}: ok")
    print(f"\nvalidation complete — {issues} issue(s) found")
    return 0 if issues == 0 else 1


def cmd_docs_audit(args: argparse.Namespace) -> int:
    """Audit CODEMAP file/identifier/version traceability."""
    _ensure()
    from . import docaudit

    targets = _resolve_project_targets(args.slug, args.all)
    if targets is None:
        return 1

    total_issues = 0
    for proj in targets:
        try:
            result = docaudit.audit_project(proj["path"])
        except Exception as exc:  # pragma: no cover - defensive
            print(f"{proj['slug']}: error — {exc}")
            total_issues += 1
            continue
        if result["issues"]:
            print(f"{proj['slug']}:")
            for issue in result["issues"]:
                print(f"  {issue}")
            total_issues += len(result["issues"])
        else:
            print(f"{proj['slug']}: ok "
                  f"({result['files']} file link(s), "
                  f"{result['identifiers']} identifier link(s)")
    print(f"\naudit complete — {total_issues} issue(s) found")
    return 0 if total_issues == 0 else 1


def cmd_refresh_deps(args: argparse.Namespace) -> int:
    """Parse dependency files and store them as project-scoped memory facts."""
    _ensure()
    from . import discovery, scaffold

    targets = _resolve_project_targets(args.slug, args.all)
    if targets is None:
        return 1

    existing_by_path = {os.path.normcase(os.path.abspath(p["path"])): p for p in registry.list_projects()}
    total_facts = 0
    for proj in targets:
        try:
            discovery.record_dependencies(proj["id"], proj["path"])
            discovery.record_local_references(proj, existing_by_path)
            deps = scaffold.parse_dependencies(proj["path"])
            count = sum(len(v) for v in deps.values())
            print(f"{proj['slug']}: indexed {count} dependency/relationship fact(s)")
            total_facts += count
        except Exception as exc:  # pragma: no cover - defensive
            print(f"{proj['slug']}: error — {exc}")
    print(f"\nrefresh complete — {total_facts} fact(s) recorded")
    return 0


def cmd_dependencies(args: argparse.Namespace) -> int:
    """Show a project's dependency graph or impact analysis."""
    _ensure()
    project = registry.get_project(args.slug)
    if not project:
        project = registry.get_project_by_path(args.slug)
    if not project:
        print(f"no such project: {args.slug}")
        return 1

    if args.impact:
        result = registry.analyze_impact(project["slug"])
    else:
        result = {
            "project": project["slug"],
            "dependencies": registry.get_dependencies(project["slug"]),
            "dependents": registry.get_dependents(project["slug"]),
            "downstream": registry.get_dependency_graph(project["slug"], direction="downstream"),
            "upstream": registry.get_dependency_graph(project["slug"], direction="upstream"),
        }

    if args.json:
        _print(result)
        return 0

    if args.impact:
        print(f"Impact analysis for {result['project']['slug']}:")
        if result.get("cycle"):
            print(f"  WARNING: dependency cycle detected: {' -> '.join(str(x) for x in result['cycle'])}")
        if result["changed_files"]:
            print(f"  changed files: {', '.join(result['changed_files'])}")
        if not result["impacted"]:
            print("  no impacted sibling projects")
            return 0
        print(f"  {result['total']} impacted project(s):")
        for node in result["impacted"]:
            reasons = "; ".join(node["reasons"]) if node["reasons"] else "dependent"
            print(f"    [{node['depth']}] {node['slug']} — {reasons}")
        return 0

    print(f"Dependencies for {project['slug']}:")
    deps = result.get("dependencies", [])
    if deps:
        for d in deps:
            target = d.get("target") or {}
            rel = d.get("relationship") or "dependency"
            missing = " (NOT REGISTERED)" if d.get("target") is None else ""
            print(f"  [{rel}] {target.get('slug', d.get('missing_slug', '?'))}{missing}")
            if d.get("reason"):
                print(f"      {d['reason']}")
    else:
        print("  (none)")

    print(f"\nDependents of {project['slug']}:")
    dents = result.get("dependents", [])
    if dents:
        for d in dents:
            source = d.get("source") or {}
            rel = d.get("relationship") or "dependency"
            print(f"  [{rel}] {source.get('slug', '?')}")
            if d.get("reason"):
                print(f"      {d['reason']}")
    else:
        print("  (none)")

    for direction in ("downstream", "upstream"):
        graph = result.get(direction, {})
        if graph.get("cycle"):
            print(f"\nWARNING: {direction} cycle: "
                  f"{' -> '.join(str(x) for x in graph['cycle'])}")
    return 0


def cmd_deploy_plan(args: argparse.Namespace) -> int:
    """Build an ordered deploy checklist for a changed project."""
    _ensure()
    project = registry.get_project(args.slug)
    if not project:
        project = registry.get_project_by_path(args.slug)
    if not project:
        print(f"no such project: {args.slug}")
        return 1

    changed = [c for c in (args.changed or []) if c]
    plan = registry.get_deploy_plan(
        project["slug"], changed_files=changed, include_auto=args.include_auto,
    )

    if args.json:
        _print(plan)
        return 0

    if plan.get("error"):
        print(f"[perun] {plan['error']}")
        return 1

    print(f"Deploy plan for {plan['project']['slug']}:")
    if plan.get("changed_files"):
        print(f"  changed files: {', '.join(plan['changed_files'])}")
    if not plan["items"]:
        print("  no deploy steps required")
        return 0
    if plan.get("auto_deploy_skipped"):
        print("  (auto-deploy items hidden; use --include-auto to show them)")
    for i, item in enumerate(plan["items"], 1):
        p = item["project"]
        auto = " [AUTO]" if item.get("auto_deploy") else ""
        print(f"\n{i}. {p['slug']}{auto}")
        print(f"   reason: {item.get('reason') or 'dependent'}")
        if item.get("deploy_command"):
            print(f"   command: {item['deploy_command']}")
        if item.get("deploy_doc"):
            print(f"   doc: {item['deploy_doc']}")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    _ensure()
    from . import installer
    from .integrations import install_global

    if args.uninstall:
        if args.machine:
            installer.uninstall_machine()
        return install_global.uninstall()
    if args.machine:
        return installer.machine_install(
            skip_deps=args.skip_deps,
            skip_global=args.skip_global,
            skip_task=args.skip_task,
            task=args.task,
            skip_index=args.no_index,
            skip_vscode=args.skip_vscode,
            vscode_download=not args.no_vscode_download,
            force=args.force,
        )
    rc = install_global.install(force=args.force, index=not args.no_index)
    if rc == 0 and not args.skip_vscode:
        vscode = installer.install_vscode_extension(
            download=not args.no_vscode_download, force=args.force)
        if vscode.get("ok") and not vscode.get("skipped"):
            print("[perun] vscode  companion installed")
        elif vscode.get("ok"):
            print(f"[perun] vscode  {vscode.get('reason')}")
        else:
            print(f"[perun] vscode  skipped ({vscode.get('reason') or 'unknown reason'})")
    return rc


def cmd_mcp(args: argparse.Namespace) -> int:
    sys.path.insert(0, str(config.REPO_ROOT / "mcp"))
    _ensure()
    from perun_mcp import main as mcp_main  # type: ignore

    mcp_main()
    return 0


def cmd_mcp_health(args: argparse.Namespace) -> int:
    """Diagnose the Perun MCP server, and repair connections with --fix.

    OpenCode holds one MCP connection per location and caches a failure for the
    whole directory, so ``--all`` visits every location the service knows plus
    every registered project — one repair per directory, not per session.

    Exit code 0 means every location was *verified*: the service answered and
    the server is connected (or is genuinely not configured there). A location
    the service could not be asked about is never a success.
    """
    from . import mcp_health

    server = getattr(args, "server", "perun") or "perun"
    fix = bool(getattr(args, "fix", False))
    if getattr(args, "all", False):
        directories = mcp_health.project_directories()
    elif getattr(args, "directory", ""):
        directory = os.path.abspath(args.directory)
        if not os.path.isdir(directory):
            # A path the service cannot open answers 404, which reads as a
            # broken endpoint; saying "no such directory" is the useful answer.
            message = f"no such directory: {directory}"
            if getattr(args, "json", False):
                _print({"server": server, "results": [], "selftest": None,
                        "error": message})
            else:
                print(message, file=sys.stderr)
            return 1
        directories = [directory]
    else:
        directories = [os.getcwd()]
    if not directories:
        message = ("no OpenCode location to check — is the service running? "
                   "(`opencode service status`)")
        if getattr(args, "json", False):
            _print({"server": server, "results": [], "selftest": None,
                    "error": message})
        else:
            print(message, file=sys.stderr)
        return 1

    # A location the service already knew was not created by the reads below,
    # so "no server here" is an answer for it. One it did not know is being
    # materialized right now and has to be waited for. An unreadable list is
    # no evidence either way, so every location is treated as new.
    try:
        known = {mcp_health.directory_key(d)
                 for d in mcp_health.service_locations()}
    except Exception:
        known = set()

    results = [_check_mcp_location(mcp_health, server, d, fix)
               for d in directories]
    # Reading /api/mcp for a directory is what makes OpenCode materialize that
    # location's MCP entry, and the connect that follows is asynchronous, so a
    # location that reports no server is provisional: wait for the entry to
    # appear before judging it. A single immediate re-read lands in that gap and
    # would report "not configured" for a location that is two seconds from
    # connected — having already started the connection.
    for index, report in enumerate(results):
        if report["reachable"] and not report["configured"]:
            results[index] = _await_materialized(
                mcp_health, server, report, fix,
                known=mcp_health.directory_key(report["directory"]) in known)

    probe = mcp_health.selftest() if getattr(args, "selftest", False) else None
    payload = {"server": server, "results": results, "selftest": probe}

    if getattr(args, "json", False):
        _print(payload)
    elif len(results) == 1:
        _print_mcp_health(results[0], probe)
    else:
        _print_mcp_health_all(payload)
    return 0 if all(_mcp_location_healthy(r) for r in results) else 1


def _check_mcp_location(mcp_health: Any, server: str, directory: str,
                        fix: bool) -> dict[str, Any]:
    """One location: diagnose, settle a transient state, repair if asked."""
    report = mcp_health.diagnose(server, directory)
    if report["state"] == "pending":
        # ``pending`` is transient by definition (the client gives up at 60 s),
        # so the verdict is the state it reaches, not the snapshot.
        mcp_health.settle(server, directory,
                          wait=mcp_health.PENDING_SETTLE_SECONDS)
        report = mcp_health.diagnose(server, directory)
    revived = None
    if fix and report["reachable"] and report["configured"] \
            and report["state"] != "connected":
        revived = mcp_health.revive(server, directory)
        report = mcp_health.diagnose(server, directory)
    return {**report, "revive": revived}


def _await_materialized(mcp_health: Any, server: str, report: dict[str, Any],
                        fix: bool, known: bool) -> dict[str, Any]:
    """Judge a location that reported no server, waiting if it is brand new.

    Reading ``/api/mcp`` is what makes OpenCode create a location's MCP entry,
    and the connect that follows is asynchronous (measured: no row at t+0,
    ``pending`` at t+2 s, ``connected`` at t+4 s). For a location the service
    did not know before the read, the empty answer is therefore provisional; for
    one it already knew, the entry was not created by this read, so the answer
    is final and nothing is waited for.
    """
    directory = report["directory"]
    if known:
        return {**report, "revive": None}
    deadline = time.monotonic() + mcp_health.MATERIALIZE_SETTLE_SECONDS
    while time.monotonic() < deadline:
        time.sleep(mcp_health.MATERIALIZE_POLL_SECONDS)
        report = mcp_health.diagnose(server, directory)
        if report["configured"]:
            return _check_mcp_location(mcp_health, server, directory, fix)
        if not report["reachable"]:
            # The service died mid-wait: report that, not a timeout.
            return {**report, "revive": None}
        if mcp_health.location_known(directory):
            # Created, and it lists no server: this one really has no entry.
            return {**report, "revive": None}
    # The service never took the location, so nothing was verified either way.
    return {**report, "verdict": "not_confirmed",
            "remedy": mcp_health.NOT_CONFIRMED_REMEDY, "revive": None}


def _mcp_location_healthy(report: dict[str, Any]) -> bool:
    if not report.get("reachable", False):
        return False
    if report.get("verdict") == "not_confirmed":
        # The service never took the location, so nothing was verified.
        return False
    return report["state"] == "connected" or not report["configured"]


def _print_mcp_startup(report: dict[str, Any]) -> None:
    startup = report.get("last_startup") or {}
    if not startup:
        return
    print(f"last start: {float(startup.get('total_seconds') or 0):.1f}s "
          f"at {startup.get('recorded_at') or '?'} "
          f"(import → ready to serve; client deadline is 60s)")
    if startup.get("db_init_error"):
        print(f"db init:    failed ({startup['db_init_error']})")


def _print_mcp_probe(probe: dict[str, Any] | None) -> None:
    if probe is None:
        return
    if probe.get("ok"):
        print(f"selftest:   handshake "
              f"{float(probe.get('initialize_seconds') or 0):.1f}s, "
              f"{probe.get('tools')} tools")
    else:
        print(f"selftest:   failed — {probe.get('error')}")


def _mcp_state_label(report: dict[str, Any]) -> str:
    verdict = report.get("verdict") or ""
    if verdict == "location_refused":
        return "location refused"
    if not report.get("reachable", False):
        # An error status is still an answer; only silence is "unreachable".
        return "service error" if report.get("answered") else "service unreachable"
    if verdict == "not_confirmed":
        return "not confirmed"
    return report["state"] or "not configured"


def _print_mcp_health(report: dict[str, Any], probe: dict[str, Any] | None) -> None:
    print(f"server:     {report['server']}")
    print(f"directory:  {report['directory']}")
    print(f"state:      {_mcp_state_label(report)}")
    print(f"verdict:    {report['verdict']}")
    if report.get("error"):
        print(f"error:      {report['error']}")
    _print_mcp_startup(report)
    revived = report.get("revive")
    if revived is not None:
        took = "already connected" if revived.get("already") else (
            f"now {revived.get('state') or 'unknown'}")
        print(f"revive:     {took}"
              + (f" ({revived['error']})" if revived.get("error") else ""))
    _print_mcp_probe(probe)
    if report.get("remedy"):
        print(f"remedy:     {report['remedy']}")


def _print_mcp_health_all(payload: dict[str, Any]) -> None:
    results = payload["results"]
    print(f"{payload['server']} MCP — {len(results)} location(s)")
    for report in results:
        line = f"  {report['directory']:<48} {_mcp_state_label(report)}"
        revived = report.get("revive")
        if revived is not None:
            line += " → reconnected" if revived.get("ok") else " → still down"
        # A location that is down must say why: this list is the whole point of
        # a machine-wide repair, and a bare "still down" leaves nothing to act on.
        reason = report.get("error") or ""
        if revived is not None and not revived.get("ok"):
            reason = revived.get("error") or reason
        if reason and not (revived or {}).get("ok"):
            line += f" ({reason[:60]})"
        print(line)
    # Each failure has its own remedy (silence, an error status, a refused
    # location, a wedged connect), so print the distinct ones instead of one
    # blanket guess. A reachable failure — ``failed``, ``pending``,
    # ``not_confirmed`` — needs its remedy just as much as an unreadable state
    # does; only a verdict of ``ok`` has nothing to say.
    remedies: list[str] = []
    for report in results:
        remedy = report.get("remedy") or ""
        verdict = report.get("verdict") or ""
        if verdict != "ok" and remedy and remedy not in remedies:
            remedies.append(remedy)
    for remedy in remedies:
        print("remedy:     " + remedy)
    _print_mcp_startup(next((r for r in results if r.get("last_startup")), {}))
    _print_mcp_probe(payload.get("selftest"))


def cmd_proposals_mcp(args: argparse.Namespace) -> int:
    """Run the perun-proposals coordination MCP server (stdio)."""
    _ensure()
    from perun.proposals_mcp import mcp

    mcp.run()
    return 0


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #
def cmd_context(args: argparse.Namespace) -> int:
    """Perun Context — keys, retrieval, sync and drift verification."""
    action = getattr(args, "action", "list") or "list"
    _ensure()
    pid = _context_project_id(getattr(args, "project", None))

    if action == "list":
        keys = context.list_keys(project_id=pid)
        print(context.render_inventory(keys))
        print(f"\n{len(keys)} key(s).")
        return 0

    if action == "get":
        key = getattr(args, "key", "") or ""
        hit = context.get(key, project_id=pid)
        if not hit:
            print(f"[perun] no context doc for key '{key}'")
            return 1
        print(context.render_hit(hit))
        return 0

    if action == "search":
        topic = getattr(args, "topic", "") or ""
        k = int(getattr(args, "k", 3) or 3)
        hits = context.search(topic, project_id=pid, k=k)
        print(context.render_hits(hits))
        return 0

    if action == "sync":
        res = handbook.ensure_indexed()
        print(f"[perun] handbook: {res.get('indexed', 0)} indexed, "
              f"{res.get('unchanged', 0)} unchanged, "
              f"{len(res.get('skipped', []))} skipped")
        for item in res.get("skipped", []):
            print(f"  skipped {item.get('key')}: {item.get('reason')}")
        try:
            from .integrations import install_global

            path = install_global._sync_agents_block()
            print(f"[perun] kernel:   refreshed {path}")
            ins_path = install_global._sync_instructions_file()
            print(f"[perun] instructions pointer: refreshed {ins_path}")
        except Exception as exc:
            print(f"[perun] warning: could not refresh the kernel ({exc})")
        for line in _context_sync_projects(getattr(args, "project", None)):
            print(line)
        return 0

    if action == "map":
        return _context_map(getattr(args, "project", None),
                            write=bool(getattr(args, "write", False)))

    if action == "index":
        source = getattr(args, "file", "") or ""
        key = getattr(args, "key", "") or ""
        if not source or not key:
            print("[perun] index needs a file and a key.")
            return 2
        path = Path(source)
        if not path.is_absolute():
            path = Path.cwd() / path
        if not path.is_file():
            print(f"[perun] no such file: {path}")
            return 1
        try:
            body = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"[perun] could not read {path}: {exc}")
            return 1
        title = getattr(args, "title", "") or path.name
        scope = (getattr(args, "scope", "project") or "project").strip().lower()
        if scope not in ("global", "project"):
            scope = "project"
        if scope == "project" and not pid:
            print("[perun] could not resolve a project — pass --project.")
            return 1
        res = context.index_doc(
            key, title, body, scope=scope, project_id=pid,
            summary=getattr(args, "summary", "") or "",
            source_file=str(path),
        )
        if not res.get("ok"):
            print(f"[perun] could not index: {res.get('reason')}")
            return 1
        print(f"[perun] indexed '{context.normalize_key(key)}' "
              f"({res.get('indexed', 0)} written, {res.get('unchanged', 0)} unchanged)")
        return 0

    if action == "verify":
        problems = _context_verify()
        for line in problems["report"]:
            print(line)
        return 1 if problems["problems"] else 0

    if action == "stats":
        _print(_context_stats())
        return 0

    if action == "dedupe":
        return _context_dedupe_agents(getattr(args, "project", None))

    print(f"[perun] unknown context action: {action}")
    return 2


def _context_targets(slug: str | None) -> list[dict[str, Any]]:
    """The projects a context operation applies to."""
    if slug:
        p = registry.get_project(slug) or registry.get_project_by_path(slug)
        return [p] if p else []
    return registry.list_projects()


def _index_codemap_outline(project_id: int, root: Path, pslug: str,
                           name: str) -> str | None:
    """Generate and index a compact CODEMAP outline for *project_id*."""
    from . import scaffold

    codemap = root / "docs" / "CODEMAP.md"
    if not codemap.is_file():
        return None
    try:
        text = codemap.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    outline = scaffold.generate_codemap_outline(text, pslug)
    if not outline:
        return None
    res = context.index_doc(
        f"{pslug}.codemap",
        f"{name} CODEMAP outline",
        outline,
        scope=context.PROJECT_SCOPE,
        project_id=project_id,
        summary="navigation outline; fetch details with perun_unified_search",
        source_file=str(codemap),
    )
    return None if res.get("skipped") and not res.get("indexed") and not res.get("unchanged") else f"{pslug}.codemap"


def _context_sync_projects(slug: str | None) -> list[str]:
    """Index every project's per-project context docs and its original.

    The retained original is a **snapshot**, not a live mirror: once a
    project's context map pins it, it is never overwritten. The pre-migration
    file is the thing the parity contract promises to keep, so re-syncing
    after a migration must not be able to destroy it.
    """
    from . import context_map

    lines: list[str] = []
    for proj in _context_targets(slug):
        pid = int(proj.get("id") or 0)
        root = Path(proj.get("path") or "")
        name = str(proj.get("name") or proj.get("slug") or "project")
        pslug = str(proj.get("slug") or "")

        for f in context_map.project_context_files(root):
            key = context_map.project_context_key(pslug, f)
            try:
                body = f.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                lines.append(f"[perun] {pslug}: could not read {f} ({exc})")
                continue
            res = context.index_doc(
                key, f.stem.replace("-", " ").replace("_", " ").title(), body,
                scope=context.PROJECT_SCOPE, project_id=pid,
                summary=f"{name}: {f.stem.replace('-', ' ')}",
                source_file=str(f),
            )
            if not res.get("ok"):
                lines.append(f"[perun] {pslug}: could not index '{key}' "
                             f"({res.get('reason')})")
            else:
                lines.append(f"[perun] {pslug}: '{key}' "
                             f"({res.get('indexed', 0)} written, "
                             f"{res.get('unchanged', 0)} unchanged)")

        outline_key = _index_codemap_outline(pid, root, pslug, name)
        if outline_key:
            lines.append(f"[perun] {pslug}: '{outline_key}' outline indexed")

        agents = root / "AGENTS.md"
        if not agents.is_file():
            continue
        key = context_map.retained_key(pslug)
        pinned = context_map.load_map(root)
        if pinned and str(pinned.get("retained") or "") == key:
            lines.append(f"[perun] {pslug}: retained original '{key}' is pinned "
                         f"by the context map — not overwritten")
            continue
        try:
            body = agents.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            lines.append(f"[perun] {pslug}: could not read {agents} ({exc})")
            continue
        res = context.index_doc(
            key, f"{name} agent reference (verbatim)", body,
            scope=context.PROJECT_SCOPE, project_id=pid,
            summary=f"the complete {name} AGENTS.md, retained verbatim",
            source_file=str(agents),
        )
        if not res.get("ok"):
            lines.append(f"[perun] {pslug}: could not retain {agents} "
                         f"({res.get('reason')})")
        else:
            lines.append(f"[perun] {pslug}: retained '{key}' "
                         f"({res.get('indexed', 0)} written, "
                         f"{res.get('unchanged', 0)} unchanged)")
    return lines


def _context_map(slug: str | None, *, write: bool = False) -> int:
    """Show (or draft) the losslessness map for a project's AGENTS.md."""
    from . import context_map

    projects = _context_targets(slug)
    if not projects:
        print("[perun] no project to map.")
        return 1
    rc = 0
    for proj in projects:
        root = Path(proj.get("path") or "")
        pslug = str(proj.get("slug") or "")
        agents = root / "AGENTS.md"
        if not agents.is_file():
            print(f"[perun] {pslug}: no AGENTS.md")
            continue
        body = agents.read_text(encoding="utf-8", errors="replace")
        existing = context_map.load_map(root)
        if existing:
            print(f"[perun] {pslug}: a context map already exists "
                  f"({context_map.map_path(root)})")
            for s in existing.get("sections") or []:
                dests = ", ".join(
                    f"{d.get('kind')}"
                    + (f":{d.get('key')}" if d.get("key") else "")
                    for d in (s.get("dest") or []) if isinstance(d, dict))
                print(f"    {str(s.get('bytes')):>6} B  {s.get('heading')}  "
                      f"-> {dests or '(unclassified)'}")
            continue
        sections = context_map.split_sections(body)
        print(f"[perun] {pslug}: {len(sections)} section(s), "
              f"{len(body.encode('utf-8'))} B")
        for s in sections:
            print(f"    {s['bytes']:>6} B  {s['hash'][:12]}  {s['heading']}")
        if write:
            draft = context_map.build_map(pslug, body)
            path = context_map.save_map(root, draft)
            print(f"[perun] {pslug}: draft map written to {path}")
        else:
            print(f"[perun] {pslug}: pass --write to draft "
                  f"{context_map.map_path(root)}")
    return rc


def _context_project_id(slug: str | None) -> int:
    """Resolve a project slug/path (or the cwd's project) to a project id."""
    if slug:
        p = registry.get_project(slug) or registry.get_project_by_path(slug)
        return p["id"] if p else 0
    try:
        cur = Path.cwd().resolve()
    except OSError:
        return 0
    by_path: dict[str, dict[str, Any]] = {}
    for p in registry.list_projects():
        try:
            by_path[os.path.normcase(os.path.abspath(p["path"]))] = p
        except Exception:
            continue
    for candidate in [cur, *cur.parents]:
        hit = by_path.get(os.path.normcase(str(candidate)))
        if hit:
            return int(hit["id"])
    return 0


def _context_verify() -> dict[str, Any]:
    """Check that the kernel, the handbook and the manifest anchors agree."""
    report: list[str] = []
    problems: list[str] = []

    # 1. The global AGENTS.md kernel must match the generated one.
    try:
        from .integrations import install_global

        target = install_global.agents_target()
        current = target.read_text(encoding="utf-8") if target.is_file() else ""
        expected = install_global._managed_block()
        if not current:
            problems.append("global AGENTS.md is missing")
            report.append("kernel:      MISSING")
        elif current.strip() != expected.strip():
            problems.append("global AGENTS.md kernel is out of date")
            report.append("kernel:      DRIFT  (run: perun context sync)")
        else:
            report.append("kernel:      ok")
    except Exception as exc:
        problems.append(f"kernel check failed: {exc}")
        report.append(f"kernel:      ERROR {exc}")

    # 2. The global instructions pointer must be the thin pointer, not a
    # second copy of the kernel.
    try:
        from .integrations import install_global

        ins_path = install_global.instructions_target()
        ins_text = ins_path.read_text(encoding="utf-8") if ins_path.is_file() else ""
        expected_pointer = install_global._INSTRUCTIONS_POINTER
        if not ins_text.strip():
            problems.append("global instructions file is missing")
            report.append("instructions: MISSING")
        elif ins_text.strip() != expected_pointer.strip():
            # Tolerate a fresh pointer even if it differs only in whitespace.
            problems.append("global instructions file is not the thin pointer")
            report.append("instructions: POINTER DRIFT  (run: perun context sync)")
        else:
            report.append("instructions: ok (pointer)")
    except Exception as exc:
        problems.append(f"instructions check failed: {exc}")
        report.append(f"instructions: ERROR {exc}")

    # 3. Every handbook key must be indexed.
    indexed = {k["key"] for k in context.list_keys(project_id=0, scope="global")}
    missing = [e["key"] for e in handbook.ENTRIES if e["key"] not in indexed]
    if missing:
        problems.append(f"handbook keys not indexed: {', '.join(missing)}")
        report.append(f"handbook:    MISSING {', '.join(missing)}")
    else:
        report.append(f"handbook:    ok ({len(indexed)} global key(s))")

    # 4. Every manifest anchor that declares a `memory:` key must resolve.
    unresolved: list[str] = []
    missing_secrets: list[str] = []
    anchors_seen = 0
    for proj in registry.list_projects():
        try:
            from . import manifest as manifest_mod

            data = manifest_mod.load(proj["path"]).get("data") or {}
        except Exception:
            continue
        for anchor in data.get("anchors") or []:
            if not isinstance(anchor, dict):
                continue
            mem = str(anchor.get("memory") or "").strip()
            if mem:
                anchors_seen += 1
                if not context.get(mem, project_id=int(proj["id"])):
                    unresolved.append(f"{proj['slug']}:{mem}")
            if str(anchor.get("kind") or "").lower() == "secret":
                secret_name = str(anchor.get("path") or "").strip()
                if secret_name and not secret_store.get_secret(
                        secret_name, project_id=int(proj["id"]), reveal=False):
                    missing_secrets.append(f"{proj['slug']}:{secret_name}")
    if unresolved:
        problems.append(f"anchors with unresolved memory keys: {', '.join(unresolved)}")
        report.append(f"anchors:     UNRESOLVED {', '.join(unresolved)}")
    else:
        report.append(f"anchors:     ok ({anchors_seen} memory-bound anchor(s))")
    if missing_secrets:
        problems.append(f"secret anchors with no stored secret: {', '.join(missing_secrets)}")
        report.append(f"secrets:     MISSING {', '.join(missing_secrets)}")
    else:
        report.append("secrets:     ok")

    # 5. Every migrated project's AGENTS.md must be provably lossless.
    lossy: list[str] = []
    checked = 0
    for proj in registry.list_projects():
        try:
            from . import context_map

            res = context_map.check(proj)
        except Exception as exc:  # pragma: no cover - defensive
            lossy.append(f"{proj.get('slug')}: check failed ({exc})")
            continue
        if res.get("skipped"):
            continue
        checked += 1
        report.extend(res.get("report") or [])
        lossy.extend(res.get("problems") or [])
    if lossy:
        problems.append(f"losslessness check failed: {len(lossy)} problem(s)")
        report.append(f"lossless:    FAILED ({len(lossy)} problem(s))")
        for line in lossy[:20]:
            report.append(f"  - {line}")
    else:
        report.append(f"lossless:    ok ({checked} migrated project(s))")

    return {"ok": not problems, "problems": problems, "report": report}


def _context_stats() -> dict[str, Any]:
    """Ambient-context budget: AGENTS.md files, instruction files, MCP schemas,
    skill frontmatter, and duplicated sections at both ``##`` and ``###``
    granularity.
    """
    from .integrations import install_global

    projects: list[dict[str, Any]] = []
    section_index: dict[str, list[str]] = {}
    subsection_index: dict[str, list[str]] = {}

    for proj in registry.list_projects():
        f = Path(proj["path"]) / "AGENTS.md"
        entry: dict[str, Any] = {
            "slug": proj["slug"],
            "path": str(f),
            "exists": f.is_file(),
            "bytes": 0,
            "lines": 0,
            "approx_tokens": 0,
        }
        if f.is_file():
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            raw_bytes = len(text.encode("utf-8"))
            entry["bytes"] = raw_bytes
            entry["lines"] = text.count("\n") + 1
            entry["approx_tokens"] = raw_bytes // 4
            for heading, body in _split_sections(text):
                digest = memory.content_hash(f"{heading}\n{body}")
                section_index.setdefault(digest, []).append(
                    f"{proj['slug']}#{heading}")
            for heading, body in _split_subsections(text):
                digest = memory.content_hash(f"{heading}\n{body}")
                subsection_index.setdefault(digest, []).append(
                    f"{proj['slug']}#{heading}")
        projects.append(entry)

    duplicated = [
        {"copies": sorted(slugs), "sections": len(slugs)}
        for slugs in section_index.values() if len(slugs) > 1
    ]
    duplicated.sort(key=lambda d: d["sections"], reverse=True)

    duplicated_sub = [
        {"copies": sorted(slugs), "subsections": len(slugs)}
        for slugs in subsection_index.values() if len(slugs) > 1
    ]
    duplicated_sub.sort(key=lambda d: d["subsections"], reverse=True)

    global_block: dict[str, Any] = {}
    try:
        gpath = install_global.agents_target()
        gtext = gpath.read_text(encoding="utf-8") if gpath.is_file() else ""
        global_block = {
            "path": str(gpath),
            "bytes": len(gtext.encode("utf-8")),
            "approx_tokens": len(gtext) // 4,
        }
    except Exception:
        pass

    instructions = _context_instruction_files()
    mcp_stats = handbook.tool_schema_stats()
    skill_stats = _skill_frontmatter_stats()

    project_total = sum(p["bytes"] for p in projects)
    instruction_total = sum(i["bytes"] for i in instructions)
    # The global AGENTS.md block is already counted in ``global_block``; the
    # ``instructions[]`` ledger lists it again as a source, so subtract it from
    # the floor to avoid double-counting.
    duplicate_global = sum(
        i["bytes"] for i in instructions if i["source"] == "global-agents-md")
    floor_bytes = (
        project_total + instruction_total - duplicate_global
        + global_block.get("bytes", 0)
        + mcp_stats.get("schema_bytes", 0)
        + skill_stats.get("frontmatter_bytes", 0)
    )

    budget_warnings: list[str] = []
    for p in projects:
        if p["bytes"] > 6_000:
            budget_warnings.append(
                f"{p['slug']}: AGENTS.md is {p['bytes']:,} B "
                f"(~{p['bytes'] // 4:,} tok) — consider moving reference sections to context docs")
    if global_block.get("bytes", 0) > 2_500:
        budget_warnings.append(
            f"global AGENTS.md is {global_block['bytes']:,} B — kernel may have grown")

    return {
        "global_agents_md": global_block,
        "global_instructions": instructions,
        "mcp_server": mcp_stats,
        "skills": skill_stats,
        "projects": projects,
        "worst_project": max(projects, key=lambda p: p["bytes"]) if projects else None,
        "project_total_bytes": project_total,
        "instruction_total_bytes": instruction_total,
        "floor_bytes": floor_bytes,
        "floor_tokens": floor_bytes // 4,
        "duplicated_sections": duplicated[:40],
        "duplicated_section_count": len(duplicated),
        "duplicated_subsections": duplicated_sub[:40],
        "duplicated_subsection_count": len(duplicated_sub),
        "budget_warnings": budget_warnings,
    }


def _context_instruction_files() -> list[dict[str, Any]]:
    """Return every OpenCode ``instructions[]`` file and its size.

    Paths in ``opencode.json`` are resolved relative to the containing config
    directory (global) or project root, and any entry that escapes that root
    is ignored. This prevents a malicious ``instructions[]`` entry from
    causing Perun to read arbitrary files.
    """
    from .integrations import install_global

    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(path: Path, source: str) -> None:
        if not path.is_file():
            return
        key = str(path.resolve())
        if key in seen:
            return
        seen.add(key)
        text = path.read_text(encoding="utf-8", errors="replace")
        out.append({
            "source": source,
            "path": str(path),
            "bytes": len(text.encode("utf-8")),
            "approx_tokens": len(text) // 4,
        })

    def within(root: Path, target: Path) -> bool:
        """Is *target* the same as or inside *root* after resolving both?"""
        try:
            return target.resolve().is_relative_to(root.resolve())
        except Exception:
            return False

    # Global instructions from the managed block and the perun pointer file.
    try:
        add(install_global.agents_target(), "global-agents-md")
        add(install_global.instructions_target(), "global-instructions")
    except Exception:
        pass

    # Explicit instructions[] entries in the global opencode.json.
    try:
        cfg_dir = install_global.config_dir()
        data = json.loads(
            install_global.opencode_json().read_text(encoding="utf-8"))
        for ref in data.get("instructions") or []:
            if not isinstance(ref, str):
                continue
            p = (cfg_dir / ref.replace("/", os.sep)).resolve()
            if p.is_file() and within(cfg_dir, p):
                add(p, "global-opencode-json")
    except Exception:
        pass

    # Per-project opencode.json instructions[] entries.
    for proj in registry.list_projects():
        try:
            p = Path(proj["path"]) / "opencode.json"
            if not p.is_file():
                continue
            root = p.parent
            data = json.loads(p.read_text(encoding="utf-8"))
            for ref in data.get("instructions") or []:
                if not isinstance(ref, str):
                    continue
                target = (root / ref.replace("/", os.sep)).resolve()
                if target.is_file() and within(root, target):
                    add(target, f"project:{proj['slug']}")
        except Exception:
            pass

    return out


def _skill_frontmatter_stats() -> dict[str, Any]:
    """Return the size of OpenCode skill frontmatter loaded as ambient context."""
    total = 0
    count = 0
    d = config.GLOBAL_SKILLS_DIR
    if d.is_dir():
        for skill_dir in d.iterdir():
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.is_file():
                continue
            text = skill_md.read_text(encoding="utf-8", errors="replace")
            if text.startswith("---"):
                end = text.find("\n---", 3)
                if end > 0:
                    total += len(text[:end + 4].encode("utf-8"))
                    count += 1
    return {"count": count, "frontmatter_bytes": total, "approx_tokens": total // 4}


def _split_sections(text: str) -> list[tuple[str, str]]:
    """Split Markdown into ``(heading, body)`` pairs at level-2 headings."""
    sections: list[tuple[str, str]] = []
    heading = "(top)"
    buf: list[str] = []
    for line in (text or "").splitlines():
        if line.startswith("## "):
            body = "\n".join(buf).strip()
            if body:
                sections.append((heading, body))
            heading = line[3:].strip() or "(untitled)"
            buf = []
        else:
            buf.append(line)
    body = "\n".join(buf).strip()
    if body:
        sections.append((heading, body))
    return sections


def _split_subsections(text: str) -> list[tuple[str, str]]:
    """Split Markdown into ``(heading, body)`` pairs at level-3 headings."""
    sections: list[tuple[str, str]] = []
    heading = "(top)"
    buf: list[str] = []
    for line in (text or "").splitlines():
        if line.startswith("### "):
            body = "\n".join(buf).strip()
            if body:
                sections.append((heading, body))
            heading = line[4:].strip() or "(untitled)"
            buf = []
        else:
            buf.append(line)
    body = "\n".join(buf).strip()
    if body:
        sections.append((heading, body))
    return sections


def _context_dedupe_agents(slug: str | None) -> int:
    """Remove byte-identical duplicate ``###`` sections from a project's AGENTS.md.

    Keeps the first occurrence of each repeated block. This is a safe,
    mechanical cleanup: exact duplicates add tokens without adding awareness.
    The file is backed up before writing.
    """
    from .integrations import install_global

    projects = _context_targets(slug)
    if not projects:
        print("[perun] no project to dedupe.")
        return 1
    rc = 0
    for proj in projects:
        root = Path(proj.get("path") or "")
        pslug = str(proj.get("slug") or "")
        agents = root / "AGENTS.md"
        if not agents.is_file():
            print(f"[perun] {pslug}: no AGENTS.md")
            continue
        try:
            text = agents.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"[perun] {pslug}: could not read {agents} ({exc})")
            rc = 1
            continue

        lines = text.splitlines()
        blocks: list[list[str]] = []
        buf: list[str] = []
        for line in lines:
            if line.startswith("### "):
                if buf:
                    blocks.append(buf)
                buf = [line]
            else:
                buf.append(line)
        if buf:
            blocks.append(buf)

        seen: set[str] = set()
        kept: list[list[str]] = []
        removed = 0
        saved = 0
        for block in blocks:
            body = "\n".join(block)
            h = memory.content_hash(body)
            if h in seen:
                removed += 1
                saved += len(body.encode("utf-8"))
                continue
            seen.add(h)
            kept.append(block)

        if not removed:
            print(f"[perun] {pslug}: no duplicate ### sections found")
            continue

        new_lines: list[str] = []
        for block in kept:
            if new_lines and block and block[0].startswith("### "):
                # keep a single blank line before the heading if the previous
                # block did not end with one
                if new_lines[-1].strip():
                    new_lines.append("")
            new_lines.extend(block)
        new_text = "\n".join(new_lines)

        try:
            backup = install_global._backup(agents)
            agents.write_text(new_text, encoding="utf-8")
            backup_msg = f" (backup: {backup})" if backup else ""
            print(f"[perun] {pslug}: removed {removed} duplicate ### section(s), "
                  f"saved {saved:,} B{backup_msg}")
        except OSError as exc:
            print(f"[perun] {pslug}: could not write {agents} ({exc})")
            rc = 1
            continue
    return rc


def cmd_secret(args: argparse.Namespace) -> int:
    """Perun's encrypted secret store."""
    action = getattr(args, "action", "list") or "list"
    _ensure()
    pid = _context_project_id(getattr(args, "project", None))

    if action == "status":
        _print(secret_store.unlock_status())
        return 0

    if action == "password":
        pw = getattr(args, "password", None)
        if not pw:
            try:
                pw = crypto.prompt_password()
            except Exception as exc:  # pragma: no cover - no tty
                print(f"[perun] could not read the password ({exc})")
                return 1
        if crypto.persist_password(pw):
            print("[perun] password stored (DPAPI-protected, current user only).")
            return 0
        print("[perun] could not store the password — DPAPI is unavailable here. "
              "Set PERUN_PASSWORD instead.")
        return 1

    if action == "list":
        rows = secret_store.list_secrets(project_id=pid)
        if not rows:
            print("[perun] no secrets stored.")
            return 0
        for r in rows:
            scope_txt = r["scope"]
            if scope_txt == "project":
                scope_txt = f"project:{r['project_id']}"
            print(f"{r['name']}  [{scope_txt}]  {r['hint']}".rstrip())
        return 0

    if action == "get":
        name = getattr(args, "name", "") or ""
        row = secret_store.get_secret(name, project_id=pid)
        if row is None:
            print(f"[perun] no secret named '{name}'.")
            return 1
        if row.get("error"):
            print(f"[perun] {row['error']}")
            return 1
        print(row["value"])
        return 0

    if action == "set":
        name = getattr(args, "name", "") or ""
        value = getattr(args, "value", None)
        if value is None:
            try:
                if not sys.stdin.isatty():
                    value = sys.stdin.read()
            except Exception:
                value = None
        if not value:
            try:
                import getpass

                value = getpass.getpass(f"Value for '{name}': ")
            except Exception:
                value = None
        if not name or not value:
            print("[perun] set needs a name and a value.")
            return 1
        use_scope = (getattr(args, "scope", "auto") or "auto").strip().lower()
        if use_scope == "auto":
            use_scope = "project" if pid else "global"
        if use_scope not in ("global", "project"):
            print("[perun] scope must be one of: auto, global, project")
            return 2
        res = secret_store.set_secret(name, value, scope=use_scope,
                                      project_id=pid,
                                      hint=getattr(args, "hint", "") or "")
        if not res.get("ok"):
            print(f"[perun] could not store the secret: {res.get('reason')}")
            if res.get("hint"):
                print(f"        {res['hint']}")
            return 1
        print(f"[perun] stored '{res['name']}' in {res['scope']} scope.")
        return 0

    if action == "delete":
        name = getattr(args, "name", "") or ""
        removed = secret_store.delete_secret(name, project_id=pid)
        print(f"[perun] deleted '{secret_store.normalize_name(name)}'."
              if removed else f"[perun] no secret named '{name}'.")
        return 0 if removed else 1

    print(f"[perun] unknown secret action: {action}")
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="perun", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="store_true", help="print version and exit")
    sub = parser.add_subparsers(dest="command")

    p_roots = sub.add_parser(
        "project-roots",
        help="Manage explicit project-root mappings for safe cross-project references.",
    )
    p_roots.add_argument("--add", nargs=2, metavar=("NAME", "PATH"),
                         help="Register or override a project root")
    p_roots.add_argument("--remove", metavar="NAME",
                         help="Remove a user-defined project root override")
    p_roots.add_argument("--list", action="store_true",
                         help="List effective project roots")
    p_roots.set_defaults(func=cmd_project_roots)

    p_ctx = sub.add_parser(
        "context",
        help="Perun Context: reference docs, key inventory, sync and drift checks.",
    )
    ctx_sub = p_ctx.add_subparsers(dest="action")

    pc_list = ctx_sub.add_parser("list", help="Show the context key inventory.")
    pc_list.add_argument("--project", help="scope to a project slug or path")

    pc_get = ctx_sub.add_parser("get", help="Fetch one context doc by exact key.")
    pc_get.add_argument("key", help="context key, e.g. handbook.tools")
    pc_get.add_argument("--project", help="scope to a project slug or path")

    pc_search = ctx_sub.add_parser(
        "search", help="Resolve a topic into context docs (key, label or task).")
    pc_search.add_argument("topic", nargs="?", default="",
                           help="key, anchor label, or a description of the task")
    pc_search.add_argument("--project", help="scope to a project slug or path")
    pc_search.add_argument("--k", type=int, default=3, help="max documents (1-8)")

    pc_sync = ctx_sub.add_parser(
        "sync", help="Re-index the handbook and refresh the global AGENTS.md kernel.")
    pc_sync.add_argument("--project", help="scope to a project slug or path")

    pc_map = ctx_sub.add_parser(
        "map", help="Show (or draft) the losslessness map for a project's AGENTS.md.")
    pc_map.add_argument("--project", help="scope to a project slug or path")
    pc_map.add_argument("--write", action="store_true",
                         help="write a draft .perun/context-map.json")

    pc_index = ctx_sub.add_parser(
        "index", help="Index a file as a context doc under a stable key.")
    pc_index.add_argument("file", help="path to the file to index")
    pc_index.add_argument("--key", required=True, help="the context key")
    pc_index.add_argument("--title", default="", help="human-readable title")
    pc_index.add_argument("--summary", default="", help="one-line summary")
    pc_index.add_argument("--scope", default="project",
                          choices=["project", "global"])
    pc_index.add_argument("--project", help="scope to a project slug or path")

    pc_verify = ctx_sub.add_parser(
        "verify", help="Check that kernel, handbook and manifest anchors agree.")
    pc_verify.add_argument("--project", help="scope to a project slug or path")

    pc_stats = ctx_sub.add_parser(
        "stats", help="Ambient-context budget: AGENTS.md sizes and duplication.")
    pc_stats.add_argument("--project", help="scope to a project slug or path")

    pc_dedupe = ctx_sub.add_parser(
        "dedupe", help="Remove byte-identical duplicate ### sections from a project's AGENTS.md.")
    pc_dedupe.add_argument("--project", help="scope to a project slug or path")

    p_ctx.set_defaults(func=cmd_context)

    p_sec = sub.add_parser(
        "secret",
        help="Perun's encrypted secret store: named values, never in a prompt.",
    )
    sec_sub = p_sec.add_subparsers(dest="action")

    ps_list = sec_sub.add_parser("list", help="List secret names (never values).")
    ps_list.add_argument("--project", help="scope to a project slug or path")

    ps_get = sec_sub.add_parser("get", help="Print one secret's value.")
    ps_get.add_argument("name")
    ps_get.add_argument("--project", help="scope to a project slug or path")

    ps_set = sec_sub.add_parser("set", help="Store a secret (encrypted at rest).")
    ps_set.add_argument("name")
    ps_set.add_argument("--value", help="the value; omit to read it from stdin")
    ps_set.add_argument("--hint", default="", help="short non-sensitive description")
    ps_set.add_argument("--scope", default="auto",
                        choices=["auto", "global", "project"])
    ps_set.add_argument("--project", help="scope to a project slug or path")

    ps_del = sec_sub.add_parser("delete", help="Delete a secret.")
    ps_del.add_argument("name")
    ps_del.add_argument("--project", help="scope to a project slug or path")

    ps_pw = sec_sub.add_parser(
        "password", help="Store the master password (DPAPI-protected).")
    ps_pw.add_argument("--password", help="omit to prompt without echo")

    ps_status = sec_sub.add_parser(
        "status", help="Report whether the store can be read and written.")
    ps_status.add_argument("--project", help="scope to a project slug or path")

    p_sec.set_defaults(func=cmd_secret)

    p = sub.add_parser("serve", help="run the HTTP + SSE service and dashboard")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--reload", action="store_true")
    p.add_argument("--bridge", action="store_true", help="also start the Telegram bridge")
    p.add_argument("--open", action="store_true",
                   help="open the dashboard in the browser once it answers")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser(
        "open", help="wait for the dashboard to answer, then open it in the browser")
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--wait", type=float, default=90.0,
                   help="seconds to wait for the dashboard to answer")
    p.add_argument("--no-browser", action="store_true", default=None,
                   help="print the URL instead of opening a browser")
    p.set_defaults(func=cmd_open)

    p = sub.add_parser("stop", help="stop the running Perun server")
    p.add_argument("--timeout", type=float, default=30,
                   help="seconds to wait for graceful shutdown")
    p.add_argument("--force", action="store_true",
                   help="force-kill if graceful shutdown fails")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser(
        "restart",
        help="restart the Perun server, replaying the last recorded launch flags",
    )
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--reload", action="store_true")
    p.add_argument("--bridge", action="store_true", help="also start the Telegram bridge")
    p.add_argument("--open", action="store_true",
                   help="open the dashboard in the browser once it answers")
    p.add_argument("--detach", action="store_true",
                   help="start detached (default since v0.7.9; kept for compatibility)")
    p.add_argument("--foreground", action="store_true",
                   help="run the replacement in this console instead of detaching")
    p.add_argument("--timeout", type=float, default=30,
                   help="seconds to wait for the old server to shut down")
    p.add_argument("--force", action="store_true",
                   help="force-kill the old server if graceful shutdown fails")
    p.set_defaults(func=cmd_restart)

    p = sub.add_parser("bridge", help="run the shared Telegram bridge")
    p.set_defaults(func=cmd_bridge)

    p = sub.add_parser("discover", help="scan roots and register projects")
    p.add_argument("--roots", default=None, help="path-separator (or ';') separated roots")
    p.add_argument("--depth", type=int, default=1)
    p.add_argument("--index", action="store_true", help="index docs of touched projects")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("projects", help="list registered projects")
    p.set_defaults(func=cmd_projects)

    p = sub.add_parser(
        "checks", help="manage operator-declared checks Perun may run unattended")
    checks_sub = p.add_subparsers(dest="checks_action")
    p.set_defaults(func=cmd_checks, checks_action="list", project="")

    cp = checks_sub.add_parser("list", help="list declared checks")
    cp.add_argument("project", nargs="?", default="",
                    help="project slug (omit for every project)")
    cp.set_defaults(func=cmd_checks)

    cp = checks_sub.add_parser(
        "add", help="declare (or replace) a check; a replacement covers the "
                    "whole declaration (command, cwd, timeout, pin and env)")
    cp.add_argument("project")
    cp.add_argument("name", help="lowercase identifier, e.g. check-manifest")
    cp.add_argument("command",
                    help="the command, quoted as one argument; it runs with the "
                         "project root as cwd and a scrubbed environment. It is "
                         "stored in Perun's database and activity log: never put "
                         "a credential in it. Use `--` before a command that "
                         "starts with '-'")
    cp.add_argument("--cwd", default="", help="project-relative working directory")
    cp.add_argument("--timeout", type=int, default=checks.DEFAULT_TIMEOUT,
                    help=f"seconds (default {checks.DEFAULT_TIMEOUT}, "
                         f"max {checks.MAX_TIMEOUT})")
    cp.add_argument("--pin", default="",
                    help="project-relative script whose sha256 must not change")
    cp.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                    help="extra environment variable for this check (repeatable; "
                         "use paths, never secrets)")
    cp.set_defaults(func=cmd_checks)

    cp = checks_sub.add_parser("remove", help="remove a declared check")
    cp.add_argument("project")
    cp.add_argument("name")
    cp.set_defaults(func=cmd_checks)

    cp = checks_sub.add_parser("run", help="run a declared check")
    cp.add_argument("project")
    cp.add_argument("name")
    cp.set_defaults(func=cmd_checks)

    cp = checks_sub.add_parser("history", help="recent check runs")
    cp.add_argument("project")
    cp.add_argument("name", nargs="?", default="")
    cp.add_argument("--limit", type=int, default=20)
    cp.set_defaults(func=cmd_checks)

    p = sub.add_parser(
        "agent-catalog",
        help="adopt and guard third-party OpenCode agents Perun does not install")
    cat_sub = p.add_subparsers(dest="catalog_action")
    p.set_defaults(func=cmd_agent_catalog, catalog_action="status", project="")

    cp = cat_sub.add_parser("status", help="roster agents, custody state and slot budget")
    cp.add_argument("--project", default="", help="project slug (omit for the global scope)")
    cp.add_argument("--json", action="store_true", help="output machine-readable JSON")
    cp.add_argument("--no-measure", action="store_true",
                    help="skip the `opencode debug agents` probe")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("adopt", help="record provenance for agents already installed")
    cp.add_argument("paths", nargs="*", help="specific files (default: every candidate)")
    cp.add_argument("--project", default="", help="project slug (omit for the global scope)")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("limit", help="set the agent ceiling (default 300)")
    cp.add_argument("value", type=int, help="maximum registered agents (1-1000)")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("assign", help="make agents available globally or in a project")
    cp.add_argument("slugs", nargs="+")
    cp.add_argument("--to", required=True, help="global or project:<slug>")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("unassign", help="remove agents from a global/project target")
    cp.add_argument("slugs", nargs="+")
    cp.add_argument("--to", required=True, help="global or project:<slug>")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("available", help="what the pinned roster offers")
    cp.add_argument("--division", default="", help="filter to one division")
    cp.add_argument("--json", action="store_true", help="output machine-readable JSON")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("install", help="install roster agents from the pinned snapshot")
    cp.add_argument("divisions", nargs="*", help="division names (e.g. engineering security)")
    cp.add_argument("--agent", dest="agents", action="append", default=[],
                    help="install one agent slug (repeatable)")
    cp.add_argument("--project", default="", help="install into this project instead of globally")
    cp.add_argument("--limit", type=int, default=0, help="ceiling (default: 300)")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("preflight", help="what a re-run of the upstream installer overwrites")
    cp.add_argument("--project", default="")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("backup", help="copy edited agents before a re-install")
    cp.add_argument("--project", default="")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("accept", help="accept the current content of an edited agent")
    cp.add_argument("path")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("forget", help="stop tracking an agent, leaving the file alone")
    cp.add_argument("path")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("installed", help="list installed roster agents")
    cp.add_argument("--project", default="", help="project slug (omit for the global scope)")
    cp.add_argument("--json", action="store_true", help="output machine-readable JSON")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("remove", help="uninstall a roster agent (backup first)")
    cp.add_argument("path", nargs="?", default="", help="agent file to remove")
    cp.add_argument("--division", default="", help="remove every agent of a division")
    cp.add_argument("--project", default="", help="project slug (omit for the global scope)")
    cp.add_argument("--no-backup", action="store_true", help="skip the backup copy")
    cp.add_argument("--dry-run", action="store_true", help="list what would be removed")
    cp.add_argument("--yes", action="store_true",
                    help="confirm removing a whole division")
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("promote", help="make an adopted subagent selectable as a primary")
    cp.add_argument("path")
    cp.add_argument("--mode", default="all", choices=["all", "primary", "subagent"])
    cp.set_defaults(func=cmd_agent_catalog)

    cp = cat_sub.add_parser("team", help="a curated --agents-file list under the ceiling")
    cp.add_argument("divisions", nargs="*", help="division names (default: all)")
    cp.add_argument("--limit", type=int, default=0, help="ceiling (default: 300)")
    cp.add_argument("--out", default="", help="write to a file instead of stdout")
    cp.set_defaults(func=cmd_agent_catalog)

    p = sub.add_parser("add", help="register a project")
    p.add_argument("name")
    p.add_argument("path")
    p.add_argument("--model", default="")
    p.add_argument("--agent", default="")
    p.add_argument("--agent-models", default="",
                   help="JSON object of agent id → model id (e.g. '{\"plan\":\"p/m\",\"build\":\"p/b\"}')")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("status", help="show Perun status")
    p.add_argument("--json", action="store_true", help="output machine-readable JSON")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("encrypt-config",
                       help="encrypt sensitive values in config.json (requires PERUN_PASSWORD)")
    p.add_argument("--password", default=None, help="password for encryption")
    p.set_defaults(func=cmd_encrypt_config)

    p = sub.add_parser("global-instructions",
                       help="show or set global Markdown instruction files")
    p.add_argument("text", nargs="?", default=None,
                   help="new instructions written to custom.md (omit to list files)")
    p.add_argument("--clear", action="store_true",
                   help="delete all custom instruction files and re-seed the default block")
    p.set_defaults(func=cmd_global_instructions)

    p = sub.add_parser("remember", help="store a fact in unified memory")
    p.add_argument("text")
    p.add_argument("--project", default=None)
    p.add_argument("--global", dest="global_scope", action="store_true")
    p.add_argument("--topic", default="general")
    p.add_argument("--kind", default="note",
                   help="rule|decision|note|log (rule/decision are prefetch candidates)")
    p.add_argument("--valid-to", default="",
                   help="ISO-8601 expiry after which the fact is invisible")
    p.set_defaults(func=cmd_remember)

    p = sub.add_parser("forget", help="delete a fact by id")
    p.add_argument("fact_id", type=int)
    p.set_defaults(func=cmd_forget)

    p = sub.add_parser("supersede", help="replace a fact by id")
    p.add_argument("fact_id", type=int)
    p.add_argument("text")
    p.add_argument("--topic", default="general")
    p.add_argument("--kind", default="")
    p.add_argument("--valid-to", default="")
    p.set_defaults(func=cmd_supersede)

    mem = sub.add_parser("memory", help="inspect and maintain unified memory")
    mem_sub = mem.add_subparsers(dest="memory_action")

    mp = mem_sub.add_parser("stats", help="memory usage statistics")
    mp.add_argument("--project", default=None, help="project slug")
    mp.add_argument("--json", action="store_true", help="output raw JSON")
    mp.set_defaults(func=cmd_memory_stats)

    mp = mem_sub.add_parser("list", help="list recent facts")
    mp.add_argument("--project", default=None, help="project slug")
    mp.add_argument("--kind", default="", help="filter by kind (rule/decision/note/log/transcript)")
    mp.add_argument("--limit", type=int, default=30)
    mp.add_argument("--json", action="store_true", help="output raw JSON")
    mp.set_defaults(func=cmd_memory_list)

    mp = mem_sub.add_parser("repair", help="re-embed facts/chunks missing embeddings")
    mp.add_argument("--limit", type=int, default=500, help="max items to process")
    mp.set_defaults(func=cmd_memory_repair)

    p = sub.add_parser("recall", help="search unified memory")
    p.add_argument("query")
    p.add_argument("--project", default=None)
    p.add_argument("--k", type=int, default=6)
    p.add_argument("--all", action="store_true", help="search every project")
    p.set_defaults(func=cmd_recall)

    p = sub.add_parser("index", help="index project docs")
    p.add_argument("slug", nargs="?", default=None)
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("run", help="start an OpenCode session for a project")
    p.add_argument("slug", help="project slug")
    p.add_argument("prompt", nargs="?", default="",
                   help="initial prompt (optional; a starter prompt is used if omitted)")
    p.add_argument("--model", default="")
    p.add_argument("--agent", default="")
    p.add_argument("--title", default="",
                   help="session title (default: Perun · project · run id)")
    p.add_argument("--wait", action="store_true",
                   help="wait for the run to finish and print the reply")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("import-legacy-memory",
                       help="migrate ~/.config/opencode/memory.db into Perun")
    p.add_argument("--path", default=None)
    p.set_defaults(func=cmd_import_legacy)

    p = sub.add_parser("backfill-docs",
                       help="create missing scaffold docs/manifest for project(s)")
    p.add_argument("slug", nargs="?", default=None,
                   help="project slug (defaults to current directory's project)")
    p.add_argument("--all", action="store_true",
                   help="backfill every registered project")
    p.set_defaults(func=cmd_backfill_docs)

    p = sub.add_parser("validate-docs",
                       help="check perun.md manifests for stale docs/anchors")
    p.add_argument("slug", nargs="?", default=None,
                   help="project slug (defaults to current directory's project)")
    p.add_argument("--all", action="store_true",
                   help="validate every registered project")
    p.set_defaults(func=cmd_validate_docs)

    p_docs = sub.add_parser("docs", help="Documentation audits and maintenance.")
    docs_sub = p_docs.add_subparsers(dest="docs_action")
    p_audit = docs_sub.add_parser(
        "audit", help="Audit docs/CODEMAP.md traceability (files, identifiers, version)")
    p_audit.add_argument("slug", nargs="?", default=None,
                         help="project slug (defaults to current directory's project)")
    p_audit.add_argument("--all", action="store_true",
                         help="audit every registered project")
    p_docs.set_defaults(func=cmd_docs_audit)

    p = sub.add_parser("refresh-deps",
                       help="parse dependency files and store them as memory facts")
    p.add_argument("slug", nargs="?", default=None,
                   help="project slug (defaults to current directory's project)")
    p.add_argument("--all", action="store_true",
                   help="refresh dependencies for every registered project")
    p.set_defaults(func=cmd_refresh_deps)

    p = sub.add_parser("dependencies",
                       help="show a project's cross-project dependency graph")
    p.add_argument("slug", help="project slug or path")
    p.add_argument("--impact", action="store_true",
                   help="show impacted dependents instead of the raw graph")
    p.add_argument("--json", action="store_true", help="output machine-readable JSON")
    p.set_defaults(func=cmd_dependencies)

    p = sub.add_parser("deploy-plan",
                       help="build an ordered deploy checklist for a changed project")
    p.add_argument("slug", help="project slug or path")
    p.add_argument("--changed", nargs="*", metavar="FILE",
                   help="changed files that triggered the deploy plan")
    p.add_argument("--include-auto", action="store_true",
                   help="include auto-deploy dependencies in the checklist")
    p.add_argument("--json", action="store_true", help="output machine-readable JSON")
    p.set_defaults(func=cmd_deploy_plan)

    p = sub.add_parser("install", help="install Perun globally into OpenCode")
    p.add_argument("--uninstall", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-index", action="store_true")
    p.add_argument("--machine", action="store_true",
                   help="full machine setup: prerequisites, dependencies, and the global "
                        "OpenCode install (the PerunBridge logon task is opt-in via --task)")
    p.add_argument("--skip-deps", action="store_true",
                   help="with --machine: do not pip install requirements.txt")
    p.add_argument("--skip-global", action="store_true",
                   help="with --machine: do not touch the global OpenCode config")
    p.add_argument("--skip-task", action="store_true",
                   help="with --machine: do not register the PerunBridge task (default; kept for compatibility)")
    p.add_argument("--task", action="store_true",
                   help="with --machine: register the PerunBridge logon task (auto-start at logon)")
    p.add_argument("--skip-vscode", action="store_true",
                   help="do not install the Perun companion into VS Code "
                        "(it is skipped automatically when VS Code is absent)")
    p.add_argument("--no-vscode-download", action="store_true",
                   help="install a local VSIX only, never download one from "
                        "the GitHub release")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("mcp", help="run the Perun MCP server (stdio)")
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser(
        "mcp-health",
        help="diagnose the Perun MCP connection, and repair it with --fix",
        description="Report the state OpenCode has for the Perun MCP server, "
                    "the measured cost of its last start, and -- with --fix -- "
                    "disconnect and reconnect it (the only way out of a "
                    "connection wedged in 'pending').")
    p.add_argument("--server", default="perun",
                   help="MCP server name as configured in OpenCode (default: perun)")
    p.add_argument("--directory", default="",
                   help="OpenCode location to inspect (default: the current directory)")
    p.add_argument("--all", action="store_true",
                   help="every location the service knows and every registered "
                        "project (one MCP connection per directory)")
    p.add_argument("--fix", action="store_true",
                   help="disconnect and reconnect the server when it is not connected")
    p.add_argument("--selftest", action="store_true",
                   help="also start the server as a client would and time the handshake")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_mcp_health)

    p = sub.add_parser("proposals-mcp", help="run the Perun proposals coordination MCP server (stdio)")
    p.set_defaults(func=cmd_proposals_mcp)

    p_up = sub.add_parser("update", help="check for and apply Perun updates from GitHub")
    up_sub = p_up.add_subparsers(dest="action")
    pu_check = up_sub.add_parser("check", help="check for a newer release")
    pu_check.add_argument("--refresh", action="store_true")
    pu_apply = up_sub.add_parser("apply", help="download and apply the update")
    pu_apply.add_argument("--force", action="store_true")
    pu_apply.add_argument("--no-restart", action="store_true")
    pu_runner = up_sub.add_parser("runner", help="internal runner")
    pu_runner.add_argument("--plan", required=True)
    pu_status = up_sub.add_parser("status", help="update job status")
    pu_dismiss = up_sub.add_parser("dismiss", help="dismiss finished update job")
    p_up.set_defaults(func=cmd_update)

    return parser



def cmd_update(args):
    action = getattr(args, 'action', None) or 'check'
    if action == 'check':
        data = __import__('perun.updater', fromlist=['check']).check(refresh=getattr(args,'refresh',False))
        import json
        print(json.dumps(data, indent=2, default=str))
        return 0 if data.get('ok') else 1
    if action == 'apply':
        try:
            from perun import updater
            res = updater.apply(confirm=True, force=getattr(args,'force',False), restart=not getattr(args,'no_restart',False))
        except Exception as exc:
            import json
            print(json.dumps({'ok':False,'error':str(exc)}))
            return 1
        import json
        print(json.dumps(res, indent=2, default=str))
        return 0
    if action == 'status':
        from perun import updater
        import json
        print(json.dumps(updater.status(), indent=2, default=str))
        return 0
    if action == 'dismiss':
        try:
            from perun import updater
            import json
            print(json.dumps(updater.dismiss(), indent=2, default=str))
            return 0
        except Exception as exc:
            import json
            print(json.dumps({'ok':False,'error':str(exc)}))
            return 1
    if action == 'runner':
        from perun import updater
        return updater.run_runner(getattr(args,'plan'))
    print('[perun] unknown update action: ' + str(action))
    return 2


def cmd_project_roots(args) -> int:
    """List, add, or remove project-root mappings."""
    if args.add:
        name, path = args.add
        project_roots.add_root(name, path)
        print(f"Registered root: {name} -> {project_roots.get_root(name)}")
        return 0
    if args.remove:
        project_roots.remove_root(args.remove)
        print(f"Removed override: {args.remove}")
        return 0
    roots = project_roots.list_roots()
    print("Effective project roots:")
    for name, path in sorted(roots.items()):
        print(f"  {name}: {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "version", False):
        from . import __version__
        print(f"perun {__version__}")
        return 0
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
