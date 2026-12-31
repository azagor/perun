"""perun_usage: an agent's own spend, read from the row Perun already wrote.

Loading ``mcp/perun_mcp.py`` directly for the same reason as
``test_mcp_attention.py``: an installed ``mcp`` package shadows the repo's ``mcp/``.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MCP_PATH = REPO_ROOT / "mcp" / "perun_mcp.py"

spec = importlib.util.spec_from_file_location("perun_mcp_usage", MCP_PATH)
assert spec and spec.loader
mcp_mod = importlib.util.module_from_spec(spec)
sys.modules["perun_mcp_usage"] = mcp_mod
spec.loader.exec_module(mcp_mod)


RUN = {
    "run_uid": "r1", "project_id": 7, "session_pk": 11, "surface": "tui",
    "status": "running", "started_at": "2026-12-31T01:00:00+00:00",
    "model": "ollama-cloud/deepseek", "agent": "perun-orchestrator",
    "opencode_session_id": "ses_x",
}


def _session(complete: int = 1) -> dict:
    return {
        "opencode_session_id": "ses_x", "tokens_in": 2048, "tokens_out": 512,
        "cache_read": 90000, "cost_usd": 1.5,
        "usage_at": "2026-12-31T02:00:00+00:00", "usage_messages": 42,
        "usage_complete": complete,
        "usage_models": json.dumps({"ollama-cloud/deepseek": {
            "tokens_in": 2048, "tokens_out": 512, "cost_usd": 1.5}}),
    }


def _wire(monkeypatch, *, run, session=None, totals=None) -> None:
    monkeypatch.setattr(mcp_mod.registry, "get_run",
                        lambda uid: run if (run and uid == run["run_uid"]) else None)
    monkeypatch.setattr(mcp_mod.registry, "get_project", lambda pid: {"slug": "perun"})
    monkeypatch.setattr(mcp_mod.registry, "get_session", lambda pk: session or {})
    monkeypatch.setattr(mcp_mod.registry, "find_session_by_opencode",
                        lambda pid, sid: session or {})
    monkeypatch.setattr(
        mcp_mod.registry, "usage_totals",
        lambda hours=24, **k: totals or {"sessions": 0, "tokens_in": 0, "tokens_out": 0,
                                         "cache_read": 0, "cost_usd": 0.0})


def test_the_run_marker_names_the_session_exactly(monkeypatch):
    """`PERUN_RUN_UID` is inherited by every descendant, so no guessing is needed."""
    monkeypatch.setenv("PERUN_RUN_UID", "r1")
    _wire(monkeypatch, run=RUN, session=_session(), totals={
        "sessions": 3, "tokens_in": 136681877, "tokens_out": 3750357,
        "cache_read": 0, "cost_usd": 157.56, "incomplete": 2})

    out = mcp_mod.perun_usage()

    assert "matched by PERUN_RUN_UID" in out
    assert "2,048 in / 512 out" in out
    assert "90,000 read" in out
    assert "$1.5000" in out
    assert "messages: 42" in out
    assert "complete: yes" in out
    assert "deepseek" in out, "the per-model breakdown"
    assert "$157.56" in out and "2 partial" in out
    assert "$0.00" in out or "this project" in out


def test_a_partial_snapshot_says_so_instead_of_pretending(monkeypatch):
    monkeypatch.setenv("PERUN_RUN_UID", "r1")
    _wire(monkeypatch, run=RUN, session=_session(complete=0))

    out = mcp_mod.perun_usage()

    assert "complete: NO - a partial snapshot" in out
    assert "under-counts" in out


def test_an_explicit_run_wins_and_an_unknown_one_is_reported(monkeypatch):
    _wire(monkeypatch, run=RUN, session=_session())

    assert "matched by run id" in mcp_mod.perun_usage(run_id="r1")
    assert "No such run: nope" in mcp_mod.perun_usage(run_id="nope")


def test_two_live_runs_are_reported_rather_than_guessed(monkeypatch):
    """Reporting another agent's spend as this session's would be a wrong answer."""
    monkeypatch.delenv("PERUN_RUN_UID", raising=False)
    monkeypatch.setattr(mcp_mod, "_resolve_project", lambda project: {"id": 7, "slug": "perun"})
    monkeypatch.setattr(mcp_mod.registry, "list_runs", lambda project_id=None, limit=10, **k: [
        {"run_uid": "aaa", "status": "running"},
        {"run_uid": "bbb", "status": "running"},
        {"run_uid": "ccc", "status": "done"},
    ])
    monkeypatch.setattr(mcp_mod.registry, "usage_totals",
                        lambda hours=24, **k: {"sessions": 0, "tokens_in": 0,
                                              "tokens_out": 0, "cache_read": 0,
                                              "cost_usd": 0.0})

    out = mcp_mod.perun_usage()

    assert "2 runs are live" in out
    assert "pass run_id" in out, "the operator (or agent) is told how to disambiguate"
    assert "aaa" in out and "bbb" in out


def test_without_an_attributable_run_the_rollup_is_still_answered(monkeypatch):
    """A session outside any run still gets the machine's number, and a reason."""
    monkeypatch.delenv("PERUN_RUN_UID", raising=False)
    monkeypatch.setattr(mcp_mod, "_resolve_project", lambda project: None)
    _wire(monkeypatch, run=None, totals={
        "sessions": 3, "tokens_in": 136681877, "tokens_out": 0,
        "cache_read": 0, "cost_usd": 157.56})

    out = mcp_mod.perun_usage()

    assert "No run is attributable to this session" in out
    assert "$157.56" in out
