/**
 * The projection: Perun's state, reduced from HTTP snapshots and SSE deltas.
 *
 * Everything here is pure. That is deliberate — the panel is allowed to render
 * this and nothing else, so a wrong view is a unit test, not a screenshot.
 */

import { runPhase } from "./project.ts";
import type {
  PerunAttentionItem,
  PerunEvent,
  PerunHealth,
  PerunProject,
  PerunRun,
  PerunState,
  PerunUsage,
} from "./types.ts";

export const MAX_ATTENTION = 50;
export const HEARTBEAT_STALE_MS = 90_000;

export function emptyState(now = Date.now()): PerunState {
  return {
    seq: 0,
    reachable: false,
    health: null,
    projects: [],
    activeRuns: [],
    attention: [],
    usage: null,
    staleHeartbeat: false,
    lastEventAt: now,
  };
}

export function withHealth(state: PerunState, health: PerunHealth | null): PerunState {
  return { ...state, reachable: Boolean(health), health, seq: state.seq + 1 };
}

export function withProjects(state: PerunState, projects: PerunProject[]): PerunState {
  return { ...state, projects, seq: state.seq + 1 };
}

export function withUsage(state: PerunState, usage: PerunUsage | null): PerunState {
  return { ...state, usage, seq: state.seq + 1 };
}

export function withActiveRuns(state: PerunState, runs: PerunRun[]): PerunState {
  return {
    ...state,
    activeRuns: runs.map((run) => ({ ...run })),
    seq: state.seq + 1,
  };
}

export function withAttention(state: PerunState, items: PerunAttentionItem[]): PerunState {
  const seen = new Set<number>();
  const attention = items
    .filter((item) => (seen.has(item.id) ? false : (seen.add(item.id), true)))
    .slice(0, MAX_ATTENTION);
  return { ...state, attention, seq: state.seq + 1 };
}

/**
 * Apply one SSE event.
 *
 * `/api/stream` multiplexes run events and the activity feed, and a *run* event
 * also implies "that run just changed" — so an event with a `run_uid` patches
 * the active-run list instead of being dropped as unmodelled. Unknown event
 * types still bump `seq` and `lastEventAt`: silence and "we do not render this"
 * must not look the same to the reconnect watchdog.
 */
export function applyEvent(
  state: PerunState,
  event: PerunEvent,
  now = Date.now(),
): PerunState {
  const next: PerunState = { ...state, seq: state.seq + 1, lastEventAt: now };

  if (event.type === "open") {
    next.reachable = true;
    return next;
  }

  if (event.type === "activity") {
    return next;
  }

  const runUid = typeof event.run_uid === "string" ? event.run_uid : typeof event.run === "string" ? event.run : "";
  if (!runUid) return next;

  const index = next.activeRuns.findIndex((run) => run.run_uid === runUid);
  const status = typeof event.status === "string" ? event.status : "";
  const patch: Partial<PerunRun> = status ? { status } : {};

  if (index >= 0) {
    const updated = { ...next.activeRuns[index], ...patch };
    // A run that reports completion leaves the active list; the reconcile pass
    // is what finally removes it, because events can arrive out of order.
    const runs = runPhase(updated) === "done"
      ? next.activeRuns.filter((run) => run.run_uid !== runUid)
      : next.activeRuns.map((run, i) => (i === index ? updated : run));
    return { ...next, activeRuns: runs };
  }

  if (runPhase({ run_uid: runUid, ...patch }) !== "done") {
    return {
      ...next,
      activeRuns: [...next.activeRuns, { run_uid: runUid, ...patch }],
    };
  }
  return next;
}

/** The net: called on a timer, and after every reconnect. */
export function reconcile(
  state: PerunState,
  snapshot: {
    runs?: PerunRun[];
    attention?: PerunAttentionItem[];
    health?: PerunHealth | null;
  },
  now = Date.now(),
): PerunState {
  let next = state;
  if (snapshot.health !== undefined) next = withHealth(next, snapshot.health);
  if (snapshot.runs) next = withActiveRuns(next, snapshot.runs);
  if (snapshot.attention) next = withAttention(next, snapshot.attention);
  return { ...next, lastEventAt: now };
}

export function heartbeatStale(state: PerunState, now = Date.now()): boolean {
  if (!state.reachable) return true;
  return now - state.lastEventAt > HEARTBEAT_STALE_MS;
}

/** Exactly what the panel and the title bar read. No business logic in the view. */
export interface PerunView {
  status: "offline" | "idle" | "working" | "waiting" | "stale";
  version: string;
  projects: number;
  activeRuns: number;
  attention: number;
  workingProjects: string[];
  pausedProjects: string[];
  spend: string;
  detail: string;
}

export function deriveView(state: PerunState, now = Date.now()): PerunView {
  const stale = heartbeatStale(state, now);
  const working = state.activeRuns.filter((run) => runPhase(run) !== "done");
  const workingProjects = [...new Set(working.map((run) => run.project_slug ?? run.project ?? ""))].filter(Boolean);
  const pausedProjects = state.projects
    .filter((p) => p.work_paused === 1 || p.work_paused === true || p.paused === 1 || p.paused === true)
    .map((p) => p.slug);

  const status: PerunView["status"] = !state.reachable
    ? "offline"
    : stale
      ? "stale"
      : state.attention.length > 0
        ? "waiting"
        : working.length > 0
          ? "working"
          : "idle";

  const cost = Number(state.usage?.totals?.cost_usd ?? 0);
  const tokens =
    Number(state.usage?.totals?.tokens_in ?? 0) + Number(state.usage?.totals?.tokens_out ?? 0);
  const spend = state.usage
    ? `$${cost.toFixed(2)} · ${formatTokens(tokens)} tok / ${state.usage.window_hours}h`
    : "";

  return {
    status,
    version: state.health?.version ?? "",
    projects: state.projects.length,
    activeRuns: working.length,
    attention: state.attention.length,
    workingProjects,
    pausedProjects,
    spend,
    detail: describe({ status, workingProjects, attention: state.attention.length, spend }),
  };
}

function describe(v: { status: string; workingProjects: string[]; attention: number; spend: string }): string {
  switch (v.status) {
    case "offline":
      return "Perun is not running";
    case "stale":
      return "Perun is not answering";
    case "waiting":
      return `${v.attention} question${v.attention === 1 ? "" : "s"} waiting`;
    case "working":
      return v.workingProjects.length ? `working: ${v.workingProjects.join(", ")}` : "a run is active";
    default:
      return v.spend ? `idle · ${v.spend}` : "idle";
  }
}

function formatTokens(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) return "0";
  if (tokens >= 1_000_000) return `${Math.round((tokens / 1_000_000) * 10) / 10}M`;
  if (tokens >= 1_000) return `${Math.round(tokens / 1_000)}k`;
  return String(Math.round(tokens));
}
