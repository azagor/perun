"""The dashboard exposes the VS Code link, launch modes and selection flow."""

from __future__ import annotations

import json
from pathlib import Path

from perun import config


def _js() -> str:
    return (config.REPO_ROOT / "web" / "js" / "perun.js").read_text(encoding="utf-8")


def test_the_project_card_has_a_vscode_badge_and_action():
    text = _js()
    assert "vscode_linked" in text
    assert "data-vscode" in text
    assert "openProjectVsCode" in text


def test_the_project_config_has_an_ide_card():
    text = _js()
    assert "pc-vscode-linked" in text
    assert "pc-vscode-follow" in text
    assert "pc-vscode-status" in text
    assert "refreshVSCodeStatus" in text
    assert "/vscode/link" in text
    assert "/vscode/unlink" in text


def test_the_surface_is_chosen_in_one_place_only():
    """The IDE card used to offer "Launch TUI in", a second control for the same
    decision. It could not express the app, and a project with an explicit
    ``chat_surface`` ignored it outright - two controls, one of them a lie."""
    text = _js()
    assert "pc-chat-surface" in text
    assert "pc-vscode-surface-change" in text
    assert "Launch TUI in" not in text
    assert "pc-vscode-mode" not in text
    # Saving the IDE card must not fabricate a VS Code request for a project that
    # never made one: the value is echoed, never defaulted from the form.
    assert "launch_mode: ide.launch_mode || 'vscode-terminal'" in text


def test_a_stale_server_is_named_instead_of_a_405():
    """The dashboard is static files read per request; the API routes are fixed
    when the process starts. After an update the browser can therefore run a
    ``perun.js`` newer than the server it talks to, and the SPA mount answers any
    unrouted POST with ``405 Method Not Allowed`` - which reads as "this call is
    wrong" and sends the operator to look at the wrong thing."""
    text = _js()
    assert "function staleServerMessage(err, what)" in text
    assert "err.status === 404 || err.status === 405" in text
    assert "started before ${what} existed" in text
    # The two surface calls are the ones an upgrade turns into a 405.
    assert "toast(staleServerMessage(e, 'chat surfaces'), 'err')" in text
    assert "staleServerMessage(e, 'the OpenCode app surface')" in text


def test_stopping_an_app_run_says_what_stop_actually_did():
    """An app run has no process of ours; Stop interrupts its turn.

    The card used to answer every Stop with "Stop requested", including on a chat
    that was merely idle and had nothing to interrupt - which reads as a Stop that
    did not work. The surface card also described Stop for a terminal only.
    """
    text = _js()
    assert "res.via === 'app'" in text
    assert "Stopped the app session" in text
    assert "That app chat was idle - Perun stopped tracking it" in text
    assert "interrupts that session's turn and leaves every tab open" in text


def test_the_run_flow_can_host_the_tui_in_vscode():
    text = _js()
    assert "/vscode/open" in text
    assert "vscode-terminal" in text
    assert "external-terminal" in text
    assert "Run in VS Code terminal" in text


def test_the_wizard_can_link_the_new_project():
    text = _js()
    assert "vscode_link" in text
    assert "Link with Visual Studio Code" in text
    # Linking is opt-in: a generated .code-workspace is a new VS Code trust scope.
    assert "vscode_link: false" in text
    assert "new VS Code trust scope" in text


def test_the_ide_badge_shows_a_pending_link_edit():
    text = _js()
    assert "will link (save)" in text
    assert "will unlink (save)" in text


def test_the_run_falls_back_without_an_error_when_vscode_cannot_host_it():
    text = _js()
    # The decision lives in js/vscode_launch.js, loaded before perun.js.
    assert "VSCodeLaunch.shouldAttemptVscode" in text
    index = (config.REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "js/vscode_launch.js" in index
    assert "VS Code is in Restricted Mode - opened an external terminal" in text
    assert "VS Code companion is not connected - opened an external terminal" in text
    assert "VS Code companion not connected - opening an external terminal" not in text


def test_the_vscode_trust_state_is_surfaced_and_recoverable():
    js = _js()
    assert "extension_trusted" in js
    assert "workspace untrusted (Restricted Mode)" in js
    assert "How to trust" in js
    assert "Workspaces: Manage Workspace Trust" in js

    root = Path(config.REPO_ROOT) / "extensions" / "vscode"
    extension = (root / "src" / "extension.js").read_text(encoding="utf-8")
    assert "writeHeartbeat" in extension
    assert "onDidGrantWorkspaceTrust" in extension
    assert "workbench.trust.manage" in extension
    assert "trust this workspace before opening a TUI" in extension
    assert "project_slug: projectSlug" in extension
    assert "extension_project" in js
    assert "refreshVSCodeStatus(p.slug)" in js

    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    assert "perun.manageTrust" in {
        command["command"] for command in package["contributes"]["commands"]
    }
    assert "perun.revealLastEdit" in {
        command["command"] for command in package["contributes"]["commands"]
    }


def test_the_companion_package_is_a_valid_extension_manifest():
    root = Path(config.REPO_ROOT) / "extensions" / "vscode"
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    assert package["name"] == "perun-overseer"
    assert package["main"] == "./dist/extension.js"
    assert "onStartupFinished" in package["activationEvents"]
    assert "perun.sendSelection" in {
        command["command"] for command in package["contributes"]["commands"]
    }
    assert "perun.openTui" in {
        command["command"] for command in package["contributes"]["commands"]
    }
    assert "perun.resumeTui" in {
        command["command"] for command in package["contributes"]["commands"]
    }
    assert "startTui" in (root / "src" / "extension.js").read_text(encoding="utf-8")
    extension = (root / "src" / "extension.js").read_text(encoding="utf-8")
    assert "showQuickPick" in extension
    assert "Resume latest" in extension
    assert "TERMINAL_STATE_KEY" in extension
    assert "rebindTerminal" in extension
    assert "vscode.env.remoteName" in extension
    assert "vscode.workspace.isTrusted" in extension
    # Edit-follow never steals focus.
    assert "visibleTextEditors" in extension
    assert "vscode.window.state.focused" in extension
    assert "showFollowItem" in extension
    assert "preserveFocus: true" in extension
    assert "perun.dashboard" not in extension
    assert "simpleBrowser.show" in extension
    assert "embed-ticket" in extension
    assert "ViewColumn.Beside" in extension
    assert (root / "src" / "extension.js").is_file()
