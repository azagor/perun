"""Which surface a project's chat opens in (``perun/chat_surface.py``).

The resolution is a ladder — project, legacy VS Code link, settings default,
``tui`` — and every rung can be unavailable. A wrong answer here is not a crash
but a dead Run button, so each rule is pinned, including the downgrade reason.
"""

from __future__ import annotations

import pytest

from perun import chat_surface


def test_normalize_accepts_every_stored_spelling():
    assert chat_surface.normalize("TUI") == "tui"
    assert chat_surface.normalize("external-terminal") == "tui"
    assert chat_surface.normalize("vscode-terminal") == "vscode"
    assert chat_surface.normalize("desktop-app") == "app"
    assert chat_surface.normalize("  opencode  ") == "app"
    assert chat_surface.normalize("") == ""
    assert chat_surface.normalize(None) == ""
    # An unknown value is "inherit", never a surface that silently does nothing.
    assert chat_surface.normalize("carrier-pigeon") == ""


def test_project_choice_wins_over_everything():
    project = {"chat_surface": "app", "ide": {"vscode_linked": True,
                                              "launch_mode": "vscode-terminal"}}
    result = chat_surface.resolve(project, "tui")
    assert result == {"surface": "app", "source": "project", "reason": ""}


def test_legacy_vscode_link_is_honoured():
    project = {"chat_surface": "", "ide": {"vscode_linked": True,
                                           "launch_mode": "vscode-terminal"}}
    assert chat_surface.resolve(project, "tui")["surface"] == "vscode"
    assert chat_surface.resolve(project, "tui")["source"] == "legacy"


def test_a_linked_project_that_chose_external_terminal_stays_a_terminal():
    project = {"ide": {"vscode_linked": True, "launch_mode": "external-terminal"}}
    assert chat_surface.resolve(project, "tui")["surface"] == "tui"


def test_settings_default_applies_when_the_project_has_no_choice():
    assert chat_surface.resolve({}, "app")["surface"] == "app"
    assert chat_surface.resolve({}, "app")["source"] == "default"


def test_vscode_without_a_link_degrades_to_tui_with_a_reason():
    result = chat_surface.resolve({"chat_surface": "vscode"}, "tui")
    assert result["surface"] == "tui"
    assert result["source"] == "project"
    assert "not linked" in result["reason"]


def test_app_without_the_app_degrades_to_tui_with_a_reason():
    result = chat_surface.resolve({"chat_surface": "app"}, "tui", app_available=False)
    assert result["surface"] == "tui"
    assert "not installed" in result["reason"]


def test_an_empty_configuration_ends_at_tui():
    result = chat_surface.resolve({"chat_surface": ""}, "")
    assert result == {"surface": "tui", "source": "fallback", "reason": ""}


def test_a_malformed_ide_blob_does_not_raise():
    # ``projects.ide`` is JSON from disk; a hand-edited list must not crash a Run.
    assert chat_surface.resolve({"ide": ["nope"]}, "tui")["surface"] == "tui"


@pytest.mark.skipif(not chat_surface.available(),
                    reason="the OpenCode app is not installed on this machine")
def test_app_path_points_at_an_executable():
    path = chat_surface.app_path()
    assert path
    from pathlib import Path

    assert Path(path).is_file()
