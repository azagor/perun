"""Handing a file to the agent as a path, because a bitmap cannot survive a long session."""

from __future__ import annotations

import subprocess

from perun import attachments


def test_a_chosen_file_comes_back_as_an_absolute_path(tmp_path, monkeypatch):
    target = tmp_path / "shot.png"
    target.write_bytes(b"\x89PNG\r\n")
    monkeypatch.setattr(attachments.os, "name", "nt")

    result = attachments.pick_file(runner=lambda script: f'"{target}"\n')

    assert result["ok"] is True
    assert result["path"] == str(target), "the dialog's quotes are not part of the path"
    assert result["name"] == "shot.png"


def test_cancelling_the_dialog_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments.os, "name", "nt")

    result = attachments.pick_file(runner=lambda script: "")

    assert result["ok"] is False
    assert result["cancelled"] is True
    assert result["reason"] == "cancelled"


def test_a_file_that_vanished_between_dialog_and_answer_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments.os, "name", "nt")

    result = attachments.pick_file(runner=lambda script: str(tmp_path / "gone.png"))

    assert result["ok"] is False
    assert "not a file" in result["reason"]


def test_an_unanswered_dialog_is_a_reason_not_an_exception(monkeypatch):
    monkeypatch.setattr(attachments.os, "name", "nt")

    def boom(script):
        raise subprocess.TimeoutExpired("dialog", 1)

    result = attachments.pick_file(runner=boom)

    assert result["ok"] is False
    assert "not answered in time" in result["reason"]


def test_the_filter_offers_images_first():
    assert attachments.FILTERS[0].startswith("Files (*.png")
    assert any("Images" in f for f in attachments.FILTERS)


def test_another_platform_says_what_to_do_instead(monkeypatch):
    monkeypatch.setattr(attachments.os, "name", "posix")

    result = attachments.pick_file(runner=lambda script: "/tmp/x.png")

    assert result["ok"] is False
    assert "paste the file's path" in result["reason"]


def test_the_route_returns_the_path_for_the_composer(monkeypatch):
    from perun import server

    monkeypatch.setattr(server.attachments, "pick_file",
                        lambda **k: {"ok": True, "path": "C:/shots/a.png", "name": "a.png"})

    assert server.api_pick_attachment() == {
        "ok": True, "path": "C:/shots/a.png", "name": "a.png"}
