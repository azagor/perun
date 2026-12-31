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
                 "historyLabel", "historyOptionText", "fitToWidth", "statusView",
                 "retarget", "dictationNote", "dictateLabel", "dictationNext",
                 "questionView", "mount"):
        assert f"{name}: {name}" in src or f"{name}: function" in src, name


def test_a_hidden_button_is_actually_hidden():
    """`.btn` sets `display`, which beats the UA rule for the `hidden` attribute.

    So `stop.hidden = !running` painted a Stop button beside Send on an idle
    composer, and the Dictate button had to share that row. The override has to
    come after the rule that causes it.
    """
    css = (REPO_ROOT / "web" / "css" / "perun.css").read_text(encoding="utf-8")
    assert ".btn[hidden] { display: none; }" in css
    assert css.index(".btn[hidden]") > css.index(".btn {")


def test_the_composer_keeps_a_usable_input_on_a_narrow_window():
    """The third control (Dictate) leaves the textarea 34px at 340px wide.

    `body` hides the overflow, so the box is not even scrollable: the input has to
    take its own line and the buttons stay together on the next one.
    """
    css = (REPO_ROOT / "web" / "css" / "perun.css").read_text(encoding="utf-8")
    blocks = re.findall(r"@media \(max-width: 640px\) \{(.*?)\n\}", css, re.S)
    body = next((b for b in blocks if ".chat-composer" in b), None)
    assert body, "no narrow-window rule for the composer"
    assert "flex-wrap: wrap" in body, body
    assert ".chat-composer textarea" in body, body
    assert "flex: 1 1 100%" in body, body
    # ... and it has to be after the base rule it overrides.
    assert css.index(".chat-composer textarea { flex: 1 1 100%") > css.index(".chat-composer textarea { flex: 1;")


def test_the_history_field_is_wide_enough_to_read_a_session_name():
    """A native `<select>` clips its text, so the width has to come from the CSS.

    The tools row shares one line with the title block and used to shrink its own
    controls below their content, which is why the selected session name — and
    the model and agent values beside it — were cut inside their boxes with no
    ellipsis and no indication that anything was missing. The row also has to be
    able to wrap: sizing it to max-content pushed "New session" off the right edge
    instead, and a label has to travel with its control rather than end a line
    alone.
    """
    css = (REPO_ROOT / "web" / "css" / "perun.css").read_text(encoding="utf-8")
    rule = re.search(r"^\.orch-history \{([^}]*)\}", css, re.M)
    assert rule, "the .orch-history rule is gone"
    body = rule.group(1)
    assert "flex: 0 0 auto" in body, body
    assert re.search(r"width: \d{3}px", body), body
    # The row has to wrap instead of squeezing its children.
    assert ".orch-head-tools > * { flex: 0 0 auto; }" in css
    # ... and each label has to stay on its control's line.
    assert re.search(r"\.orch-field \{[^}]*display: inline-flex", css), css[-2000:]


def test_the_header_wrappers_do_not_reuse_a_card_class():
    """`orch-tool` is the chat's tool-call card, and its rule hides overflow.

    The header grouped each label with its picker, and naming that wrapper
    `orch-tool` gave it the card's `overflow: hidden` as well: the model and agent
    drop-downs are absolutely positioned children, so they opened *inside* a
    one-line box and were clipped away — both pickers looked unresponsive while the
    native History `<select>` beside them kept working. Assert the two never share a
    selector again, and that the card rule stays the one that clips.
    """
    css = (REPO_ROOT / "web" / "css" / "perun.css").read_text(encoding="utf-8")
    js = (REPO_ROOT / "web" / "js" / "perun.js").read_text(encoding="utf-8")
    card = re.search(r"\.orch-tool \{([^}]*)\}", css)
    assert card, "the .orch-tool card rule is gone"
    assert "overflow: hidden" in card.group(1), card.group(1)
    # The header markup must not use that class.
    head = js[js.index("orch-head-tools"):]
    head = head[:head.index("const msModel")]
    assert "orch-tool" not in head, head
    assert head.count('class="orch-field"') == 3, head


def test_the_history_label_is_refitted_once_the_control_is_laid_out():
    """The first paint has no width to measure, so the rows are fitted twice.

    When `loadHistory` fills the picker the view is still detached: `clientWidth` is 0
    and the label falls back to the character cap. The re-fit after the view is in the
    document is what makes it a measured fit. Without a test, deleting that second call
    leaves every other assertion green while the picker silently goes back to guessing.
    """
    view = _orchestrator_view()
    assert view.count("renderHistoryOptions();") >= 2, view
    assert view.rindex("renderHistoryOptions();") > view.rindex("await loadHistory(")


def test_the_header_stacks_its_fields_on_a_narrow_window():
    """`body` hides overflow, so a control wider than the window is not scrollable.

    At 380 px the three natural widths (270 + 250 + 400) plus labels cannot fit one
    line; without a narrow-window rule the History picker and "New session" were
    clipped away with no way to reach them. One field per line, the control capped at
    its desktop width (measured: rightmost edge inside the viewport at 380, 480, 620,
    760 and 1000 px).
    """
    css = (REPO_ROOT / "web" / "css" / "perun.css").read_text(encoding="utf-8")
    block = re.search(r"@media \(max-width: 640px\) \{(.*?)\n\}", css, re.S)
    assert block, "the narrow-window header rule is gone"
    body = block.group(1)
    assert ".orch-head-tools > .orch-field" in body, body
    assert "max-width: 270px" in body, body
    assert "max-width: 250px" in body, body
    # The select is a grandchild, so its rule needs the id-free but longer selector.
    assert ".orch-history" in body and "max-width: 400px" in body, body


def test_the_history_field_is_tall_enough_for_its_own_text():
    """A fixed height fought the shared select padding and clipped the glyphs.

    `select` pads 9px top and bottom inside `box-sizing: border-box`, so the old
    `height: 34px` left a 14px content box for a ~20px line: the browser cut the
    bottom off the selected name — the text sat low with its descenders missing.
    Height has to come from the padding and line box, not from a number that
    happens to look right for `.82rem`.
    """
    css = (REPO_ROOT / "web" / "css" / "perun.css").read_text(encoding="utf-8")
    rule = re.search(r"^\.orch-history \{([^}]*)\}", css, re.M)
    assert rule, "the .orch-history rule is gone"
    body = rule.group(1)
    assert "height:" not in body, body
    # Nor may it shrink the type to make a stale width fit.
    assert "font-size:" not in body, body


def test_the_history_label_is_fitted_to_a_measured_width():
    """The picker measures the string; a character count is only the fallback.

    A native control cannot ellipsize, so the label has to be cut to what actually
    fits — 44 capital W's are not 44 i's. The view hands the module the control's own
    font through a canvas and the option text is built from the measured budget,
    including the " · N" suffix the browser paints with it.
    """
    view = _orchestrator_view()
    assert "historyFitOptions(historySelect)" in view
    assert "PerunOrchestratorChat.historyOptionText(" in view
    src = (JS_DIR / "orchestrator_chat.js").read_text(encoding="utf-8")
    assert "function historyOptionText(" in src
    assert "function fitToWidth(" in src
