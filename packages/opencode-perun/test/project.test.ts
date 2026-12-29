import assert from "node:assert/strict";
import { test } from "node:test";

import {
  isPaused,
  isStandalone,
  normalizeDir,
  resolveProject,
  runForSession,
  runPhase,
} from "../src/perun/project.ts";
import type { PerunProject, PerunRun } from "../src/perun/types.ts";

const project = (slug: string, path: string, extra: Partial<PerunProject> = {}): PerunProject => ({
  id: 1,
  slug,
  name: slug,
  path,
  ...extra,
});

const run = (uid: string, extra: Partial<PerunRun> = {}): PerunRun => ({ run_uid: uid, ...extra });

test("normalizeDir folds separators, case and trailing slashes", () => {
  assert.equal(normalizeDir("C:\\Work\\Perun\\"), "c:/work/perun");
  assert.equal(normalizeDir("/home/me/perun//"), "/home/me/perun");
  assert.equal(normalizeDir(""), "");
});

test("resolveProject prefers the nested project", () => {
  const projects = [
    project("parent", "C:/work"),
    project("child", "C:/work/perun"),
    project("other", "C:/work/perun-internal"),
  ];
  assert.equal(resolveProject(projects, "C:\\work\\perun\\src")?.slug, "child");
  assert.equal(resolveProject(projects, "C:/work/perun-internal/x")?.slug, "other");
});

test("resolveProject never matches a sibling prefix", () => {
  const projects = [project("perun", "/home/me/perun")];
  assert.equal(resolveProject(projects, "/home/me/perun-other"), null);
  assert.equal(resolveProject(projects, "/home/me"), null);
  assert.equal(resolveProject(projects, ""), null);
});

test("resolveProject matches the project root itself", () => {
  const projects = [project("perun", "C:/my_apps/perun")];
  assert.equal(resolveProject(projects, "c:\\my_apps\\perun")?.slug, "perun");
});

test("runForSession matches the opencode session id, ignoring blanks", () => {
  const runs = [run("r1", { opencode_session_id: "ses_abc" }), run("r2", { opencode_session_id: " " })];
  assert.equal(runForSession(runs, "ses_abc")?.run_uid, "r1");
  assert.equal(runForSession(runs, "ses_missing"), null);
  assert.equal(runForSession(runs, ""), null);
});

test("runPhase normalizes Perun's vocabulary", () => {
  assert.equal(runPhase(run("a", { status: "running" })), "working");
  assert.equal(runPhase(run("b", { status: "queued" })), "queued");
  assert.equal(runPhase(run("c", { status: "finished", finished_at: 1 })), "done");
  assert.equal(runPhase(run("d", { finished_at: 1 })), "done");
  assert.equal(runPhase(run("e", { status: "weird" })), "unknown");
});

test("standalone and paused read both int and bool spellings", () => {
  assert.equal(isStandalone(run("a", { standalone: 1 })), true);
  assert.equal(isStandalone(run("b", { standalone: true })), true);
  assert.equal(isStandalone(run("c")), false);
  assert.equal(isPaused(project("p", "/p", { work_paused: 1 })), true);
  assert.equal(isPaused(project("p", "/p", { paused: true })), true);
  assert.equal(isPaused(project("p", "/p")), false);
  assert.equal(isPaused(null), false);
});
