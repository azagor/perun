"""Static checks for the dashboard's agent-catalogue wiring.

The catalogue is DOM code, so these assertions guard the contract that matters:
the project picker asks for a project-scoped list (otherwise a project-local
roster is invisible), the panel offers the custody actions Perun actually owns,
and the roster has exactly one home - the Agents page (`#/agents`). It used to be
a card inside Settings, which is how a few hundred agents ended up in a 260 px
scroll box nobody could search.
"""

from __future__ import annotations

from perun import config


def _js() -> str:
    return (config.REPO_ROOT / "web" / "js" / "perun.js").read_text(encoding="utf-8")


def _page() -> str:
    return (config.REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")


def test_the_agent_picker_can_be_scoped_to_a_project():
    text = _js()
    assert "/api/agents?project=${encodeURIComponent(slug)}" in text
    assert "state.agentsByProject" in text
    # The picker reads its option source lazily, so a project list loaded after
    # the control is built still shows up on refresh.
    assert "typeof opts.agents === 'function'" in text


def test_the_catalogue_panel_explains_both_install_paths():
    text = _js()
    assert "/api/agent-catalog/status?project=" in text
    assert "/api/agent-catalog/adopt" in text
    assert "/api/agent-catalog/backup" in text
    # v0.16.1 added a Perun-side installer, so the project panel must not claim
    # Perun never installs (that copy was stale).
    assert "Perun does not install these" not in text
    # It points at the one place that can install, instead of describing a
    # Settings card that no longer exists.
    assert "on the Agents " in text
    assert "el('a', { class: 'btn primary sm', href: '#/agents' }, 'Manage agents')" in text


def test_the_roster_page_is_routed_and_listed_in_the_nav():
    text = _js()
    assert "async function viewAgents(" in text
    assert "'#/agents': viewAgents" in text
    assert 'data-route="#/agents"' in _page()
    assert "Agents" in _page()


def test_the_roster_page_can_install_from_the_pinned_snapshot():
    text = _js()
    assert "/api/agent-catalog/install" in text
    # The page must promise exactly what the backend guarantees.
    assert "overwrites an agent you edited" in text
    assert "pinned snapshot" in text
    assert "one pinned snapshot" in text


def test_the_roster_page_exposes_the_ceiling():
    text = _js()
    assert "Agent ceiling" in text
    assert "/api/agent-catalog/limit" in text
    # The panels only need counts; asking for the full list would ship ~100 KB.
    assert "agents=false" in text


def test_the_panel_is_rendered_for_a_project_config_card():
    text = _js()
    assert 'id="pc-catalog"' in text
    assert "renderAgentCatalogPanel(card.querySelector('#pc-catalog'), p.slug)" in text


def test_the_settings_card_is_a_pointer_not_a_second_roster():
    text = _js()
    assert "function agentsSettingsCard()" in text
    assert "v.appendChild(agentsSettingsCard())" in text
    assert "function agentRosterSettingsCard" not in text
    # One home for the inventory: the mutating roster endpoints appear once.
    # `/install'` (with its quote) is what distinguishes it from `/installed`.
    for endpoint in ("/api/agent-catalog/install'", "/api/agent-catalog/limit",
                     "/api/agent-catalog/promote", "/api/agent-catalog/unassign"):
        assert text.count(endpoint) == 1, endpoint
    # Settings still links to it.
    assert "href: '#/agents'" in text


def test_the_roster_page_lists_installed_agents_for_removal():
    text = _js()
    assert "/api/agent-catalog/installed" in text
    assert "Installed agents" in text
    # The chip label is escaped: a division heading reaches innerHTML.
    assert "Remove ${esc(AgentsView.divisionLabel(name))}" in text
    assert "a backup is kept" in text
    # Edited agents are forgotten, never deleted.
    assert "Stopped tracking; the file is untouched" in text
    assert "never touches Perun" in text


def test_the_installed_list_can_be_filtered_and_unlisted_rows_are_removable():
    text = _js()
    assert "Filter the installed agents by division" in text
    # An "unlisted" agent still matches its hash, so it must offer Remove.
    assert "const edited = row.state === 'modified';" in text
    # A file Perun never installed can only be adopted, not promoted or removed.
    assert "row.state === 'candidate'" in text
    assert "paths: [row.path]" in text


def test_the_installed_list_can_promote_and_accept():
    text = _js()
    assert "Make primary" in text
    assert "Primary only" in text
    assert "/api/agent-catalog/promote" in text
    assert "Selectable as a session agent" in text
    # An edited row gets Accept (re-baseline), which is what unblocks promote.
    assert "Keep my edits and track them from now on" in text
    assert "/api/agent-catalog/accept" in text


def test_the_project_panel_can_assign_agents():
    text = _js()
    assert "Agents in this project" in text
    assert "renderProjectAgents" in text
    assert "/api/agent-catalog/assign" in text
    assert "/api/agent-catalog/unassign" in text
    assert "Assign" in text or "Apply" in text


def test_the_roster_row_can_toggle_the_global_assignment():
    text = _js()
    assert "Global \\u2713" in text
    assert "{ slugs: [row.slug], target: 'global' }" in text
    # Bulk assignment and division removal stay available on the page.
    assert "Assign all globally" in text
