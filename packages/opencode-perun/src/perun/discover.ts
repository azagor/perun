/**
 * Where is Perun, and is it really Perun?
 *
 * Mirrors `perun/daemon.py::check_health`: a listening socket is not readiness,
 * and a 200 that is not `{"ok": true}` is some other app on the port. The plugin
 * must never assume the default port, because the operator is free to move it.
 */

import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";

import type { PerunHealth } from "./types.ts";

export const DEFAULT_HOST = "127.0.0.1";
export const DEFAULT_PORT = 8760;

export type DiscoverResult =
  | { ok: true; baseUrl: string; health: PerunHealth; source: string }
  | { ok: false; code: "offline" | "not_perun" | "bad_config"; reason: string; tried: string[] };

export function perunHome(env: NodeJS.ProcessEnv = process.env): string {
  const explicit = (env.PERUN_HOME || "").trim();
  if (explicit) return explicit;
  return join(homedir(), ".perun");
}

/** Read `host`/`port` from `<PERUN_HOME>/config.json`, tolerating a partial or absent file. */
export async function readSettings(
  home = perunHome(),
): Promise<{ host: string; port: number } | null> {
  try {
    const raw = await readFile(join(home, "config.json"), "utf8");
    const data = JSON.parse(raw) as Record<string, unknown>;
    const host = typeof data.host === "string" && data.host.trim() ? data.host.trim() : DEFAULT_HOST;
    const port = Number(data.port);
    if (!Number.isInteger(port) || port <= 0 || port > 65535) return null;
    return { host, port };
  } catch {
    return null;
  }
}

/** Candidate base URLs, most explicit first. */
export async function candidates(env: NodeJS.ProcessEnv = process.env): Promise<Array<{ url: string; source: string }>> {
  const out: Array<{ url: string; source: string }> = [];
  const explicit = (env.PERUN_URL || "").trim();
  if (explicit) {
    // An explicit URL is authoritative. Falling back to the configured or default
    // port after the operator named one would silently talk to a *different*
    // Perun - a wrong answer that looks like a right one.
    return [{ url: explicit.replace(/\/+$/, ""), source: "PERUN_URL" }];
  }
  const settings = await readSettings(perunHome(env));
  if (settings) {
    out.push({ url: `http://${settings.host}:${settings.port}`, source: "config.json" });
  }
  out.push({ url: `http://${DEFAULT_HOST}:${DEFAULT_PORT}`, source: "default" });
  // De-duplicate while preserving order.
  const seen = new Set<string>();
  return out.filter((c) => (seen.has(c.url) ? false : (seen.add(c.url), true)));
}

async function probe(baseUrl: string, timeoutMs: number): Promise<PerunHealth | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${baseUrl}/api/health`, {
      signal: controller.signal,
      headers: { accept: "application/json" },
    });
    if (!res.ok) return null;
    const body = (await res.json()) as Partial<PerunHealth>;
    // The daemon's own rule: `ok` must be true and the version must be a string.
    if (body?.ok !== true || typeof body.version !== "string") return null;
    return body as PerunHealth;
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

/** Resolve a live Perun, or explain precisely why there is none. */
export async function discover(
  options: { env?: NodeJS.ProcessEnv; timeoutMs?: number } = {},
): Promise<DiscoverResult> {
  const env = options.env ?? process.env;
  const timeoutMs = options.timeoutMs ?? 1500;
  const tried: string[] = [];
  let sawAnswer = false;
  for (const cand of await candidates(env)) {
    tried.push(`${cand.url} (${cand.source})`);
    const health = await probe(cand.url, timeoutMs);
    if (health) return { ok: true, baseUrl: cand.url, health, source: cand.source };
    // Distinguish "something answered but it is not Perun" from "nothing there".
    sawAnswer ||= await answered(cand.url, timeoutMs);
  }
  return sawAnswer
    ? { ok: false, code: "not_perun", reason: "port answers, but not with Perun's /api/health", tried }
    : { ok: false, code: "offline", reason: "Perun is not running", tried };
}

async function answered(baseUrl: string, timeoutMs: number): Promise<boolean> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    await fetch(`${baseUrl}/api/health`, { signal: controller.signal });
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}
