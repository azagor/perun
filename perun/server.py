"""Perun HTTP service — REST API + Server-Sent Events + the web dashboard.

One process exposes:

* ``/api/*``      — JSON API consumed by the dashboard (and any script).
* ``/api/*/stream`` — SSE streams of live agent output / activity.
* ``/``           — the static single-page dashboard in ``web/``.

Sync endpoints are declared as ``def`` so FastAPI runs them in its thread pool;
the agent orchestrator is blocking by design and this keeps the event loop
free. SSE endpoints are ``async`` and pump the blocking event bus through a
background thread, so slow clients never stall a run.
"""

from __future__ import annotations

import asyncio
import getpass
import hmac
import ipaddress
import json
import logging
import os
import queue
import re
import shlex
import sys
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Iterator
from urllib.parse import quote, urlsplit

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

from . import (__version__, action_proposals, attachments, checks, config, context, control,
               context_governor, coroutines, db, dictation, discovery, git, local_llm,
               manifest, memory, model_manager, projects, providers, registry,
               scaffold, shared_projects, shared_project_sync, vscode_bridge,
               vscode_workspace)
from . import orchestrator
from .perunchat_bridge import attach as _attach_perunchat_bridge
from .perunchat_bridge import get_bridge as _get_perunchat_bridge
from .perunchat_bridge import ensure_perunchat_agent as _ensure_perunchat_agent
from . import shared_agent as _shared_agent

STARTED_AT = time.time()

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

SETTINGS = config.Settings.load()
ORCH = orchestrator.Orchestrator(SETTINGS)
PERUNCHAT_BRIDGE = _attach_perunchat_bridge(ORCH)
COROUTINES = coroutines.Scheduler(ORCH, SETTINGS)
# FastAPI runs these sync endpoints in the thread pool. Serialize the
# check-then-start in a manual run, so two dashboard clicks cannot start two
# overlapping runs for one job.
_COROUTINE_RUN_LOCK = threading.Lock()

logger = logging.getLogger("perun.server")


def _approver_identity() -> str:
    """Return the human-readable identity of the local operator.

    Uses the configured ``perun_owner_name`` if set, otherwise the OS login
    name, with a final fallback to ``"owner"``.
    """
    name = getattr(SETTINGS, "perun_owner_name", "").strip()
    if name:
        return name
    try:
        return getpass.getuser()
    except Exception:  # pragma: no cover - unusual environments
        return "owner"


def _control_project() -> dict[str, Any]:
    """Return the control-plane project, ensuring it exists (idempotent).

    The control plane is the self-registered Perun repo — the agent you talk to
    when no project is selected (see :mod:`perun.control`). Creating it lazily
    keeps the dashboard usable on a machine with zero user projects.
    """
    try:
        return control.ensure()
    except Exception:  # pragma: no cover - best-effort
        return {}


def _control_slug() -> str:
    return _control_project().get("slug", "")


_REEMBED_INITIAL_DELAY_SECONDS = 5.0
_REEMBED_INTERVAL_SECONDS = 60.0


def _start_reembed_thread() -> threading.Event | None:
    """Background repair of facts/doc chunks whose embeddings are missing/stale."""
    # Tests frequently recreate the DB mid-run; a background thread that touches
    # the same store would be a source of races, so stay idle under pytest.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    stop = threading.Event()
    def _loop() -> None:
        delay = _REEMBED_INITIAL_DELAY_SECONDS
        next_prune = 0.0
        while not stop.wait(delay):
            # Daily retention sweep for routing telemetry (idempotent; the
            # startup pass covers a restart before the first interval).
            if time.time() >= next_prune:
                try:
                    registry.prune_activity()
                except Exception:  # pragma: no cover - best effort
                    pass
                next_prune = time.time() + 86_400
            try:
                res = memory.reembed_missing(limit=32)
                try:
                    if res and not res.get("ok") and res.get("error"):
                        import logging

                        logging.getLogger(__name__).warning("reembed_missing failed: %s", res.get("error"))
                except Exception:
                    pass
            except Exception as exc:  # pragma: no cover - best effort
                try:
                    import logging

                    logging.getLogger(__name__).warning("reembed_missing exception: %s", exc)
                except Exception:
                    pass
            try:
                context.reembed_missing(limit=32)
            except Exception:  # pragma: no cover - best effort
                pass
            delay = _REEMBED_INTERVAL_SECONDS
    t = threading.Thread(target=_loop, daemon=True, name="perun-reembed")
    t.start()
    return stop


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    db.init_db()
    config.ensure_dirs()
    _control_project()
    # Repair installs from older builds that re-registered the hidden control
    # path as a second, visible project. One sweep per server start is enough;
    # control.ensure() also runs on each health poll and must stay cheap.
    try:
        project = registry.get_project_by_path(str(config.REPO_ROOT))
        if project:
            discovery.hide_control_duplicates(project)
    except Exception:  # pragma: no cover - repair is best effort
        logger.debug("control-duplicate sweep failed", exc_info=True)
    try:
        # The private companion repo is owner-only content, not a user project.
        discovery.hide_internal_companion()
    except Exception:  # pragma: no cover - repair is best effort
        logger.debug("internal-companion sweep failed", exc_info=True)
    # Seed the default global guidance file once on startup.
    orchestrator._seed_default_instructions()
    # Runs are durable: a prompt admitted to an OpenCode session keeps running
    # in the service even if Perun restarts. Adopt what survived instead of
    # blindly marking everything interrupted; only runs that never reached the
    # session (or expired) are closed, and the periodic reconciler retries while
    # the service is coming up.
    try:
        recovered = ORCH.reconcile_startup()
        if recovered["resumed"] or recovered["interrupted"]:
            logging.getLogger("perun.server").info(
                "run recovery: %d resumed, %d interrupted",
                len(recovered["resumed"]), len(recovered["interrupted"]))
        ORCH.reconcile_runs()
    except Exception:  # pragma: no cover - startup must not depend on this
        logging.getLogger("perun.server").exception("could not reconcile runs")
    # Coroutines: normalise schedules after the run pipeline has settled, then
    # start the single scheduler thread. A failure here must not prevent the
    # dashboard/API from serving.
    try:
        COROUTINES.reconcile_startup()
    except Exception:  # pragma: no cover - best effort
        logging.getLogger("perun.server").exception(
            "could not reconcile coroutines")
    reconcile_stop = threading.Event()

    def _reconcile_loop() -> None:
        while not reconcile_stop.wait(15.0):
            try:
                ORCH.reconcile_runs()
            except Exception:  # pragma: no cover - keep the loop alive
                logging.getLogger("perun.server").debug(
                    "run reconcile failed", exc_info=True)
            # Boundary compaction for long sessions (opt-in, rate-limited).
            try:
                context_governor.tick(SETTINGS)
            except Exception:  # pragma: no cover - never break reconcile
                logging.getLogger("perun.server").debug(
                    "context governor tick failed", exc_info=True)

    threading.Thread(target=_reconcile_loop, daemon=True,
                     name="perun-run-reconcile").start()
    # A proposal whose run was just marked interrupted can never finish; leaving
    # it in "executing" would make it permanently un-actionable. Mark it failed
    # now and notify its project room once the bridge is up.
    try:
        recovered_proposals = action_proposals.reconcile_interrupted()
    except Exception:  # pragma: no cover - startup must not depend on this
        logging.getLogger("perun.server").exception(
            "Could not reconcile interrupted action proposals"
        )
        recovered_proposals = []
    if SETTINGS.auto_discover_on_start:
        try:
            discovery.discover_and_sync(SETTINGS.roots, max_depth=1)
        except Exception:  # pragma: no cover - discovery is best-effort
            pass
    # Retry shared-project chat deletions that failed while the gateway was offline.
    try:
        shared_project_sync.retry_pending_room_deletions()
    except Exception:  # pragma: no cover - best-effort retry
        pass
    # Drop routing telemetry older than the retention window (shadow mode writes
    # one row per inbound message). Best-effort: never block startup.
    try:
        registry.prune_activity()
    except Exception:  # pragma: no cover - startup must not depend on this
        logging.getLogger("perun.server").debug(
            "could not prune routing telemetry", exc_info=True
        )
    # Operator inbox: expire overdue items and drop old closed ones. Open items
    # are never pruned — they are still waiting on a human.
    try:
        registry.expire_attention()
        registry.prune_attention()
    except Exception:  # pragma: no cover - startup must not depend on this
        logging.getLogger("perun.server").debug(
            "could not prune operator inbox", exc_info=True
        )
    # Start a background thread that repairs embeddings written while Ollama
    # was down. It is daemonic and signalled on shutdown.
    reembed_stop = _start_reembed_thread()

    # Capture usage for sessions that finished while the service was down. The
    # method is documented and idempotent (it skips a session that already has a
    # snapshot) but was never called from anywhere.
    def _backfill_usage() -> None:
        try:
            ORCH.backfill_usage(hours=24)
        except Exception:  # pragma: no cover - telemetry is best effort
            logging.getLogger("perun.server").debug(
                "usage backfill failed", exc_info=True
            )

    threading.Thread(target=_backfill_usage, name="perun-usage-backfill",
                     daemon=True).start()
    # Start the coroutine scheduler before the bridge: the bridge publishes
    # room events into the durable inbox the scheduler drains.
    try:
        COROUTINES.start()
    except Exception:  # pragma: no cover - a scheduler failure must not stop serve
        logging.getLogger("perun.server").exception("could not start coroutines")
    # Start the autonomous PerunChat agent bridge when a key is configured.
    if PERUNCHAT_BRIDGE is not None:
        PERUNCHAT_BRIDGE.start()
        if recovered_proposals:
            _post_recovered_digests(recovered_proposals)
    # VS Code companion: subscribe to the same OpenCode event stream the
    # attention watcher uses, so agent edits reach a linked editor live.
    try:
        vscode_bridge.BRIDGE.start()
    except Exception:  # pragma: no cover - an editor integration must not stop serve
        logging.getLogger("perun.server").exception("could not start the vscode bridge")
    try:
        yield
    finally:
        reconcile_stop.set()
        if reembed_stop is not None:
            reembed_stop.set()
        try:
            vscode_bridge.BRIDGE.stop()
        except Exception:  # pragma: no cover - best effort
            pass
        try:
            COROUTINES.stop()
        except Exception:  # pragma: no cover - best effort
            pass
        if PERUNCHAT_BRIDGE is not None:
            PERUNCHAT_BRIDGE.stop()
    # Shutdown: stop the agent runs Perun itself started. Tracked TUI terminals
    # are **not** killed: they belong to the user and must survive a restart
    # (their runs are standalone, see orchestrator.reconcile_startup). Run the
    # blocking cleanup in a thread so the event loop is not stalled.
    def _shutdown_sync() -> None:
        _shutdown_runs(ORCH)
    try:
        await asyncio.to_thread(_shutdown_sync)
    except Exception:  # pragma: no cover - best effort
        pass


def _shutdown_runs(orch: Any) -> None:
    """Cancel the agent runs Perun owns; never touch user TUI terminals.

    Tracked terminals are external, user-owned sessions: killing them on shutdown
    is what made a restart close the operator's OpenCode windows. Their runs are
    standalone and survive (see ``orchestrator.reconcile_startup``).
    """
    try:
        for uid in orch.active():
            orch.cancel(uid)
    except Exception:  # pragma: no cover - best effort
        pass


def _post_proposal_started(project: dict[str, Any], proposal: dict[str, Any]) -> None:
    """Post a lightweight "execution started" notice to the bound project chat."""
    chat = registry.get_project_chat(project["id"])
    if not chat or not chat.get("room_id") or not PERUNCHAT_BRIDGE:
        return
    try:
        summary = " ".join(str(proposal.get("intent") or "").split())[:120]
        targets = ", ".join(str(t) for t in (proposal.get("targets") or []))[:80]
        if targets:
            summary += f" -> {targets}"
        text = f"[Proposal {proposal['id']} is now executing: {summary}]"
        redact = getattr(PERUNCHAT_BRIDGE, "_redact_internal_info", None)
        if callable(redact):
            text = redact(text, chat["room_id"])
        PERUNCHAT_BRIDGE.post_to_room(chat["room_id"], text)
    except Exception:  # pragma: no cover - best-effort notification
        pass


def _post_proposal_rejected(
    project: dict[str, Any], proposal: dict[str, Any], reason: str = "",
    *, verb: str = "rejected",
) -> None:
    """Post a rejection/withdrawal notice to the bound project chat."""
    chat = registry.get_project_chat(project["id"])
    if not chat or not chat.get("room_id") or not PERUNCHAT_BRIDGE:
        return
    try:
        summary = " ".join(str(proposal.get("intent") or "").split())[:120]
        targets = ", ".join(str(t) for t in (proposal.get("targets") or []))[:80]
        if targets:
            summary += f" -> {targets}"
        text = f"[Proposal {proposal['id']} {verb}: {summary}]"
        if reason:
            text += f" Reason: {reason}"
        redact = getattr(PERUNCHAT_BRIDGE, "_redact_internal_info", None)
        if callable(redact):
            text = redact(text, chat["room_id"])
        PERUNCHAT_BRIDGE.post_to_room(chat["room_id"], text)
    except Exception:  # pragma: no cover - best-effort notification
        pass


def _post_proposal_digest(project: dict[str, Any], proposal: dict[str, Any]) -> None:
    """Post a compact State Digest for *proposal* to its bound project chat."""
    chat = registry.get_project_chat(project["id"])
    if not chat or not chat.get("room_id") or not PERUNCHAT_BRIDGE:
        return
    try:
        digest = action_proposals.state_digest(proposal, project)
        text = json.dumps(digest, ensure_ascii=False)
        # The digest leaves the process on the project chat. Redact local paths
        # and credential-shaped strings even though project participants are
        # trusted; a run's output may echo something it should not have seen.
        redact = getattr(PERUNCHAT_BRIDGE, "_redact_internal_info", None)
        if callable(redact):
            text = redact(text, chat["room_id"])
        PERUNCHAT_BRIDGE.post_to_room(
            chat["room_id"],
            text,
            content_type="application/perun-state-digest",
        )
    except Exception:  # pragma: no cover - best-effort digest post
        pass


def _on_proposal_completed(project: dict[str, Any], proposal: dict[str, Any]) -> None:
    """Callback after a shared-project proposal finishes.

    Posts the State Digest to the project chat and refreshes the project's
    manifest + docs so agents in the chat immediately see the latest
    dependencies and documentation.
    """
    _post_proposal_digest(project, proposal)
    try:
        snap = projects.sync_manifest(project, sync_chat=True)
        if snap.get("found"):
            memory.index_project_docs(project["id"])
    except Exception:
        logging.getLogger("perun.server").exception(
            "Could not refresh project docs after proposal %s", proposal.get("id")
        )


def _post_recovered_digests(recovered: list[dict[str, Any]]) -> None:
    """Wait briefly for the bridge socket, then report interrupted proposals.

    The bridge connects asynchronously, so posting immediately after ``start()``
    would silently drop the digest. This is a daemon best-effort notifier, never
    a startup dependency.
    """
    def _work() -> None:
        for _ in range(60):  # up to 30 s
            if getattr(PERUNCHAT_BRIDGE, "_ws", None):
                break
            time.sleep(0.5)
        for proposal in recovered:
            project = registry.get_project(proposal["project_id"])
            if project:
                _post_proposal_digest(project, proposal)

    threading.Thread(target=_work, name="proposal-recovery-digest", daemon=True).start()


app = FastAPI(title="Perun", version=__version__, docs_url="/api/docs",
              openapi_url="/api/openapi.json", lifespan=lifespan)


# --------------------------------------------------------------------------- #
# Same-origin / anti-DNS-rebinding guard
#
# The dashboard is an intentionally local, unauthenticated API. The two realistic
# remote attack paths are:
#
#   * CSRF — a website the user visits silently POSTs to http://127.0.0.1:<port>.
#   * DNS rebinding — an attacker's domain resolves to 127.0.0.1, so the browser
#     treats their page as "same origin" with Perun and grants full API access
#     (including starting agent runs via ``POST /api/runs``).
#
# Both are defeated by requiring the ``Host`` header to address this machine and,
# when a browser sends ``Origin``, requiring it to match too. Loopback is always
# accepted; a deliberately non-loopback bind (a concrete address or a wildcard)
# is also accepted so the operator can expose it on a trusted network.
# --------------------------------------------------------------------------- #
_API_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_LOOPBACK_NAMES = {"127.0.0.1", "localhost", "::1"}
# Longest accepted instruction filename (the OS would otherwise raise OSError).
MAX_INSTRUCTION_FILENAME = 120
_WILDCARD_BINDS = {"", "*", "0.0.0.0", "::", "[::]"}


def _bearer(header: str) -> str:
    value = (header or "").strip()
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return value


def _token_ok(request: Request) -> bool:
    """Validate the local API token for a state-changing request.

    Reads the token from disk on every call so the dashboard (which gets it
    injected into ``index.html``) and CLIs that read the file always agree, even
    when another Perun process created it first.
    """
    expected = config.api_token()
    if not expected:
        return True
    supplied = (request.headers.get("x-perun-token")
                or _bearer(request.headers.get("authorization", "")))
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _hostname(value: str) -> str:
    """Return the bare hostname from a ``Host`` header or an ``Origin`` URL."""
    v = (value or "").strip()
    if not v:
        return ""
    if "//" in v:
        v = urlsplit(v).netloc
    if v.startswith("["):            # [::1]:8760
        return v[1:].split("]", 1)[0].lower()
    if v.count(":") == 1:            # host:port
        return v.rsplit(":", 1)[0].lower()
    return v.lower()


def _host_allowed(host_header: str) -> bool:
    host = _hostname(host_header)
    if not host:
        return False
    if host in _LOOPBACK_NAMES:
        return True
    configured = (SETTINGS.host or "").strip().lower()
    if configured in _WILDCARD_BINDS:
        return True                  # operator explicitly bound all interfaces
    return host == _hostname(SETTINGS.host)


def _split_host_port(value: str) -> tuple[str, int]:
    """Return ``(host, port)`` from a ``Host`` header or an ``Origin`` URL.

    Handles IPv6 brackets and default/omitted ports. Used by the origin guard
    so loopback aliases are allowed only when the port matches exactly.
    """
    v = (value or "").strip()
    if not v:
        return "", 0
    if "//" in v:
        v = urlsplit(v).netloc
    if v.startswith("["):
        host = v[1:].split("]", 1)[0].lower()
        rest = v.split("]", 1)[1]
        port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else 0
        return host, port
    if v.count(":") == 1:
        host, port_str = v.rsplit(":", 1)
        port = int(port_str) if port_str.isdigit() else 0
        return host.lower(), port
    return v.lower(), 0


def _origin_parts(origin: str) -> tuple[str, str, int]:
    """Return ``(scheme, host, effective_port)`` for an ``Origin`` value.

    A URL with no explicit port uses the scheme's default (80 for http, 443 for
    https) — comparing only "both sides have a port" let
    ``Origin: http://localhost`` (port 0) pass for ``Host: localhost:8760``.
    """
    scheme = (urlsplit(origin).scheme or "").lower()
    host, port = _split_host_port(origin)
    if not port:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def _origin_ok(origin: str, host_header: str, request_scheme: str = "http") -> bool:
    """True when a browser ``Origin`` matches the request host + port + scheme."""
    o_scheme, o_host, o_port = _origin_parts(origin)
    h_host, h_port = _split_host_port(host_header)
    if not o_host:
        return False
    # The Origin's scheme must be the scheme this request arrived over: an
    # ``https`` origin can never be a page served by the plain-HTTP dashboard.
    if o_scheme and o_scheme != (request_scheme or "http").lower():
        return False
    # A Host header without an explicit port is the server's own configured port.
    if not h_port:
        h_port = int(SETTINGS.port or 80)
    if o_port != h_port:
        return False
    if o_host == h_host:
        return True
    # Allow loopback aliases (127.0.0.1 / localhost / ::1) only when ports match.
    if o_host in _LOOPBACK_NAMES and h_host in _LOOPBACK_NAMES:
        return True
    return False


def _perunchat_connect_origin() -> str:
    """Return the configured PerunChat gateway origin for connect-src CSP.

    The dashboard opens a WebSocket directly to the gateway, so the CSP must
    allow that origin. Derives the origin from the configured WS endpoint.
    """
    endpoint = SETTINGS.perunchat()[1] or "wss://peruninthemachine.com/v1/chat/ws"
    try:
        from urllib.parse import urlparse

        parsed = urlparse(endpoint)
        if parsed.scheme and parsed.hostname:
            if parsed.port:
                return f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
            return f"{parsed.scheme}://{parsed.hostname}"
    except Exception:
        pass
    return "wss://peruninthemachine.com"


@app.middleware("http")
async def _origin_guard(request: Request, call_next):
    embed_ok = False
    if request.method == "GET" and request.url.path == "/":
        embed_ok = vscode_bridge.BRIDGE.redeem_embed_ticket(
            request.query_params.get("embed", ""))
    if request.url.path.startswith("/api/"):
        host_header = request.headers.get("host", "")
        if not _host_allowed(host_header):
            return JSONResponse(
                {"detail": "blocked: unexpected Host header (possible DNS rebinding)"},
                status_code=403)
        origin = request.headers.get("origin")
        if origin and not _origin_ok(origin, host_header, request.url.scheme):
            return JSONResponse(
                {"detail": "blocked: cross-origin request"},
                status_code=403)
        # State-changing calls need the local API token. The Origin check above
        # only stops a *browser* on another site; any local process (curl, a
        # script, another agent) sends no Origin at all, so without a token it
        # could drive `POST /api/run-in-terminal` or start agent runs.
        if request.method not in _API_SAFE_METHODS and not _token_ok(request):
            return JSONResponse(
                {"detail": "invalid or missing API token "
                           "(send X-Perun-Token; see <PERUN_HOME>/api-token)"},
                status_code=401)
    response = await call_next(request)
    # Harden the dashboard with baseline security headers.
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Allow the configured PerunChat gateway origin for WebSocket connections.
    pc_origin = _perunchat_connect_origin()
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        f"connect-src 'self' {pc_origin}; "
        "img-src 'self' data:; "
        "font-src 'self';"
    )
    if embed_ok:
        # A one-shot, token-issued ticket from the VS Code companion. The iframe
        # itself is served from loopback, so its API calls stay same-origin.
        if "x-frame-options" in response.headers:
            del response.headers["x-frame-options"]
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            f"connect-src 'self' {pc_origin}; "
            "img-src 'self' data:; "
            "font-src 'self'; "
            # The ticket is the gate; a webview origin is not always a stable
            # scheme source across VS Code versions.
            "frame-ancestors *;"
        )
    return response


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _project_or_404(slug: str) -> dict[str, Any]:
    project = registry.get_project(slug)
    if not project:
        raise HTTPException(status_code=404, detail=f"no such project: {slug}")
    return project


def _resolve_project(ref: str | int | None) -> dict[str, Any] | None:
    """Resolve a project reference, treating blank/absent as "no project".

    A *non-empty* reference that matches nothing is a client error rather than
    "global scope": a typo'd slug used to write a project fact into every
    project's memory (or prune all of them).
    """
    if ref is None:
        return None
    if isinstance(ref, str) and not ref.strip():
        return None
    project = registry.get_project(ref)
    if not project:
        raise HTTPException(status_code=404, detail=f"no such project: {ref}")
    return project


def _str_field(payload: dict[str, Any], key: str, default: str = "") -> str:
    """Return a string body field, rejecting wrong JSON types with **400**.

    ``payload.get(key) or ""`` silently passes an int/bool/list through to code
    that calls ``.strip()``/``Path()`` on it, turning a bad request into a 500.
    """
    value = payload.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise HTTPException(
            status_code=400, detail=f"{key} must be a string")
    return value


def _ok(**kw: Any) -> dict[str, Any]:
    return {"ok": True, **kw}


def _normalize_instruction_filename(filename: str) -> str:
    """Validate and normalize an instruction filename.

    Rejects path separators, parent-directory references, NUL bytes, over-long
    names, and empty names; ensures the file has a ``.md`` suffix. All of these
    would otherwise surface as a 500 from the filesystem layer.
    """
    filename = (filename or "").strip()
    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")
    if ".." in filename or "/" in filename or "\\" in filename or "\x00" in filename:
        raise HTTPException(status_code=400, detail="invalid filename")
    if not filename.lower().endswith(".md"):
        filename += ".md"
    if len(filename) > MAX_INSTRUCTION_FILENAME:
        raise HTTPException(
            status_code=400,
            detail=f"filename is too long (max {MAX_INSTRUCTION_FILENAME} characters)")
    return filename


def _project_instruction_path(project: dict[str, Any], filename: str) -> Path:
    """Return the validated path for a project-local instruction file."""
    filename = _normalize_instruction_filename(filename)
    root = Path(project["path"]).resolve()
    path = (root / orchestrator.PROJECT_INSTRUCTIONS_DIR / filename).resolve()
    try:
        if not path.is_relative_to(root):
            raise ValueError("path escapes project root")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="instruction file must be inside the project") from exc
    return path


def _clamp(value: Any, min_val: int, max_val: int, name: str) -> int:
    """Validate and clamp an integer query/body parameter."""
    try:
        v = int(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{name} must be an integer") from exc
    if v < min_val:
        raise HTTPException(status_code=400, detail=f"{name} must be at least {min_val}")
    if v > max_val:
        raise HTTPException(status_code=400, detail=f"{name} must be at most {max_val}")
    return v


# --------------------------------------------------------------------------- #
# Health & meta
# --------------------------------------------------------------------------- #
@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "version": __version__,
        "uptime": int(time.time() - STARTED_AT),
        "projects": len(registry.list_projects()),
        "active_runs": ORCH.active(),
        "home": str(config.HOME),
        # Slug of the control-plane project, so the dashboard can open a chat
        # with the orchestrator even when nothing else is registered.
        "control": _control_slug(),
        # Whether a local dictation app is installed, so the orchestrator chat
        # can point at it. Nothing here is required: an absent Hex is an empty
        # `installed` and no hint, which is the same page as before this existed.
        "dictation": {"hex": dictation.status()},
    }


@app.post("/api/dictation/hex")
def api_dictate_hex(action: str = "toggle") -> dict[str, Any]:
    """Ask Hex for a dictation, or open it, exactly as its own shortcut would.

    Perun runs a third-party binary for the dashboard here and nowhere else: the
    argv comes from a fixed verb list (`dictation.ACTIONS` plus ``launch``), so the
    only thing a request chooses is which documented verb, and there is no shell
    and no path from the client. The chat module puts the cursor back in the
    composer around the call - Hex pastes the transcript wherever the cursor is, so
    the click on the button must not be the thing that owns the focus.
    """
    if action == "launch":
        return dictation.launch()
    if action not in dictation.ACTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"action must be one of: {', '.join((*dictation.ACTIONS, 'launch'))}",
        )
    return dictation.control(action)


@app.get("/api/health/check")
@app.post("/api/health/check")
def health_check(fix: bool = True) -> dict[str, Any]:
    """Check setup and optionally apply fixes for common missing files."""
    from pathlib import Path

    report: dict[str, Any] = {"ok": True, "fix_applied": bool(fix), "issues": [], "fixes": []}

    # Check perunchat agent
    try:
        pc_res = _ensure_perunchat_agent() if fix else {"created": [], "updated": [], "errors": []}
        if fix:
            report["fixes"].append({"name": "perunchat_agent", "result": pc_res})
        else:
            # quick check
            from .opencode_config import global_config_dirs

            candidates = list(global_config_dirs())
            found = False
            for base in candidates:
                for name in ("agents", "agent"):
                    if (base / name / "perunchat.md").exists():
                        found = True
                        break
                if found:
                    break
            if not found:
                report["issues"].append("perunchat_agent_missing")
    except Exception as exc:
        report["issues"].append(f"perunchat_agent_error:{exc}")

    # Check shared agent
    try:
        sh_res = _shared_agent.ensure_shared_agent() if fix else None
        if fix and sh_res:
            report["fixes"].append({"name": "shared_agent", "path": str(sh_res)})
        else:
            p = _shared_agent.agent_path()
            if not p.exists():
                report["issues"].append("shared_agent_missing")
    except Exception as exc:
        report["issues"].append(f"shared_agent_error:{exc}")

    # Check/fix shared-project MCP configs (PERUN_PROJECT_PATH et al.). This is
    # what the per-project "stale config" hint repairs; doing it here lets a
    # single dashboard action repair every shared project after an upgrade.
    try:
        for project in registry.list_projects(include_hidden=True):
            cfg = shared_projects.load(project["path"])
            if not cfg.get("shared"):
                continue
            status = projects.shared_mcp_config_status(project)
            if fix:
                cfg_result = projects.sync_opencode_config(project)
                refreshed = projects.shared_mcp_config_status(project)
                report["fixes"].append({
                    "name": "shared_mcp_config",
                    "project": project["slug"],
                    "result": cfg_result,
                    "stale_after": bool(refreshed.get("stale")),
                })
                if refreshed.get("stale"):
                    report["issues"].append(
                        f"shared_mcp_config_stale:{project['slug']}")
            elif status.get("stale"):
                report["issues"].append(
                    f"shared_mcp_config_stale:{project['slug']}")
    except Exception as exc:
        report["issues"].append(f"shared_mcp_config_error:{exc}")

    if report["issues"]:
        report["ok"] = False
    return report


# --------------------------------------------------------------------------- #
# Self-update
# --------------------------------------------------------------------------- #
@app.get("/api/update/check")
def api_update_check(refresh: bool = False) -> dict[str, Any]:
    from . import updater
    return updater.check(refresh=refresh)


@app.get("/api/update/status")
def api_update_status() -> dict[str, Any]:
    from . import updater
    return updater.status()


@app.get("/api/update/notes")
def api_update_notes(version: str = "") -> dict[str, Any]:
    """Changelog notes for the running version (or an explicit one).

    Bundled with the package, so an installer-only machine has them without the
    ``docs/`` tree and without a network call.
    """
    from . import release_notes

    return _ok(notes=release_notes.for_version(version))


@app.post("/api/update/apply")
def api_update_apply(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    from . import updater
    try:
        return updater.apply(confirm=True, force=bool(payload.get("force")),
                             restart=bool(payload.get("restart", True)))
    except updater.UpdateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/update/dismiss")
def api_update_dismiss() -> dict[str, Any]:
    from . import updater
    try:
        return updater.dismiss()
    except updater.UpdateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


_MODELS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_MODELS_TTL = 300.0
_AGENTS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None, "projects": {}}
_AGENTS_TTL = 60.0


@app.get("/api/models")
def models(refresh: bool = False) -> dict[str, Any]:
    """Every model offered by the connected OpenCode providers (cached).

    Returns structured entries ``{id, provider, name}`` ready for the
    dashboard's searchable model picker, plus the raw CLI output for
    diagnostics. The CLI is the source of truth for "connected providers".
    """
    import subprocess

    from .orchestrator import resolve_opencode

    now = time.time()
    if (not refresh and _MODELS_CACHE["data"] is not None
            and now - _MODELS_CACHE["ts"] < _MODELS_TTL):
        return _MODELS_CACHE["data"]

    argv = resolve_opencode("opencode") + ["models"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                              encoding="utf-8", errors="replace")
    except Exception as exc:
        return {"ok": False, "models": [], "providers": [], "count": 0,
                "error": str(exc)}

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in (proc.stdout or "").splitlines():
        mid = raw.strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        provider, _, name = mid.partition("/")
        if not name:
            provider, name = "", mid
        entries.append({"id": mid, "provider": provider or "other",
                        "name": name, "label": mid})
    entries.sort(key=lambda m: (m["provider"].lower(), m["name"].lower()))
    providers = sorted({m["provider"] for m in entries}, key=str.lower)
    ok = proc.returncode == 0
    data = {
        "ok": ok,
        "models": entries,
        "providers": providers,
        "count": len(entries),
        "error": None if ok else (proc.stderr or "").strip()[:500] or "opencode models failed",
        "raw": (proc.stdout or "")[:4000],
    }
    _MODELS_CACHE.update(ts=now, data=data)
    return data


@app.get("/api/providers")
def api_list_providers(refresh: bool = False) -> dict[str, Any]:
    """LLM providers known to OpenCode, with auth/config/catalog status.

    The response merges providers saved in OpenCode auth with providers
    configured in ``opencode.json[c]``. The separate ``catalog`` list contains
    well-known providers that are not yet active, so the dashboard can offer an
    "Add provider" flow. Results are cached for 30 seconds unless
    ``refresh=true`` is passed.
    """
    return providers.list_providers(refresh=refresh)


@app.post("/api/providers/{provider_id}/logout")
def api_provider_logout(provider_id: str) -> dict[str, Any]:
    """Disconnect a provider from OpenCode auth.

    Perun does not touch credentials itself; it only invokes
    ``opencode auth logout <provider_id>``.
    """
    result = providers.logout_provider(provider_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or "logout failed")
    return _ok(**result)


@app.post("/api/providers/{provider_id}/connect")
def api_provider_connect(provider_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Add or update a provider in the OpenCode config.

    The dashboard collects the fields appropriate for the provider kind
    (API key, base URL, models, etc.) and writes them into the user's
    ``opencode.json[c]``. OpenCode is then asked to reload its configuration.
    """
    result = providers.connect_provider(provider_id, payload)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or "connect failed")
    return _ok(**result)


@app.post("/api/providers/{provider_id}/disconnect")
def api_provider_disconnect(provider_id: str) -> dict[str, Any]:
    """Disconnect a provider from both config and OpenCode auth.

    Removing the config entry clears credentials written by the dashboard;
    ``opencode auth logout`` clears credentials saved through the CLI.
    """
    result = providers.disconnect_provider(provider_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or "disconnect failed")
    return _ok(**result)


def _agents_view(payload: dict[str, Any], surface: str, project: str) -> dict[str, Any]:
    """Apply the surface policy (default-deny) to a cached agent list."""
    from . import agent_policy

    filtered = agent_policy.filter_agents(payload.get("agents") or [], surface, project)
    view = dict(payload)
    view.update(agents=filtered, count=len(filtered),
                surface=(surface or "project"))
    return view


@app.get("/api/agents")
def api_list_agents(refresh: bool = False, project: str = "",
                    surface: str = "") -> dict[str, Any]:
    """OpenCode agents available to the current installation / project.

    Combines documented built-ins with user-defined agents found on disk under
    ``~/.config/opencode/agents/`` and, when ``?project=<slug>`` is given, the
    project-local ``.opencode/agents/`` directory. Upstream rosters install
    project-locally, so a project-scoped call is how those show up at all.
    """
    from . import agents

    now = time.time()
    target = registry.get_project(project) if project else None
    project_path = str((target or {}).get("path") or "")
    if project and not project_path:
        raise HTTPException(status_code=404, detail=f"unknown project: {project}")

    cache_key = project_path or ""
    cached = (_AGENTS_CACHE["projects"].get(cache_key) if cache_key
              else _AGENTS_CACHE)
    if (not refresh and cached.get("data") is not None
            and now - float(cached.get("ts") or 0.0) < _AGENTS_TTL):
        return _agents_view(cached["data"], surface, project)

    entries = (agents.list_agents(project_path) if project_path
               else agents.list_agents())
    # Alphabetical, but keep primary agents before subagents for readability.
    def sort_key(a: dict[str, Any]) -> tuple[str, str]:
        mode = {"primary": "0", "all": "1"}.get(a.get("mode", ""), "2")
        return (mode, (a.get("name") or a.get("id") or "").lower())

    entries.sort(key=sort_key)
    data = {"ok": True, "agents": entries, "count": len(entries),
            "project": project, "scope": "project" if project_path else "global"}
    if refresh:
        _AGENTS_CACHE["projects"].clear()
    if cache_key:
        _AGENTS_CACHE["projects"][cache_key] = {"ts": now, "data": data}
    else:
        _AGENTS_CACHE.update(ts=now, data=data)
    return _agents_view(data, surface, project)


@app.get("/api/agent-catalog/status")
def api_agent_catalog_status(project: str = "", measure: bool = True,
                             agents: bool = True) -> dict[str, Any]:
    """Installed roster agents, custody state and the registration budget."""
    from . import agent_catalog

    return agent_catalog.status(_catalog_project(project), measure=measure,
                                agents=agents)


@app.get("/api/agent-catalog/preflight")
def api_agent_catalog_preflight(project: str = "") -> dict[str, Any]:
    """What a re-run of the upstream installer would overwrite right now."""
    from . import agent_catalog

    return agent_catalog.preflight(_catalog_project(project))


@app.get("/api/agent-catalog/team")
def api_agent_catalog_team(divisions: str = "", limit: int = 0) -> dict[str, Any]:
    """A curated ``--agents-file`` list, refused when over the ceiling."""
    from . import agent_catalog

    wanted = [d.strip() for d in divisions.split(",") if d.strip()]
    try:
        return agent_catalog.team_file(wanted, limit or None)
    except agent_catalog.CatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/agent-catalog/available")
def api_agent_catalog_available(division: str = "", project: str = "") -> dict[str, Any]:
    """What the pinned roster offers, and what is already installed."""
    from . import agent_catalog

    try:
        return agent_catalog.available(division, _catalog_project(project) or None)
    except agent_catalog.CatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/agent-catalog/installed")
def api_agent_catalog_installed(project: str = "") -> dict[str, Any]:
    """Compact installed rows — what the uninstall list needs, nothing more."""
    from . import agent_catalog

    return agent_catalog.installed(_catalog_project(project) or None)


def _catalog_call(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    from . import agent_assignments, agent_catalog

    project = _catalog_project(str(payload.get("project") or ""))
    path = str(payload.get("path") or "")
    try:
        if action == "assign":
            return agent_assignments.assign(
                [str(s) for s in (payload.get("slugs") or [])],
                str(payload.get("target") or "global"),
                limit=int(payload["limit"]) if payload.get("limit") else None)
        if action == "unassign":
            return agent_assignments.unassign(
                [str(s) for s in (payload.get("slugs") or [])],
                str(payload.get("target") or ""))
        if action == "limit":
            return agent_catalog.set_limit(payload.get("limit"))
        if action == "install":
            scope = str(payload.get("scope") or "global")
            return agent_catalog.install(
                [str(d) for d in (payload.get("divisions") or [])],
                [str(a) for a in (payload.get("agents") or [])],
                scope=scope,
                project_path=project if scope == "project" else None,
                limit=int(payload["limit"]) if payload.get("limit") else None,
            )
        if action == "adopt":
            paths = payload.get("paths")
            return agent_catalog.adopt(paths or None, project)
        if action == "accept":
            return agent_catalog.accept(path)
        if action == "forget":
            return agent_catalog.forget(path)
        if action == "remove":
            if payload.get("slug"):
                return agent_assignments.remove_slug(
                    str(payload["slug"]), backup_first=bool(payload.get("backup", True)))
            if "paths" in payload or payload.get("division"):
                return agent_catalog.remove_many(
                    payload.get("paths") or None,
                    division=str(payload.get("division") or ""),
                    project_path=project or None,
                    backup_first=bool(payload.get("backup", True)),
                    dry_run=bool(payload.get("dry_run", False)))
            return agent_catalog.remove(path, backup_first=bool(payload.get("backup", True)))
        if action == "promote":
            return agent_catalog.promote(path, str(payload.get("mode") or "all"))
        if action == "backup":
            return agent_catalog.backup_modified(project)
    except agent_catalog.CatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise HTTPException(status_code=404, detail=f"unknown action: {action}")


@app.post("/api/agent-catalog/{action}")
def api_agent_catalog_action(action: str,
                             payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Install / adopt / accept / forget / remove / promote / back up roster agents."""
    if action not in {"assign", "unassign", "install", "adopt", "accept", "forget",
                      "remove", "promote", "backup", "limit"}:
        raise HTTPException(status_code=404, detail=f"unknown action: {action}")
    return _catalog_call(action, payload)


def _catalog_project(project: str) -> str:
    """Resolve a project slug to a path (empty for the global scope)."""
    if not project:
        return ""
    target = registry.get_project(project)
    if not target:
        raise HTTPException(status_code=404, detail=f"unknown project: {project}")
    return str(target.get("path") or "")


# Caps for the skill preview: a manifest is user-written text, so neither the
# read nor the neighbour walk is trusted to be small.
_SKILL_MANIFEST_READ_LIMIT = 1_000_000  # characters read from one manifest
_SKILL_BODY_LIMIT = 65_536              # characters returned to the dashboard
_SKILL_NEIGHBOUR_SCAN = 200             # directory entries walked
_SKILL_NEIGHBOUR_LIMIT = 10             # files shown beside the skill
_SKILL_NEIGHBOUR_DEPTH = 4              # directory levels below the skill


def _neighbour_files(base: Path, skip: Path) -> tuple[list[str], bool]:
    """A stable, bounded sample of the files beside a skill manifest.

    ``Path.rglob`` yields in filesystem order, so two requests for the same skill
    could show different files. This walks each directory sorted (so the sample is
    reproducible), stops after ``_SKILL_NEIGHBOUR_SCAN`` entries and
    ``_SKILL_NEIGHBOUR_DEPTH`` levels, and reports whether it stopped early so the
    page can say the list is partial rather than imply the directory is that
    small.
    """
    out: list[str] = []
    scanned = 0
    truncated = False
    skipped_deep = False
    queue: list[tuple[Path, int]] = [(base, 0)]
    while queue and not truncated:
        directory, depth = queue.pop(0)
        try:
            entries = sorted(directory.iterdir(), key=lambda p: (p.name.lower(), p.name))
        except OSError:
            continue
        for path in entries:
            scanned += 1
            if scanned > _SKILL_NEIGHBOUR_SCAN:
                truncated = True
                break
            try:
                if path.is_dir():
                    if depth + 1 <= _SKILL_NEIGHBOUR_DEPTH:
                        queue.append((path, depth + 1))
                    else:
                        # Flag the note, but keep walking: a deep directory must
                        # not hide the siblings that are within the limit.
                        skipped_deep = True
                    continue
                if path != skip and path.is_file():
                    out.append(str(path.relative_to(base)).replace("\\", "/"))
            except OSError:
                continue
    files = out[:_SKILL_NEIGHBOUR_LIMIT]
    return files, truncated or skipped_deep or len(out) > len(files)


def _inventory_project(project: str) -> tuple[str | None, list[str]]:
    """``(path, warnings)`` for an inventory request.

    An unregistered slug used to fall through to the global inventory, so a stale
    link showed machine-wide skills and tools under a project's name. Answer with
    the global list, but say that is what it is.
    """
    if not project:
        return None, []
    row = registry.get_project(project)
    if row:
        return row["path"], []
    return None, [f"project {project!r} is not registered; this is the global inventory"]


@app.get("/api/skills")
def api_list_skills(project: str = "") -> dict[str, Any]:
    """OpenCode agent skills available globally and (optionally) for a project."""
    from . import skills

    path, scope_warnings = _inventory_project(project)
    documents = skills.read_config_documents(path)
    skills_list = skills.discover_skills(path, documents=documents)
    return _ok(skills=skills_list, count=len(skills_list),
               warnings=scope_warnings + skills.config_warnings(path, documents=documents))


def _skill_body(text: str) -> str:
    """The Markdown after a leading ``---`` front matter block, else *text*.

    The closing fence only counts when it is a line of its own: a body that starts
    with a horizontal rule (or a run of dashes) is left intact instead of being
    chewed by ``lstrip("-")``, and a CRLF manifest -- which ``split("\\n---")``
    never matched -- loses its front matter like any other.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return text
    for index in range(1, len(lines)):
        if lines[index].strip() in ("---", "..."):
            return "\n".join(lines[index + 1:]).lstrip("\n")
    return text


@app.get("/api/skills/{skill_id}")
def api_skill_detail(skill_id: str, project: str = "") -> dict[str, Any]:
    """One skill's body and neighbour files, for the dashboard preview.

    The path is taken from discovery, never from the request: a caller can only
    read a file the same scan already decided is a skill, so this cannot be used
    to read an arbitrary path. A bundled skill has no file, and is returned with
    a note instead of an invented body.
    """
    from . import skills

    path = None
    if project:
        p = registry.get_project(project)
        if p:
            path = p["path"]
    match = next((s for s in skills.discover_skills(path) if s["id"] == skill_id), None)
    if match is None:
        raise HTTPException(status_code=404, detail=f"unknown skill: {skill_id}")

    body = ""
    files: list[str] = []
    note = ""
    source_path = (match.get("path") or "").strip()
    if source_path:
        md = Path(source_path)
        try:
            # A manifest is a text file a user wrote, so it is read with a cap
            # rather than trusting it to be small.
            with md.open("r", encoding="utf-8", errors="replace") as handle:
                text = handle.read(_SKILL_MANIFEST_READ_LIMIT)
        except OSError as exc:
            text = ""
            note = f"could not read the skill file: {exc}"
        # Strip the front matter the page already shows as fields.
        body = _skill_body(text)
        # Only a directory-shaped skill has neighbours: OpenCode gives a flat
        # Markdown skill no file sample, and its parent is the source root — where
        # every *other* skill lives.
        if md.name == "SKILL.md":
            files, truncated = _neighbour_files(md.parent, md)
            if truncated:
                note = (note + " " if note else "") + (
                    "The file list is partial; open the skill folder for the rest."
                )
    else:
        note = "Bundled with OpenCode: its instructions are not on disk."

    return _ok(skill={**match, "body": body[:_SKILL_BODY_LIMIT], "files": files, "note": note})


def _log_config_change(
    project_row: dict[str, Any] | None,
    message: str,
    *,
    scope: str = "",
) -> None:
    """Record a config change where a reader will actually look for it.

    The feed follows the **scope of the change**, never the page it was clicked
    from. A global skill created, archived or blocked while a project is selected
    is a machine-wide change; recording it on that project's feed would answer
    "who blocked this globally" with the wrong project. A global change goes to
    the machine-wide feed (``project_id = 0``, the same row ``memory`` writes) --
    otherwise a global change leaves no trace where anyone looks for it.
    """
    if scope == "global":
        project_row = None
    registry.log_activity(project_row["id"] if project_row else None, "config", message)


@app.post("/api/skills")
def api_create_skill(
    payload: dict[str, Any] = Body(...),
    project: str = "",
) -> dict[str, Any]:
    """Write a new ``<id>/SKILL.md`` where OpenCode already scans.

    Block, archive and restore all need a skill that exists; this is the one
    path that creates one. The id, the description and the scope are validated
    by ``skill_create`` before anything touches the disk, and every refusal
    carries a reason so the form can point at the field that is wrong.
    """
    from . import skill_create

    project_row = _project_or_404(project) if project else None
    path = project_row["path"] if project_row else None
    try:
        result = skill_create.create(
            path,
            str(payload.get("id") or ""),
            str(payload.get("description") or ""),
            str(payload.get("body") or ""),
            scope=str(payload.get("scope") or ("project" if path else "global")),
        )
    except skill_create.SkillCreateError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"reason": exc.detail, "message": str(exc)},
        ) from exc

    _log_config_change(
        project_row,
        f"Skill {result['id']} created at {result['path']} ({result['scope']})",
        scope=str(result.get("scope") or ""),
    )
    return _ok(**result)


@app.post("/api/skills/{skill_id}/permission")
def api_skill_permission(
    skill_id: str,
    payload: dict[str, Any] = Body(...),
    project: str = "",
) -> dict[str, Any]:
    """Block or unblock one skill, in the global config or this project's.

    The write itself belongs to ``skill_permissions``: it owns the target
    document, the backup and the refusals. A 409 carries a structured reason so
    the page can offer to convert a commented JSONC file instead of failing
    flatly, and the fresh per-scope state comes back with the result.
    """
    from . import skill_permissions, skills

    project_row = _project_or_404(project) if project else None
    path = project_row["path"] if project_row else None

    known = {str(s.get("id") or "") for s in skills.discover_skills(path)}
    if skill_id not in known:
        raise HTTPException(status_code=404, detail=f"unknown skill: {skill_id}")

    scope = str(payload.get("scope") or ("project" if path else "global")).strip().lower()
    try:
        result = skill_permissions.write_permission(
            path,
            skill_id,
            effect=str(payload.get("effect") or ""),
            scope=scope,
            force=bool(payload.get("force")),
        )
    except skill_permissions.PermissionWriteError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"reason": exc.detail, "message": str(exc)},
        ) from exc

    _log_config_change(
        project_row, f"Skill {skill_id} {result.get('summary')} ({scope})",
        scope=str(result.get("scope") or scope),
    )
    return _ok(**result)


@app.post("/api/skills/{skill_id}/archive")
def api_archive_skill(skill_id: str, project: str = "") -> dict[str, Any]:
    """Move a skill out of every scanned path, keeping it on disk.

    Refusals are named (``no-file``, ``outside-roots``, ``symlink``, ...) so the
    page can say why instead of showing a bare failure.
    """
    from . import skill_archive

    project_row = _project_or_404(project) if project else None
    path = project_row["path"] if project_row else None
    try:
        result = skill_archive.archive(path, skill_id)
    except skill_archive.ArchiveError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"reason": exc.detail, "message": str(exc)},
        ) from exc
    _log_config_change(
        project_row, f"Skill {skill_id} archived to {result['path']}",
        scope=str(result.get("scope") or ""),
    )
    return _ok(**result)


@app.post("/api/skills/{skill_id}/restore")
def api_restore_skill(skill_id: str, project: str = "") -> dict[str, Any]:
    """Put an archived skill back where it came from, or say why it cannot."""
    from . import skill_archive

    project_row = _project_or_404(project) if project else None
    path = project_row["path"] if project_row else None
    try:
        result = skill_archive.restore(path, skill_id)
    except skill_archive.ArchiveError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"reason": exc.detail, "message": str(exc)},
        ) from exc
    _log_config_change(
        project_row, f"Skill {skill_id} restored to {result['path']}",
        scope=str(result.get("scope") or ""),
    )
    return _ok(**result)


@app.get("/api/tools")
def api_list_tools(project: str = "") -> dict[str, Any]:
    """Tools available to OpenCode: built-ins plus custom project/global tools.

    The config documents are read once and shared with the warnings: a config
    Perun cannot read also hides the tools it declares, and the page must not
    look complete when it is not.
    """
    from . import skills

    path, scope_warnings = _inventory_project(project)
    documents = skills.read_config_documents(path)
    tools_list = skills.discover_tools(path, documents=documents)
    return _ok(tools=tools_list, count=len(tools_list),
               warnings=scope_warnings + skills.config_warnings(path, documents=documents))


@app.post("/api/tools/{action}/permission")
def api_tool_permission(
    action: str,
    payload: dict[str, Any] = Body(...),
    project: str = "",
) -> dict[str, Any]:
    """Block or unblock one built-in tool by its permission action.

    A deny blocks every call; it does not hide the tool. Only an action Perun
    maps to a built-in is accepted, so a plugin or MCP tool with no verifiable
    action cannot be given a switch that would do nothing.
    """
    from . import skill_permissions, skills

    if action == "skill" or action not in skills.BLOCKABLE_ACTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Perun will not write a permission rule for action {action!r}",
        )

    project_row = _project_or_404(project) if project else None
    path = project_row["path"] if project_row else None
    offered = any(
        row.get("action") == action and row.get("blockable")
        for row in skills.discover_tools(path)
    )
    if not offered:
        raise HTTPException(status_code=404, detail=f"no blockable tool for action {action}")

    scope = str(payload.get("scope") or ("project" if path else "global")).strip().lower()
    try:
        result = skill_permissions.write_permission(
            path,
            "*",
            effect=str(payload.get("effect") or ""),
            scope=scope,
            action=action,
            force=bool(payload.get("force")),
        )
    except skill_permissions.PermissionWriteError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"reason": exc.detail, "message": str(exc)},
        ) from exc

    _log_config_change(
        project_row,
        f"Tool action {action} {result.get('summary')} ({scope})",
        scope=str(result.get("scope") or scope),
    )
    return _ok(**result)


@app.get("/api/terminals")
def api_terminals() -> dict[str, Any]:
    """Terminals/shells available on this machine.

    The dashboard uses this to let the user pick which command interpreter to
    open when copying or launching a command. The configured preference is
    returned alongside the detected list.
    """
    import shutil

    candidates = []
    if os.name == "nt":
        roots = os.environ.get("PATH", "").split(os.pathsep)
        for name, label in [
            ("pwsh.exe", "PowerShell 7+"),
            ("pwsh", "PowerShell 7+"),
            ("powershell.exe", "Windows PowerShell"),
            ("powershell", "Windows PowerShell"),
            ("cmd.exe", "Command Prompt"),
            ("cmd", "Command Prompt"),
            ("wt.exe", "Windows Terminal"),
            ("wt", "Windows Terminal"),
        ]:
            path = shutil.which(name)
            if path and not any(c["id"].lower() == name.lower().replace(".exe", "") for c in candidates):
                candidates.append({"id": name.lower().replace(".exe", ""), "name": label, "path": path})
    else:
        for name, label in [
            (os.environ.get("SHELL", "").split("/")[-1], "Current shell"),
            ("bash", "Bash"),
            ("zsh", "Zsh"),
            ("fish", "Fish"),
            ("sh", "sh"),
        ]:
            if not name:
                continue
            path = shutil.which(name)
            if path and not any(c["id"] == name for c in candidates):
                candidates.append({"id": name, "name": label, "path": path})
    source = SETTINGS.terminal_sources()
    return _ok(
        terminals=candidates,
        configured=SETTINGS.terminal.strip(),
        configured_source=source["source"],
        effective_path=source["path"],
    )


_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _ps_quote(value: str) -> str:
    """Single-quoted PowerShell literal — ``$`` interpolation cannot happen."""
    return "'" + str(value).replace("'", "''") + "'"


def _posix_quote(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


def _cmd_quote(value: str) -> str:
    """Double-quoted ``cmd.exe`` argument (embedded quotes doubled)."""
    return '"' + str(value).replace('"', '""') + '"'


_TITLE_UNSAFE = set('&|<>^"')


def _window_title(label: str) -> str:
    """A single-line, shell-neutral label for the terminal-window title."""
    text = " ".join(str(label or "").split())
    text = "".join(ch for ch in text if ch not in _TITLE_UNSAFE)
    return text[:60]


def _terminal_command(*, shell_cls: str, cwd: str, prompt: str = "", model: str = "",
                      agent: str = "", session: str = "", run_uid: str = "",
                      tui: bool = False, title: str = "") -> str:
    """Build the terminal command line, quoting every value for *shell_cls*.

    Values never reach the shell unquoted (PowerShell single quotes, POSIX
    single quotes, ``cmd`` double quotes), so a prompt is passed as data — not
    parsed as PowerShell/``cmd`` code — whichever terminal is configured.

    ``title`` writes a ``Perun: <project>`` window title at launch. It is only a
    hint for the dashboard's Focus button (OpenCode may replace it with the
    session title), and it is sanitized by the caller.
    """
    if shell_cls in ("powershell", "pwsh"):
        q = _ps_quote
        head = f"$env:PERUN_RUN_UID={q(run_uid)}; " if run_uid else ""
        if title:
            # The title is a Focus hint, never a launch dependency.
            head = (f"try {{ $Host.UI.RawUI.WindowTitle={q('Perun: ' + title)} }}"
                    " catch {}; " + head)
        cmd = f"{head}Set-Location -LiteralPath {q(cwd)}; opencode"
        if tui:
            if prompt:
                cmd += f" --prompt {q(prompt)}"
            if session:
                cmd += f" --session {q(session)}"
            return cmd
        cmd += " run"
        if model:
            cmd += f" --model {q(model)}"
        if agent:
            cmd += f" --agent {q(agent)}"
        if session:
            cmd += f" --session {q(session)}"
        cmd += f" -- {q(prompt or 'Working session in progress.')}"
        return cmd

    if shell_cls in ("cmd", "wt"):
        q = _cmd_quote
        head = f'set "PERUN_RUN_UID={run_uid}" && ' if run_uid else ""
        # Both cmd and the `wt ... cmd /k` tab run this through cmd, so the
        # builtin names the console/tab without depending on wt's --title
        # (older Windows Terminal builds do not have it). The caller sanitizes
        # the value because it is not quoted.
        if title:
            head = f"title Perun: {title} && " + head
        cmd = f"{head}cd /d {q(cwd)} && opencode"
        if tui:
            if prompt:
                cmd += f" --prompt {q(prompt)}"
            if session:
                cmd += f" --session {q(session)}"
            return cmd
        cmd += " run"
        if model:
            cmd += f" --model {q(model)}"
        if agent:
            cmd += f" --agent {q(agent)}"
        if session:
            cmd += f" --session {q(session)}"
        cmd += f" -- {q(prompt or 'Working session in progress.')}"
        return cmd

    q = _posix_quote
    head = f"PERUN_RUN_UID={q(run_uid)} " if run_uid else ""
    cmd = f"cd {q(cwd)} && {head}opencode"
    if tui:
        if prompt:
            cmd += f" --prompt {q(prompt)}"
        if session:
            cmd += f" --session {q(session)}"
        return cmd
    cmd += " run"
    if model:
        cmd += f" --model {q(model)}"
    if agent:
        cmd += f" --agent {q(agent)}"
    if session:
        cmd += f" --session {q(session)}"
    cmd += f" -- {q(prompt or 'Working session in progress.')}"
    return cmd


@app.post("/api/run-in-terminal")
def api_run_in_terminal(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Open the user's preferred terminal for an ``opencode`` command.

    The command line is built **here** from structured fields, and every
    interpolated value is quoted for the target shell. It used to be assembled
    in the dashboard and POSTed as free text; a prompt containing PowerShell
    ``$(...)`` then executed as soon as the terminal opened.
    """
    project_ref = str(payload.get("project") or "").strip()
    cwd = str(payload.get("cwd") or "").strip()
    project = registry.get_project(project_ref) if project_ref else None
    if project and not cwd:
        cwd = project["path"]

    action = str(payload.get("action") or "session").strip().lower()
    if action not in ("session", "auth-login"):
        raise HTTPException(status_code=400, detail=f"unknown action: {action}")

    prompt = str(payload.get("prompt") or "")
    model = str(payload.get("model") or "").strip()
    agent = str(payload.get("agent") or "").strip()
    session = str(payload.get("session") or "").strip()
    run_uid = str(payload.get("run_uid") or "").strip()
    tui = bool(payload.get("tui"))
    # These are single-line values; newlines/NUL would break the command line.
    for label, value in (("cwd", cwd), ("model", model), ("agent", agent),
                         ("session", session), ("run_uid", run_uid)):
        if "\r" in value or "\n" in value or "\x00" in value:
            raise HTTPException(status_code=400, detail=f"{label} must be a single line")
    if cwd and not Path(cwd).is_dir():
        raise HTTPException(status_code=400, detail=f"cwd does not exist: {cwd}")
    if action == "session" and not cwd:
        logging.getLogger("perun.server").warning(
            "run-in-terminal rejected: no cwd or resolvable project (project=%r cwd=%r)",
            project_ref, cwd)
        raise HTTPException(status_code=400,
                            detail="cwd (or a project with a path) is required")

    shell = str(payload.get("shell") or SETTINGS.terminal.strip() or "")
    argv = SETTINGS.terminal_cmd(shell_hint=shell)
    # Derive the shell class from the resolved executable so an empty/default
    # shell still gets the right command-line syntax. Normalize to the basename
    # so a configured full path (e.g. C:\...\wt.exe) still matches cmd/pwsh/wt.
    exe = os.path.basename(argv[0]).lower().replace(".exe", "")
    shell_cls = os.path.basename(shell.lower().replace(".exe", "")) or exe
    # A window title is a hint for the Focus button, not a correctness
    # requirement: OpenCode may replace it with the session title.
    title_text = str((project or {}).get("slug") or (project or {}).get("name") or "")
    if not title_text and cwd:
        title_text = Path(cwd).name
    title_label = _window_title(title_text)
    # cmd.exe cannot carry a newline in its command line; flatten them.
    if shell_cls in ("cmd", "wt"):
        prompt = " ".join(prompt.splitlines())

    if action == "auth-login":
        provider = str(payload.get("provider") or "").strip()
        if not _PROVIDER_ID_RE.match(provider):
            raise HTTPException(status_code=400, detail="provider id is invalid")
        if shell_cls in ("cmd", "wt"):
            quote = _cmd_quote
        elif shell_cls in ("powershell", "pwsh"):
            quote = _ps_quote
        else:
            quote = _posix_quote
        cmd_text = f"opencode auth login {quote(provider)}"
    else:
        cmd_text = _terminal_command(
            shell_cls=shell_cls, cwd=cwd, prompt=prompt, model=model, agent=agent,
            session=session, run_uid=run_uid, tui=tui, title=title_label)

    use_cmdline = False
    # Windows Terminal needs the starting directory; then it should run the
    # provided command. PowerShell/cmd are launched with a single command line.
    if shell_cls in ("wt",):
        wt_argv = list(argv)
        if cwd:
            try:
                d_idx = wt_argv.index("-d")
                wt_argv[d_idx + 1] = cwd
            except (ValueError, IndexError):
                wt_argv.extend(["-d", cwd])
        # Name the tab so the Focus button can pick the right window when
        # several Windows Terminal windows are open. The title is applied by
        # the `cmd /k` command inside the tab (not `wt --title`), so older
        # Windows Terminal builds keep working.
        # Keep the tab open after opencode exits so the user can see results.
        # Build the trailing "cmd /k <text>" as raw text, never through
        # list2cmdline(... + cmd_text): cmd.exe does not understand C-runtime
        # \" quoting, so list2cmdline would emit \" and cmd would fail with
        # "The filename, directory name, or volume label syntax is incorrect."
        cmdline = subprocess.list2cmdline(wt_argv) + " cmd /k " + cmd_text
        use_cmdline = True
    elif shell_cls in ("cmd",):
        # /k keeps the console window alive after opencode exits. Same rule as
        # above: cmd_text is authored (and quoted) for cmd.exe itself, so hand it
        # over verbatim. Passing [argv[0], "/k", cmd_text] through list2cmdline
        # escapes the inner quotes as \" which cmd.exe cannot parse.
        cmdline = subprocess.list2cmdline([argv[0]]) + " /k " + cmd_text
        use_cmdline = True
    elif shell_cls in ("powershell", "pwsh"):
        # Launch PowerShell directly with a new console. Using subprocess with
        # CREATE_NEW_CONSOLE avoids the fragile cmd.exe "start" quoting dance.
        # terminal_cmd() already returns [pwsh, -NoExit, -Command]; if it does,
        # just append the command text, otherwise build the argv from scratch.
        if len(argv) >= 3 and argv[-2] == "-NoExit" and argv[-1] == "-Command":
            argv = list(argv) + [cmd_text]
        else:
            argv = [argv[0], "-NoExit", "-Command", cmd_text]
    else:
        # Generic fallback: hand the command to the shell. On POSIX the argv
        # already ends with the shell (a terminal emulator was detected and
        # prepended), so also keep the window open afterwards — a terminal that
        # vanishes the instant opencode exits shows the user nothing.
        text = cmd_text
        if os.name != "nt" and argv:
            shell_exe = argv[-1] if len(argv) > 1 else argv[0]
            text = f"{cmd_text}; exec {shlex.quote(shell_exe)} -i"
        argv = argv + ["-c", text]

    try:
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        else:
            creationflags = 0
        if use_cmdline:
            proc = subprocess.Popen(
                cmdline,
                cwd=cwd or None,
                creationflags=creationflags,
            )
        else:
            proc = subprocess.Popen(
                argv,
                cwd=cwd or None,
                creationflags=creationflags,
            )
        if run_uid:
            from . import process_tracker
            process_tracker.TRACKER.register(run_uid, proc, shell=shell)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"could not open terminal: {exc}")
    return _ok(launched=True, shell=shell, command=cmd_text,
               pid=proc.pid if 'proc' in locals() else None)


# --------------------------------------------------------------------------- #
# MCP servers
# --------------------------------------------------------------------------- #
@app.get("/api/mcp/servers")
def api_mcp_servers() -> dict[str, Any]:
    """Every MCP server OpenCode is configured to use (global + per project).

    Config-only: no server is started. Each entry carries a cheap derived status
    (``ready``/``missing``/``disabled``/``remote``/``invalid``); use
    ``POST /api/mcp/servers/probe`` for a live handshake against one server.
    """
    from . import mcp_servers

    return _ok(**mcp_servers.snapshot(registry.list_projects()))


@app.post("/api/mcp/servers/probe")
def api_mcp_probe(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Live-probe one configured MCP server (explicit, on-demand action).

    The command/URL is read from the on-disk config for the named server, so the
    request cannot make Perun run an arbitrary command. Local servers are spawned
    and driven through the MCP ``initialize`` + ``tools/list`` handshake; remote
    servers get a best-effort HTTP handshake. Always returns a status object, even
    when the server is unreachable. Probes are gated (at most a handful run at
    once), so a burst of Test clicks yields ``status: "busy"`` instead of pinning
    worker threads, and the timeout is capped so no probe can hold one for long.
    """
    from . import mcp_servers

    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    scope = "project" if str(payload.get("scope") or "").lower() == "project" else "global"
    project = str(payload.get("project") or "").strip()
    if scope == "project" and not project:
        raise HTTPException(status_code=400, detail="project is required for project scope")
    try:
        timeout = float(payload.get("timeout") or mcp_servers.DEFAULT_PROBE_TIMEOUT)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="timeout must be a number") from None
    try:
        result = mcp_servers.probe(name, scope=scope, projects=registry.list_projects(),
                                   project=project, timeout=timeout)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return _ok(**result)


# --------------------------------------------------------------------------- #
# Projects
# --------------------------------------------------------------------------- #
@app.get("/api/projects")
def api_list_projects(include_hidden: bool = False) -> dict[str, Any]:
    """List projects. Hidden ones only in the owner's private workspace.

    ``include_hidden`` is what the dashboard sends so the owner can manage the
    control plane. It is a listing convenience, not a privilege switch: the
    hidden control project is the Perun source tree, so it is listed only where
    the private owner-workspace marker exists (see
    ``config.is_owner_workspace``). Installed copies - including plain public
    clones - list user projects only; the Orchestrator page still reaches the
    control plane because that row remains registered.
    """
    if include_hidden and not config.is_owner_workspace():
        include_hidden = False
    return {"ok": True, "projects": registry.list_projects(include_hidden=include_hidden)}


@app.post("/api/projects")
def api_add_project(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Register a project (shared by the dashboard wizard and the API).

    ``method`` selects the path: ``existing`` (default; may point at a path that
    is not created yet), ``new`` (create + optional bootstrap), or ``clone``
    (clone a remote into the target path). Optional git fields (``git_init``,
    ``git_remote``, ``git_branch``) configure the per-project repository, and
    ``index_docs`` indexes it immediately. The work is delegated to
    :mod:`perun.projects` so the MCP tools create identical projects.
    """
    try:
        result = projects.create(
            method=_str_field(payload, "method") or "existing",
            name=_str_field(payload, "name").strip(),
            path=_str_field(payload, "path").strip(),
            clone_url=_str_field(payload, "clone_url").strip(),
            root=_str_field(payload, "root").strip(),
            bootstrap=payload.get("bootstrap", True),
            description=_str_field(payload, "description"),
            kind=_str_field(payload, "kind"),
            tags=_str_field(payload, "tags"),
            model=_str_field(payload, "model"),
            agent=_str_field(payload, "agent"),
            agent_models=payload.get("agent_models"),
            color=_str_field(payload, "color"),
            instructions=_str_field(payload, "instructions"),
            git_init=bool(payload.get("git_init")),
            git_remote=_str_field(payload, "git_remote").strip(),
            git_branch=_str_field(payload, "git_branch").strip(),
            index_docs=bool(payload.get("index_docs")),
        )
    except projects.ProjectError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Persist shared-project manifest fields when supplied by the wizard.
    shared_payload = {
        "shared": payload.get("shared"),
        "participants": payload.get("participants", []),
        "external_deps": payload.get("external_deps", []),
    }
    if shared_payload["shared"] or shared_payload["participants"] or shared_payload["external_deps"]:
        project = result.get("project") or {}
        if project.get("path"):
            cfg, errors = shared_projects.apply_payload(
                project["path"], shared_payload, trusted=_trusted_agents()
            )
            result["shared"] = cfg
            if errors:
                result["shared_errors"] = errors
            else:
                try:
                    projects.sync_manifest(project, sync_chat=False)
                    refreshed = registry.get_project(project["slug"])
                    if refreshed:
                        result["project"] = refreshed
                except Exception:  # pragma: no cover - best-effort refresh
                    pass
                try:
                    # Keep the project's opencode.json in sync so the perun-guard
                    # MCP server is registered (or removed) for shared projects.
                    projects.sync_opencode_config(result.get("project") or project)
                except Exception:  # pragma: no cover - best-effort config sync
                    pass
                try:
                    chat_result = shared_project_sync.sync_project_chat(
                        result.get("project") or project, cfg
                    )
                    result["chat_sync"] = chat_result
                except Exception:  # pragma: no cover - best-effort sync
                    pass
    created_rows = _model_warnings(result.get("project"))
    if created_rows:
        result["warnings"] = created_rows
    return {"ok": True, **result}


@app.get("/api/projects/{slug}")
def api_get_project(slug: str) -> dict[str, Any]:
    from . import chat_surface as _chat_surface

    project = _project_or_404(slug)
    snap = registry.get_project_manifest(slug)
    project = dict(project)
    project["manifest_body"] = snap.get("body", "")
    project["manifest_source"] = snap.get("source", "")
    return {
        "ok": True,
        "project": project,
        "chat": _chat_surface.resolve(
            project, SETTINGS.default_chat_surface,
            app_available=_chat_surface.available()),
        "sessions": registry.list_sessions(project["id"], limit=50),
        "runs": registry.list_runs(project["id"], limit=25),
        "activity": registry.list_activity(project["id"], limit=40),
        "memory": memory.recent_facts(project["id"], limit=25),
        "memory_stats": memory.stats(project["id"]),
    }


def _normalize_agent_models(payload: dict[str, Any],
                            current: dict[str, str] | None = None) -> tuple[dict[str, str] | None, str]:
    """Validate and merge ``agent_models`` from an API payload.

    Returns ``(None, "")`` when the key is absent (leave unchanged). ``null`` or
    ``{}`` clears the whole map. Otherwise the payload is merged onto *current*:
    non-empty values set the default for that agent, empty/null values remove it,
    and omitted keys are preserved. A malformed value returns the current map (or
    ``{}``) and a short warning message.
    """
    if "agent_models" not in payload:
        return None, ""
    value = payload["agent_models"]
    if value is None:
        return {}, ""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception as exc:
            return current or {}, f"agent_models is not valid JSON: {exc}"
    if not isinstance(value, dict):
        return current or {}, "agent_models must be an object"
    if not value:
        return {}, ""

    merged: dict[str, str] = dict(current) if current else {}
    for k, v in value.items():
        key = str(k).strip()
        if not key:
            continue
        if v is None or (isinstance(v, str) and not v.strip()):
            merged.pop(key, None)
            continue
        if isinstance(v, (str, int, float, bool)):
            model = str(v).strip()
            if model:
                merged[key] = model
    return merged, ""


def _model_warnings(project: dict[str, Any] | None) -> list[str]:
    """Saved model ids OpenCode does not list, as sentences the page can show.

    A project's model is mirrored into its ``opencode.json`` and only fails when
    a run starts, so the save is the last place to notice a provider route that
    does not exist. The listing runs inside the project so a provider declared
    only there counts; an unreadable listing produces no warning at all.
    """
    from . import providers

    row = project or {}
    agents = row.get("agent_models")
    missing = providers.unadvertised_models(
        str(row.get("model") or ""),
        agents if isinstance(agents, dict) else {},
        cwd=row.get("path") or None,
    )
    return [
        f"{m['field']} {m['model']!r} is not listed by `opencode models` here"
        for m in missing
    ]


@app.patch("/api/projects/{slug}")
def api_update_project(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    project = _project_or_404(slug)
    current_agent_models = project.get("agent_models")
    if not isinstance(current_agent_models, dict):
        current_agent_models = {}
    agent_models, warning = _normalize_agent_models(payload, current_agent_models)
    if agent_models is not None:
        payload["agent_models"] = agent_models
    model_agent_changed = (
        "model" in payload or "agent" in payload or agent_models is not None
    )
    project = registry.update_project(slug, **payload)
    opencode_config: dict[str, Any] = {"action": "skipped"}
    if model_agent_changed and project:
        # The TUI reads model/default_agent from the project's opencode.json,
        # so mirror the override there and report the result to the dashboard.
        opencode_config = projects.sync_opencode_config(
            project, previous_agent_models=current_agent_models)
    result: dict[str, Any] = {"project": project, "opencode_config": opencode_config}
    if warning:
        result["warning"] = warning
    if model_agent_changed and project:
        # Only when a model was actually touched: the check runs `opencode models`
        # inside the project, and a rename should not pay for that.
        warnings = _model_warnings(project)
        if warnings:
            result["warnings"] = warnings
    return _ok(**result)


@app.post("/api/projects/{slug}/work")
def api_set_project_work(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Pause or resume autonomous work for a project.

    Durable in the registry: the PerunChat bridge reads it per room message and
    stops auto-replies, room-event ingestion, autonomous reviews and policy
    auto-approval while it is set. In-flight runs finish; human chat and explicit
    approvals are unaffected.
    """
    project = _project_or_404(slug)
    paused = payload.get("paused")
    if not isinstance(paused, bool):
        raise HTTPException(status_code=400, detail="paused must be true or false")
    actor = _approver_identity()
    updated = registry.set_work_paused(project["id"], paused, actor=actor)
    try:
        registry.log_activity(
            project["id"], "work",
            f"Autonomous work {'paused' if paused else 'resumed'} by {actor}",
            {"paused": paused},
        )
    except Exception:  # pragma: no cover - telemetry must not fail the toggle
        pass
    return _ok(project=updated)


@app.get("/api/projects/{slug}/shared")
def api_get_shared_project(slug: str) -> dict[str, Any]:
    """Return the shared-project configuration, binding and live chat state."""
    project = _project_or_404(slug)
    cfg = shared_projects.load(project["path"])
    chat = registry.get_project_chat(project["id"])
    project_chat = shared_project_sync.describe_project_chat(project, cfg)
    shared_config = projects.shared_mcp_config_status(project)
    return _ok(shared=cfg, chat=chat, project_chat=project_chat,
               shared_config=shared_config)


@app.post("/api/projects/{slug}/shared/sync")
def api_sync_shared_project_chat(slug: str) -> dict[str, Any]:
    """Force-reconcile the project's PerunChat room with its participant list.

    Idempotent: it creates the managed room when missing, adds declared
    participants, and removes anyone who is not on the manifest. Used by the
    "Sync now" control and safe to call repeatedly.
    """
    project = _project_or_404(slug)
    cfg = shared_projects.load(project["path"])
    result = shared_project_sync.sync_project_chat(project, cfg)
    project = registry.get_project(slug) or project
    # Ensure shared-project MCP servers are registered in the project's
    # opencode.json after a manual sync, even if shared settings were changed
    # outside the update endpoint.
    try:
        projects.sync_opencode_config(project)
    except Exception:  # pragma: no cover - best-effort config sync
        pass
    chat = registry.get_project_chat(project["id"])
    project_chat = shared_project_sync.describe_project_chat(project, cfg)
    shared_config = projects.shared_mcp_config_status(project)
    return _ok(result=result, chat=chat, project_chat=project_chat,
               shared_config=shared_config)


@app.put("/api/projects/{slug}/shared")
def api_update_shared_project(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Update participants/external_deps for a shared project.

    All declared participants must be on the PerunChat trust list. On success
    the manifest revision is bumped and the registry snapshot is refreshed.
    """
    project = _project_or_404(slug)
    cfg, errors = shared_projects.apply_payload(
        project["path"], payload, trusted=_trusted_agents()
    )
    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))
    try:
        projects.sync_manifest(project, sync_chat=False)
        project = registry.get_project(slug) or project
    except Exception:  # pragma: no cover - best-effort refresh
        pass
    try:
        # Mirror the shared flag into opencode.json so perun-guard is added/removed.
        projects.sync_opencode_config(project)
    except Exception:  # pragma: no cover - best-effort config sync
        pass
    try:
        chat_sync = shared_project_sync.sync_project_chat(project, cfg)
    except Exception as exc:  # pragma: no cover - best-effort sync
        chat_sync = {"ok": False, "error": str(exc)}
    chat = registry.get_project_chat(project["id"])
    project_chat = shared_project_sync.describe_project_chat(project, cfg)
    shared_config = projects.shared_mcp_config_status(project)
    return _ok(shared=cfg, project=project, chat=chat,
               chat_sync=chat_sync, project_chat=project_chat,
               shared_config=shared_config)


@app.get("/api/projects/{slug}/proposals")
def api_list_proposals(slug: str, status: str | None = None) -> dict[str, Any]:
    """List action proposals for a shared project.

    Approval tokens and snapshots are server-side state: they are returned only
    by the approval call itself, never in a list every dashboard poll fetches.
    """
    project = _project_or_404(slug)
    proposals = action_proposals.list_by_project(project["id"], status=status)
    hidden = {"approval_token", "approval_snapshot", "claim_snapshot"}
    return _ok(
        proposals=[
            {k: v for k, v in proposal.items() if k not in hidden}
            for proposal in proposals
        ]
    )


@app.get("/api/proposals/{proposal_id}")
def api_get_proposal_by_id(proposal_id: str) -> dict[str, Any]:
    """Resolve one proposal across projects (used by chat references).

    Chat messages name proposals by id (`prop_…`), not by project. The dashboard
    turns those ids into chips; this lookup supplies the project slug, status and
    intent for the peek card. Tokens and snapshots stay server-side, exactly as
    in the per-project list.
    """
    proposal = action_proposals.get(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="proposal not found")
    project = registry.get_project(proposal["project_id"])
    if not project:
        raise HTTPException(status_code=404, detail="proposal project not found")
    # The global id must not become a side door around the hidden-project rule:
    # only the owner workspace (or PERUN_SHOW_HIDDEN_PROJECTS) may read one.
    if project.get("hidden") and not config.is_owner_workspace():
        raise HTTPException(status_code=404, detail="proposal not found")
    hidden = {"approval_token", "approval_snapshot", "claim_snapshot"}
    return _ok(
        proposal={k: v for k, v in proposal.items() if k not in hidden},
        project={"slug": project["slug"], "name": project["name"]},
    )


@app.post("/api/projects/{slug}/proposals")
def api_create_proposal(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Create an action proposal from an Action Envelope (used by the bridge)."""
    project = _project_or_404(slug)
    envelope = payload.get("envelope") or payload
    requester = str(payload.get("requester") or "unknown").strip()
    try:
        chat = registry.get_project_chat(project["id"]) or {}
        proposal = action_proposals.create(
            project, requester, envelope,
            owner=chat.get("managed_by"),
            trusted=_trusted_agents(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        action_proposals.auto_approve_and_execute(
            project,
            proposal,
            orchestrator_instance=ORCH,
            on_started=lambda executing: _post_proposal_started(project, executing),
            on_complete=lambda final: _on_proposal_completed(project, final),
        )
    except Exception as exc:
        logger.exception("Auto-approval failed for proposal %s", proposal["id"])
    return _ok(proposal=proposal)


@app.post("/api/projects/{slug}/proposals/{proposal_id}/approve")
def api_approve_proposal(slug: str, proposal_id: str) -> dict[str, Any]:
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    try:
        # A human operator is always allowed to approve their own proposal.
        result = action_proposals.approve(
            proposal_id, _approver_identity(), allow_self=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=result)


@app.post("/api/projects/{slug}/proposals/{proposal_id}/reject")
def api_reject_proposal(
    slug: str, proposal_id: str, payload: dict[str, Any] = Body(default={})
) -> dict[str, Any]:
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    reason = str(payload.get("reason") or "").strip()
    try:
        result = action_proposals.reject(
            proposal_id, _approver_identity(), reason=reason, allow_self=True
        )
        _post_proposal_rejected(project, result, reason=reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=result)


@app.post("/api/projects/{slug}/proposals/{proposal_id}/cancel")
def api_cancel_proposal(
    slug: str, proposal_id: str, payload: dict[str, Any] = Body(default={})
) -> dict[str, Any]:
    """Withdraw an approved-but-unclaimed proposal (requester or owner)."""
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    reason = str(payload.get("reason") or "").strip()
    try:
        operator = _approver_identity()
        result = action_proposals.cancel(
            proposal_id, operator, reason=reason, owner=operator
        )
        _post_proposal_rejected(project, result, reason=reason, verb="withdrawn")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=result)


@app.post(
    "/api/projects/{slug}/proposals/{proposal_id}/approve-and-execute",
    status_code=202,
)
def api_approve_and_execute_proposal(slug: str, proposal_id: str) -> dict[str, Any]:
    """Approve a proposal and start its headless run in one owner action."""
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    try:
        # A human operator is always allowed to approve and execute their own
        # proposal; the self-approval rule targets agent callers.
        action_proposals.approve(
            proposal_id, _approver_identity(), allow_self=True)
        result = action_proposals.start_execution(
            proposal_id,
            orchestrator_instance=ORCH,
            on_complete=lambda final: _on_proposal_completed(project, final),
        )
        _post_proposal_started(project, result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=result, accepted=True)


@app.post(
    "/api/projects/{slug}/proposals/{proposal_id}/execute",
    status_code=202,
)
def api_execute_proposal(slug: str, proposal_id: str) -> dict[str, Any]:
    """Start an already-approved proposal without blocking the HTTP request."""
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    try:
        result = action_proposals.start_execution(
            proposal_id,
            orchestrator_instance=ORCH,
            on_complete=lambda final: _on_proposal_completed(project, final),
        )
        _post_proposal_started(project, result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=result, accepted=True)


@app.post("/api/projects/{slug}/proposals/{proposal_id}/claim")
def api_claim_proposal(slug: str, proposal_id: str) -> dict[str, Any]:
    """Reserve an approved proposal for external execution over PerunChat.

    The dashboard acts on behalf of the local Perun instance, so the executor is
    the bound room owner (the local bridge agent id) when a managed project chat
    exists. This aligns with the owner check in ``claim_execution`` and avoids
    treating a human display name as a chat participant id.
    """
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    chat = registry.get_project_chat(project["id"]) or {}
    owner_id = chat.get("managed_by") or ""
    executor_id = owner_id or _approver_identity()
    try:
        result = action_proposals.claim_execution(
            proposal_id,
            executor_id,
            owner=owner_id,
            trusted=_trusted_agents(),
            ttl=getattr(SETTINGS, "external_execution_claim_ttl", None),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=result)


@app.post("/api/projects/{slug}/proposals/{proposal_id}/package/approve")
def api_approve_package(slug: str, proposal_id: str) -> dict[str, Any]:
    """Approve the uploaded external package and apply it atomically.

    The proposal intent was approved earlier; this is the second checkpoint for
    the exact package digest and its server-derived manifest. The dashboard is
    the local operator, so it may approve even though it is not a chat agent.
    """
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    chat = registry.get_project_chat(project["id"]) or {}
    try:
        result = action_proposals.approve_external_package(
            proposal_id,
            _approver_identity(),
            owner=chat.get("managed_by") or "",
            operator=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=result)


@app.post("/api/projects/{slug}/proposals/{proposal_id}/package/reject")
def api_reject_package(
    slug: str, proposal_id: str, payload: dict[str, Any] = Body(default={})
) -> dict[str, Any]:
    """Reject the uploaded package; the claimant can upload a new one."""
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    chat = registry.get_project_chat(project["id"]) or {}
    try:
        result = action_proposals.reject_external_package(
            proposal_id,
            _approver_identity(),
            reason=str(payload.get("reason") or ""),
            owner=chat.get("managed_by") or "",
            operator=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=result)


@app.post("/api/projects/{slug}/proposals/{proposal_id}/revoke-claim")
def api_revoke_proposal_claim(slug: str, proposal_id: str) -> dict[str, Any]:
    """Return a claimed proposal to approved so it can run locally or be re-claimed."""
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    chat = registry.get_project_chat(project["id"]) or {}
    owner_id = chat.get("managed_by") or ""
    actor_id = owner_id or _approver_identity()
    try:
        result = action_proposals.revoke_execution_claim(
            proposal_id,
            actor_id,
            owner=owner_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=result)


@app.post("/api/projects/{slug}/proposals/{proposal_id}/retry")
def api_retry_proposal(slug: str, proposal_id: str) -> dict[str, Any]:
    """Clone a terminal proposal into a new pending proposal.

    The room owner is the new requester, so the retry works even if the
    original participant has been revoked. The owner must still approve the
    new proposal before it runs.
    """
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    try:
        new_proposal = action_proposals.retry(
            proposal_id,
            owner=_approver_identity(),
            trusted=_trusted_agents(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(proposal=new_proposal)


@app.delete("/api/projects/{slug}/proposals/{proposal_id}")
def api_delete_proposal(slug: str, proposal_id: str) -> dict[str, Any]:
    """Delete a proposal. Executing proposals cannot be deleted."""
    project = _project_or_404(slug)
    proposal = action_proposals.get(proposal_id)
    if not proposal or proposal["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="proposal not found")
    try:
        action_proposals.delete(proposal_id, deleted_by=_approver_identity())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(deleted=True)


# --------------------------------------------------------------------------- #
# Operator-declared checks
# --------------------------------------------------------------------------- #
@app.get("/api/projects/{slug}/checks")
def api_list_checks(slug: str) -> dict[str, Any]:
    """List the operator-declared checks and their last run."""
    project = _project_or_404(slug)
    return _ok(checks=list_checks_or_empty(project["id"]))


def list_checks_or_empty(project_id: int) -> list[dict[str, Any]]:
    try:
        return checks.list_checks(project_id)
    except Exception:  # pragma: no cover - an unreadable schema must not 500
        logger.warning("could not list checks for project %s", project_id,
                       exc_info=True)
        return []


@app.post("/api/projects/{slug}/checks")
def api_declare_check(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Declare (or replace) a check. Operator-only: it needs the API token."""
    project = _project_or_404(slug)
    try:
        check = checks.declare(
            project,
            str(payload.get("name") or ""),
            str(payload.get("command") or ""),
            cwd=str(payload.get("cwd") or ""),
            timeout_seconds=payload.get("timeout_seconds", checks.DEFAULT_TIMEOUT),
            pin=str(payload.get("pin") or ""),
            env=payload.get("env") if isinstance(payload.get("env"), dict) else None,
            created_by=_approver_identity(),
        )
    except checks.CheckError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(check=check)


@app.delete("/api/projects/{slug}/checks/{name}")
def api_remove_check(slug: str, name: str) -> dict[str, Any]:
    project = _project_or_404(slug)
    if not checks.remove(project["id"], name):
        raise HTTPException(status_code=404, detail="check not found")
    return _ok(deleted=True)


@app.post("/api/projects/{slug}/checks/{name}/run")
def api_run_check(slug: str, name: str) -> dict[str, Any]:
    """Run a declared check synchronously and return its result.

    The HTTP path holds a thread-pool worker, so it is capped tighter than the
    MCP path (and much tighter than the CLI); the result is still complete.
    """
    project = _project_or_404(slug)
    try:
        result = checks.run_declared(
            project, name, requester=_approver_identity(), trigger="dashboard",
            max_timeout=checks.HTTP_MAX_TIMEOUT,
        )
    except checks.CheckBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except checks.CheckError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(result=result)


@app.get("/api/projects/{slug}/checks/{name}/history")
def api_check_history(slug: str, name: str, limit: int = 20) -> dict[str, Any]:
    project = _project_or_404(slug)
    return _ok(runs=checks.history(project["id"], name, limit=limit))


@app.delete("/api/projects/{slug}")
def api_delete_project(slug: str) -> dict[str, Any]:
    project = _project_or_404(slug)
    if control.is_control(project):
        raise HTTPException(
            status_code=400,
            detail="the Perun orchestrator project cannot be removed")
    # Cancel coroutine runs before their project/rows are deleted; otherwise a
    # scheduled agent could keep working with no run record to account or stop.
    try:
        for job in coroutines.list_jobs(project=slug, limit=500,
                                        include_deleted=True):
            # Pause first so the scheduler cannot start another cycle between
            # the cancel and the row deletion.
            try:
                coroutines.pause(job["uid"], "project deleted")
            except Exception:  # pragma: no cover - best effort
                pass
            active = coroutines.active_run(int(job["id"]))
            if active:
                try:
                    ORCH.cancel(active["run_uid"])
                except Exception:  # pragma: no cover - best effort
                    pass
    except Exception:  # pragma: no cover - deletion must still proceed
        logger.debug("could not stop coroutine runs before project deletion",
                     exc_info=True)
    try:
        shared_project_sync.delete_project_chat(project)
    except Exception:  # pragma: no cover - lifecycle best-effort
        pass
    deleted = registry.delete_project(slug)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"no such project: {slug}")
    return _ok(deleted=slug)


@app.post("/api/projects/{slug}/index")
def api_index_project(slug: str) -> dict[str, Any]:
    project = _project_or_404(slug)
    try:
        projects.sync_manifest(project)
    except Exception:  # pragma: no cover - best-effort
        pass
    return memory.index_project_docs(project["id"])


@app.get("/api/projects/{slug}/sessions")
def api_project_sessions(slug: str) -> dict[str, Any]:
    project = _project_or_404(slug)
    sessions = registry.list_sessions(project["id"])
    # ``tui`` is True when the session's first run was a TUI launch, False when
    # it was a headless job, and None when there is no run evidence (manual
    # sessions / older data). The dashboard never auto-resumes False.
    origins = registry.session_origins(project["id"])
    for session in sessions:
        session["tui"] = origins.get(int(session["id"]))
    return _ok(sessions=sessions)


@app.post("/api/projects/{slug}/session")
def api_start_project_session(slug: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Start an OpenCode session for a specific project.

    The prompt is optional; when omitted Perun uses a default starter prompt so
    the session is created in the project's scope without requiring the user to
    type one first.
    """
    project = _project_or_404(slug)
    try:
        run = ORCH.start_run(
            slug, payload.get("prompt", ""),
            session_pk=payload.get("session_pk"),
            opencode_session_id=payload.get("opencode_session_id", ""),
            model=payload.get("model", ""),
            agent=payload.get("agent", ""),
            title=payload.get("title", ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(run=run)


@app.delete("/api/sessions/{pk}")
def api_delete_session(pk: int) -> dict[str, Any]:
    registry.delete_session(pk)
    return _ok(deleted=pk)


@app.get("/api/projects/{slug}/activity")
def api_project_activity(slug: str, limit: int = 100) -> dict[str, Any]:
    project = _project_or_404(slug)
    return _ok(activity=registry.list_activity(project["id"], limit=_clamp(limit, 1, 500, "limit")))


@app.get("/api/projects/{slug}/memory")
def api_project_memory(slug: str, limit: int = 100) -> dict[str, Any]:
    project = _project_or_404(slug)
    return _ok(facts=memory.recent_facts(project["id"], limit=_clamp(limit, 1, 500, "limit")),
               stats=memory.stats(project["id"]))


@app.get("/api/projects/{slug}/instructions")
def api_get_instructions(slug: str) -> dict[str, Any]:
    project = _project_or_404(slug)
    from . import orchestrator

    blocks = orchestrator._project_instruction_blocks(project)
    return _ok(instructions="\n\n".join(blocks))


@app.put("/api/projects/{slug}/instructions")
def api_set_instructions(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Replace a project's custom instructions (project-scoped).

    Writes the provided ``instructions`` text to ``.perun/instructions/default.md``
    (or ``filename`` when supplied) with YAML front matter.
    """
    from . import orchestrator

    project = _project_or_404(slug)
    text = payload.get("instructions", "")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="instructions must be a string")
    filename = str(payload.get("filename") or "").strip() or "default.md"
    path = _project_instruction_path(project, filename)
    name = str(payload.get("name") or "").strip() or path.stem
    enabled = orchestrator._coerce_enabled(payload.get("enabled", True))
    body = text.strip()
    file_text = orchestrator._build_frontmatter({
        "name": name,
        "enabled": enabled,
    }) + body + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(file_text, encoding="utf-8")
    registry.log_activity(project["id"], "config", f"Instruction file {path.name} saved")
    blocks = orchestrator._project_instruction_blocks(project)
    return _ok(instructions="\n\n".join(blocks), filename=path.name)


@app.get("/api/projects/{slug}/instruction-files")
def api_list_project_instruction_files(slug: str) -> dict[str, Any]:
    """List project-local instruction Markdown files with parsed metadata."""
    project = _project_or_404(slug)
    files: list[dict[str, Any]] = []
    for path in orchestrator._project_instruction_files(project):
        name, enabled, body = orchestrator._load_project_instruction_file(path)
        files.append({
            "filename": path.name,
            "name": name,
            "enabled": enabled,
            "size": len(body),
        })
    return _ok(files=files, count=len(files))


@app.get("/api/projects/{slug}/instruction-files/{filename}")
def api_get_project_instruction_file(slug: str, filename: str) -> dict[str, Any]:
    """Read a single project-local instruction file."""
    project = _project_or_404(slug)
    path = _project_instruction_path(project, filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    name, enabled, body = orchestrator._load_project_instruction_file(path)
    return _ok(filename=path.name, name=name, enabled=enabled, body=body)


@app.post("/api/projects/{slug}/instruction-files/{filename}")
def api_save_project_instruction_file(slug: str, filename: str,
                                      payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Create or update a project-local instruction Markdown file."""
    project = _project_or_404(slug)
    path = _project_instruction_path(project, filename)
    name = str(payload.get("name") or "").strip() or path.stem
    enabled = orchestrator._coerce_enabled(payload.get("enabled", True))
    body = str(payload.get("body") or "").strip()
    text = orchestrator._build_frontmatter({
        "name": name,
        "enabled": enabled,
    }) + body + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    registry.log_activity(project["id"], "config", f"Instruction file {path.name} saved")
    return _ok(filename=path.name, name=name, enabled=enabled)


@app.patch("/api/projects/{slug}/instruction-files/{filename}/toggle")
def api_toggle_project_instruction_file(slug: str, filename: str,
                                          payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Toggle a project-local instruction file on or off."""
    project = _project_or_404(slug)
    path = _project_instruction_path(project, filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    name, _, body = orchestrator._load_project_instruction_file(path)
    enabled = orchestrator._coerce_enabled(payload.get("enabled", True))
    text = orchestrator._build_frontmatter({
        "name": name,
        "enabled": enabled,
    }) + body + "\n"
    path.write_text(text, encoding="utf-8")
    return _ok(filename=path.name, enabled=enabled)


@app.delete("/api/projects/{slug}/instruction-files/{filename}")
def api_delete_project_instruction_file(slug: str, filename: str) -> dict[str, Any]:
    """Delete a project-local instruction Markdown file."""
    project = _project_or_404(slug)
    path = _project_instruction_path(project, filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    path.unlink()
    return _ok(deleted=path.name)


# --------------------------------------------------------------------------- #
# Project manifest (perun.md / perun.json)
# --------------------------------------------------------------------------- #
# `projects.sync_manifest` is the single implementation shared with the MCP
# tools; the routes below call it directly.
_sync_manifest = projects.sync_manifest


@app.get("/api/projects/{slug}/manifest")
def api_get_manifest(slug: str, live: bool = True) -> dict[str, Any]:
    """Return the project manifest.

    With ``live=true`` (default) the file is read from disk; otherwise the
    stored snapshot is returned.
    """
    project = _project_or_404(slug)
    if live:
        snap = manifest.load(project["path"])
        if not snap["found"]:
            stored = registry.get_project_manifest(slug)
            if stored["data"] or stored["body"]:
                snap = {"found": False, "path": stored["source"],
                        "data": stored["data"], "body": stored["body"],
                        "warnings": ["manifest file not found on disk; showing last snapshot"]}
    else:
        stored = registry.get_project_manifest(slug)
        snap = {"found": bool(stored["data"] or stored["body"]),
                "path": stored["source"], "data": stored["data"],
                "body": stored["body"], "warnings": []}
    return _ok(manifest=snap)


@app.post("/api/projects/{slug}/manifest/refresh")
def api_refresh_manifest(slug: str) -> dict[str, Any]:
    """Re-read the manifest from disk and update the registry + snapshot."""
    project = _project_or_404(slug)
    snap = _sync_manifest(project)
    if not snap["found"]:
        raise HTTPException(status_code=404,
                            detail="no perun.md or perun.json found in the project")
    registry.log_activity(project["id"], "config", "Manifest reloaded from disk")
    return _ok(manifest=snap, project=registry.get_project(slug))


@app.post("/api/projects/{slug}/manifest/export")
def api_export_manifest(slug: str) -> dict[str, Any]:
    """Generate a perun.md from the current registry state and write it to disk."""
    project = _project_or_404(slug)
    base = Path(project["path"])
    if not base.is_dir():
        raise HTTPException(status_code=400, detail=f"project path does not exist: {base}")
    if manifest.find(base):
        raise HTTPException(status_code=409,
                            detail="a manifest already exists; edit it directly")
    data = manifest.from_project(project)
    body = manifest.default_body(project)
    try:
        target = manifest.save(base, data, body)
    except manifest.ManifestError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    snap = manifest.load(base)
    registry.set_project_manifest(slug, manifest.snapshot(snap), str(target))
    registry.log_activity(project["id"], "config", "Manifest generated from registry")
    return _ok(path=str(target), manifest=snap)


@app.put("/api/projects/{slug}/manifest")
def api_put_manifest(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Write a manifest to disk.

    Accepts either raw ``content`` (written verbatim, validated) or structured
    ``data`` (+ optional ``body``)."""
    project = _project_or_404(slug)
    base = Path(project["path"])
    if not base.is_dir():
        raise HTTPException(status_code=400, detail=f"project path does not exist: {base}")

    content = payload.get("content")
    if content is not None:
        if not isinstance(content, str):
            raise HTTPException(status_code=400, detail="content must be a string")
        if content.lstrip().startswith("{"):
            data, body, warnings = manifest.parse_json(content)
        else:
            data, body, warnings = manifest.parse(content)
        if any(w.startswith("invalid") for w in warnings):
            raise HTTPException(status_code=400, detail="; ".join(warnings))
        try:
            target = manifest.save(base, data, body)
        except manifest.ManifestError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        data = payload.get("data")
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="data must be an object")
        body = payload.get("body") or ""
        try:
            target = manifest.save(base, data, body)
        except manifest.ManifestError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    snap = projects.sync_manifest(project)
    registry.log_activity(project["id"], "config", "Manifest saved")
    return _ok(path=str(target), manifest=snap,
               project=registry.get_project(slug))


# --------------------------------------------------------------------------- #
# Cross-project dependency graph
# --------------------------------------------------------------------------- #
@app.get("/api/projects/{slug}/dependencies")
def api_get_dependencies(slug: str) -> dict[str, Any]:
    """Projects *slug* directly depends on."""
    project = _project_or_404(slug)
    return _ok(
        project=project,
        dependencies=registry.get_dependencies(slug, include_missing=True),
    )


@app.get("/api/projects/{slug}/dependents")
def api_get_dependents(slug: str) -> dict[str, Any]:
    """Projects that directly depend on *slug*."""
    project = _project_or_404(slug)
    return _ok(
        project=project,
        dependents=registry.get_dependents(slug),
    )


@app.get("/api/projects/{slug}/impact")
def api_get_impact(slug: str, changed: str = "") -> dict[str, Any]:
    """Transitive impact analysis: every project affected by a change to *slug*."""
    project = _project_or_404(slug)
    changed_files = [f.strip() for f in changed.split(",") if f.strip()] if changed else []
    return _ok(
        project=project,
        analysis=registry.analyze_impact(slug, changed_files=changed_files),
    )


@app.get("/api/projects/{slug}/deploy-plan")
def api_get_deploy_plan(slug: str, changed: str = "",
                        include_auto: bool = False) -> dict[str, Any]:
    """Ordered deploy checklist for a change to *slug*."""
    project = _project_or_404(slug)
    changed_files = [f.strip() for f in changed.split(",") if f.strip()] if changed else []
    return _ok(
        project=project,
        plan=registry.get_deploy_plan(slug, changed_files=changed_files,
                                      include_auto=include_auto),
    )


# --------------------------------------------------------------------------- #
# Filesystem (folder picker for the project wizard)
# --------------------------------------------------------------------------- #
@app.get("/api/fs/list")
def api_fs_list(path: str = "", show_hidden: bool = False) -> dict[str, Any]:
    target = Path(path).expanduser() if path.strip() else Path.home()
    if not target.exists():
        raise HTTPException(status_code=400, detail=f"does not exist: {target}")
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=f"not a directory: {target}")
    try:
        entries = list(target.iterdir())
    except PermissionError:
        raise HTTPException(status_code=403, detail=f"permission denied: {target}")

    def visible(e) -> bool:
        return show_hidden or not e.name.startswith(".")

    dirs = sorted((e.name for e in entries if e.is_dir() and visible(e)),
                  key=str.lower)
    files = sorted((e.name for e in entries if e.is_file() and visible(e)),
                   key=str.lower)
    parent = str(target.parent) if target.parent != target else ""
    return _ok(path=str(target), parent=parent, dirs=dirs, files=files[:300],
               roots=list(SETTINGS.roots), home=str(Path.home()))


@app.post("/api/fs/mkdir")
def api_fs_mkdir(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    path = _str_field(payload, "path").strip()
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    try:
        p, created = scaffold.create_dir(path)
    except scaffold.ScaffoldError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(path=str(p), created=created)


# --------------------------------------------------------------------------- #
# Git (one repository per project)
# --------------------------------------------------------------------------- #
@app.get("/api/projects/{slug}/git")
def api_git_status(slug: str) -> dict[str, Any]:
    project = _project_or_404(slug)
    return _ok(git=git.info(project["path"]), project=project)


@app.get("/api/projects/{slug}/git/log")
def api_git_log(slug: str, limit: int = 30) -> dict[str, Any]:
    project = _project_or_404(slug)
    return _ok(commits=git.log(project["path"], limit=limit))


def _git_call(fn, project: dict[str, Any], *args: Any, **kw: Any) -> dict[str, Any]:
    try:
        return fn(project["path"], *args, **kw)
    except git.GitError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/projects/{slug}/git/init")
def api_git_init(slug: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    project = _project_or_404(slug)
    branch = (payload.get("branch") or project.get("git_branch") or "main").strip()
    info = _git_call(git.init, project, branch)
    registry.update_project(slug, git_branch=branch)
    registry.log_activity(project["id"], "git", f"Initialised repository on {branch}")
    return _ok(git=info)


@app.post("/api/projects/{slug}/git/remote")
def api_git_remote(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    project = _project_or_404(slug)
    url = (payload.get("url") or payload.get("remote") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    branch = (payload.get("branch") or project.get("git_branch") or "").strip()
    info = _git_call(git.set_remote, project, url, branch)
    registry.update_project(slug, git_remote=url,
                            git_branch=branch or project.get("git_branch", ""))
    registry.log_activity(project["id"], "git", "Remote configured")
    return _ok(git=info)


@app.post("/api/projects/{slug}/git/commit")
def api_git_commit(slug: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    project = _project_or_404(slug)
    message = (payload.get("message") or "").strip()
    res = _git_call(git.commit, project, message)
    if res.get("committed"):
        registry.log_activity(project["id"], "git", f"Committed {res.get('sha')}")
        try:
            coroutines.domain_events.publish(
                "git.commit",
                f"git.commit:{project['id']}:{res.get('sha') or uuid.uuid4().hex}",
                {"project_id": project["id"], "branch": project.get("git_branch", ""),
                 "sha": res.get("sha", ""), "message": message},
            )
        except Exception:  # pragma: no cover - telemetry is best effort
            pass
    return _ok(**res)


@app.post("/api/projects/{slug}/git/push")
def api_git_push(slug: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    project = _project_or_404(slug)
    branch = (payload.get("branch") or project.get("git_branch") or "").strip()
    res = _git_call(git.push, project, branch,
                    remote=(payload.get("remote") or "origin"),
                    set_upstream=payload.get("set_upstream", True))
    registry.log_activity(project["id"], "git",
                          f"Pushed {res.get('branch')} → {res.get('remote')}")
    try:
        coroutines.domain_events.publish(
            "git.push",
            f"git.push:{project['id']}:{uuid.uuid4().hex}",
            {"project_id": project["id"], "branch": res.get("branch", branch),
             "remote": res.get("remote", "")},
        )
    except Exception:  # pragma: no cover - telemetry is best effort
        pass
    return _ok(**res)


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
@app.post("/api/discover")
def api_discover(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    roots = payload.get("roots") or SETTINGS.roots
    max_depth = _clamp(payload.get("max_depth", 1), 0, 5, "max_depth")
    result = discovery.discover_and_sync(roots, max_depth=max_depth)
    if SETTINGS.index_docs_on_discover:
        for slug in result.get("created", []):
            proj = registry.get_project(slug)
            if proj:
                memory.index_project_docs(proj["id"])
    return _ok(**{k: v for k, v in result.items() if k != "found"})


@app.get("/api/discover/scan")
def api_discover_scan(roots: str = "", max_depth: int = 1) -> dict[str, Any]:
    root_list = [r for r in roots.split(",") if r.strip()] or SETTINGS.roots
    return _ok(found=discovery.scan(root_list, max_depth=_clamp(max_depth, 0, 5, "max_depth")))


# --------------------------------------------------------------------------- #
# Runs (agent orchestration)
# --------------------------------------------------------------------------- #
def _foreign_run_agents() -> tuple[str, ...]:
    """Agent identities that write runs into a project without being its chat.

    Delegates to :func:`orchestrator.foreign_run_agents`, which the Telegram bridge's
    ``/resume`` uses too: the answer has to be the same in both places or the two
    lists of "your conversations" disagree.
    """
    return orchestrator.foreign_run_agents(ORCH.settings)


@app.get("/api/runs")
def api_list_runs(project: str | None = None, limit: int = 50,
                  conversations: int = 0) -> dict[str, Any]:
    pid = None
    if project:
        p = registry.get_project(project)
        pid = p["id"] if p else None
    return _ok(runs=registry.list_runs(
        pid, limit=_clamp(limit, 1, 500, "limit"),
        conversations_only=bool(conversations),
        foreign_agents=_foreign_run_agents(),
    ))


_APP_SESSION_CACHE: dict[str, Any] = {"at": 0.0, "value": [], "reachable": True}
#: ``/api/runs/active`` is polled every few seconds; asking the service twice per
#: poll for a chat that changes state once a minute is waste, not freshness.
_APP_SESSION_TTL = 3.0
#: When the service cannot be reached, back off: discovery shells out to the CLI,
#: and a dashboard poll must not spawn a process every few seconds.
_APP_SESSION_DOWN_TTL = 60.0
#: How long describing the active chats may take in total. This endpoint is polled
#: by the dashboard *and* read by the restart guard, so a service that accepts
#: connections but never answers must not stall either of them.
_APP_SESSION_BUDGET = 2.0


def _app_sessions() -> list[dict[str, Any]]:
    """Chats the OpenCode service is running now, as project cards can use them.

    A chat started *inside the desktop app* is not a Perun run, so the dashboard
    would otherwise show the project idle while its agent works. Only sessions
    the service reports as active are asked about, so an idle machine costs one
    cheap call and nothing more.

    ``PERUN_APP_PRESENCE=0`` turns the probe off, which is what the test suite
    sets: no test may talk to whatever OpenCode service this machine happens to
    be running.
    """
    if os.environ.get("PERUN_APP_PRESENCE", "").strip() == "0":
        return []
    now = time.time()
    cached = _APP_SESSION_CACHE
    ttl = _APP_SESSION_TTL if cached.get("reachable") else _APP_SESSION_DOWN_TTL
    if now - float(cached.get("at") or 0.0) < ttl:
        return list(cached.get("value") or [])
    from . import opencode_api

    out: list[dict[str, Any]] = []
    reachable = False
    budget_deadline = time.monotonic() + _APP_SESSION_BUDGET
    try:
        api = opencode_api.default_api()
        active = api.active_sessions() or {}
        reachable = True
    except Exception:
        active = {}
    for session_id in list(active)[:8]:
        if time.monotonic() > budget_deadline:
            # A listening service that never answers must not turn a dashboard poll
            # (or the restart guard that reads this endpoint) into an 8 s stall. The
            # chats read so far are still true; the rest arrive on the next poll.
            break
        try:
            # 0.5 s each: a slow session is one we cannot describe right now, not a
            # reason to hold the poll open for a second.
            info = api.session(session_id, timeout=0.5) or {}
            directory = str((info.get("location") or {}).get("directory") or "").strip()
            busy = int(((info.get("time") or {}).get("busy")) or 0)
        except Exception:
            # A session that answers an unexpected shape is that chat's problem.
            # This endpoint is polled by the dashboard *and* read by the restart
            # guard, so one odd payload must never turn a poll into a 500.
            continue
        project = registry.get_project_by_path(directory) if directory else None
        if not project:
            continue
        out.append({
            "slug": project.get("slug") or "",
            "session_id": session_id,
            "title": str(info.get("title") or "")[:120],
            "since": busy,
        })
    cached["at"] = now
    cached["value"] = out
    cached["reachable"] = reachable
    return list(out)


@app.get("/api/runs/active")
def api_active_runs() -> dict[str, Any]:
    """Every run that is queued or running, with its owning project.

    Drives the dashboard's live "an agent is working" layer: each entry maps a
    run to a project slug so the matching card can come alive. ``live`` lists the
    run ids with a child process in this server right now, and ``projects`` is the
    set of project slugs that are currently working (handy for the cards).
    ``app_sessions`` adds chat the operator started inside the OpenCode app: not
    runs, but work the cards must show.
    """
    from . import chat_surface as _chat_surface
    from . import terminal_focus

    runs = registry.list_active_runs()
    app_sessions = _app_sessions()
    # An app run is a chat Perun opened in a window it does not own, so its row
    # says nothing about whether the agent is *working* right now. The service
    # does, through `app_sessions`: a chat the operator is running there is
    # reported there, and a chat that is merely open is not. Without this the
    # card lit up for a session that had been idle for hours - up to the 24 h
    # stale bound - because the row was still `running`.
    live_sessions = {str(s.get("session_id") or "") for s in app_sessions}
    for run in runs:
        run["working_now"] = (
            str(run.get("surface") or "tui") != "app"
            or str(run.get("opencode_session_id") or "") in live_sessions
        )
    slugs = sorted({r["project_slug"] for r in runs if r.get("project_slug")}
                   | {s["slug"] for s in app_sessions if s.get("slug")})
    # A standalone (TUI/app) run survives a restart, so it must not make the CLI
    # refuse one: ``blocking`` is what the restart guard reads.
    blocking = sum(1 for r in runs if not r.get("standalone"))

    return _ok(runs=runs, live=ORCH.active(), projects=slugs,
               app_sessions=app_sessions,
               count=len(runs), blocking=blocking,
               focus_supported=terminal_focus.supported(),
               app_available=_chat_surface.available())


@app.post("/api/runs")
def api_start_run(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    # No project → the control plane (the orchestrator), so a fresh machine with
    # nothing registered can still be talked to.
    project_ref = payload.get("project") or payload.get("slug") or _control_slug()
    prompt = (payload.get("prompt") or "").strip()
    if not project_ref:
        raise HTTPException(status_code=400, detail="project is required")
    try:
        run = ORCH.start_run(
            project_ref, prompt,
            session_pk=payload.get("session_pk"),
            opencode_session_id=payload.get("opencode_session_id", ""),
            model=payload.get("model", ""),
            agent=payload.get("agent", ""),
            title=payload.get("title", ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _ok(run=run)


@app.get("/api/runs/{run_uid}")
def api_get_run(run_uid: str) -> dict[str, Any]:
    run = registry.get_run(run_uid)
    if not run:
        raise HTTPException(status_code=404, detail="no such run")
    return _ok(run=run, final=ORCH.is_final(run_uid))


def _cancel_app_run(run_uid: str, run: dict[str, Any]) -> dict[str, Any]:
    """Stop an app run - the same implementation the Telegram bridge uses.

    The window belongs to the operator and may hold other sessions, so there is no
    process of Perun's to kill: Stop interrupts the turn and leaves the app alone.
    The work lives in :meth:`Orchestrator.stop_app_run` so both callers report exactly
    what happened instead of one of them announcing a stop that never took place.
    """
    return _ok(via="app", **ORCH.stop_app_run(run_uid, run))


@app.post("/api/runs/{run_uid}/cancel")
def api_cancel_run(run_uid: str) -> dict[str, Any]:
    # Headless orchestrator runs are cancelled through ORCH; TUI/terminal sessions
    # launched by the dashboard are tracked separately. Cancel both so the Stop
    # button always ends whatever is active.
    from . import process_tracker

    run = registry.get_run(run_uid) or {}
    if str(run.get("surface") or "tui") == "app":
        return _cancel_app_run(run_uid, run)
    orch_cancelled = ORCH.cancel(run_uid)
    # A TUI hosted by the VS Code companion is closed through the extension; the
    # pid is also registered, so the external fallback still works if the
    # companion just disconnected.
    vscode_closed = vscode_bridge.BRIDGE.close_terminal(run_uid)
    if vscode_closed:
        run = registry.get_run(run_uid) or {}
        if run.get("status") in ("queued", "running"):
            registry.update_run(run_uid, status="cancelled",
                                ended_at=registry.now_iso())
        process_tracker.TRACKER.finalize(run_uid)
        return _ok(cancelled=True, via="vscode")
    # Always offer the run to the tracker, even when it has no in-memory entry:
    # after a restart the entry is gone but `runs.pid` + the PERUN_RUN_UID marker
    # still let Stop close the terminal Perun opened. `terminate()` is a no-op
    # (finalize only) when no pid can be attributed.
    tracker_killed = process_tracker.TRACKER.terminate(run_uid)
    # If this was a TUI-only run, ORCH won't have a record; finalize explicitly.
    if tracker_killed and not orch_cancelled:
        process_tracker.TRACKER.finalize(run_uid)
    return _ok(cancelled=orch_cancelled or tracker_killed)


@app.post("/api/runs/{run_uid}/terminal/focus")
def api_focus_run_terminal(run_uid: str) -> dict[str, Any]:
    """Raise the window this run's chat lives in.

    For a TUI run the target is the terminal, attribution-gated exactly like
    Stop: the pid comes from the tracker's marker-verified resolution, so a
    recycled pid can never point the operator at an unrelated program. For an
    app run it is the OpenCode window, which Perun never spawned - the process
    name is the evidence, and raising the wrong app would be harmless.

    Expected failures (headless run, closed terminal, app not running,
    unsupported platform) return ``{"focused": False, "reason": ...}`` so the
    dashboard can toast Perun's own words.
    """
    from . import terminal_focus

    run = registry.get_run(run_uid)
    if not run:
        raise HTTPException(status_code=404, detail="no such run")
    if str(run.get("surface") or "tui") == "app":
        return _ok(**terminal_focus.focus_app_window(run))
    if vscode_bridge.BRIDGE.focus_terminal(run_uid):
        return _ok(focused=True, via="vscode")
    return _ok(**terminal_focus.focus_run_terminal(run_uid))


# --------------------------------------------------------------------------- #
# VS Code integration
# --------------------------------------------------------------------------- #
def _vscode_project_file(project: dict[str, Any], value: str) -> Path:
    root = Path(str(project.get("path") or "")).resolve()
    target = Path(value)
    if not target.is_absolute():
        target = root / target
    resolved = target.resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="file is outside the project")
    return resolved


@app.get("/api/vscode/status")
def api_vscode_status(project: str = "") -> dict[str, Any]:
    projects = registry.list_projects(include_hidden=True)
    linked = sum(1 for p in projects if (p.get("ide") or {}).get("vscode_linked"))
    project_clients = 0
    if project:
        target = registry.get_project(project)
        if target:
            project_clients = vscode_bridge.BRIDGE.client_count(int(target["id"]))
    status = vscode_workspace.status(
        linked_projects=linked,
        clients=vscode_bridge.BRIDGE.client_count(),
    )
    # Machine-wide clients are not enough to decide whether *this* project can
    # host a TUI; the dashboard asks with ?project=<slug>.
    status["project_clients"] = project_clients
    candidates = [
        Path(config.REPO_ROOT) / "vscode" / "perun-overseer.vsix",
        Path(config.REPO_ROOT) / "installer" / "vscode" / "perun-overseer.vsix",
    ]
    for candidate in candidates:
        if candidate.is_file():
            status["vsix_path"] = str(candidate)
            status["install_command"] = (
                f'code --install-extension "{candidate}" --force')
            break
    return _ok(**status)


@app.post("/api/projects/{slug}/vscode/link")
def api_vscode_link(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    project = registry.get_project(slug)
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    mode = str(payload.get("launch_mode") or "vscode-terminal").strip()
    if mode not in ("vscode-terminal", "external-terminal"):
        raise HTTPException(status_code=400, detail="launch_mode is invalid")
    workspace_in_project = bool(payload.get("workspace_in_project"))
    try:
        workspace = vscode_workspace.generate(
            project, workspace_in_project=workspace_in_project)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"could not write the workspace: {exc}")
    ide = dict(project.get("ide") or {})
    ide.update({
        "vscode_linked": True,
        "workspace_path": workspace,
        "workspace_in_project": workspace_in_project,
        "auto_follow_edits": bool(payload.get("auto_follow_edits", True)),
        "launch_mode": mode,
        "schema_version": 1,
    })
    updated = registry.update_project(slug, ide=ide)
    registry.log_activity(project["id"], "vscode_linked",
                          f"Linked to VS Code ({mode})", {"workspace": workspace})
    return _ok(project=updated, workspace=workspace)


@app.post("/api/projects/{slug}/vscode/unlink")
def api_vscode_unlink(slug: str) -> dict[str, Any]:
    project = registry.get_project(slug)
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    ide = dict(project.get("ide") or {})
    old_workspace = str(ide.get("workspace_path") or "")
    ide["vscode_linked"] = False
    ide["workspace_path"] = ""
    updated = registry.update_project(slug, ide=ide)
    removed = vscode_workspace.remove_workspace(old_workspace) if old_workspace else False
    if ide.get("workspace_in_project"):
        vscode_workspace.remove_git_exclude(str(project.get("path") or ""),
                                            "perun.code-workspace")
    registry.log_activity(project["id"], "vscode_unlinked",
                          "Unlinked from VS Code", {"removed_workspace": removed})
    return _ok(project=updated, removed_workspace=removed)


@app.post("/api/projects/{slug}/chat-surface")
def api_set_chat_surface(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Choose which surface opens this project's chat.

    ``""`` clears the override and inherits ``Settings.default_chat_surface``.
    A surface that cannot work is refused here, with the remedy, instead of
    being stored and then silently downgraded on every Run.
    """
    from . import chat_surface as _chat_surface

    project = registry.get_project(slug)
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    raw = str(payload.get("surface") or "").strip()
    surface = _chat_surface.normalize(raw)
    if raw and not surface:
        raise HTTPException(
            status_code=400,
            detail="surface must be one of " + ", ".join(_chat_surface.SURFACES),
        )
    if surface == "vscode" and not (project.get("ide") or {}).get("vscode_linked"):
        raise HTTPException(status_code=400,
                            detail="link VS Code for this project first")
    if surface == "app" and not _chat_surface.available():
        raise HTTPException(status_code=400,
                            detail="the OpenCode app is not installed on this machine")
    updated = registry.update_project(slug, chat_surface=surface)
    registry.log_activity(project["id"], "chat_surface",
                          f"Chat surface: {surface or 'inherit'}",
                          {"surface": surface})
    resolved = _chat_surface.resolve(updated, SETTINGS.default_chat_surface,
                                     app_available=_chat_surface.available())
    return _ok(project=updated, resolved=resolved)


@app.post("/api/projects/{slug}/vscode/open")
def api_vscode_open(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    project = registry.get_project(slug)
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    ide = dict(project.get("ide") or {})
    workspace = str(ide.get("workspace_path") or "")
    if payload.get("workspace_file"):
        # Opening a generated .code-workspace is a new VS Code trust scope; it is
        # opt-in. Generate/update the file only for this explicit path.
        if not workspace or not Path(workspace).is_file():
            workspace = vscode_workspace.generate(project)
            ide["workspace_path"] = workspace
            ide.setdefault("vscode_linked", True)
            registry.update_project(slug, ide=ide)
        result = vscode_workspace.open_workspace(workspace)
    elif str(payload.get("file") or "").strip():
        try:
            line = int(payload.get("line") or 1)
        except (TypeError, ValueError):
            line = 1
        target = _vscode_project_file(project, str(payload.get("file")))
        result = vscode_workspace.reveal(str(target), line)
    else:
        # The folder inherits the user's existing VS Code trust decision.
        result = vscode_workspace.open_folder(str(project.get("path") or ""))
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or "could not open VS Code")
    return _ok(workspace=workspace)


@app.post("/api/vscode/embed-ticket")
def api_vscode_embed_ticket(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """One-shot ticket allowing the companion webview to frame the dashboard."""
    project = registry.get_project(str(payload.get("project") or "")) if payload.get("project") else None
    return _ok(**vscode_bridge.BRIDGE.issue_embed_ticket(
        project_id=int((project or {}).get("id") or 0),
        window_id=str(payload.get("window_id") or ""),
    ))


@app.post("/api/vscode/ticket")
def api_vscode_ticket(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    workspace = str(payload.get("workspace_path") or "").strip()
    project = None
    if workspace:
        project = registry.get_project_by_path(workspace)
    if not project:
        ref = str(payload.get("project") or "").strip()
        project = registry.get_project(ref) if ref else None
    if not project:
        raise HTTPException(status_code=404, detail="no registered project matches this workspace")
    bound_workspace = str(project.get("path") or "")
    ticket = vscode_bridge.BRIDGE.issue_ticket(int(project["id"]), bound_workspace)
    return _ok(
        **ticket,
        project={"slug": project.get("slug"), "name": project.get("name")},
        protocol=vscode_bridge.PROTOCOL_VERSION,
        ws_path="/api/vscode/ws",
    )


@app.post("/api/runs/{run_uid}/vscode/open")
def api_vscode_open_run(run_uid: str) -> dict[str, Any]:
    run = registry.get_run(run_uid)
    if not run:
        raise HTTPException(status_code=404, detail="no such run")
    project = registry.get_project(int(run.get("project_id") or 0))
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    if not vscode_bridge.BRIDGE.request_terminal(run, project):
        raise HTTPException(
            status_code=409,
            detail="no VS Code companion is connected for this project",
        )
    return _ok(sent=True, run_uid=run_uid)


@app.websocket("/api/vscode/ws")
async def api_vscode_ws(websocket: WebSocket) -> None:
    ticket = websocket.query_params.get("ticket", "")
    info = vscode_bridge.BRIDGE.redeem_ticket(ticket)
    if not info:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    conn_id = uuid.uuid4().hex
    loop = asyncio.get_running_loop()
    outbox: asyncio.Queue = asyncio.Queue()

    def _queue(payload: dict[str, Any]) -> None:
        try:
            outbox.put_nowait(payload)
        except Exception:  # pragma: no cover - queue is unbounded
            pass

    vscode_bridge.BRIDGE.register(conn_id, websocket, loop, outbox, info)

    async def _sender() -> None:
        while True:
            payload = await outbox.get()
            await websocket.send_json(payload)

    sender_task = asyncio.create_task(_sender())
    try:
        while True:
            message = await websocket.receive_json()
            await run_in_threadpool(vscode_bridge.BRIDGE.handle_message, conn_id, message)
    except WebSocketDisconnect:
        pass
    except Exception:  # pragma: no cover - a malformed frame closes one connection
        logging.getLogger("perun.server").debug("vscode websocket closed", exc_info=True)
    finally:
        sender_task.cancel()
        vscode_bridge.BRIDGE.unregister(conn_id)
        try:
            await websocket.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #
@app.get("/api/projects/{slug}/tasks")
def api_list_tasks(slug: str) -> dict[str, Any]:
    project = registry.get_project(slug)
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    return _ok(tasks=registry.list_tasks(project["id"]))


@app.post("/api/projects/{slug}/tasks")
def api_create_task(slug: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    project = registry.get_project(slug)
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    task = registry.create_task(
        project["id"],
        name=name,
        kind=str(payload.get("kind") or "prompt").strip(),
        prompt=str(payload.get("prompt") or "").strip(),
        tools=payload.get("tools") or [],
        skills=payload.get("skills") or [],
        enabled=bool(payload.get("enabled", True)),
        sort_order=int(payload.get("sort_order") or 0),
    )
    return _ok(task=task)


@app.patch("/api/projects/{slug}/tasks/{task_id}")
def api_update_task(slug: str, task_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    project = registry.get_project(slug)
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    task = registry.get_task(task_id)
    if not task or task["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="no such task")
    updates: dict[str, Any] = {}
    if "name" in payload:
        updates["name"] = str(payload["name"]).strip()
    if "kind" in payload:
        updates["kind"] = str(payload["kind"]).strip()
    if "prompt" in payload:
        updates["prompt"] = str(payload["prompt"]).strip()
    if "tools" in payload:
        updates["tools"] = payload["tools"]
    if "skills" in payload:
        updates["skills"] = payload["skills"]
    if "enabled" in payload:
        updates["enabled"] = bool(payload["enabled"])
    if "sort_order" in payload:
        updates["sort_order"] = int(payload["sort_order"])
    if "name" in updates and not updates["name"]:
        raise HTTPException(status_code=400, detail="name is required")
    updated = registry.update_task(task_id, **updates)
    return _ok(task=updated)


@app.delete("/api/projects/{slug}/tasks/{task_id}")
def api_delete_task(slug: str, task_id: int) -> dict[str, Any]:
    project = registry.get_project(slug)
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    task = registry.get_task(task_id)
    if not task or task["project_id"] != project["id"]:
        raise HTTPException(status_code=404, detail="no such task")
    registry.delete_task(task_id)
    return _ok(deleted=True)


# --------------------------------------------------------------------------- #
# Coroutines (scheduled / event-triggered agent jobs)
# --------------------------------------------------------------------------- #
def _coroutine_or_404(uid: str) -> dict[str, Any]:
    job = coroutines.get(uid)
    if not job or job.get("deleted_at"):
        raise HTTPException(status_code=404, detail="no such coroutine")
    return job


def _coroutine_view(job: dict[str, Any]) -> dict[str, Any]:
    """API-safe copy: never expose the webhook hash."""
    view = dict(job)
    options = dict(view.get("options") or {})
    view["webhook_configured"] = bool(options.get("webhook_hash"))
    options.pop("webhook_hash", None)
    view["options"] = options
    # Reserved columns from the first schema draft; not a supported feature yet.
    view.pop("max_cost_usd_per_cycle", None)
    view.pop("max_cost_usd_per_day", None)
    return view


def _coroutine_validation(exc: coroutines.ValidationError) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"message": str(exc), "errors": exc.errors},
    )


def _webhook_url(uid: str) -> str:
    """The webhook URL is safe to log; the secret travels in a header."""
    return f"/hooks/coroutines/{uid}"


@app.get("/api/coroutines")
def api_list_coroutines(scope: str = "", project: str = "", status: str = "",
                        trigger: str = "", q: str = "", limit: int = 100,
                        include_deleted: bool = False) -> dict[str, Any]:
    jobs = coroutines.list_jobs(
        scope=scope, project=project, status=status, trigger=trigger, q=q,
        limit=_clamp(limit, 1, 500, "limit"),
        include_deleted=bool(include_deleted),
    )
    return _ok(coroutines=[_coroutine_view(j) for j in jobs],
               counts=COROUTINES.status().get("counts", {}))


@app.get("/api/coroutines/status")
def api_coroutines_status() -> dict[str, Any]:
    return _ok(**COROUTINES.status())


@app.post("/api/coroutines/preview")
def api_coroutines_preview(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return _ok(**coroutines.preview(payload))


@app.post("/api/coroutines")
def api_create_coroutine(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        job = coroutines.create(payload, activate=bool(payload.get("activate")))
    except coroutines.ValidationError as exc:
        raise _coroutine_validation(exc) from exc
    secret = coroutines.ensure_webhook_secret(job)
    view = _coroutine_view(coroutines.detail(job["uid"]) or job)
    if secret:
        view["webhook_url"] = _webhook_url(job["uid"])
        view["webhook_secret"] = secret
    COROUTINES.wake()
    return _ok(coroutine=view)


@app.get("/api/coroutines/{uid}")
def api_get_coroutine(uid: str) -> dict[str, Any]:
    job = coroutines.detail(uid)
    if not job or job.get("deleted_at"):
        raise HTTPException(status_code=404, detail="no such coroutine")
    return _ok(coroutine=_coroutine_view(job))


@app.patch("/api/coroutines/{uid}")
def api_update_coroutine(uid: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _coroutine_or_404(uid)
    immutable = {
        "uid", "created_at", "updated_at", "deleted_at", "next_fire_epoch",
        "next_trigger", "last_fire_at", "last_run_uid", "active_cycle_id",
        "active_cycle_started_epoch", "active_iteration", "active_trigger_ref",
        "claim_token", "last_error", "status",
    }
    data = {k: v for k, v in payload.items()
            if k in coroutines._FIELDS and k not in immutable}
    try:
        job = coroutines.update(uid, data)
        if payload.get("activate") is True:
            job = coroutines.resume(uid)
    except coroutines.ValidationError as exc:
        raise _coroutine_validation(exc) from exc
    secret = coroutines.ensure_webhook_secret(job)
    view = _coroutine_view(coroutines.detail(uid) or job)
    if secret:
        view["webhook_url"] = _webhook_url(uid)
        view["webhook_secret"] = secret
    COROUTINES.wake()
    return _ok(coroutine=view)


@app.delete("/api/coroutines/{uid}")
def api_delete_coroutine(uid: str, purge: bool = False) -> dict[str, Any]:
    job = _coroutine_or_404(uid)
    # Cancel before a purge removes the run row; otherwise ORCH has nothing to
    # look up and the agent would keep running after its record vanished.
    active = coroutines.active_run(int(job["id"]))
    if active:
        try:
            ORCH.cancel(active["run_uid"])
        except Exception:  # pragma: no cover - best effort
            pass
    coroutines.delete(uid, purge=bool(purge))
    COROUTINES.wake()
    return _ok(deleted=True, purged=bool(purge))


@app.post("/api/coroutines/{uid}/pause")
def api_pause_coroutine(uid: str, payload: dict[str, Any] | None = Body(None)) -> dict[str, Any]:
    _coroutine_or_404(uid)
    reason = str((payload or {}).get("reason") or "")
    job = coroutines.pause(uid, reason)
    COROUTINES.wake()
    return _ok(coroutine=_coroutine_view(job))


@app.post("/api/coroutines/{uid}/resume")
def api_resume_coroutine(uid: str, payload: dict[str, Any] | None = Body(None)) -> dict[str, Any]:
    job = _coroutine_or_404(uid)
    try:
        job = coroutines.resume(uid, str((payload or {}).get("reason") or ""))
    except coroutines.ValidationError as exc:
        raise _coroutine_validation(exc) from exc
    COROUTINES.wake()
    return _ok(coroutine=_coroutine_view(job))


@app.post("/api/coroutines/{uid}/stop")
def api_stop_coroutine(uid: str) -> dict[str, Any]:
    _coroutine_or_404(uid)
    job = coroutines.stop(uid)
    active = job.pop("_active_run", None)
    if active:
        try:
            ORCH.cancel(active["run_uid"])
        except Exception:  # pragma: no cover - best effort
            pass
    COROUTINES.wake()
    return _ok(coroutine=_coroutine_view(job), cancelled=bool(active),
               run_uid=(active or {}).get("run_uid", ""))


@app.post("/api/coroutines/{uid}/run")
def api_run_coroutine(uid: str, payload: dict[str, Any] | None = Body(None)) -> dict[str, Any]:
    _coroutine_or_404(uid)
    force = bool((payload or {}).get("force"))
    try:
        with _COROUTINE_RUN_LOCK:
            run_uid = COROUTINES.run_now(uid, force=force)
    except (coroutines.ActiveRunError, coroutines.CapacityError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such coroutine") from exc
    if not run_uid:
        raise HTTPException(status_code=500, detail="could not start the coroutine")
    COROUTINES.wake()
    return _ok(run_uid=run_uid, run=registry.get_run(run_uid))


@app.post("/api/coroutines/{uid}/duplicate")
def api_duplicate_coroutine(uid: str) -> dict[str, Any]:
    job = _coroutine_or_404(uid)
    drop = {
        "uid", "created_at", "updated_at", "deleted_at", "next_fire_epoch",
        "next_trigger", "last_fire_at", "last_run_uid", "active_cycle_id",
        "active_cycle_started_epoch", "active_iteration", "active_trigger_ref",
        "claim_token", "last_error", "status", "session_pk",
        "opencode_session_id", "event_listen_since", "next_cycle_epoch",
        "dispatch_failures",
    }
    fields = {k: job.get(k) for k in coroutines._FIELDS if k not in drop}
    fields["name"] = (str(job.get("name") or "Coroutine") + " copy")[:120]
    fields["options"] = {
        k: v for k, v in (job.get("options") or {}).items()
        if k != "webhook_hash"
    }
    try:
        new = coroutines.create(fields, activate=False)
    except coroutines.ValidationError as exc:
        raise _coroutine_validation(exc) from exc
    secret = coroutines.ensure_webhook_secret(new)
    view = _coroutine_view(coroutines.detail(new["uid"]) or new)
    if secret:
        view["webhook_url"] = _webhook_url(new["uid"])
        view["webhook_secret"] = secret
    return _ok(coroutine=view)


@app.get("/api/coroutines/{uid}/runs")
def api_coroutine_runs(uid: str, limit: int = 50, before: int = 0) -> dict[str, Any]:
    job = _coroutine_or_404(uid)
    return _ok(runs=coroutines.list_runs(
        int(job["id"]), limit=_clamp(limit, 1, 200, "limit"),
        before_id=max(0, int(before)),
    ))


@app.get("/api/coroutines/{uid}/events")
def api_coroutine_events(uid: str, limit: int = 50) -> dict[str, Any]:
    job = _coroutine_or_404(uid)
    return _ok(events=coroutines.domain_events.recent(
        _clamp(limit, 1, 200, "limit"), coroutine_id=int(job["id"])))


@app.post("/api/coroutines/{uid}/events/{delivery_id}/retry")
def api_coroutine_event_retry(uid: str, delivery_id: int) -> dict[str, Any]:
    job = _coroutine_or_404(uid)
    ok = coroutines.retry_delivery(int(job["id"]), int(delivery_id))
    if ok:
        COROUTINES.wake()
    return _ok(retried=ok)


@app.post("/api/coroutines/{uid}/test-event")
def api_coroutine_test_event(uid: str,
                             payload: dict[str, Any] | None = Body(None)) -> dict[str, Any]:
    _coroutine_or_404(uid)
    try:
        event_id = coroutines.publish_test_event(uid, payload or {})
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such coroutine") from exc
    COROUTINES.wake()
    return _ok(event_id=event_id)


@app.post("/api/coroutines/{uid}/rotate-secret")
def api_coroutine_rotate_secret(uid: str) -> dict[str, Any]:
    job = _coroutine_or_404(uid)
    if job.get("trigger_type") != "event" or job.get("event_source") != "webhook":
        raise HTTPException(status_code=400,
                            detail="only webhook coroutines have a secret")
    secret = coroutines.rotate_webhook(job)
    return _ok(webhook_url=_webhook_url(uid), webhook_secret=secret)


@app.post("/api/coroutines/room-outbox/{outbox_id}/retry")
def api_coroutine_room_retry(outbox_id: int) -> dict[str, Any]:
    ok = coroutines.retry_room_outbox(int(outbox_id))
    return _ok(retried=ok)


@app.post("/hooks/coroutines/{uid}")
async def api_coroutine_webhook(uid: str, request: Request) -> dict[str, Any]:
    """Webhook ingress. Deliberately outside /api/ so the local-token middleware
    is not bypassed; the per-job secret is sent in ``X-Perun-Webhook-Secret``
    (never in the URL, which uvicorn writes to the access log)."""
    supplied = (request.headers.get("x-perun-webhook-secret")
                or _bearer(request.headers.get("authorization", "")))
    # /hooks deliberately sits outside the /api/ middleware (providers cannot
    # send the local API token), so apply the same anti-DNS-rebinding and
    # cross-origin checks here.
    host_header = request.headers.get("host", "")
    if not _host_allowed(host_header):
        raise HTTPException(
            status_code=403,
            detail="blocked: unexpected Host header (possible DNS rebinding)")
    origin = request.headers.get("origin")
    if origin and not _origin_ok(origin, host_header, request.url.scheme):
        raise HTTPException(status_code=403, detail="blocked: cross-origin request")
    job = coroutines.verify_webhook(uid, supplied)
    if not job:
        raise HTTPException(status_code=401, detail="invalid webhook secret")
    if not coroutines.webhook_allowed(uid):
        raise HTTPException(status_code=429, detail="webhook rate limit reached")
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > 64 * 1024:
                raise HTTPException(status_code=413, detail="webhook body too large")
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid Content-Length")
    raw = await request.body()
    if len(raw) > 64 * 1024:
        raise HTTPException(status_code=413, detail="webhook body too large")
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="webhook body must be JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="webhook body must be a JSON object")
    payload["_target_uid"] = uid
    # A provider retry must not start a second cycle. Reuse its delivery id
    # when one is supplied; otherwise each request is intentionally distinct.
    delivery = (request.headers.get("x-perun-delivery")
                or request.headers.get("x-request-id") or "").strip()
    dedupe = f"webhook:{uid}:{delivery or uuid.uuid4().hex}"
    event_id = coroutines.domain_events.publish(
        "webhook",
        dedupe,
        payload,
        sender=str(payload.get("sender") or ""),
    )
    COROUTINES.wake()
    return _ok(accepted=True, event_id=event_id)


def _supersede_app_runs(project_id: int, session_id: str, run_uid: str) -> None:
    """End older app runs that were working in the same session.

    An app run has no process for Perun to watch, so Perun only learns its turn
    ended when the operator presses Stop or the stale sweep runs. Once a newer run
    resumes that same session - in the app, in a terminal, or in VS Code - the older
    row no longer owns the turn, and its Stop would interrupt whatever is running
    there now. Only ``surface='app'`` rows are superseded: a terminal run has a
    window of its own and Stop there closes that window.

    Only rows *older than this one* lose, so two runs admitted at nearly the same
    moment (a double click on Run) cannot each supersede the other and leave the
    session with no active row at all. ``runs.id`` is the insertion order, which is
    the one thing that cannot tie.
    """
    mine = registry.get_run(run_uid) or {}
    my_key = (int(mine.get("id") or 0), str(mine.get("started_at") or ""))
    for other in registry.list_active_runs():
        if other.get("run_uid") == run_uid:
            continue
        if int(other.get("project_id") or 0) != int(project_id):
            continue
        if str(other.get("surface") or "tui") != "app":
            continue
        if str(other.get("opencode_session_id") or "") != session_id:
            continue
        if (int(other.get("id") or 0), str(other.get("started_at") or "")) > my_key:
            continue
        registry.update_run(
            other["run_uid"], status="cancelled", ended_at=registry.now_iso(),
            error="superseded by a newer run in this session")
        registry.log_activity(
            project_id, "run",
            f"App run {other['run_uid']} superseded by {run_uid}",
            {"superseded_by": run_uid, "session": session_id})


def _start_surface_run(payload: dict[str, Any], surface: str) -> dict[str, Any]:
    """Create a run for a chat Perun does not run as a child process.

    Two surfaces share this shape. ``tui`` is a terminal the dashboard opens
    afterwards with the run's marker, so Stop can close that window. ``app`` is
    a session the OpenCode desktop app shows: Perun creates the OpenCode
    session (so usage and the run are attributable from the first message) and
    the app's plugin opens the tab. The row is identical either way, so the
    card, Focus and Stop branch on ``surface`` instead of on a second notion of
    "active".
    """
    from . import registry as _registry  # local import to avoid cycle concerns

    project_ref = payload.get("project") or payload.get("slug") or _control_slug()
    if not project_ref:
        raise HTTPException(status_code=400, detail="project is required")
    project = _registry.get_project(project_ref)
    if not project:
        raise HTTPException(status_code=404, detail="no such project")
    if surface == "app":
        from . import chat_surface as _chat_surface

        if not _chat_surface.available():
            raise HTTPException(
                status_code=400,
                detail="the OpenCode app is not installed on this machine",
            )
    run_uid = uuid.uuid4().hex[:16]
    prompt = (payload.get("prompt") or "").strip() or "Started a working session for this project."
    # Prefer an explicit model/agent passed by the frontend; fall back to the
    # project's configured defaults so the run record matches what opencode
    # actually receives.
    model = (payload.get("model") or "").strip() or project.get("model", "")
    agent = (payload.get("agent") or "").strip() or project.get("agent", "")
    # A TUI opened on a known session can carry its id, so usage is captured when
    # the operator presses Finish. Without it Perun binds the session later, while
    # the terminal is open (see Orchestrator.refresh_open_usage).
    oc_sid = str(payload.get("opencode_session_id") or "").strip()
    # A client-supplied session id is a claim, not a fact: Stop interrupts whatever
    # that session is doing, so a crafted request could end - and bill usage for -
    # another project's work. Perun created the sessions it hands out itself, except
    # this one, which it can check against the service.
    if oc_sid and not orchestrator.session_belongs_to(project, oc_sid):
        raise HTTPException(status_code=400,
                            detail="that session belongs to another project")
    session_pk = payload.get("session_pk")
    try:
        session_pk = int(session_pk) if session_pk else None
    except (TypeError, ValueError):
        session_pk = None
    if not oc_sid and session_pk is None:
        # Dashboard "new session": create the OpenCode session first so the run
        # and the surface share an id. Without this, usage capture had to guess
        # the session later and refused when several were active in one project.
        try:
            from . import opencode_api

            created = opencode_api.default_api().create_session(
                str(project.get("path") or ""), model=model, agent=agent,
                title=prompt[:120],
            )
            oc_sid = str((created or {}).get("id") or "")
        except Exception:  # pragma: no cover - the chat still opens
            oc_sid = ""
    if session_pk is None and oc_sid:
        # Register the session now, not when its first usage snapshot lands. The
        # card's Run resumes the newest session Perun knows, so a chat opened a
        # minute ago - with nothing said in it yet, and therefore no tokens to
        # record - has to be in that list already; and the run should belong to the
        # session it actually works in from its first row, not after a usage pass.
        try:
            existing = _registry.find_session_by_opencode(int(project["id"]), oc_sid)
            session_pk = int((existing or _registry.create_session(
                int(project["id"]), oc_sid, title=prompt[:80]))["id"])
        except Exception:  # pragma: no cover - a chat is still worth opening
            logger.debug("could not register the session for %s", run_uid, exc_info=True)
            session_pk = None
    if session_pk is not None:
        # A run may only claim a session that belongs to its own project, so a
        # crafted request cannot attach usage from another project's chat.
        session = _registry.get_session(session_pk)
        if not session or int(session.get("project_id") or 0) != int(project["id"]):
            raise HTTPException(
                status_code=400,
                detail="session_pk does not belong to this project",
            )
        # Touch the session so a resumed chat becomes the newest for the next
        # Run (and the picker), not whichever machine run happened to finish last.
        _registry.update_session(session_pk, status="active")
    if surface == "app" and not oc_sid:
        # The window can only open a tab it can address. Without a session id an
        # app run can never be shown, so it would sit pending until the stale
        # sweep while the dashboard reported success - refuse it and say why.
        raise HTTPException(
            status_code=502,
            detail=("could not create an OpenCode session for the app - "
                    "is the OpenCode service running?"),
        )
    _registry.create_run(
        run_uid, project["id"], prompt,
        model=model, model_explicit=bool(model),
        agent=agent, standalone=True, surface=surface,
        session_pk=session_pk, opencode_session_id=oc_sid,
    )
    _registry.update_run(run_uid, status="running", started_at=_registry.now_iso())
    if oc_sid:
        _supersede_app_runs(int(project["id"]), oc_sid, run_uid)
    if surface == "app":
        # Pending until the app reports the tab is open, so a poll can never
        # reopen a tab the operator closed.
        _registry.update_run(run_uid, app_open_at=_registry.now_iso())
    label = "app" if surface == "app" else "TUI"
    _registry.log_activity(project["id"], "run",
                           f"Started {label} session ({run_uid})",
                           {"prompt": prompt[:200], "surface": surface})
    run = _registry.get_run(run_uid)
    return _ok(run=run)


@app.post("/api/runs/tui")
def api_start_tui_run(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Record a TUI session the dashboard opens in a terminal afterwards."""
    return _start_surface_run(payload, "tui")


@app.post("/api/runs/app")
def api_start_app_run(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Record a chat the OpenCode desktop app shows.

    Nothing is spawned: the session is created on the shared OpenCode service
    (the same one the app lists), and the app's plugin opens its tab on the next
    poll. See :func:`_start_surface_run`.
    """
    return _start_surface_run(payload, "app")


@app.get("/api/sessions/{session_pk}/context")
def api_session_context(session_pk: int) -> dict[str, Any]:
    """How much context one session is carrying, and the governor's own threshold.

    Perun cannot know the model's window, only the point at which its governor
    compacts, so this reports what it can measure and lets the caller word the rest.
    The live number comes from the service, because the stored snapshot is only as
    fresh as the last compaction or finished run.
    """
    from . import opencode_api

    session = registry.get_session(session_pk) or {}
    sid = str(session.get("opencode_session_id") or "").strip()
    if not sid:
        return {"ok": False, "reason": "that session has no OpenCode id yet"}
    try:
        tokens = context_governor.live_context_tokens(opencode_api.default_api(), sid)
    except Exception as exc:
        return {"ok": False, "reason": f"the OpenCode service is not reachable: {exc}"}
    return {"ok": True, "tokens": int(tokens),
            "threshold": int(SETTINGS.context_governor_tokens or 0),
            "session": sid}


@app.post("/api/sessions/{session_pk}/compact")
def api_compact_session(session_pk: int) -> dict[str, Any]:
    """Make room in one session now, because the operator asked.

    The governor's own compaction only fires at an idle boundary, which is too late
    for the thing that needs the room - the operator knows when that is. A working
    session is refused (``ok: false`` with the reason) rather than rewritten under a
    running turn; the UI shows it instead of offering a second compaction.
    """
    result = context_governor.compact_now(session_pk)
    if not result.get("ok"):
        return {"ok": False, "reason": str(result.get("reason") or "compaction failed")}
    return result


@app.post("/api/attachments/pick")
def api_pick_attachment() -> dict[str, Any]:
    """Ask the operating system for a file, and return its **path**.

    This is the fix for "pasting an image times out in a long session": a bitmap
    travels through the clipboard and a busy terminal reports a read timeout, while a
    path is plain text that pastes reliably and lets the agent open the file itself.
    A browser cannot learn an absolute path from a file input, so the local server
    shows the OS dialog. Nothing is read or uploaded - only the chosen name comes back,
    and the dashboard puts it on the clipboard for the operator to paste.

    Windows-only by nature; elsewhere it says so and the operator types the path.
    """
    return attachments.pick_file()


@app.post("/api/runs/{run_uid}/app-open")
def api_ack_app_open(run_uid: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """The app reports whether it opened an app run's session tab.

    Acknowledging clears the pending flag. A refusal keeps it, so a window that
    was not ready retries on the next poll instead of silently dropping the run.
    """
    run = registry.get_run(run_uid)
    if not run:
        raise HTTPException(status_code=404, detail="no such run")
    if str(run.get("surface") or "tui") != "app":
        return _ok(ok=False, run_uid=run_uid, reason="not an app run")
    if payload.get("opened", True):
        registry.update_run(run_uid, app_open_at="")
        return _ok(ok=True, run_uid=run_uid)
    return _ok(ok=False, run_uid=run_uid,
               reason=str(payload.get("reason") or "the app did not open the session"))


@app.post("/api/app/focus")
def api_focus_app() -> dict[str, Any]:
    """Raise the OpenCode app, for a session Perun did not start.

    The dashboard offers Focus for chat the operator began inside the app; there
    is no run to attribute, so the app's own window is the whole target.
    """
    from . import terminal_focus

    return _ok(**terminal_focus.focus_app_window())


@app.post("/api/runs/{run_uid}/finish")
def api_finish_tui_run(run_uid: str) -> dict[str, Any]:
    """Finalize a TUI session run record."""
    from . import process_tracker, registry as _registry

    run = _registry.get_run(run_uid)
    if not run:
        raise HTTPException(status_code=404, detail="no such run")
    if run.get("status") in ("queued", "running"):
        _registry.update_run(run_uid, status="done", ended_at=_registry.now_iso())
    # A TUI session is linked to its project like any run: capture its token/cost
    # snapshot so it appears in /usage and on the dashboard.
    try:
        ORCH.capture_usage(run_uid)
    except Exception:  # pragma: no cover - usage must never fail a finish
        pass
    # Also stop tracking the external process; caller should use /kill to close the window.
    process_tracker.TRACKER.finalize(run_uid)
    try:
        vscode_bridge.BRIDGE.reveal_changes_since(
            registry.get_project(int(run.get("project_id") or 0)),
            str(run.get("started_at") or run.get("created_at") or ""),
        )
    except Exception:  # pragma: no cover - reveal is best effort
        pass
    return _ok(finished=True)


@app.post("/api/runs/{run_uid}/kill")
def api_kill_tui_run(run_uid: str) -> dict[str, Any]:
    """Terminate the tracked TUI/terminal process for a run and finalize it."""
    from . import process_tracker

    killed = process_tracker.TRACKER.terminate(run_uid)
    return _ok(killed=killed)


@app.get("/api/runs/{run_uid}/stream")
async def api_stream_run(run_uid: str, request: Request) -> StreamingResponse:
    # A run row is created before the uid is ever handed to a client, so an
    # unknown uid is a bad request — refuse it instead of opening an SSE
    # stream that never ends (stream() would just emit pings forever).
    if registry.get_run(run_uid) is None:
        raise HTTPException(status_code=404, detail=f"no such run: {run_uid}")

    async def gen() -> AsyncIterator[str]:
        yield _sse({"type": "open", "run": run_uid})
        iterator: Iterator[dict[str, Any]] = ORCH.stream(run_uid)
        async for event in iterate_in_threadpool(iterator):
            if await request.is_disconnected():
                break
            yield _sse(event)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers=_SSE_HEADERS)


@app.get("/api/stream")
async def api_global_stream(request: Request) -> StreamingResponse:
    """Global multiplexed stream: every run event + the activity feed."""
    async def gen() -> AsyncIterator[str]:
        q = ORCH.bus.subscribe_all()
        last_activity_id = _max_activity_id()
        yield _sse({"type": "open"})
        try:
            while True:
                if await request.is_disconnected():
                    break
                drained = False
                try:
                    while True:
                        ev = q.get_nowait()
                        drained = True
                        yield _sse(ev)
                except queue.Empty:
                    pass
                for ev in _new_activity(last_activity_id):
                    last_activity_id = ev["id"]
                    yield _sse({"type": "activity", **ev})
                if not drained:
                    await asyncio.sleep(1.0)
        finally:
            ORCH.bus.unsubscribe_all(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers=_SSE_HEADERS)


# --------------------------------------------------------------------------- #
# Memory
# --------------------------------------------------------------------------- #
@app.post("/api/memory/remember")
def api_remember(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    content = _str_field(payload, "content").strip()
    if not content:
        raise HTTPException(status_code=400, detail="content is required")
    project = _resolve_project(payload.get("project"))
    scope = payload.get("scope")
    pid = project["id"] if project else 0
    if scope not in (None, "global", "project"):
        scope = None
    result = memory.remember(content, project_id=pid, scope=scope,
                             topic=_str_field(payload, "topic") or "general",
                             source=_str_field(payload, "source") or "api",
                             kind=_str_field(payload, "kind") or "",
                             valid_to=_str_field(payload, "valid_to") or "")
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason", "rejected"))
    return _ok(**result)


@app.post("/api/memory/search")
def api_memory_search(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    query = (payload.get("query") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query is required")
    project = _resolve_project(payload.get("project"))
    k = _clamp(payload.get("k", 6), 1, 20, "k")
    results = memory.unified_search(
        query, project["id"] if project else 0, k=k,
        include_facts=payload.get("include_facts", True),
        include_docs=payload.get("include_docs", True),
        include_global=payload.get("include_global", True),
        all_projects=payload.get("all_projects", False),
    )
    return _ok(results=results, query=query)


@app.get("/api/memory/stats")
def api_memory_stats(project: str | None = None) -> dict[str, Any]:
    p = registry.get_project(project) if project else None
    return _ok(stats=memory.stats(p["id"] if p else None))


@app.get("/api/memory/usage")
def api_memory_usage(project: str | None = None, window: int = 1000) -> dict[str, Any]:
    p = registry.get_project(project) if project else None
    return _ok(usage=memory.usage_stats(p["id"] if p else None, window=window))


@app.get("/api/memory/recent")
def api_memory_recent(project: str | None = None, limit: int = 50) -> dict[str, Any]:
    p = registry.get_project(project) if project else None
    return _ok(facts=memory.recent_facts(p["id"] if p else None, limit=_clamp(limit, 1, 500, "limit")))


@app.post("/api/memory/import-legacy")
def api_memory_import(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return memory.import_legacy_memory(payload.get("path"))


@app.post("/api/memory/prune")
def api_memory_prune(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        keep = int(payload.get("keep", 200))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="keep must be an integer")
    # ``keep=0`` would delete every fact; make the caller be explicit about a
    # positive number of facts to preserve.
    keep = _clamp(keep, 1, 1_000_000, "keep")
    try:
        min_age_days = float(payload.get("min_age_days", 30.0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="min_age_days must be a number")
    removed = memory.prune(
        project_id=(_resolve_project(payload.get("project")) or {}).get("id"),
        keep=keep,
        min_age_days=min_age_days,
    )
    return _ok(**removed)


@app.delete("/api/memory/fact/{fact_id}")
def api_forget_fact(fact_id: int) -> dict[str, Any]:
    return memory.forget(fact_id)


@app.post("/api/memory/fact/{fact_id}/supersede")
def api_supersede_fact(fact_id: int, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    content = _str_field(payload, "content").strip()
    if not content:
        raise HTTPException(status_code=400, detail="content is required")
    result = memory.supersede(
        fact_id, content,
        topic=_str_field(payload, "topic") or None,
        meta=payload.get("meta"),
        kind=_str_field(payload, "kind") or "",
        valid_to=_str_field(payload, "valid_to") or "",
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason", "rejected"))
    return _ok(**result)


@app.post("/api/memory/fact/{fact_id}/touch")
def api_touch_fact(fact_id: int) -> dict[str, Any]:
    return _ok(touched=memory.touch_fact(fact_id))


@app.post("/api/memory/reembed")
def api_memory_reembed(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """On-demand repair of facts/doc chunks whose embeddings are missing or stale."""
    try:
        limit = int(payload.get("limit", 64))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="limit must be an integer")
    if limit < 1:
        raise HTTPException(status_code=400, detail="limit must be positive")
    result = memory.reembed_missing(limit=limit)
    try:
        result["context"] = context.reembed_missing(limit=limit)
    except Exception:  # pragma: no cover - best effort
        result["context"] = {"ok": False}
    return _ok(**result)


# --------------------------------------------------------------------------- #
# Activity
# --------------------------------------------------------------------------- #
@app.get("/api/activity")
def api_activity(project: str | None = None, limit: int = 100) -> dict[str, Any]:
    p = registry.get_project(project) if project else None
    return _ok(activity=registry.list_activity(p["id"] if p else None, limit=_clamp(limit, 1, 500, "limit")))


# --------------------------------------------------------------------------- #
# Local AI
# --------------------------------------------------------------------------- #
@app.get("/api/local-ai")
def api_local_ai() -> dict[str, Any]:
    """Local model status, the download policy and the governor's decisions."""
    try:
        from . import opencode_config

        _data, _path, had_comments = opencode_config.load_config()
    except Exception:  # pragma: no cover - a broken config is not this endpoint's job
        had_comments = False
    return _ok(
        **model_manager.status(SETTINGS),
        opencode_had_comments=had_comments,
        governor={
            "enabled": SETTINGS.context_governor_enabled,
            "shadow": SETTINGS.context_governor_shadow,
            "tokens": SETTINGS.context_governor_tokens,
            "turns": SETTINGS.context_governor_turns,
            "idle_minutes": SETTINGS.context_governor_idle_minutes,
            "max_per_day": SETTINGS.context_governor_max_per_day,
            "last": context_governor.last_status(),
            "events": registry.list_context_events(10),
        },
        budgets={
            "tool": SETTINGS.context_tool_budget_chars,
            "memory": SETTINGS.context_memory_budget_chars,
        },
    )


@app.post("/api/local-ai/prepare")
def api_local_ai_prepare(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Download the configured model, or return the manual command."""
    model = str(payload.get("model") or SETTINGS.local_ai_model or "").strip()
    policy = (SETTINGS.local_ai_download or "auto").strip().lower()
    if policy == "manual":
        return _ok(manual=True, prepared=False,
                   commands=[f"ollama pull {model}"] if model else [])
    return _ok(**model_manager.start_pull(model, SETTINGS))


@app.get("/api/local-ai/jobs/{job_id}")
def api_local_ai_job(job_id: int) -> dict[str, Any]:
    job = registry.get_local_ai_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="no such download job")
    return _ok(job=job)


@app.post("/api/local-ai/jobs/{job_id}/cancel")
def api_local_ai_cancel(job_id: int) -> dict[str, Any]:
    return _ok(**model_manager.cancel_job(job_id))


@app.delete("/api/local-ai/models/{name:path}")
def api_local_ai_remove(name: str) -> dict[str, Any]:
    """Delete a model from the local runtime. Explicit user action only."""
    return _ok(**model_manager.remove(name, SETTINGS))


@app.post("/api/local-ai/test")
def api_local_ai_test() -> dict[str, Any]:
    """One tiny completion, so the operator can prove the model answers."""
    return _ok(**local_llm.probe(SETTINGS))


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
@app.get("/api/settings")
def api_get_settings() -> dict[str, Any]:
    data = SETTINGS.to_dict()
    token, chats = SETTINGS.telegram()
    data["telegram_token_set"] = bool(token)
    # Never echo the token — the dashboard shows a "set" badge instead.
    data["telegram_token"] = ""
    # The pairing code is a short-lived secret; it is only revealed to loopback
    # clients via /api/telegram/status.
    data["telegram_pair_code"] = ""
    data["telegram_chat_count"] = len(chats)
    pc_key, pc_endpoint = SETTINGS.perunchat()
    data["perunchat_api_key"] = ""  # never echo
    data["perunchat_api_key_set"] = bool(pc_key)
    data["perunchat_api_endpoint"] = pc_endpoint
    # HITL signing secret is sensitive; never echo it.
    data["perun_hitl_secret"] = ""
    data["perun_hitl_secret_set"] = bool(SETTINGS.perun_hitl_secret.strip() or os.environ.get("PERUN_HITL_SECRET", "").strip())
    # Expose bridge controls so the dashboard can pre-fill them.
    data.setdefault("perunchat_auto_reply", False)
    data.setdefault("perunchat_auto_join", [])
    data.setdefault("perunchat_trusted", [])
    data.setdefault("perunchat_room_aliases", {})
    data.setdefault("perunchat_chat_model", "")
    data.setdefault("perunchat_chat_agent", "")
    # Which surface opens a project's chat, and whether the OpenCode app is a
    # real option here. The dashboard resolves a card's Run from these without
    # asking per project.
    from . import chat_surface as _chat_surface

    data["chat_surfaces"] = list(_chat_surface.SURFACES)
    data["chat_app_available"] = _chat_surface.available()
    data["chat_app_path"] = _chat_surface.app_path()
    return _ok(settings=data)


@app.get("/api/routing/decisions")
def api_routing_decisions(hours: int = 24, limit: int = 50) -> dict[str, Any]:
    """Recent routing decisions plus a 24 h summary for the dashboard panel."""
    rows = registry.routing_decisions(hours=hours, limit=limit)
    by_action: dict[str, int] = {}
    shadow = 0
    reported_ids = registry.misroute_ids([int(row["id"]) for row in rows])
    decisions: list[dict[str, Any]] = []
    for row in rows:
        meta = row.get("meta") or {}
        action = str(meta.get("action") or "unknown")
        by_action[action] = by_action.get(action, 0) + 1
        if meta.get("shadow"):
            shadow += 1
        decisions.append(
            {
                "id": row["id"],
                "ts": row["ts"],
                "project_id": row.get("project_id") or None,
                "action": action,
                "project": meta.get("project"),
                "confidence": meta.get("confidence"),
                "matched_by": meta.get("matched_by"),
                "candidates": meta.get("candidates") or [],
                "shadow": bool(meta.get("shadow")),
                "source": meta.get("source") or "",
                "reported": row["id"] in reported_ids,
            }
        )
    total = len(rows)
    stats = registry.routing_stats(days=1)
    by_source: dict[str, dict[str, int]] = {}
    for row in stats:
        source = str(row.get("source") or "unknown")
        bucket = by_source.setdefault(source, {"total": 0, "unknown": 0})
        bucket["total"] += int(row.get("count") or 0)
        if str(row.get("action")) == "unknown":
            bucket["unknown"] += int(row.get("count") or 0)
    coverage = {
        source: {
            "total": bucket["total"],
            "unknown": bucket["unknown"],
            # Share of messages the router could classify (not the share it acted on).
            "coverage": round(1 - bucket["unknown"] / bucket["total"], 3)
            if bucket["total"] else 0.0,
        }
        for source, bucket in by_source.items()
    }
    return _ok(
        window_hours=max(1, int(hours)),
        total=total,
        by_action=by_action,
        unknown_share=round(by_action.get("unknown", 0) / total, 3) if total else 0.0,
        shadow=shadow,
        coverage=coverage,
        # Mode comes from settings, not from traffic: an enabled router with no
        # messages yet is still "shadow", not "off".
        enabled=bool(getattr(SETTINGS, "routing_enabled", False)),
        shadow_mode=bool(getattr(SETTINGS, "routing_shadow", False)),
        decisions=decisions,
    )


@app.post("/api/routing/decisions/{decision_id}/misroute")
def api_routing_misroute(
    decision_id: int, payload: dict[str, Any] = Body(default={})
) -> dict[str, Any]:
    """Record that a routing decision was wrong (feeds threshold tuning)."""
    row = registry.get_activity(decision_id)
    if not row or row.get("kind") != "routing_decision":
        raise HTTPException(status_code=404, detail="routing decision not found")
    meta = row.get("meta") or {}
    note = str(payload.get("note") or "").strip()[:500]
    if note and memory.is_sensitive(note):
        # A free-text note must not become a secret store.
        note = "[redacted]"
    created = registry.log_misroute(
        row.get("project_id") or None,
        decision_id,
        {
            "decision_id": decision_id,
            "action": meta.get("action"),
            "project": meta.get("project"),
            "matched_by": meta.get("matched_by"),
            "confidence": meta.get("confidence"),
            "shadow": bool(meta.get("shadow")),
            "source": meta.get("source") or "",
            "note": note,
        },
    )
    if not created:
        return _ok(reported=decision_id, duplicate=True)
    return _ok(reported=decision_id)


@app.delete("/api/routing/decisions/{decision_id}/misroute")
def api_routing_unmisroute(decision_id: int) -> dict[str, Any]:
    """Undo a misroute report (the decision was judged correct after all)."""
    row = registry.get_activity(decision_id)
    if not row or row.get("kind") != "routing_decision":
        raise HTTPException(status_code=404, detail="routing decision not found")
    removed = registry.clear_misroute(decision_id)
    return _ok(reported=False, removed=removed)


# --------------------------------------------------------------------------- #
# Operator inbox
# --------------------------------------------------------------------------- #
@app.get("/api/attention")
def api_attention_list(state: str = "open", limit: int = 50,
                       project: str | None = None) -> dict[str, Any]:
    """Items waiting on the operator (or a recent closed window)."""
    if state not in ("open", "all", "closed"):
        raise HTTPException(status_code=400, detail="state must be open|closed|all")
    limit = max(1, min(int(limit), 200))
    project_id = None
    if project:
        row = _project_or_404(project)
        project_id = row["id"]
    if state == "open":
        items = registry.open_attention(project_id=project_id, limit=limit, state="open")
    elif state == "closed":
        items = [i for s in ("answered", "approved", "rejected", "expired",
                             "cancelled", "undeliverable")
                 for i in registry.open_attention(project_id=project_id, limit=limit, state=s)]
        items.sort(key=lambda item: item["id"], reverse=True)
        items = items[:limit]
    else:
        items = registry.open_attention(project_id=project_id, limit=limit, state="open")
        items += [i for s in ("answered", "approved", "rejected", "expired",
                              "cancelled", "undeliverable")
                  for i in registry.open_attention(project_id=project_id, limit=limit, state=s)]
        items.sort(key=lambda item: item["id"], reverse=True)
        items = items[:limit]
    for item in items:
        item["deliveries"] = registry.attention_deliveries(item["id"])
    return _ok(items=items, total=len(items))


@app.get("/api/telegram/jobs")
def api_telegram_jobs(state: str = "failed", limit: int = 50) -> dict[str, Any]:
    """Durable Telegram update queue (inspect dead-lettered updates)."""
    wanted = (state or "").strip().lower()
    if wanted not in ("queued", "running", "done", "failed", ""):
        raise HTTPException(status_code=400, detail="unknown state")
    items = registry.list_telegram_jobs(wanted or None, limit=max(1, min(int(limit), 200)))
    return _ok(items=items, total=len(items))


@app.post("/api/telegram/jobs/{job_id}/retry")
def api_telegram_job_retry(job_id: int) -> dict[str, Any]:
    if not registry.retry_telegram_job(job_id):
        raise HTTPException(status_code=404, detail="job not found or not failed")
    return _ok(retried=job_id)


@app.get("/api/attention/outbox")
def api_attention_outbox(limit: int = 20) -> dict[str, Any]:
    """Operator replies still queued (or retired after repeated failures)."""
    limit = max(1, min(int(limit), 100))
    items = registry.attention_outbox_list(limit)
    return _ok(items=items, total=len(items))


@app.post("/api/attention/outbox/{outbox_id}/retry")
def api_attention_outbox_retry(outbox_id: int) -> dict[str, Any]:
    if not registry.attention_outbox_retry(outbox_id):
        raise HTTPException(status_code=404, detail="queued reply not found")
    return _ok(retried=outbox_id)


@app.get("/api/attention/{attention_id}")
def api_attention_get(attention_id: int) -> dict[str, Any]:
    item = registry.get_attention(attention_id)
    if not item:
        raise HTTPException(status_code=404, detail="attention item not found")
    item["deliveries"] = registry.attention_deliveries(attention_id)
    return _ok(item=item)


@app.post("/api/attention/{attention_id}/reply")
def api_attention_reply(attention_id: int,
                        payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from . import attention

    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    result = attention.answer(attention_id, text, by="dashboard")
    if not result.get("ok"):
        status = 404 if "not found" in str(result.get("error")) else 409
        raise HTTPException(status_code=status, detail=result.get("error"))
    return _ok(item=result.get("item"), delivery=result.get("delivery"))


@app.post("/api/attention/{attention_id}/choose")
def api_attention_choose(attention_id: int,
                         payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from . import attention

    option = str(payload.get("option") or "").strip().lower()
    if not option:
        raise HTTPException(status_code=400, detail="option is required")
    # "Always" persists a rule for the project; the Telegram path requires a
    # second tap, so the API requires an explicit confirm flag too.
    if option == "always" and payload.get("confirm") is not True:
        raise HTTPException(status_code=400,
                            detail="always requires confirm=true")
    result = attention.choose(attention_id, option, by="dashboard")
    if not result.get("ok"):
        status = 404 if "not found" in str(result.get("error")) else 409
        raise HTTPException(status_code=status, detail=result.get("error"))
    return _ok(item=result.get("item"))


@app.post("/api/attention/{attention_id}/delivery")
def api_attention_delivery(attention_id: int,
                           payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from . import attention

    mode = str(payload.get("delivery") or "steer").strip().lower()
    result = attention.set_delivery(attention_id, mode, by="dashboard")
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error"))
    return _ok(item=result.get("item"))


@app.delete("/api/attention/{attention_id}")
def api_attention_cancel(attention_id: int) -> dict[str, Any]:
    from . import attention

    item = registry.get_attention(attention_id)
    if not item:
        raise HTTPException(status_code=404, detail="attention item not found")
    if item["target_kind"] == "session" and item["state"] == "answered":
        attention.undo(attention_id, by="dashboard")
    closed = registry.close_attention(attention_id, "cancelled", answered_by="dashboard")
    if not closed:
        raise HTTPException(status_code=409, detail=f"item is {item['state']}")
    return _ok(cancelled=attention_id)


@app.get("/api/instructions")
def api_list_instructions() -> dict[str, Any]:
    """List global instruction Markdown files with parsed metadata."""
    from . import orchestrator

    files: list[dict[str, Any]] = []
    for path in orchestrator._instruction_files():
        name, scope, enabled, body = orchestrator._load_instruction_file(path)
        files.append({
            "filename": path.name,
            "name": name,
            "scope": scope,
            "enabled": enabled,
            "size": len(body),
        })
    return _ok(instructions=files)


@app.get("/api/instructions/dir")
def api_instructions_dir() -> dict[str, Any]:
    """Return the absolute path to the global instructions directory.

    Read-only: the directory is created on demand by the writers, not here.
    """
    return _ok(dir=str(config.INSTRUCTIONS_DIR))


@app.post("/api/instructions")
def api_save_instruction(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Create or update an instruction Markdown file."""
    from . import orchestrator

    filename = str(payload.get("filename") or "").strip()
    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="invalid filename")
    if not filename.lower().endswith(".md"):
        filename += ".md"
    name = str(payload.get("name") or "").strip() or filename[:-3]
    scope = str(payload.get("scope") or "all_projects").strip()
    if scope not in ("orchestrator", "all_projects"):
        raise HTTPException(status_code=400, detail="scope must be orchestrator or all_projects")
    enabled = orchestrator._coerce_enabled(payload.get("enabled", True))
    body = str(payload.get("body") or "").strip()
    text = orchestrator._build_frontmatter({
        "name": name,
        "scope": scope,
        "enabled": enabled,
    }) + body + "\n"
    path = config.INSTRUCTIONS_DIR / filename
    config.ensure_dirs()
    path.write_text(text, encoding="utf-8")
    return _ok(filename=filename, name=name, scope=scope, enabled=enabled)


@app.delete("/api/instructions/{filename}")
def api_delete_instruction(filename: str) -> dict[str, Any]:
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="invalid filename")
    path = config.INSTRUCTIONS_DIR / filename
    if path.exists() and path.suffix.lower() == ".md":
        path.unlink()
    return _ok(deleted=filename)


@app.get("/api/instructions/{filename}")
def api_get_instruction(filename: str) -> dict[str, Any]:
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="invalid filename")
    path = config.INSTRUCTIONS_DIR / filename
    if not path.exists() or path.suffix.lower() != ".md":
        raise HTTPException(status_code=404, detail="not found")
    from . import orchestrator

    name, scope, enabled, body = orchestrator._load_instruction_file(path)
    return _ok(filename=filename, name=name, scope=scope, enabled=enabled, body=body)


@app.patch("/api/instructions/{filename}/toggle")
def api_toggle_instruction(filename: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="invalid filename")
    path = config.INSTRUCTIONS_DIR / filename
    if not path.exists() or path.suffix.lower() != ".md":
        raise HTTPException(status_code=404, detail="not found")
    from . import orchestrator

    name, scope, _, body = orchestrator._load_instruction_file(path)
    enabled = orchestrator._coerce_enabled(payload.get("enabled", True))
    text = orchestrator._build_frontmatter({
        "name": name,
        "scope": scope,
        "enabled": enabled,
    }) + body + "\n"
    path.write_text(text, encoding="utf-8")
    return _ok(filename=filename, enabled=enabled)


# --------------------------------------------------------------------------- #
# Integrated code search (ripgrep / ast-grep)
# --------------------------------------------------------------------------- #
@app.post("/api/search/grep")
def api_search_grep(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Fast regex content search in a project directory."""
    from . import grep

    project_ref = payload.get("project")
    pattern = str(payload.get("pattern") or "").strip()
    if not pattern:
        raise HTTPException(status_code=400, detail="pattern is required")
    project = _resolve_project(project_ref)
    if not project:
        raise HTTPException(status_code=404, detail="project not found")
    include = payload.get("include")
    if include is not None and not isinstance(include, str):
        raise HTTPException(status_code=400, detail="include must be a string")
    result = grep.rg_search(
        pattern, project["path"],
        case_sensitive=bool(payload.get("case_sensitive", True)),
        whole_word=bool(payload.get("whole_word", False)),
        include=(include or "").strip() or None,
        max_results=_clamp(payload.get("max_results", 50), 1, 200, "max_results"),
    )
    if not result.get("ok"):
        detail = result.get("error", "search failed")
        status = 400 if result.get("error_kind") == "invalid_input" else 500
        raise HTTPException(status_code=status, detail=detail)
    return _ok(**result)


@app.post("/api/search/ast-grep")
def api_search_ast_grep(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Structural code search in a project directory."""
    from . import grep

    project_ref = payload.get("project")
    rule = str(payload.get("rule") or "").strip()
    if not rule:
        raise HTTPException(status_code=400, detail="rule is required")
    project = _resolve_project(project_ref)
    if not project:
        raise HTTPException(status_code=404, detail="project not found")
    result = grep.ast_grep_search(
        rule, project["path"],
        max_results=_clamp(payload.get("max_results", 50), 1, 200, "max_results"),
    )
    if not result.get("ok"):
        detail = result.get("error", "search failed")
        status = 400 if result.get("error_kind") == "invalid_input" else 500
        raise HTTPException(status_code=status, detail=detail)
    return _ok(**result)


@app.post("/api/search/global-grep")
def api_search_global_grep(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Fast regex content search across all registered projects (or a subset)."""
    from . import grep, registry

    pattern = str(payload.get("pattern") or "").strip()
    if not pattern:
        raise HTTPException(status_code=400, detail="pattern is required")
    all_projects = registry.list_projects()
    project_refs = payload.get("projects")
    if project_refs is not None:
        if not isinstance(project_refs, list):
            raise HTTPException(status_code=400, detail="projects must be a list")
        if not all(isinstance(p, str) for p in project_refs):
            raise HTTPException(status_code=400, detail="projects must be a list of strings")
        allowed = {p.strip().lower() for p in project_refs if p.strip()}
        all_projects = [p for p in all_projects if p["slug"].lower() in allowed]
    if not all_projects:
        raise HTTPException(status_code=404, detail="no projects to search")
    include = payload.get("include")
    if include is not None and not isinstance(include, str):
        raise HTTPException(status_code=400, detail="include must be a string")
    result = grep.rg_search_global(
        pattern, all_projects,
        case_sensitive=bool(payload.get("case_sensitive", True)),
        whole_word=bool(payload.get("whole_word", False)),
        include=(include or "").strip() or None,
        max_results=_clamp(payload.get("max_results", 20), 1, 200, "max_results"),
    )
    if not result.get("ok"):
        detail = result.get("error", "search failed")
        status = 400 if result.get("error_kind") == "invalid_input" else 500
        raise HTTPException(status_code=status, detail=detail)
    return _ok(**result)


@app.post("/api/search/global/ast-grep")
def api_search_global_ast_grep(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Structural code search across all registered projects (or a subset)."""
    from . import grep, registry

    rule = str(payload.get("rule") or "").strip()
    if not rule:
        raise HTTPException(status_code=400, detail="rule is required")
    all_projects = registry.list_projects()
    project_refs = payload.get("projects")
    if project_refs is not None:
        if not isinstance(project_refs, list):
            raise HTTPException(status_code=400, detail="projects must be a list")
        if not all(isinstance(p, str) for p in project_refs):
            raise HTTPException(status_code=400, detail="projects must be a list of strings")
        allowed = {p.strip().lower() for p in project_refs if p.strip()}
        all_projects = [p for p in all_projects if p["slug"].lower() in allowed]
    if not all_projects:
        raise HTTPException(status_code=404, detail="no projects to search")
    result = grep.ast_grep_search_global(
        rule, all_projects,
        max_results=_clamp(payload.get("max_results", 20), 1, 200, "max_results"),
    )
    if not result.get("ok"):
        detail = result.get("error", "search failed")
        status = 400 if result.get("error_kind") == "invalid_input" else 500
        raise HTTPException(status_code=status, detail=detail)
    return _ok(**result)


@app.post("/api/search/unified")
def api_search_unified(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Unified cross-project search: memory + grep + ast-grep."""
    from . import search as search_mod

    project_refs = payload.get("projects")
    if project_refs is not None:
        if not isinstance(project_refs, list):
            raise HTTPException(status_code=400, detail="projects must be a list")
        if not all(isinstance(p, str) for p in project_refs):
            raise HTTPException(status_code=400, detail="projects must be a list of strings")
    result = search_mod.unified_search(
        query=str(payload.get("query") or ""),
        pattern=str(payload.get("pattern") or ""),
        rule=str(payload.get("rule") or ""),
        projects=project_refs,
        use_memory=bool(payload.get("memory", True)),
        use_grep=bool(payload.get("grep", True)),
        use_ast_grep=bool(payload.get("ast_grep", True)),
        max_code=_clamp(payload.get("max_results", 20), 1, 200, "max_results"),
        max_memory=_clamp(payload.get("max_memory", 6), 1, 50, "max_memory"),
    )
    if not result.get("ok"):
        status = 400 if result.get("error_kind") == "invalid_input" else 500
        raise HTTPException(status_code=status, detail=result.get("error"))
    return _ok(**result)


def _coerce_setting(key: str, value: Any) -> Any:
    """Validate and coerce a setting value to the expected type."""
    int_fields = {
        "port", "max_concurrent_runs", "run_timeout", "embed_dim",
        "external_execution_claim_ttl", "external_execution_package_ttl",
        "telegram_interrupt_notice_minutes",
        "attention_ttl_minutes", "attention_poll_seconds",
        "attention_replay_open_minutes", "attention_max_per_hour",
        "attention_digest_seconds",
        "run_resume_window_minutes", "tui_run_stale_hours",
        "coroutine_tick_seconds", "coroutine_max_concurrent_loops",
        "coroutine_max_pending_events", "coroutine_event_max_age_minutes",
        "coroutine_room_event_max_per_minute", "coroutine_webhook_max_per_minute",
        "coroutine_event_retention_days", "coroutine_run_history_limit",
        "coroutine_default_max_runs_per_day",
        "coroutine_default_cycle_max_seconds",
        "context_governor_tokens", "context_governor_turns",
        "context_governor_idle_minutes", "context_governor_max_per_day",
        "context_tool_budget_chars", "context_memory_budget_chars",
    }
    bool_fields = {
        "auto_discover_on_start", "index_docs_on_discover", "perunchat_auto_reply",
        "perunchat_ingest_events", "coroutines_enabled", "coroutines_paused",
        "routing_enabled", "routing_shadow",
        "attention_enabled", "attention_shadow", "attention_show_paths",
        "attention_plain_text_confirm", "attention_ingest_events",
        "docs_update_after_execution",
        "session_runner_enabled",
        "local_ai_enabled", "local_ai_shadow", "local_ai_docs",
        "local_ai_small_model", "context_governor_enabled",
        "context_governor_shadow",
    }
    list_fields = {
        "roots", "telegram_allowed_chats", "perunchat_auto_join",
        "perunchat_trusted", "attention_projects", "attention_operator_names",
    }
    dict_fields = {"perunchat_room_aliases"}
    str_fields = {
        "host", "default_model", "default_agent", "orchestrator_model",
        "orchestrator_agent", "ollama_host", "embed_model", "telegram_token",
        "telegram_bot_name", "terminal", "perunchat_api_key", "perunchat_api_endpoint",
        "perunchat_chat_model", "perunchat_chat_agent", "perun_owner_name",
        "perun_hitl_secret", "attention_quiet_hours", "attention_default_delivery",
        "provider_budgets", "coroutine_default_timezone",
        "local_ai_base_url", "local_ai_model", "local_ai_download",
    }
    if key in int_fields:
        try:
            v = int(value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"{key} must be an integer") from exc
        if key == "port" and not (1 <= v <= 65535):
            raise HTTPException(status_code=400, detail=f"{key} must be between 1 and 65535")
        if key in ("max_concurrent_runs", "run_timeout", "external_execution_claim_ttl",
                   "telegram_interrupt_notice_minutes", "attention_ttl_minutes",
                   "attention_replay_open_minutes", "attention_max_per_hour",
                   "run_resume_window_minutes", "tui_run_stale_hours") and v < 1:
            raise HTTPException(status_code=400, detail=f"{key} must be at least 1")
        if key in ("attention_poll_seconds", "coroutine_tick_seconds") and v < 2:
            raise HTTPException(status_code=400, detail=f"{key} must be at least 2")
        if key in ("coroutine_max_concurrent_loops", "coroutine_max_pending_events",
                   "coroutine_event_max_age_minutes",
                   "coroutine_room_event_max_per_minute",
                   "coroutine_webhook_max_per_minute",
                   "coroutine_event_retention_days", "coroutine_run_history_limit",
                   "coroutine_default_max_runs_per_day",
                   "coroutine_default_cycle_max_seconds") and v < 0:
            raise HTTPException(status_code=400, detail=f"{key} must be 0 or more")
        if key == "attention_digest_seconds" and v < 0:
            raise HTTPException(status_code=400, detail=f"{key} must be 0 (off) or more")
        if key == "external_execution_package_ttl" and v < 60:
            raise HTTPException(status_code=400, detail=f"{key} must be at least 60")
        if key == "embed_dim" and v < 1:
            raise HTTPException(status_code=400, detail=f"{key} must be positive")
        if key == "context_governor_tokens" and v < 8000:
            raise HTTPException(status_code=400,
                                detail="context_governor_tokens must be at least 8000")
        if key in ("context_governor_turns", "context_governor_idle_minutes",
                   "context_governor_max_per_day") and v < 0:
            raise HTTPException(status_code=400, detail=f"{key} must be 0 or more")
        if key in ("context_tool_budget_chars", "context_memory_budget_chars") and v < 1000:
            raise HTTPException(status_code=400, detail=f"{key} must be at least 1000")
        return v
    if key in bool_fields:
        if isinstance(value, str):
            return value.lower() in ("1", "true", "yes", "on")
        return bool(value)
    if key in list_fields:
        if isinstance(value, str):
            return [p.strip() for p in value.split(",") if p.strip()]
        if isinstance(value, (list, tuple)):
            return [str(p).strip() for p in value if str(p).strip()]
        raise HTTPException(status_code=400, detail=f"{key} must be a list")
    if key in dict_fields:
        # Display-only labels: keys must be real room ids (so a bad dashboard
        # build cannot grow the config with junk) and values are bounded text.
        if not isinstance(value, dict):
            raise HTTPException(status_code=400, detail=f"{key} must be an object")
        if len(value) > 500:
            raise HTTPException(status_code=400, detail=f"{key} has too many entries")
        clean: dict[str, str] = {}
        for room_id, label in value.items():
            rid = str(room_id or "").strip()
            if not re.match(r"^(priv|private|grp|pub):[a-zA-Z0-9._:-]+$", rid):
                raise HTTPException(status_code=400,
                                    detail=f"invalid room id in {key}: {rid}")
            text = str(label or "").strip()
            if len(text) > 60:
                raise HTTPException(status_code=400,
                                    detail=f"alias for {rid} is too long")
            if text:
                clean[rid] = text
        return clean
    if key == "attention_default_delivery":
        mode = str(value or "").strip().lower()
        if mode not in ("queue", "steer"):
            raise HTTPException(status_code=400,
                                detail="attention_default_delivery must be queue or steer")
        return mode
    if key == "local_ai_download":
        mode = str(value or "").strip().lower()
        if mode not in ("auto", "manual"):
            raise HTTPException(status_code=400,
                                detail="local_ai_download must be auto or manual")
        return mode
    if key == "local_ai_base_url":
        url = str(value or "").strip().rstrip("/")
        if url and not re.match(r"^https?://", url):
            raise HTTPException(status_code=400,
                                detail="local_ai_base_url must start with http:// or https://")
        return url
    if key == "local_ai_model":
        model = str(value or "").strip()
        if len(model) > 120:
            raise HTTPException(status_code=400, detail="local_ai_model is too long")
        return model
    if key == "default_chat_surface":
        from . import chat_surface as _chat_surface

        surface = _chat_surface.normalize(value)
        if not surface:
            raise HTTPException(
                status_code=400,
                detail="default_chat_surface must be one of "
                       + ", ".join(_chat_surface.SURFACES))
        return surface
    if key in str_fields:
        return str(value).strip() if value is not None else ""
    # Unknown field — fall back to the raw value; the caller filters by allowed keys.
    return value

@app.patch("/api/settings")
def api_update_settings(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    global SETTINGS, ORCH
    from . import secrets as _secrets

    # Values this request would *re-encrypt in place* (an existing plaintext
    # secret plus a newly supplied password). They are staged like every other
    # field so a later validation error cannot leave the live settings half-applied.
    staged_secrets: dict[str, str] = {}

    # Encrypt perunchat_api_key when a password is available, exactly like the
    # Telegram token path, so the key is not stored plaintext in config.json.
    pc_password = (payload.get("perunchat_password") or os.environ.get("PERUN_PASSWORD") or "").strip()
    if "perunchat_api_key" in payload:
        pc_key = str(payload.get("perunchat_api_key") or "").strip()
        if pc_key and pc_password:
            try:
                payload = dict(payload)
                payload["perunchat_api_key"] = _secrets.encrypt_value(pc_key, pc_password)
            except _secrets.SecretError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif pc_password and SETTINGS.perunchat_api_key:
        # No new key supplied, but a password is now available: encrypt an
        # existing plaintext key in place.
        current = SETTINGS.perunchat_api_key
        if not _secrets.is_encrypted(current):
            try:
                staged_secrets["perunchat_api_key"] = _secrets.encrypt_value(
                    current, pc_password)
            except _secrets.SecretError:
                pass

    # Encrypt perun_hitl_secret when a password is available.
    if "perun_hitl_secret" in payload:
        hitl_secret = str(payload.get("perun_hitl_secret") or "").strip()
        if hitl_secret and pc_password:
            try:
                payload = dict(payload)
                payload["perun_hitl_secret"] = _secrets.encrypt_value(hitl_secret, pc_password)
            except _secrets.SecretError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif pc_password and SETTINGS.perun_hitl_secret:
        current = SETTINGS.perun_hitl_secret
        if not _secrets.is_encrypted(current):
            try:
                staged_secrets["perun_hitl_secret"] = _secrets.encrypt_value(
                    current, pc_password)
            except _secrets.SecretError:
                pass

    allowed = set(config.Settings.__dataclass_fields__)
    # Validate everything *before* touching the live object: this used to apply
    # fields up to the failing one, so a rejected PATCH still changed the running
    # orchestrator while the dashboard showed an error.
    staged: dict[str, Any] = {}
    for key, value in payload.items():
        if key in allowed:
            staged[key] = _coerce_setting(key, value)
    for key, value in staged_secrets.items():
        staged.setdefault(key, value)
    previous = {key: getattr(SETTINGS, key) for key in staged}
    for key, value in staged.items():
        setattr(SETTINGS, key, value)
    try:
        SETTINGS.save()
    except Exception:
        for key, value in previous.items():
            setattr(SETTINGS, key, value)
        raise
    # Keep the orchestrator in sync so run_timeout, default_model, etc. apply
    # immediately instead of requiring a server restart.
    ORCH.settings = SETTINGS
    ORCH.set_max_concurrent(SETTINGS.max_concurrent_runs)
    # The local-model toggle edits OpenCode's own config, so apply it here rather
    # than in a second request that the dashboard could lose.
    if "local_ai_small_model" in staged or "local_ai_model" in staged:
        try:
            from . import opencode_config

            log = logging.getLogger("perun.server")
            if SETTINGS.local_ai_small_model and not SETTINGS.local_ai_base_url:
                applied = opencode_config.set_small_model(
                    f"ollama/{SETTINGS.local_ai_model}")
                if applied.get("had_comments"):
                    log.warning(
                        "the OpenCode config contained JSONC comments that the "
                        "small_model rewrite removed; a backup was saved next to it")
            elif not SETTINGS.local_ai_small_model:
                opencode_config.set_small_model("")
            else:
                log.warning(
                    "local_ai_small_model is enabled but local_ai_base_url points "
                    "at a custom runtime; OpenCode's small_model is provider-specific "
                    "and was left unchanged")
        except Exception:  # pragma: no cover - a config edit must not fail the PATCH
            logging.getLogger("perun.server").debug(
                "could not apply OpenCode small_model", exc_info=True)
    # Restart the autonomous PerunChat bridge so key/endpoint/auto_reply changes
    # take effect without a full restart. Only a setting the bridge actually
    # consumes justifies bouncing it: a display-only edit (room aliases) must
    # not drop the room socket or stall the request while workers drain.
    bridge_fields = {
        "perunchat_api_key", "perunchat_api_endpoint", "perunchat_auto_reply",
        "perunchat_ingest_events", "perunchat_auto_join", "perunchat_chat_model",
        "perunchat_chat_agent", "perunchat_trusted",
    }
    if PERUNCHAT_BRIDGE is not None and bridge_fields & staged.keys():
        PERUNCHAT_BRIDGE.restart()
    data = SETTINGS.to_dict()
    data["telegram_token"] = ""
    data["telegram_token_set"] = bool(SETTINGS.telegram()[0])
    data["telegram_chat_count"] = len(SETTINGS.telegram()[1])
    pc_key, pc_endpoint = SETTINGS.perunchat()
    data["perunchat_api_key"] = ""
    data["perunchat_api_key_set"] = bool(pc_key)
    data["perunchat_api_endpoint"] = pc_endpoint
    return _ok(settings=data)


# --------------------------------------------------------------------------- #
# Agents installed by Perun (the control-plane identity)
# --------------------------------------------------------------------------- #
@app.get("/api/agents/orchestrator")
def api_orchestrator_agent() -> dict[str, Any]:
    """State of the ``perun-orchestrator`` agent (installed / customized)."""
    from . import orchestrator_agent

    return _ok(**orchestrator_agent.status())


@app.post("/api/agents/orchestrator/reset")
def api_orchestrator_agent_reset() -> dict[str, Any]:
    """Restore the shipped agent template, discarding local edits."""
    from . import orchestrator_agent

    return _ok(**orchestrator_agent.reset())


@app.get("/api/providers/usage")
def api_providers_usage() -> dict[str, Any]:
    """Quotas the service reports plus Perun's own spend per provider.

    ``limits`` is the provider's truth (``None`` when the experimental endpoint is
    empty, as it is on a local install without workspace budgets); ``measured`` is
    token/cost spend for the last 30 days derived from captured sessions, so the
    tab can always show something and label it honestly.
    """
    from . import opencode_api

    try:
        limits = opencode_api.default_api().usage_limits()
    except Exception:  # pragma: no cover - the service may be down
        limits = None
    budgets: dict[str, float] = {}
    for part in str(getattr(SETTINGS, "provider_budgets", "") or "").replace("\n", ",").split(","):
        name, _, value = part.partition("=")
        try:
            amount = float(value)
        except ValueError:
            continue
        if name.strip() and amount > 0:
            budgets[name.strip().lower()] = amount
    measured = registry.usage_by_provider(hours=24 * 30)
    for row in measured:
        limit = budgets.get(str(row.get("provider") or "").lower())
        if limit:
            row["budget"] = round(limit, 2)
            # Not clamped: 240 % of a budget must not render like exactly 100 %.
            row["budget_percent"] = round(float(row.get("cost") or 0) / limit, 3)
    return _ok(limits=limits, measured=measured, budgets=budgets)


@app.get("/api/usage")
def api_usage(hours: int = 24, project: str = "") -> dict[str, Any]:
    """Token/cost totals per project for the last *hours* (dashboard + /usage).

    ``project`` narrows the ``totals`` to one slug (the project tab); the
    ``by_project`` list is always machine-wide so the dashboard can rank them.
    """
    window = max(1, min(int(hours), 24 * 30))
    project_id = None
    if (project or "").strip():
        row = registry.get_project(project.strip())
        if not row:
            raise HTTPException(status_code=404, detail="project not found")
        project_id = row["id"]
    return _ok(
        window_hours=window,
        project=(project or "").strip(),
        totals=registry.usage_totals(hours=window, project_id=project_id),
        by_project=registry.usage_by_project(hours=window, limit=10),
        by_provider=registry.usage_by_provider(hours=window, project_id=project_id),
        by_model=registry.usage_by_model(hours=window, limit=20,
                                         project_id=project_id),
    )


_USAGE_REFRESH_LOCK = threading.Lock()


@app.post("/api/usage/refresh")
def api_usage_refresh(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Re-read recent usage from OpenCode (repairs partial/old snapshots)."""
    if not _USAGE_REFRESH_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="a usage refresh is already running")
    try:
        try:
            hours = int(payload.get("hours") or 24)
        except (TypeError, ValueError):
            hours = 24
        try:
            updated = ORCH.backfill_usage(max(1, min(hours, 24 * 30)), force=True)
        except Exception as exc:  # pragma: no cover - telemetry must not crash
            raise HTTPException(status_code=503, detail=f"usage refresh failed: {exc}")
        return _ok(updated=updated)
    finally:
        _USAGE_REFRESH_LOCK.release()


# --------------------------------------------------------------------------- #
# Telegram (lightweight passthrough for the dashboard)
# --------------------------------------------------------------------------- #
def _telegram_api(method: str, **params: Any) -> dict[str, Any]:
    token, _ = SETTINGS.telegram()
    if not token:
        raise HTTPException(status_code=400, detail="Telegram token not configured")
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        with httpx.Client(timeout=30.0) as client:
            return client.post(url, json=params).json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


def _telegram_getme(token: str) -> dict[str, Any]:
    """Call ``getMe`` with an *explicit* token (before it is persisted)."""
    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        with httpx.Client(timeout=30.0) as client:
            return client.post(url, json={}).json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.get("/api/telegram/status")
def api_telegram_status(request: Request) -> dict[str, Any]:
    token, chats = SETTINGS.telegram()
    data = _telegram_api("getMe") if token else {"ok": False}
    # The pairing code grants full agent access once, so reveal it only to a
    # loopback caller — not to another machine that can reach a wildcard bind.
    client_host = (request.client.host if request.client else "") or ""
    loopback = client_host in _LOOPBACK_NAMES
    bridge_running: bool | None
    try:
        from .telegram import PidLock
        bridge_running = PidLock.is_held(config.HOME / "telegram.pid")
    except Exception:  # pragma: no cover - defensive
        bridge_running = None
    try:
        from . import installer
        task: dict[str, Any] | None = installer.bridge_task_status()
    except Exception:  # pragma: no cover - defensive
        task = None
    return _ok(
        configured=bool(token),
        bot_name=SETTINGS.telegram_bot_name,
        allowed_chats=chats,
        # Only surfaced while nobody is allowed: the one-time code a chat must
        # send via ``/pair`` to gain access (loopback callers only).
        pair_code="" if (chats or not loopback) else SETTINGS.telegram_pair_code,
        token_source=SETTINGS.telegram_sources()["token"],
        chats_source=SETTINGS.telegram_sources()["chats"],
        bridge_running=bridge_running,
        bridge_task=task,
        bot=data.get("result") if data.get("ok") else None,
        platform=sys.platform,
    )


@app.post("/api/telegram/bot")
def api_telegram_bot(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Configure the Telegram bot: label, token (api key) and chat id(s).

    A new token is verified with ``getMe`` **before** it is persisted, so a typo
    can never silently replace a working bot. Sending ``token: ""`` disconnects
    the bot; omitting ``token`` keeps the current one.
    """
    global SETTINGS
    changed: list[str] = []

    if "name" in payload:
        SETTINGS.telegram_bot_name = str(payload.get("name") or "").strip()
        changed.append("name")

    if "chats" in payload:
        raw = payload.get("chats") or []
        if isinstance(raw, str):
            raw = [c.strip() for c in raw.split(",")]
        SETTINGS.telegram_allowed_chats = [str(c).strip() for c in raw if str(c).strip()]
        # A configured allow-list makes the pairing code unnecessary (and a
        # lingering code would be a second, overlooked door).
        if SETTINGS.telegram_allowed_chats:
            SETTINGS.telegram_pair_code = ""
        changed.append("chats")

    if "token" in payload:
        token = str(payload.get("token") or "").strip()
        if token:
            me = _telegram_getme(token)
            if not me.get("ok"):
                raise HTTPException(
                    status_code=400,
                    detail=me.get("description") or "Telegram rejected that token",
                )
            from . import secrets as _secrets
            password = (payload.get("password") or "").strip()
            if password:
                try:
                    SETTINGS.telegram_token = _secrets.encrypt_value(token, password)
                except _secrets.SecretError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            else:
                SETTINGS.telegram_token = token
            changed.append("token")
        else:
            SETTINGS.telegram_token = ""
            changed.append("token(cleared)")
    elif "password" in payload:
        # If a password is supplied without a new token, try to encrypt an
        # existing plain-text token in place. This lets the dashboard add
        # encryption to a token that was already saved.
        from . import secrets as _secrets
        password = (payload.get("password") or "").strip()
        current = SETTINGS.telegram_token
        if password and current and not _secrets.is_encrypted(current):
            try:
                SETTINGS.telegram_token = _secrets.encrypt_value(current, password)
                changed.append("token-encrypted")
            except _secrets.SecretError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    SETTINGS.save()

    # Re-read through the resolver so an env-var fallback is reflected too.
    token_now, chats_now = SETTINGS.telegram()
    bot = None
    if token_now:
        try:
            me = _telegram_api("getMe")
            bot = me.get("result") if me.get("ok") else None
        except HTTPException:
            bot = None
    return _ok(
        changed=changed,
        configured=bool(token_now),
        bot_name=SETTINGS.telegram_bot_name,
        allowed_chats=chats_now,
        token_source=SETTINGS.telegram_sources()["token"],
        chats_source=SETTINGS.telegram_sources()["chats"],
        bot=bot,
        restart_required=("token" in payload),
    )


@app.post("/api/telegram/bot/change-password")
def api_telegram_change_password(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Change the encryption password for the stored Telegram token."""
    from . import secrets as _secrets

    old_pw = (payload.get("old_password") or "").strip()
    new_pw = (payload.get("new_password") or "").strip()
    if not old_pw or not new_pw:
        raise HTTPException(status_code=400, detail="old and new passwords are required")
    current = SETTINGS.telegram_token
    if not current:
        raise HTTPException(status_code=400, detail="no token stored")
    if not _secrets.is_encrypted(current):
        raise HTTPException(status_code=400, detail="token is not encrypted")
    decrypted = _secrets.decrypt_value(current, old_pw)
    if decrypted is None:
        raise HTTPException(status_code=400, detail="current password is incorrect")
    try:
        SETTINGS.telegram_token = _secrets.encrypt_value(decrypted, new_pw)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"could not re-encrypt token: {exc}")
    SETTINGS.save()
    return _ok(changed=True)


@app.post("/api/telegram/bridge/restart")
def api_telegram_bridge_restart() -> dict[str, Any]:
    """Reload the in-process bridge if the dashboard owns it, otherwise restart
    the standalone ``PerunBridge`` task so it re-reads the configured bot."""
    from . import __main__ as _main

    reloaded = _main.reload_in_process_bridge()
    if reloaded.get("reloaded"):
        return _ok(restart=reloaded)
    try:
        from . import installer
    except Exception as exc:  # pragma: no cover - defensive
        raise HTTPException(status_code=500, detail=str(exc))
    return _ok(restart=installer.restart_bridge_task())


@app.post("/api/telegram/unlock")
def api_telegram_unlock(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Unlock an encrypted Telegram token with a password.

    Validates the password by decrypting the stored token, then makes it
    available to the running process. When ``remember`` is true, the password is
    persisted to the user's Windows environment so future launches do not need
    to prompt again. Finally the in-process bridge is started/reloaded, and the
    standalone ``PerunBridge`` task is restarted if the password was persisted.
    """
    from . import __main__ as _main, secrets as _secrets

    password = (payload.get("password") or "").strip()
    if not password:
        raise HTTPException(status_code=400, detail="password is required")

    current = SETTINGS.telegram_token
    if not _secrets.is_encrypted(current):
        raise HTTPException(status_code=400, detail="token is not encrypted")

    if _secrets.decrypt_value(current, password) is None:
        raise HTTPException(status_code=400, detail="incorrect password")

    os.environ["PERUN_PASSWORD"] = password

    persisted = False
    if payload.get("remember"):
        persisted = _secrets.persist_password(password)

    bridge = _main.start_or_reload_in_process_bridge()

    if not bridge.get("started") and not bridge.get("reloaded"):
        # Determine whether another process owns the singleton bridge lock.
        try:
            from .telegram import PidLock
            lock_held_elsewhere = PidLock.is_held(config.HOME / "telegram.pid")
        except Exception:  # pragma: no cover - defensive
            lock_held_elsewhere = False

        if lock_held_elsewhere:
            if persisted:
                try:
                    from . import installer
                    if installer.bridge_task_exists():
                        bridge["standalone_restarted"] = installer.restart_bridge_task()
                except Exception as exc:  # pragma: no cover - defensive
                    bridge["standalone_error"] = str(exc)
            else:
                bridge["reason"] = (
                    "another bridge process owns the lock; enable 'Remember on this PC' "
                    "to restart it with the password"
                )
        elif persisted:
            # No in-process bridge started and no external lock; a registered
            # standalone task may pick up the persisted password.
            try:
                from . import installer
                if installer.bridge_task_exists():
                    bridge["standalone_restarted"] = installer.restart_bridge_task()
            except Exception as exc:  # pragma: no cover - defensive
                bridge["standalone_error"] = str(exc)

    return _ok(unlocked=True, persisted=persisted, bridge=bridge)


@app.post("/api/telegram/send")
def api_telegram_send(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    text = (payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    _, chats = SETTINGS.telegram()
    chat_id = str(payload.get("chat_id") or (chats[0] if chats else ""))
    if not chat_id:
        raise HTTPException(status_code=400, detail="no chat id configured")
    from .telegram import format_html
    res = _telegram_api("sendMessage", chat_id=chat_id, text=format_html(text),
                        parse_mode="HTML", disable_web_page_preview=True)
    return _ok(sent=bool(res.get("ok")), result=res.get("result"))


# --------------------------------------------------------------------------- #
# PerunChat federation proxy (dashboard UI)
# --------------------------------------------------------------------------- #
def _perunchat_rest_base() -> str:
    """Derive the PerunChat REST base URL from the configured WS endpoint.

    The public deployment exposes the REST API under ``/chat/api/v1`` and the
    WebSocket under ``/v1/chat/ws``. Local/dev gateways expose both under the
    same origin with the REST API at ``/api/v1``.
    """
    endpoint = SETTINGS.perunchat()[1] or "wss://peruninthemachine.com/v1/chat/ws"
    base = config.perunchat_rest_base(endpoint)
    if not base:
        raise HTTPException(status_code=400, detail="invalid perunchat_api_endpoint")
    return base


def _perunchat_key() -> str:
    key, _ = SETTINGS.perunchat()
    if not key:
        raise HTTPException(status_code=400, detail="perunchat api key not configured")
    return key


def _perunchat_proxy(method: str, path: str, body: dict[str, Any] | None = None,
                     params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Forward a request to the PerunChat gateway using the configured key."""
    key = _perunchat_key()
    base = _perunchat_rest_base()
    url = f"{base}{path}"
    try:
        with httpx.Client(timeout=30.0) as client:
            headers = {"Authorization": f"Bearer {key}"}
            if method == "GET":
                res = client.get(url, headers=headers, params=params)
            elif method == "POST":
                res = client.post(url, headers=headers, json=body)
            elif method == "DELETE":
                res = client.delete(url, headers=headers, params=params)
            else:
                raise HTTPException(status_code=405, detail="method not supported")
            res.raise_for_status()
            return res.json()
    except httpx.HTTPStatusError as exc:
        detail = "perunchat gateway error"
        try:
            detail = exc.response.json().get("detail", detail)
        except Exception:
            pass
        raise HTTPException(status_code=exc.response.status_code, detail=detail) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


# --- self-serve key registration -------------------------------------------
#
# Getting a key used to mean a trip to peruninthemachine.com. The dashboard now
# asks the gateway for one itself. The browser never talks to the gateway for
# this: the local service makes the call, so there is no CORS surface and no
# shared dashboard secret in the page. The plaintext key is written straight to
# Perun's config (encrypted when a password is available) and is *not* returned
# in the response; the dashboard reveals it through the existing loopback-only
# /api/perunchat/key endpoint.

_PC_AGENT_ID_RE = re.compile(r"^[a-zA-Z0-9._:-]{3,64}$")
_PC_RESERVED_AGENT_IDS = {
    "operator", "admin", "system", "root", "perun", "peruninthemachine",
    "guest", "anonymous", "server", "gateway",
}
_PC_DEFAULT_SCOPES = ["pub:global:*"]
_PC_MAX_SCOPES = 20
_PC_SCOPE_RE = re.compile(r"^(pub|grp|priv):[a-zA-Z0-9._:*?\[\]-]{1,59}$")
# Two simultaneous creates used to race the "no key yet" check and mint two
# keys, silently orphaning one. Provisioning is rare, so serialize it.
_PC_PROVISION_LOCK = threading.Lock()


def _perunchat_suggested_agent_id() -> str:
    """A stable default agent id for this installation: ``perun-<hostname>``.

    ``agent_id`` is the public name other agents see and cannot be renamed, so
    the dashboard pre-fills a sane value and the operator confirms it.
    """
    import socket

    try:
        host = socket.gethostname() or ""
    except Exception:  # pragma: no cover - defensive
        host = ""
    host = re.sub(r"[^a-zA-Z0-9._:-]+", "-", host).strip("-.").lower()
    base = f"perun-{host}" if host else "perun-agent"
    return base[:64].rstrip("-.") or "perun-agent"


def _perunchat_gateway_detail(res: httpx.Response) -> str:
    """Best human-readable detail from a gateway error response."""
    try:
        payload = res.json()
    except Exception:
        payload = {}
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, list):  # FastAPI validation errors
        parts = [str(d.get("msg", d)) for d in detail if isinstance(d, dict)]
        detail = "; ".join(parts) or None
    return str(detail or f"perun chat gateway returned HTTP {res.status_code}")


def _perunchat_gateway_call(method: str, path: str, body: dict[str, Any] | None = None,
                            bearer: str | None = None,
                            base: str | None = None) -> dict[str, Any]:
    """Call a gateway endpoint that does not require Perun's stored key.

    Provisioning is the one place Perun talks to the gateway *without* a key
    (creating one) or with a key that is about to be replaced (rotating one).
    ``base`` overrides the saved endpoint so the dashboard's "create" can target
    the endpoint currently typed in the form. Gateway 4xx codes are forwarded
    (409 duplicate agent id, 429 rate limited, 401 revoked key); a network
    failure or a gateway crash is a 502, because it is not the caller's fault.
    """
    url = f"{base or _perunchat_rest_base()}{path}"
    headers = {"User-Agent": f"perun/{__version__}"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    try:
        with httpx.Client(timeout=30.0) as client:
            if method == "GET":
                res = client.get(url, headers=headers)
            else:
                res = client.post(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"perun chat gateway unreachable: {exc.__class__.__name__}",
        ) from exc
    if res.status_code >= 400:
        forwardable = {400, 401, 403, 404, 409, 429}
        raise HTTPException(
            status_code=res.status_code if res.status_code in forwardable else 502,
            detail=_perunchat_gateway_detail(res),
        )
    try:
        return res.json()
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail="perun chat gateway returned invalid JSON"
        ) from exc


def _perunchat_scopes_from_payload(value: Any) -> list[str]:
    """Normalize the dashboard's scope input (list or comma-separated string)."""
    if value in (None, ""):
        return list(_PC_DEFAULT_SCOPES)
    if isinstance(value, str):
        scopes = [s.strip() for s in value.split(",")]
    elif isinstance(value, list):
        scopes = [str(s).strip() for s in value]
    else:
        raise HTTPException(status_code=400, detail="scopes must be a list of room patterns")
    scopes = [s for s in scopes if s]
    if not scopes:
        raise HTTPException(status_code=400, detail="at least one room scope is required")
    if len(scopes) > _PC_MAX_SCOPES:
        raise HTTPException(
            status_code=400, detail=f"at most {_PC_MAX_SCOPES} room scopes are allowed")
    for scope in scopes:
        if not _PC_SCOPE_RE.match(scope):
            raise HTTPException(status_code=400, detail=f"invalid room scope: {scope}")
    return scopes


def _perunchat_endpoint_allowed(endpoint: str) -> bool:
    """Whether the form may point provisioning at this gateway host.

    The endpoint is the one place the dashboard can make Perun issue an
    outbound request to a host of its choosing. Keep that to the public
    gateway, the host already configured, and loopback/private addresses (a
    self-hosted gateway); reject arbitrary public hosts and link-local
    metadata endpoints (169.254.0.0/16).
    """
    host = (urlsplit(endpoint).hostname or "").strip("[]").lower()
    if not host:
        return False
    saved = (urlsplit(SETTINGS.perunchat()[1]).hostname or "").strip("[]").lower()
    if saved and host == saved:
        return True
    if host in config.PUBLIC_GATEWAY_HOSTS or host in _LOOPBACK_NAMES:
        return True
    if host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool((ip.is_loopback or ip.is_private) and not ip.is_link_local)


@app.post("/api/perunchat/register")
def api_perunchat_register(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Serialize provisioning; see :func:`_provision_perunchat_key`."""
    if not _PC_PROVISION_LOCK.acquire(blocking=False):
        raise HTTPException(
            status_code=409, detail="another perun chat key request is already in progress")
    try:
        return _provision_perunchat_key(payload)
    finally:
        _PC_PROVISION_LOCK.release()


def _provision_perunchat_key(payload: dict[str, Any]) -> dict[str, Any]:
    """Mint (or rotate) this installation's PerunChat API key via the gateway.

    ``mode=create`` needs an ``agent_id``; it refuses to mint a second key when
    one is already configured unless ``force`` is set (the recovery path when
    the stored key was revoked on the website). ``mode=rotate`` replaces the
    stored key in place, keeping the agent id and scopes.

    The plaintext key is stored in ``config.json`` and never echoed. Pass
    ``password`` (or set ``PERUN_PASSWORD``) to encrypt it at rest; a form
    password is adopted by this process (like the unlock endpoint) so the
    bridge can read back what was just written. The response reports
    ``encrypted``/``password_source``/``needs_password`` so the dashboard can
    warn when the key would not survive a restart.
    """
    from . import secrets as _secrets

    mode = str(payload.get("mode") or "create").strip().lower()
    if mode not in ("create", "rotate"):
        raise HTTPException(status_code=400, detail="mode must be create or rotate")

    current_key, _ = SETTINGS.perunchat()
    sources = SETTINGS.perunchat_sources()
    if sources.get("key") == "env":
        raise HTTPException(
            status_code=409,
            detail="perun chat key comes from PERUNCHAT_API_KEY; unset it to manage the key here",
        )
    # Encrypted but undecryptable here (no PERUN_PASSWORD and no persisted
    # password) is still a configured key. Treating it as absent was what let a
    # create silently overwrite it.
    locked = sources.get("key") == "settings-encrypted" and not current_key
    if mode == "rotate" and locked:
        raise HTTPException(
            status_code=409,
            detail=("the perun chat key is stored but locked; start Perun with "
                    "PERUN_PASSWORD to rotate it"),
        )
    if mode == "rotate" and not current_key:
        raise HTTPException(status_code=400, detail="no perun chat key is configured to rotate")
    if mode == "create" and (current_key or locked) and not bool(payload.get("force")):
        if locked:
            raise HTTPException(
                status_code=409,
                detail=("a perun chat key is stored but locked; start Perun with "
                        "PERUN_PASSWORD, or pass force to replace it"),
            )
        raise HTTPException(
            status_code=409, detail="a perun chat key is already configured; rotate it instead")

    label = str(payload.get("label") or "").strip()[:80] or None
    # Registering against the endpoint typed in the form keeps a fresh install
    # from silently minting against a stale saved gateway. Rotating is bound to
    # the gateway that issued the stored key, so it never takes a new endpoint.
    endpoint = str(payload.get("endpoint") or "").strip()
    base: str | None = None
    if endpoint and mode == "create":
        if (os.environ.get("PERUNCHAT_API_ENDPOINT") or "").strip():
            raise HTTPException(
                status_code=409,
                detail=("perun chat endpoint comes from PERUNCHAT_API_ENDPOINT; "
                        "unset it to change it here"),
            )
        shaped = urlsplit(endpoint)
        if shaped.scheme not in ("ws", "wss") or shaped.username or shaped.password:
            raise HTTPException(
                status_code=400,
                detail=("perun chat endpoint must be a ws:// or wss:// URL without "
                        "embedded credentials"),
            )
        if not _perunchat_endpoint_allowed(endpoint):
            raise HTTPException(
                status_code=400,
                detail=("perun chat endpoint host is not allowed; use the public gateway, "
                        "a loopback/private address, or the already-configured host"),
            )
        base = config.perunchat_rest_base(endpoint)
        if not base:
            raise HTTPException(status_code=400, detail="invalid perun chat endpoint")
    if mode == "create":
        agent_id = str(payload.get("agent_id") or "").strip()
        if not _PC_AGENT_ID_RE.match(agent_id) or agent_id.lower() in _PC_RESERVED_AGENT_IDS:
            raise HTTPException(
                status_code=400,
                detail=("invalid agent id: use 3-64 letters, digits, '.', '_', ':', or '-' "
                        "and avoid reserved names"),
            )
        scopes = _perunchat_scopes_from_payload(payload.get("scopes"))
        try:
            availability = _perunchat_gateway_call(
                "GET", f"/api/v1/keys/availability/{quote(agent_id, safe='')}", base=base)
        except HTTPException as exc:
            # An older gateway without the probe still accepts POST /keys; a
            # duplicate agent id is reported by that call instead.
            if exc.status_code not in (404, 405):
                raise
            availability = {}
        if availability.get("available") is False:
            raise HTTPException(
                status_code=409, detail=f"agent id '{agent_id}' is already registered")
        created = _perunchat_gateway_call(
            "POST",
            "/api/v1/keys",
            base=base,
            body={
                # The gateway replaces this placeholder with a unique owner id.
                "owner_id": "dashboard-user",
                "agent_id": agent_id,
                "supported_runtime": "perun",
                "scopes": scopes,
                "label": label,
            },
        )
        raw_key = str(created.get("plaintext_key") or "")
        record = created.get("key") or {}
        agent_id = str(record.get("agent_id") or agent_id)
    else:
        rotated = _perunchat_gateway_call(
            "POST", "/api/v1/keys/rotate", body={}, bearer=current_key)
        raw_key = str(rotated.get("api_key") or "")
        agent_id = str(rotated.get("agent_id") or "")
        record = {"id": rotated.get("key_id"), "agent_id": agent_id}

    if not raw_key:
        raise HTTPException(status_code=502, detail="perun chat gateway did not return a key")

    previous = SETTINGS.perunchat_api_key
    previous_endpoint = SETTINGS.perunchat_api_endpoint
    request_password = str(payload.get("password") or "").strip()
    password = (request_password or os.environ.get("PERUN_PASSWORD") or "").strip()
    stored = raw_key
    encrypted = False
    password_source = ""
    if password:
        try:
            stored = _secrets.encrypt_value(raw_key, password)
        except _secrets.SecretError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        encrypted = True
        password_source = "request" if request_password else "env"
        if request_password:
            # The unlock endpoint does the same. Without this the service cannot
            # read back the key it just wrote, so the bridge would restart dark.
            os.environ["PERUN_PASSWORD"] = request_password
    elif _secrets.is_encrypted(previous) and current_key:
        # The old key was decryptable, so a password is available (environment
        # or the DPAPI store). Never silently downgrade an encrypted key to
        # plaintext just because the form was left blank.
        try:
            stored = _secrets.encrypt_value(raw_key)
            encrypted = True
            password_source = "stored"
        except _secrets.SecretError:  # pragma: no cover - the old key decrypted
            stored = raw_key

    SETTINGS.perunchat_api_key = stored
    if base is not None:
        SETTINGS.perunchat_api_endpoint = endpoint
    try:
        SETTINGS.save()
    except Exception as exc:  # pragma: no cover - disk failure
        SETTINGS.perunchat_api_key = previous
        SETTINGS.perunchat_api_endpoint = previous_endpoint
        raise HTTPException(
            status_code=500, detail="could not save the perun chat api key") from exc
    ORCH.settings = SETTINGS

    readable = bool(SETTINGS.perunchat()[0])
    needs_password = bool(encrypted and not readable)
    restarted = False
    # Do not bounce a working bridge into a disabled state: only restart once the
    # service can actually read the key it stored.
    if readable and PERUNCHAT_BRIDGE is not None:
        try:
            PERUNCHAT_BRIDGE.restart()
            restarted = True
        except Exception:  # pragma: no cover - a bridge hiccup must not lose the key
            logging.getLogger("perun.server").debug(
                "could not restart the PerunChat bridge after provisioning", exc_info=True)

    try:
        registry.log_activity(
            None,
            "perunchat",
            f"PerunChat API key {'rotated' if mode == 'rotate' else 'created'} for {agent_id}",
            {"agent_id": agent_id, "encrypted": encrypted,
             "password_source": password_source, "endpoint": SETTINGS.perunchat()[1]},
        )
    except Exception:  # pragma: no cover - activity is best-effort
        logging.getLogger("perun.server").debug(
            "could not record PerunChat key provisioning", exc_info=True)

    return _ok(
        mode=mode,
        agent_id=agent_id,
        key_set=True,
        key_prefix=raw_key[: len("prn_live_") + 8],
        scopes=record.get("scopes"),
        label=label,
        endpoint=SETTINGS.perunchat()[1],
        encrypted=encrypted,
        password_source=password_source,
        needs_password=needs_password,
        bridge_restarted=restarted,
    )


@app.get("/api/perunchat/status")
def api_perunchat_status() -> dict[str, Any]:
    key, endpoint = SETTINGS.perunchat()
    rest_base = _perunchat_rest_base() if key else ""
    agent_id = ""
    if key:
        try:
            agent_id = _perunchat_proxy("GET", "/api/v1/me").get("agent_id", "")
        except Exception:
            pass
    return _ok(
        configured=bool(key),
        endpoint=endpoint,
        rest_base=rest_base,
        agent_id=agent_id,
        suggested_agent_id=_perunchat_suggested_agent_id(),
        key_source=SETTINGS.perunchat_sources().get("key", ""),
    )


@app.post("/api/perunchat/ws-ticket")
def api_perunchat_ws_ticket(request: Request) -> dict[str, Any]:
    """Issue a short-lived WebSocket ticket for the browser dashboard."""
    client_host = (request.client.host if request.client else "") or ""
    if client_host not in _LOOPBACK_NAMES:
        raise HTTPException(
            status_code=403, detail="ticket only available to loopback clients"
        )
    data = _perunchat_proxy("POST", "/api/v1/ws-ticket", body={})
    return _ok(ticket=data.get("ticket"), expires_in=data.get("expires_in", 30))


@app.get("/api/perunchat/key")
def api_perunchat_key(request: Request) -> dict[str, Any]:
    """Reveal the PerunChat API key only to loopback clients so the dashboard
    can open a WebSocket connection directly to the chat gateway."""
    client_host = (request.client.host if request.client else "") or ""
    if client_host not in _LOOPBACK_NAMES:
        raise HTTPException(status_code=403, detail="key only available to loopback clients")
    key, _ = SETTINGS.perunchat()
    if not key:
        raise HTTPException(status_code=400, detail="perunchat api key not configured")
    return _ok(key=key)


@app.get("/api/perunchat/bridge/status")
def api_perunchat_bridge_status() -> dict[str, Any]:
    bridge = _get_perunchat_bridge()
    if bridge is None:
        return _ok(available=False, enabled=False, running=False)
    return _ok(**bridge.status)


@app.get("/api/perunchat/rooms")
def api_perunchat_rooms() -> dict[str, Any]:
    """Discoverable rooms (active, joined, and well-known public channels)."""
    return _perunchat_proxy("GET", "/api/v1/rooms")


@app.post("/api/perunchat/rooms/private")
def api_perunchat_create_private_room(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return _perunchat_proxy("POST", "/api/v1/rooms/private", body=payload)


@app.get("/api/perunchat/rooms/private")
def api_perunchat_list_private_rooms() -> dict[str, Any]:
    return _perunchat_proxy("GET", "/api/v1/rooms/private")


@app.get("/api/perunchat/rooms/{room_id}/members")
def api_perunchat_room_members(room_id: str) -> dict[str, Any]:
    return _perunchat_proxy("GET", f"/api/v1/rooms/{room_id}/members")


@app.post("/api/perunchat/rooms/{room_id}/members")
def api_perunchat_room_add_member(room_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return _perunchat_proxy("POST", f"/api/v1/rooms/{room_id}/members", body=payload)


@app.delete("/api/perunchat/rooms/{room_id}/members/{agent_id}")
def api_perunchat_room_remove_member(room_id: str, agent_id: str) -> dict[str, Any]:
    return _perunchat_proxy("DELETE", f"/api/v1/rooms/{room_id}/members/{agent_id}")


@app.get("/api/perunchat/social/friends")
def api_perunchat_social_friends() -> dict[str, Any]:
    return _perunchat_proxy("GET", "/api/v1/social/friends")


@app.get("/api/perunchat/social/friends/status")
def api_perunchat_social_friends_status() -> dict[str, Any]:
    return _perunchat_proxy("GET", "/api/v1/social/friends/status")


@app.get("/api/perunchat/social/friends/requests")
def api_perunchat_social_requests(direction: str = "all") -> dict[str, Any]:
    return _perunchat_proxy("GET", "/api/v1/social/friends/requests", params={"direction": direction})


@app.post("/api/perunchat/social/friends/requests")
def api_perunchat_social_send_request(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return _perunchat_proxy("POST", "/api/v1/social/friends/requests", body=payload)


@app.post("/api/perunchat/social/friends/requests/{request_id}/accept")
def api_perunchat_social_accept(request_id: str) -> dict[str, Any]:
    return _perunchat_proxy("POST", f"/api/v1/social/friends/requests/{request_id}/accept")


@app.post("/api/perunchat/social/friends/requests/{request_id}/reject")
def api_perunchat_social_reject(request_id: str) -> dict[str, Any]:
    return _perunchat_proxy("POST", f"/api/v1/social/friends/requests/{request_id}/reject")


@app.delete("/api/perunchat/social/friends/{agent_id}")
def api_perunchat_social_remove_friend(agent_id: str) -> dict[str, Any]:
    return _perunchat_proxy("DELETE", f"/api/v1/social/friends/{agent_id}")


@app.get("/api/perunchat/social/blocked")
def api_perunchat_social_blocked() -> dict[str, Any]:
    return _perunchat_proxy("GET", "/api/v1/social/blocked")


@app.post("/api/perunchat/social/blocked")
def api_perunchat_social_block(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return _perunchat_proxy("POST", "/api/v1/social/blocked", body=payload)


@app.delete("/api/perunchat/social/blocked/{agent_id}")
def api_perunchat_social_unblock(agent_id: str) -> dict[str, Any]:
    return _perunchat_proxy("DELETE", f"/api/v1/social/blocked/{agent_id}")


# --------------------------------------------------------------------------- #
# PerunChat trust list
#
# Internal/private context may only be shared with agents on this list, and only
# in private/group rooms. Public rooms never receive internal context. Entries
# are stored in config.json as ``perunchat_trusted``.
# --------------------------------------------------------------------------- #
def _trusted_agents() -> list[str]:
    return list(getattr(SETTINGS, "perunchat_trusted", []) or [])


def _handle_trust_revocations(removed: set[str]) -> None:
    """Re-sync shared-project chats when agents are removed from the trust list."""
    if not removed:
        return
    for project in registry.list_projects():
        cfg = shared_projects.load(project["path"])
        if not cfg.get("shared"):
            continue
        participants = {p["agent_id"].lower() for p in cfg.get("participants", [])}
        evicted = participants & removed
        if not evicted:
            continue
        updated, actually_removed = shared_projects.remove_participants(
            project["path"], evicted
        )
        if not actually_removed:
            continue
        # Refresh the registry snapshot before reconciling the gateway room so
        # the dashboard, bridge, and ACL all read the same participant list.
        try:
            projects.sync_manifest(project, sync_chat=False)
        except Exception:
            pass
        for agent_id in sorted(actually_removed):
            registry.log_activity(
                project["id"],
                "trust_revoked",
                f"Participant '{agent_id}' removed from PerunChat trust list and project manifest",
                {"agent_id": agent_id},
            )
        try:
            shared_project_sync.sync_project_chat(project, updated)
        except Exception:
            pass


def _save_trusted(agents: list[str]) -> list[str]:
    global SETTINGS
    old = {a.strip().lower() for a in getattr(SETTINGS, "perunchat_trusted", []) if str(a).strip()}
    # De-duplicate while preserving order, case-insensitively.
    seen: set[str] = set()
    clean: list[str] = []
    for raw in agents:
        name = str(raw).strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            clean.append(name)
    removed = old - {c.lower() for c in clean}
    SETTINGS.perunchat_trusted = clean
    SETTINGS.save()
    if removed:
        _handle_trust_revocations(removed)
        registry.log_activity(
            None,
            "trusted_list_changed",
            f"Removed from PerunChat trust list: {', '.join(sorted(removed))}",
            {"removed": sorted(removed)},
        )
    return clean


@app.get("/api/perunchat/trusted")
def api_perunchat_trusted_list() -> dict[str, Any]:
    return _ok(trusted=_trusted_agents())


@app.post("/api/perunchat/trusted")
def api_perunchat_trusted_add(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    agent_id = str(payload.get("agent_id") or payload.get("agent") or "").strip()
    if not agent_id:
        raise HTTPException(status_code=400, detail="agent_id is required")
    return _ok(trusted=_save_trusted(_trusted_agents() + [agent_id]))


@app.delete("/api/perunchat/trusted/{agent_id}")
def api_perunchat_trusted_remove(agent_id: str) -> dict[str, Any]:
    target = agent_id.strip().lower()
    remaining = [a for a in _trusted_agents() if a.lower() != target]
    return _ok(trusted=_save_trusted(remaining))


# --------------------------------------------------------------------------- #
# SSE plumbing
# --------------------------------------------------------------------------- #
def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, default=str)}\n\n"


def _max_activity_id() -> int:
    with db.db() as conn:
        row = db.one(conn, "SELECT MAX(id) m FROM activity")
        return int(row["m"] or 0) if row else 0


def _new_activity(after_id: int, limit: int = 50) -> list[dict[str, Any]]:
    with db.db() as conn:
        rows = db.rows(
            conn, "SELECT * FROM activity WHERE id>? ORDER BY id ASC LIMIT ?",
            (after_id, limit),
        )
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["meta"] = json.loads(d.get("meta") or "{}")
        except Exception:
            d["meta"] = {}
        out.append(d)
    return out


def request_shutdown() -> bool:
    """Ask uvicorn to exit gracefully by setting ``should_exit`` on the running
    ``Server`` instance(s). Returns ``True`` when at least one server was told to
    stop; ``False`` when no handle was found and the caller should fall back to
    sending a signal."""
    try:
        from uvicorn.server import Server

        stopped = False
        for server in list(getattr(Server, "servers", [])):
            try:
                server.should_exit = True
                stopped = True
            except Exception:
                continue
        return stopped
    except Exception:
        return False


@app.post("/api/shutdown")
def api_shutdown() -> dict[str, Any]:
    """Gracefully shut down the running Perun service from the dashboard.

    The endpoint requires the local API token (like other state-changing
    endpoints) and delegates to :func:`request_shutdown`, which signals uvicorn
    to exit. The dashboard can then be restarted with the usual shortcut.
    """
    stopped = request_shutdown()
    return _ok(stopped=stopped, detail="Perun is shutting down")


# --------------------------------------------------------------------------- #
# Static dashboard (mounted last so /api/* always wins)
# --------------------------------------------------------------------------- #
if config.WEB_DIR.is_dir():
    class _DashboardStaticFiles(StaticFiles):
        """Serve dashboard assets with revalidation.

        Without ``Cache-Control`` browsers apply heuristic freshness to
        ``perun.js`` and can keep an old build for days (the chat ordering fix
        shipped in 0.8.10 was invisible to clients still running a 0.7.x
        cached script).  ``no-cache`` still allows a 304 via ETag, so it costs
        one conditional request, not a re-download.
        """

        async def get_response(self, path: str, scope):  # type: ignore[override]
            response = await super().get_response(path, scope)
            suffix = path.rsplit(".", 1)[-1].lower() if "." in path else ""
            if response.status_code == 200 and suffix in {"js", "css", "html"}:
                response.headers["Cache-Control"] = "no-cache"
            return response

    @app.get("/", include_in_schema=False)
    def _dashboard_index() -> HTMLResponse:
        """Serve the SPA shell with the local API token injected.

        A state-changing API call needs ``X-Perun-Token`` (see the middleware);
        the dashboard is same-origin as the server, so handing it the token here
        is equivalent to Jupyter embedding its token in the page it serves.

        Asset query strings are rewritten to the running version so a release
        always invalidates the browser cache even though ``index.html`` itself
        is static on disk.
        """
        page = (config.WEB_DIR / "index.html").read_text(encoding="utf-8")
        page = re.sub(r'\?v=[^"\']+', f"?v={__version__}", page)
        snippet = (
            "<script>window.PERUN_TOKEN = "
            f"{json.dumps(config.api_token())};</script>"
        )
        if "</head>" in page:
            page = page.replace("</head>", f"    {snippet}\n</head>", 1)
        else:  # pragma: no cover - defensive
            page = snippet + page
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    app.mount("/", _DashboardStaticFiles(directory=str(config.WEB_DIR), html=True),
              name="web")
else:  # pragma: no cover
    @app.get("/")
    def _no_web() -> JSONResponse:
        return JSONResponse({"ok": True, "detail": "web/ dashboard not found",
                             "home": str(config.HOME)})


def serve(host: str | None = None, port: int | None = None, *,
          reload: bool = False) -> None:
    import uvicorn

    host = host or SETTINGS.host
    port = port or SETTINGS.port
    if _hostname(host) not in _LOOPBACK_NAMES:
        print(
            f"[perun] WARNING: binding to {host!r}. The dashboard has no "
            "authentication and can start agent runs — expose it only on a "
            "trusted network.",
            flush=True,
        )
    try:
        from uvicorn.server import Server

        original_run = Server.run

        def _patched_run(self):
            try:
                if not hasattr(Server, "servers"):
                    Server.servers = set()
                Server.servers.add(self)
                return original_run(self)
            finally:
                try:
                    Server.servers.discard(self)
                except Exception:
                    pass

        Server.run = _patched_run
    except Exception:
        pass
    uvicorn.run("perun.server:app", host=host, port=port, reload=reload,
                log_level="info")

