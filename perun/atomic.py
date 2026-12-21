"""Atomic replacement that survives a transient Windows lock.

Every durable write in Perun is a temp file plus a rename, so a crash cannot
truncate the real file. The rename itself is the fragile half on Windows: a
destination held open by another process (a read handle has no
``FILE_SHARE_DELETE``) or a freshly written temp file still being scanned by
antivirus makes ``os.replace`` fail with ``ERROR_ACCESS_DENIED`` /
``ERROR_SHARING_VIOLATION`` — both reported as ``PermissionError``. Neither is a
permanent condition, but without a retry the caller sees "your setting was not
saved" and the write is simply lost.

Only ``PermissionError`` is retried. A missing directory or a cross-device rename
fails for good, and pretending otherwise would add latency to a real error.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

#: How many times to try the rename before giving up.
ATTEMPTS = 5

#: Sleep between attempts, in seconds.
DELAY_SECONDS = 0.05


def replace(src: str | bytes | Path, dst: str | bytes | Path, *,
            attempts: int | None = None, delay: float | None = None) -> None:
    """``os.replace(src, dst)``, retrying a transient ``PermissionError``.

    Re-raises the last failure once *attempts* is exhausted, so a genuinely
    locked file still reports an error instead of failing silently. The defaults
    are read at call time, so a test can patch :data:`DELAY_SECONDS` to zero (a
    bound default would freeze the value at import).
    """
    attempts = ATTEMPTS if attempts is None else attempts
    delay = DELAY_SECONDS if delay is None else delay
    for attempt in range(1, attempts + 1):
        try:
            os.replace(src, dst)
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(delay)
        else:
            return
