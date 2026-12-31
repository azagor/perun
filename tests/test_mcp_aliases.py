"""The naming tax: a guessed `slug=`/`limit=` must not cost the agent a turn.

Loading ``mcp/perun_mcp.py`` directly, as ``test_mcp_attention.py`` does: an installed
``mcp`` package shadows the repo's ``mcp/``.
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MCP_PATH = REPO_ROOT / "mcp" / "perun_mcp.py"

spec = importlib.util.spec_from_file_location("perun_mcp_aliases", MCP_PATH)
assert spec and spec.loader
mcp_mod = importlib.util.module_from_spec(spec)
sys.modules["perun_mcp_aliases"] = mcp_mod
spec.loader.exec_module(mcp_mod)


@pytest.mark.parametrize("name", [
    "perun_project_info", "perun_update_project", "perun_delete_project",
    "perun_ask", "perun_memory_search",
])
def test_a_project_tool_answers_to_both_spellings(name):
    """The four tools that rejected the agent's guess, plus the pair beside them."""
    params = inspect.signature(getattr(mcp_mod, name)).parameters
    assert "project" in params, name
    assert "slug" in params, name
    # Neither is required: the cwd's project is the default, as everywhere else.
    assert params["project"].default in (None, ""), name
    assert params["slug"].default == "", name


def test_memory_search_accepts_the_names_an_agent_reaches_for():
    params = inspect.signature(mcp_mod.perun_memory_search).parameters
    assert params["q"].default == ""
    assert params["limit"].default == 0


def test_project_any_prefers_the_explicit_name_and_ignores_an_empty_one(monkeypatch):
    seen: list = []
    monkeypatch.setattr(mcp_mod, "_resolve_project", lambda p: seen.append(p) or None)

    mcp_mod._project_any(None, "perun")
    mcp_mod._project_any("other", "")
    mcp_mod._project_any("first", "second")

    assert seen == ["perun", "other", "first"]


def test_an_administrative_tool_keeps_the_hidden_project_scope(monkeypatch):
    """`perun` is hidden: reachable only from inside its checkout, in both spellings.

    Sharing `_project_any` gave update/delete the scope they used to skip. That is the
    safe direction (and what AGENTS.md asks for), so it is asserted rather than
    reverted - an administrative tool must not reach a hidden project from elsewhere.
    """
    hidden = {"slug": "perun", "id": 1, "name": "Perun", "path": "/elsewhere/perun",
              "kind": "opencode", "hidden": 1}
    monkeypatch.setattr(mcp_mod.registry, "get_project", lambda ref: hidden)
    monkeypatch.setattr(mcp_mod.registry, "get_project_by_path", lambda ref: None)

    monkeypatch.setattr(mcp_mod, "_cwd_within", lambda path: False)
    assert "No such project" in mcp_mod.perun_delete_project(slug="perun", confirm=True)
    assert "No such project" in mcp_mod.perun_update_project(project="perun", name="x")

    monkeypatch.setattr(mcp_mod, "_cwd_within", lambda path: True)
    assert mcp_mod._project_any("perun") is hidden
    assert mcp_mod._project_any(slug="perun") is hidden


def test_memory_search_without_a_query_says_what_is_missing():
    """No `query` and no `q` is a usage error the caller can act on, not a search."""
    assert "A `query` is required" in mcp_mod.perun_memory_search()
