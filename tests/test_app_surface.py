"""The OpenCode app as a chat surface: run record, focus, stop and presence.

An **app run** is the same row a TUI run is, with ``surface='app'``. Perun never
spawns the app, so the rules differ exactly where they must: Focus raises the app
window instead of a terminal, Stop interrupts the turn instead of killing a
process, and the pending-open flag makes the plugin open the session tab once.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from perun import chat_surface, registry, server, terminal_focus


class FakeApi:
    """The slice of ``OpenCodeAPI`` these endpoints touch."""

    def __init__(self, directory: str = "", active: dict | None = None):
        self.directory = directory
        self.created: list[dict] = []
        self.interrupted: list[str] = []
        self.active = active or {}
        self.titles = {}

    def create_session(self, directory: str, *, model: str = "", agent: str = "",
                       title: str = "") -> dict:
        self.created.append({"directory": directory, "model": model,
                             "agent": agent, "title": title})
        return {"id": "ses_created"}

    def session_active(self, session_id: str) -> bool:
        return session_id in self.active

    def interrupt(self, session_id: str) -> None:
        self.interrupted.append(session_id)

    def active_sessions(self) -> dict:
        return dict(self.active)

    def session(self, session_id: str, timeout: float | None = None) -> dict:
        return {
            "id": session_id,
            "title": self.titles.get(session_id, "a chat"),
            "location": {"directory": self.directory},
            "time": {"busy": 1793701990117},
        }


@pytest.fixture()
def fake_api(monkeypatch):
    api = FakeApi()
    monkeypatch.setattr("perun.opencode_api.default_api", lambda: api)
    return api


@pytest.fixture()
def app_installed(monkeypatch, tmp_path):
    exe = tmp_path / "opencode-desktop.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(chat_surface, "app_path", lambda: str(exe))
    return exe


@pytest.fixture()
def project(workdir):
    return registry.add_project("SurfaceProj", str(workdir))


def _client():
    server.SETTINGS.auto_discover_on_start = False
    return TestClient(server.app, base_url="http://127.0.0.1:8760")


def test_app_run_records_the_surface_and_waits_for_the_tab(project, fake_api,
                                                           app_installed):
    fake_api.directory = project["path"]
    with _client() as client:
        res = client.post("/api/runs/app", json={"project": project["slug"]})
    assert res.status_code == 200, res.text
    run = res.json()["run"]
    assert run["surface"] == "app"
    assert run["standalone"] == 1
    assert run["opencode_session_id"] == "ses_created"
    # Pending until the app reports the tab: a poll must never reopen a closed tab.
    assert run["app_open_at"]
    assert fake_api.created and fake_api.created[0]["directory"] == project["path"]

    with _client() as client:
        ack = client.post(f"/api/runs/{run['run_uid']}/app-open", json={"opened": True})
    assert ack.json()["ok"] is True
    assert not (registry.get_run(run["run_uid"]) or {}).get("app_open_at")


def test_a_new_chat_is_resumable_before_it_has_spent_anything(project, fake_api,
                                                             app_installed):
    """A chat is in the resume list from the moment it exists, not from its first bill.

    The card's Run resumes the newest session Perun knows, so a chat opened a
    minute ago with nothing said in it - no tokens, no usage snapshot - has to be
    there already; otherwise switching surface straight away started a second chat.
    """
    with _client() as client:
        run = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
        sessions = client.get(f"/api/projects/{project['slug']}/sessions").json()["sessions"]
    assert run["session_pk"], "the run must belong to the session it works in"
    assert [s["opencode_session_id"] for s in sessions] == ["ses_created"]
    assert sessions[0]["tui"] is True, "a chat Perun opened is resumable"


def test_resuming_a_chat_that_the_app_held_ends_the_old_run(project, fake_api,
                                                            app_installed):
    """The older app row must stop offering to interrupt a turn it no longer owns.

    An app run has no process to watch, so Perun cannot see that its turn ended.
    Once a terminal (or VS Code, or the app again) resumes the same session, the
    old row's Stop would interrupt whatever is running there now.
    """
    with _client() as client:
        first = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
        second = client.post("/api/runs/tui", json={
            "project": project["slug"],
            "opencode_session_id": "ses_created",
            "session_pk": first["session_pk"],
        }).json()["run"]

    old = registry.get_run(first["run_uid"]) or {}
    assert old["status"] == "cancelled"
    assert "superseded" in str(old.get("error") or "")
    assert (registry.get_run(second["run_uid"]) or {})["status"] == "running"


def test_an_unopened_tab_stays_pending(project, fake_api, app_installed):
    with _client() as client:
        run = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
        res = client.post(f"/api/runs/{run['run_uid']}/app-open",
                          json={"opened": False, "reason": "no window"})
    assert res.json()["ok"] is False
    assert (registry.get_run(run["run_uid"]) or {}).get("app_open_at")


def test_app_run_refuses_without_the_app(project, fake_api, monkeypatch):
    monkeypatch.setattr(chat_surface, "app_path", lambda: "")
    with _client() as client:
        res = client.post("/api/runs/app", json={"project": project["slug"]})
    assert res.status_code == 400
    assert "not installed" in res.json()["detail"]


def test_tui_run_still_records_its_own_surface(project, fake_api):
    with _client() as client:
        run = client.post("/api/runs/tui", json={"project": project["slug"]}).json()["run"]
    assert run["surface"] == "tui"
    assert run["app_open_at"] == ""


def test_focus_on_an_app_run_targets_the_app_window(project, fake_api,
                                                    app_installed, monkeypatch):
    calls = []
    monkeypatch.setattr(terminal_focus, "focus_app_window",
                        lambda run=None: calls.append(run) or {"focused": True,
                                                               "method": "setforegroundwindow"})
    with _client() as client:
        run = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
        res = client.post(f"/api/runs/{run['run_uid']}/terminal/focus")
    assert res.json()["focused"] is True
    assert calls and calls[0]["run_uid"] == run["run_uid"]


def test_stop_interrupts_an_app_run_instead_of_killing_a_process(project, fake_api,
                                                                 app_installed):
    with _client() as client:
        run = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
    fake_api.active = {run["opencode_session_id"]: {"type": "running"}}
    with _client() as client:
        res = client.post(f"/api/runs/{run['run_uid']}/cancel")
    body = res.json()
    assert body["via"] == "app"
    assert body["interrupted"] is True
    assert fake_api.interrupted == [run["opencode_session_id"]]
    assert (registry.get_run(run["run_uid"]) or {})["status"] == "cancelled"


def test_stop_on_a_sleeping_app_session_is_honest(project, fake_api, app_installed):
    with _client() as client:
        run = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
        res = client.post(f"/api/runs/{run['run_uid']}/cancel")
    assert res.json()["cancelled"] is True
    assert res.json()["interrupted"] is False
    assert res.json()["idle"] is True
    assert "not running" in res.json()["reason"]


def test_a_failed_interrupt_is_never_reported_as_an_idle_chat(project, fake_api,
                                                               app_installed):
    """A service that refuses the interrupt leaves work behind - say so.

    The dashboard and the plugin both toast on this body, and treating every
    ``interrupted:false`` as "nothing was running" told the operator a turn had
    ended while the agent was still working. ``idle`` is the only outcome that may
    be read that way, and the run row carries the same words for the record.
    """
    with _client() as client:
        run = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
    fake_api.active = {run["opencode_session_id"]: {"type": "running"}}

    def boom(session_id):
        raise RuntimeError("the service said no")

    fake_api.interrupt = boom
    with _client() as client:
        res = client.post(f"/api/runs/{run['run_uid']}/cancel")
    body = res.json()
    assert body["interrupted"] is False
    assert body["idle"] is False
    assert "could not interrupt" in body["reason"]
    stored = registry.get_run(run["run_uid"]) or {}
    assert stored["status"] == "cancelled"
    assert "could not interrupt" in str(stored.get("error") or "")


def test_active_runs_reports_chat_started_inside_the_app(project, fake_api, monkeypatch):
    monkeypatch.setenv("PERUN_APP_PRESENCE", "1")
    fake_api.directory = project["path"]
    fake_api.active = {"ses_from_app": {"type": "running"}}
    fake_api.titles = {"ses_from_app": "Work in the app"}
    server._APP_SESSION_CACHE.update({"at": 0.0, "value": []})
    with _client() as client:
        body = client.get("/api/runs/active").json()
    slugs = {item["slug"] for item in body["app_sessions"]}
    assert project["slug"] in slugs
    # Presence is what lights the card even though no Perun run exists.
    assert project["slug"] in body["projects"]
    assert "ses_from_app" == body["app_sessions"][0]["session_id"]


def test_an_app_run_is_working_only_while_its_session_is(project, fake_api,
                                                         app_installed, monkeypatch):
    """The row outlives the turn, so "working" cannot come from the row alone.

    An app run has no process Perun can watch: it stays `running` until Stop or the
    stale bound (24 h). The card used to light up for all of that time, for a chat
    that had been idle for hours. The service knows better - a session that is
    running appears in `app_sessions` - so the endpoint marks each app run with
    `working_now` and the card stops claiming work it cannot see.
    """
    monkeypatch.setenv("PERUN_APP_PRESENCE", "1")
    fake_api.directory = project["path"]
    with _client() as client:
        run = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
    session = run["opencode_session_id"]

    server._APP_SESSION_CACHE.update({"at": 0.0, "value": []})
    with _client() as client:
        idle = client.get("/api/runs/active").json()["runs"][0]
    assert idle["working_now"] is False
    # The row is still there: Stop ends the record, and the card keeps the button.
    assert idle["status"] == "running"

    fake_api.active = {session: {"type": "running"}}
    server._APP_SESSION_CACHE.update({"at": 0.0, "value": []})
    with _client() as client:
        body = client.get("/api/runs/active").json()
    busy = body["runs"][0]
    assert [s["session_id"] for s in body["app_sessions"]] == [session]
    assert busy["working_now"] is True


def test_a_malformed_session_never_breaks_the_presence_poll(project, fake_api,
                                                            monkeypatch):
    """One odd session payload costs that chat, not the endpoint.

    ``/api/runs/active`` is polled by the dashboard and read by the restart guard,
    so a service that answers an unexpected shape (a string where an epoch is
    expected) must not turn the whole poll into a 500.
    """
    monkeypatch.setenv("PERUN_APP_PRESENCE", "1")
    fake_api.directory = project["path"]
    fake_api.active = {"ses_odd": {"type": "running"}, "ses_fine": {"type": "running"}}
    original = fake_api.session

    def session(session_id, timeout=None):
        if session_id == "ses_odd":
            return {"location": {"directory": project["path"]},
                    "time": {"busy": "not-a-number"}}
        return original(session_id, timeout=timeout)

    monkeypatch.setattr(fake_api, "session", session)
    server._APP_SESSION_CACHE.update({"at": 0.0, "value": []})
    with _client() as client:
        res = client.get("/api/runs/active")
    assert res.status_code == 200
    assert [s["session_id"] for s in res.json()["app_sessions"]] == ["ses_fine"]


def test_a_session_from_another_project_is_refused(project, fake_api, app_installed,
                                                   workdir):
    """A client-supplied session id is a claim, and Stop would act on it.

    Pointing a run at another project's chat let its Stop interrupt that project's
    work and its usage land on the wrong project. Perun asks the service where the
    session lives and refuses the run before recording it.
    """
    other_dir = Path(workdir) / "other"
    other_dir.mkdir()
    other = registry.add_project("OtherProj", str(other_dir))
    fake_api.directory = other["path"]  # the service says the session lives there

    with _client() as client:
        res = client.post("/api/runs/app",
                          json={"project": project["slug"],
                                "opencode_session_id": "ses_other"})
    assert res.status_code == 400
    assert "another project" in res.json()["detail"]
    assert registry.list_runs(project_id=int(project["id"])) == []


def test_a_double_run_does_not_leave_the_session_ownerless(project, fake_api,
                                                           app_installed):
    """Two runs admitted at once must not end each other.

    `_supersede_app_runs` used to end *every* other app run on the session, so two
    concurrent admissions (a double click on Run) each closed the other and the
    session was left with no active row - whose Stop then had nothing to end.
    """
    with _client() as client:
        older = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
    with _client() as client:
        newer = client.post("/api/runs/app", json={"project": project["slug"]}).json()["run"]
    # The newer run owns the session, so the older row is superseded.
    assert (registry.get_run(older["run_uid"]) or {})["status"] == "cancelled"
    assert (registry.get_run(newer["run_uid"]) or {})["status"] == "running"

    # The same call made *by* the older row must leave the newer one alone.
    server._supersede_app_runs(int(project["id"]), older["opencode_session_id"],
                               older["run_uid"])
    assert (registry.get_run(newer["run_uid"]) or {})["status"] == "running"


def test_the_presence_poll_has_a_latency_budget(project, fake_api, monkeypatch):
    """One hung chat must not hold the dashboard (or the restart guard) open.

    The probe used to allow a full second per session with no ceiling on the pass;
    with a listening-but-silent service, a poll and the `perun restart` guard that
    reads it could block for eight seconds. Each describe call is capped at half a
    second now, and the pass has a total budget.
    """
    monkeypatch.setenv("PERUN_APP_PRESENCE", "1")
    fake_api.directory = project["path"]
    fake_api.active = {f"ses_{i}": {"type": "running"} for i in range(8)}
    seen: list[float] = []

    def session(session_id, timeout=None):
        seen.append(timeout)
        raise TimeoutError("no answer")

    monkeypatch.setattr(fake_api, "session", session)
    server._APP_SESSION_CACHE.update({"at": 0.0, "value": []})
    with _client() as client:
        res = client.get("/api/runs/active")
    assert res.status_code == 200
    assert res.json()["app_sessions"] == []
    assert seen and max(seen) <= 0.5


def test_settings_says_whether_the_app_is_an_option(app_installed):
    with _client() as client:
        data = client.get("/api/settings").json()["settings"]
    assert data["chat_app_available"] is True
    assert data["chat_surfaces"] == ["tui", "vscode", "app"]
    assert data["default_chat_surface"] == "tui"


def test_settings_rejects_an_unknown_default_surface():
    with _client() as client:
        res = client.patch("/api/settings", json={"default_chat_surface": "telepathy"})
    assert res.status_code == 400


def test_project_can_choose_and_inherit_a_surface(project, app_installed):
    with _client() as client:
        res = client.post(f"/api/projects/{project['slug']}/chat-surface",
                          json={"surface": "app"})
        assert res.status_code == 200, res.text
        assert res.json()["resolved"]["surface"] == "app"
        assert res.json()["project"]["chat_surface"] == "app"

        detail = client.get(f"/api/projects/{project['slug']}").json()
        assert detail["chat"]["surface"] == "app"

        cleared = client.post(f"/api/projects/{project['slug']}/chat-surface",
                              json={"surface": ""})
        assert cleared.json()["project"]["chat_surface"] == ""


def test_vscode_surface_needs_a_link(project):
    with _client() as client:
        res = client.post(f"/api/projects/{project['slug']}/chat-surface",
                          json={"surface": "vscode"})
    assert res.status_code == 400
    assert "link VS Code" in res.json()["detail"]


def test_app_surface_needs_the_app(project, monkeypatch):
    monkeypatch.setattr(chat_surface, "app_path", lambda: "")
    with _client() as client:
        res = client.post(f"/api/projects/{project['slug']}/chat-surface",
                          json={"surface": "app"})
    assert res.status_code == 400
    assert "not installed" in res.json()["detail"]


def test_an_app_run_without_a_session_is_refused(project, fake_api, app_installed,
                                                 monkeypatch):
    """No session means no tab: a 502 beats a run nobody can ever open.

    The window can only show a tab it can address, so an app run whose session
    was never created would sit pending until the stale sweep while the
    dashboard had already toasted success.
    """

    def boom(*_args, **_kwargs):
        raise RuntimeError("service down")

    monkeypatch.setattr(fake_api, "create_session", boom)
    with _client() as client:
        res = client.post("/api/runs/app", json={"project": project["slug"]})
    assert res.status_code == 502
    assert "OpenCode session" in res.json()["detail"]
    assert registry.list_runs(project["id"]) == []


def test_an_app_run_never_adopts_another_chats_session(project, fake_api,
                                                       monkeypatch):
    """A missing app session is a failure to report, never a chat to guess.

    ``_bind_standalone_session`` exists for a TUI Perun did not create. An app
    run's session *is* Perun's, so binding a different chat would bill its cost
    to this run.
    """
    from perun import opencode_api, orchestrator

    registry.create_run("app_nosession", project["id"], "app run",
                        standalone=True, surface="app")
    registry.update_run("app_nosession", status="running")
    fake_api.directory = project["path"]
    fake_api.active = {"ses_someone_else": {"type": "running"}}
    monkeypatch.setattr(opencode_api, "default_api", lambda: fake_api)
    assert orchestrator.Orchestrator().refresh_open_usage() == 0
    assert not (registry.get_run("app_nosession") or {}).get("opencode_session_id")
