/**
 * The run tail: a bounded, resumable projection of one run's event stream.
 *
 * Perun streams a live run on `/api/runs/{uid}/stream` with a small vocabulary —
 * `queued`, `start`, `session`, `text`, `reasoning`, `tool`, `error`, `end`,
 * `ping` — where `text`/`reasoning` arrive as delta chunks, not lines. This module
 * is the only place that turns those chunks into something a panel can draw, and
 * it is deliberately pure: a wrong tail is a unit test, not a screenshot.
 *
 * Three rules it keeps:
 *  - **Bounded.** The buffer is a ring; `seq` keeps growing so a cursor stays
 *    valid after eviction, and `dropped` says how much scrolled off.
 *  - **Resumable.** A caller holds `cursor`; `tailSlice()` returns only newer
 *    lines, so a reconnecting panel never replays or re-renders.
 *  - **Not a transcript.** Everything is redacted and truncated on the way in,
 *    because a tail ends up on screen, in a log, and possibly in a chat.
 */

import { redact } from "./client.ts";
import type { PerunEvent } from "./types.ts";

export type TailKind =
  | "queued"
  | "start"
  | "session"
  | "text"
  | "reasoning"
  | "tool"
  | "error"
  | "end";

export interface TailLine {
  /** Monotonic within one tail; survives ring eviction, so it is a cursor. */
  seq: number;
  /** Epoch ms, client clock (Perun's events carry no timestamp). */
  at: number;
  kind: TailKind;
  text: string;
}

export interface PerunTail {
  runUid: string;
  lines: TailLine[];
  /** The cursor of the newest line, or `"0"` when nothing has arrived. */
  cursor: string;
  /** False once an `end` arrives: the run is over and the stream will stop. */
  open: boolean;
  /** Lines evicted by the ring, so "you missed some" is knowable. */
  dropped: number;
}

export const TAIL_MAX_LINES = 400;
export const TAIL_MAX_TEXT = 600;

export function emptyTail(runUid: string): PerunTail {
  return { runUid, lines: [], cursor: "0", open: true, dropped: 0 };
}

function clip(text: string): string {
  const clean = redact(String(text ?? "")).replace(/\s+$/, "");
  return clean.length > TAIL_MAX_TEXT ? `${clean.slice(0, TAIL_MAX_TEXT)}…` : clean;
}

/** One event → zero or one line. Unknown and keep-alive events produce nothing. */
function toLine(event: PerunEvent): { kind: TailKind; text: string } | null {
  const type = String(event.type ?? "");
  switch (type) {
    case "queued":
      return { kind: "queued", text: "queued" };
    case "start": {
      const model = typeof event.model === "string" ? event.model : "";
      const agent = typeof event.agent === "string" ? event.agent : "";
      const who = [agent, model].filter(Boolean).join(" · ");
      return { kind: "start", text: who ? `started (${who})` : "started" };
    }
    case "session": {
      const id = typeof event.session_id === "string" ? event.session_id : "";
      return { kind: "session", text: id ? `session ${id}` : "session" };
    }
    case "text":
    case "reasoning": {
      const text = typeof event.text === "string" ? event.text : "";
      if (!text.trim()) return null;
      return { kind: type, text };
    }
    case "tool": {
      const tool = typeof event.tool === "string" ? event.tool : "tool";
      const status = typeof event.status === "string" ? event.status : "";
      const title = typeof event.title === "string" ? event.title : "";
      const head = status ? `${tool} ${status}` : tool;
      return { kind: "tool", text: title ? `${head} · ${title}` : head };
    }
    case "error": {
      const text = typeof event.text === "string" ? event.text : "";
      return { kind: "error", text: text.trim() || "error" };
    }
    case "end": {
      const status = typeof event.status === "string" ? event.status : "";
      return { kind: "end", text: status ? `ended (${status})` : "ended" };
    }
    default:
      // `ping`, `open`, and anything a newer Perun adds: liveness, not content.
      return null;
  }
}

/**
 * Append one event. Returns the same tail object when nothing changed, so a
 * caller can skip a re-render on a `ping` instead of guessing from `seq`.
 */
export function appendTail(
  tail: PerunTail,
  event: PerunEvent,
  now = Date.now(),
): { tail: PerunTail; appended: number } {
  const type = String(event.type ?? "");

  // `end` closes the tail even when it carries no text — that is what tells the
  // stream loop to stop reconnecting.
  if (type === "end") {
    const line = toLine(event);
    const closed = { ...tail, open: false };
    if (!line) return { tail: closed, appended: 0 };
    const seq = tail.cursor === "0" ? 1 : Number(tail.cursor) + 1;
    const lines = [...tail.lines, { seq, at: now, kind: line.kind, text: clip(line.text) }];
    return { tail: withRing({ ...closed, lines, cursor: String(seq) }), appended: 1 };
  }

  const line = toLine(event);
  if (!line) return { tail, appended: 0 };

  const seq = tail.cursor === "0" ? 1 : Number(tail.cursor) + 1;
  const lines = [...tail.lines, { seq, at: now, kind: line.kind, text: clip(line.text) }];
  return {
    tail: withRing({ ...tail, lines, cursor: String(seq) }),
    appended: 1,
  };
}

function withRing(tail: PerunTail): PerunTail {
  if (tail.lines.length <= TAIL_MAX_LINES) return tail;
  const excess = tail.lines.length - TAIL_MAX_LINES;
  return { ...tail, lines: tail.lines.slice(excess), dropped: tail.dropped + excess };
}

/**
 * Lines newer than `cursor`, oldest first, capped by `limit`.
 *
 * The order matters: this is a *drain*, not a peek. A caller that passes the
 * same small `limit` repeatedly sees every line exactly once, and `cursor` is
 * the last line actually returned — so a slow consumer is never silently
 * teleported past the lines it asked for.
 */
export function tailSlice(
  tail: PerunTail,
  cursor: string | undefined,
  limit: number,
): { lines: TailLine[]; cursor: string } {
  const after = Number(cursor ?? 0);
  const from = Number.isFinite(after) && after > 0 ? after : 0;
  const fresh = tail.lines.filter((line) => line.seq > from);
  const capped = fresh.slice(0, Math.max(1, limit));
  const next = capped.length ? String(capped[capped.length - 1].seq) : tail.cursor;
  return { lines: capped, cursor: next };
}

/** One line for a title bar: the last thing that actually happened. */
export function tailSummary(tail: PerunTail | null): string {
  if (!tail) return "";
  const last = [...tail.lines].reverse().find((line) => line.kind !== "reasoning");
  if (!last) return tail.open ? "waiting for output" : "no output";
  return last.kind === "tool" || last.kind === "end" ? last.text : last.text.slice(0, 80);
}
