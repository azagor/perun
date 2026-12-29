"""HTTP API smoke tests via FastAPI's TestClient."""

from __future__ import annotations

import json
import sys

import pytest
from fastapi.testclient import TestClient

from perun import server


@pytest.fixture()
def client():
    from perun import server

    server.SETTINGS.auto_discover_on_start = False  # keep tests deterministic
    with TestClient(server.app, base_url="http://127.0.0.1:8760") as c:
        yield c


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "uptime" in body and "home" in body


def test_dashboard_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "PERUN" in r.text




def test_shutdown_endpoint_returns_ok(client, monkeypatch):
    """POST /api/shutdown is reachable and reports whether it could signal uvicorn.

    Regression: the endpoint must be registered *before* the StaticFiles mount
    at '/', otherwise StaticFiles catches POST /api/shutdown and returns 405.
    """
    from perun import config, server
    token = config.api_token() or ""
    r = client.post("/api/shutdown", headers={"X-Perun-Token": token})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "stopped" in body


def test_shutdown_endpoint_rejects_missing_token(client):
    """POST /api/shutdown is a state-changing endpoint and requires the local token."""
    # The autouse _api_token_header fixture injects the token by default, so we
    # must explicitly pass an empty value to test the missing-token path.
    r = client.post("/api/shutdown", headers={"X-Perun-Token": ""})
    assert r.status_code == 401


def test_shutdown_endpoint_reports_stopped_false(monkeypatch, client):
    """When request_shutdown cannot find a server, the endpoint reports stopped=False."""
    from perun import config, server
    monkeypatch.setattr(server, "request_shutdown", lambda: False)
    token = config.api_token() or ""
    r = client.post("/api/shutdown", headers={"X-Perun-Token": token})
    assert r.status_code == 200
    assert r.json()["stopped"] is False


def test_projects_crud(client):
    r = client.post("/api/projects", json={"name": "Demo", "path": r"C:\demo"})
    assert r.status_code == 200
    created = r.json()
    assert created["created"] is True
    slug = created["project"]["slug"]

    r = client.get("/api/projects")
    assert any(p["slug"] == slug for p in r.json()["projects"])

    r = client.patch(f"/api/projects/{slug}", json={"description": "hello"})
    assert r.json()["project"]["description"] == "hello"

    r = client.get(f"/api/projects/{slug}")
    assert r.status_code == 200
    assert r.json()["project"]["slug"] == slug

    r = client.delete(f"/api/projects/{slug}")
    assert r.json()["ok"] is True
    assert client.get(f"/api/projects/{slug}").status_code == 404


def test_project_requires_path(client):
    r = client.post("/api/projects", json={"name": "NoPath"})
    assert r.status_code == 400


def test_health_check(client):
    r = client.post("/api/health/check")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "fixes" in body
    assert isinstance(body["fixes"], list)
    # should have ensured both agents
    names = [f.get("name") for f in body["fixes"]]
    assert "perunchat_agent" in names
    assert "shared_agent" in names

    r = client.get("/api/health/check")
    assert r.status_code == 200


def test_memory_remember_and_search(client):
    r = client.post("/api/memory/remember",
                    json={"content": "the widget pipeline is deterministic"})
    assert r.json()["ok"] is True
    # duplicate is accepted but flagged
    r2 = client.post("/api/memory/remember",
                     json={"content": "the widget pipeline is deterministic"})
    assert r2.json()["duplicate"] is True

    # Exact-substring query keeps this test valid even without Ollama.
    r = client.post("/api/memory/search",
                    json={"query": "widget pipeline", "k": 5})
    assert r.status_code == 200
    results = r.json()["results"]
    assert any("widget" in x["content"] for x in results)


def test_memory_sensitive_rejected(client):
    r = client.post("/api/memory/remember",
                    json={"content": "api_key = 'abcdef0123456789abcdef'"})
    assert r.status_code == 400


def test_memory_remember_unknown_project_is_404(client):
    """A typo'd slug must not silently write a *global* fact."""
    r = client.post("/api/memory/remember",
                    json={"content": "should not be stored", "project": "no-such-project"})
    assert r.status_code == 404


def test_memory_prune_rejects_non_positive_keep(client):
    assert client.post("/api/memory/prune", json={"keep": 0}).status_code == 400
    assert client.post("/api/memory/prune", json={"keep": -5}).status_code == 400
    assert client.post("/api/memory/prune", json={"keep": "abc"}).status_code == 400


def test_memory_prune_keeps_positive_count(client):
    client.post("/api/memory/remember", json={"content": "prunable fact"})
    r = client.post("/api/memory/prune", json={"keep": 50, "min_age_days": 0})
    assert r.status_code == 200
    assert "removed_total" in r.json()


def test_memory_stats(client):
    r = client.get("/api/memory/stats")
    assert "facts_total" in r.json()["stats"]


def test_memory_reembed_endpoint(client):
    r = client.post("/api/memory/reembed", json={"limit": 8})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "facts_embedded" in body
    assert "chunks_embedded" in body


def test_memory_reembed_rejects_invalid_limit(client):
    assert client.post("/api/memory/reembed", json={"limit": 0}).status_code == 400
    assert client.post("/api/memory/reembed", json={"limit": -1}).status_code == 400
    assert client.post("/api/memory/reembed", json={"limit": "abc"}).status_code == 400


def test_memory_forget_and_supersede(client):
    r = client.post("/api/memory/remember",
                    json={"content": "api rule alpha", "kind": "rule"})
    assert r.json()["ok"] is True
    fact_id = r.json()["id"]

    # Supersede keeps the id.
    r = client.post(f"/api/memory/fact/{fact_id}/supersede",
                    json={"content": "api rule beta", "kind": "rule"})
    assert r.status_code == 200
    assert r.json()["ok"] is True

    r = client.post("/api/memory/search", json={"query": "api rule beta", "k": 5})
    assert any("beta" in x["content"] for x in r.json()["results"])

    # Touch and forget.
    assert client.post(f"/api/memory/fact/{fact_id}/touch").status_code == 200
    assert client.delete(f"/api/memory/fact/{fact_id}").json()["removed"] is True
    r = client.post("/api/memory/search", json={"query": "api rule beta", "k": 5})
    assert not any("beta" in x["content"] for x in r.json()["results"])


def test_memory_remember_with_valid_to(client):
    from datetime import datetime, timezone, timedelta
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    r = client.post("/api/memory/remember",
                    json={"content": "expired api rule", "kind": "rule", "valid_to": past})
    assert r.json()["ok"] is True
    r = client.post("/api/memory/search", json={"query": "expired api rule", "k": 5})
    assert not any("expired api rule" in x["content"] for x in r.json()["results"])


def test_reembed_thread_is_idle_under_pytest(monkeypatch):
    """The background re-embed thread must not start during tests."""
    from perun import server

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_reembed_thread_is_idle_under_pytest")
    stop = server._start_reembed_thread()
    assert stop is None


def test_memory_recent_and_stats_filtered_by_project(client, tmp_path):
    """Recent facts and stats endpoints accept a project slug query param."""
    target = tmp_path / "memproj"
    r = client.post("/api/projects", json={
        "method": "new", "name": "MemProj", "path": str(target), "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    # Global fact
    client.post("/api/memory/remember", json={"content": "global fact"})
    # Project fact
    client.post("/api/memory/remember", json={
        "content": "project fact", "scope": "project", "project": slug,
    })

    recent = client.get(f"/api/memory/recent?project={slug}&limit=40").json()
    assert any("project fact" in f["content"] for f in recent["facts"])
    assert not any("global fact" in f["content"] for f in recent["facts"])

    stats = client.get(f"/api/memory/stats?project={slug}").json()
    assert stats["stats"]["facts_project"] >= 1

    usage = client.get(f"/api/memory/usage?project={slug}").json()
    assert "usage" in usage
    assert "total_searches" in usage["usage"]


def test_settings_get_patch(client):
    r = client.get("/api/settings")
    assert r.json()["ok"] is True
    r = client.patch("/api/settings", json={"max_concurrent_runs": 5})
    assert r.json()["settings"]["max_concurrent_runs"] == 5
    assert client.get("/api/settings").json()["settings"]["max_concurrent_runs"] == 5


def test_hitl_secret_is_encrypted_when_password_available(client, tmp_path, monkeypatch):
    from perun import config, server

    config.CONFIG_PATH = tmp_path / "config.json"
    server.SETTINGS.perun_hitl_secret = ""
    r = client.patch("/api/settings", json={
        "perun_hitl_secret": "my-shared-secret",
        "perunchat_password": "test-password",
    })
    assert r.status_code == 200, r.text
    saved = json.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))
    assert saved["perun_hitl_secret"].startswith("enc:")


def test_proposal_approval_uses_configured_owner_name(client, tmp_path, monkeypatch):
    from perun import server

    monkeypatch.setattr(server.SETTINGS, "perun_owner_name", "Ada Lovelace")
    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["ada-bot"])
    target = tmp_path / "shared-ada"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedAda", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "ada-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "ada-bot",
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    assert r.status_code == 200, r.text
    prop_id = r.json()["proposal"]["id"]

    r = client.post(f"/api/projects/{slug}/proposals/{prop_id}/approve")
    assert r.status_code == 200, r.text
    assert r.json()["proposal"]["approved_by"] == "ada lovelace"


def test_dashboard_can_approve_own_proposal(client, tmp_path, monkeypatch):
    """A human operator may approve a proposal they created themselves."""
    from perun import action_proposals, registry, server

    monkeypatch.setattr(server.SETTINGS, "perun_owner_name", "Ada Lovelace")
    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["ada-bot"])
    target = tmp_path / "shared-self"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedSelf", "path": str(target),
        "bootstrap": False, "shared": True,
        "participants": [{"agent_id": "ada-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]
    project = registry.get_project(slug)
    proposal = action_proposals.create(
        project, "Ada Lovelace",
        {"intent": "self-approved", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
        owner="Ada Lovelace",
    )

    r = client.post(f"/api/projects/{slug}/proposals/{proposal['id']}/approve")
    assert r.status_code == 200, r.text
    assert r.json()["proposal"]["approved_by"] == "ada lovelace"


def test_proposal_api_rejects_read_only_requester(client, tmp_path, monkeypatch):
    from perun import server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["ro-bot"])
    target = tmp_path / "shared-ro"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedRO", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "ro-bot", "roles": ["ro"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "ro-bot",
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    assert r.status_code == 400
    assert "read-only" in r.json()["detail"]


def test_approve_and_execute_starts_a_background_run(client, tmp_path, monkeypatch):
    from perun import server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["run-bot"])
    target = tmp_path / "shared-run"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedRun", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "run-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "run-bot",
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    assert r.status_code == 200, r.text
    prop_id = r.json()["proposal"]["id"]

    calls = {}

    def fake_start(proposal_id, orchestrator_instance=None, on_complete=None):
        calls["proposal_id"] = proposal_id
        current = server.action_proposals.get(proposal_id)
        return {**current, "status": "executing"}

    monkeypatch.setattr(server.action_proposals, "start_execution", fake_start)
    r = client.post(f"/api/projects/{slug}/proposals/{prop_id}/approve-and-execute")

    assert r.status_code == 202, r.text
    assert calls["proposal_id"] == prop_id
    assert r.json()["proposal"]["status"] == "executing"
    assert r.json()["accepted"] is True


def test_create_proposal_policy_auto_approves_when_enabled(client, tmp_path, monkeypatch):
    from perun import server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["run-bot", "approver-bot"])
    target = tmp_path / "shared-auto"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedAuto", "path": str(target), "bootstrap": False,
        "shared": True,
        "participants": [
            {"agent_id": "run-bot", "roles": ["rw"]},
            {"agent_id": "approver-bot", "roles": ["rw"]},
        ],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.put(f"/api/projects/{slug}/shared", json={
        "shared": True, "policy_auto_approve": True, "participants": [
            {"agent_id": "run-bot", "roles": ["rw"]},
            {"agent_id": "approver-bot", "roles": ["rw"]},
        ], "external_deps": []
    })
    assert r.status_code == 200, r.text

    calls = []

    def fake_start(proposal_id, orchestrator_instance=None, on_complete=None):
        calls.append(proposal_id)
        current = server.action_proposals.get(proposal_id)
        return {**current, "status": "executing"}

    monkeypatch.setattr(server.action_proposals, "start_execution", fake_start)

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "run-bot",
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    assert r.status_code == 200, r.text
    prop_id = r.json()["proposal"]["id"]

    assert calls == [prop_id]
    proposal = server.action_proposals.get(prop_id)
    assert proposal["status"] == "approved"
    assert proposal["approved_by"] == "auto"


def test_create_proposal_returns_proposal_when_policy_auto_approve_fails(client, tmp_path, monkeypatch):
    from perun import server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["run-bot", "approver-bot"])
    target = tmp_path / "shared-auto-fail"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedAutoFail", "path": str(target), "bootstrap": False,
        "shared": True,
        "participants": [
            {"agent_id": "run-bot", "roles": ["rw"]},
            {"agent_id": "approver-bot", "roles": ["rw"]},
        ],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.put(f"/api/projects/{slug}/shared", json={
        "shared": True, "policy_auto_approve": True, "participants": [
            {"agent_id": "run-bot", "roles": ["rw"]},
            {"agent_id": "approver-bot", "roles": ["rw"]},
        ], "external_deps": []
    })
    assert r.status_code == 200, r.text

    def fake_start(proposal_id, orchestrator_instance=None, on_complete=None):
        raise RuntimeError("orchestrator unavailable")

    monkeypatch.setattr(server.action_proposals, "start_execution", fake_start)

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "run-bot",
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    assert r.status_code == 200, r.text
    prop_id = r.json()["proposal"]["id"]

    proposal = server.action_proposals.get(prop_id)
    assert proposal["status"] == "approved"
    assert proposal["approved_by"] == "auto"


def test_post_proposal_started_notifies_project_chat(client, tmp_path, monkeypatch):
    from perun import registry, server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["start-bot"])
    target = tmp_path / "shared-start"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedStart", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "start-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]
    project = registry.get_project(slug)

    monkeypatch.setattr(
        server.registry, "get_project_chat",
        lambda _pid: {"room_id": f"grp:perun:{slug}:chat"},
    )
    posted: list[tuple[str, str | None]] = []

    class FakeBridge:
        def post_to_room(self, room_id, text, content_type=None):
            posted.append((text, content_type))
        def _redact_internal_info(self, text, room_id):
            return text
        def start(self): pass
        def stop(self): pass

    monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", FakeBridge())

    proposal = {
        "id": "prop_start_1",
        "intent": "add logging",
        "targets": [str(target / "api.py")],
        "status": "approved",
    }
    server._post_proposal_started(project, proposal)

    assert len(posted) == 1
    assert "is now executing" in posted[0][0]
    assert "add logging" in posted[0][0]


def test_post_proposal_started_redacts_internal_info(client, tmp_path, monkeypatch):
    from perun import registry, server

    target = tmp_path / "shared-start-redact"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedStartRedact", "path": str(target), "bootstrap": False,
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]
    project = registry.get_project(slug)

    monkeypatch.setattr(
        server.registry, "get_project_chat",
        lambda _pid: {"room_id": f"grp:perun:{slug}:chat"},
    )
    posted: list[str] = []

    class FakeBridge:
        def post_to_room(self, room_id, text, content_type=None):
            posted.append(text)
        def _redact_internal_info(self, text, room_id):
            return text.replace("secret", "[redacted]")
        def start(self): pass
        def stop(self): pass

    monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", FakeBridge())

    proposal = {
        "id": "prop_start_2",
        "intent": "touch secret.txt",
        "targets": ["secret.txt"],
        "status": "approved",
    }
    server._post_proposal_started(project, proposal)

    assert len(posted) == 1
    assert "[redacted].txt" in posted[0]


def test_post_proposal_rejected_notifies_project_chat(client, tmp_path, monkeypatch):
    from perun import registry, server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["reject-bot"])
    target = tmp_path / "shared-reject"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedReject", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "reject-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "reject-bot",
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    prop_id = r.json()["proposal"]["id"]

    posted: list[str] = []

    class FakeBridge:
        def post_to_room(self, room_id, text, content_type=None):
            posted.append(text)
        def _redact_internal_info(self, text, room_id):
            return text
        def start(self): pass
        def stop(self): pass

    monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", FakeBridge())
    monkeypatch.setattr(
        server.registry, "get_project_chat",
        lambda _pid: {"room_id": f"grp:perun:{slug}:chat"},
    )

    r = client.post(f"/api/projects/{slug}/proposals/{prop_id}/reject", json={"reason": "not now"})
    assert r.status_code == 200, r.text

    assert any("rejected" in p and "not now" in p for p in posted)


def test_post_proposal_digest_redacts_paths_and_remains_json(client, tmp_path, monkeypatch):
    from perun import registry, server
    from perun.perunchat_bridge import PerunChatBridge

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["digest-bot"])
    target = tmp_path / "shared-digest"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedDigest", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "digest-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]
    project = registry.get_project(slug)

    proposal = {
        "id": "prop_digest_1",
        "project_id": project["id"],
        "action_type": "create",
        "status": "executed",
        "targets": [str(target / "api.py")],
        "intent": "add logging",
        "result": f"Wrote to {target / 'api.py'} and C:\\Users\\secret.txt",
    }

    monkeypatch.setattr(
        server.registry, "get_project_chat",
        lambda _pid: {"room_id": f"grp:perun:{slug}:chat"},
    )
    posted: list[str] = []

    class FakeBridge:
        def post_to_room(self, room_id, text, content_type=None):
            posted.append(text)

        def start(self):
            pass

        def stop(self):
            pass

        # The real redaction, bound to this stub. This test exists to prove the
        # digest carries no local path or credential, so a no-op redactor would
        # assert nothing, and the previous version -- patching whatever bridge
        # happened to be attached -- quietly passed only on a machine where a
        # live PerunChat bridge was attached to this process.
        _redact_internal_info = PerunChatBridge._redact_internal_info

    monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", FakeBridge())

    server._post_proposal_digest(project, proposal)

    assert len(posted) == 1
    digest = json.loads(posted[0])
    assert digest["type"] == "state_digest"
    assert "[redacted]" in digest["targets"][0]
    assert "[redacted]" in digest["notes"]


def test_retry_proposal_creates_new_pending(client, tmp_path, monkeypatch):
    from perun import server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["retry-bot"])
    target = tmp_path / "shared-retry"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedRetry", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "retry-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "retry-bot",
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    prop_id = r.json()["proposal"]["id"]
    client.post(f"/api/projects/{slug}/proposals/{prop_id}/reject", json={"reason": "no time"})

    r = client.post(f"/api/projects/{slug}/proposals/{prop_id}/retry")
    assert r.status_code == 200, r.text
    new = r.json()["proposal"]
    assert new["id"] != prop_id
    assert new["status"] == "pending"
    assert new["details"]["retry_of"] == prop_id


def test_delete_proposal_removes_it(client, tmp_path, monkeypatch):
    from perun import server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["del-bot"])
    target = tmp_path / "shared-del"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedDel", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "del-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "del-bot",
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    prop_id = r.json()["proposal"]["id"]

    r = client.delete(f"/api/projects/{slug}/proposals/{prop_id}")
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] is True
    assert client.get(f"/api/projects/{slug}/proposals").json()["proposals"] == []


def _mcp_servers(cfg):
    """The server map of a config, whichever ``mcp`` shape it uses."""
    mcp = cfg.get("mcp") or {}
    servers = mcp.get("servers")
    if isinstance(servers, dict):
        return servers
    return {k: v for k, v in mcp.items() if k not in ("servers", "timeout")}


def test_shared_project_registers_guard_mcp(client, tmp_path, monkeypatch):
    """Enabling/disabling shared mode mirrors the perun-guard MCP entry in opencode.json."""
    from perun import config as _config, server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["ada-bot"])
    target = tmp_path / "shared-guard"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedGuard", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "ada-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    expected_guard = {
        "type": "local",
        "command": [sys.executable, "-m", "perun.guard_mcp"],
        "enabled": True,
        "environment": {"PERUN_HOME": str(_config.HOME),
                        "PERUN_PROJECT_PATH": "."},
    }
    expected_proposals = {
        "type": "local",
        "command": [sys.executable, "-m", "perun.proposals_mcp"],
        "enabled": True,
        "environment": {"PERUN_HOME": str(_config.HOME),
                        "PERUN_PROJECT_PATH": "."},
    }

    from perun import mcp_servers
    style = mcp_servers.mcp_style()
    expected_guard = mcp_servers.entry_for_style(expected_guard, style)
    expected_proposals = mcp_servers.entry_for_style(expected_proposals, style)

    cfg_path = target / "opencode.json"
    assert cfg_path.exists()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "perun-guard" in _mcp_servers(cfg)
    assert _mcp_servers(cfg)["perun-guard"] == expected_guard

    # Remove the guard entry manually to simulate a stale opencode.json, then
    # call the manual sync endpoint; it should restore the shared MCP servers.
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    servers = _mcp_servers(cfg)
    for key in ("perun-guard", "perun-proposals"):
        servers.pop(key, None)
    if isinstance((cfg.get("mcp") or {}).get("servers"), dict):
        cfg["mcp"]["servers"] = servers
    else:
        cfg["mcp"] = servers
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    r = client.post(f"/api/projects/{slug}/shared/sync")
    assert r.status_code == 200, r.text
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "perun-guard" in _mcp_servers(cfg)
    assert "perun-proposals" in _mcp_servers(cfg)
    assert _mcp_servers(cfg)["perun-guard"] == expected_guard
    assert _mcp_servers(cfg)["perun-proposals"] == expected_proposals

    # Disabling shared mode removes the guard entry.
    r = client.put(f"/api/projects/{slug}/shared", json={
        "shared": False, "participants": [], "external_deps": []
    })
    assert r.status_code == 200, r.text
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "perun-guard" not in _mcp_servers(cfg)


def test_shared_config_status_hint(client, tmp_path, monkeypatch):
    """The Shared tab gets a stale-config hint when PERUN_PROJECT_PATH is missing."""
    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["ada-bot"])
    target = tmp_path / "shared-status"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedStatus", "path": str(target),
        "bootstrap": False, "shared": True,
        "participants": [{"agent_id": "ada-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.get(f"/api/projects/{slug}/shared")
    assert r.status_code == 200, r.text
    assert r.json()["shared_config"]["stale"] is False

    cfg_path = target / "opencode.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    _mcp_servers(cfg)["perun-proposals"]["environment"].pop("PERUN_PROJECT_PATH", None)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    r = client.get(f"/api/projects/{slug}/shared")
    assert r.status_code == 200, r.text
    status = r.json()["shared_config"]
    assert status["stale"] is True
    assert "perun-proposals.PERUN_PROJECT_PATH" in status["missing"]


def test_health_check_repairs_stale_shared_config(client, tmp_path, monkeypatch):
    """The dashboard Health check & fix action repairs shared MCP configs."""
    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["ada-bot"])
    target = tmp_path / "health-shared"
    r = client.post("/api/projects", json={
        "method": "new", "name": "HealthShared", "path": str(target),
        "bootstrap": False, "shared": True,
        "participants": [{"agent_id": "ada-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    cfg_path = target / "opencode.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    _mcp_servers(cfg)["perun-proposals"]["environment"].pop("PERUN_PROJECT_PATH", None)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    r = client.post("/api/health/check")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert any(f.get("name") == "shared_mcp_config"
               and f.get("project") == slug for f in body["fixes"])
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert _mcp_servers(cfg)["perun-proposals"]["environment"]["PERUN_PROJECT_PATH"] == "."


def test_global_instruction_file_apis(client, tmp_path, monkeypatch):
    from perun import config, orchestrator

    monkeypatch.setattr(config, "INSTRUCTIONS_DIR", tmp_path)
    r = client.post("/api/instructions", json={
        "filename": "guidance.md",
        "name": "Code search guidance",
        "scope": "all_projects",
        "body": "Use ast-grep first.",
    })
    assert r.status_code == 200
    assert r.json()["filename"] == "guidance.md"
    files = client.get("/api/instructions").json()["instructions"]
    assert any(f["filename"] == "guidance.md" and f["enabled"] for f in files)
    detail = client.get("/api/instructions/guidance.md").json()
    assert detail["body"].strip() == "Use ast-grep first."
    r = client.patch("/api/instructions/guidance.md/toggle", json={"enabled": False})
    assert r.json()["enabled"] is False
    client.delete("/api/instructions/guidance.md")
    files_after = client.get("/api/instructions").json()["instructions"]
    assert not any(f["filename"] == "guidance.md" for f in files_after)


def test_global_instruction_get_endpoints_do_not_seed_files(client, tmp_path, monkeypatch):
    """GET /api/instructions must not create files in an empty instructions dir."""
    from perun import config

    fresh = tmp_path / "empty_global"
    fresh.mkdir()
    monkeypatch.setattr(config, "INSTRUCTIONS_DIR", fresh)
    r = client.get("/api/instructions")
    assert r.status_code == 200
    assert r.json()["instructions"] == []
    assert not any(f.suffix.lower() == ".md" for f in fresh.iterdir())


def test_project_instruction_get_endpoints_do_not_seed_files(client, tmp_path):
    """GET /api/projects/{slug}/instructions must not create files."""
    from perun import orchestrator

    target = tmp_path / "no_seed"
    r = client.post("/api/projects", json={
        "method": "new", "name": "NoSeed", "path": str(target), "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]
    r = client.get(f"/api/projects/{slug}/instructions")
    assert r.status_code == 200
    assert r.json()["instructions"] == ""
    instr_dir = target / orchestrator.PROJECT_INSTRUCTIONS_DIR
    assert not instr_dir.exists() or not any(f.suffix.lower() == ".md" for f in instr_dir.iterdir())


def test_project_instruction_files_listing_does_not_create_dir(client, tmp_path):
    """GET .../instruction-files is read-only and must not mkdir .perun/instructions."""
    from perun import orchestrator

    target = tmp_path / "listing"
    target.mkdir()
    r = client.post("/api/projects", json={
        "method": "existing", "name": "Listing", "path": str(target),
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]
    instr_dir = target / orchestrator.PROJECT_INSTRUCTIONS_DIR
    assert not instr_dir.exists()
    r = client.get(f"/api/projects/{slug}/instruction-files")
    assert r.status_code == 200
    assert r.json()["files"] == []
    assert not instr_dir.exists()


def test_instructions_dir_endpoint_is_read_only(client, tmp_path, monkeypatch):
    """GET /api/instructions/dir returns the path without creating it."""
    from perun import config

    fresh = tmp_path / "fresh_instr"
    monkeypatch.setattr(config, "INSTRUCTIONS_DIR", fresh)
    r = client.get("/api/instructions/dir")
    assert r.status_code == 200
    assert r.json()["dir"] == str(fresh)
    assert not fresh.exists()


def test_project_instruction_delete_missing_returns_404(client, tmp_path):
    r = client.post("/api/projects", json={
        "method": "new", "name": "DelMissing", "path": str(tmp_path / "dm"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]
    assert client.delete(f"/api/projects/{slug}/instruction-files/missing.md").status_code == 404


def test_model_agent_save_writes_opencode_config(client, tmp_path):
    """Saving a model/agent override also lands in the project's opencode.json,
    so an OpenCode TUI launched from the card honors it."""
    target = tmp_path / "cfgsync"
    r = client.post("/api/projects", json={
        "method": "new", "name": "CfgSync", "path": str(target),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    # Set the override -> opencode.json is created with model/default_agent.
    r = client.patch(f"/api/projects/{slug}", json={
        "model": "anthropic/claude-sonnet-4-5", "agent": "plan",
    })
    assert r.status_code == 200, r.text
    assert r.json()["opencode_config"]["action"] == "created"
    cfg = json.loads((target / "opencode.json").read_text(encoding="utf-8"))
    assert cfg["model"] == "anthropic/claude-sonnet-4-5"
    assert cfg["default_agent"] == "plan"

    # An unrelated PATCH must not touch the config file. An empty mcp block
    # is not a Perun-managed key, so it stays as the user wrote it.
    (target / "opencode.json").write_text(
        json.dumps({"model": "keep/me", "mcp": {}}), encoding="utf-8")
    r = client.patch(f"/api/projects/{slug}", json={"description": "hi"})
    assert r.status_code == 200, r.text
    assert r.json()["opencode_config"]["action"] == "skipped"
    cfg = json.loads((target / "opencode.json").read_text(encoding="utf-8"))
    assert cfg["model"] == "keep/me" and "default_agent" not in cfg

    # Clearing the override removes the keys but preserves other entries.
    r = client.patch(f"/api/projects/{slug}", json={"model": "", "agent": ""})
    assert r.status_code == 200, r.text
    assert r.json()["opencode_config"]["action"] == "updated"
    cfg = json.loads((target / "opencode.json").read_text(encoding="utf-8"))
    assert "model" not in cfg and "default_agent" not in cfg
    # A stray empty mcp block was written earlier; it is now removed by the
    # empty-container cleanup in sync_opencode_config.
    assert "mcp" not in cfg


def test_model_agent_save_preserves_existing_opencode_jsonc(client, tmp_path):
    """A pre-existing opencode.json (with other keys) keeps them on save."""
    target = tmp_path / "cfgmerge"
    (tmp_path / "cfgmerge").mkdir()
    (target / "opencode.json").write_text(json.dumps({
        "mcp": {"perun": {"type": "local", "command": ["python", "m.py"]}},
    }), encoding="utf-8")
    r = client.post("/api/projects", json={
        "method": "existing", "name": "CfgMerge", "path": str(target),
        "model": "openai/gpt-5",
    })
    slug = r.json()["project"]["slug"]
    cfg = json.loads((target / "opencode.json").read_text(encoding="utf-8"))
    assert cfg["model"] == "openai/gpt-5"
    assert "perun" in cfg["mcp"]


def test_model_agent_save_skips_jsonc_with_comments(client, tmp_path):
    """A commented opencode.jsonc is left untouched so comments are not lost."""
    target = tmp_path / "cfgjsonc"
    target.mkdir()
    (target / "opencode.jsonc").write_text(
        '{\n  // keep me\n  "mcp": {}\n}\n', encoding="utf-8")
    r = client.post("/api/projects", json={
        "method": "existing", "name": "CfgJsonC", "path": str(target),
    })
    slug = r.json()["project"]["slug"]
    r = client.patch(f"/api/projects/{slug}", json={"model": "x/y"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["opencode_config"]["action"] == "skipped"
    assert "warning" in body["opencode_config"]
    assert "// keep me" in (target / "opencode.jsonc").read_text(encoding="utf-8")




def test_model_agent_save_reports_unparseable_config(client, tmp_path):
    """A broken opencode.json is reported, not overwritten."""
    target = tmp_path / "cfgbroken"
    target.mkdir()
    (target / "opencode.json").write_text("not json", encoding="utf-8")
    r = client.post("/api/projects", json={
        "method": "existing", "name": "CfgBroken", "path": str(target),
    })
    slug = r.json()["project"]["slug"]
    r = client.patch(f"/api/projects/{slug}", json={"model": "x/y"})
    assert r.status_code == 200, r.text
    assert r.json()["opencode_config"]["action"] == "error"
    assert "warning" in r.json()["opencode_config"]
    assert (target / "opencode.json").read_text(encoding="utf-8") == "not json"


def test_agent_models_save_writes_opencode_config(client, tmp_path):
    """Per-agent default models are mirrored to the project's opencode.json."""
    target = tmp_path / "agentmodels"
    r = client.post("/api/projects", json={
        "method": "new", "name": "AgentModels", "path": str(target),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    r = client.patch(f"/api/projects/{slug}", json={
        "agent_models": {"plan": "provider/plan-v", "build": "provider/build-v"},
    })
    assert r.status_code == 200, r.text
    assert r.json()["opencode_config"]["action"] == "created"
    cfg = json.loads((target / "opencode.json").read_text(encoding="utf-8"))
    assert cfg["agent"]["plan"]["model"] == "provider/plan-v"
    assert cfg["agent"]["build"]["model"] == "provider/build-v"

    # Updating one model leaves the other intact.
    r = client.patch(f"/api/projects/{slug}", json={
        "agent_models": {"plan": "provider/plan-v2"},
    })
    assert r.status_code == 200, r.text
    cfg = json.loads((target / "opencode.json").read_text(encoding="utf-8"))
    assert cfg["agent"]["plan"]["model"] == "provider/plan-v2"
    assert cfg["agent"]["build"]["model"] == "provider/build-v"

    # Clearing per-agent defaults removes the agent block.
    r = client.patch(f"/api/projects/{slug}", json={"agent_models": {}})
    assert r.status_code == 200, r.text
    cfg = json.loads((target / "opencode.json").read_text(encoding="utf-8"))
    assert "agent" not in cfg


def test_agent_models_save_preserves_unrelated_opencode_config(client, tmp_path):
    """Only the managed ``agent.*.model`` keys are touched."""
    target = tmp_path / "agentpreserve"
    target.mkdir()
    (target / "opencode.json").write_text(json.dumps({
        "agent": {"general": {"model": "keep/general"}, "plan": {"foo": "bar"}},
        "mcp": {"perun": {"type": "local"}},
    }), encoding="utf-8")
    r = client.post("/api/projects", json={
        "method": "existing", "name": "AgentPreserve", "path": str(target),
        "model": "keep/me",
    })
    slug = r.json()["project"]["slug"]

    r = client.patch(f"/api/projects/{slug}", json={
        "agent_models": {"plan": "provider/plan-v"},
    })
    assert r.status_code == 200, r.text
    cfg = json.loads((target / "opencode.json").read_text(encoding="utf-8"))
    assert cfg["model"] == "keep/me"
    assert cfg["agent"]["general"]["model"] == "keep/general"
    assert cfg["agent"]["plan"]["model"] == "provider/plan-v"
    assert cfg["agent"]["plan"]["foo"] == "bar"
    assert "perun" in cfg["mcp"]


def test_agent_models_invalid_payload_returns_warning(client, tmp_path):
    """A malformed ``agent_models`` value is rejected with a warning, leaving the map unchanged."""
    target = tmp_path / "agentbad"
    target.mkdir()
    r = client.post("/api/projects", json={
        "method": "existing", "name": "AgentBad", "path": str(target),
        "agent_models": {"plan": "provider/plan-v"},
    })
    slug = r.json()["project"]["slug"]

    r = client.patch(f"/api/projects/{slug}", json={"agent_models": "not-json"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "warning" in body
    assert "not valid JSON" in body["warning"]
    assert body["project"]["agent_models"] == {"plan": "provider/plan-v"}


def test_settings_patch_coerces_and_validates(client):
    from perun import server

    server.SETTINGS.telegram_token = "secret-token"
    r = client.patch("/api/settings", json={
        "max_concurrent_runs": "7",
        "run_timeout": "3600",
        "port": 9000,
        "auto_discover_on_start": "false",
        "telegram_allowed_chats": "123, 456",
    })
    assert r.status_code == 200, r.text
    s = r.json()["settings"]
    assert s["max_concurrent_runs"] == 7
    assert s["run_timeout"] == 3600
    assert s["port"] == 9000
    assert s["auto_discover_on_start"] is False
    assert s["telegram_allowed_chats"] == ["123", "456"]
    # Token must never be echoed.
    assert s["telegram_token"] == ""
    assert s["telegram_token_set"] is True

    bad = client.patch("/api/settings", json={"max_concurrent_runs": "lots"})
    assert bad.status_code == 400
    bad2 = client.patch("/api/settings", json={"port": 70000})
    assert bad2.status_code == 400


def test_update_notes_report_the_installed_release(client):
    from perun import release_notes

    body = client.get("/api/update/notes").json()

    notes = body["notes"]
    assert notes["version"] == release_notes._normalized(release_notes.__version__)
    assert notes["source"] in ("bundled", "changelog")
    assert notes["body"]


def test_update_notes_for_an_unknown_version_are_empty(client):
    body = client.get("/api/update/notes?version=9.9.9").json()

    notes = body["notes"]
    assert notes["version"] == "9.9.9"
    assert notes["source"] == "unavailable"
    assert notes["body"] == ""


def test_a_rejected_settings_patch_applies_nothing(client):
    """Validate the whole payload first: the live object must not change."""
    from perun import server

    before = server.SETTINGS.default_model
    r = client.patch("/api/settings", json={
        "default_model": "opencode/big-pickle",
        "max_concurrent_runs": "lots",          # invalid -> 400
    })
    assert r.status_code == 400
    assert server.SETTINGS.default_model == before


def test_a_rejected_settings_patch_does_not_encrypt_a_secret_in_place(client):
    """The in-place re-encryption is staged too, not applied before validation."""
    from perun import server

    server.SETTINGS.perunchat_api_key = "plain-key"
    try:
        r = client.patch("/api/settings", json={
            "perunchat_password": "test-password",
            "max_concurrent_runs": "lots",              # invalid -> 400
        })
        assert r.status_code == 400
        assert server.SETTINGS.perunchat_api_key == "plain-key"
    finally:
        server.SETTINGS.perunchat_api_key = ""


def test_settings_patch_rejects_bad_types_and_leaks_no_token(client):
    from perun import server

    server.SETTINGS.telegram_token = "another-secret"
    r = client.patch("/api/settings", json={"max_concurrent_runs": 999})
    assert r.status_code == 200
    assert r.json()["settings"]["telegram_token"] == ""


def test_start_run_validation(client, monkeypatch):
    fake_runs: dict = {}

    def fake_start(ref, prompt, **kw):  # noqa: ANN001, ANN003
        if ref == "ghost":
            raise ValueError(f"no such project: {ref}")
        fake_runs["ref"] = ref
        fake_runs["prompt"] = prompt
        return {"run_uid": "runX", "status": "queued"}

    from perun import server

    monkeypatch.setattr(server.ORCH, "start_run", fake_start)
    # A missing project targets the control plane.
    r = client.post("/api/runs", json={"prompt": "hi"})
    assert r.status_code == 200
    assert fake_runs["ref"] == "perun"
    # An unknown project is an error.
    r = client.post("/api/runs", json={"project": "ghost", "prompt": "hi"})
    assert r.status_code == 400
    # A missing prompt is no longer an error — the orchestrator supplies a
    # default starter prompt so the session is opened in the project's scope.
    r = client.post("/api/runs", json={"project": "perun"})
    assert r.status_code == 200
    assert fake_runs["ref"] == "perun"


def test_start_project_session_endpoint(client, monkeypatch):
    captured: dict = {}

    def fake_start(ref, prompt, **kw):  # noqa: ANN001, ANN003
        if ref == "ghost":
            raise ValueError(f"no such project: {ref}")
        captured["ref"] = ref
        captured["prompt"] = prompt
        return {"run_uid": "runS", "status": "queued"}

    from perun import server

    monkeypatch.setattr(server.ORCH, "start_run", fake_start)
    r = client.post("/api/projects/perun/session", json={})
    assert r.status_code == 200
    assert r.json()["run"]["run_uid"] == "runS"
    assert captured["ref"] == "perun"
    # Custom prompt still works.
    r = client.post("/api/projects/perun/session", json={"prompt": "custom"})
    assert r.status_code == 200
    assert captured["prompt"] == "custom"
    # Unknown project returns 404 from the route guard before start_run.
    assert client.post("/api/projects/ghost/session", json={}).status_code == 404


def test_agents_endpoint(client, monkeypatch):
    from perun import agents, server

    monkeypatch.setattr(agents, "list_agents", lambda: [
        {"id": "build", "name": "Build", "mode": "primary", "description": "x"},
    ])
    # Reset the endpoint's cache so the stub is used.
    server._AGENTS_CACHE["data"] = None
    r = client.get("/api/agents")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert any(a["id"] == "build" for a in body["agents"])


def test_activity_endpoint(client):
    r = client.get("/api/activity")
    assert r.json()["ok"] is True


def test_runs_list(client):
    r = client.get("/api/runs")
    assert r.json()["ok"] is True


def test_404_for_unknown_run(client):
    assert client.get("/api/runs/nope").status_code == 404


def test_active_runs_endpoint(client):
    """The FX endpoint maps active runs to projects and isn't shadowed by
    the ``/api/runs/{run_uid}`` path parameter."""
    from perun import registry

    p = registry.add_project("Active", r"C:\active")
    body = client.get("/api/runs/active").json()
    assert body["ok"] and body["runs"] == [] and body["projects"] == []
    assert set(body) >= {"runs", "live", "projects", "count"}

    registry.create_run("run-active", p["id"], "do work", model="m", agent="a")
    registry.update_run("run-active", status="running")
    body = client.get("/api/runs/active").json()
    assert [r["run_uid"] for r in body["runs"]] == ["run-active"]
    assert body["projects"] == ["active"]
    assert body["runs"][0]["project_slug"] == "active"
    assert body["runs"][0]["project_name"] == "Active"

    registry.update_run("run-active", status="done")
    assert client.get("/api/runs/active").json()["runs"] == []
    # Still a 404 for a genuinely unknown run — proof the order is right.
    assert client.get("/api/runs/nope").status_code == 404


# --------------------------------------------------------------------------- #
# Project wizard + git + filesystem
# --------------------------------------------------------------------------- #
def test_wizard_create_new_project_with_git(client, tmp_path):
    from perun import git

    target = tmp_path / "wizproj"
    r = client.post("/api/projects", json={
        "method": "new", "name": "Wizard", "path": str(target),
        "bootstrap": True, "git_init": True, "git_branch": "main",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] is True
    slug = body["project"]["slug"]
    assert (target / "opencode.json").is_file()
    if git.available():
        assert body["git"]["repo"] is True
        # commit via the API
        (target / "file.txt").write_text("hi", encoding="utf-8")
        c = client.post(f"/api/projects/{slug}/git/commit", json={"message": "add file"})
        assert c.status_code == 200
        assert c.json()["committed"] is True
        log = client.get(f"/api/projects/{slug}/git/log")
        assert log.json()["commits"]


def test_fs_list_and_mkdir(client, tmp_path):
    r = client.get("/api/fs/list", params={"path": str(tmp_path)})
    assert r.status_code == 200
    assert r.json()["path"]

    made = tmp_path / "made"
    r = client.post("/api/fs/mkdir", json={"path": str(made)})
    assert r.json()["created"] is True
    assert made.is_dir()

    r = client.get("/api/fs/list", params={"path": str(tmp_path / "missing")})
    assert r.status_code == 400


def test_git_remote_invalid_is_rejected(client, tmp_path):
    from perun import git

    r = client.post("/api/projects", json={
        "method": "new", "name": "GitRemote", "path": str(tmp_path / "gr"),
        "bootstrap": False, "git_init": True,
    })
    slug = r.json()["project"]["slug"]
    bad = client.post(f"/api/projects/{slug}/git/remote", json={"url": "-flag"})
    assert bad.status_code == 400
    if git.available():
        ok = client.post(f"/api/projects/{slug}/git/remote",
                         json={"url": "https://example.com/a/b.git", "branch": "main"})
        assert ok.status_code == 200
        assert ok.json()["git"]["has_remote"] is True


def test_models_endpoint_shape(client):
    r = client.get("/api/models")
    assert r.status_code == 200
    assert "models" in r.json()


def test_providers_endpoint(client, monkeypatch):
    """GET /api/providers proxies OpenCode auth list with connection status."""
    monkeypatch.setattr(
        server.providers, "list_providers",
        lambda refresh=False: {
            "ok": True,
            "providers": [
                {"id": "opencode-go", "name": "OpenCode Go", "connected": True,
                 "status": "connected", "connections": [{"type": "credential", "label": "API key"}]},
                {"id": "ollama-cloud", "name": "Ollama Cloud", "connected": False,
                 "status": "not_connected", "connections": []},
            ],
            "count": 2,
            "error": None,
        })
    r = client.get("/api/providers")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["count"] == 2
    assert body["providers"][0]["connected"] is True
    assert body["providers"][1]["connected"] is False


def test_provider_logout_endpoint(client, monkeypatch):
    """POST /api/providers/{id}/logout shells out to opencode auth logout."""
    monkeypatch.setattr(
        server.providers, "logout_provider",
        lambda pid: {"ok": True, "error": None})
    r = client.post("/api/providers/opencode-go/logout")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_provider_logout_endpoint_returns_400_on_invalid_id(client, monkeypatch):
    """Invalid provider IDs are rejected with HTTP 400."""
    monkeypatch.setattr(
        server.providers, "logout_provider",
        lambda pid: {"ok": False, "error": f"invalid provider id: {pid!r}"})
    r = client.post("/api/providers/bad id!/logout")
    assert r.status_code == 400
    assert "invalid provider id" in r.json()["detail"]


def test_provider_connect_endpoint(client, monkeypatch):
    """POST /api/providers/{id}/connect writes a provider entry."""
    monkeypatch.setattr(
        server.providers, "connect_provider",
        lambda pid, payload: {"ok": True, "provider_id": pid, "reloaded": True, "path": "/tmp/opencode.json"})
    r = client.post("/api/providers/openai/connect", json={"api_key": "sk-test"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["provider_id"] == "openai"


def test_provider_disconnect_endpoint(client, monkeypatch):
    """POST /api/providers/{id}/disconnect removes config and optionally logs out."""
    monkeypatch.setattr(
        server.providers, "disconnect_provider",
        lambda pid: {"ok": True, "logout": {"ok": True}, "config": {"removed": True}})
    r = client.post("/api/providers/openai/disconnect")
    assert r.status_code == 200
    assert r.json()["ok"] is True


# --------------------------------------------------------------------------- #
# Project instructions + manifest
# --------------------------------------------------------------------------- #
def test_project_instructions_roundtrip(client, tmp_path):
    r = client.post("/api/projects", json={
        "method": "new", "name": "Instr", "path": str(tmp_path / "instr"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    assert client.get(f"/api/projects/{slug}/instructions").json()["instructions"] == ""

    r = client.put(f"/api/projects/{slug}/instructions",
                   json={"instructions": "Always run tests."})
    assert r.status_code == 200
    assert r.json()["instructions"] == "Always run tests."
    assert r.json()["filename"] == "default.md"

    assert client.get(f"/api/projects/{slug}/instructions").json()["instructions"] \
        == "Always run tests."
    # The file lives under .perun/instructions/default.md.
    target = tmp_path / "instr" / ".perun" / "instructions" / "default.md"
    assert target.is_file()
    assert "Always run tests." in target.read_text(encoding="utf-8")


def test_project_instruction_files_crud(client, tmp_path):
    r = client.post("/api/projects", json={
        "method": "new", "name": "InstrFiles", "path": str(tmp_path / "if"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    # Empty list initially.
    assert client.get(f"/api/projects/{slug}/instruction-files").json()["files"] == []

    # Create two files.
    r = client.post(f"/api/projects/{slug}/instruction-files/alpha.md", json={
        "name": "Alpha", "body": "ALPHA RULE", "enabled": True,
    })
    assert r.status_code == 200
    assert r.json()["filename"] == "alpha.md"

    client.post(f"/api/projects/{slug}/instruction-files/beta.md", json={
        "name": "Beta", "body": "BETA RULE", "enabled": True,
    })

    # List returns sorted files.
    files = client.get(f"/api/projects/{slug}/instruction-files").json()["files"]
    assert [f["filename"] for f in files] == ["alpha.md", "beta.md"]

    # Read single file.
    detail = client.get(f"/api/projects/{slug}/instruction-files/alpha.md").json()
    assert detail["body"].strip() == "ALPHA RULE"
    assert detail["enabled"] is True

    # Toggle off.
    r = client.patch(f"/api/projects/{slug}/instruction-files/alpha.md/toggle",
                     json={"enabled": False})
    assert r.json()["enabled"] is False
    assert client.get(f"/api/projects/{slug}/instruction-files/alpha.md").json()["enabled"] is False

    # Delete.
    assert client.delete(f"/api/projects/{slug}/instruction-files/beta.md").status_code == 200
    files = client.get(f"/api/projects/{slug}/instruction-files").json()["files"]
    assert [f["filename"] for f in files] == ["alpha.md"]


def test_project_instruction_files_path_traversal(client, tmp_path):
    from urllib.parse import quote

    r = client.post("/api/projects", json={
        "method": "new", "name": "Traverse", "path": str(tmp_path / "tr"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    for bad in ["../escape.md", "a/../b.md", "\\windows.md", ""]:
        encoded = quote(bad, safe="")
        path = f"/api/projects/{slug}/instruction-files/{encoded}"
        res = client.post(path, json={"body": "x"})
        assert res.status_code in (400, 404, 405), f"{bad}: {res.status_code}"

    # A filename containing a path separator does not match the single-segment route.
    res = client.post(f"/api/projects/{slug}/instruction-files/sub/file.md", json={"body": "x"})
    assert res.status_code in (404, 405)


def test_project_instruction_filename_length_and_nul_rejected(client, tmp_path):
    """A 10 000-char or NUL-bearing name must be a 400, not a filesystem 500."""
    from urllib.parse import quote

    r = client.post("/api/projects", json={
        "method": "new", "name": "LongName", "path": str(tmp_path / "ln"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    too_long = "a" * 10_000 + ".md"
    res = client.post(
        f"/api/projects/{slug}/instruction-files/{too_long}", json={"body": "x"})
    assert res.status_code == 400

    with_nul = quote("bad\x00name.md", safe="")
    res = client.post(
        f"/api/projects/{slug}/instruction-files/{with_nul}", json={"body": "x"})
    assert res.status_code == 400


def test_manifest_export_and_read(client, tmp_path):
    target = tmp_path / "manifestproj"
    r = client.post("/api/projects", json={
        "method": "new", "name": "Manifest", "path": str(target), "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]
    (target / "README.md").write_text("# Manifest\n", encoding="utf-8")

    # Export writes perun.md from registry state.
    r = client.post(f"/api/projects/{slug}/manifest/export")
    assert r.status_code == 200, r.text
    assert (target / "perun.md").is_file()

    # Live read reports the manifest.
    r = client.get(f"/api/projects/{slug}/manifest")
    assert r.status_code == 200
    body = r.json()["manifest"]
    assert body["found"] is True
    assert body["data"]["name"] == "Manifest"

    # Exporting twice is a conflict (manifest already exists).
    assert client.post(f"/api/projects/{slug}/manifest/export").status_code == 409


def test_manifest_put_content_updates_registry(client, tmp_path):
    target = tmp_path / "manput"
    r = client.post("/api/projects", json={
        "method": "new", "name": "Before", "path": str(target), "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    content = ("---\nversion: 1\nname: After\ndescription: from manifest\n"
               "tags: [a, b]\n---\n\n# After\n")
    r = client.put(f"/api/projects/{slug}/manifest", json={"content": content})
    assert r.status_code == 200, r.text
    assert (target / "perun.md").is_file()
    # Declared fields flow into the registry.
    proj = client.get(f"/api/projects/{slug}").json()["project"]
    assert proj["name"] == "After"
    assert proj["description"] == "from manifest"
    assert proj["has_manifest"] is True

    # Refresh re-reads from disk.
    r = client.post(f"/api/projects/{slug}/manifest/refresh")
    assert r.status_code == 200
    assert r.json()["manifest"]["data"]["name"] == "After"


def test_manifest_put_structured(client, tmp_path):
    target = tmp_path / "manstruct"
    r = client.post("/api/projects", json={
        "method": "new", "name": "Struct", "path": str(target), "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]
    r = client.put(f"/api/projects/{slug}/manifest", json={
        "data": {"version": 1, "name": "Struct",
                 "anchors": [{"label": "Entry", "kind": "file", "path": "main.py"}]},
        "body": "# Struct\n",
    })
    assert r.status_code == 200, r.text
    snap = client.get(f"/api/projects/{slug}/manifest").json()["manifest"]
    assert snap["data"]["anchors"][0]["path"] == "main.py"


def test_manifest_put_instructions_creates_file(client, tmp_path):
    """A manifest PUT with ``instructions`` seeds .perun/instructions/default.md."""
    target = tmp_path / "maninstr"
    r = client.post("/api/projects", json={
        "method": "new", "name": "InstrPack", "path": str(target), "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    r = client.put(f"/api/projects/{slug}/manifest", json={
        "data": {"version": 1, "name": "InstrPack",
                 "instructions": "MANIFEST RULE 7"},
        "body": "",
    })
    assert r.status_code == 200, r.text

    target_file = target / ".perun" / "instructions" / "default.md"
    assert target_file.is_file()
    assert "MANIFEST RULE 7" in target_file.read_text(encoding="utf-8")


def test_manifest_missing_returns_not_found_on_refresh(client, tmp_path):
    r = client.post("/api/projects", json={
        "method": "new", "name": "NoManifest", "path": str(tmp_path / "nm"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]
    assert client.post(f"/api/projects/{slug}/manifest/refresh").status_code == 404
    # Live read degrades gracefully.
    r = client.get(f"/api/projects/{slug}/manifest")
    assert r.status_code == 200
    assert r.json()["manifest"]["found"] is False


# --------------------------------------------------------------------------- #
# Tasks, skills, tools, TUI runs, run-in-terminal
# --------------------------------------------------------------------------- #
def test_project_tasks_crud(client, tmp_path):
    r = client.post("/api/projects", json={
        "method": "new", "name": "TaskProj", "path": str(tmp_path / "tp"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    # list empty
    r = client.get(f"/api/projects/{slug}/tasks")
    assert r.status_code == 200
    assert r.json()["tasks"] == []

    # create
    r = client.post(f"/api/projects/{slug}/tasks", json={
        "name": "audit", "kind": "combo", "prompt": "audit recent changes",
        "tools": ["read", "grep"], "skills": ["code-audit"], "enabled": True,
    })
    assert r.status_code == 200
    task = r.json()["task"]
    assert task["name"] == "audit"
    assert task["tools"] == ["read", "grep"]
    assert task["skills"] == ["code-audit"]
    assert task["enabled"] == 1
    task_id = task["id"]

    # list
    r = client.get(f"/api/projects/{slug}/tasks")
    assert len(r.json()["tasks"]) == 1

    # update
    r = client.patch(f"/api/projects/{slug}/tasks/{task_id}", json={
        "name": "audit v2", "enabled": False,
    })
    assert r.status_code == 200
    assert r.json()["task"]["name"] == "audit v2"
    assert r.json()["task"]["enabled"] == 0

    # delete
    r = client.delete(f"/api/projects/{slug}/tasks/{task_id}")
    assert r.status_code == 200
    assert client.get(f"/api/projects/{slug}/tasks").json()["tasks"] == []

    # unknown project
    assert client.get("/api/projects/ghost/tasks").status_code == 404
    assert client.post("/api/projects/ghost/tasks", json={"name": "x"}).status_code == 404
    assert client.delete(f"/api/projects/{slug}/tasks/99999").status_code == 404

    # missing name rejected
    assert client.post(f"/api/projects/{slug}/tasks", json={"kind": "prompt"}).status_code == 400


class _NoOpenCode:
    """Stands in for the OpenCode client a TUI run must not really need.

    Reaching the real service from a test creates an actual session in the
    pytest temp directory, and OpenCode records that directory as a project -
    which is how the operator's own project list filled up with ``pytest-123``
    entries. A TUI run only asks for a session id, so give it one.
    """

    def create_session(self, _directory, **_kwargs):
        return {"id": "ses_test_no_service"}

    def session_active(self, _session_id):
        return False

    def usage(self, _session_id, limit=100):
        return {}


def test_tui_run_lifecycle(client, tmp_path, monkeypatch):
    from perun import process_tracker

    monkeypatch.setattr("perun.opencode_api.default_api", lambda: _NoOpenCode())
    fresh = process_tracker.ProcessTracker()
    monkeypatch.setattr(process_tracker, "TRACKER", fresh)

    r = client.post("/api/projects", json={
        "method": "new", "name": "TUIProj", "path": str(tmp_path / "tui"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    r = client.post("/api/runs/tui", json={"project": slug, "prompt": "hello tui"})
    assert r.status_code == 200
    run_uid = r.json()["run"]["run_uid"]
    assert r.json()["run"]["status"] == "running"

    # finish
    r = client.post(f"/api/runs/{run_uid}/finish")
    assert r.status_code == 200
    run = client.get(f"/api/runs/{run_uid}").json()["run"]
    assert run["status"] == "done"

    # kill on unknown run
    r = client.post("/api/runs/unknown/kill")
    assert r.status_code == 200
    assert r.json()["killed"] is False


def test_cancel_offers_an_untracked_run_to_the_tracker(client, monkeypatch):
    """A restarted server has no in-memory entry, but Stop must still reach the
    persisted pid and its PERUN_RUN_UID marker, or the terminal stays open."""
    from perun import process_tracker, server

    fresh = process_tracker.ProcessTracker()
    monkeypatch.setattr(process_tracker, "TRACKER", fresh)

    calls: list[str] = []

    def fake_terminate(run_uid):
        calls.append(run_uid)
        return True  # pretend the persisted pid was killed

    monkeypatch.setattr(fresh, "terminate", fake_terminate)
    monkeypatch.setattr(server.ORCH, "cancel", lambda uid: False)

    r = client.post("/api/runs/headless-only/cancel")
    assert r.status_code == 200
    assert r.json()["cancelled"] is True
    assert calls == ["headless-only"]
    assert fresh.get("headless-only") is None


def test_cancelling_a_running_headless_run_keeps_the_cancelled_status(client, tmp_path):
    """ORCH.cancel marks the row before the tracker finalizes it, so a Stop must
    never leave a cancelled run recorded as `done`."""
    from perun import registry

    r = client.post("/api/projects", json={
        "method": "new", "name": "CancelStatus", "path": str(tmp_path / "cancel-status"),
        "bootstrap": False,
    })
    assert r.status_code == 200
    slug = r.json()["project"]["slug"]
    project = registry.get_project(slug)
    run = registry.create_run("cancel-status-run", project["id"], "hi")
    registry.update_run(run["run_uid"], status="running",
                        started_at=registry.now_iso())

    r = client.post(f"/api/runs/{run['run_uid']}/cancel")
    assert r.status_code == 200
    assert r.json()["cancelled"] is True
    assert registry.get_run(run["run_uid"])["status"] == "cancelled"


def test_run_in_terminal_starts_tracked_process(client, tmp_path, monkeypatch):
    from perun import process_tracker

    fresh = process_tracker.ProcessTracker()
    monkeypatch.setattr(process_tracker, "TRACKER", fresh)

    r = client.post("/api/projects", json={
        "method": "new", "name": "TermProj", "path": str(tmp_path / "term"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]
    run_uid = "term-run-123"

    # We cannot reliably open a real terminal in unit tests, so stub subprocess.Popen
    # and verify the tracker receives the run_uid.
    class FakeProc:
        pid = 12345
        def poll(self): return None

    orig_popen = __import__("subprocess").Popen
    def fake_popen(*args, **kwargs):
        return FakeProc()

    monkeypatch.setattr("subprocess.Popen", fake_popen)

    r = client.post("/api/run-in-terminal", json={
        "project": slug, "tui": True, "run_uid": run_uid,
        "shell": "cmd",
    })
    assert r.status_code == 200
    assert r.json()["launched"] is True
    assert fresh.get(run_uid) is not None
    assert fresh.get(run_uid)["pid"] == 12345

    # Neither a cwd nor a project to take one from is rejected.
    assert client.post("/api/run-in-terminal", json={"shell": "cmd"}).status_code == 400


def test_run_in_terminal_powershell_no_duplicate_flags(client, tmp_path, monkeypatch):
    from perun import process_tracker, config

    fresh = process_tracker.ProcessTracker()
    monkeypatch.setattr(process_tracker, "TRACKER", fresh)

    r = client.post("/api/projects", json={
        "method": "new", "name": "PwshProj", "path": str(tmp_path / "pwsh"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    captured: list[list[str]] = []

    class FakeProc:
        pid = 99999
        def poll(self): return None

    def fake_popen(*args, **kwargs):
        captured.append(list(args[0]))
        return FakeProc()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    # Force terminal_cmd to return the standard PowerShell argv prefix.
    monkeypatch.setattr(config.Settings, "terminal_cmd",
                        lambda self, shell_hint="": ["pwsh", "-NoExit", "-Command"])

    r = client.post("/api/run-in-terminal", json={
        "project": slug, "shell": "pwsh", "tui": True, "prompt": "hi there",
    })
    assert r.status_code == 200
    argv = captured[-1]
    # Must not duplicate -NoExit/-Command flags.
    assert argv.count("-NoExit") == 1
    assert argv.count("-Command") == 1
    # The command is assembled server-side, with the prompt quoted for PowerShell.
    assert "opencode" in argv[-1]
    assert "--prompt 'hi there'" in argv[-1]
    assert str(tmp_path / "pwsh") in argv[-1]


def test_run_in_terminal_prompt_cannot_inject_powershell(client, tmp_path, monkeypatch):
    """A prompt containing ``$(...)`` must stay data, never PowerShell code."""
    from perun import config

    r = client.post("/api/projects", json={
        "method": "new", "name": "PsInj", "path": str(tmp_path / "psinj"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]
    captured: list[list[str]] = []

    class FakeProc:
        pid = 1
        def poll(self): return None

    monkeypatch.setattr("subprocess.Popen",
                        lambda *a, **kw: (captured.append(list(a[0])), FakeProc())[1])
    monkeypatch.setattr(config.Settings, "terminal_cmd",
                        lambda self, shell_hint="": ["pwsh", "-NoExit", "-Command"])
    evil = "$(calc.exe); rm -rf ~"
    r = client.post("/api/run-in-terminal", json={
        "project": slug, "shell": "pwsh", "tui": True, "prompt": evil,
    })
    assert r.status_code == 200
    text = captured[-1][-1]
    # Single-quoted literal: ``$`` is inert and no doubled quote is introduced.
    assert f"--prompt '{evil}'" in text
    assert "''" not in text


def test_run_in_terminal_cmd_uses_string_command_line(client, tmp_path, monkeypatch):
    from perun import process_tracker, config

    fresh = process_tracker.ProcessTracker()
    monkeypatch.setattr(process_tracker, "TRACKER", fresh)

    r = client.post("/api/projects", json={
        "method": "new", "name": "CmdProj", "path": str(tmp_path / "cmd"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    captured: list[tuple[object, ...]] = []

    class FakeProc:
        pid = 55555
        def poll(self): return None

    def fake_popen(*args, **kwargs):
        captured.append((args, kwargs))
        return FakeProc()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr(config.Settings, "terminal_cmd",
                        lambda self, shell_hint="": ["cmd.exe"])

    r = client.post("/api/run-in-terminal", json={
        "project": slug, "shell": "cmd", "tui": True, "prompt": "hi",
    })
    assert r.status_code == 200
    (popen_args, popen_kwargs) = captured[-1]
    # The command text must reach cmd.exe verbatim. list2cmdline would escape
    # the inner quotes as \" (C-runtime style), which cmd.exe cannot parse and
    # turns into "The filename, directory name, or volume label syntax is
    # incorrect." So no backslash-escaped quotes may appear.
    assert isinstance(popen_args[0], str)
    assert popen_args[0].startswith("cmd.exe /k ")
    assert '\\"' not in popen_args[0]
    cmd_dir = str(tmp_path / "cmd")
    assert popen_args[0].endswith(f'cd /d "{cmd_dir}" && opencode --prompt "hi"')
    assert popen_kwargs.get("cwd") == cmd_dir


def test_run_in_terminal_wt_keeps_raw_quotes(client, tmp_path, monkeypatch):
    from perun import process_tracker, config

    fresh = process_tracker.ProcessTracker()
    monkeypatch.setattr(process_tracker, "TRACKER", fresh)

    r = client.post("/api/projects", json={
        "method": "new", "name": "WtProj", "path": str(tmp_path / "wt"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    captured: list[tuple[object, ...]] = []

    class FakeProc:
        pid = 44444
        def poll(self): return None

    def fake_popen(*args, **kwargs):
        captured.append((args, kwargs))
        return FakeProc()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr(config.Settings, "terminal_cmd",
                        lambda self, shell_hint="": ["wt.exe", "-d", "."])

    r = client.post("/api/run-in-terminal", json={
        "project": slug, "shell": "wt", "tui": True,
    })
    assert r.status_code == 200
    (popen_args, _) = captured[-1]
    assert isinstance(popen_args[0], str)
    assert popen_args[0].startswith("wt.exe -d ")
    assert '\\"' not in popen_args[0]
    wt_dir = str(tmp_path / "wt")
    # The tab is named by the cmd builtin inside the tab (not `wt --title`),
    # so older Windows Terminal builds keep working.
    assert popen_args[0].endswith(
        f' cmd /k title Perun: {slug} && cd /d "{wt_dir}" && opencode')


def test_run_in_terminal_full_path_terminal_is_recognized(client, tmp_path, monkeypatch):
    """A configured terminal with a full Windows path must still be recognized."""
    from perun import process_tracker, config

    fresh = process_tracker.ProcessTracker()
    monkeypatch.setattr(process_tracker, "TRACKER", fresh)

    r = client.post("/api/projects", json={
        "method": "new", "name": "FullPathTerm", "path": str(tmp_path / "fpt"),
        "bootstrap": False,
    })
    slug = r.json()["project"]["slug"]

    captured: list[tuple[object, ...]] = []

    class FakeProc:
        pid = 33333
        def poll(self): return None

    def fake_popen(*args, **kwargs):
        captured.append((args, kwargs))
        return FakeProc()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    # Simulate a user who configured an absolute path to Windows Terminal.
    monkeypatch.setattr(config.Settings, "terminal_cmd",
                        lambda self, shell_hint="": [r"C:\Users\x\AppData\Local\Microsoft\WindowsApps\wt.exe", "-d", "."])

    r = client.post("/api/run-in-terminal", json={
        "project": slug, "shell": r"C:\Users\x\AppData\Local\Microsoft\WindowsApps\wt.exe", "tui": True,
    })
    assert r.status_code == 200
    (popen_args, _) = captured[-1]
    assert isinstance(popen_args[0], str)
    # Must route through the Windows Terminal branch (cmd /k ...) not the POSIX -c branch.
    assert ' cmd /k ' in popen_args[0]
    assert 'wt.exe -d ' in popen_args[0]
    assert '\\"' not in popen_args[0]


def test_run_in_terminal_auth_login_quotes_provider(client, monkeypatch):
    from perun import config

    captured: list[list[str]] = []

    class FakeProc:
        pid = 7
        def poll(self): return None

    monkeypatch.setattr("subprocess.Popen",
                        lambda *a, **kw: (captured.append(list(a[0])), FakeProc())[1])
    monkeypatch.setattr(config.Settings, "terminal_cmd",
                        lambda self, shell_hint="": ["pwsh", "-NoExit", "-Command"])
    r = client.post("/api/run-in-terminal", json={
        "action": "auth-login", "provider": "openai", "shell": "pwsh",
    })
    assert r.status_code == 200
    assert captured[-1][-1].endswith("opencode auth login 'openai'")
    # A provider id that is not a plain slug is refused.
    bad = client.post("/api/run-in-terminal", json={
        "action": "auth-login", "provider": "x; calc", "shell": "pwsh",
    })
    assert bad.status_code == 400


def test_skills_and_tools_endpoints(client, tmp_path, monkeypatch):
    from perun import skills

    # Stub global skills/tools so the test doesn't depend on the user's home dir.
    def fake_discover_skills(project_path=None, **_):
        return [{"name": "audit", "description": "x", "project_local": False}]

    def fake_discover_tools(project_path=None, **_):
        return [
            {"name": "bash", "description": "shell", "project_local": False, "builtin": True},
            {"name": "custom", "description": "c", "project_local": True, "builtin": False},
        ]

    monkeypatch.setattr(skills, "discover_skills", fake_discover_skills)
    monkeypatch.setattr(skills, "discover_tools", fake_discover_tools)

    r = client.get("/api/skills")
    assert r.status_code == 200
    assert r.json()["count"] == 1
    assert r.json()["skills"][0]["name"] == "audit"

    r = client.get("/api/tools")
    assert r.status_code == 200
    assert r.json()["count"] == 2
    names = {t["name"] for t in r.json()["tools"]}
    assert names == {"bash", "custom"}

    # project scoping still resolves the project
    assert client.get("/api/skills?project=perun").status_code == 200
    assert client.get("/api/tools?project=perun").status_code == 200
    assert client.get("/api/skills?project=ghost").status_code == 200


def test_skills_endpoint_reports_a_config_it_cannot_parse(client, monkeypatch):
    """A short inventory must say when part of the config was unreadable."""
    from perun import skills

    monkeypatch.setattr(skills, "discover_skills", lambda project_path=None, **_ : [])
    monkeypatch.setattr(
        skills, "config_warnings",
        lambda project_path=None, **_ : ["opencode.json could not be parsed; its skills are not applied"],
    )
    body = client.get("/api/skills").json()
    assert body["count"] == 0
    assert body["warnings"] == ["opencode.json could not be parsed; its skills are not applied"]


def _fake_skill(**over):
    row = {
        "id": "audit", "name": "audit", "display_name": "Audit", "description": "checks",
        "path": "", "source": "global", "project_local": False, "builtin": False,
        "archived": False, "autoinvoke": True, "permission": "", "advertised": True,
    }
    row.update(over)
    return row


def test_skill_detail_returns_body_without_front_matter(client, tmp_path, monkeypatch):
    from perun import skills

    skill_dir = tmp_path / "skills" / "audit"
    skill_dir.mkdir(parents=True)
    md = skill_dir / "SKILL.md"
    md.write_text("---\nname: Audit\ndescription: checks\n---\n# Audit\n\nsteps\n", encoding="utf-8")
    (skill_dir / "refs").mkdir()
    (skill_dir / "refs" / "policy.md").write_text("policy", encoding="utf-8")

    monkeypatch.setattr(skills, "discover_skills", lambda project_path=None: [_fake_skill(path=str(md))])
    r = client.get("/api/skills/audit")
    assert r.status_code == 200
    skill = r.json()["skill"]
    assert skill["display_name"] == "Audit"
    assert skill["body"].startswith("# Audit")
    assert "name: Audit" not in skill["body"]
    # The neighbour list is what OpenCode would offer beside the skill.
    assert skill["files"] == ["refs/policy.md"]


def test_skill_detail_never_reads_a_path_discovery_did_not_return(client, tmp_path, monkeypatch):
    """The id is the only input, so this cannot become an arbitrary file read."""
    from perun import skills

    secret = tmp_path / "secret.txt"
    secret.write_text("do not read", encoding="utf-8")
    monkeypatch.setattr(skills, "discover_skills", lambda project_path=None: [])
    r = client.get("/api/skills/" + secret.name)
    assert r.status_code == 404
    assert "do not read" not in r.text


def test_skill_detail_marks_a_bundled_skill_without_inventing_a_body(client, monkeypatch):
    from perun import skills

    monkeypatch.setattr(skills, "discover_skills",
                        lambda project_path=None: [_fake_skill(id="opencode", name="opencode", source="bundled", builtin=True)])
    r = client.get("/api/skills/opencode")
    assert r.status_code == 200
    assert r.json()["skill"]["body"] == ""
    assert "Bundled" in r.json()["skill"]["note"]


def test_skill_detail_gives_a_flat_skill_no_neighbour_list(client, tmp_path, monkeypatch):
    """A flat skill's parent is the source root, where every other skill lives.

    OpenCode gives a flat Markdown skill no file sample; listing its siblings as
    "files beside it" claimed another skill's manifest belonged to this one.
    """
    from perun import skills

    root = tmp_path / "skills"
    root.mkdir()
    flat = root / "review.md"
    flat.write_text("---\nname: Review\ndescription: x\n---\nbody\n", encoding="utf-8")
    other = root / "git-release"
    other.mkdir()
    (other / "SKILL.md").write_text("---\nname: Git Release\ndescription: y\n---\n", encoding="utf-8")

    monkeypatch.setattr(skills, "discover_skills",
                        lambda project_path=None: [_fake_skill(id="review", path=str(flat))])
    r = client.get("/api/skills/review")
    assert r.status_code == 200
    assert r.json()["skill"]["files"] == []
    assert "SKILL.md" not in r.text


def test_skill_detail_neighbour_list_is_sorted_and_stable(client, tmp_path, monkeypatch):
    """`rglob` yields in filesystem order, so the sample varied between requests."""
    from perun import skills

    manifest = tmp_path / "git-release" / "SKILL.md"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("---\nname: Git Release\ndescription: y\n---\n", encoding="utf-8")
    for name in ("b.md", "a.md"):
        (manifest.parent / name).write_text("x", encoding="utf-8")
    nested = manifest.parent / "references"
    nested.mkdir()
    (nested / "policy.md").write_text("x", encoding="utf-8")

    monkeypatch.setattr(skills, "discover_skills",
                        lambda project_path=None: [_fake_skill(id="git-release", path=str(manifest))])
    first = client.get("/api/skills/git-release").json()["skill"]["files"]
    second = client.get("/api/skills/git-release").json()["skill"]["files"]

    assert first == second == ["a.md", "b.md", "references/policy.md"]
    assert "partial" not in client.get("/api/skills/git-release").json()["skill"]["note"]


def test_skill_detail_caps_the_neighbour_list_and_says_so(client, tmp_path, monkeypatch):
    """A partial list must not read as the whole directory."""
    from perun import skills

    manifest = tmp_path / "big" / "SKILL.md"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("---\nname: Big\ndescription: y\n---\n", encoding="utf-8")
    for i in range(15):
        (manifest.parent / f"f{i:02d}.md").write_text("x", encoding="utf-8")

    monkeypatch.setattr(skills, "discover_skills",
                        lambda project_path=None: [_fake_skill(id="big", path=str(manifest))])
    body = client.get("/api/skills/big").json()["skill"]
    assert len(body["files"]) == 10
    assert body["files"][0] == "f00.md"
    assert "partial" in body["note"]



def _create_claimable_project(client, tmp_path, monkeypatch, *, owner_agent="perun-local", rw_participant="rw-bot"):
    """Create a shared project and approved proposal for claim/revoke tests.

    The bound project chat is patched so its owner is ``owner_agent``; the
    dashboard claim endpoint should use that owner identity, not the human
    display name from ``perun_owner_name``.
    """
    from perun import registry, server, shared_project_sync

    monkeypatch.setattr(server.SETTINGS, "perun_owner_name", "Human Owner")
    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", [rw_participant])
    # Do not call the real PerunChat gateway during project creation.
    monkeypatch.setattr(shared_project_sync, "sync_project_chat", lambda project, cfg: {"ok": True, "room_id": f"grp:perun:{project['slug']}:chat"})
    target = tmp_path / "shared-claim"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedClaim", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": rw_participant, "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]
    pid = r.json()["project"]["id"]
    # Simulate a managed project chat owned by the local bridge agent.
    monkeypatch.setattr(
        registry, "get_project_chat",
        lambda project_id: {"project_id": pid, "room_id": f"grp:perun:{slug}:chat", "managed_by": owner_agent} if project_id == pid else None,
    )

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": rw_participant,
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    assert r.status_code == 200, r.text
    prop_id = r.json()["proposal"]["id"]

    r = client.post(f"/api/projects/{slug}/proposals/{prop_id}/approve")
    assert r.status_code == 200, r.text
    assert r.json()["proposal"]["status"] == "approved"
    return slug, prop_id, target, pid


def test_claim_and_revoke_claim_round_trip(client, tmp_path, monkeypatch):
    """Dashboard can reserve an approved proposal for external execution and return it.

    The dashboard acts on behalf of the local Perun instance (the managed room
    owner), so it can claim even when the human operator name is not a
    participant.
    """
    slug, prop_id, _target, _pid = _create_claimable_project(
        client, tmp_path, monkeypatch, owner_agent="perun-local", rw_participant="rw-bot"
    )

    r = client.post(f"/api/projects/{slug}/proposals/{prop_id}/claim")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["proposal"]["status"] == "claimed"
    assert body["proposal"]["executor_id"] == "perun-local"
    assert body["proposal"]["execution_mode"] == "external"
    assert body["proposal"]["claim_expires_at"] > 0

    # A second claim is rejected.
    r2 = client.post(f"/api/projects/{slug}/proposals/{prop_id}/claim")
    assert r2.status_code == 400
    assert "claimed" in r2.json()["detail"]

    # Revoke returns the proposal to approved.
    r3 = client.post(f"/api/projects/{slug}/proposals/{prop_id}/revoke-claim")
    assert r3.status_code == 200, r.text
    assert r3.json()["proposal"]["status"] == "approved"
    assert r3.json()["proposal"]["executor_id"] == ""


def test_claim_endpoint_rejects_non_approved_proposal(client, tmp_path, monkeypatch):
    """Only approved proposals can be claimed."""
    from perun import registry, server, shared_project_sync

    monkeypatch.setattr(server.SETTINGS, "perun_owner_name", "Human Owner")
    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["rw-bot"])
    monkeypatch.setattr(shared_project_sync, "sync_project_chat", lambda project, cfg: {"ok": True, "room_id": f"grp:perun:{project['slug']}:chat"})
    target = tmp_path / "shared-claim-pending"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedClaimPending", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "rw-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]
    pid = r.json()["project"]["id"]
    monkeypatch.setattr(
        registry, "get_project_chat",
        lambda project_id: {"project_id": pid, "room_id": f"grp:perun:{slug}:chat", "managed_by": "perun-local"} if project_id == pid else None,
    )

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "rw-bot",
        "envelope": {"intent": "add logging", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    })
    prop_id = r.json()["proposal"]["id"]

    r = client.post(f"/api/projects/{slug}/proposals/{prop_id}/claim")
    assert r.status_code == 400
    assert "pending" in r.json()["detail"]


def test_claim_endpoint_returns_404_for_unknown_proposal(client, tmp_path):
    target = tmp_path / "shared-claim-404"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedClaim404", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "claim-owner", "roles": ["rw"]}],
    })
    slug = r.json()["project"]["slug"]
    assert client.post(f"/api/projects/{slug}/proposals/prop_nope/claim").status_code == 404
    assert client.post("/api/projects/ghost-slug/proposals/prop_nope/claim").status_code == 404



def test_on_proposal_completed_refreshes_manifest_and_docs(monkeypatch):
    """After a proposal completes, the manifest is re-synced and docs re-indexed."""
    from perun import server
    from unittest.mock import MagicMock

    calls = {"digest": False, "sync": None, "index": None}

    def fake_post_digest(project, proposal):
        calls["digest"] = True

    def fake_sync_manifest(project, sync_chat=False):
        calls["sync"] = {"project": project, "sync_chat": sync_chat}
        return {"found": True}

    def fake_index_docs(project_id):
        calls["index"] = project_id
        return {"ok": True}

    monkeypatch.setattr(server, "_post_proposal_digest", fake_post_digest)
    monkeypatch.setattr(server.projects, "sync_manifest", fake_sync_manifest)
    monkeypatch.setattr(server.memory, "index_project_docs", fake_index_docs)

    project = {"id": 42, "slug": "test-proj", "path": "/tmp/test-proj"}
    proposal = {"id": "prop-123", "status": "executed"}

    server._on_proposal_completed(project, proposal)

    assert calls["digest"] is True
    assert calls["sync"] == {"project": project, "sync_chat": True}
    assert calls["index"] == 42


def test_on_proposal_completed_still_posts_digest_when_refresh_fails(monkeypatch):
    """A manifest/doc refresh failure must not swallow the digest post."""
    from perun import server

    digest_called = {"ok": False}

    def fake_post_digest(project, proposal):
        digest_called["ok"] = True

    def failing_sync_manifest(project, sync_chat=False):
        raise RuntimeError("disk busy")

    monkeypatch.setattr(server, "_post_proposal_digest", fake_post_digest)
    monkeypatch.setattr(server.projects, "sync_manifest", failing_sync_manifest)

    project = {"id": 42, "slug": "test-proj", "path": "/tmp/test-proj"}
    proposal = {"id": "prop-456", "status": "failed"}

    server._on_proposal_completed(project, proposal)

    assert digest_called["ok"] is True


def test_cancel_endpoint_withdraws_an_approved_proposal(client, tmp_path, monkeypatch):
    from perun import server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["cancel-bot"])
    target = tmp_path / "shared-cancel"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedCancel", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "cancel-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "cancel-bot",
        "envelope": {
            "intent": "obsolete change",
            "operations": [{"path": str(target / "main.py"), "op": "create"}],
        },
    })
    prop_id = r.json()["proposal"]["id"]
    assert client.post(f"/api/projects/{slug}/proposals/{prop_id}/approve").status_code == 200

    r = client.post(
        f"/api/projects/{slug}/proposals/{prop_id}/cancel",
        json={"reason": "superseded"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["proposal"]["status"] == "cancelled"

    # Cancelling twice is refused, and the proposal is no longer claimable.
    r = client.post(f"/api/projects/{slug}/proposals/{prop_id}/cancel", json={})
    assert r.status_code == 400


def test_proposal_list_hides_approval_state(client, tmp_path, monkeypatch):
    """The polled list must not carry tokens or snapshots."""
    from perun import server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["list-bot"])
    target = tmp_path / "shared-list"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedList", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "list-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]

    r = client.post(f"/api/projects/{slug}/proposals", json={
        "requester": "list-bot",
        "envelope": {
            "intent": "add logging",
            "operations": [{"path": str(target / "main.py"), "op": "create"}],
        },
    })
    prop_id = r.json()["proposal"]["id"]
    approved = client.post(f"/api/projects/{slug}/proposals/{prop_id}/approve")
    assert approved.status_code == 200
    assert approved.json()["proposal"]["approval_token"]

    listed = client.get(f"/api/projects/{slug}/proposals").json()["proposals"]
    row = next(p for p in listed if p["id"] == prop_id)
    assert "approval_token" not in row
    assert "approval_snapshot" not in row
    assert "claim_snapshot" not in row
    # Ordinary fields still travel.
    assert row["intent"] == "add logging"


def test_legacy_cancellations_get_the_cancelled_status(client, tmp_path, monkeypatch):
    """Rows written before the status split are migrated on startup."""
    from perun import action_proposals, db, registry, server

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["legacy-bot"])
    target = tmp_path / "shared-legacy-cancel"
    r = client.post("/api/projects", json={
        "method": "new", "name": "LegacyCancel", "path": str(target), "bootstrap": False,
        "shared": True, "participants": [{"agent_id": "legacy-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]
    project = registry.get_project(slug)

    proposal = action_proposals.create(
        project, "legacy-bot",
        {"intent": "old", "operations": [{"path": str(target / "main.py"), "op": "create"}]},
    )
    action_proposals.approve(proposal["id"], "owner")
    with db.db() as conn:
        conn.execute(
            "UPDATE action_proposals SET status='rejected', result=? WHERE id=?",
            ("cancelled: superseded", proposal["id"]),
        )
    with db.db() as conn:
        db._migrate(conn)
    migrated = action_proposals.get(proposal["id"])
    assert migrated["status"] == "cancelled"
    assert migrated["result"] == "superseded"


def test_routing_decisions_endpoint_summarises_and_never_leaks_text(client, tmp_path, monkeypatch):
    from perun import registry, server

    monkeypatch.setattr(server.SETTINGS, "routing_enabled", True)
    monkeypatch.setattr(server.SETTINGS, "routing_shadow", True)

    project = registry.add_project("RouteStats", str(tmp_path / "routestats"), kind="dir")
    first = registry.log_activity(
        project["id"], "routing_decision", "shadow: status -> perun",
        {"action": "status", "project": "perun", "confidence": 1.0,
         "matched_by": "slug", "shadow": True, "source": "telegram"},
    )
    registry.log_activity(
        project["id"], "routing_decision", "shadow: unknown",
        {"action": "unknown", "project": None, "confidence": 0.0,
         "matched_by": "none", "shadow": True, "source": "telegram"},
    )

    r = client.get("/api/routing/decisions?hours=24&limit=10")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 2
    assert body["shadow"] == 2
    assert body["by_action"] == {"status": 1, "unknown": 1}
    assert body["unknown_share"] == 0.5
    # Mode reflects settings, not whether any decisions exist yet.
    assert body["enabled"] is True
    assert body["shadow_mode"] is True
    row = next(d for d in body["decisions"] if d["id"] == first["id"])
    assert row["action"] == "status" and row["project"] == "perun"
    # The decision payload never carries the message text.
    assert "message" not in row


def test_routing_misroute_report_appends_an_activity_row(client, tmp_path):
    from perun import registry

    project = registry.add_project("RouteMiss", str(tmp_path / "routemiss"), kind="dir")
    decision = registry.log_activity(
        project["id"], "routing_decision", "shadow: run -> perun",
        {"action": "run", "project": "perun", "confidence": 0.8,
         "matched_by": "stem", "shadow": True, "source": "telegram"},
    )

    r = client.post(f"/api/routing/decisions/{decision['id']}/misroute", json={"note": "wrong project"})
    assert r.status_code == 200, r.text
    assert r.json()["reported"] == decision["id"]

    rows = [row for row in registry.list_activity(limit=20) if row["kind"] == "routing_misroute"]
    assert rows
    assert rows[0]["meta"]["decision_id"] == decision["id"]
    assert rows[0]["meta"]["note"] == "wrong project"


def test_routing_misroute_rejects_an_unknown_id(client):
    r = client.post("/api/routing/decisions/999999/misroute", json={})
    assert r.status_code == 404


def test_routing_decisions_window_excludes_old_rows(client, tmp_path):
    """The panel window is a real time filter, not just a row limit."""
    import json
    from datetime import datetime, timedelta, timezone

    from perun import db, registry

    project = registry.add_project("RouteWindow", str(tmp_path / "routewin"), kind="dir")
    now = datetime.now(timezone.utc)
    with db.db() as conn:
        conn.execute(
            "INSERT INTO activity (project_id,ts,kind,message,meta) VALUES (?,?,?,?,?)",
            (project["id"], (now - timedelta(hours=48)).isoformat(),
             "routing_decision", "old", json.dumps({"action": "status"})),
        )
        conn.execute(
            "INSERT INTO activity (project_id,ts,kind,message,meta) VALUES (?,?,?,?,?)",
            (project["id"], now.isoformat(), "routing_decision", "new",
             json.dumps({"action": "run"})),
        )

    body = client.get("/api/routing/decisions?hours=24&limit=50").json()
    assert body["total"] == 1
    assert body["decisions"][0]["action"] == "run"

    body = client.get("/api/routing/decisions?hours=72&limit=50").json()
    assert body["total"] == 2


def test_routing_decisions_limit_is_clamped(client, tmp_path):
    from perun import registry

    project = registry.add_project("RouteLimit", str(tmp_path / "routelimit"), kind="dir")
    for index in range(3):
        registry.log_activity(
            project["id"], "routing_decision", f"routing: status {index}",
            {"action": "status", "project": "perun"},
        )
    body = client.get("/api/routing/decisions?hours=24&limit=2").json()
    assert body["total"] == 2


def test_misroute_is_idempotent_and_redacts_a_secret_note(client, tmp_path):
    from perun import registry

    project = registry.add_project("RouteNote", str(tmp_path / "routenote"), kind="dir")
    decision = registry.log_activity(
        project["id"], "routing_decision", "shadow: run -> perun",
        {"action": "run", "project": "perun", "shadow": True},
    )

    first = client.post(f"/api/routing/decisions/{decision['id']}/misroute", json={"note": "wrong"})
    assert first.status_code == 200
    assert first.json().get("duplicate") is not True

    second = client.post(f"/api/routing/decisions/{decision['id']}/misroute", json={"note": "again"})
    assert second.status_code == 200
    assert second.json()["duplicate"] is True

    rows = [r for r in registry.list_activity(limit=20) if r["kind"] == "routing_misroute"]
    assert len(rows) == 1

    other = registry.log_activity(
        project["id"], "routing_decision", "shadow: status",
        {"action": "status", "project": "perun", "shadow": True},
    )
    secret = "prn_live_" + "a1b2c3d4" * 6
    r = client.post(f"/api/routing/decisions/{other['id']}/misroute", json={"note": secret})
    assert r.status_code == 200
    stored = [row for row in registry.list_activity(limit=20) if row["kind"] == "routing_misroute"]
    assert any(row["meta"].get("note") == "[redacted]" for row in stored)


def test_misroute_rejects_a_non_integer_id(client):
    assert client.post("/api/routing/decisions/abc/misroute", json={}).status_code == 422


def test_prune_activity_keeps_recent_and_other_kinds(tmp_path):
    import json
    from datetime import datetime, timedelta, timezone

    from perun import db, registry

    project = registry.add_project("RoutePrune", str(tmp_path / "routeprune"), kind="dir")
    old = (datetime.now(timezone.utc) - timedelta(days=200)).isoformat()
    with db.db() as conn:
        for kind in ("routing_decision", "run"):
            conn.execute(
                "INSERT INTO activity (project_id,ts,kind,message,meta) VALUES (?,?,?,?,?)",
                (project["id"], old, kind, "old", json.dumps({})),
            )
    registry.log_activity(project["id"], "routing_decision", "new", {"action": "run"})

    removed = registry.prune_activity(keep_days=90)
    assert removed == 1
    kinds = [row["kind"] for row in registry.list_activity(limit=50)]
    assert "routing_decision" in kinds  # the recent one survives
    assert "run" in kinds  # other kinds are never pruned


def test_unreport_clears_the_marker(client, tmp_path):
    from perun import registry

    project = registry.add_project("RouteUndo", str(tmp_path / "routeundo"), kind="dir")
    decision = registry.log_activity(
        project["id"], "routing_decision", "routing: status",
        {"action": "status", "project": "perun"},
    )
    assert client.post(f"/api/routing/decisions/{decision['id']}/misroute", json={}).status_code == 200

    body = client.get("/api/routing/decisions?hours=24&limit=10").json()
    row = next(d for d in body["decisions"] if d["id"] == decision["id"])
    assert row["reported"] is True

    r = client.delete(f"/api/routing/decisions/{decision['id']}/misroute")
    assert r.status_code == 200, r.text
    assert r.json()["removed"] == 1
    assert registry.misroute_reported(decision["id"]) is False

    body = client.get("/api/routing/decisions?hours=24&limit=10").json()
    row = next(d for d in body["decisions"] if d["id"] == decision["id"])
    assert row["reported"] is False

    # A second delete is a no-op, not an error.
    assert client.delete(f"/api/routing/decisions/{decision['id']}/misroute").json()["removed"] == 0


def test_startup_prunes_old_routing_rows_only(client, tmp_path):
    """The lifespan sweep runs on start and leaves run/audit rows alone."""
    import json
    from datetime import datetime, timedelta, timezone

    from starlette.testclient import TestClient

    from perun import db, registry, server

    project = registry.add_project("RouteStartup", str(tmp_path / "routestartup"), kind="dir")
    old = (datetime.now(timezone.utc) - timedelta(days=200)).isoformat()
    with db.db() as conn:
        for kind in ("routing_decision", "run"):
            conn.execute(
                "INSERT INTO activity (project_id,ts,kind,message,meta) VALUES (?,?,?,?,?)",
                (project["id"], old, kind, "old", json.dumps({})),
            )

    with TestClient(server.app):
        pass  # entering the app runs the lifespan (and its prune)

    kinds = [row["kind"] for row in registry.list_activity(limit=50)]
    assert "routing_decision" not in kinds
    assert "run" in kinds


# --------------------------------------------------------------------------- #
# Operator inbox API
# --------------------------------------------------------------------------- #
class _FakeOpencode:
    def __init__(self):
        self.calls = []

    def reply_permission(self, session_id, request_id, decision, message=""):
        self.calls.append(("permission", session_id, request_id, decision))

    def prompt(self, session_id, text, *, delivery="queue", message_id="", resume=True):
        self.calls.append(("prompt", session_id, text, delivery, message_id))
        return {"id": "inbox_api", "delivery": delivery}

    def set_inbox_delivery(self, session_id, inbox_id, delivery):
        self.calls.append(("steer", inbox_id, delivery))

    def cancel_inbox(self, session_id, inbox_id):
        self.calls.append(("cancel", inbox_id))

    def reply_form(self, session_id, form_id, answer):
        self.calls.append(("form", form_id, answer))


@pytest.fixture()
def inbox_api(monkeypatch):
    from perun import opencode_api

    fake = _FakeOpencode()
    opencode_api.set_default_api(fake)  # type: ignore[arg-type]
    yield fake
    opencode_api.set_default_api(None)


def _inbox_project(tmp_path):
    from perun import registry

    (tmp_path / "inbox-api").mkdir(exist_ok=True)
    return registry.add_project("inbox-api", str(tmp_path / "inbox-api"), kind="dir")


def test_attention_list_and_reply_roundtrip(client, tmp_path, inbox_api):
    from perun import attention, registry

    project = _inbox_project(tmp_path)
    item = attention.request(project, "session", "ses_api", "ask", "Proceed?")

    body = client.get("/api/attention?state=open").json()
    assert [i["id"] for i in body["items"]] == [item["id"]]

    reply = client.post(f"/api/attention/{item['id']}/reply", json={"text": "go ahead"})
    assert reply.status_code == 200, reply.text
    assert inbox_api.calls[-1][0] == "prompt"
    assert registry.get_attention(item["id"])["state"] == "answered"

    again = client.post(f"/api/attention/{item['id']}/reply", json={"text": "twice"})
    assert again.status_code == 409


def test_attention_choose_permission(client, tmp_path, inbox_api):
    from perun import attention

    project = _inbox_project(tmp_path)
    item = attention.request(
        project, "permission", "per_api", "permission", "read .env",
        options=attention.PERMISSION_OPTIONS,
        ref={"request_id": "per_api", "session_id": "ses_api", "action": "read"},
    )

    r = client.post(f"/api/attention/{item['id']}/choose", json={"option": "once"})

    assert r.status_code == 200, r.text
    assert inbox_api.calls == [("permission", "ses_api", "per_api", "once")]


def test_attention_delivery_and_cancel(client, tmp_path, inbox_api):
    from perun import attention, registry

    project = _inbox_project(tmp_path)
    item = attention.request(project, "session", "ses_api", "ask", "Proceed?")
    client.post(f"/api/attention/{item['id']}/reply", json={"text": "yes"})

    steer = client.post(f"/api/attention/{item['id']}/delivery",
                        json={"delivery": "steer"})
    assert steer.status_code == 200, steer.text
    assert inbox_api.calls[-1] == ("steer", "inbox_api", "steer")

    cancel = client.delete(f"/api/attention/{item['id']}")
    assert cancel.status_code == 200, cancel.text
    assert registry.get_attention(item["id"])["state"] == "cancelled"


def test_attention_settings_are_validated(client):
    ok = client.patch("/api/settings", json={
        "attention_enabled": True, "attention_poll_seconds": 10,
        "attention_ttl_minutes": 90, "attention_projects": ["inbox-api"],
        "attention_default_delivery": "steer",
    })
    assert ok.status_code == 200, ok.text

    bad_poll = client.patch("/api/settings", json={"attention_poll_seconds": 1})
    assert bad_poll.status_code == 400

    bad_mode = client.patch("/api/settings",
                            json={"attention_default_delivery": "teleport"})
    assert bad_mode.status_code == 400

    # Leave the machine-wide settings as the tests found them.
    client.patch("/api/settings", json={
        "attention_enabled": False, "attention_default_delivery": "queue"})


def test_attention_outbox_can_be_listed_and_retried(client, tmp_path, inbox_api):
    from perun import attention, registry

    project = _inbox_project(tmp_path)
    item = attention.request(project, "room", "grp:perun:inbox-api:chat", "mention", "look")
    registry.attention_outbox_add(item["id"], "room", "grp:perun:inbox-api:chat",
                                  {"text": "operator (via Telegram): on it"})
    with registry.db.db() as conn:
        conn.execute("UPDATE attention_outbox SET attempts=10, delivered_at='2020-01-01T00:00:00+00:00'")

    body = client.get("/api/attention/outbox").json()
    assert len(body["items"]) == 1
    outbox_id = body["items"][0]["id"]
    assert body["items"][0]["attempts"] == 10

    retry = client.post(f"/api/attention/outbox/{outbox_id}/retry", json={})
    assert retry.status_code == 200, retry.text
    row = client.get("/api/attention/outbox").json()["items"][0]
    assert row["attempts"] == 0 and row["delivered_at"] is None

    assert client.post("/api/attention/outbox/999999/retry", json={}).status_code == 404


def test_always_from_the_dashboard_requires_confirmation(client, tmp_path, inbox_api):
    from perun import attention

    project = _inbox_project(tmp_path)
    item = attention.request(
        project, "permission", "per_confirm", "permission", "read .env",
        options=attention.PERMISSION_OPTIONS,
        ref={"request_id": "per_confirm", "session_id": "ses_api", "action": "read"},
    )

    refused = client.post(f"/api/attention/{item['id']}/choose",
                          json={"option": "always"})
    assert refused.status_code == 400
    assert inbox_api.calls == []

    ok = client.post(f"/api/attention/{item['id']}/choose",
                     json={"option": "always", "confirm": True})
    assert ok.status_code == 200, ok.text
    assert inbox_api.calls == [("permission", "ses_api", "per_confirm", "always")]


def test_telegram_jobs_dead_letter_is_inspectable_and_retryable(client):
    from perun import registry

    registry.enqueue_telegram_job("1", "message", {"update": {"update_id": 5}}, "upd:5")
    job = registry.claim_telegram_jobs()[0]
    for _ in range(5):
        registry.fail_telegram_job(job["id"], "boom")

    body = client.get("/api/telegram/jobs?state=failed").json()
    assert [i["dedupe_key"] for i in body["items"]] == ["upd:5"]

    retry = client.post(f"/api/telegram/jobs/{job['id']}/retry", json={})
    assert retry.status_code == 200, retry.text
    assert registry.list_telegram_jobs("queued")[0]["attempts"] == 0

    assert client.post("/api/telegram/jobs/999999/retry", json={}).status_code == 404
    assert client.get("/api/telegram/jobs?state=bogus").status_code == 400


def test_tui_run_endpoint_marks_the_run_standalone(client, tmp_path, monkeypatch):
    from perun import registry

    monkeypatch.setattr("perun.opencode_api.default_api", lambda: _NoOpenCode())
    (tmp_path / "tui-proj").mkdir()
    project = registry.add_project("tui-proj", str(tmp_path / "tui-proj"), kind="dir")

    body = client.post("/api/runs/tui", json={"project": project["slug"]}).json()
    run = body["run"]
    assert run["standalone"] == 1
    assert registry.get_run(run["run_uid"])["standalone"] == 1

    active = client.get("/api/runs/active").json()
    row = next(r for r in active["runs"] if r["run_uid"] == run["run_uid"])
    assert row["standalone"] == 1


def test_tui_runs_do_not_block_a_restart(client, tmp_path, monkeypatch):
    from perun import registry

    monkeypatch.setattr("perun.opencode_api.default_api", lambda: _NoOpenCode())
    (tmp_path / "tui-guard").mkdir()
    project = registry.add_project("tui-guard", str(tmp_path / "tui-guard"), kind="dir")
    client.post("/api/runs/tui", json={"project": project["slug"]})

    active = client.get("/api/runs/active").json()
    assert active["count"] == 1
    assert active["blocking"] == 0


def test_shutdown_cancels_runs_but_never_kills_tui_terminals(monkeypatch):
    from perun import process_tracker, server

    cancelled: list[str] = []

    class Orch:
        def active(self):
            return ["run_a", "run_b"]

        def cancel(self, uid):
            cancelled.append(uid)
            return True

    def must_not_kill():
        raise AssertionError("shutdown must not kill user TUI terminals")

    monkeypatch.setattr(process_tracker.TRACKER, "kill_all_explicit", must_not_kill)

    server._shutdown_runs(Orch())

    assert cancelled == ["run_a", "run_b"]


def test_opencode_standalone_is_not_confused_with_a_tui_run():
    """``start_run(standalone=)`` is the opencode flag; the DB flag is separate."""
    import inspect

    from perun.orchestrator import Orchestrator

    signature = inspect.signature(Orchestrator.start_run)
    assert "opencode_standalone" in signature.parameters
    assert "standalone" not in signature.parameters

def test_attention_digest_setting_accepts_zero_and_rejects_negatives(client):
    """0 is a real value (every card immediately); -1 and text are errors."""
    for value in (30, 0, 120):
        response = client.patch("/api/settings",
                                json={"attention_digest_seconds": value})
        assert response.status_code == 200, response.text
        assert response.json()["settings"]["attention_digest_seconds"] == value

    assert client.patch("/api/settings",
                        json={"attention_digest_seconds": -1}).status_code == 400
    assert client.patch("/api/settings",
                        json={"attention_digest_seconds": "soon"}).status_code == 400

    client.patch("/api/settings", json={"attention_digest_seconds": 30})


# --------------------------------------------------------------------------- #
# Operator-declared checks
# --------------------------------------------------------------------------- #
def _check_project(tmp_path, slug="checks-api"):
    from perun import registry

    root = tmp_path / slug
    root.mkdir(exist_ok=True)
    return registry.add_project(slug, str(root), kind="opencode")


def test_checks_can_be_declared_listed_run_and_removed(client, tmp_path):
    import sys

    project = _check_project(tmp_path)
    command = f'"{sys.executable}" -c "print(7)"'

    created = client.post(f"/api/projects/{project['slug']}/checks",
                          json={"name": "smoke", "command": command})
    assert created.status_code == 200, created.text
    assert created.json()["check"]["name"] == "smoke"

    listed = client.get(f"/api/projects/{project['slug']}/checks")
    assert [c["name"] for c in listed.json()["checks"]] == ["smoke"]

    ran = client.post(f"/api/projects/{project['slug']}/checks/smoke/run")
    assert ran.status_code == 200, ran.text
    assert ran.json()["result"]["status"] == "ok"
    assert "7" in ran.json()["result"]["output"]

    history = client.get(
        f"/api/projects/{project['slug']}/checks/smoke/history")
    assert history.json()["runs"][0]["status"] == "ok"

    removed = client.delete(f"/api/projects/{project['slug']}/checks/smoke")
    assert removed.status_code == 200
    assert client.get(f"/api/projects/{project['slug']}/checks").json()["checks"] == []


def test_an_invalid_check_name_is_rejected(client, tmp_path):
    project = _check_project(tmp_path, "checks-bad")
    r = client.post(f"/api/projects/{project['slug']}/checks",
                    json={"name": "Not A Name", "command": "echo hi"})
    assert r.status_code == 400


def test_running_an_undeclared_check_is_a_400(client, tmp_path):
    project = _check_project(tmp_path, "checks-missing")
    r = client.post(f"/api/projects/{project['slug']}/checks/nope/run")
    assert r.status_code == 400
    assert "no check named" in r.json()["detail"]


def test_a_check_can_declare_extra_environment(client, tmp_path):
    import sys
    from pathlib import Path

    project = _check_project(tmp_path, "checks-env")
    (Path(project["path"]) / "env_check.py").write_text(
        "import os; print(os.environ.get('CK_TEST', 'MISSING'))\n",
        encoding="utf-8",
    )
    created = client.post(
        f"/api/projects/{project['slug']}/checks",
        json={"name": "env", "command": f'"{sys.executable}" env_check.py',
              "env": {"CK_TEST": "hello"}},
    )
    assert created.status_code == 200, created.text
    assert created.json()["check"]["env"] == {"CK_TEST": "hello"}

    ran = client.post(f"/api/projects/{project['slug']}/checks/env/run")
    assert ran.status_code == 200, ran.text
    assert "hello" in ran.json()["result"]["output"]


def test_a_check_already_running_returns_409(client, tmp_path):
    import time

    from perun import db, registry

    project = _check_project(tmp_path, "checks-busy")
    client.post(f"/api/projects/{project['slug']}/checks",
                json={"name": "smoke", "command": "echo hi"})
    with db.db() as conn:
        conn.execute(
            "INSERT INTO check_runs (project_id, check_name, source, command, "
            "status, timeout_seconds, started_epoch, created_at) "
            "VALUES (?,?,?,?, 'running', 120, ?, ?)",
            (project["id"], "smoke", "declared", "x", time.time(),
             registry.now_iso()),
        )

    r = client.post(f"/api/projects/{project['slug']}/checks/smoke/run")

    assert r.status_code == 409
    assert "already running" in r.json()["detail"]

def test_a_proposal_can_be_looked_up_by_id_across_projects(client, tmp_path):
    import json

    from perun import db, registry

    project = _check_project(tmp_path, "proposal-lookup")
    proposal_id = "prop_abcdef123456"
    with db.db() as conn:
        conn.execute(
            "INSERT INTO action_proposals (id, project_id, requester, action_type, "
            "intent, targets, details, status, expires_at, execution_mode, "
            "approval_token, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (proposal_id, project["id"], "frambo", "edit",
             "tighten the deploy script", json.dumps(["deploy.py"]), "{}",
             "approved", 9_999_999_999, "", "secret-token",
             registry.now_iso(), registry.now_iso()),
        )

    r = client.get(f"/api/proposals/{proposal_id}")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["project"]["slug"] == project["slug"]
    assert body["proposal"]["intent"] == "tighten the deploy script"
    assert body["proposal"]["targets"] == ["deploy.py"]
    # Server-side approval state never leaves the server.
    assert "approval_token" not in body["proposal"]
    assert "approval_snapshot" not in body["proposal"]
    assert client.get("/api/proposals/prop_000000000000").status_code == 404

def test_a_hidden_projects_proposal_lookup_needs_the_owner_workspace(
        client, tmp_path, monkeypatch):
    import json

    from perun import config, db, registry

    project = _check_project(tmp_path, "hidden-proposal")
    proposal_id = "prop_abcdef654321"
    with db.db() as conn:
        conn.execute(
            "INSERT INTO action_proposals (id, project_id, requester, action_type, "
            "intent, targets, details, status, expires_at, execution_mode, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (proposal_id, project["id"], "frambo", "edit", "hidden work",
             json.dumps(["hidden.py"]), "{}", "approved", 9_999_999_999, "",
             registry.now_iso(), registry.now_iso()),
        )
    registry.update_project(project["slug"], hidden=1)

    monkeypatch.setattr(config, "is_owner_workspace", lambda: False)
    assert client.get(f"/api/proposals/{proposal_id}").status_code == 404

    monkeypatch.setattr(config, "is_owner_workspace", lambda: True)
    allowed = client.get(f"/api/proposals/{proposal_id}")
    assert allowed.status_code == 200
    assert allowed.json()["project"]["slug"] == project["slug"]

def test_a_tui_run_can_resume_an_existing_session(client, tmp_path):
    from perun import registry

    project = _check_project(tmp_path, "tui-resume")
    session = registry.create_session(
        project["id"], "ses_resume", title="Earlier chat")
    registry.update_session(session["id"], status="error")

    r = client.post("/api/runs/tui", json={
        "project": project["slug"],
        "opencode_session_id": "ses_resume",
        "session_pk": session["id"],
        "prompt": "Resumed: Earlier chat",
    })

    assert r.status_code == 200, r.text
    run = r.json()["run"]
    assert run["opencode_session_id"] == "ses_resume"
    assert run["session_pk"] == session["id"]
    # Resuming touches the session (it is the newest chat for the next Run).
    assert registry.get_session(session["id"])["status"] == "active"


def test_a_tui_run_cannot_resume_another_projects_session(client, tmp_path):
    from perun import registry

    owner = _check_project(tmp_path, "tui-owner")
    other = _check_project(tmp_path, "tui-other")
    foreign = registry.create_session(
        other["id"], "ses_foreign", title="Another project's chat")

    r = client.post("/api/runs/tui", json={
        "project": owner["slug"],
        "opencode_session_id": "ses_foreign",
        "session_pk": foreign["id"],
        "prompt": "Resumed: Another project's chat",
    })

    assert r.status_code == 400, r.text
    assert "does not belong to this project" in r.json()["detail"]


def test_the_sessions_endpoint_marks_headless_only_sessions(client, tmp_path):
    from perun import registry

    project = _check_project(tmp_path, "session-origins")
    tui = registry.create_session(project["id"], "ses_tui", title="chat")
    head = registry.create_session(project["id"], "ses_head", title="job")
    manual = registry.create_session(project["id"], "ses_manual", title="manual")
    registry.create_run("sess-tui-run", project["id"], "chat",
                        standalone=True, session_pk=tui["id"])
    registry.create_run("sess-head-run", project["id"], "job",
                        standalone=False, session_pk=head["id"])

    body = client.get(f"/api/projects/{project['slug']}/sessions").json()
    by_id = {s["id"]: s for s in body["sessions"]}

    assert by_id[tui["id"]]["tui"] is True
    assert by_id[head["id"]]["tui"] is False
    assert by_id[manual["id"]]["tui"] is None


def test_a_headless_run_cannot_claim_another_projects_session(client, tmp_path):
    """The ownership rule lives in start_run, so every run path gets it."""
    from perun import registry
    from perun.server import ORCH

    owner = _check_project(tmp_path, "run-owner")
    other = _check_project(tmp_path, "run-other")
    foreign = registry.create_session(
        other["id"], "ses_foreign_run", title="Another project's chat")

    with pytest.raises(ValueError):
        ORCH.start_run(owner["slug"], "hi", session_pk=foreign["id"])

    r = client.post("/api/runs", json={
        "project": owner["slug"],
        "prompt": "hi",
        "session_pk": foreign["id"],
    })

    assert r.status_code == 400, r.text
    assert "does not belong to this project" in r.json()["detail"]


def test_work_pause_endpoint_is_durable_and_validates_input(client, tmp_path):
    project = _check_project(tmp_path, "work-pause")

    paused = client.post(f"/api/projects/{project['slug']}/work",
                         json={"paused": True})
    assert paused.status_code == 200, paused.text
    assert paused.json()["project"]["work_paused"] is True
    assert paused.json()["project"]["work_paused_by"]

    detail = client.get(f"/api/projects/{project['slug']}").json()["project"]
    assert detail["work_paused"] is True

    resumed = client.post(f"/api/projects/{project['slug']}/work",
                          json={"paused": False})
    assert resumed.json()["project"]["work_paused"] is False
    assert resumed.json()["project"]["work_paused_at"] == ""

    bad = client.post(f"/api/projects/{project['slug']}/work",
                      json={"paused": "yes"})
    assert bad.status_code == 400


def test_work_pause_succeeds_when_activity_logging_fails(
        client, tmp_path, monkeypatch):
    from perun import registry

    project = _check_project(tmp_path, "work-log-fail")

    def boom(*args, **kwargs):
        raise RuntimeError("activity store down")

    monkeypatch.setattr(registry, "log_activity", boom)
    r = client.post(f"/api/projects/{project['slug']}/work",
                    json={"paused": True})

    assert r.status_code == 200, r.text
    assert r.json()["project"]["work_paused"] is True

def _stage_package_for_api(client, tmp_path, monkeypatch, *, reject=False):
    import io
    import zipfile

    from perun import action_proposals, registry, server, shared_project_sync

    monkeypatch.setattr(server.SETTINGS, "perunchat_trusted", ["pkg-bot"])
    monkeypatch.setattr(
        shared_project_sync, "sync_project_chat",
        lambda project, cfg: {"ok": True, "room_id": f"grp:perun:{project['slug']}:chat"},
    )
    target = tmp_path / "shared-package"
    r = client.post("/api/projects", json={
        "method": "new", "name": "SharedPackage", "path": str(target),
        "bootstrap": False, "shared": True,
        "participants": [{"agent_id": "pkg-bot", "roles": ["rw"]}],
    })
    assert r.status_code == 200, r.text
    slug = r.json()["project"]["slug"]
    project = registry.get_project(slug)

    proposal = action_proposals.create(
        project, "pkg-bot",
        {"intent": "add README", "operations": [{"path": "README.md", "op": "create"}]},
    )
    action_proposals.approve(proposal["id"], "owner")
    action_proposals.claim_execution(proposal["id"], "pkg-bot", owner="owner")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.md", "# package\n")
    action_proposals.upload_external_package(
        proposal["id"], "pkg-bot", buf.getvalue(), owner="owner")
    return slug, proposal["id"], target


def test_package_approve_endpoint_applies_the_archive(client, tmp_path, monkeypatch):
    slug, prop_id, target = _stage_package_for_api(client, tmp_path, monkeypatch)

    r = client.post(f"/api/projects/{slug}/proposals/{prop_id}/package/approve")

    assert r.status_code == 200, r.text
    proposal = r.json()["proposal"]
    assert proposal["status"] == "executed"
    assert proposal["package_state"] == "applied"
    assert (target / "README.md").read_text() == "# package\n"


def test_package_reject_endpoint_keeps_the_claim(client, tmp_path, monkeypatch):
    slug, prop_id, target = _stage_package_for_api(client, tmp_path, monkeypatch)

    r = client.post(
        f"/api/projects/{slug}/proposals/{prop_id}/package/reject",
        json={"reason": "not now"},
    )

    assert r.status_code == 200, r.text
    proposal = r.json()["proposal"]
    assert proposal["package_state"] == "rejected"
    assert proposal["status"] == "claimed"
    assert "not now" in proposal["package_error"]
    assert not (target / "README.md").exists()


def test_a_deep_directory_does_not_hide_the_siblings_beside_it(client, tmp_path, monkeypatch):
    """Walking past the depth cap must flag the note, not stop the walk."""
    from perun import skills

    manifest = tmp_path / "deep" / "SKILL.md"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("---\nname: Deep\ndescription: y\n---\n", encoding="utf-8")
    (manifest.parent / "a.md").write_text("x", encoding="utf-8")
    # Six levels down: below _SKILL_NEIGHBOUR_DEPTH, and after a.md in sort order
    deep = manifest.parent / "z"
    for i in range(6):
        deep = deep / f"d{i}"
        deep.mkdir(parents=True)
    (deep / "buried.md").write_text("x", encoding="utf-8")

    monkeypatch.setattr(skills, "discover_skills",
                        lambda project_path=None: [_fake_skill(id="deep", path=str(manifest))])
    body = client.get("/api/skills/deep").json()["skill"]
    assert body["files"] == ["a.md"]
    assert "partial" in body["note"]

def test_skill_permission_endpoint_writes_the_rule(client, monkeypatch):
    from perun import skill_permissions, skills

    monkeypatch.setattr(skills, "discover_skills", lambda path=None, **_: [{"id": "noisy"}])
    calls = []

    def fake_write(path, skill_id, **kwargs):
        calls.append((path, skill_id, kwargs))
        return {"skill": skill_id, "changed": True, "summary": "blocked",
                "scope": kwargs["scope"], "path": "C:/cfg/opencode.json", "scopes": {}}

    monkeypatch.setattr(skill_permissions, "write_permission", fake_write)

    r = client.post("/api/skills/noisy/permission", json={"effect": "deny"})

    assert r.status_code == 200
    assert r.json()["summary"] == "blocked"
    assert calls == [(None, "noisy", {"effect": "deny", "scope": "global", "force": False})]


def test_skill_permission_endpoint_rejects_an_unknown_skill(client, monkeypatch):
    from perun import skills

    monkeypatch.setattr(skills, "discover_skills", lambda path=None, **_: [])

    r = client.post("/api/skills/nope/permission", json={"effect": "deny"})

    assert r.status_code == 404


def test_skill_permission_endpoint_maps_a_refusal_to_a_named_reason(client, monkeypatch):
    """The page needs the reason, not a sentence it has to pattern-match."""
    from perun import skill_permissions, skills

    monkeypatch.setattr(skills, "discover_skills", lambda path=None, **_: [{"id": "noisy"}])

    def refuse(*args, **kwargs):
        raise skill_permissions.PermissionWriteError(
            "has comments", status=409, detail="comments")

    monkeypatch.setattr(skill_permissions, "write_permission", refuse)

    r = client.post("/api/skills/noisy/permission", json={"effect": "deny"})

    assert r.status_code == 409
    assert r.json()["detail"] == {"reason": "comments", "message": "has comments"}


def test_skill_permission_endpoint_defaults_to_the_project_scope(client, monkeypatch, tmp_path):
    from perun import server as server_module, skill_permissions, skills

    monkeypatch.setattr(server_module, "_project_or_404",
                        lambda slug: {"id": 1, "path": str(tmp_path)})
    monkeypatch.setattr(server_module.registry, "log_activity", lambda *a, **k: None)
    monkeypatch.setattr(skills, "discover_skills", lambda path=None, **_: [{"id": "noisy"}])
    seen = {}

    def fake_write(path, skill_id, **kwargs):
        seen.update({"path": path, "scope": kwargs["scope"]})
        return {"skill": skill_id, "changed": True, "summary": "blocked",
                "scope": kwargs["scope"], "path": "x", "scopes": {}}

    monkeypatch.setattr(skill_permissions, "write_permission", fake_write)

    r = client.post("/api/skills/noisy/permission?project=demo", json={"effect": "deny"})

    assert r.status_code == 200
    assert seen == {"path": str(tmp_path), "scope": "project"}

def test_skill_archive_endpoint_maps_a_refusal_to_a_named_reason(client, monkeypatch):
    from perun import skill_archive

    def refuse(*args, **kwargs):
        raise skill_archive.ArchiveError("outside the roots", status=409, detail="outside-roots")

    monkeypatch.setattr(skill_archive, "archive", refuse)

    r = client.post("/api/skills/team/archive")

    assert r.status_code == 409
    assert r.json()["detail"] == {"reason": "outside-roots", "message": "outside the roots"}


def test_skill_restore_endpoint_returns_the_restored_path(client, monkeypatch):
    from perun import skill_archive

    monkeypatch.setattr(
        skill_archive, "restore",
        lambda path, sid: {"skill": sid, "archived": False,
                           "path": "C:/skills/x", "origin": "C:/skills/x"})

    r = client.post("/api/skills/x/restore")

    assert r.status_code == 200
    assert r.json()["archived"] is False
    assert r.json()["path"] == "C:/skills/x"


def test_create_skill_endpoint_passes_the_form_through(client, monkeypatch):
    """The body is a skill the model will read, so it is not trimmed to a bullet."""
    from perun import skill_create

    calls = []

    def fake_create(path, skill_id, description, body="", *, scope="project"):
        calls.append({"path": path, "id": skill_id, "description": description,
                      "body": body, "scope": scope})
        return {"id": skill_id, "path": "C:/cfg/skills/new-one/SKILL.md",
                "root": "C:/cfg/skills", "scope": scope, "created": True,
                "advertised": True, "ignored": False, "warning": ""}

    monkeypatch.setattr(skill_create, "create", fake_create)

    r = client.post("/api/skills", json={
        "id": "new-one", "description": "Does a thing", "body": "steps\n", "scope": "global",
    })

    assert r.status_code == 200, r.text
    assert calls == [{"path": None, "id": "new-one", "description": "Does a thing",
                      "body": "steps\n", "scope": "global"}]
    assert r.json()["path"] == "C:/cfg/skills/new-one/SKILL.md"


def test_create_skill_endpoint_defaults_to_the_project_scope(client, monkeypatch, tmp_path):
    from perun import server as server_module, skill_create

    monkeypatch.setattr(server_module, "_project_or_404",
                        lambda slug: {"id": 1, "path": str(tmp_path)})
    monkeypatch.setattr(server_module.registry, "log_activity", lambda *a, **k: None)
    seen = {}

    def fake_create(path, skill_id, description, body="", *, scope="project"):
        seen.update({"path": path, "scope": scope})
        return {"id": skill_id, "path": "x", "scope": scope, "created": True}

    monkeypatch.setattr(skill_create, "create", fake_create)

    r = client.post("/api/skills?project=demo", json={"id": "p", "description": "d"})

    assert r.status_code == 200
    assert seen == {"path": str(tmp_path), "scope": "project"}


def test_create_skill_endpoint_maps_a_refusal_to_a_named_reason(client, monkeypatch):
    """The form points at the field that is wrong, so the reason must survive."""
    from perun import skill_create

    def refuse(*args, **kwargs):
        raise skill_create.SkillCreateError(
            "a skill with id taken already exists at C:/x/SKILL.md",
            status=409, detail="already-exists")

    monkeypatch.setattr(skill_create, "create", refuse)

    r = client.post("/api/skills", json={"id": "taken", "description": "d"})

    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "already-exists"
    assert "already exists" in r.json()["detail"]["message"]


def test_a_created_global_skill_is_recorded_on_the_machine_feed(client, monkeypatch):
    from perun import registry, skill_create

    monkeypatch.setattr(
        skill_create, "create",
        lambda *a, **kw: {"id": "feed-new", "path": "C:/cfg/skills/feed-new/SKILL.md",
                          "scope": "global", "created": True})

    r = client.post("/api/skills", json={"id": "feed-new", "description": "d", "scope": "global"})

    assert r.status_code == 200
    rows = [row for row in registry.list_activity(limit=20)
            if row["message"].startswith("Skill feed-new created at ")]
    assert rows and rows[0]["project_id"] == 0


def test_tool_permission_endpoint_rejects_an_unmapped_action(client):
    r = client.post("/api/tools/mcp_thing/permission", json={"effect": "deny"})
    assert r.status_code == 400


def test_tool_permission_endpoint_writes_a_blanket_rule(client, monkeypatch):
    from perun import skill_permissions, skills

    monkeypatch.setattr(skills, "discover_tools", lambda path=None, **_:
                        [{"name": "shell", "action": "shell", "blockable": True}])
    calls = []

    def fake_write(path, resource, **kwargs):
        calls.append((resource, kwargs))
        return {"action": kwargs["action"], "resource": resource, "changed": True,
                "summary": "blocked", "scope": kwargs["scope"], "path": "x", "scopes": {}}

    monkeypatch.setattr(skill_permissions, "write_permission", fake_write)

    r = client.post("/api/tools/shell/permission", json={"effect": "deny"})

    assert r.status_code == 200
    assert calls == [("*", {"effect": "deny", "scope": "global", "action": "shell", "force": False})]


def test_tools_endpoint_reports_a_config_it_cannot_parse(client, monkeypatch):
    from perun import skills

    monkeypatch.setattr(skills, "discover_tools", lambda path=None, **_: [])
    monkeypatch.setattr(skills, "config_warnings", lambda path=None, **_:
                        ["opencode.json could not be parsed; its skills are not applied"])

    body = client.get("/api/tools").json()

    assert body["count"] == 0
    assert body["warnings"] == ["opencode.json could not be parsed; its skills are not applied"]

def test_a_global_permission_change_is_recorded_on_the_machine_feed(client, monkeypatch):
    """A global block has no project, and it used to leave no trace at all."""
    from perun import registry, skill_permissions, skills

    monkeypatch.setattr(skills, "discover_skills", lambda path=None, **_: [{"id": "feedtest"}])
    monkeypatch.setattr(
        skill_permissions, "write_permission",
        lambda path, sid, **kw: {"skill": sid, "changed": True, "summary": "blocked",
                                 "scopes": {}})

    r = client.post("/api/skills/feedtest/permission", json={"effect": "deny"})

    assert r.status_code == 200
    rows = [row for row in registry.list_activity(limit=20)
            if row["message"] == "Skill feedtest blocked (global)"]
    assert rows and rows[0]["project_id"] == 0


def test_a_project_permission_change_stays_on_the_project_feed(client):
    from perun import registry, server as server_module

    server_module._log_config_change({"id": 4242}, "project feed probe")

    rows = [row for row in registry.list_activity(4242, limit=5)
            if row["message"] == "project feed probe"]
    assert rows and rows[0]["project_id"] == 4242

def test_model_warnings_name_the_field_and_the_id(client, monkeypatch):
    from perun import providers, server as server_module

    monkeypatch.setattr(
        providers, "unadvertised_models",
        lambda model, agents, **kw: [{"field": "model", "model": model}])

    rows = server_module._model_warnings({"model": "opencode/x", "path": "C:/p"})

    assert rows == ["model 'opencode/x' is not listed by `opencode models` here"]


def test_model_warnings_are_empty_without_a_model(client):
    """An empty project must not warn about a model it does not have."""
    from perun import server as server_module

    assert server_module._model_warnings({"model": "", "agent_models": {}}) == []
    assert server_module._model_warnings(None) == []

def test_a_global_skill_created_from_a_project_view_is_recorded_machine_wide(client, tmp_path, monkeypatch):
    """The page said "global", so the feed must not file it under a project."""
    from perun import registry, skill_create

    project = registry.add_project("FeedCreate", str(tmp_path / "feedcreate"), kind="dir")
    monkeypatch.setattr(
        skill_create, "create",
        lambda path, sid, desc, body="", scope="project": {
            "id": sid, "path": "C:/global/skills/x/SKILL.md", "root": "C:/global/skills",
            "scope": scope, "created": True, "advertised": True,
            "ignored": False, "warning": "",
        },
    )

    r = client.post(f"/api/skills?project={project['slug']}",
                    json={"id": "x", "description": "d", "scope": "global"})

    assert r.status_code == 200
    rows = [row for row in registry.list_activity(limit=20)
            if row["message"].startswith("Skill x created")]
    assert rows and rows[0]["project_id"] == 0


def test_a_global_skill_archived_from_a_project_view_is_recorded_machine_wide(client, tmp_path, monkeypatch):
    from perun import registry, skill_archive

    project = registry.add_project("FeedArchive", str(tmp_path / "feedarchive"), kind="dir")
    monkeypatch.setattr(
        skill_archive, "archive",
        lambda path, sid: {"skill": sid, "archived": True, "path": "C:/global/skills_archive/x",
                           "origin": "C:/global/skills/x", "scope": "global"},
    )

    r = client.post(f"/api/skills/x/archive?project={project['slug']}")

    assert r.status_code == 200
    rows = [row for row in registry.list_activity(limit=20)
            if row["message"].startswith("Skill x archived")]
    assert rows and rows[0]["project_id"] == 0


def test_an_unknown_project_says_it_is_showing_the_global_inventory(client):
    body = client.get("/api/tools?project=ghost").json()

    assert any("ghost" in warning and "global inventory" in warning
               for warning in body["warnings"])


def test_a_skill_body_that_starts_with_a_rule_survives_the_front_matter_strip(client, tmp_path, monkeypatch):
    """The old split ate leading dashes and never matched a CRLF manifest."""
    from perun import skills

    md = tmp_path / "edge" / "SKILL.md"
    md.parent.mkdir(parents=True)
    md.write_text("---\r\nname: edge\r\ndescription: d\r\n---\r\n--- keep this rule\r\n",
                  encoding="utf-8", newline="")
    monkeypatch.setattr(skills, "discover_skills",
                        lambda project_path=None: [_fake_skill(id="edge", path=str(md))])

    body = client.get("/api/skills/edge").json()["skill"]["body"]

    assert body == "--- keep this rule\n"
