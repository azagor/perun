import assert from "node:assert/strict";
import { mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { PerunService } from "../src/perun/service.ts";
import type { PerunEvent } from "../src/perun/types.ts";
import {
  appendTail,
  emptyTail,
  tailSlice,
  tailSummary,
  TAIL_MAX_LINES,
  TAIL_MAX_TEXT,
  type PerunTail,
} from "../src/perun/tail.ts";

function feed(tail: PerunTail, ...events: PerunEvent[]): PerunTail {
  let next = tail;
  for (const event of events) next = appendTail(next, event).tail;
  return next;
}

test("a text delta becomes one redacted line", () => {
  const tail = feed(emptyTail("r1"), { type: "text", run: "r1", text: "reading files…" });
  assert.equal(tail.lines.length, 1);
  assert.equal(tail.lines[0].kind, "text");
  assert.equal(tail.lines[0].text, "reading files…");
  assert.equal(tail.cursor, "1");
  assert.equal(tail.open, true);
});

test("keep-alives and unknown events change nothing", () => {
  const base = emptyTail("r1");
  for (const event of [{ type: "ping" }, { type: "open" }, { type: "provider.updated" }, {} as PerunEvent]) {
    const result = appendTail(base, event);
    assert.equal(result.appended, 0);
    assert.equal(result.tail, base, "an unmodelled event must not allocate a new tail");
  }
});

test("blank text is not a line", () => {
  const base = emptyTail("r1");
  assert.equal(appendTail(base, { type: "text", text: "   \n" }).appended, 0);
});

test("a tool event reads as tool + status + title", () => {
  const tail = feed(emptyTail("r1"), {
    type: "tool",
    run: "r1",
    tool: "bash",
    status: "completed",
    title: "npm test",
  });
  assert.equal(tail.lines[0].kind, "tool");
  assert.equal(tail.lines[0].text, "bash completed · npm test");
});

test("errors and tool lines are redacted on the way in", () => {
  const tail = feed(
    emptyTail("r1"),
    { type: "error", text: "401 from http://127.0.0.1:8760/api/x?token=s3cret" },
    { type: "tool", tool: "bash", title: "X-Perun-Token: abc123" },
  );
  assert.equal(tail.lines[0].text.includes("s3cret"), false);
  assert.match(tail.lines[0].text, /token=\[redacted\]/);
  assert.equal(tail.lines[1].text.includes("abc123"), false);
});

test("an end closes the tail and still records the reason", () => {
  const tail = feed(emptyTail("r1"), { type: "end", run: "r1", status: "finished" });
  assert.equal(tail.open, false);
  assert.equal(tail.lines[0].kind, "end");
  assert.equal(tail.lines[0].text, "ended (finished)");
});

test("an end without a status still closes the tail", () => {
  const tail = feed(emptyTail("r1"), { type: "queued" }, { type: "end" });
  assert.equal(tail.open, false);
  assert.equal(tail.lines.at(-1)?.text, "ended");
  assert.equal(tail.lines.length, 2);
});

test("the ring evicts but the cursor keeps growing", () => {
  let tail = emptyTail("r1");
  for (let i = 0; i < TAIL_MAX_LINES + 25; i += 1) {
    tail = appendTail(tail, { type: "text", text: `line ${i + 1}` }).tail;
  }
  assert.equal(tail.lines.length, TAIL_MAX_LINES);
  assert.equal(tail.dropped, 25);
  assert.equal(tail.cursor, String(TAIL_MAX_LINES + 25));
  assert.equal(tail.lines.at(-1)?.text, `line ${TAIL_MAX_LINES + 25}`);
});

test("a cursor returns only what is newer", () => {
  const tail = feed(
    emptyTail("r1"),
    { type: "start" },
    { type: "text", text: "one" },
    { type: "text", text: "two" },
  );
  const fresh = tailSlice(tail, "2", 10);
  assert.deepEqual(fresh.lines.map((line) => line.text), ["two"]);
  assert.equal(fresh.cursor, "3");

  assert.deepEqual(tailSlice(tail, undefined, 10).lines.length, 3);
  assert.deepEqual(tailSlice(tail, tail.cursor, 10).lines, []);
});

test("a limit drains from the cursor, oldest first, losing nothing", () => {
  const tail = feed(
    emptyTail("r1"),
    { type: "text", text: "a" },
    { type: "text", text: "b" },
    { type: "text", text: "c" },
  );
  const first = tailSlice(tail, "", 2);
  assert.deepEqual(first.lines.map((line) => line.text), ["a", "b"]);
  assert.equal(first.cursor, "2");

  // The property that matters: successive limited calls see every line once.
  const second = tailSlice(tail, first.cursor, 2);
  assert.deepEqual(second.lines.map((line) => line.text), ["c"]);
  assert.equal(second.cursor, "3");
  assert.deepEqual(tailSlice(tail, second.cursor, 2).lines, []);
});

test("long lines are truncated with an ellipsis", () => {
  const tail = feed(emptyTail("r1"), { type: "text", text: "x".repeat(TAIL_MAX_TEXT + 50) });
  assert.equal(tail.lines[0].text.length, TAIL_MAX_TEXT + 1);
  assert.ok(tail.lines[0].text.endsWith("…"));
});

test("the summary is the last thing that happened, not the reasoning", () => {
  assert.equal(tailSummary(null), "");
  assert.equal(tailSummary(emptyTail("r1")), "waiting for output");
  const tail = feed(
    emptyTail("r1"),
    { type: "tool", tool: "read", status: "completed", title: "server.py" },
    { type: "reasoning", text: "thinking out loud" },
  );
  assert.equal(tailSummary(tail), "read completed · server.py");
  assert.equal(tailSummary(feed(tail, { type: "end", status: "finished" })), "ended (finished)");
});

test("without a resolved Perun there is no tail, and no crash", async () => {
  const home = await mkdtemp(join(tmpdir(), "perun-tail-"));
  const service = new PerunService({ home, env: { PERUN_HOME: home } as NodeJS.ProcessEnv });
  const result = service.runTail({ runUid: "r1" });
  assert.deepEqual(result, {
    runUid: "r1",
    cursor: "0",
    open: false,
    dropped: 0,
    reason: "unreachable",
    lines: [],
  });
  // A caller's cursor survives a call that could not open anything, so a later
  // poll resumes instead of replaying the ring from the start.
  assert.equal(service.runTail({ runUid: "r1", cursor: "42" }).cursor, "42");
  assert.deepEqual(service.runTail({ runUid: "" }).lines, []);
  assert.equal(service.currentTail("r1"), null);
  service.stop();
});
