"""Runs the Node.js unit tests for the Skills & Tools page helpers.

Also pins the wiring: the module must load before perun.js, the route must exist,
and there must be exactly one instruction-file manager (Settings and the page
used to be two implementations of the same thing).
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


def test_skills_view_js():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    res = subprocess.run(
        [node, "--test", str(JS_DIR / "skills_view.test.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_dashboard_loads_skills_view_before_perun_js():
    names = _script_names()
    assert "js/skills_view.js" in names, names
    assert names.index("js/skills_view.js") < names.index("js/perun.js"), names


def test_the_skills_page_is_routed_and_listed_in_the_nav():
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "'#/skills': viewSkillsTools" in src
    assert "async function viewSkillsTools(" in src
    page = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert 'data-route="#/skills"' in page


def test_the_task_picker_offers_only_skills_opencode_can_resolve():
    """The picker used to offer archived ids, which emitted a dead /id."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "SkillsView.selectable" in src
    assert "SkillsView.optionLabel" in src


def test_one_instruction_manager_serves_settings_and_the_page():
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert src.count("function instructionsManager(") == 1
    assert "instructionsManager({ scope: 'global' })" in src
    assert "instructionsManager({ scope: 'project', project })" in src


def test_the_project_config_tab_uses_the_shared_manager():
    """A second CRUD implementation drifts, and the old one had no error handling."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "return instructionsManager({ scope: 'project', project: p });" in src
    for stale in ("#pi-list", "#pi-save", "#pi-filename", "async function refreshList()"):
        assert stale not in src, stale


def test_the_page_previews_a_skill_through_the_guarded_endpoint():
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "api(`/api/skills/${encodeURIComponent(row.id)}`" in src


def test_the_page_can_create_a_skill_with_the_same_rules_the_service_applies():
    """A form that posts an id the service must refuse wastes a round trip."""
    src = (JS_DIR / "perun.js").read_text(encoding="utf-8")
    assert "SkillsView.newSkillRequest" in src
    assert "SkillsView.skillIdProblem" in src
    assert "SkillsView.descriptionProblem" in src
    assert "api(`/api/skills${query}`, { method: 'POST', body: request })" in src
    # The scope list follows the page: a project skill needs a project.
    assert "function syncCreateScope(" in src
    assert "syncCreateScope(slug);" in src
    # A git-ignored skill is local-only, which is exactly what a teammate must hear.
    assert "SkillsView.createNotice" in src

