"""Write the permission rule that switches a skill off, and take it back out.

OpenCode has no enable/disable switch for a skill: it has ``skill`` permission
rules. A ``deny`` hides the skill from the model and refuses to load it, and the
document that holds the rule decides the scope. This module owns that write;
``skills`` owns which documents count and in what order, so no path is invented
here.

The rules this keeps:

* only the ``permissions`` array is touched, and entries that are not ours are
  copied through untouched;
* the write is idempotent -- a second block adds nothing, and a second unblock
  leaves an override in place;
* unblocking is refused when a project config would still deny the skill from a
  global request, because the project document is resolved *after* the global
  one (measured) and a silent no-op would look like a fix;
* a backup goes to ``PERUN_HOME/backups``, never beside the file, which may live
  in a tracked repository;
* a JSONC file with comments is refused unless ``force`` is set, because the
  rewrite is plain JSON and those comments are lost.
"""

from __future__ import annotations

import fnmatch
import threading
from pathlib import Path
from typing import Any, Iterable

from . import backups, opencode_config, skills

#: One write at a time: two toggles would otherwise interleave a read-modify-write
#: and lose a rule.
_LOCK = threading.Lock()

RULE_ACTION = "skill"


class PermissionWriteError(RuntimeError):
    """A refusal the dashboard can show, with the HTTP status it maps to."""

    def __init__(self, message: str, *, status: int = 400, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail or message


def target_document(project_path: str | Path | None, scope: str) -> tuple[Path, bool]:
    """``(path, will_create)`` for the document a rule at *scope* belongs in.

    A project keeps its rule in the highest-precedence config it already has, so
    nothing below it can override the decision. With no config at all,
    ``.opencode/opencode.json`` is created: it is the file OpenCode resolves last
    among project sources, and it leaves a hand-written ``opencode.json`` alone.
    """
    if scope == "global":
        return opencode_config.config_file(), False
    documents = skills.project_config_documents(project_path)
    if documents:
        return documents[-1], False
    return skills.project_config_path(Path(project_path)), True


def _matches_id(resource: str, skill_id: str) -> bool:
    return fnmatch.fnmatchcase(skill_id, resource or "")


def _skill_rules(rules: Iterable[Any]) -> list[tuple[str, str]]:
    """``(resource, effect)`` for the skill rules in one document's array."""
    out: list[tuple[str, str]] = []
    for rule in rules:
        if isinstance(rule, dict) and rule.get("action") == RULE_ACTION:
            out.append((str(rule.get("resource") or ""), str(rule.get("effect") or "").lower()))
    return out


def _is_deny_for(rule: Any, skill_id: str) -> bool:
    return (
        isinstance(rule, dict)
        and rule.get("action") == RULE_ACTION
        and _matches_id(str(rule.get("resource") or ""), skill_id)
        and str(rule.get("effect") or "").lower() == "deny"
    )


def _resolved(
    rules: Iterable[tuple[str, str, Path]],
    skill_id: str,
    *,
    exclude: Path | None = None,
    extra: Iterable[tuple[str, str]] = (),
) -> str:
    """The effect OpenCode would apply, optionally with one document replaced.

    Within a scope the last matching rule wins; across scopes the project wins
    when it has any matching rule, which is the order the resolver showed.
    """
    effects = {"global": "", "project": ""}
    for resource, effect, document in rules:
        if exclude is not None and document == exclude:
            continue
        if _matches_id(resource, skill_id):
            effects[skills.config_scope(document)] = effect
    if exclude is not None:
        scope = skills.config_scope(exclude)
        for resource, effect in extra:
            if _matches_id(resource, skill_id):
                effects[scope] = effect
    return effects["project"] or effects["global"]


def _scope_effect(
    rules: Iterable[tuple[str, str, Path]], skill_id: str, scope: str
) -> str:
    """The last matching rule inside one scope (empty when there is none)."""
    effect = ""
    for resource, value, document in rules:
        if skills.config_scope(document) != scope:
            continue
        if _matches_id(resource, skill_id):
            effect = value
    return effect


def _plan(
    rules: list[Any],
    before: list[tuple[str, str, Path]],
    skill_id: str,
    effect: str,
    scope: str,
    target: Path,
) -> tuple[list[Any] | None, str]:
    """``(new array, summary)``; ``None`` means the file should not be rewritten."""
    if effect == "deny":
        if _scope_effect(before, skill_id, scope) == "deny":
            return None, "already blocked"
        return list(rules) + [
            {"action": RULE_ACTION, "resource": skill_id, "effect": "deny"}
        ], "blocked"

    without_deny = [rule for rule in rules if not _is_deny_for(rule, skill_id)]
    removed = len(rules) - len(without_deny)
    after = _resolved(before, skill_id, exclude=target, extra=_skill_rules(without_deny))
    if after != "deny":
        return (without_deny, "removed the block") if removed else (None, "not blocked")

    if any(effect_name == "allow" for _r, effect_name in _skill_rules(without_deny) if _matches_id(_r, skill_id)):
        return (without_deny, "removed the block") if removed else (None, "already allowed here")

    allowed = without_deny + [
        {"action": RULE_ACTION, "resource": skill_id, "effect": "allow"}
    ]
    if _resolved(before, skill_id, exclude=target, extra=_skill_rules(allowed)) == "deny":
        raise PermissionWriteError(
            "a project config still denies this skill, and a project rule is applied "
            "after a global one; unblock it in that project",
            status=409,
            detail="still-blocked",
        )
    return allowed, "allowed here"


def write_permission(
    project_path: str | Path | None,
    skill_id: str,
    *,
    effect: str,
    scope: str,
    force: bool = False,
    reload: bool = True,
) -> dict[str, Any]:
    """Add or remove a ``skill`` rule for *skill_id*, returning the new state."""
    sid = str(skill_id or "").strip()
    effect = str(effect or "").strip().lower()
    scope = str(scope or "").strip().lower()
    if effect not in ("deny", "allow"):
        raise PermissionWriteError("effect must be 'deny' or 'allow'")
    if scope not in ("global", "project"):
        raise PermissionWriteError("scope must be 'global' or 'project'")
    if not sid:
        raise PermissionWriteError("a skill id is required")
    if scope == "project" and not project_path:
        raise PermissionWriteError("a project scope needs a project")

    target, creating = target_document(project_path, scope)
    with _LOCK:
        try:
            data, target, had_comments = opencode_config.load_config(target)
        except RuntimeError as exc:
            raise PermissionWriteError(str(exc), status=409) from exc
        existing = data.get("permissions")
        if existing is None:
            rules: list[Any] = []
        elif isinstance(existing, list):
            rules = list(existing)
        else:
            raise PermissionWriteError(
                f"{target} has a non-list 'permissions' value; refusing to rewrite it",
                status=409,
                detail="permissions-not-a-list",
            )
        if had_comments and not force:
            raise PermissionWriteError(
                f"{target} contains comments or trailing commas; saving rewrites it as "
                "plain JSON and those are lost",
                status=409,
                detail="comments",
            )

        before = skills.permission_rules(project_path)
        planned, summary = _plan(rules, before, sid, effect, scope, target)

        result: dict[str, Any] = {
            "skill": sid,
            "effect": effect,
            "scope": scope,
            "path": str(target),
            "created": False,
            "changed": planned is not None,
            "summary": summary,
            "had_comments": had_comments,
        }
        if planned is not None:
            backups.save_copy(target, label="opencode-config")
            data["permissions"] = planned
            if creating:
                data.setdefault("$schema", "https://opencode.ai/config.json")
            opencode_config.save_config(data, target, backup=False)
            result["created"] = creating
            if reload:
                result["reloaded"] = bool(opencode_config.reload_opencode().get("ok"))
        result["scopes"] = skills.skill_permission_scopes(project_path, sid)
        return result
