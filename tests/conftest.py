"""Pytest configuration — isolate Perun state for every test session.

``perun.config`` resolves ``HOME``/``DB_PATH`` at import time, so the env var
must be set **before** any ``perun`` import. ``conftest.py`` is imported by
pytest before test modules are collected, which gives us the right hook.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

_TEST_HOME = Path(tempfile.mkdtemp(prefix="perun-test-"))
os.environ["PERUN_HOME"] = str(_TEST_HOME)
os.environ["PERUN_ROOTS"] = str(_TEST_HOME)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_db():
    """Recreate the schema and wipe all rows before each test."""
    from perun import db

    db.init_db()
    with db.db() as conn:
        for table in ("bridge_links", "activity", "doc_chunks", "memory",
                      "runs", "sessions", "projects", "context_docs",
                      "secret_store", "project_chats", "action_proposals",
                      "pending_room_deletions", "hitl_nonces", "project_dependencies",
                      "package_transfers", "attention_requests",
                      "attention_deliveries", "attention_outbox", "attention_mutes",
                      "telegram_jobs", "routing_stats",
                      "coroutine_room_outbox", "coroutine_event_deliveries",
                      "coroutine_events", "coroutines", "coroutine_heartbeat",
                      "check_runs", "project_checks", "check_confirmations",
                      "local_ai_jobs", "context_events"):
            conn.execute(f"DELETE FROM {table}")
    yield


@pytest.fixture(autouse=True)
def _roots_include_temp(monkeypatch):
    """Make the search path-gate portable across test trees.

    ``PERUN_ROOTS`` points at the isolated test home, but pytest ``tmp_path``
    and ``workdir`` trees live under the system temp dir — treat the system
    temp dir and the user home as configured roots for each test so single-
    project search tests behave the same on Windows and POSIX. Tests that
    patch ``perun.config.settings`` themselves override this wrapper
    (monkeypatch unwinds in reverse order).
    """
    import dataclasses

    import perun.config as cfg

    real = cfg.settings
    extra = (tempfile.gettempdir(), str(Path.home()))

    def patched():
        s = real()
        add = [e for e in extra if e not in s.roots]
        return dataclasses.replace(s, roots=[*s.roots, *add]) if add else s

    monkeypatch.setattr(cfg, "settings", patched)


@pytest.fixture()
def workdir():
    """A throwaway directory tree for discovery tests."""
    d = Path(tempfile.mkdtemp(prefix="perun-workdir-"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture()
def control_repo(monkeypatch, tmp_path):
    """Point Perun's control plane (the orchestrator project) at a throwaway repo.

    The control plane is identified by its path being ``config.REPO_ROOT``. Tests
    that exercise orchestrator routing redirect it to an empty temp repo so the
    real Perun checkout is never registered, indexed, or executed against.
    """
    from perun import config

    repo = tmp_path / "perun-repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("# Perun control-plane test repo\n", encoding="utf-8")
    (repo / "docs" / "CODEMAP.md").write_text("# test codemap\n", encoding="utf-8")
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    return repo


@pytest.fixture(autouse=True)
def _legacy_runner_for_tests(monkeypatch):
    """Never talk to a live OpenCode service from the test suite.

    The session runner is the production default; tests exercise the CLI path
    (with fake binaries) unless a test opts in explicitly.
    """
    monkeypatch.setenv("PERUN_SESSION_RUNNER", "0")


@pytest.fixture(autouse=True)
def _no_docs_runs_in_tests(monkeypatch):
    """The post-execution /update-docs run must never start inside a test.

    It opens a session against the live service, which would make an executing
    proposal test depend on whatever OpenCode is installed. ``tests/test_docs_sync.py``
    turns the gate back on and injects a fake client instead.
    """
    from perun import docs_sync

    monkeypatch.setattr(docs_sync, "enabled", lambda settings=None: False)


@pytest.fixture(autouse=True)
def _no_live_opencode_presence(monkeypatch):
    """``/api/runs/active`` must not ask this machine's OpenCode service.

    The app-presence probe asks the service which sessions are running so a chat
    started inside the desktop app can light its card. In a test that finds
    whatever the developer happens to be running - including this checkout's own
    chat - so it is off unless a test turns it on and injects a fake client
    (``tests/test_app_surface.py``).
    """
    monkeypatch.setenv("PERUN_APP_PRESENCE", "0")


@pytest.fixture(autouse=True)
def _no_live_opencode_model_probe(monkeypatch):
    """A model save must never spawn the real ``opencode`` CLI from a test.

    ``providers._available_models`` shells out to ``opencode models`` with ``cwd``
    set to the project, and OpenCode records a project for every directory it is
    started in - so each save in a test left a ``pytest-<n>`` entry in the
    operator's own project list. Only the process call is shimmed: a test that
    patches ``_available_models`` or ``providers.subprocess.run`` still gets what
    it asked for (``tests/test_providers.py``).
    """
    from perun import providers

    class _NoCli:
        @staticmethod
        def run(*_args, **_kwargs):
            raise FileNotFoundError("opencode: never spawned from a test")

    monkeypatch.setattr(providers, "subprocess", _NoCli)


@pytest.fixture(autouse=True)
def _no_live_opencode_service(monkeypatch):
    """The default OpenCode client behaves like an unreachable service in a test.

    OpenCode records a project for every directory it is *asked about*, and then
    watches it: that is how the operator's project picker filled with
    ``pytest-<n>`` entries, and why the service kept normalizing the temporary
    ``opencode.json`` files the config tests write (`configuration normalization
    diagnostic` in its log). The individual probes above are gated; this is the
    blanket, so a new test cannot silently write into the operator's OpenCode.

    Replacing the cached client keeps every existing seam working: a test that
    calls ``opencode_api.set_default_api(fake)`` or monkeypatches ``default_api``
    still wins, because this only fills the cache those paths start from.
    """
    from perun import opencode_api

    class _Unreachable:
        ready = False
        base_url = ""

        def close(self) -> None:
            """`set_default_api` closes the client it replaces."""
            return None

        def __getattr__(self, name: str):
            # Only real API methods refuse: dunders and `close` must behave.
            if name.startswith("_"):
                raise AttributeError(name)

            def refuse(*_args, **_kwargs):
                raise opencode_api.OpenCodeUnavailable(
                    "the OpenCode service is not available in tests"
                )

            return refuse

    monkeypatch.setattr(opencode_api, "_DEFAULT_API", _Unreachable())


@pytest.fixture(autouse=True)
def _no_perunchat_bridge_in_tests(monkeypatch):
    """The app lifespan must never dial the PerunChat gateway from a test.

    ``server.PERUNCHAT_BRIDGE`` is a module singleton built from this machine's
    own key, so every ``TestClient`` used to start it: a WebSocket to the real
    gateway, a worker per joined room, and replies posted as the operator's agent
    -- the bridge log shows test-time ``connected as <agent>`` lines. Teardown
    joins those workers with a short timeout, so a worker still blocked on a reply
    survived into the next test and accumulated, and ``stop()`` waited on it
    again. Tests that need a bridge inject their own stub with
    ``monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", ...)``.
    """
    from perun import server

    monkeypatch.setattr(server, "PERUNCHAT_BRIDGE", None)


@pytest.fixture(autouse=True)
def _api_token_header(monkeypatch):
    """Send the local API token on every ``TestClient`` request.

    The server requires ``X-Perun-Token`` for state-changing ``/api/*`` calls
    (the dashboard gets it injected into ``index.html``). Tests create their own
    ``TestClient`` instances, so the header default is applied at the class level
    instead of at ~20 call sites.
    """
    from starlette.testclient import TestClient

    from perun import config

    token = config.api_token()
    original_init = TestClient.__init__

    def patched_init(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        headers = dict(kwargs.get("headers") or {})
        headers.setdefault("X-Perun-Token", token)
        kwargs["headers"] = headers
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", patched_init)
    yield token


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    shutil.rmtree(_TEST_HOME, ignore_errors=True)

