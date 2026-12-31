/**
 * End-to-end against a fake Perun over real HTTP.
 *
 * The tail is the first part of this plugin that is a *stream*, and a stream
 * cannot be honestly unit-tested with a stub object: the reconnect rule, the SSE
 * framing, the 404-on-a-finished-run case and the cursor are all in the wire.
 * So this test stands up the smallest Perun that speaks the same protocol and
 * drives the service through it. No network, no token, no live machine.
 */

import assert from "node:assert/strict";
import { mkdtemp, writeFile } from "node:fs/promises";
import { createServer, type Server, type ServerResponse } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { PerunService } from "../src/perun/service.ts";
import { tailSummary } from "../src/perun/tail.ts";
import { PERUN_RPC } from "../src/rpc.ts";
import { validate } from "./validator.ts";

/** Every method's real output must satisfy the contract it advertises. */
function conforms<M extends keyof typeof PERUN_RPC.methods>(method: M, value: unknown): unknown {
  const schema = (PERUN_RPC.methods[method] as { output?: Record<string, unknown> }).output;
  assert.deepEqual(validate(schema, value), [], `${String(method)} output does not match its schema`);
  return value;
}

const RUN = "run-1";
const STARTED = Date.UTC(2026, 11, 29, 1, 0, 0);

function json(res: ServerResponse, body: unknown): void {
  res.writeHead(200, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
}

function sseHeaders(res: ServerResponse): void {
  res.writeHead(200, {
    "content-type": "text/event-stream",
    "cache-control": "no-cache",
    connection: "keep-alive",
  });
}

function frame(res: ServerResponse, payload: unknown): void {
  res.write(`data: ${JSON.stringify(payload)}\n\n`);
}

/** A run stream that plays its script, then hangs up like Perun does. */
function playRunStream(res: ServerResponse, events: Array<Record<string, unknown>>): void {
  sseHeaders(res);
  let index = 0;
  const tick = setInterval(() => {
    if (index >= events.length) {
      clearInterval(tick);
      res.end();
      return;
    }
    frame(res, events[index]);
    index += 1;
  }, 10);
  res.on("close", () => clearInterval(tick));
}

/** A run that is still going: one line, then silence, so its socket stays open. */
function playLiveRunStream(res: ServerResponse, runUid: string): void {
  sseHeaders(res);
  frame(res, { type: "queued", run: runUid });
  frame(res, { type: "text", run: runUid, text: "still working" });
  res.on("close", () => res.end());
}

interface FakePerun {
  server: Server;
  url: string;
  /** The token header the last mutating request carried. */
  lastToken: () => string;
  /** What the operator answered, empty until Perun accepted a reply. */
  lastAnswer: () => string;
  /** The choice that reached Perun, as `<option>|<confirm>`. */
  lastChoice: () => string;
  /** What the window reported for an app run's tab, null until it reported. */
  appOpened: () => boolean | null;
  /** The run uid that reached Perun's Stop, empty until one did. */
  lastStop: () => string;
}

async function startFakePerun(port = 0): Promise<FakePerun> {
  let lastToken = "";
  let open = true;
  let answered = "";
  /** The choice that reached Perun: `<option>|<confirm>`, empty until one did. */
  let chosen = "";
  /** An app run Perun is waiting to have shown, until the ack clears it. */
  let appPending = true;
  let appOpened: boolean | null = null;
  /** The run uid that reached `/cancel`, empty until one did. */
  let stopped = "";

  const server = createServer((req, res) => {
    const url = new URL(req.url ?? "/", "http://127.0.0.1");
    const path = url.pathname;
    if (req.method !== "GET") lastToken = String(req.headers["x-perun-token"] ?? "");

    if (req.method === "POST" && /^\/api\/attention\/\d+\/reply$/.test(path)) {
      const id = Number(path.split("/")[3]);
      let body = "";
      req.on("data", (chunk) => (body += chunk));
      req.on("end", () => {
        if (id !== 7) {
          res.writeHead(404, { "content-type": "application/json" });
          return res.end(JSON.stringify({ detail: "attention item not found" }));
        }
        answered = String(JSON.parse(body || "{}").text ?? "");
        open = false;
        json(res, { ok: true, item: { id, status: "answered" } });
      });
      return;
    }

    if (req.method === "POST" && /^\/api\/attention\/\d+\/choose$/.test(path)) {
      const id = Number(path.split("/")[3]);
      let body = "";
      req.on("data", (chunk) => (body += chunk));
      req.on("end", () => {
        if (id !== 7) {
          res.writeHead(404, { "content-type": "application/json" });
          return res.end(JSON.stringify({ detail: "attention item not found" }));
        }
        const payload = JSON.parse(body || "{}");
        chosen = `${String(payload.option ?? "")}|${payload.confirm === true}`;
        open = false;
        json(res, { ok: true, item: { id, status: "approved" } });
      });
      return;
    }

    if (req.method === "POST" && /^\/api\/runs\/[^/]+\/app-open$/.test(path)) {
      let body = "";
      req.on("data", (chunk) => (body += chunk));
      req.on("end", () => {
        appOpened = JSON.parse(body || "{}").opened === true;
        if (appOpened) appPending = false;
        json(res, { ok: true, run_uid: path.split("/")[3] });
      });
      return;
    }

    if (req.method === "POST" && /^\/api\/runs\/[^/]+\/cancel$/.test(path)) {
      const uid = path.split("/")[3];
      req.on("data", () => {});
      req.on("end", () => {
        // A run Perun never had: the plugin must report the state, not throw.
        if (uid === "ghost") {
          res.writeHead(404, { "content-type": "application/json" });
          return res.end(JSON.stringify({ detail: "no such run" }));
        }
        stopped = uid;
        if (uid === "app-idle") {
          return json(res, {
            ok: true, cancelled: true, via: "app", interrupted: false, idle: true,
            reason: "that session was not running",
          });
        }
        if (uid === "app-refused") {
          return json(res, {
            ok: true, cancelled: true, via: "app", interrupted: false, idle: false,
            reason: "could not interrupt the session: boom",
          });
        }
        json(res, {
          ok: true,
          cancelled: true,
          via: "app",
          interrupted: true,
          idle: false,
          reason: "",
        });
      });
      return;
    }

    if (path === "/api/health") {
      return json(res, {
        ok: true,
        version: "9.9.9",
        uptime: 42,
        projects: 1,
        active_runs: [RUN],
        home: "/fake",
      });
    }
    if (path === "/api/projects") {
      return json(res, {
        ok: true,
        projects: [{ id: 1, slug: "demo", name: "Demo", path: "/demo", work_paused: 0 }],
      });
    }
    if (path === "/api/runs/active") {
      return json(res, {
        ok: true,
        runs: [
          {
            run_uid: RUN,
            project_slug: "demo",
            status: "running",
            prompt: "do the thing",
            standalone: 1,
            opencode_session_id: "ses_demo",
            surface: "app",
            app_open_at: appPending ? "2026-12-29T01:00:00+00:00" : "",
            started_at: STARTED,
          },
        ],
      });
    }
    if (path === "/api/attention") {
      return json(res, {
        ok: true,
        items: open
          ? [
              {
                id: 7,
                kind: "ask",
                title: "Deploy to prod?",
                body: "Reply yes; token=s3cret",
                target_kind: "project",
                target_id: "demo",
                options: [{ id: "ship", label: "Ship it" }, { label: "Hold" }],
                created_at: STARTED,
                status: "open",
              },
            ]
          : [],
      });
    }
    if (path === "/api/usage") {
      return json(res, {
        window_hours: 24,
        totals: { sessions: 1, tokens_in: 1000, tokens_out: 500, cost_usd: 1.5 },
        by_project: [],
        by_provider: [],
      });
    }
    if (path === "/api/stream") {
      sseHeaders(res);
      frame(res, { type: "open" });
      return; // stays open, like the real multiplexed stream
    }
    if (path === `/api/runs/${RUN}/stream`) {
      return playRunStream(res, [
        { type: "open", run: RUN },
        { type: "queued", run: RUN },
        { type: "start", run: RUN, agent: "build", model: "demo/model" },
        { type: "text", run: RUN, text: "reading files" },
        { type: "tool", run: RUN, tool: "bash", status: "completed", title: "npm test" },
        { type: "error", run: RUN, text: "provider hiccup?token=s3cret" },
        { type: "end", run: RUN, status: "finished" },
      ]);
    }
    if (path.startsWith("/api/runs/") && path.endsWith("/stream")) {
      const uid = decodeURIComponent(path.slice("/api/runs/".length, -"/stream".length));
      if (uid === "ghost") {
        res.writeHead(404, { "content-type": "application/json" });
        return res.end(JSON.stringify({ detail: "no such run" }));
      }
      // A live run nobody has finished: two lines, then an open socket.
      return playLiveRunStream(res, uid);
    }
    res.writeHead(404, { "content-type": "application/json" });
    res.end(JSON.stringify({ detail: "not found" }));
  });

  await new Promise<void>((resolve) => server.listen(port, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("no port");
  return {
    server,
    url: `http://127.0.0.1:${address.port}`,
    lastToken: () => lastToken,
    /** What the operator said, so the test can prove the body reached Perun. */
    lastAnswer: () => answered,
    lastChoice: () => chosen,
    appOpened: () => appOpened,
    lastStop: () => stopped,
  };
}

async function waitFor(check: () => boolean, timeoutMs = 4000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (check()) return;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  throw new Error("timed out waiting for the tail");
}

test("the service reads a live Perun, and the tail follows one run to its end", async () => {
  const fake = await startFakePerun();
  const { server, url } = fake;
  const home = await mkdtemp(join(tmpdir(), "perun-svc-"));
  await writeFile(join(home, "api-token"), "not-used-for-reads\n", "utf8");

  const service = new PerunService({
    home,
    env: { PERUN_URL: url, PERUN_HOME: home } as NodeJS.ProcessEnv,
    reconcileMs: 3_600_000,
  });

  try {
    await service.start();

    const status = service.status();
    conforms("status", status);
    assert.equal(status.reachable, true);
    assert.equal(status.version, "9.9.9");
    assert.equal(status.baseUrl, url);

    const overview = service.overview();
    conforms("overview", overview);
    assert.equal(overview.status, "waiting", "open attention outranks a working run");
    assert.equal(overview.projects, 1);
    assert.equal(overview.activeRuns, 1);
    assert.equal(overview.attention, 1);
    assert.equal(overview.spend, "$1.50 · 2k tok / 24h");
    // The panel's Dashboard button names the overview, so it lands on the overview.
    // An item that needs the operator carries the inbox route itself (below), and
    // landing every press on "Needs you" is what hid the page the button promised.
    assert.equal(overview.dashboard, `${url}/#/dashboard`);

    conforms("runs", service.runs({ limit: 3 }));

    const inbox = service.attention({ limit: 5 });
    conforms("attention", inbox);
    assert.equal(inbox.items.length, 1);
    assert.equal(inbox.items[0].body.includes("s3cret"), false, "the inbox body is redacted");
    assert.equal(inbox.items[0].link, `${url}/#/attention`);
    assert.equal(inbox.items[0].targetKind, "project");
    assert.deepEqual(inbox.items[0].options, ["Ship it", "Hold"],
      "a card's buttons reach the window as labels, so they can be pressed");

    conforms("checks", await service.checks({ slug: "demo" }));

    // A search that cannot run says why: "nothing found" and "no token" are
    // different sentences, and only one of them is the operator's to fix.
    const searched = await service.recall({ query: "anything" });
    conforms("recall", searched);
    assert.deepEqual(searched.facts, []);
    assert.equal(searched.reason, "Perun answered 404");
    assert.equal((await service.recall({ query: "  " })).reason, "an empty query matches nothing");

    // Which project owns a session: by folder when it is known, by the run when
    // the folder is not (a session surface may not know its directory).
    const byFolder = service.projectFor({ directory: "/demo/src" });
    conforms("projectFor", byFolder);
    assert.deepEqual(byFolder, { slug: "demo", name: "Demo", paused: false, runUid: null });

    const byRun = service.projectFor({ directory: "/elsewhere", sessionId: "ses_demo" });
    conforms("projectFor", byRun);
    assert.deepEqual(byRun, { slug: "demo", name: "Demo", paused: false, runUid: RUN });
    assert.equal(service.projectFor({ directory: "/elsewhere" }).slug, null);

    // The tail: one call opens the stream, the rest read the ring.
    const opened = service.runTail({ runUid: RUN });
    conforms("runTail", opened);
    assert.equal(opened.runUid, RUN);
    assert.equal(opened.open, true);

    await waitFor(() => service.currentTail(RUN)?.open === false);

    const full = service.runTail({ runUid: RUN, cursor: "", limit: 400 });
    conforms("runTail", full);
    assert.equal(full.open, false);
    assert.deepEqual(
      full.lines.map((line) => line.kind),
      ["queued", "start", "text", "tool", "error", "end"],
    );
    assert.equal(full.cursor, "6");
    assert.equal(full.dropped, 0);
    assert.match(full.lines[1].text, /started \(build · demo\/model\)/);
    assert.equal(full.lines[3].text, "bash completed · npm test");
    assert.match(full.lines[4].text, /token=\[redacted\]/);
    assert.equal(full.lines[5].text, "ended (finished)");
    assert.equal(tailSummary(service.currentTail(RUN)), "ended (finished)");

    // A cursor makes the call idempotent — the point of the whole design.
    assert.deepEqual(service.runTail({ runUid: RUN, cursor: full.cursor }).lines, []);
    assert.deepEqual(
      service.runTail({ runUid: RUN, cursor: "3" }).lines.map((line) => line.kind),
      ["tool", "error", "end"],
    );

    // A small limit must drain, not skip: six lines read two at a time.
    const seen: string[] = [];
    let cursor = "";
    for (let page = 0; page < 10; page += 1) {
      const slice = service.runTail({ runUid: RUN, cursor, limit: 2 });
      seen.push(...slice.lines.map((line) => line.kind));
      cursor = slice.cursor;
      if (slice.lines.length === 0) break;
    }
    assert.deepEqual(seen, ["queued", "start", "text", "tool", "error", "end"]);

    // A run Perun has never heard of 404s once and is not retried.
    const ghost = service.runTail({ runUid: "ghost" });
    conforms("runTail", ghost);
    assert.equal(ghost.open, true, "subscribing is optimistic");
    await waitFor(() => service.currentTail("ghost")?.open === false);
    assert.deepEqual(service.runTail({ runUid: "ghost" }).lines, []);
    assert.equal(service.runTail({ runUid: "ghost" }).reason, "unknown-run");

    // The reply: the plugin's one mutation, and it carries Perun's token.
    const answered = await service.attentionReply({ id: 7, text: "  ship it  " });
    conforms("attentionReply", answered);
    assert.deepEqual(answered, { ok: true, id: 7, closed: true, reason: "" });
    assert.equal(fake.lastToken(), "not-used-for-reads");
    assert.equal(fake.lastAnswer(), "ship it", "the reply is trimmed, and reaches Perun as typed");

    // Refusals are states with a sentence, not thrown errors.
    assert.equal((await service.attentionReply({ id: 7, text: "   " })).reason, "a reply needs text");
    assert.equal((await service.attentionReply({ id: 999, text: "hi" })).reason, "that ask is gone");
    assert.equal((await service.attentionReply({ id: 0, text: "hi" })).reason, "no attention item selected");

    // A button choice travels the same way, with `confirm` only when the
    // operator confirmed a persistent rule of their own.
    const picked = await service.attentionChoose({ id: 7, option: "Hold", confirm: true });
    conforms("attentionChoose", picked);
    assert.deepEqual(picked, { ok: true, id: 7, closed: true, reason: "" });
    assert.equal(fake.lastChoice(), "Hold|true");
    assert.equal((await service.attentionChoose({ id: 7, option: "  " })).reason,
      "a choice needs an option");
    assert.equal((await service.attentionChoose({ id: 999, option: "approve" })).reason,
      "that ask is gone");
    assert.equal((await service.attentionChoose({ id: 0, option: "approve" })).reason,
      "no attention item selected");

    // Stop is the dashboard card's Stop, here: Perun owns what it means, and the
    // plugin must carry its answer rather than assume it worked.
    const halted = await service.runStop({ runUid: RUN });
    conforms("runStop", halted);
    assert.deepEqual(halted, {
      ok: true,
      runUid: RUN,
      cancelled: true,
      via: "app",
      interrupted: true,
      idle: false,
      reason: "",
    });
    assert.equal(fake.lastStop(), RUN, "the run reaches Perun by uid");
    // `idle` is the only outcome the window half may render as "nothing was
    // running"; a refused interrupt must survive as a failure with its reason.
    const idle = await service.runStop({ runUid: "app-idle" });
    conforms("runStop", idle);
    assert.equal(idle.idle, true);
    assert.equal(idle.interrupted, false);
    const refused = await service.runStop({ runUid: "app-refused" });
    conforms("runStop", refused);
    assert.equal(refused.idle, false);
    assert.equal(refused.interrupted, false);
    assert.match(refused.reason, /could not interrupt/);
    assert.equal((await service.runStop({ runUid: "   " })).reason, "no run selected");
    assert.equal((await service.runStop({ runUid: "ghost" })).reason,
      "that run is no longer in Perun's records");
  } finally {
    service.stop();
    server.closeAllConnections?.();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test("two live tails are the cap: a third freezes the least recently read, ring and cursor intact", async () => {
  const fake = await startFakePerun();
  const home = await mkdtemp(join(tmpdir(), "perun-svc-"));
  await writeFile(join(home, "api-token"), "t\n", "utf8");
  const service = new PerunService({
    home,
    env: { PERUN_URL: fake.url, PERUN_HOME: home } as NodeJS.ProcessEnv,
    reconcileMs: 3_600_000,
  });

  try {
    await service.start();

    // A one-off `perun_tail` call must not be able to starve the panel: with two
    // sockets allowed, opening a third freezes the *oldest*, which is nobody's.
    service.runTail({ runUid: "slow-a" });
    service.runTail({ runUid: "slow-b" });
    await waitFor(() => (service.currentTail("slow-a")?.lines.length ?? 0) > 0);
    await waitFor(() => (service.currentTail("slow-b")?.lines.length ?? 0) > 0);

    const third = service.runTail({ runUid: "slow-c" });
    conforms("runTail", third);
    assert.equal(third.open, true);

    const frozen = service.runTail({ runUid: "slow-a" });
    conforms("runTail", frozen);
    assert.equal(frozen.open, false, "the least recently read stream is the one frozen");
    assert.equal(frozen.reason, "evicted");
    assert.ok(frozen.lines.length > 0, "a frozen tail keeps what it already read");
    assert.equal(frozen.dropped, 0);

    // Reading it again does not duplicate anything: the ring is the same ring.
    const again = service.runTail({ runUid: "slow-a" });
    assert.deepEqual(again.lines.map((line) => line.seq), frozen.lines.map((line) => line.seq));

    // The two most recent are still live.
    assert.equal(service.runTail({ runUid: "slow-b" }).open, true);
    assert.equal(service.runTail({ runUid: "slow-c" }).open, true);
  } finally {
    service.stop();
    fake.server.closeAllConnections?.();
    await new Promise<void>((resolve) => fake.server.close(() => resolve()));
  }
});

test("a plugin that started while Perun was down notices when Perun appears", async () => {
  // A port nobody is listening on yet: the plugin's first resolve has to fail.
  const probe = createServer(() => {});
  await new Promise<void>((resolve) => probe.listen(0, "127.0.0.1", resolve));
  const address = probe.address();
  if (!address || typeof address === "string") throw new Error("no port");
  const port = address.port;
  await new Promise<void>((resolve) => probe.close(() => resolve()));

  const home = await mkdtemp(join(tmpdir(), "perun-svc-"));
  const service = new PerunService({
    home,
    env: { PERUN_URL: `http://127.0.0.1:${port}`, PERUN_HOME: home } as NodeJS.ProcessEnv,
    reconcileMs: 40,
  });
  let emitted = 0;
  service.subscribe(() => (emitted += 1));

  let fake: FakePerun | null = null;
  try {
    await service.start();
    assert.equal(service.status().reachable, false);
    assert.equal(service.overview().status, "offline");

    // Nothing asks the plugin to look again: the reconcile loop alone has to find
    // Perun, or a machine that boots before Perun shows "offline" all day.
    fake = await startFakePerun(port);
    await waitFor(() => service.status().reachable, 6000);
    assert.equal(service.overview().status, "waiting");
    assert.ok(emitted > 0, "a state listener saw the transition, so push has something to push");
  } finally {
    service.stop();
    if (fake) {
      fake.server.closeAllConnections?.();
      await new Promise<void>((resolve) => fake!.server.close(() => resolve()));
    }
  }
});

test("without an api-token a reply names the missing token instead of failing silently", async () => {
  const fake = await startFakePerun();
  const home = await mkdtemp(join(tmpdir(), "perun-svc-"));
  const service = new PerunService({
    home,
    env: { PERUN_URL: fake.url, PERUN_HOME: home } as NodeJS.ProcessEnv,
    reconcileMs: 3_600_000,
  });

  try {
    await service.start();
    const out = await service.attentionReply({ id: 7, text: "yes" });
    conforms("attentionReply", out);
    assert.deepEqual(out, {
      ok: false,
      id: 7,
      closed: false,
      reason: "Perun needs its API token: <PERUN_HOME>/api-token",
    });
  } finally {
    service.stop();
    fake.server.closeAllConnections?.();
    await new Promise<void>((resolve) => fake.server.close(() => resolve()));
  }
});

test("an app run waits in overview.appOpen until a window reports the tab", async () => {
  const fake = await startFakePerun();
  const home = await mkdtemp(join(tmpdir(), "perun-svc-"));
  await writeFile(join(home, "api-token"), "t\n", "utf8");
  const service = new PerunService({
    home,
    env: { PERUN_URL: fake.url, PERUN_HOME: home } as NodeJS.ProcessEnv,
    reconcileMs: 3_600_000,
  });

  try {
    await service.start();
    // The contract, not just the shape: appOpen is part of overview's output.
    const before = conforms("overview", service.overview()) as {
      appOpen: Array<{ runUid: string; sessionId: string; slug: string }>;
    };
    assert.equal(before.appOpen.length, 1);
    assert.equal(before.appOpen[0].runUid, RUN);
    assert.equal(before.appOpen[0].sessionId, "ses_demo");
    assert.equal(before.appOpen[0].slug, "demo");

    const ack = conforms("appOpenAck", await service.appOpenAck({ runUid: RUN, opened: true })) as {
      ok: boolean;
      runUid: string;
      reason: string;
    };
    assert.deepEqual(ack, { ok: true, runUid: RUN, reason: "" });
    // The window's report reached Perun with its token, like every mutation here.
    assert.equal(fake.appOpened(), true);
    assert.ok(fake.lastToken().length > 0);

    const after = conforms("overview", service.overview()) as { appOpen: unknown[] };
    assert.deepEqual(after.appOpen, [], "an opened tab is not reopened by the next poll");
  } finally {
    service.stop();
    fake.server.closeAllConnections?.();
    await new Promise<void>((resolve) => fake.server.close(() => resolve()));
  }
});

test("a failed tab open is reported, not swallowed", async () => {
  const fake = await startFakePerun();
  const home = await mkdtemp(join(tmpdir(), "perun-svc-"));
  await writeFile(join(home, "api-token"), "t\n", "utf8");
  const service = new PerunService({
    home,
    env: { PERUN_URL: fake.url, PERUN_HOME: home } as NodeJS.ProcessEnv,
    reconcileMs: 3_600_000,
  });

  try {
    await service.start();
    const ack = conforms("appOpenAck", await service.appOpenAck({
      runUid: RUN, opened: false, reason: "no window",
    })) as { ok: boolean };
    assert.equal(ack.ok, true);
    assert.equal(fake.appOpened(), false);
    // Still pending: Perun keeps the request so a later window can show it.
    const after = service.overview() as { appOpen: unknown[] };
    assert.equal(after.appOpen.length, 1);
  } finally {
    service.stop();
    fake.server.closeAllConnections?.();
    await new Promise<void>((resolve) => fake.server.close(() => resolve()));
  }
});
