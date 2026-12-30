/**
 * The only place that talks HTTP to Perun.
 *
 * Two rules, both inherited from Perun's own server:
 *  - state-changing calls need `X-Perun-Token`, read from `<PERUN_HOME>/api-token`
 *    **per call** (the dashboard relies on the same read-per-call contract);
 *  - the token never leaves the server-side half of the plugin. It is never a
 *    return value, never a log argument, never serialized.
 */

import { readFile } from "node:fs/promises";
import { join } from "node:path";

import type { PerunEvent } from "./types.ts";

export type PerunErrorCode = "offline" | "unauthorized" | "http" | "malformed" | "aborted";

export class PerunError extends Error {
  readonly code: PerunErrorCode;
  readonly status?: number;
  constructor(code: PerunErrorCode, message: string, status?: number) {
    super(message);
    this.name = "PerunError";
    this.code = code;
    this.status = status;
  }
}

export interface ClientOptions {
  baseUrl: string;
  /** Directory holding `api-token`; normally `<PERUN_HOME>`. */
  home: string;
  /** Injected in tests. */
  fetchImpl?: typeof fetch;
}

export class PerunClient {
  readonly baseUrl: string;
  private readonly home: string;
  private readonly fetchImpl: typeof fetch;

  constructor(options: ClientOptions) {
    this.baseUrl = options.baseUrl.replace(/\/+$/, "");
    this.home = options.home;
    this.fetchImpl = options.fetchImpl ?? fetch;
  }

  /** Read the local API token, or `null` when the operator has not created one yet. */
  async token(): Promise<string | null> {
    try {
      const raw = await readFile(join(this.home, "api-token"), "utf8");
      const token = raw.trim();
      return token || null;
    } catch {
      return null;
    }
  }

  async get<T>(path: string, signal?: AbortSignal): Promise<T> {
    return this.request<T>("GET", path, undefined, signal);
  }

  async post<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
    return this.request<T>("POST", path, body, signal);
  }

  async request<T>(
    method: string,
    path: string,
    body?: unknown,
    signal?: AbortSignal,
  ): Promise<T> {
    const headers: Record<string, string> = { accept: "application/json" };
    if (body !== undefined) headers["content-type"] = "application/json";
    if (method !== "GET") {
      const token = await this.token();
      if (!token) throw new PerunError("unauthorized", "no api-token in PERUN_HOME");
      headers["X-Perun-Token"] = token;
    }
    let res: Response;
    try {
      res = await this.fetchImpl(`${this.baseUrl}${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal,
      });
    } catch (error) {
      if ((error as Error)?.name === "AbortError") throw new PerunError("aborted", "request aborted");
      throw new PerunError("offline", `${method} ${path} failed: ${(error as Error).message}`);
    }
    if (res.status === 401) throw new PerunError("unauthorized", `401 on ${path}`, 401);
    if (!res.ok) throw new PerunError("http", `${res.status} on ${path}`, res.status);
    try {
      return (await res.json()) as T;
    } catch {
      throw new PerunError("malformed", `${path} did not return JSON`);
    }
  }

  /**
   * Follow `/api/stream` (or a per-run stream), yielding decoded events.
   *
   * Reconnects with capped exponential backoff and jitter unless the caller's
   * signal aborts. Perun's stream opens with `{"type":"open"}`; treating that as
   * a health signal is the cheapest "am I still connected" check there is.
   */
  async *stream(
    path = "/api/stream",
    options: {
      signal?: AbortSignal;
      onReconnect?: (attempt: number, delayMs: number) => void;
      /**
       * A per-run stream is finite: once the run ends, Perun answers 404 and
       * retrying forever would be a busy loop with a 30 s heartbeat. Returning
       * false here ends the generator instead.
       */
      shouldRetry?: (error: unknown, attempt: number) => boolean;
    } = {},
  ): AsyncGenerator<PerunEvent> {
    const { signal, onReconnect, shouldRetry } = options;
    let attempt = 0;
    while (!signal?.aborted) {
      let failed = false;
      try {
        const res = await this.fetchImpl(`${this.baseUrl}${path}`, {
          headers: { accept: "text/event-stream" },
          signal,
        });
        if (!res.ok || !res.body) {
          throw new PerunError("http", `${res.status} on ${path}`, res.status);
        }
        attempt = 0;
        for await (const event of parseSseStream(res.body)) yield event;
      } catch (error) {
        if (signal?.aborted || (error as Error)?.name === "AbortError") return;
        failed = true;
        attempt += 1;
        if (shouldRetry && !shouldRetry(error, attempt)) return;
      }
      if (signal?.aborted) return;
      // A clean close is still a reconnect, so it backs off like a failure.
      if (!failed) attempt += 1;
      const delayMs = backoffDelay(attempt);
      onReconnect?.(attempt, delayMs);
      await sleep(delayMs, signal);
    }
  }
}

/** `500ms → 30s`, exponential, with ±20 % jitter so N clients do not sync up. */
export function backoffDelay(attempt: number, base = 500, cap = 30_000): number {
  const raw = Math.min(cap, base * 2 ** Math.max(0, attempt - 1));
  const jitter = raw * 0.2 * (Math.random() * 2 - 1);
  return Math.round(Math.max(base, Math.min(cap, raw + jitter)));
}

/**
 * Wait `ms`, or until `signal` aborts. Exported for the leak test: a reconnect loop
 * calls it once per attempt, so a listener left behind accumulates per reconnect.
 */
export function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal?.aborted) {
      resolve();
      return;
    }
    // One listener per wait, removed on whichever path finishes first: an aborted
    // stream is not the only way out - the timer always fires too, and leaving the
    // listener behind accumulated one per reconnect on a long-lived signal (and
    // eventually tripped Node's MaxListeners warning).
    const done = () => {
      clearTimeout(timer);
      signal?.removeEventListener("abort", done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    signal?.addEventListener("abort", done, { once: true });
  });
}

/**
 * Incremental `text/event-stream` parser: feed chunks, get events.
 *
 * Frames may be split across chunks and several may arrive in one, so the
 * buffer is the unit of truth. `data:` lines of one frame are joined with `\n`;
 * a frame without a JSON payload is skipped rather than thrown on.
 */
export function parseSseStream(
  body: ReadableStream<Uint8Array>,
): AsyncGenerator<PerunEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder();

  return (async function* () {
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      buffer += decoder.decode(value, { stream: true });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() ?? "";
      for (const frame of frames) {
        const data = frame
          .split(/\r?\n/)
          .filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).replace(/^ /, ""))
          .join("\n");
        if (!data) continue;
        try {
          const parsed = JSON.parse(data) as PerunEvent;
          // Unknown or malformed frames are skipped: one bad frame must never
          // kill a live stream.
          if (parsed && typeof parsed.type === "string") yield parsed;
        } catch {
          /* ignore */
        }
      }
    }
  })();
}

/** Strip anything that must not reach a renderer, a log line, or a clipboard. */
export function redact(text: string): string {
  return text
    .replace(/([?&]token=)[^&\s]+/gi, "$1[redacted]")
    .replace(/\b(token|secret|password|passphrase|api[_-]?key)=([^\s&"'<>]+)/gi, "$1=[redacted]")
    .replace(/(X-Perun-Token:\s*)\S+/gi, "$1[redacted]")
    .replace(/(Bearer\s+)\S+/gi, "$1[redacted]")
    .replace(/("?(?:api[_-]?key|token|secret)"?\s*[:=]\s*")[^"]+/gi, "$1[redacted]");
}
