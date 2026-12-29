/**
 * Session → Perun project, and session → Perun run.
 *
 * The GUI plugin knows a session's `directory` and `sessionID`; Perun knows a
 * project's `path` and a run's `opencode_session_id`. These two pure functions
 * are the whole bridge, and both are wrong in interesting ways if written with
 * `startsWith` alone (sibling directories, drive-letter case, trailing slashes).
 */

import type { PerunProject, PerunRun } from "./types.ts";

export function normalizeDir(dir: string): string {
  if (!dir) return "";
  let out = dir.replace(/\\/g, "/").replace(/\/+$/, "");
  // `C:/Users/x` → `c:/users/x`; case-insensitive only where the OS is.
  out = out.toLowerCase();
  return out;
}

function isWindowsPath(dir: string): boolean {
  return /^[a-z]:\//i.test(dir);
}

/**
 * Longest-prefix match of a session directory against registered project paths.
 *
 * Boundary-safe: `/a/project` must not match `/a/project-other`. A nested
 * project wins over its parent, which is the behaviour every monorepo wants.
 */
export function resolveProject(
  projects: readonly PerunProject[],
  directory: string,
): PerunProject | null {
  const target = normalizeDir(directory);
  if (!target) return null;
  let best: PerunProject | null = null;
  let bestLen = -1;
  for (const project of projects) {
    const root = normalizeDir(project.path ?? "");
    if (!root) continue;
    const matches = target === root || target.startsWith(root.endsWith("/") ? root : `${root}/`);
    if (!matches) continue;
    if (root.length > bestLen) {
      best = project;
      bestLen = root.length;
    }
  }
  return best;
}

/** The run Perun started for this OpenCode session, if any. */
export function runForSession(
  runs: readonly PerunRun[],
  sessionID: string,
): PerunRun | null {
  if (!sessionID) return null;
  const id = sessionID.trim();
  for (const run of runs) {
    if ((run.opencode_session_id ?? "").trim() === id) return run;
  }
  return null;
}

/** `working` | `queued` | `done` — normalizes the vocabulary across rows. */
export function runPhase(run: PerunRun): "working" | "queued" | "done" | "unknown" {
  const raw = String(run.status ?? run.state ?? run.phase ?? "").toLowerCase();
  if (!raw) return run.finished_at ? "done" : "unknown";
  if (/(run|work|active|start|exec)/.test(raw)) return "working";
  if (/(queu|pending|wait)/.test(raw)) return "queued";
  if (/(done|complete|finish|error|fail|cancel|interrupt|stop)/.test(raw)) return "done";
  return "unknown";
}

/** A run started by a TUI launch is user-owned: never offer "Run" for it. */
export function isStandalone(run: PerunRun): boolean {
  return run.standalone === 1 || run.standalone === true;
}

/** Is per-project work paused? Perun stores it as an int or a bool. */
export function isPaused(project: PerunProject | null): boolean {
  if (!project) return false;
  const value = project.work_paused ?? project.paused;
  return value === 1 || value === true;
}
