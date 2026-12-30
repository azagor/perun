import assert from "node:assert/strict";
import { test } from "node:test";

import { backoffDelay, parseSseStream, redact, sleep } from "../src/perun/client.ts";

/** Build a ReadableStream that emits the given chunks verbatim. */
function streamOf(...chunks: string[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
}

async function collect(stream: ReadableStream<Uint8Array>): Promise<string[]> {
  const out: string[] = [];
  for await (const event of parseSseStream(stream)) out.push(event.type);
  return out;
}

test("frames split across chunks are reassembled", async () => {
  const types = await collect(
    streamOf('data: {"type":"open"}\n\n', 'data: {"type":"acti', 'vity","id":1}\n\n'),
  );
  assert.deepEqual(types, ["open", "activity"]);
});

test("several frames in one chunk are all emitted", async () => {
  const types = await collect(streamOf('data: {"type":"open"}\n\ndata: {"type":"activity"}\n\n'));
  assert.deepEqual(types, ["open", "activity"]);
});

test("CRLF frames and multi-line data are handled", async () => {
  const types = await collect(streamOf('data: {"type":"open"}\r\n\r\ndata: {"type":"activity"}\r\n\r\n'));
  assert.deepEqual(types, ["open", "activity"]);
});

test("a malformed frame is skipped, the stream continues", async () => {
  const types = await collect(streamOf('data: {nope}\n\ndata: {"type":"open"}\n\n'));
  assert.deepEqual(types, ["open"]);
});

test("frames without a type string are ignored", async () => {
  const types = await collect(streamOf('data: {"foo":1}\n\n'));
  assert.deepEqual(types, []);
});

test("backoff grows exponentially and stays inside its bounds", () => {
  for (let attempt = 1; attempt <= 12; attempt += 1) {
    const delay = backoffDelay(attempt);
    assert.ok(delay >= 500, `attempt ${attempt}: ${delay}`);
    assert.ok(delay <= 30_000, `attempt ${attempt}: ${delay}`);
  }
  assert.ok(backoffDelay(3) < backoffDelay(9));
});

test("a backoff wait leaves no abort listener behind", async () => {
  // The reconnect loop waits once per attempt on one long-lived signal. The
  // listener used to survive the timer, so a stream that reconnected often
  // accumulated them until Node complained about MaxListeners.
  // The host's `node:events` types predate `getEventListeners` (it exists at
  // runtime), so the shape is asserted rather than imported.
  const { getEventListeners } = (await import("node:events")) as unknown as {
    getEventListeners: (target: unknown, name: string) => unknown[];
  };
  const controller = new AbortController();
  await sleep(1, controller.signal);
  assert.equal(getEventListeners(controller.signal, "abort").length, 0);

  // An already-aborted signal returns at once, and still leaves nothing behind.
  controller.abort();
  await sleep(60_000, controller.signal);
  assert.equal(getEventListeners(controller.signal, "abort").length, 0);
});

test("redact removes tokens from URLs, headers and JSON", () => {
  assert.equal(redact("http://127.0.0.1:8760/?token=secret"), "http://127.0.0.1:8760/?token=[redacted]");
  assert.equal(redact("X-Perun-Token: abc123"), "X-Perun-Token: [redacted]");
  assert.equal(redact("Authorization: Bearer abc"), "Authorization: Bearer [redacted]");
  assert.equal(redact('{"api_key":"abc"}'), '{"api_key":"[redacted]"}');
  assert.equal(redact("plain text"), "plain text");
});

test("redact also catches a key=value pair in prose", () => {
  assert.equal(redact("reply yes; token=s3cret"), "reply yes; token=[redacted]");
  assert.equal(redact("POST /x password=hunter2&next=1"), "POST /x password=[redacted]&next=1");
  assert.equal(redact("the token= is empty"), "the token= is empty");
});
