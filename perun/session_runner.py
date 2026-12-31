"""Run one agent turn as an idempotent prompt in a durable OpenCode session.

The legacy runner spawned ``opencode run`` and watched the child process. That
made "a run" equal to "a process": if Perun died, the run died with it. OpenCode
v2 owns the turn in its background service, so the durable unit is the
*session* — Perun only admits the prompt, observes it, and records the result.

Admission is idempotent: the message id is ``msg_<run_uid>`` (the API requires
``msg_``), so a crash between "record" and "admit" re-admits the same turn
exactly once. Observation uses the service's event stream, demultiplexed by
session id through :class:`perun.opencode_api.EventHub`.

Ownership is a lease (``run_leases``) rather than a pid: a crash leaves a stale
lease that the reconciler takes over, and the previous owner stops writing as
soon as ``run_lease_owned()`` says the epoch moved.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import socket
import time
from typing import Any, Callable, Dict, List, Optional

from . import opencode_api, registry
from .orchestrator import (
    QUESTION_INPUT_LIMIT,
    QUESTION_TOOLS,
    TOOL_INPUT_STREAM_LIMIT,
    TOOL_OUTPUT_STREAM_LIMIT,
    compose_prompt,
)

LOG = logging.getLogger("perun.session_runner")

#: Event types this observer understands. The hub subscribes to the whole
#: service stream (it is already demultiplexed by session id), so this is a
#: reference list, not a filter.
#: ``session.tool.input.started`` is here for the tool *name*: ``tool.called``
#: and ``tool.success`` carry the call id and payload but no name at all.
EVENT_TYPES = [
    "session.execution.started",
    "session.execution.succeeded",
    "session.execution.failed",
    "session.execution.interrupted",
    "session.text.delta",
    "session.text.ended",
    "session.tool.input.started",
    "session.tool.called",
    "session.tool.success",
    "session.tool.failed",
    "session.idle",
]

MAX_TEXT_PARTS = 4000

#: How much of a tool's arguments the *stream* carries; the run log keeps the
#: full text. Same bound as the CLI parser (``orchestrator.parse_event``), which
#: owns the constant so the two producers cannot drift apart.


def tool_input_text(data: Dict[str, Any], tool: str = "") -> str:
    """A tool call's arguments as one line, from whichever event carried them.

    ``session.tool.called`` carries the parsed object; a raw JSON string is
    accepted too, so subscribing to ``tool.input.ended`` later needs no change
    here.

    A question is the exception to the stream bound: its arguments are the text the
    operator has to read - the header, the question and every option with the
    sentence that explains it - and 400 characters cut one mid-word, so it keeps
    ``QUESTION_INPUT_LIMIT`` instead.
    """
    limit = QUESTION_INPUT_LIMIT if tool in QUESTION_TOOLS else TOOL_INPUT_STREAM_LIMIT
    parsed = data.get("input")
    if isinstance(parsed, dict) and parsed:
        try:
            return json.dumps(parsed)[:limit]
        except (TypeError, ValueError):
            return ""
    raw = data.get("text")
    return str(raw)[:limit] if isinstance(raw, str) else ""


def tool_result_text(data: Dict[str, Any]) -> str:
    """A tool's result, rendered from the service's ``content[]`` array.

    The service has no ``output`` string: a result is a list of text or file
    parts (``Tool.Content``). The CLI runner's normalized ``state.output`` does
    not exist here, so reading it would leave every card empty.
    """
    out: List[str] = []
    for item in data.get("content") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text":
            out.append(str(item.get("text") or ""))
        elif item.get("type") == "file":
            out.append(f"[file] {item.get('name') or item.get('uri') or ''}")
    if not out:
        err = data.get("error")
        if isinstance(err, dict):
            out.append(str(err.get("message") or err.get("name") or ""))
        elif err:
            out.append(str(err))
    return "\n".join(out).strip()[:TOOL_OUTPUT_STREAM_LIMIT]


class SessionRunner:
    """Adapter between the orchestrator and the OpenCode session API."""

    def __init__(self, orch: Any, *, api: Optional["opencode_api.OpenCodeAPI"] = None,
                 hub: Optional["opencode_api.EventHub"] = None,
                 owner: str = ""):
        self.orch = orch
        self._api = api
        self._hub = hub
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}"

    # ---- ports ------------------------------------------------------- #
    def _client(self) -> "opencode_api.OpenCodeAPI":
        return self._api or opencode_api.default_api()

    def _events(self) -> "opencode_api.EventHub":
        hub = self._hub or opencode_api.default_hub()
        hub.start()
        return hub

    # ---- admission --------------------------------------------------- #
    def _session_id(self, api: "opencode_api.OpenCodeAPI", project: Dict[str, Any],
                    prompt: str, run: Dict[str, Any]) -> str:
        sid = str(run.get("opencode_session_id") or "").strip()
        if sid:
            return sid
        try:
            info = api.create_session(
                project["path"],
                model=str(run.get("model") or ""),
                agent=str(run.get("agent") or ""),
                title=prompt[:80],
            )
        except opencode_api.OpenCodeHTTPError as exc:
            if exc.status in (404, 405):
                # A service without the session routes (older OpenCode): degrade
                # to the legacy CLI runner instead of failing every run.
                raise opencode_api.OpenCodeUnavailable(
                    "the OpenCode session API is not available") from exc
            raise
        sid = str(info.get("id") or "")
        if sid:
            registry.update_run(run["run_uid"], opencode_session_id=sid)
        return sid

    def execute(self, run_uid: str, project: Dict[str, Any], prompt: str,
                run: Dict[str, Any]) -> None:
        """Admit the prompt and observe the turn until it finishes."""
        api = self._client()
        lease = registry.claim_run_lease(run_uid, self.owner)
        if lease is None:
            # Another live process owns this run; it will finalize it.
            LOG.warning("run %s is owned by another observer; skipping", run_uid)
            return

        sid = ""
        reply = ""
        admitted = False
        status, error = "failed", "run did not start"
        try:
            sid = self._session_id(api, project, prompt, run)
            if not sid:
                self._finish(run_uid, "failed",
                             "could not create an OpenCode session", "", lease, sid)
                return

            composed = compose_prompt(
                project, prompt,
                new_session=not str(run.get("opencode_session_id") or ""),
                settings=self.orch.settings,
            )

            inbox: "queue.Queue[Dict[str, Any]]" = queue.Queue()
            hub = self._events()
            token = hub.subscribe(sid, inbox.put)
            try:
                # Record the admission *before* submitting: a crash in between
                # re-admits the same msg_<uid> (a no-op for the service).
                registry.update_run(run_uid, status="running",
                                    started_at=registry.now_iso(),
                                    admitted_at=registry.now_iso())
                self.orch.bus.publish(run_uid, {
                    "type": "start", "run": run_uid,
                    "project": project["slug"], "cwd": project["path"],
                })
                self.orch.bus.publish(run_uid, {
                    "type": "session", "run": run_uid, "session": sid,
                })
                message_id = f"msg_{run_uid}"
                try:
                    api.prompt(
                        sid, composed, delivery="queue",
                        message_id=message_id, resume=True,
                    )
                    admitted = True
                except opencode_api.OpenCodeUnavailable:
                    # The POST may have landed even though its response did not.
                    # Never fall back to the CLI runner once a session exists: that
                    # would run the same turn twice in the same session. Ask the
                    # session whether our admission message is there instead.
                    if not self._admission_landed(
                            api, sid, message_id,
                            beat=lambda: registry.touch_run_lease(
                                run_uid, self.owner, lease)):
                        self._finish(
                            run_uid, "failed",
                            "the prompt could not be confirmed; it may have been "
                            "admitted — check the session before retrying",
                            "", lease, sid,
                        )
                        return
                    admitted = True
                # No transcript seed: the seed concatenated every earlier turn
                # into this run's answer, and slicing it by position assumes the
                # service returns messages oldest-first. A reattached run starts
                # from the events it sees; the terminal fallback below still
                # recovers the final message.
                status, error, reply = self._observe(
                    run_uid, project, sid, inbox, lease,
                )
            finally:
                hub.unsubscribe(token)
        except opencode_api.OpenCodeUnavailable as exc:
            if not admitted:
                # Nothing reached the session: let the caller fall back to the
                # CLI runner (no side effects to duplicate).
                registry.release_run_lease(run_uid, self.owner)
                raise
            status, error = "interrupted", f"lost the opencode service: {exc}"
        except opencode_api.OpenCodeError as exc:
            status, error = "failed", f"opencode: {exc}"
        except Exception as exc:  # pragma: no cover - defensive
            LOG.exception("session runner failed for %s", run_uid)
            status, error = "failed", f"internal error: {exc}"

        self._finish(run_uid, status, error, reply, lease, sid)

    def attach(self, run_uid: str, project: Dict[str, Any],
               run: Dict[str, Any]) -> None:
        """Observe a turn that is already running (after a restart)."""
        api = self._client()
        sid = str(run.get("opencode_session_id") or "")
        if not sid:
            self.orch._mark_interrupted(run_uid, "admitted run has no session id")
            return
        lease = registry.claim_run_lease(run_uid, self.owner)
        if lease is None:
            LOG.info("run %s is already observed by another process", run_uid)
            return
        inbox: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        hub = self._events()
        token = hub.subscribe(sid, inbox.put)
        status, error, reply = "interrupted", "could not observe the session", ""
        try:
            self.orch.bus.publish(run_uid, {
                "type": "start", "run": run_uid,
                "project": project["slug"], "cwd": project["path"],
            })
            self.orch.bus.publish(run_uid, {
                "type": "session", "run": run_uid, "session": sid,
            })
            seed = self._existing_reply(api, sid)
            status, error, reply = self._observe(
                run_uid, project, sid, inbox, lease, seed=seed)
        except opencode_api.OpenCodeError as exc:
            status, error = "interrupted", f"could not observe the session: {exc}"
        finally:
            hub.unsubscribe(token)
        self._finish(run_uid, status, error, reply, lease, sid)

    # ---- observation ------------------------------------------------- #
    def _observe(self, run_uid: str, project: Dict[str, Any], sid: str,
                 inbox: "queue.Queue[Dict[str, Any]]", lease: int,
                 *, seed: str = "") -> tuple[str, str, str]:
        api = self._client()
        parts: Dict[str, List[str]] = {}
        order: List[str] = []
        # Deltas seen so far per message. Published as `n` so a reconnecting
        # dashboard can drop what it already applied (the bus replays a run's
        # history, and deltas carry no part id to dedupe them by).
        delta_seq: Dict[str, int] = {}
        # Call id -> tool name. Only `tool.input.started` carries the name, so
        # it is remembered here and reused for the later phases of that call.
        tool_names: Dict[str, str] = {}
        # A call the service did not give an id for: the phases must still land
        # on one card instead of one card per phase.
        anon_call = ""
        if seed:
            parts["seed"] = [seed]
            order.append("seed")
        last_beat = 0.0
        probe_failures = 0
        deadline = time.time() + max(1, int(self.orch.settings.run_timeout))
        status, error = "failed", "run ended without a result"

        while True:
            if not registry.run_lease_owned(run_uid, self.owner, lease):
                LOG.warning("run %s: lease lost, stopping observer", run_uid)
                return "interrupted", "observation handed to another process", ""
            if self.orch.is_cancelled(run_uid):
                self._interrupt(api, sid)
                # Keep the reason `cancel()` recorded: it knows whether the
                # service accepted the interrupt, and this observer does not.
                # Returning "" would let `_finalize` erase it, so a reload
                # reported a clean "stopped by you" for a turn that may still be
                # running.
                return "cancelled", self._cancel_reason(run_uid), self._reply_from(parts, order)
            now = time.time()
            if now >= deadline:
                self._interrupt(api, sid)
                return ("timeout", f"run exceeded {self.orch.settings.run_timeout}s",
                        self._reply_from(parts, order))
            if now - last_beat > 5.0:
                registry.touch_run_lease(run_uid, self.owner, lease)
                last_beat = now
            try:
                event = inbox.get(timeout=1.0)
            except queue.Empty:
                # The service may have finished while we were not subscribed (or
                # dropped the event): a non-active session with text is done.
                try:
                    active = api.session_active(sid)
                except opencode_api.OpenCodeUnavailable:
                    # Cannot tell is not "finished": a transient 2 s timeout during
                    # an OpenCode restart used to finalize a live run as
                    # interrupted. Give it a short grace window instead.
                    probe_failures += 1
                    if probe_failures < 30:
                        continue
                    return ("interrupted",
                            "lost the opencode service while observing", "")
                probe_failures = 0
                if not active:
                    reply = (self._reply_from(parts, order)
                             or self._existing_reply(api, sid))
                    if reply:
                        return "done", "", reply
                    return "failed", "session ended with no output", ""
                continue

            etype = str(event.get("type") or "")
            data = event.get("data") or {}
            if etype == "session.text.delta":
                mid = str(data.get("assistantMessageID") or "m")
                delta = str(data.get("delta") or "")
                if mid not in parts:
                    parts[mid] = []
                    order.append(mid)
                parts[mid].append(delta)
                if delta:
                    n = delta_seq.get(mid, 0) + 1
                    delta_seq[mid] = n
                    # A delta carries its message id and no part id, so `n` is
                    # what makes a replayed stream idempotent: the dashboard
                    # ignores a delta it already applied instead of appending it
                    # a second time. `text.ended` then replaces the card with the
                    # whole text, repairing a delta lost to a socket blip.
                    self.orch.bus.publish(run_uid, {
                        "type": "text", "run": run_uid, "text": delta,
                        "message": mid, "n": n,
                    })
            elif etype == "session.text.ended":
                mid = str(data.get("assistantMessageID") or "m")
                text = str(data.get("text") or "")
                if mid not in parts:
                    order.append(mid)
                if text:
                    # Only replace the accumulated deltas with real text: an
                    # empty `ended` must not wipe the reply the deltas built.
                    parts[mid] = [text]
                    self.orch.bus.publish(run_uid, {
                        "type": "text", "run": run_uid, "text": text,
                        "message": mid, "id": f"msg:{mid}",
                        "n": delta_seq.get(mid, 0),
                    })
            elif etype == "session.tool.input.started":
                call_id = str(data.get("id") or "")
                name = str(data.get("name") or "tool")
                if not call_id:
                    anon_call = f"anon:{len(tool_names) + 1}"
                    call_id = anon_call
                tool_names[call_id] = name
                self._publish_tool(run_uid, call_id, name, "streaming")
            elif etype in ("session.tool.called", "session.tool.success",
                           "session.tool.failed"):
                call_id = str(data.get("id") or "") or anon_call
                status = {
                    "session.tool.called": "running",
                    "session.tool.success": "completed",
                    "session.tool.failed": "error",
                }[etype]
                self._publish_tool(
                    run_uid, call_id, tool_names.get(call_id, "tool"), status,
                    input_text=tool_input_text(data, tool_names.get(call_id, "tool")),
                    output_text=tool_result_text(data),
                )
            elif etype == "session.execution.succeeded":
                status, error = "done", ""
                break
            elif etype == "session.execution.failed":
                status = "failed"
                error = str(data.get("error") or data.get("message") or "turn failed")
                break
            elif etype == "session.execution.interrupted":
                status, error = "cancelled", ""
                break
            elif etype == "session.idle":
                # Fallback: some paths end the turn without an execution event.
                # Idle can also fire between steps while the turn continues, so
                # only trust it when the session is no longer running.
                if api.session_active(sid):
                    continue
                reply = self._reply_from(parts, order)
                if reply:
                    status, error = "done", ""
                else:
                    status, error = "failed", "session went idle with no output"
                break

        return status, error, self._reply_from(parts, order)

    def _publish_tool(self, run_uid: str, call_id: str, tool: str, status: str,
                      *, input_text: str = "", output_text: str = "") -> None:
        """Publish one tool-card update, keyed by the service's call id.

        The id is stable across the call's phases (``streaming`` -> ``running``
        -> ``completed``), which is what lets the dashboard update one card
        instead of stacking a new one per event.
        """
        event: Dict[str, Any] = {"type": "tool", "run": run_uid, "tool": tool,
                                 "status": status}
        if call_id:
            event["id"] = call_id
        if input_text:
            event["input"] = input_text
        if output_text:
            event["output"] = output_text
        self.orch.bus.publish(run_uid, event)

    @staticmethod
    def _cancel_reason(run_uid: str) -> str:
        """The cancel reason already recorded on the run row, or ``""``.

        ``Orchestrator.cancel()`` is the only writer that knows whether the
        service accepted the interrupt; when it did not, it records that the
        turn may still be running. ``_finalize`` writes whatever this observer
        returns, so returning ``""`` here overwrote that record with nothing —
        the live dashboard was honest, and the durable row was not.
        """
        row = registry.get_run(run_uid) or {}
        err = str(row.get("error") or "")
        return err if err.startswith("cancelled by user (") else ""

    @staticmethod
    def _interrupt(api: "opencode_api.OpenCodeAPI", sid: str) -> None:
        """Ask the service to stop the turn; never let that mask the result."""
        try:
            api.interrupt(sid)
        except opencode_api.OpenCodeError:
            LOG.debug("could not interrupt session %s", sid, exc_info=True)

    @staticmethod
    def _reply_from(parts: Dict[str, List[str]], order: List[str]) -> str:
        return "\n\n".join(
            "".join(parts[mid]).strip() for mid in order if parts.get(mid)
        ).strip()

    def _admission_landed(self, api: "opencode_api.OpenCodeAPI", sid: str,
                          message_id: str, *, attempts: int = 10,
                          beat: Optional[Callable[[], None]] = None) -> bool:
        """Whether ``message_id`` exists in the session (admission confirmed).

        A prompt POST that times out is ambiguous; re-reading the session is the
        only way to tell "never sent" from "sent, answer lost". Conservative on
        purpose: if the service stays unreachable we report ``False`` and the run
        ends as failed rather than risking a second turn.

        ``beat`` keeps the run lease fresh: a slow service can make this loop run
        longer than the 30 s lease TTL.
        """
        for attempt in range(max(1, attempts)):
            if beat is not None:
                try:
                    beat()
                except Exception:  # pragma: no cover - the lease is best effort
                    pass
            try:
                for message in api.messages(sid, limit=50):
                    if str(message.get("id") or "") == message_id:
                        return True
                return False
            except opencode_api.OpenCodeUnavailable:
                if attempt == attempts - 1:
                    return False
                time.sleep(1.0)
            except opencode_api.OpenCodeError:
                return False
        return False

    def _existing_reply(self, api: "opencode_api.OpenCodeAPI", sid: str,
                        *, after_id: str = "") -> str:
        """Assistant text already in the session (used when reattaching).

        With *after_id*, only messages at or after that admission marker count: a
        reattached run used to send the whole transcript (every previous turn) to
        the chat as if it were this turn's answer.
        """
        try:
            messages = api.messages(sid, limit=100)
        except opencode_api.OpenCodeError:
            return ""
        if not after_id:
            # Only the final assistant message: the whole transcript used to be
            # concatenated, so a reattached run replayed every earlier turn.
            messages = [m for m in messages
                        if str(m.get("type") or "") in ("assistant", "message")][-1:]
        elif after_id:
            index = next(
                (i for i, m in enumerate(messages) if str(m.get("id") or "") == after_id),
                None,
            )
            if index is not None:
                messages = messages[index:]
            else:
                # Marker not visible (old session): keep only the final turn.
                messages = [m for m in messages
                            if str(m.get("type") or "") in ("assistant", "message")][-1:]
        chunks: List[str] = []
        for message in messages:
            if str(message.get("type") or "") not in ("assistant", "message"):
                continue
            for part in message.get("parts") or message.get("content") or []:
                if isinstance(part, dict) and part.get("type") in (None, "text"):
                    text = part.get("text")
                    if text:
                        chunks.append(str(text))
        return "\n\n".join(chunks).strip()

    # ---- finishing --------------------------------------------------- #
    def _finish(self, run_uid: str, status: str, error: str, reply: str,
                lease: int, sid: str) -> None:
        # Fencing: a zombie observer whose lease was taken over must not write,
        # or it would mark a live run "interrupted" under the new owner.
        if not registry.run_lease_owned(run_uid, self.owner, lease):
            LOG.warning("run %s: lease no longer ours; not finalizing", run_uid)
            return
        try:
            registry.release_run_lease(run_uid, self.owner)
        except Exception:  # pragma: no cover - defensive
            LOG.debug("could not release lease for %s", run_uid, exc_info=True)
        self.orch._finalize(
            run_uid, status, None, error,
            cancelled=(status == "cancelled"),
            reply=reply or "",
            opencode_session_id=sid,
        )
