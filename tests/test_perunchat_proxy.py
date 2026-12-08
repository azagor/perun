"""Tests for the PerunChat proxy endpoints in Perun's dashboard integration."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from perun import config, server


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Use a fresh PERUN_HOME and the expected base URL for the origin guard."""
    home = tmp_path / "perun_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "HOME", home)
    monkeypatch.setattr(config, "CONFIG_PATH", home / "config.json")
    monkeypatch.setattr(config, "DB_PATH", home / "perun.db")
    monkeypatch.setattr(config, "API_TOKEN_PATH", home / "api-token")
    monkeypatch.setenv("PERUN_HOME", str(home))
    monkeypatch.setenv("PERUN_ENV", "test")
    # Key-at-rest tests must not depend on the operator's shell: a set
    # PERUN_PASSWORD makes every stored key encrypted, and a set
    # PERUNCHAT_API_KEY/PERUNCHAT_API_ENDPOINT makes provisioning refuse.
    monkeypatch.delenv("PERUN_PASSWORD", raising=False)
    monkeypatch.delenv("PERUNCHAT_API_KEY", raising=False)
    monkeypatch.delenv("PERUNCHAT_API_ENDPOINT", raising=False)

    fresh = config.Settings.load()
    fresh.auto_discover_on_start = False
    server.SETTINGS = fresh
    server.ORCH.settings = fresh
    fresh.save()

    # Never touch the real bridge from a unit test: start() installs the
    # perunchat agent into the developer's OpenCode config and opens a network
    # socket to the configured gateway. Tests that assert the restart supply
    # their own stub.
    monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", _BridgeStub())

    with TestClient(server.app, base_url="http://127.0.0.1:8760") as c:
        yield c


def _token_header() -> dict[str, str]:
    return {"X-Perun-Token": config.api_token()}


def test_perunchat_status_unconfigured(client) -> None:
    r = client.get("/api/perunchat/status", headers=_token_header())
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["configured"] is False


def test_perunchat_key_rejected_for_non_loopback(client) -> None:
    # TestClient reports a non-loopback client host, so the key endpoint must
    # refuse to reveal the secret before checking whether one exists.
    r = client.get("/api/perunchat/key", headers=_token_header())
    assert r.status_code == 403


def test_perunchat_status_configured(client) -> None:
    server.SETTINGS.perunchat_api_key = "prn_test_abc123"
    server.SETTINGS.perunchat_api_endpoint = "wss://peruninthemachine.com/v1/chat/ws"
    r = client.get("/api/perunchat/status", headers=_token_header())
    assert r.status_code == 200
    data = r.json()
    assert data["configured"] is True
    assert data["rest_base"] == "https://peruninthemachine.com/chat"


def test_perunchat_status_includes_agent_id(client, monkeypatch) -> None:
    server.SETTINGS.perunchat_api_key = "prn_test_abc123"
    server.SETTINGS.perunchat_api_endpoint = "wss://peruninthemachine.com/v1/chat/ws"

    def fake_proxy(method, path, body=None, params=None):
        if path == "/api/v1/me":
            return {"agent_id": "PerunTheOverseer"}
        return {}

    monkeypatch.setattr(server, "_perunchat_proxy", fake_proxy)
    r = client.get("/api/perunchat/status", headers=_token_header())
    data = r.json()
    assert data["configured"] is True
    assert data["agent_id"] == "PerunTheOverseer"


def test_perunchat_status_local_endpoint(client) -> None:
    server.SETTINGS.perunchat_api_key = "prn_test_abc123"
    server.SETTINGS.perunchat_api_endpoint = "ws://127.0.0.1:8765/v1/chat/ws"
    r = client.get("/api/perunchat/status", headers=_token_header())
    data = r.json()
    assert data["rest_base"] == "http://127.0.0.1:8765"


def test_settings_never_echoes_perunchat_key(client) -> None:
    server.SETTINGS.perunchat_api_key = "prn_test_secret"
    server.SETTINGS.save()
    r = client.get("/api/settings", headers=_token_header())
    data = r.json()
    assert data["settings"]["perunchat_api_key"] == ""
    assert data["settings"]["perunchat_api_key_set"] is True


def test_settings_can_update_perunchat_credentials(client) -> None:
    r = client.patch(
        "/api/settings",
        headers=_token_header(),
        json={
            "perunchat_api_key": "prn_test_new",
            "perunchat_api_endpoint": "wss://chat.example.com/v1/chat/ws",
        },
    )
    assert r.status_code == 200
    assert server.SETTINGS.perunchat() == ("prn_test_new", "wss://chat.example.com/v1/chat/ws")


def test_room_aliases_round_trip_and_never_reach_the_gateway(client, monkeypatch) -> None:
    """Aliases are local display state; the gateway must never hear about them."""
    calls: list[tuple[str, str]] = []

    def fake_proxy(method, path, body=None, params=None):
        calls.append((method, path))
        return {"ok": True, "rooms": []}

    monkeypatch.setattr(server, "_perunchat_proxy", fake_proxy)
    r = client.patch(
        "/api/settings",
        headers=_token_header(),
        json={"perunchat_room_aliases": {"priv:abc123": "Ada"}},
    )
    assert r.status_code == 200
    assert r.json()["settings"]["perunchat_room_aliases"] == {"priv:abc123": "Ada"}
    assert server.SETTINGS.perunchat_room_aliases == {"priv:abc123": "Ada"}
    # Clearing is an empty map, and the gateway is never called.
    cleared = client.patch(
        "/api/settings",
        headers=_token_header(),
        json={"perunchat_room_aliases": {}},
    )
    assert cleared.status_code == 200
    assert server.SETTINGS.perunchat_room_aliases == {}
    assert calls == []


def test_room_aliases_reject_junk_and_oversized_labels(client) -> None:
    headers = _token_header()
    assert client.patch(
        "/api/settings", headers=headers,
        json={"perunchat_room_aliases": {"not-a-room": "x"}},
    ).status_code == 400
    assert client.patch(
        "/api/settings", headers=headers,
        json={"perunchat_room_aliases": {"priv:abc": "x" * 61}},
    ).status_code == 400
    assert client.patch(
        "/api/settings", headers=headers,
        json={"perunchat_room_aliases": ["priv:abc"]},
    ).status_code == 400


def test_alias_save_does_not_bounce_the_perunchat_bridge(client, monkeypatch) -> None:
    """Display-only settings must not restart the bridge.

    Alias saves are frequent, and ``restart()`` drains room workers and
    reconnects the gateway socket, which can interrupt in-flight replies.
    """

    class _Bridge:
        def __init__(self) -> None:
            self.calls = 0

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def restart(self) -> None:
            self.calls += 1

    bridge = _Bridge()
    monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", bridge)
    headers = _token_header()

    client.patch("/api/settings", headers=headers,
                 json={"perunchat_room_aliases": {"priv:abc": "Ada"}})
    assert bridge.calls == 0

    client.patch("/api/settings", headers=headers,
                 json={"perunchat_auto_join": ["pub:global:general"]})
    assert bridge.calls == 1


def test_perunchat_rooms_forwards_to_gateway(client, monkeypatch) -> None:
    """The dashboard room picker calls /api/perunchat/rooms, which must proxy
    the gateway's /api/v1/rooms discovery endpoint with the stored key."""
    calls: list[tuple[str, str]] = []

    def fake_proxy(method, path, body=None, params=None):
        calls.append((method, path))
        return {
            "ok": True,
            "rooms": [
                {"room_id": "pub:global:general", "type": "public",
                 "joined": False, "active": True, "members": 0, "connections": 2},
            ],
        }

    monkeypatch.setattr(server, "_perunchat_proxy", fake_proxy)
    r = client.get("/api/perunchat/rooms", headers=_token_header())
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["rooms"][0]["room_id"] == "pub:global:general"
    assert calls == [("GET", "/api/v1/rooms")]


def test_trusted_list_add_remove(client) -> None:
    """The trust list round-trips through settings and persists."""
    r = client.get("/api/perunchat/trusted", headers=_token_header())
    assert r.status_code == 200
    assert r.json()["trusted"] == []

    r = client.post("/api/perunchat/trusted",
                    json={"agent_id": "frambo_malina_omarchy"},
                    headers=_token_header())
    assert r.status_code == 200
    assert r.json()["trusted"] == ["frambo_malina_omarchy"]

    # Duplicates (case-insensitive) and blanks are ignored.
    r = client.post("/api/perunchat/trusted",
                    json={"agent_id": "FRAMBO_malina_omarchy"},
                    headers=_token_header())
    assert r.json()["trusted"] == ["frambo_malina_omarchy"]

    r = client.get("/api/perunchat/trusted", headers=_token_header())
    assert r.json()["trusted"] == ["frambo_malina_omarchy"]

    r = client.delete("/api/perunchat/trusted/frambo_malina_omarchy",
                      headers=_token_header())
    assert r.status_code == 200
    assert r.json()["trusted"] == []


def test_trusted_add_requires_agent_id(client) -> None:
    r = client.post("/api/perunchat/trusted", json={}, headers=_token_header())
    assert r.status_code == 400


# --------------------------------------------------------------------------- #
# Self-serve key registration (dashboard -> Perun -> gateway)
# --------------------------------------------------------------------------- #
import httpx  # noqa: E402

from perun import secrets  # noqa: E402


def _patch_gateway(monkeypatch, *, available: bool = True,
                   mint: dict | None = None, rotate: dict | None = None):
    """Replace the server->gateway call and record what it was asked to do."""
    calls: list[dict] = []

    def fake(method, path, body=None, bearer=None, base=None):
        calls.append({"method": method, "path": path, "body": body,
                      "bearer": bearer, "base": base})
        if path.startswith("/api/v1/keys/availability/"):
            return {"ok": True, "available": available}
        if path == "/api/v1/keys":
            body = body or {}
            return mint or {
                "ok": True,
                "plaintext_key": "prn_live_created_key",
                "owner_id": "own_1",
                "key": {
                    "id": "key_1",
                    "agent_id": body.get("agent_id"),
                    "supported_runtime": body.get("supported_runtime"),
                    "key_prefix": "prn_live_created",
                    "scopes": body.get("scopes"),
                },
            }
        if path == "/api/v1/keys/rotate":
            return rotate or {
                "ok": True,
                "api_key": "prn_live_rotated_key",
                "key_id": "key_2",
                "agent_id": "PerunTheOverseer",
            }
        raise AssertionError(f"unexpected gateway path: {path}")

    monkeypatch.setattr(server, "_perunchat_gateway_call", fake)
    return calls


class _BridgeStub:
    def __init__(self) -> None:
        self.calls = 0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def restart(self) -> None:
        self.calls += 1


def test_register_creates_a_key_and_stores_it(client, monkeypatch) -> None:
    calls = _patch_gateway(monkeypatch)
    bridge = _BridgeStub()
    monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", bridge)

    r = client.post(
        "/api/perunchat/register",
        headers=_token_header(),
        json={"agent_id": "PerunTestAgent", "scopes": "pub:global:*", "label": "test"},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert data["agent_id"] == "PerunTestAgent"
    assert data["key_set"] is True
    assert data["encrypted"] is False
    assert data["password_source"] == ""
    assert data["bridge_restarted"] is True
    # The key is stored, but never echoed to the client.
    assert server.SETTINGS.perunchat()[0] == "prn_live_created_key"
    assert "prn_live_created_key" not in r.text
    assert "plaintext_key" not in r.text
    assert bridge.calls == 1
    # Availability was checked before minting, with the public placeholder owner.
    assert calls[0]["path"] == "/api/v1/keys/availability/PerunTestAgent"
    assert calls[1]["body"]["owner_id"] == "dashboard-user"
    assert calls[1]["body"]["supported_runtime"] == "perun"


def test_register_encrypts_the_key_when_a_password_is_supplied(client, monkeypatch) -> None:
    _patch_gateway(monkeypatch)
    r = client.post(
        "/api/perunchat/register",
        headers=_token_header(),
        json={"agent_id": "PerunSecretive", "password": "correct horse battery"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    assert r.json()["password_source"] == "request"
    stored = server.SETTINGS.perunchat_api_key
    assert stored != "prn_live_created_key"
    assert secrets.is_encrypted(stored)
    assert secrets.decrypt_value(stored, "correct horse battery") == "prn_live_created_key"


def test_register_uses_the_password_from_the_environment(client, monkeypatch) -> None:
    """A machine that unlocks Perun with PERUN_PASSWORD also encrypts new keys."""
    monkeypatch.setenv("PERUN_PASSWORD", "env-pass")
    _patch_gateway(monkeypatch)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "PerunEnvSecret"})
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    assert r.json()["password_source"] == "env"
    stored = server.SETTINGS.perunchat_api_key
    assert secrets.decrypt_value(stored, "env-pass") == "prn_live_created_key"


def test_register_refuses_a_second_key_unless_forced(client, monkeypatch) -> None:
    server.SETTINGS.perunchat_api_key = "prn_live_existing"
    _patch_gateway(monkeypatch)

    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "AnotherAgent"})
    assert r.status_code == 409
    assert "already configured" in r.json()["detail"]
    assert server.SETTINGS.perunchat()[0] == "prn_live_existing"

    # force=true is the recovery path after the stored key was revoked.
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "AnotherAgent", "force": True})
    assert r.status_code == 200
    assert server.SETTINGS.perunchat()[0] == "prn_live_created_key"


def test_register_rotates_in_place_with_the_current_key(client, monkeypatch) -> None:
    server.SETTINGS.perunchat_api_key = "prn_live_old"
    calls = _patch_gateway(monkeypatch)

    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"mode": "rotate"})
    assert r.status_code == 200, r.text
    assert r.json()["agent_id"] == "PerunTheOverseer"
    assert server.SETTINGS.perunchat()[0] == "prn_live_rotated_key"
    assert calls == [
        {"method": "POST", "path": "/api/v1/keys/rotate", "body": {},
         "bearer": "prn_live_old", "base": None},
    ]


def test_register_mints_against_the_endpoint_in_the_form(client, monkeypatch) -> None:
    """Creating a key after switching gateways must use the typed endpoint."""
    calls = _patch_gateway(monkeypatch)
    r = client.post(
        "/api/perunchat/register",
        headers=_token_header(),
        json={
            "agent_id": "LocalGatewayAgent",
            "endpoint": "ws://127.0.0.1:8765/v1/chat/ws",
        },
    )
    assert r.status_code == 200, r.text
    assert calls[0]["base"] == "http://127.0.0.1:8765"
    assert calls[1]["base"] == "http://127.0.0.1:8765"
    assert server.SETTINGS.perunchat_api_endpoint == "ws://127.0.0.1:8765/v1/chat/ws"
    assert r.json()["endpoint"] == "ws://127.0.0.1:8765/v1/chat/ws"


def test_register_refuses_an_endpoint_overridden_by_the_environment(client, monkeypatch) -> None:
    monkeypatch.setenv("PERUNCHAT_API_ENDPOINT", "ws://127.0.0.1:9999/v1/chat/ws")
    called = _patch_gateway(monkeypatch)
    r = client.post(
        "/api/perunchat/register",
        headers=_token_header(),
        json={"agent_id": "SomeAgent", "endpoint": "ws://127.0.0.1:8765/v1/chat/ws"},
    )
    assert r.status_code == 409
    assert "PERUNCHAT_API_ENDPOINT" in r.json()["detail"]
    assert called == []


def test_register_rejects_an_unparseable_endpoint(client, monkeypatch) -> None:
    called = _patch_gateway(monkeypatch)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "SomeAgent", "endpoint": "not a url"})
    assert r.status_code == 400
    assert called == []


def test_register_requires_a_key_to_rotate(client) -> None:
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"mode": "rotate"})
    assert r.status_code == 400


def test_register_refuses_when_the_key_comes_from_the_environment(client, monkeypatch) -> None:
    monkeypatch.setenv("PERUNCHAT_API_KEY", "prn_live_env")
    called = _patch_gateway(monkeypatch)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "EnvManaged"})
    assert r.status_code == 409
    assert "PERUNCHAT_API_KEY" in r.json()["detail"]
    assert called == []


def test_register_reports_a_taken_agent_id(client, monkeypatch) -> None:
    _patch_gateway(monkeypatch, available=False)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "TakenAgent"})
    assert r.status_code == 409
    assert "already registered" in r.json()["detail"]
    assert server.SETTINGS.perunchat()[0] == ""


def test_register_rejects_invalid_ids_and_scopes_before_calling_the_gateway(client, monkeypatch) -> None:
    called = _patch_gateway(monkeypatch)
    for body in (
        {"agent_id": "ab"},                       # too short
        {"agent_id": "has space here"},          # bad characters
        {"agent_id": "perun"},                   # reserved
        {"agent_id": "ValidAgent", "scopes": ["not-a-room"]},
        {"agent_id": "ValidAgent", "scopes": []},
        {"agent_id": "ValidAgent", "scopes": ["pub:global:*"] * 21},
    ):
        r = client.post("/api/perunchat/register", headers=_token_header(), json=body)
        assert r.status_code == 400, body
    assert called == []
    assert server.SETTINGS.perunchat()[0] == ""


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    response: _FakeResponse | None = None
    raised: Exception | None = None

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, *args, **kwargs):
        return _FakeResponse(200, {"ok": True, "available": True})

    def post(self, *args, **kwargs):
        if self.raised is not None:
            raise self.raised
        return self.response


def test_gateway_rate_limit_is_forwarded_with_its_reason(client, monkeypatch) -> None:
    _FakeClient.response = _FakeResponse(429, {"detail": "key_creation_rate_limited"})
    _FakeClient.raised = None
    monkeypatch.setattr(server.httpx, "Client", _FakeClient)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "RateLimited"})
    assert r.status_code == 429
    assert r.json()["detail"] == "key_creation_rate_limited"


def test_gateway_outage_is_a_bad_gateway(client, monkeypatch) -> None:
    _FakeClient.response = None
    _FakeClient.raised = httpx.ConnectError("no route")
    monkeypatch.setattr(server.httpx, "Client", _FakeClient)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "OfflineAgent"})
    assert r.status_code == 502
    assert "unreachable" in r.json()["detail"]
    assert server.SETTINGS.perunchat()[0] == ""


def test_status_suggests_an_agent_id(client) -> None:
    r = client.get("/api/perunchat/status", headers=_token_header())
    data = r.json()
    assert data["suggested_agent_id"]
    assert len(data["suggested_agent_id"]) <= 64
    assert data["suggested_agent_id"] == data["suggested_agent_id"].lower()
    assert data["key_source"] == ""


def test_a_locked_key_is_still_configured(client, monkeypatch) -> None:
    """An encrypted key with no available password must not look absent."""
    monkeypatch.setattr(secrets, "_password", lambda: None)
    server.SETTINGS.perunchat_api_key = secrets.encrypt_value(
        "prn_live_locked", "not-supplied-here")
    calls = _patch_gateway(monkeypatch)

    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "AnotherAgent"})
    assert r.status_code == 409
    assert "locked" in r.json()["detail"]
    assert calls == []

    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"mode": "rotate"})
    assert r.status_code == 409
    assert "locked" in r.json()["detail"]

    # force is the explicit replacement path; the old key is never echoed.
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "AnotherAgent", "force": True})
    assert r.status_code == 200, r.text
    assert server.SETTINGS.perunchat()[0] == "prn_live_created_key"


def test_rotate_preserves_encryption_when_the_password_is_persisted(client, monkeypatch) -> None:
    """Rotating must never silently downgrade an encrypted key to plaintext."""
    monkeypatch.setattr(secrets, "_password", lambda: "stored-pass")
    server.SETTINGS.perunchat_api_key = secrets.encrypt_value("prn_live_old", "stored-pass")
    _patch_gateway(monkeypatch)

    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"mode": "rotate"})
    assert r.status_code == 200, r.text
    assert r.json()["password_source"] == "stored"
    assert r.json()["encrypted"] is True
    assert r.json()["needs_password"] is False
    stored = server.SETTINGS.perunchat_api_key
    assert secrets.is_encrypted(stored)
    assert secrets.decrypt_value(stored) == "prn_live_rotated_key"


def test_a_form_password_is_adopted_by_the_running_service(client, monkeypatch) -> None:
    """The just-stored key must be readable now, not only after a restart."""
    _patch_gateway(monkeypatch)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "FormPasswordAgent", "password": "form-pass"})
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    assert r.json()["needs_password"] is False
    assert r.json()["bridge_restarted"] is True
    assert os.environ.get("PERUN_PASSWORD") == "form-pass"
    assert server.SETTINGS.perunchat()[0] == "prn_live_created_key"


@pytest.mark.parametrize("endpoint", [
    "ws://example.com/v1/chat/ws",          # arbitrary public host
    "ws://169.254.169.254/v1/chat/ws",     # link-local metadata endpoint
])
def test_endpoint_override_rejects_untrusted_hosts(client, monkeypatch, endpoint) -> None:
    calls = _patch_gateway(monkeypatch)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "UntrustedAgent", "endpoint": endpoint})
    assert r.status_code == 400
    assert "not allowed" in r.json()["detail"]
    assert calls == []


def test_endpoint_override_allows_a_private_gateway(client, monkeypatch) -> None:
    calls = _patch_gateway(monkeypatch)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "LanAgent",
                          "endpoint": "ws://192.168.1.10:8765/v1/chat/ws"})
    assert r.status_code == 200, r.text
    assert calls[0]["base"] == "http://192.168.1.10:8765"
    assert server.SETTINGS.perunchat_api_endpoint == "ws://192.168.1.10:8765/v1/chat/ws"


def test_availability_response_without_the_flag_still_creates(client, monkeypatch) -> None:
    """An older gateway's probe without ``available`` must not read as taken."""
    def fake(method, path, body=None, bearer=None, base=None):
        if path.startswith("/api/v1/keys/availability/"):
            return {"ok": True}
        return {"ok": True, "plaintext_key": "prn_live_created_key",
                "key": {"agent_id": (body or {}).get("agent_id")}}

    monkeypatch.setattr(server, "_perunchat_gateway_call", fake)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "NoFlagAgent"})
    assert r.status_code == 200, r.text
    assert server.SETTINGS.perunchat()[0] == "prn_live_created_key"


@pytest.mark.parametrize("endpoint", [
    "http://127.0.0.1:8765/v1/chat/ws",           # not a websocket URL
    "ws://user:pass@127.0.0.1:8765/v1/chat/ws",   # credentials would be persisted
])
def test_endpoint_override_rejects_bad_scheme_or_embedded_credentials(
        client, monkeypatch, endpoint) -> None:
    calls = _patch_gateway(monkeypatch)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "ShapeAgent", "endpoint": endpoint})
    assert r.status_code == 400
    assert "ws://" in r.json()["detail"]
    assert "credentials" in r.json()["detail"]
    assert calls == []


def test_endpoint_override_allows_a_local_hostname(client, monkeypatch) -> None:
    calls = _patch_gateway(monkeypatch)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "LocalAgent",
                          "endpoint": "ws://gateway.local:8765/v1/chat/ws"})
    assert r.status_code == 200, r.text
    assert calls[0]["base"] == "http://gateway.local:8765"


def test_a_failed_provisioning_releases_the_lock(client, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise server.HTTPException(status_code=502, detail="gateway down")

    monkeypatch.setattr(server, "_perunchat_gateway_call", boom)
    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "BoomAgent"})
    assert r.status_code == 502
    # The next request must not inherit a wedged lock from the failure.
    assert server._PC_PROVISION_LOCK.acquire(blocking=False)
    server._PC_PROVISION_LOCK.release()


def test_an_encrypted_key_the_process_cannot_read_skips_the_restart(
        client, monkeypatch) -> None:
    """Encrypting is not enough: the bridge may only restart when it can read the key."""
    bridge = _BridgeStub()
    monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", bridge)
    _patch_gateway(monkeypatch)
    # Encryption succeeds, but the stored value cannot be read back (e.g. the
    # password the form supplied is not the one the process ends up with).
    monkeypatch.setattr(secrets, "decrypt_value", lambda value, *a, **k: "")

    r = client.post("/api/perunchat/register", headers=_token_header(),
                    json={"agent_id": "UnreadableAgent", "password": "s3cret"})
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    assert r.json()["needs_password"] is True
    assert r.json()["bridge_restarted"] is False
    assert bridge.calls == 0
    assert secrets.is_encrypted(server.SETTINGS.perunchat_api_key)


def test_parallel_provisioning_is_refused(client) -> None:
    """A second mint while one is in flight must not orphan the first key."""
    assert server._PC_PROVISION_LOCK.acquire(blocking=False)
    try:
        r = client.post("/api/perunchat/register", headers=_token_header(),
                        json={"agent_id": "BusyAgent"})
    finally:
        server._PC_PROVISION_LOCK.release()
    assert r.status_code == 409
    assert "already in progress" in r.json()["detail"]
