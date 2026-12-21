"""Runs the Node.js unit tests for the orchestrator chat, and guards its wiring.

The chat's decisions (what to render, what a status means, how a replayed
stream dedupes) live in `web/js/orchestrator_chat.js` so `node --test` can
cover them. `perun.js` only mounts it. These tests keep that boundary real: a
later refactor that moves the logic back into the 5,000-line SPA would pass a
manual click-through and silently lose its tests.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_DIR = REPO_ROOT / "web" / "js"


def test_orchestrator_chat_js():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    res = subprocess.run(
        [node, "--test", str(JS_DIR / "orchestrator_chat.test.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_dashboard_loads_the_chat_module_before_perun_js():
    page = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    srcs = re.findall(r'<script[^>]*src="([^"]+)"', page)
    names = [s.split("?", 1)[0] for s in srcs]
    assert "js/orchestrator_chat.js" in names, names
    assert names.index("js/orchestrator_chat.js") < names.index("js/perun.js"), names


def _orchestrator_view() -> str:
    """The `viewOrchestrator` body, so assertions cannot match other views."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    start = src.index("async function viewOrchestrator(")
    rest = src[start:]
    end = rest.find("\nasync function ", 10)
    return rest if end == -1 else rest[:end]


def test_the_orchestrator_view_mounts_the_module():
    view = _orchestrator_view()
    assert "PerunOrchestratorChat.mount(" in view
    assert "PerunOrchestratorChat.fromRuns(" in view
    assert "PerunOrchestratorChat.groupSessions(" in view


def test_the_duplicating_append_is_gone():
    """The old view concatenated deltas, so a replayed stream doubled the text."""
    view = _orchestrator_view()
    assert "acc += ev.text" not in view
    # The scroll-yank the operator complained about was in the same handler.
    assert "log.scrollTop = log.scrollHeight" not in view


def test_the_chat_can_be_stopped():
    """A run must be cancellable from the surface, not only from the TUI."""
    view = _orchestrator_view()
    assert "/api/runs/${uid}/cancel" in view
    assert "onStop" in view


def test_history_is_a_query_not_a_new_table():
    """v0 history reuses `/api/runs`; no thread table is introduced."""
    view = _orchestrator_view()
    assert "/api/runs?project=" in view
    # The picker is not the project's raw run log: filtering happens in the query so
    # `limit` counts conversations, not the room turns that outnumber them.
    assert "conversations=1" in view
    assert "groupSessions" in view


def test_a_cached_page_without_the_module_does_not_throw():
    """An old index.html plus a new perun.js must fail visibly, not blank out."""
    view = _orchestrator_view()
    assert "if (!window.PerunOrchestratorChat)" in view
    assert "Reload the page" in view


def test_a_reload_reattaches_to_a_run_that_is_still_live():
    """Reloading mid-run must not unlock the composer over a live turn."""
    view = _orchestrator_view()
    assert "resumeIfLive" in view
    assert "attachStream(live.run_uid)" in view
    assert "function attachStream(" in view


def test_a_lost_stream_is_reported_instead_of_leaving_the_composer_dead():
    view = _orchestrator_view()
    assert "streamLost" in view
    assert "onDrop" in (JS_DIR / "perun.js").read_text(encoding="utf-8")


def test_the_chat_keys_deltas_and_complete_parts_differently():
    """The session runner sends deltas; the CLI runner sends complete parts."""
    src = (JS_DIR / "orchestrator_chat.js").read_text(encoding="utf-8")
    assert "function streamKey(" in src
    assert "card.text = (card.text || '') + ev.text;" in src
    assert "ev.session_id || ev.session" in src
    # A reconnect replays the run; `open` marks it for the id-less deltas.
    assert "turn.replaySeen = {};" in src
    assert "case 'open':" in src


def test_switching_conversation_is_refused_while_a_turn_is_live():
    """The stream paints into whatever thread the controller holds."""
    view = _orchestrator_view()
    assert "busySwitching" in view
    assert view.count("if (busySwitching()) return;") == 2
    assert "historySelect.value = sessionKey;" in view


def test_finalizing_from_a_run_row_keeps_the_cancel_reason():
    """The `end` frame cannot arrive over a closed stream, so the row decides."""
    view = _orchestrator_view()
    assert "endFromRow(run)" in view
    src = (JS_DIR / "orchestrator_chat.js").read_text(encoding="utf-8")
    assert "function endFromRow(" in src
    assert "turn_stopped: note.turnStopped" in src


def test_the_module_exports_its_pure_surface():
    src = (JS_DIR / "orchestrator_chat.js").read_text(encoding="utf-8")
    for name in ("emptyThread", "applyEvent", "fromRuns", "groupSessions",
                 "historyLabel", "statusView", "retarget", "mount"):
        assert f"{name}: {name}" in src or f"{name}: function" in src, name


def test_the_history_field_is_wide_enough_to_read_a_session_name():
    """A native `<select>` clips its text, so the width has to come from the CSS.

    The tools row shares one line with the title block and used to shrink its own
    controls below their content, which is why the selected session name — and
    the model and agent values beside it — were cut inside their boxes with no
    ellipsis and no indication that anything was missing.
    """
    css = (REPO_ROOT / "web" / "css" / "perun.css").read_text(encoding="utf-8")
    rule = re.search(r"\.orch-history \{([^}]*)\}", css)
    assert rule, "the .orch-history rule is gone"
    body = rule.group(1)
    assert "flex: 0 0 auto" in body, body
    assert re.search(r"width: \d{3}px", body), body
    # The row has to wrap instead of squeezing its children.
    assert ".orch-head-tools > * { flex: 0 0 auto; }" in css
