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


def test_a_measurement_failure_is_a_reason_not_an_exception(monkeypatch):
    """An outage must read like every other branch, not as an HTTP 500."""
    _wire(monkeypatch)
    monkeypatch.setattr(
        context_governor, "live_context_tokens",
        lambda api, sid: (_ for _ in ()).throw(RuntimeError("connection reset")))
    api = _Api()

    result = context_governor.compact_now(5, api=api)

    assert result["ok"] is False
    assert "could not measure" in result["reason"]
    assert api.compacted == []


def test_a_turn_that_starts_during_the_measurement_is_not_compacted_under(monkeypatch):
    """The measurement is a round-trip of its own, so the check is repeated."""
    seen = _wire(monkeypatch)
    api = _Api()
    answers = [False, True]          # idle when asked, working when re-asked

    def active(sid):
        return answers.pop(0) if answers else True

    api.session_active = active  # type: ignore[method-assign]

    result = context_governor.compact_now(5, api=api)

    assert result["ok"] is False
    assert "started working" in result["reason"]
    assert api.compacted == []
    assert "refused" in seen["update"]["note"], "the attempt is recorded as refused"


def test_the_route_reports_a_refusal_instead_of_raising(monkeypatch):
    from perun import server

    monkeypatch.setattr(server.context_governor, "compact_now",
                        lambda pk: {"ok": False, "reason": "the session is working"})

    assert server.api_compact_session(5) == {
        "ok": False, "reason": "the session is working"}


def test_a_manual_compaction_is_settled_so_the_button_can_be_honest(monkeypatch):
    """`settle()` filled only automatic rows, so a manual one stayed incomplete forever."""
    measured: list = []
    monkeypatch.setattr(context_governor.registry, "last_context_event",
                        lambda pk: {"action": "compact-manual", "tokens_after": 0,
                                    "messages_after": 0, "compaction_message_id": ""})
    monkeypatch.setattr(context_governor, "_measure",
                        lambda *a, **k: measured.append(1) or {
                            "tokens": 50_000, "anchor_index": -1, "assistant_index": 0,
                            "assistant_at": 1_000_000_000.0, "compaction_at": 0.0})

    context_governor.settle({"id": 5, "opencode_session_id": "ses_x"}, api=_Api())

    assert measured, "the manual row is measured instead of being ignored"


def test_a_shadow_decision_is_not_settled(monkeypatch):
    """`would-compact` never touched the session, so there is nothing to measure."""
    calls: list = []
    monkeypatch.setattr(context_governor.registry, "last_context_event",
                        lambda pk: {"action": "would-compact", "tokens_after": 0,
                                    "messages_after": 0})
    monkeypatch.setattr(context_governor, "_measure",
                        lambda *a, **k: calls.append(1) or {"tokens": 1})

    assert context_governor.settle({"id": 5, "opencode_session_id": "ses_x"},
                                   api=_Api())["settled"] is False
    assert calls == []


def test_an_outage_at_the_second_check_closes_the_row_as_failed(monkeypatch):
    """The row is written before the call, so a refusal must say so - settle() reads it."""
    seen = _wire(monkeypatch)

    class _Flaky(_Api):
        def __init__(self):
            super().__init__()
            self.asks = 0

        def session_active(self, sid):
            self.asks += 1
            if self.asks == 1:
                return False
            raise RuntimeError("connection reset")

        def compact(self, sid):  # pragma: no cover - must not run
            raise AssertionError("compacted without a second all-clear")

    result = context_governor.compact_now(5, api=_Flaky())

    assert result["ok"] is False
    assert "not reachable" in result["reason"]
    assert seen["update"]["note"].startswith("failed"), seen["update"]


def test_a_failed_or_refused_row_is_never_settled(monkeypatch):
    """Filling an after-value would claim a compaction that did not happen."""
    measured: list = []
    monkeypatch.setattr(context_governor, "_measure",
                        lambda *a, **k: measured.append(1) or {"tokens": 1})

    for note in ("failed: connection reset", "refused: the session started working"):
        monkeypatch.setattr(
            context_governor.registry, "last_context_event",
            lambda pk, n=note: {"action": "compact-manual", "tokens_after": 0,
                                "messages_after": 0, "note": n})
        assert context_governor.settle(
            {"id": 5, "opencode_session_id": "ses_x"}, api=_Api())["settled"] is False

    assert measured == [], "a row that records a failure is not a compaction to measure"
