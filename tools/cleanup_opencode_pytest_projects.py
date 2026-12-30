"""Remove the pytest temp projects Perun's old test leak left in OpenCode's store.

OpenCode records a project for every directory it is started in. Before Perun's
test suite was gated, a model save and three TUI tests ran the real CLI/service
inside `%TEMP%\\pytest-of-<user>\\...`, so the desktop app's project picker filled
up with `pytest-123` entries. Nothing points at them: Perun's own database has no
run and no project that references them.

Dry run (the default) only reports. `--apply` first writes a JSON backup of every
row it is about to remove under `%PERUN_HOME%\\backups\\`, then deletes the project
rows in one transaction with foreign keys on, so the cascade takes
`session_v2`/`project_directory`/`permission`/`worktree`/`env_secret` rows with it.
The backup covers the rows this tool knows how to count (`CASCADE_TABLES`); a
future table that references `project` would be deleted by the same cascade
without being in that file, which is fine for pytest temp projects (nothing in
them is worth keeping) but worth knowing before pointing this at real data.

Refuses to touch the database while OpenCode is running (the app or a TUI holds
it), and never VACUUMs: reclaiming the file needs about as much free space as the
database itself and is a separate, deliberate operation.

    python cleanup_opencode_pytest_projects.py            # report only
    python cleanup_opencode_pytest_projects.py --apply    # back up, then delete
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
import sys

DEFAULT_DB = os.path.join(os.path.expanduser("~"), ".local", "share",
                          "opencode", "opencode.db")
CASCADE_TABLES = ("session_v2", "project_directory", "permission", "worktree",
                  "env_secret", "session")


def _norm(path: str) -> str:
    return str(path or "").replace("\\", "/").lower()


def _is_pytest_temp(worktree: str) -> bool:
    text = _norm(worktree)
    return "/temp/pytest-of-" in text or text.startswith("pytest-of-")


def _backup_dir() -> str:
    home = os.environ.get("PERUN_HOME", "").strip() or os.path.join(
        os.path.expanduser("~"), ".perun")
    return os.path.join(home, "backups")


#: This file's name, and the reason it is excluded: the script's own command line
#: contains the word "opencode" (and so does the shell that launched it), so a
#: name match alone would make the tool find *itself* and refuse `--apply` every
#: time, telling the operator to close an app that was never open.
_SELF_MARKER = "cleanup_opencode_pytest_projects"


def _running_opencode() -> list[str]:
    """Processes that would hold the store open, by name (never this one)."""
    found: list[str] = []
    try:
        import psutil
    except Exception:  # pragma: no cover - psutil is installed with Perun
        return found
    mine = os.getpid()
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if int(proc.pid) == mine:
                continue
            name = (proc.info.get("name") or "")
            cmdline = " ".join(proc.info.get("cmdline") or [])
            haystack = (name + " " + cmdline).lower()
            # The marker covers the invoking shell as well: running the script
            # puts its own path in the parent's command line.
            if _SELF_MARKER in haystack:
                continue
            if "opencode" in haystack:
                found.append("%s (pid %s)" % (name or "?", proc.pid))
        except Exception:
            continue
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB, help="OpenCode store path")
    parser.add_argument("--apply", action="store_true",
                        help="delete the rows (a backup is written first)")
    parser.add_argument("--force", action="store_true",
                        help="skip the in-use check (only for a copy of the store)")
    args = parser.parse_args()

    if not os.path.isfile(args.db):
        print("no OpenCode store at %s" % args.db)
        return 2

    running = [] if args.force else _running_opencode()
    if running and args.apply:
        print("OpenCode is running, so the store is in use:")
        for row in running[:8]:
            print("  ", row)
        print("\nClose the desktop app (and any `opencode` terminal), then re-run.")
        return 2
    if running:
        print("note: OpenCode is running (%d process(es)); --apply needs it closed."
              % len(running))

    uri = "file:" + args.db.replace("\\", "/") + ("?mode=rw" if args.apply else "?mode=ro")
    con = sqlite3.connect(uri, uri=True, timeout=30)
    if args.apply:
        # Explicit transaction control: `PRAGMA foreign_keys` only takes effect
        # outside one, and the delete must be all-or-nothing.
        con.isolation_level = None
        con.execute("PRAGMA foreign_keys=ON")

    rows = con.execute("SELECT id, worktree, name FROM project").fetchall()
    doomed = [r for r in rows if _is_pytest_temp(r[1])]
    print("projects in the store: %d" % len(rows))
    print("pytest temp projects:  %d" % len(doomed))
    if doomed:
        for row in doomed[:3]:
            print("   e.g. %s" % row[1])
        print("   last  %s" % doomed[-1][1])

    ids = [r[0] for r in doomed]
    cascaded: dict[str, int] = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for table in CASCADE_TABLES:
            try:
                count = con.execute(
                    "SELECT COUNT(*) FROM %s WHERE project_id IN (%s)" % (table, marks),
                    ids).fetchone()[0]
            except sqlite3.OperationalError:
                continue
            if count:
                cascaded[table] = count
    for table, count in cascaded.items():
        print("  cascade %-20s %d row(s)" % (table, count))

    if not doomed:
        print("\nnothing to do")
        return 0

    if not args.apply:
        print("\ndry run: nothing was changed. Re-run with --apply to remove them.")
        return 0

    # The backup is the deleted rows themselves: a 13 GB file copy would be the
    # alternative, and these rows are a few kilobytes.
    backup: dict[str, object] = {"database": args.db, "projects": [],
                                 "related": {}}
    columns = [r[1] for r in con.execute("PRAGMA table_info(project)")]
    backup["projects"] = [dict(zip(columns, row)) for row in con.execute(
        "SELECT * FROM project").fetchall() if _is_pytest_temp(row[columns.index("worktree")])]
    marks = ",".join("?" * len(ids))
    for table in cascaded:
        cols = [r[1] for r in con.execute("PRAGMA table_info(%s)" % table)]
        backup["related"][table] = [
            dict(zip(cols, row)) for row in con.execute(
                "SELECT * FROM %s WHERE project_id IN (%s)" % (table, marks), ids)]
    os.makedirs(_backup_dir(), exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(_backup_dir(), "opencode-pytest-projects-%s.json" % stamp)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(backup, handle, indent=1)
    print("\nbackup: %s" % path)

    con.execute("PRAGMA foreign_keys=ON")
    try:
        con.execute("BEGIN IMMEDIATE")
        con.executemany("DELETE FROM project WHERE id=?", [(i,) for i in ids])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise

    left = con.execute("SELECT COUNT(*) FROM project").fetchone()[0]
    orphans = 0
    try:
        orphans = con.execute(
            "SELECT COUNT(*) FROM session_v2 WHERE project_id NOT IN "
            "(SELECT id FROM project)").fetchone()[0]
    except sqlite3.OperationalError:
        pass
    print("projects now: %d (removed %d)" % (left, len(rows) - left))
    print("orphaned session_v2 rows: %d" % orphans)
    print("\nThe file does not shrink without VACUUM; the rows are gone either way.")
    return 0 if orphans == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
