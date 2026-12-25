"""Create a skill where OpenCode will find it.

Block, archive and restore all assume a skill already exists, and the ``catalog``
rows on the Skills page are HTTP catalogs OpenCode fetches itself. This writes a
real ``<id>/SKILL.md`` into a directory Perun already scans, so a new skill shows
up in the same inventory as everything else.

The rules this keeps:

* an id is a directory name and an ``@mention`` at once: lowercase, no spaces
  and no separators, so it cannot escape the skills directory;
* a description is required, because OpenCode does not advertise a skill without
  one -- a skill the model never sees would look broken;
* an id that already exists -- live *or* archived, in either scope -- is refused
  rather than shadowed, and the file that holds it is named;
* the write is a temp file plus ``replace`` inside a directory Perun creates, and
  that directory is removed again when the write fails, so a failure leaves no
  half-skill on a scanned path;
* the scope decides the root: a project skill goes under the project, a global
  one under the global skills directory;
* a path git ignores is reported as ``ignored`` with a warning, because the skill
  then works on this machine only and a fresh clone will not have it.
"""

from __future__ import annotations

import json
import re
import shutil
import threading
from pathlib import Path
from typing import Any

from . import config, git, skills

#: One create at a time: two creates of one id would race between the collision
#: check and the write.
_LOCK = threading.Lock()

#: OpenCode treats a skill id as a directory name and a prompt token, so keep it
#: to what both accept. A leading dot or dash is excluded on purpose.
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

#: Long enough for a real sentence, short enough to stay a one-line advert.
MAX_DESCRIPTION = 1024


class SkillCreateError(RuntimeError):
    """A refusal the dashboard can show, with the HTTP status it maps to."""

    def __init__(self, message: str, *, status: int = 400, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail or message


def _root(project_path: str | Path | None, scope: str) -> Path:
    """The directory a new skill of this scope belongs in."""
    if scope == "global":
        return config.GLOBAL_SKILLS_DIR.expanduser()
    if not str(project_path or "").strip():
        raise SkillCreateError(
            "choose a project for a project skill, or create it globally instead",
            detail="no-project",
        )
    project = Path(str(project_path)).expanduser()
    if not project.is_dir():
        raise SkillCreateError(
            f"{project} is not a directory, so there is nowhere to put the skill",
            status=404,
            detail="no-project",
        )
    return project.resolve() / config.PROJECT_SKILLS_DIR


def _held(project_path: str | Path | None, skill_id: str) -> dict[str, Any] | None:
    """The row already using this id -- live or archived, project or global.

    A project skill shadows a global one with the same id, and an archived skill
    comes back on Restore, so two rows would fight over one name and the page
    could not say which one a task reaches. Refuse and name the file instead.
    """
    for row in skills.discover_skills(project_path):
        if str(row.get("id") or "") == skill_id:
            return row
    return None


def _document(skill_id: str, description: str, body: str) -> str:
    """The SKILL.md text: front matter OpenCode advertises, then the body.

    ``json.dumps`` produces a valid YAML double-quoted scalar, so a description
    with quotes, a colon or a newline cannot break the front matter.
    """
    front = "\n".join([
        "---",
        f"name: {skill_id}",
        f"description: {json.dumps(description, ensure_ascii=False)}",
        "---",
    ])
    body = body.strip("\n").rstrip()
    return front + "\n\n" + body + "\n" if body else front + "\n"


def _write_text(md: Path, text: str) -> None:
    """Write beside the target and replace it, so a reader never sees a partial file."""
    temp = md.with_name(md.name + ".tmp")
    temp.write_text(text, encoding="utf-8", newline="\n")
    temp.replace(md)


def create(project_path: str | Path | None, skill_id: str, description: str,
           body: str = "", *, scope: str = "project") -> dict[str, Any]:
    """Write one new skill and report where it landed.

    The id, the description and the scope are validated before anything touches
    the disk; every refusal names what is wrong, because the page shows the
    message as it is.
    """
    scope = str(scope or "project").strip().lower()
    if scope not in ("project", "global"):
        raise SkillCreateError(f"unknown scope: {scope}", detail="bad-scope")

    skill_id = str(skill_id or "").strip()
    if not ID_PATTERN.match(skill_id):
        raise SkillCreateError(
            "a skill id is a directory name and an @mention at once: use lowercase "
            "letters, digits, dot, dash or underscore, start with a letter or digit, "
            "and keep it to 64 characters",
            detail="bad-id",
        )

    # A multi-line description would be a YAML block scalar; collapse it instead
    # of silently keeping only the first line.
    description = " ".join(str(description or "").split())
    if not description:
        raise SkillCreateError(
            "a description is required: OpenCode does not advertise a skill without "
            "one, so the model would never see it",
            detail="no-description",
        )
    if len(description) > MAX_DESCRIPTION:
        raise SkillCreateError(
            f"the description is longer than {MAX_DESCRIPTION} characters",
            detail="bad-description",
        )

    root = _root(project_path, scope)
    directory = root / skill_id
    md = directory / "SKILL.md"
    text = _document(skill_id, description, str(body or ""))

    with _LOCK:
        held = _held(project_path, skill_id)
        if held is not None:
            where = str(held.get("path") or "").strip()
            state = "archived at" if held.get("archived") else "already exists at"
            raise SkillCreateError(
                f"a skill with id {skill_id} {state} {where or 'elsewhere in this inventory'}; "
                "pick another id, restore it, or edit that one",
                status=409,
                detail="already-exists",
            )
        if directory.exists():
            raise SkillCreateError(
                f"{directory} already exists; pick another id", status=409,
                detail="already-exists",
            )

        root_existed = root.exists()
        directory_existed = directory.exists()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            _write_text(md, text)
        except OSError as exc:
            if not directory_existed:
                shutil.rmtree(directory, ignore_errors=True)
            if not root_existed:
                try:
                    root.rmdir()
                except OSError:
                    pass
            raise SkillCreateError(f"could not write {md}: {exc}", status=500,
                                   detail="write") from exc

    row = _held(project_path, skill_id) or {}
    ignored = git.is_ignored(md)
    return {
        "id": skill_id,
        "path": str(md),
        "root": str(root),
        "scope": scope,
        "created": True,
        "advertised": row.get("advertised"),
        "ignored": ignored,
        "warning": (
            f"{md} is ignored by git, so this skill exists on this machine only and "
            "a fresh clone will not have it"
        ) if ignored else "",
    }
