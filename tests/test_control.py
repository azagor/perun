"""Control-plane (orchestrator) behaviour.

The orchestrator is the self-registered ``Perun`` project. It must always exist,
be recognised by path, be protected from removal, and carry its custom
instructions + persona into a new session's prompt.
"""

from __future__ import annotations

from perun import config, control, orchestrator, registry
from perun.orchestrator import compose_prompt


def test_ensure_registers_the_control_project(control_repo):  # noqa: ARG001
    proj = control.ensure()
    assert proj["slug"] == "perun"
    assert control.is_control(proj)
    # Idempotent — a second call returns the same row.
    again = control.ensure()
    assert again["id"] == proj["id"]


def test_is_control_is_path_based(control_repo):  # noqa: ARG001
    assert control.is_control(control.ensure()) is True
    assert control.is_control(registry.add_project("Other", r"C:\other")) is False
    assert control.is_control(None) is False
    assert control.is_control({}) is False


def test_resolve_defaults_to_control(control_repo):  # noqa: ARG001
    assert control.is_control(control.resolve(None))
    assert control.is_control(control.resolve("does-not-exist"))
    other = registry.add_project("Other", r"C:\other")
    assert control.resolve(other["slug"])["id"] == other["id"]


def test_control_persona_injected_into_new_session(control_repo):  # noqa: ARG001
    proj = control.ensure()
    out = compose_prompt(proj, "List my projects", new_session=True)
    assert "orchestrator" in out.lower()
    assert out.endswith("List my projects")
    # Continuations do not repeat the persona.
    assert compose_prompt(proj, "again", new_session=False) == "again"


def test_custom_orchestrator_instructions_are_injected(control_repo, tmp_path, monkeypatch):  # noqa: ARG001
    proj = control.ensure()
    monkeypatch.setattr(config, "INSTRUCTIONS_DIR", tmp_path)
    (tmp_path / "orch.md").write_text(
        "---\nname: Orch\nscope: orchestrator\nenabled: true\n---\n\nAlways reply in bullet points.\n",
        encoding="utf-8",
    )
    out = compose_prompt(proj, "hi", new_session=True)
    assert "Always reply in bullet points." in out


def test_non_control_project_gets_no_persona(control_repo, tmp_path):  # noqa: ARG001
    orchestrator.write_project_instruction_file(str(tmp_path), "Be terse.")
    other = registry.add_project("Other", str(tmp_path))
    out = compose_prompt(other, "hi", new_session=True)
    assert "Be terse." in out
    assert "machine-wide overseer" not in out


def test_control_project_skips_local_project_instructions(control_repo):  # noqa: ARG001
    """The control plane is the overseer, not a coding session in the Perun
    repo, so it should not carry Perun's own .perun/instructions files into every
    chat turn.
    """
    orchestrator.write_project_instruction_file(
        str(control_repo), "This is Perun repo guidance.")
    proj = control.ensure()
    assert control.is_control(proj)
    out = compose_prompt(proj, "hi", new_session=True)
    assert "machine-wide overseer" in out
    assert "This is Perun repo guidance." not in out


def test_project_instructions_from_file_are_injected(control_repo, tmp_path):  # noqa: ARG001
    orchestrator.write_project_instruction_file(
        str(tmp_path), "Use tabs, not spaces.", name="Custom")
    other = registry.add_project("FileInstr", str(tmp_path))
    out = compose_prompt(other, "hi", new_session=True)
    assert "Use tabs, not spaces." in out


def test_control_project_is_protected_from_http_delete(control_repo):  # noqa: ARG001
    from fastapi.testclient import TestClient

    from perun import server

    server.SETTINGS.auto_discover_on_start = False
    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        health = client.get("/api/health").json()
        assert health["control"] == "perun"
        r = client.delete("/api/projects/perun")
        assert r.status_code == 400
        assert "cannot be removed" in r.json()["detail"]


def test_health_exposes_control_slug(control_repo):  # noqa: ARG001
    from fastapi.testclient import TestClient

    from perun import server

    server.SETTINGS.auto_discover_on_start = False
    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        body = client.get("/api/health").json()
        assert "control" in body and body["control"]


def test_health_reports_hex_dictation(control_repo, monkeypatch, tmp_path):  # noqa: ARG001
    """The chat's Voice button is driven by this field, so it has to be shaped."""
    from fastapi.testclient import TestClient

    from perun import dictation, server

    # An empty support folder, so this does not depend on whether the machine
    # running the tests happens to have Hex.
    monkeypatch.setenv("PERUN_HEX_ROOT", str(tmp_path))
    server.SETTINGS.auto_discover_on_start = False
    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        body = client.get("/api/health").json()
        assert set(body["dictation"]["hex"]) == {"installed", "version", "exe", "cli"}
        assert body["dictation"]["hex"]["installed"] is False, "no Hex here, no button"
        assert dictation.status()["installed"] is False


def test_dictation_endpoint_runs_only_a_documented_verb(control_repo, monkeypatch):  # noqa: ARG001
    """One POST, one verb: the request never supplies a command or an argument."""
    from fastapi.testclient import TestClient

    from perun import dictation, server

    seen = []
    monkeypatch.setattr(dictation, "control",
                        lambda action, **k: seen.append(("control", action)) or {"ok": True})
    monkeypatch.setattr(dictation, "launch",
                        lambda **k: seen.append(("launch", "")) or {"ok": True})

    server.SETTINGS.auto_discover_on_start = False
    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        assert client.post("/api/dictation/hex?action=start").json() == {"ok": True}
        assert client.post("/api/dictation/hex?action=launch").json() == {"ok": True}
        bad = client.post("/api/dictation/hex?action=curl%20http://evil")
        assert bad.status_code == 400, "an unknown verb is refused, not run"

    assert seen == [("control", "start"), ("launch", "")]


def test_control_project_is_hidden_unless_the_owner_workspace(control_repo, monkeypatch):  # noqa: ARG001
    """The API lists the Perun project only in the owner's private workspace.

    The dashboard asks for hidden projects, but an installed copy (and a plain
    clone of the public repo) has no ``.perun/owner-workspace`` marker, so it
    must not see the control project merely because the dashboard is reachable.
    """
    from fastapi.testclient import TestClient

    from perun import server

    control.ensure()
    server.SETTINGS.auto_discover_on_start = False
    monkeypatch.delenv("PERUN_SHOW_HIDDEN_PROJECTS", raising=False)
    marker = control_repo / ".perun" / "owner-workspace"
    if marker.exists():
        marker.unlink()

    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        default = client.get("/api/projects").json()
        assert "perun" not in {p["slug"] for p in default["projects"]}

        # An installed copy cannot ask its way into the hidden project.
        asked = client.get("/api/projects?include_hidden=true").json()
        assert "perun" not in {p["slug"] for p in asked["projects"]}

        # ... but the owner can force it per process (e.g. to inspect an install).
        monkeypatch.setenv("PERUN_SHOW_HIDDEN_PROJECTS", "1")
        forced = client.get("/api/projects?include_hidden=true").json()
        assert "perun" in {p["slug"] for p in forced["projects"]}

    # The private overlay's marker makes this the owner's workspace.
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("owner\n", encoding="utf-8")
    monkeypatch.delenv("PERUN_SHOW_HIDDEN_PROJECTS", raising=False)
    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        included = client.get("/api/projects?include_hidden=true").json()
        assert "perun" in {p["slug"] for p in included["projects"]}

        # ... and the owner can force it off.
        monkeypatch.setenv("PERUN_SHOW_HIDDEN_PROJECTS", "0")
        hidden = client.get("/api/projects?include_hidden=true").json()
        assert "perun" not in {p["slug"] for p in hidden["projects"]}


def test_owner_workspace_marker_and_override(tmp_path, monkeypatch):
    """The gate is the private overlay marker, with a per-process override."""
    from perun import config

    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("PERUN_SHOW_HIDDEN_PROJECTS", raising=False)
    assert config.is_owner_workspace() is False

    # A plain clone of the public repo has .git but not the private overlay:
    # a checkout alone must not be enough (that was option B1).
    (tmp_path / ".git").mkdir()
    assert config.is_owner_workspace() is False

    marker = tmp_path / ".perun" / "owner-workspace"
    marker.parent.mkdir(parents=True)
    marker.write_text("owner\n", encoding="utf-8")
    assert config.is_owner_workspace() is True

    monkeypatch.setenv("PERUN_SHOW_HIDDEN_PROJECTS", "0")
    assert config.is_owner_workspace() is False

    monkeypatch.setenv("PERUN_SHOW_HIDDEN_PROJECTS", "1")
    marker.unlink()
    assert config.is_owner_workspace() is True


def test_the_hidden_control_project_is_still_the_orchestrator_target(control_repo, monkeypatch):  # noqa: ARG001
    """A listing rule must not break the orchestrator on an installed copy.

    The row stays registered (hidden), ``/api/health`` reports it, and a run
    without an explicit project still resolves to it.
    """
    from fastapi.testclient import TestClient

    from perun import config, server

    control.ensure()
    server.SETTINGS.auto_discover_on_start = False
    monkeypatch.setattr(config, "is_owner_workspace", lambda: False)

    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        health = client.get("/api/health").json()
        slug = health.get("control") or ""
        assert slug, health

        listed = client.get("/api/projects?include_hidden=true").json()
        assert slug not in {p["slug"] for p in listed["projects"]}

        started: dict[str, str] = {}

        def fake_start(project_ref, prompt, **kwargs):
            started["ref"] = project_ref
            return {"run_uid": "fake-run", "project_slug": project_ref,
                    "status": "queued"}

        monkeypatch.setattr(server.ORCH, "start_run", fake_start)
        r = client.post("/api/runs", json={"prompt": "hello"})

        assert r.status_code == 200
        assert started["ref"] == slug


def test_models_endpoint_is_structured(control_repo):  # noqa: ARG001
    from fastapi.testclient import TestClient

    from perun import server

    server.SETTINGS.auto_discover_on_start = False
    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        body = client.get("/api/models").json()
        assert "models" in body and "providers" in body and "count" in body
        for m in body["models"]:
            assert set(m) >= {"id", "provider", "name"}


def test_run_without_project_targets_control(control_repo, monkeypatch):  # noqa: ARG001
    from fastapi.testclient import TestClient

    from perun import server

    server.SETTINGS.auto_discover_on_start = False
    captured: dict = {}

    def fake_start(ref, prompt, **kw):  # noqa: ANN001, ANN003
        captured["ref"] = ref
        return {"run_uid": "runX", "status": "queued"}

    monkeypatch.setattr(server.ORCH, "start_run", fake_start)
    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        r = client.post("/api/runs", json={"prompt": "hello"})
        assert r.status_code == 200
    assert captured["ref"] == "perun"


def test_dashboard_shell_versions_assets_and_disables_heuristic_cache(control_repo):  # noqa: ARG001
    """A release must invalidate the browser's cached dashboard script.

    The chat-ordering fix shipped in 0.8.10 was invisible to clients whose
    browser had cached ``perun.js?v=0.7.47`` under heuristic freshness.  The
    shell now rewrites the query string to the running version and asks the
    browser to revalidate JS/CSS/HTML.
    """
    from fastapi.testclient import TestClient

    from perun import __version__, server

    server.SETTINGS.auto_discover_on_start = False
    with TestClient(server.app, base_url="http://127.0.0.1:8760") as client:
        page = client.get("/")
        assert page.status_code == 200
        assert f"perun.js?v={__version__}" in page.text
        assert "perun.js?v=0.7.47" not in page.text
        assert page.headers.get("cache-control") == "no-cache"

        script = client.get("/js/perun.js")
        assert script.status_code == 200
        assert script.headers.get("cache-control") == "no-cache"
