"""Runs the Node.js unit tests for the Agents page helpers, and pins the wiring.

The roster used to be a scroll box inside Settings: no search, a 260 px window and
a division filter. The rules that decide what the list shows now live in a pure
module so `node --test` can cover them, the way `skills_view.js` is covered.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JS_DIR = REPO_ROOT / "web" / "js"


def _script_names() -> list[str]:
    page = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    srcs = re.findall(r'<script[^>]*src="([^"]+)"', page)
    return [s.split("?", 1)[0] for s in srcs]


def test_agents_view_js():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    res = subprocess.run(
        [node, "--test", str(JS_DIR / "agents_view.test.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_dashboard_loads_agents_view_before_perun_js():
    names = _script_names()
    assert "js/agents_view.js" in names, names
    assert names.index("js/agents_view.js") < names.index("js/perun.js"), names


def test_the_page_searches_through_the_pure_rules():
    """A search box wired inline would drift from what the tests cover."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "AgentsView.filterRoster(" in src
    assert "AgentsView.groupRoster(" in src
    assert "AgentsView.emptyText(" in src
    assert "AgentsView.stateBadge(" in src
    assert "AgentsView.assignmentText(" in src
    assert "AgentsView.isPrimary(" in src
    assert "AgentsView.isEdited(" in src
    assert "AgentsView.divisionLabel(" in src


def test_every_registered_badge_goes_through_the_pure_rule():
    """Three hand-rolled copies of one rule is how an unmeasured zero shipped twice."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    # The Agents page, the Settings pointer and the project Config panel, plus the
    # guarded accessor that defines them.
    assert src.count("agentSlotsBadge(") == 4
    # Exactly one call into the node-tested rule, behind the module guard.
    assert src.count("view.slotsBadge(") == 1
    # `Number(null)` is 0: an unmeasured runtime must never be coerced to a count.
    assert "Number(slots.registered)" not in src


def test_perun_guard_js():
    """The accessor in `perun.js` degrades instead of blanking the panel."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    res = subprocess.run(
        [node, "--test", str(JS_DIR / "perun_guard.test.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_the_count_line_counts_the_rows_it_is_showing():
    """A filtered list must not quote a machine-wide total beside a filtered count."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    start = src.index("const renderList = () => {")
    end = src.index("listHost.innerHTML = '';", start)
    body = src[start:end]
    assert "AgentsView.filterRoster(" in body
    assert "AgentsView.assignmentText(row) === 'unassigned'" in body
    assert "AgentsView.isEdited(row)" in body
    # `installed.unassigned` is the machine-wide list: the bulk bar's business,
    # never the count line's.
    assert "installed.unassigned" not in body


def test_typing_only_rebuilds_the_list_so_the_caret_stays():
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    # The input handler must not re-render the toolbar it was typed into.
    assert "query = search.value; renderList();" in src
    assert "listHost.innerHTML = '';" in src


def test_the_search_is_in_the_card_not_a_browser_find():
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "id: 'roster-search'" in src
    assert "placeholder: 'Search id, division, mode or assignment'" in src
    assert "'aria-label': 'Search the installed agents'" in src


def test_the_roster_has_one_home():
    """Two surfaces that can disagree about what is installed are the bug."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "async function viewAgents(" in src
    assert "function agentRosterSettingsCard" not in src
    assert src.count("Install selected") == 2  # the button label and its reset
    assert src.count("api('/api/agent-catalog/installed')") == 1


def test_the_roster_rules_are_not_still_in_the_skills_module():
    src = (JS_DIR / "skills_view.js").read_text(encoding="utf-8")
    assert "rosterMatches" not in src
