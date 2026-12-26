"""Write the permission rule that switches a skill or a tool off, and take it back out.

OpenCode has no enable/disable switch: it has permission rules. A ``deny`` hides
a skill from the model and refuses to load it, and for a tool it blocks every
call. The document that holds the rule decides the scope. This module owns that
write; ``skills`` owns which documents count and in what order, so no path is
invented here.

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
  rewrite is plain JSON and those comments are lost;
* a document git ignores is reported as ``ignored`` with a ``warning``, because
  the rule then applies on this machine only and a clone will not have it.
"""

from __future__ import annotations

import fnmatch
import threading
from pathlib import Path
from typing import Any, Iterable

from . import backups, git, opencode_config, skills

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

    A project keeps its rule in the highest-precedence config **inside its own
    tree**: a config in an ancestor is shared by every project under it, and a
    rule written there would deny or allow for all of them while the page says
    "this project". With no config at all, ``.opencode/opencode.json`` is created:
    it is the file OpenCode resolves last among project sources (so it still wins
    over an ancestor's rule), and it leaves a hand-written ``opencode.json`` alone.
    """
    if scope == "global":
        return opencode_config.config_file(), False
    if not project_path:
        raise PermissionWriteError("a project scope needs a project")
    documents = skills.own_project_config_documents(project_path)
    if documents:
        return documents[-1], False
    return skills.project_config_path(Path(project_path)), True


def _matches_id(resource: str, skill_id: str) -> bool:
    return fnmatch.fnmatchcase(skill_id, resource or "")


def _rules_for(rules: Iterable[Any], action: str) -> list[tuple[str, str]]:
    """``(resource, effect)`` for one action's rules in a document's array."""
    out: list[tuple[str, str]] = []
    for rule in rules:
        if isinstance(rule, dict) and rule.get("action") == action:
            out.append((str(rule.get("resource") or ""), str(rule.get("effect") or "").lower()))
    return out


def _is_own_deny_for(rule: Any, action: str, resource: str) -> bool:
    """A deny rule that names **exactly** this resource, not a broader pattern.

    Deleting a wildcard (``*``) or prefix (``audit-*``) rule to unblock one id
    would unblock every other id it covers, so only an exact rule is ever removed.
    A broader one is left in place and an ``allow`` for this id is appended after
    it -- a later rule wins, and the other ids keep the decision it was written for.
    """
    return (
        isinstance(rule, dict)
        and rule.get("action") == action
        and str(rule.get("resource") or "") == resource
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


def _broader_deny_kept(rules: Iterable[Any], action: str, resource: str) -> bool:
    """Whether a deny rule in this document still covers *resource* by pattern.

    Used only for the summary: the caller has already decided to keep it, and the
    page should say that the broader decision is still in force for other ids.
    """
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("action") != action:
            continue
        pattern = str(rule.get("resource") or "")
        if pattern == resource:
            continue
        if str(rule.get("effect") or "").lower() != "deny":
            continue
        if _matches_id(pattern, resource):
            return True
    return False


def _plan(
    rules: list[Any],
    before: list[tuple[str, str, Path]],
    action: str,
    resource: str,
    effect: str,
    scope: str,
    target: Path,
) -> tuple[list[Any] | None, str]:
    """``(new array, summary)``; ``None`` means the file should not be rewritten."""
    if effect == "deny":
        if _scope_effect(before, resource, scope) == "deny":
            return None, "already blocked"
        return list(rules) + [
            {"action": action, "resource": resource, "effect": "deny"}
        ], "blocked"

    without_deny = [rule for rule in rules if not _is_own_deny_for(rule, action, resource)]
    removed = len(rules) - len(without_deny)
    after = _resolved(before, resource, exclude=target, extra=_rules_for(without_deny, action))
    if after != "deny":
        return (without_deny, "removed the block") if removed else (None, "not blocked")

    # Something still denies this id: a broader rule in this document, or a rule
    # in another one. Append an allow for this id (a later rule wins) and leave the
    # broader decision intact for the ids it was actually written for.
    allowed = without_deny + [
        {"action": action, "resource": resource, "effect": "allow"}
    ]
    if _resolved(before, resource, exclude=target, extra=_rules_for(allowed, action)) == "deny":
        raise PermissionWriteError(
            "a project config still denies this, and a project rule is applied "
            "after a global one; unblock it in that project",
            status=409,
            detail="still-blocked",
        )
    summary = "allowed here" if not _broader_deny_kept(rules, action, resource) \
        else "allowed here, the broader rule is untouched"
    return allowed, summary


def write_permission(
    project_path: str | Path | None,
    resource: str,
    *,
    effect: str,
    scope: str,
    action: str = RULE_ACTION,
    force: bool = False,
    reload: bool = True,
) -> dict[str, Any]:
    """Add or remove a ``<action>`` rule for *resource*, returning the new state.

    A skill is the common case (``action="skill"``, resource = its id). A tool
    uses the permission action that gates it and ``resource="*"``, because a tool
    rule has to apply to every call.
    """
    target_resource = str(resource or "").strip()
    effect = str(effect or "").strip().lower()
    scope = str(scope or "").strip().lower()
    action = str(action or "").strip()
    if effect not in ("deny", "allow"):
        raise PermissionWriteError("effect must be 'deny' or 'allow'")
    if scope not in ("global", "project"):
        raise PermissionWriteError("scope must be 'global' or 'project'")
    if not target_resource:
        raise PermissionWriteError("a resource is required")
    if action != RULE_ACTION and action not in skills.BLOCKABLE_ACTIONS:
        raise PermissionWriteError(f"Perun will not write a rule for action {action!r}")
    if scope == "project" and not project_path:
        raise PermissionWriteError("a project scope needs a project")

    target, creating = target_document(project_path, scope)
    # Ask git once, before the write: a document git ignores makes this a
    # local-only rule, and a page that showed only "blocked" would be hiding it.
    ignored = git.is_ignored(target)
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

        before = skills.permission_rules(project_path, action=action)
        planned, summary = _plan(rules, before, action, target_resource, effect, scope, target)

        result: dict[str, Any] = {
            "skill": target_resource if action == RULE_ACTION else "",
            "action": action,
            "resource": target_resource,
            "effect": effect,
            "scope": scope,
            "path": str(target),
            "created": False,
            "changed": planned is not None,
            "summary": summary,
            "had_comments": had_comments,
            "ignored": ignored,
            "warning": (
                f"{target} is ignored by git, so this rule applies on this machine "
                "only and a fresh clone will not have it"
            ) if ignored else "",
        }
        if planned is not None:
            backups.save_copy(target, label="opencode-config")
            data["permissions"] = planned
            if creating:
                data.setdefault("$schema", "https://opencode.ai/config.json")
            opencode_config.save_config(data, target, backup=False)
            result["created"] = creating

    # Outside the lock: the fresh per-scope state is a read, and asking OpenCode
    # to reload is a subprocess that must not hold every other toggle behind it.
    result["scopes"] = skills.permission_scopes(
        project_path, target_resource, action=action
    )
    if planned is not None and reload:
        result["reloaded"] = bool(opencode_config.reload_opencode().get("ok"))
    return result
