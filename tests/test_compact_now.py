"""Compact one session on request: not under a running turn, and say what it did."""

from __future__ import annotations

from perun import context_governor

SESSION = {"id": 5, "opencode_session_id": "ses_x", "cost_usd": 1.5,
           "usage_messages": 12}


class _Api:
    def __init__(self, active: bool = False, boom: str = ""):
        self.active = active
        self.boom = boom
        self.compacted: list[str] = []

    def session_active(self, sid: str) -> bool:
        if self.boom:
            raise RuntimeError(self.boom)
        return self.active

    def compact(self, sid: str) -> dict:
        self.compacted.append(sid)
        return {"id": "msg_summary"}


def _wire(monkeypatch, tokens: int = 170_000) -> dict:
    seen: dict = {}
    monkeypatch.setattr(context_governor.registry, "get_session", lambda pk: dict(SESSION))
    monkeypatch.setattr(
        context_governor.registry, "record_context_event",
        lambda pk, action, **kw: seen.setdefault("row", {"id": 9, "action": action, **kw}))
    monkeypatch.setattr(context_governor.registry, "update_context_event",
                        lambda i, **kw: seen.setdefault("update", kw))
    monkeypatch.setattr(context_governor.registry, "set_context_event_anchor",
                        lambda i, anchor: seen.setdefault("anchor", anchor))
    monkeypatch.setattr(context_governor, "live_context_tokens",
                        lambda api, sid: tokens)
    return seen


def test_a_requested_compaction_records_what_it_saw_and_anchors_the_summary(monkeypatch):
    seen = _wire(monkeypatch)
    api = _Api()

    result = context_governor.compact_now(5, api=api)

    assert result["ok"] is True
    assert result["tokens_before"] == 170_000
    assert result["session"] == "ses_x"
    assert api.compacted == ["ses_x"]
    assert seen["row"]["action"] == "compact-manual", "the automatic ledger is not polluted"
    assert seen["row"]["tokens_before"] == 170_000
    assert seen["row"]["note"] == "requested by the operator"
    assert seen["anchor"] == "msg_summary", "settle() can tell a later turn from this one"


def test_a_working_session_is_refused_rather_than_rewritten_under_a_turn(monkeypatch):
    seen = _wire(monkeypatch)
    api = _Api(active=True)

    result = context_governor.compact_now(5, api=api)

    assert result["ok"] is False
    assert "working" in result["reason"]
    assert api.compacted == [], "nothing was compacted"
    assert "row" not in seen, "a refusal is not a ledger row"


def test_an_unreachable_service_is_a_reason_not_an_exception(monkeypatch):
    _wire(monkeypatch)

    result = context_governor.compact_now(5, api=_Api(boom="connection refused"))

    assert result["ok"] is False
    assert "not reachable" in result["reason"]


def test_a_session_without_an_opencode_id_is_reported(monkeypatch):
    _wire(monkeypatch)
    monkeypatch.setattr(context_governor.registry, "get_session",
                        lambda pk: {"id": pk, "opencode_session_id": ""})

    assert "no OpenCode id" in context_governor.compact_now(5, api=_Api())["reason"]


def test_the_route_reports_a_refusal_instead_of_raising(monkeypatch):
    from perun import server

    monkeypatch.setattr(server.context_governor, "compact_now",
                        lambda pk: {"ok": False, "reason": "the session is working"})

    assert server.api_compact_session(5) == {
        "ok": False, "reason": "the session is working"}
