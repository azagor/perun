/**
 * Contract fitness functions (docs/DESKTOP_PLUGIN_PRD.md §13).
 *
 * These are the rules that keep the plugin honest as it grows, and they fail a
 * build instead of a review.
 */

import assert from "node:assert/strict";
import { readdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import { test } from "node:test";

import { PERUN_RPC, RPC_ID } from "../src/rpc.ts";

const ROOT = new URL("..", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1");

type Schema = Record<string, unknown>;

test("every RPC method declares a closed input and output schema", () => {
  assert.equal(PERUN_RPC.id, RPC_ID);
  for (const [name, method] of Object.entries(PERUN_RPC.methods)) {
    for (const side of ["input", "output"] as const) {
      const schema = (method as Record<string, Schema>)[side];
      assert.ok(schema, `${name}.${side} is missing`);
      assert.equal(schema.type, "object", `${name}.${side} must be an object`);
      assert.equal(schema.additionalProperties, false, `${name}.${side} must be closed`);
      assert.ok(Array.isArray(schema.required), `${name}.${side} must declare required`);
    }
  }
});

test("every RPC event carries an object payload", () => {
  for (const [name, event] of Object.entries(PERUN_RPC.events)) {
    const schema = event.schema as Schema;
    assert.equal(schema.type, "object", `${name} must be an object payload`);
    assert.equal(schema.additionalProperties, false, `${name} must be closed`);
  }
});

async function guiFiles(): Promise<string[]> {
  const dir = join(ROOT, "gui");
  return (await readdir(dir, { recursive: true }))
    .filter((f) => /\.(ts|js|tsx)$/.test(f))
    .map((f) => join(dir, f));
}

test("the GUI half never speaks HTTP to Perun itself", async () => {
  for (const file of await guiFiles()) {
    const text = await readFile(file, "utf8");
    assert.equal(/\bfetch\s*\(/.test(text), false, `${file} must use Server.RpcAsync, not fetch()`);
    assert.equal(/X-Perun-Token|api-token/.test(text), false, `${file} must never see the token`);
    assert.equal(/node:/.test(text), false, `${file} must not import node builtins`);
  }
});

test("the GUI half declares exactly the capabilities its code uses", async () => {
  const toml = await readFile(join(ROOT, "gui", "plugin.toml"), "utf8");
  const text = await readFile(join(ROOT, "gui", "init.ts"), "utf8");
  const declared = new Set(
    (/capabilities\s*=\s*\[([^\]]*)\]/.exec(toml)?.[1] ?? "")
      .split(",")
      .map((c) => c.trim().replace(/"/g, ""))
      .filter(Boolean),
  );

  // Third-party plugins are default-deny: a host service refuses a plugin that did
  // not declare what it uses, and the refusal is silent (the dashboard silently fell
  // back to the OS browser because `Browser` needs `embeds`). So the list is tied to
  // the code — both directions: a missing capability breaks the feature, an extra one
  // asks the operator for permission we do not need.
  const used = new Set<string>();
  if (/\bServer\.RpcAsync\s*\(/.test(text)) used.add("server-rpc");
  if (/GetService\("Browser"\)|Use\("browser"\)/.test(text)) used.add("embeds");

  assert.deepEqual(
    [...declared].sort(),
    [...used].sort(),
    `gui/plugin.toml declares [${[...declared].join(", ")}] but the code uses [${[...used].join(", ")}]`,
  );
});

test("the GUI half runs no timer outside the documented net and its one coalescer", async () => {
  const text = await readFile(join(ROOT, "gui", "init.ts"), "utf8");
  const intervals = text.match(/setInterval\s*\(/g) ?? [];
  const timeouts = text.match(/setTimeout\s*\(/g) ?? [];
  assert.ok(intervals.length <= 1, `gui/init.ts has ${intervals.length} setInterval calls; v1 allows one`);
  // The net is a timer; push is not. The single `setTimeout` is the coalescer that
  // stops a burst of RPC events from becoming a burst of RPC calls.
  assert.ok(timeouts.length <= 1, `gui/init.ts has ${timeouts.length} setTimeout calls; only the coalescer may`);
});
