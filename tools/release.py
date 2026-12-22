"""Perun release automation.

Steps covered:
1. Validate both repos (public perun + private perun_internal) exist and are clean-ish.
2. Bump version in perun/__init__.py.
3. Move Unreleased -> vX.Y.Z in docs/CHANGELOG.md and update docs/TECHNICAL_DOCUMENTATION.md.
4. Sync internal project content to perun_internal via tools/sync-internal.py --reverse.
5. Commit both repos, tag public, push public master+tag and internal master.

The private owner-workspace marker (``.perun/owner-workspace``) is verified
before anything is written and again after the reverse sync: it is what keeps
the hidden Perun control project visible on the owner's dashboard. It travels
through ``perun_internal`` only - the public repo gitignores it and every
installer excludes ``.perun``.

Usage:
    python tools/release.py 0.8.24 "Release summary here"
    python tools/release.py 0.8.24 --dry-run

Requires git, Python, and the perun_internal companion repo at ../perun_internal.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

PUBLIC = Path(__file__).resolve().parent.parent
INTERNAL = PUBLIC.parent / "perun_internal"

# Files that must stay in sync between the two repos.
INTERNAL_ITEMS = [
    "perun.md",
    "AGENTS.md",
    "README.md",
    "docs",
    ".perun",
    ".opencode",
    ".github/workflows/release.yml",
]

#: The test command a release runs before it touches a single file.
TEST_COMMAND = [sys.executable, "-m", "pytest", "tests/"]

#: The private overlay's owner-workspace marker. The hidden control project is
#: listed only where this file exists, so a release must never drop it. It is
#: shipped by ``perun_internal``, gitignored in the public repo, and excluded
#: from every installer (``.perun`` is in PerunSetup.iss's Excludes list).
OWNER_MARKER = Path(".perun") / "owner-workspace"


def check_owner_marker() -> bool:
    """Abort the release when the owner-workspace marker would be lost.

    ``sync_to_internal(..., --reverse --force)`` copies ``PUBLIC/.perun`` over
    ``INTERNAL/.perun``; if the workspace marker is gone, the sync would delete
    it in the private repo too and the owner's own dashboard would hide the
    control project after the upgrade.
    """
    path = PUBLIC / OWNER_MARKER
    if path.is_file():
        return True
    print(f"[ERR] Missing {path}", file=sys.stderr)
    print("      This private marker keeps the hidden Perun control project on "
          "the owner's dashboard.", file=sys.stderr)
    print("      Restore it from perun_internal first: "
          "python ../perun_internal/tools/sync-internal.py --force", file=sys.stderr)
    return False


def verify_internal_marker() -> bool:
    """The reverse sync must have carried the owner marker into perun_internal."""
    path = INTERNAL / OWNER_MARKER
    if path.is_file():
        return True
    print(f"[ERR] {path} did not survive the sync; aborting before commit/tag.",
          file=sys.stderr)
    return False


def run(cmd: list[str], cwd: Path | None = None, check: bool = True,
        echo: bool = False) -> str:
    """Run a command and return stdout.

    *echo* streams the command's own output into the release log instead of
    capturing it. Most steps are silent helpers whose stdout the caller reads, so
    this is off by default — but a step whose *result* the operator has to be able
    to see (the test suite's summary, the docs audit's findings) needs it. Without
    it the output was captured and thrown away: v0.22.1's log printed
    "Running test suite..." and then nothing, because a successful command only
    ever had its ``stderr`` shown.
    """
    if echo:
        # The parent's own prints are buffered while the child writes straight to
        # the descriptor, so "[OK] Checking ..." would land after the output it
        # introduces. Flush before handing over.
        sys.stdout.flush()
        result = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, text=True, check=False)
        stdout = ""
    else:
        result = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            text=True,
            capture_output=True,
            check=False,
        )
        stdout = result.stdout
    if check and result.returncode != 0:
        detail = (result.stderr or "").strip()
        print(f"[ERR] {' '.join(cmd)} exited {result.returncode}"
              + (f"\n{detail}" if detail else ""), file=sys.stderr)
        raise SystemExit(1)
    return stdout.strip()


def repo_is_clean(repo: Path) -> bool:
    return run(["git", "status", "--short"], cwd=repo) == ""


def read_file(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def write_file(path: Path, text: str) -> None:
    # ``\n`` explicitly. ``Path.write_text`` passes ``newline=None`` to ``open``,
    # which translates every ``\n`` to ``os.linesep``: on Windows a release left
    # the changelog, the technical docs and CODEMAP in the working tree as CRLF
    # while the committed blob stayed LF (``.gitattributes`` normalises on commit),
    # so ``git status`` reported them modified with an empty diff and exact-string
    # edits against the "modified" files failed until
    # ``tools/normalize_line_endings.py`` was run.
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _replace_or_fail(path: Path, pattern: str, replacement: str,
                     label: str) -> None:
    text = read_file(path)
    new_text, count = re.subn(pattern, replacement, text, count=1)
    if count == 0:
        raise SystemExit(f"[ERR] Could not find {label} in {path}")
    write_file(path, new_text)


def bump_version_sources(version: str) -> None:
    """Keep every shipped version source in sync."""
    _replace_or_fail(
        PUBLIC / "perun" / "__init__.py",
        r'__version__\s*=\s*"[^"]+"',
        f'__version__ = "{version}"',
        "__version__",
    )
    _replace_or_fail(
        PUBLIC / "pyproject.toml",
        r'(?m)^version\s*=\s*"[^"]+"',
        f'version = "{version}"',
        "project version",
    )
    _replace_or_fail(
        PUBLIC / "installer" / "PerunSetup.iss",
        r'#define\s+MyAppVersion\s+"[^"]+"',
        f'#define MyAppVersion "{version}"',
        "MyAppVersion",
    )
    _replace_or_fail(
        PUBLIC / "docs" / "CODEMAP.md",
        r'(`__version__`\s*\(`)"[^"]+"(`\))',
        rf'\1"{version}"\2',
        "CODEMAP __version__",
    )
    print(f"[OK] Bumped version sources to {version}")


UNRELEASED_HEADER = "## Unreleased"
UNRELEASED_PLACEHOLDER = "_No unreleased changes yet._"


def changelog_promotion(text: str) -> tuple[int, int, int, str]:
    """Where the Unreleased body of *text* sits, validated.

    Returns ``(header_start, body_start, body_end, suffix)``. Refuses a file with
    no Unreleased section, and one with two of them in a row — the shape that
    shipped v0.22.6 with empty notes: the body is promoted from the first, which
    held the placeholder, and the real entries stay in the section below.
    """
    header_start = text.find(UNRELEASED_HEADER)
    if header_start == -1:
        raise SystemExit("[ERR] docs/CHANGELOG.md has no ## Unreleased section")

    body_start = header_start + len(UNRELEASED_HEADER)
    next_match = re.search(r"^## ", text[body_start:], re.MULTILINE)
    if next_match is None:
        body_end = len(text)
        suffix = ""
    else:
        body_end = body_start + next_match.start()
        suffix = text[body_end:]

    # A duplicate heading anywhere else in the file is history, not ambiguity.
    if suffix.lstrip("\n").startswith(UNRELEASED_HEADER):
        raise SystemExit(
            "[ERR] docs/CHANGELOG.md has two '## Unreleased' sections in a row; "
            "the body to promote is ambiguous"
        )
    return header_start, body_start, body_end, suffix


def preflight_release_notes() -> None:
    """Refuse a release with nothing to promote, before a single file is written.

    The promotion and bundling guards fire *after* the version sources and the
    changelog have been rewritten. That leaves a tree a rerun cannot clear: the
    promoted ``## v<version>`` section makes the promotion skip itself, and the
    bundle refuses again, so only a manual revert gets past it.
    """
    text = read_file(PUBLIC / "docs" / "CHANGELOG.md")
    _header, body_start, body_end, _suffix = changelog_promotion(text)
    body = text[body_start:body_end].strip()
    if body in ("", UNRELEASED_PLACEHOLDER):
        raise SystemExit(
            "[ERR] docs/CHANGELOG.md has no unreleased notes; refusing to start a "
            "release with nothing to promote"
        )


def changelog_unreleased_to_version(version: str) -> None:
    """Promote the current ``## Unreleased`` body into a new version section.

    The previous implementation replaced only the header, which left the
    unreleased entries below a *new* empty ``## Unreleased`` section and buried
    the actual release notes. This version moves the body into the new version
    section and starts a fresh, empty Unreleased section above it.
    """
    path = PUBLIC / "docs" / "CHANGELOG.md"
    text = read_file(path)
    if f"## v{version}" in text:
        print(f"[WARN] Changelog already has ## v{version}; skipping")
        return
    header_start, body_start, body_end, suffix = changelog_promotion(text)

    body = text[body_start:body_end].strip()
    if body == UNRELEASED_PLACEHOLDER:
        body = ""
    date = datetime.date.today().strftime("%Y-%m-%d")
    new_text = text[:header_start]
    new_text += f"{UNRELEASED_HEADER}\n\n{UNRELEASED_PLACEHOLDER}\n\n"
    new_text += f"## v{version}\n\n*Released {date}.*\n\n"
    if body:
        new_text += body + "\n\n"
    new_text += suffix.lstrip("\n")
    write_file(path, new_text)
    print(f"[OK] Created docs/CHANGELOG.md section for v{version}")


def write_bundled_release_notes(limit: int = 10, *, version: str = "") -> None:
    """Bundle the last releases into the package for installed machines.

    The Windows installer excludes ``docs/``, so the self-update page cannot read
    the changelog there; ``perun/release_notes.json`` ships with the package.

    With *version*, the bundle is refused if that release has no notes: the gate
    runs before the changelog is moved, so an empty section is only visible here.
    """
    # ``python tools/release.py`` puts only ``tools/`` on sys.path, so make the
    # checkout importable instead of relying on PYTHONPATH or an installed copy.
    if str(PUBLIC) not in sys.path:
        sys.path.insert(0, str(PUBLIC))
    from perun.release_notes import _normalized, build_bundled

    text = read_file(PUBLIC / "docs" / "CHANGELOG.md")
    payload = build_bundled(text, limit=limit)
    if version:
        wanted = _normalized(version)
        entry = next(
            (r for r in payload["releases"] if _normalized(str(r.get("version") or "")) == wanted),
            None,
        )
        if entry is None or not str(entry.get("body") or "").strip():
            raise SystemExit(
                f"[ERR] docs/CHANGELOG.md has no notes for v{version}; refusing to "
                "bundle an empty release section"
            )
    write_file(
        PUBLIC / "perun" / "release_notes.json",
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
    )
    print(f"[OK] Bundled {len(payload['releases'])} release(s) into "
          "perun/release_notes.json")


def update_techdoc_latest_release(version: str, summary: str) -> None:
    path = PUBLIC / "docs" / "TECHNICAL_DOCUMENTATION.md"
    text = read_file(path)
    pattern = r"\*\*Latest release:\*\* v[0-9]+\.[0-9]+\.[0-9]+ \([^)]+\)\..*?(?=\n\n|\n\*\*The Context layer)"
    replacement = f"**Latest release:** v{version} (see §15). {summary}"
    new_text, count = re.subn(pattern, replacement, text, count=1)
    if count == 0:
        # Fallback: match the simpler form.
        new_text, count = re.subn(
            r"\*\*Latest release:\*\* v[0-9]+\.[0-9]+\.[0-9]+[^.]*\.",
            f"**Latest release:** v{version} (see §15). {summary}",
            text,
            count=1,
        )
    if count == 0:
        raise SystemExit("[ERR] Could not find **Latest release** line in docs/TECHNICAL_DOCUMENTATION.md")
    write_file(path, new_text)
    print(f"[OK] Updated docs/TECHNICAL_DOCUMENTATION.md latest release to v{version}")


def add_techdoc_revision_entry(version: str, summary: str) -> None:
    path = PUBLIC / "docs" / "TECHNICAL_DOCUMENTATION.md"
    text = read_file(path)
    section = "## 15. Revision history"
    if section not in text:
        raise SystemExit("[ERR] docs/TECHNICAL_DOCUMENTATION.md missing '## 15. Revision history'")
    date = datetime.date.today().strftime("%Y-%m-%d")
    entry = f"\n### {date} — v{version}: {summary}\n"
    new_text = text.replace(section, section + entry, 1)
    write_file(path, new_text)
    print(f"[OK] Added revision entry for v{version}")


def sync_script() -> Path:
    """The internal-sync helper: the private repo's copy, else a workspace one.

    It is version-controlled in ``perun_internal/tools/`` because it moves that
    repo's own content; a copy under the public workspace's ``tools/`` is still
    accepted, because that is where it used to live.
    """
    candidates = (INTERNAL / "tools" / "sync-internal.py",
                  PUBLIC / "tools" / "sync-internal.py")
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise SystemExit(
        "[ERR] Sync script not found. Tried:\n"
        + "\n".join(f"      {path}" for path in candidates))


def docs_gate() -> None:
    """CODEMAP traceability and manifest anchors must pass before a tag exists.

    ``AGENTS.md`` asks for ``perun docs audit`` before tagging, and a tag is
    immutable: a stale CODEMAP entry cannot be repaired afterwards without a new
    release. Audited per project rather than with ``--all``: the control project is
    what a release changes, and an unrelated project's stale docs must not block a
    Perun tag. Both commands are echoed, because what an audit *found* is the
    result — a quiet "[OK]" next to a silently captured report tells the operator
    nothing.
    """
    for argv, label in (
        (["docs", "audit", "perun"], "CODEMAP traceability"),
        (["validate-docs", "perun"], "doc anchors"),
    ):
        print(f"[OK] Checking {label}...")
        run([sys.executable, "-m", "perun", *argv], cwd=PUBLIC, echo=True)


def run_tests() -> None:
    """Run the suite and let its own summary reach the release log.

    ``pytest.ini`` already sets ``addopts = "-q"``, so no second ``-q`` is passed
    (that made it ``-qq`` and suppressed the summary). More importantly the output
    is *echoed*: ``run()`` captures stdout and only shows it on failure, so v0.22.1
    logged "Running test suite..." and then nothing at all — the counts existed and
    were discarded.
    """
    print("[OK] Running test suite...")
    run(TEST_COMMAND, cwd=PUBLIC, echo=True)


def sync_to_internal() -> None:
    script = sync_script()
    print("[OK] Syncing public -> perun_internal...")
    run([sys.executable, str(script), "--reverse", "--force"], cwd=PUBLIC)


def git_commit(repo: Path, message: str) -> None:
    run(["git", "add", "-A"], cwd=repo)
    run(["git", "commit", "-m", message], cwd=repo)
    print(f"[OK] Committed in {repo.name}")


def git_tag(repo: Path, version: str, message: str) -> None:
    run(["git", "tag", "-a", f"v{version}", "-m", message], cwd=repo)
    print(f"[OK] Tagged v{version} in {repo.name}")


def git_push(repo: Path, refs: list[str]) -> None:
    run(["git", "push", "origin", *refs], cwd=repo)
    print(f"[OK] Pushed {', '.join(refs)} from {repo.name}")


def _require_monotonic(version: str) -> None:
    """Refuse a version that is not greater than the highest existing tag.

    v0.19.1 was once released on top of v0.20.1, so the update channel could
    never offer it. Tag history is the only authority here.
    """
    import subprocess as _sp

    try:
        raw = _sp.run(["git", "tag", "--list", "v*"], capture_output=True, text=True,
                      cwd=str(PUBLIC), timeout=30).stdout
    except (OSError, _sp.SubprocessError):
        return
    def num(text: str) -> tuple:
        return tuple(int(part) for part in text.lstrip("v").split(".") if part.isdigit())
    best = max((num(line.strip()) for line in raw.splitlines() if line.strip()), default=())
    if best and num(version) <= best:
        highest = ".".join(str(part) for part in best)
        raise SystemExit(f"[ERR] v{version} is not newer than the highest tag v{highest}; "
                         f"bump above it (tags are immutable)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Perun release automation")
    parser.add_argument("version", help="Version to release, e.g. 0.8.24")
    parser.add_argument("summary", nargs="?", default="", help="Short release summary")
    parser.add_argument("--dry-run", action="store_true", help="Show what would happen without changing files")
    parser.add_argument("--skip-tests", action="store_true", help="Skip running the test suite")
    args = parser.parse_args()
    _require_monotonic(args.version)

    version = args.version.strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        print(f"[ERR] Version must be X.Y.Z, got: {version}", file=sys.stderr)
        return 1

    summary = args.summary.strip() or f"Release v{version}"

    # 1. Validate repos.
    for repo in (PUBLIC, INTERNAL):
        if not (repo / ".git").is_dir():
            print(f"[ERR] Not a git repo: {repo}", file=sys.stderr)
            return 1
    # 1b. The owner-workspace marker must survive the release (it is what keeps
    # the hidden control project visible on the owner's dashboard).
    if not check_owner_marker():
        return 1

    if not repo_is_clean(PUBLIC):
        print("[WARN] Public repo has uncommitted changes.")
        if not args.dry_run:
            if sys.stdin.isatty():
                answer = input("Continue anyway? [y/N]: ").strip().lower()
                if answer not in ("y", "yes"):
                    print("Aborted.")
                    return 1
            else:
                print("Non-interactive mode: aborting due to uncommitted changes.", file=sys.stderr)
                return 1

    # 1c. Nothing to promote? Say so before a single file is rewritten.
    if not args.dry_run:
        preflight_release_notes()

    if not args.skip_tests and not args.dry_run:
        run_tests()
        docs_gate()

    if args.dry_run:
        print(f"[DRY-RUN] Would release v{version}: {summary}")
        print(f"[DRY-RUN] Would run the test suite and the docs audit gate")
        print(f"[DRY-RUN] Would bump perun/__init__.py")
        print(f"[DRY-RUN] Would update docs/CHANGELOG.md and docs/TECHNICAL_DOCUMENTATION.md")
        print(f"[DRY-RUN] Would bundle perun/release_notes.json")
        print(f"[DRY-RUN] Would sync to {INTERNAL} (owner marker: present)")
        print(f"[DRY-RUN] Would commit+tag public, commit internal, push both")
        return 0

    # 2. Bump version.
    bump_version_sources(version)

    # 3. Update docs.
    changelog_unreleased_to_version(version)
    write_bundled_release_notes(version=version)
    update_techdoc_latest_release(version, summary)
    add_techdoc_revision_entry(version, summary)

    # 4. Sync to internal.
    sync_to_internal()
    if not verify_internal_marker():
        return 1

    # 5. Commit public repo.
    public_message = f"Release v{version}\n\n{summary}"
    git_commit(PUBLIC, public_message)
    git_tag(PUBLIC, version, f"Release v{version}: {summary}")

    # 6. Commit internal repo.
    internal_message = f"Sync public v{version}\n\n{summary}"
    git_commit(INTERNAL, internal_message)

    # 7. Push.
    git_push(PUBLIC, ["master", f"v{version}"])
    git_push(INTERNAL, ["master"])

    print(f"\n[OK] Released v{version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
