import assert from "node:assert/strict";
import { mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { candidates, perunHome, readSettings } from "../src/perun/discover.ts";

async function homeWithConfig(config: unknown): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), "perun-disc-"));
  await writeFile(join(dir, "config.json"), JSON.stringify(config), "utf8");
  return dir;
}

test("PERUN_HOME wins over the default home", () => {
  assert.equal(perunHome({ PERUN_HOME: "C:\\perun-home" } as NodeJS.ProcessEnv), "C:\\perun-home");
  assert.ok(perunHome({} as NodeJS.ProcessEnv).endsWith(".perun"));
});

test("readSettings honours a moved port", async () => {
  const home = await homeWithConfig({ host: "127.0.0.1", port: 9999 });
  assert.deepEqual(await readSettings(home), { host: "127.0.0.1", port: 9999 });
});

test("readSettings rejects a nonsense port instead of guessing", async () => {
  const home = await homeWithConfig({ host: "127.0.0.1", port: "eighty" });
  assert.equal(await readSettings(home), null);
});

test("readSettings tolerates a missing or broken config", async () => {
  const empty = await mkdtemp(join(tmpdir(), "perun-disc-"));
  assert.equal(await readSettings(empty), null);
  const broken = await mkdtemp(join(tmpdir(), "perun-disc-"));
  await writeFile(join(broken, "config.json"), "{not json", "utf8");
  assert.equal(await readSettings(broken), null);
});

test("candidates are ordered explicit → config → default, without duplicates", async () => {
  const home = await homeWithConfig({ host: "127.0.0.1", port: 8760 });
  const env = { PERUN_HOME: home } as NodeJS.ProcessEnv;
  const list = await candidates(env);
  assert.deepEqual(list.map((c) => c.source), ["config.json"]);
  assert.equal(list[0].url, "http://127.0.0.1:8760");

  const withEnv = await candidates({ ...env, PERUN_URL: "http://127.0.0.1:9999/" } as NodeJS.ProcessEnv);
  // An explicit URL is the whole list: a fallback could reach a different Perun.
  assert.deepEqual(withEnv.map((c) => c.source), ["PERUN_URL"]);
  assert.equal(withEnv[0].url, "http://127.0.0.1:9999");
});
