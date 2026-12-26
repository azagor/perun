"""Move a skill out of every scanned path, and put it back where it was.

Archiving is the only way to switch a skill off without editing a config rule or
a skill body: OpenCode scans a fixed set of sources, so a skill moved to
``skills_archive/`` beside the source it came from is still on disk and invisible
to the model. Perun records the origin in the archive's own index, which is what
lets Restore work after a restart.

The rules this keeps:

* only a directory Perun itself scans may be moved out of; a config-declared
  directory can point at a shared tree, and moving a file out of that would
  remove it for everyone;
* a symlink is refused, never followed -- the link is the thing Perun can move,
  and following it would move the target;
* the archive sits beside its source, so a project's skill stays in that project
  and a global one stays global;
* the index is written after a successful move and undone if it cannot be
  written, so a crash cannot leave a skill nobody can find;
* a restore refuses to overwrite a live skill with the same id, and says where
  the conflict is.
"""

from __future__ import annotations

import datetime
import json
import shutil
import threading
from pathlib import Path
from typing import Any

from . import skills

_LOCK = threading.Lock()

#: Where the origin record lives inside an archive root.
INDEX_NAME = skills.ARCHIVE_INDEX


class ArchiveError(RuntimeError):
    """A refusal the dashboard can show, with the HTTP status it maps to."""

    def __init__(self, message: str, *, status: int = 400, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail or message


def _read_index(root: Path) -> dict[str, Any]:
    path = root / INDEX_NAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_index(root: Path, data: dict[str, Any]) -> None:
    path = root / INDEX_NAME
    root.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def _scanned_roots(project_path: str | Path | None) -> set[Path]:
    return {root.resolve() for root in skills.source_roots(project_path)}


def _live_row(project_path: str | Path | None, skill_id: str) -> dict[str, Any] | None:
    for row in skills.discover_skills(project_path):
        if row.get("id") == skill_id and not row.get("archived"):
            return row
    return None


def _archived_rows(project_path: str | Path | None, skill_id: str) -> list[dict[str, Any]]:
    return [row for row in skills.archived_skills(project_path) if row.get("id") == skill_id]


def _archived_row(project_path: str | Path | None, skill_id: str) -> dict[str, Any] | None:
    rows = _archived_rows(project_path, skill_id)
    return rows[0] if rows else None


def archive(project_path: str | Path | None, skill_id: str) -> dict[str, Any]:
    """Move one skill out of its scanned source, recording where it came from."""
    row = _live_row(project_path, skill_id)
    if row is None:
        if _archived_row(project_path, skill_id) is not None:
            raise ArchiveError(
                f"{skill_id} is already archived.", status=409, detail="already-archived"
            )
        raise ArchiveError(f"unknown skill: {skill_id}", status=404, detail="unknown-skill")
    source = str(row.get("path") or "").strip()
    if not source:
        raise ArchiveError(
            "this skill has no file on disk (it is bundled with OpenCode or comes "
            "from an HTTP catalog), so there is nothing to move. Block it instead.",
            status=409,
            detail="no-file",
        )

    unit = skills.skill_unit(source)
    root = unit.parent.resolve()
    if root not in _scanned_roots(project_path):
        raise ArchiveError(
            f"{unit.parent} is not a directory Perun scans, so it will not move a file "
            "out of it. Block the skill instead.",
            status=409,
            detail="outside-roots",
        )
    if unit.is_symlink():
        raise ArchiveError(
            "this skill is a link; Perun will not follow it. Move the link yourself.",
            status=409,
            detail="symlink",
        )

    with _LOCK:
        archive_root = unit.parent.parent / skills.ARCHIVE_DIRNAME
        destination = archive_root / unit.name
        if destination.exists():
            raise ArchiveError(
                f"{destination} already exists; tidy the archive first.",
                status=409,
                detail="destination-exists",
            )
        try:
            archive_root.mkdir(parents=True, exist_ok=True)
            shutil.move(str(unit), str(destination))
        except OSError as exc:
            raise ArchiveError(f"could not move {unit}: {exc}", status=409) from exc
        try:
            index = _read_index(archive_root)
            index[unit.name] = {
                "id": skill_id,
                "origin": str(unit),
                "archived_at": datetime.datetime.now(datetime.timezone.utc).isoformat(
                    timespec="seconds"
                ),
            }
            _write_index(archive_root, index)
        except OSError as exc:
            shutil.move(str(destination), str(unit))
            raise ArchiveError(
                f"could not record where {unit.name} came from, so the move was undone: {exc}",
                status=500,
                detail="index",
            ) from exc

    return {
        "skill": skill_id,
        "archived": True,
        "path": str(destination),
        "origin": str(unit),
        "archive_root": str(archive_root),
        # The page has to be able to say that this changed the whole machine, not
        # just the project it was clicked from.
        "scope": "global" if skills.path_is_global_source(unit) else "project",
    }


def restore(project_path: str | Path | None, skill_id: str) -> dict[str, Any]:
    """Put an archived skill back where it came from, refusing a collision."""
    rows = _archived_rows(project_path, skill_id)
    if not rows:
        raise ArchiveError(
            f"no archived skill with id {skill_id} in this scope",
            status=404,
            detail="unknown-skill",
        )
    if len(rows) > 1:
        where = ", ".join(sorted(str(r.get("path") or "") for r in rows))
        raise ArchiveError(
            f"{skill_id} is archived in more than one place ({where}); Perun will not "
            "guess which one to restore. Move the right one back yourself.",
            status=409,
            detail="ambiguous",
        )
    row = rows[0]
    origin = str(row.get("origin") or "").strip()
    if not origin:
        raise ArchiveError(
            "Perun has no record of where this skill came from, so it will not guess. "
            "Move it back yourself.",
            status=409,
            detail="origin-unknown",
        )

    live = _live_row(project_path, skill_id)
    if live is not None:
        raise ArchiveError(
            f"a live skill with that id already exists at {live.get('path')}; "
            "remove or rename it first.",
            status=409,
            detail="conflict",
        )

    unit = skills.skill_unit(str(row.get("path") or ""))
    target = Path(origin)
    if target.parent.resolve() not in _scanned_roots(project_path):
        raise ArchiveError(
            f"{target.parent} is no longer a directory Perun scans; not restoring into it.",
            status=409,
            detail="outside-roots",
        )
    if target.exists():
        raise ArchiveError(
            f"{target} is occupied; not overwriting it.", status=409, detail="conflict"
        )

    with _LOCK:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(unit), str(target))
        except OSError as exc:
            raise ArchiveError(f"could not restore {unit}: {exc}", status=409) from exc
        archive_root = Path(str(row.get("archive_root") or unit.parent))
        try:
            index = _read_index(archive_root)
            index.pop(unit.name, None)
            _write_index(archive_root, index)
        except OSError:  # pragma: no cover - the move already succeeded
            pass

    return {
        "skill": skill_id,
        "archived": False,
        "path": str(target),
        "origin": origin,
        "scope": "global" if skills.path_is_global_source(target) else "project",
    }
