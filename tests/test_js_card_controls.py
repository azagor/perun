"""Runs the Node.js unit tests for the dashboard's project-card decisions."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_DIR = REPO_ROOT / "web" / "js"


def test_card_controls_js():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    res = subprocess.run(
        [node, "--test", str(JS_DIR / "card_controls.test.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_dashboard_loads_card_controls_before_perun_js():
    """The pure card rule must be a script tag, and above perun.js."""
    page = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    srcs = re.findall(r'<script[^>]*src="([^"]+)"', page)
    names = [s.split("?", 1)[0] for s in srcs]
    assert "js/card_controls.js" in names, names
    assert names.index("js/card_controls.js") < names.index("js/perun.js"), names


def test_perun_js_renders_the_run_control_from_the_module():
    """The Run/Stop decision lives in card_controls.js, not in perun.js."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "CardControls.runControlSpec(" in src
    # The bug: a hardcoded Run button next to an always-rendered run action.
    assert "data-tui title=\"Run OpenCode" not in src


def test_perun_js_offers_the_focus_control_from_the_module():
    """The Focus button is gated in card_controls.js (standalone + pid)."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "CardControls.focusControlSpec(" in src
    assert "data-focus" in src
    # A stale cached module must not crash the card renderer.
    assert "focusControlSpec: () => null" in src


def test_stopping_an_app_run_says_what_stop_actually_did():
    """An app run has no process of ours; Stop interrupts its turn.

    The card used to answer every Stop with "Stop requested", including on a chat
    that was merely idle and had nothing to interrupt - which reads as a Stop that
    did not work. The decision lives in card_controls.js and is unit-tested there;
    this pins the wording the operator actually sees.
    """
    src = (JS_DIR / "card_controls.js").read_text(encoding="utf-8")
    assert "body.via !== 'app'" in src
    assert "Stopped the app session" in src
    assert "That app chat was idle - Perun stopped tracking it" in src
    # A refused interrupt is a failure, not a tidy stop.
    assert "could not interrupt the session" in src
    # perun.js asks the module instead of inventing its own answer.
    page = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "CardControls.stopOutcome(res)" in page
    assert "res.via === 'app'" in page


def test_perun_js_filters_presence_to_listed_projects():
    """Hidden projects must not light a card or appear in "Working now"."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "CardControls.visibleRuns(" in src
    # A stale cached module must not crash the presence renderer.
    assert "visibleRuns: (runs, projects) =>" in src

def test_the_card_run_is_resume_latest_with_a_new_or_choose_menu():
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "CardControls.runMenuSpec(" in src
    assert "resumeLatestProjectTui(p)" in src
    assert "data-tui-menu" in src
    assert "Resume latest" in src
    assert "Choose an existing session" in src
    # A stale cached card_controls.js must not crash the card renderer.
    assert "runMenuSpec: (run) =>" in src
    # The run record and `opencode --session` both receive the chosen id.
    assert "opencode_session_id: sessionId" in src
    assert "session_pk: sessionPk" in src


def test_the_console_defaults_its_session_picker_to_the_latest():
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "const latest = [...sel.options].find" in src
    assert "if (latest) sel.value = latest.value;" in src


def test_the_card_run_button_is_disabled_while_the_session_lookup_runs():
    """A double click must not launch two terminals."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "if (btn.disabled) return;" in src
    assert "if (btn.isConnected) btn.disabled = false;" in src


def test_the_console_skips_sessions_without_an_opencode_id():
    """A session with no OpenCode id cannot be resumed."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "if (!String(s.opencode_session_id || '').trim()) continue;" in src


def test_terminal_launches_are_single_flight_and_finalized_on_failure():
    """A re-render or a second click must not open a second terminal, and a
    failed launch must not leave a phantom running card."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "const tuiLaunchInFlight = new Set();" in src
    assert "if (tuiLaunchInFlight.has(p.slug)) return;" in src
    assert "tuiLaunchInFlight.delete(p.slug);" in src
    assert "if (!opened)" in src
    assert "await api(`/api/runs/${runUid}/finish`" in src


def test_the_resume_path_skips_headless_sessions():
    """A machine-created session must not be auto-resumed as a chat."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "SessionPick.latestResumeCandidate" in src
    assert "SessionPick.originLabel" in src
    assert "o.dataset.tui !== 'false'" in src
    # A stale cached session_pick.js must not crash the resume path.
    assert "latestResumeCandidate: (sessions) =>" in src


def test_shared_projects_expose_a_work_pause_control():
    """The operator can stop autonomous room work; the card shows the state."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "api/projects/${p.slug}/work" in src
    assert 'id="sp-work-toggle"' in src
    assert "sp-paused-note" in src
    assert "work_paused" in src
    assert 'badge amber">paused' in src
    # The header separates the room binding from the work state.
    assert "Chat active" in src
    assert "Work paused" in src
    assert "Work running" in src


def test_the_project_grid_shares_a_partial_last_row():
    """Every card keeps the same width; the short last row starts at column one."""
    css = (REPO_ROOT / "web" / "css" / "perun.css").read_text(encoding="utf-8")
    js = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert ".proj-grid { display: flex; flex-wrap: wrap; }" in css
    assert "flex: 0 1 var(--proj-card-w, 310px)" in css
    assert "overflow-wrap: anywhere" in css
    assert "layoutProjectGrid" in js
    assert "--proj-card-w" in js
    assert "requestAnimationFrame(() => layoutProjectGrid(grid))" in js
    # The pure planner is unit-tested in card_controls.test.js.
    assert "CardControls.gridPlan(" in js
    assert "typeof CardControls.gridPlan === 'function'" in js
    assert "document.fonts.ready" in js
    # Every card is the same height, with actions pinned to the bottom.
    assert "--proj-card-h" in css and "--proj-card-h" in js
    assert "margin-top: auto" in css
    assert "getBoundingClientRect().height" in js


def test_an_uncertain_terminal_launch_is_not_finalized():
    """Only a definitive server failure may finish/untrack the run."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "definitive: !!(e && e.status)" in src
    assert "if (!opened || !opened.ok)" in src
    assert "if (opened && opened.definitive)" in src
    assert "terminal launch outcome unknown" in src
    # The project-card badge is refreshed after a pause toggle.
    assert "await loadProjects();" in src
