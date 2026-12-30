#!/usr/bin/env node
/**
 * The panel, in a terminal.
 *
 * Prints exactly the payload the GUI panel and title bar read, from a live
 * Perun. It is the prototype's acceptance test: if this is right, the only
 * remaining work on the GUI side is drawing it.
 *
 *   node bin/perun-status.ts              one shot: state, runs, inbox, checks
 *   node bin/perun-status.ts --watch      follow /api/stream
 *   node bin/perun-status.ts --tail       live tail of the first active run
 *   node bin/perun-status.ts --tail <uid> live tail of one run
 *   node bin/perun-status.ts --reply <id> --text "on it"   answer one ask
 *   node bin/perun-status.ts --json       machine-readable
 */

import { PerunService } from "../src/perun/service.ts";
import { deriveView } from "../src/perun/snapshot.ts";
import { tailSummary, type TailLine } from "../src/perun/tail.ts";

const argv = process.argv.slice(2);
const flags = new Set(argv.filter((arg) => arg.startsWith("--")));
const tailIndex = argv.indexOf("--tail");
const tailUid = tailIndex >= 0 ? (argv[tailIndex + 1] ?? "").replace(/^--.*/, "") : "";
const tailing = tailIndex >= 0;
const asJson = flags.has("--json");
const watch = flags.has("--watch");
const replyId = numberAfter(argv, "--reply");
const replyText = stringAfter(argv, "--text");

const service = new PerunService();
await service.start();

// `--reply <id> --text "..."`: the operator's answer, through the same method the
// panel calls. It is one of the plugin's two mutations (the other is Stop), so it
// gets a CLI path too — an untested mutation is how a plugin turns into an actor by
// accident.
if (replyId !== null) {
  const result = await service.attentionReply({ id: replyId, text: replyText ?? "" });
  console.log(asJson ? JSON.stringify(result, null, 2) : `reply #${result.id}: ${result.ok ? (result.closed ? "sent, ask closed" : "sent") : result.reason}`);
  service.stop();
  process.exit(result.ok ? 0 : 1);
}

const inbox = service.attention({ limit: 10 });

if (asJson) {
  const payload: Record<string, unknown> = {
    status: service.status(),
    overview: service.overview(),
    attention: inbox,
  };
  if (tailing) {
    const runUid = tailUid || service.runs({ limit: 1 }).runs[0]?.runUid || "";
    payload.run = runUid;
    // The stream is asynchronous, so a one-shot JSON dump has to give it a
    // moment; an empty `lines` array here would look like "no output".
    if (runUid) {
      let page = service.runTail({ runUid, limit: 50 });
      const deadline = Date.now() + 3000;
      while (page.lines.length === 0 && page.open && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 50));
        page = service.runTail({ runUid, cursor: page.cursor, limit: 50 });
      }
      payload.tail = page;
    } else {
      payload.tail = null;
    }
  }
  console.log(JSON.stringify(payload, null, 2));
  service.stop();
  process.exit(0);
}

const view = deriveView(service.state);
const status = service.status();
console.log(`Perun ${status.version || "?"}  ${status.baseUrl || "(not resolved)"}`);
console.log(`  state      ${view.status}`);
console.log(`  projects   ${view.projects}`);
console.log(`  runs       ${view.activeRuns}${view.workingProjects.length ? ` (${view.workingProjects.join(", ")})` : ""}`);
console.log(`  attention  ${view.attention}`);
if (view.pausedProjects.length) console.log(`  paused     ${view.pausedProjects.join(", ")}`);
console.log(`  spend      ${view.spend || "(usage unavailable)"}`);
console.log(`  detail     ${view.detail}`);

const runs = service.runs({ limit: 5 }).runs;
if (runs.length) {
  console.log("\nruns");
  for (const run of runs) {
    console.log(`  ${run.phase.padEnd(8)} ${run.runUid}  ${run.slug || "(no project)"}  ${run.prompt.slice(0, 60)}`);
  }
}

if (inbox.items.length) {
  console.log("\nattention");
  for (const item of inbox.items) {
    const where = item.targetKind ? ` [${item.targetKind}${item.targetId ? `:${item.targetId}` : ""}]` : "";
    console.log(`  #${String(item.id).padEnd(4)} ${item.kind.padEnd(10)} ${formatAge(item.ageSeconds)}  ${item.title}${where}`);
  }
  console.log(`  answer one with: --reply <id> --text "..."`);
}

const checks = service.state.projects[0]?.slug;
if (checks) {
  const list = await service.checks({ slug: checks });
  if (list.checks.length) {
    console.log(`\nchecks (${checks})`);
    for (const check of list.checks) {
      console.log(`  ${check.lastStatus.padEnd(8)} ${check.name}`);
    }
  }
}

if (tailing) {
  await followTail(tailUid || runs[0]?.runUid || "");
} else if (watch) {
  console.log("\n--- following /api/stream (ctrl-c to stop) ---");
  service.subscribe((state) => {
    const next = deriveView(state);
    const stamp = new Date().toISOString().slice(11, 19);
    console.log(`${stamp} #${state.seq} ${next.status.padEnd(8)} ${next.detail}`);
  });
  await new Promise(() => {});
} else {
  service.stop();
}

/**
 * Read the tail the way the panel will: open it once, then ask only for what is
 * newer than the last cursor. That makes the cursor path part of the acceptance
 * test instead of an untested field.
 */
async function followTail(runUid: string): Promise<void> {
  if (!runUid) {
    console.log("\nno active run to tail");
    service.stop();
    return;
  }
  let cursor = "";
  let printed = 0;

  const drain = (): boolean => {
    const slice = service.runTail({ runUid, cursor, limit: 400 });
    for (const line of slice.lines) printLine(line);
    printed += slice.lines.length;
    cursor = slice.cursor;
    if (slice.dropped > 0 && printed <= slice.lines.length + slice.dropped) {
      console.log(`  (${slice.dropped} line${slice.dropped === 1 ? "" : "s"} scrolled off)`);
    }
    return !slice.open && slice.lines.length === 0;
  };

  console.log(`\n--- tail ${runUid} (ctrl-c to stop) ---`);
  const first = service.runTail({ runUid, cursor, limit: 400 });
  for (const line of first.lines) printLine(line);
  printed += first.lines.length;
  cursor = first.cursor;
  if (!first.open && first.lines.length === 0) {
    console.log("  (nothing to show; the run has ended)");
    service.stop();
    return;
  }

  await new Promise<void>((resolve) => {
    const stop = service.subscribeTails(() => {
      if (drain()) {
        const summary = tailSummary(service.currentTail(runUid));
        if (summary) console.log(`  (done: ${summary})`);
        stop();
        service.stop();
        resolve();
      }
    });
    if (!first.open) {
      stop();
      service.stop();
      resolve();
    }
  });
}

function printLine(line: TailLine): void {
  const stamp = new Date(line.at).toISOString().slice(11, 19);
  const tag = line.kind === "tool" ? "tool " : line.kind === "error" ? "err  " : line.kind.padEnd(5);
  console.log(`  ${stamp} ${tag} ${line.text}`);
}

function formatAge(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  return `${Math.round(seconds / 3600)}h`;
}

function numberAfter(args: string[], flag: string): number | null {
  const at = args.indexOf(flag);
  if (at < 0) return null;
  const value = Number(args[at + 1]);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function stringAfter(args: string[], flag: string): string | null {
  const at = args.indexOf(flag);
  return at < 0 ? null : String(args[at + 1] ?? "");
}
