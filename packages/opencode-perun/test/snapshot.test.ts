import assert from "node:assert/strict";
import { test } from "node:test";

import {
  applyEvent,
  deriveView,
  emptyState,
  heartbeatStale,
  reconcile,
  withActiveRuns,
  withAttention,
  withProjects,
  withUsage,
} from "../src/perun/snapshot.ts";
import type { PerunAttentionItem, PerunRun, PerunUsage } from "../src/perun/types.ts";

const run = (uid: string, extra: Partial<PerunRun> = {}): PerunRun => ({ run_uid: uid, ...extra });

test("an open frame marks Perun reachable and bumps the sequence", () => {
  const state = applyEvent(emptyState(), { type: "open" });
  assert.equal(state.reachable, true);
  assert.equal(state.seq, 1);
});

test("an unmodelled event still counts as liveness", () => {
  const start = { ...emptyState(), reachable: true, lastEventAt: 0 };
  const state = applyEvent(start, { type: "activity", id: 5 }, 1234);
  assert.equal(state.seq, 1);
  assert.equal(state.lastEventAt, 1234);
});

test("a run event adds an unknown run and a completion removes it", () => {
  let state = withActiveRuns(emptyState(), []);
  state = applyEvent(state, { type: "run.state", run_uid: "r1", status: "running" });
  assert.deepEqual(state.activeRuns.map((r) => r.run_uid), ["r1"]);

  state = applyEvent(state, { type: "run.state", run_uid: "r1", status: "finished" });
  assert.deepEqual(state.activeRuns, []);
});

test("a completion for a run we never saw does not invent it", () => {
  const state = applyEvent(emptyState(), { type: "run.state", run_uid: "ghost", status: "cancelled" });
  assert.deepEqual(state.activeRuns, []);
});

test("attention is de-duplicated by id and capped", () => {
  const items: PerunAttentionItem[] = Array.from({ length: 60 }, (_, i) => ({ id: i + 1 }));
  const state = withAttention(emptyState(), [...items, { id: 7 }]);
  assert.equal(state.attention.length, 50);
  assert.equal(new Set(state.attention.map((i) => i.id)).size, 50);
});

test("reconcile replaces the lists it is given and leaves the rest alone", () => {
  const base = withProjects(emptyState(), [{ id: 1, slug: "perun", name: "Perun", path: "/p" }]);
  const next = reconcile(base, { runs: [run("r1", { status: "running" })] }, 999);
  assert.equal(next.projects.length, 1);
  assert.equal(next.activeRuns.length, 1);
  assert.equal(next.lastEventAt, 999);
});

test("heartbeat staleness is reachability-aware", () => {
  const offline = emptyState(0);
  assert.equal(heartbeatStale(offline, 1), true);
  const live = { ...offline, reachable: true, lastEventAt: 0 };
  assert.equal(heartbeatStale(live, 1000), false);
  assert.equal(heartbeatStale(live, 90_001), true);
});

const usage: PerunUsage = {
  window_hours: 24,
  totals: { sessions: 5, tokens_in: 127_614_035, tokens_out: 13_359_777, cache_read: 7_030_904_203, cost_usd: 154.0958 },
  by_project: [{ slug: "trading-bot", tokens: 123_764_909, cost: 148.49 }],
  by_provider: [{ provider: "ollama-cloud", tokens: 139_560_506, cost: 154.09 }],
};

test("deriveView: offline wins, then stale, then attention, then working", () => {
  assert.equal(deriveView(emptyState()).status, "offline");

  const reachable = { ...emptyState(), reachable: true };
  assert.equal(deriveView(reachable).status, "idle");
  assert.equal(deriveView(reachable, reachable.lastEventAt + 120_000).status, "stale");

  const working = withActiveRuns(reachable, [
    run("r1", { status: "running", project_slug: "perun" }),
    run("r2", { status: "queued", project_slug: "trading-bot" }),
  ]);
  assert.equal(deriveView(working).status, "working");
  assert.deepEqual(deriveView(working).workingProjects, ["perun", "trading-bot"]);

  const waiting = withAttention(working, [{ id: 1 }, { id: 2 }]);
  assert.equal(deriveView(waiting).status, "waiting");
  assert.match(deriveView(waiting).detail, /2 questions waiting/);
});

test("deriveView reports spend from Perun's totals, not from a guess", () => {
  const state = withUsage({ ...emptyState(), reachable: true }, usage);
  const view = deriveView(state);
  assert.match(view.spend, /^\$154\.10 · 141M tok \/ 24h$/);
});

test("deriveView lists paused projects", () => {
  const state = withProjects({ ...emptyState(), reachable: true }, [
    { id: 1, slug: "paused-one", name: "p", path: "/p", work_paused: 1 },
    { id: 2, slug: "live", name: "l", path: "/l" },
  ]);
  assert.deepEqual(deriveView(state).pausedProjects, ["paused-one"]);
});
