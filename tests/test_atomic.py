"""Tests for the shared atomic replace helper."""
from __future__ import annotations

import os

import pytest

from perun import atomic


def test_a_transient_lock_is_retried_and_the_file_lands(tmp_path, monkeypatch):
    """Windows reports a reader holding the destination as ``PermissionError``."""
    monkeypatch.setattr(atomic, "DELAY_SECONDS", 0)
    target = tmp_path / "config.json"
    target.write_text("old\n", encoding="utf-8")
    tmp = tmp_path / "config.json.abcd.tmp"
    tmp.write_text("new\n", encoding="utf-8")
    real_replace = os.replace
    attempts = []

    def flaky(src, dst):
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError(13, "being used by another process", str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(atomic.os, "replace", flaky)

    atomic.replace(tmp, target)

    assert len(attempts) == 3
    assert target.read_text(encoding="utf-8") == "new\n"
    assert not tmp.exists()


def test_a_permanent_lock_still_raises_after_the_last_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic, "DELAY_SECONDS", 0)
    attempts = []

    def locked(src, dst):
        attempts.append(1)
        raise PermissionError(13, "locked", str(dst))

    monkeypatch.setattr(atomic.os, "replace", locked)

    with pytest.raises(PermissionError):
        atomic.replace(tmp_path / "a.tmp", tmp_path / "a.json")

    assert len(attempts) == atomic.ATTEMPTS


def test_an_error_that_cannot_be_transient_is_not_retried(tmp_path, monkeypatch):
    """A missing directory or a cross-device rename must fail immediately."""
    monkeypatch.setattr(atomic, "DELAY_SECONDS", 0)
    attempts = []

    def missing(src, dst):
        attempts.append(1)
        raise FileNotFoundError(2, "no such file or directory", str(src))

    monkeypatch.setattr(atomic.os, "replace", missing)

    with pytest.raises(FileNotFoundError):
        atomic.replace(tmp_path / "a.tmp", tmp_path / "a.json")

    assert len(attempts) == 1


def test_the_defaults_are_bounded_and_short():
    """A retry loop that sleeps for seconds would be worse than the failure."""
    assert 2 <= atomic.ATTEMPTS <= 10
    assert atomic.ATTEMPTS * atomic.DELAY_SECONDS < 1.0
