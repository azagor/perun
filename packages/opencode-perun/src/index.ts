/**
 * Perun for OpenCode — server half.
 *
 * Runs inside the OpenCode server (node), which is the only place allowed to
 * hold a Perun API token or speak Perun's HTTP API. It exposes:
 *   - the `perun` RPC the GUI/TUI halves call (`server-rpc`);
 *   - read-only `perun_*` tools so an agent in a session can answer
 *     "what is Perun doing right now" without an MCP round trip.
 *
 * It projects what Perun already knows, with two exceptions, both of them the
 * operator acting on their own work through Perun's own endpoints, token, guard and
 * audit: `attentionReply` answers an ask, and `runStop` ends a run. Neither writes a
 * file or opens a session, and the agent-facing tools stay read-only on purpose — an
 * agent must not answer a question that was asked *of* the operator, nor stop work
 * the operator started.
 */

import { Plugin } from "@opencode/plugin";
import { Rpc } from "@opencode/plugin/rpc";

import { PERUN_RPC } from "./rpc.ts";
import { PerunService } from "./perun/service.ts";
import { tailSummary } from "./perun/tail.ts";

/** `errors` are declared per method in the RPC spec; the top-level map is documentation. */
const SPEC = {
  id: PERUN_RPC.id,
  methods: PERUN_RPC.methods,
  events: PERUN_RPC.events,
} as const;

/**
 * JSON Schema values are `unknown` in TypeScript by design — the runtime validates
 * the input against the very schema this cast is standing in for, so the cast can
 * only ever restate something Perun already guarantees. Narrowing in one place
 * keeps every handler honest instead of each one trusting a shape it cannot see.
 */
const shape = <T>(input: unknown): T => (input ?? {}) as T;

export default Plugin.define({
  id: "perun",
  async setup(ctx) {
    const service = new PerunService();
    await service.start();

    const registration = await ctx.rpc.register(Rpc.define(SPEC), {
      status: async () => service.status(),
      overview: async () => service.overview(),
      projectFor: async (input) =>
        service.projectFor(shape<{ directory: string; sessionId?: string }>(input)),
      runs: async (input) => service.runs(shape<{ slug?: string; limit?: number }>(input)),
      attention: async (input) => service.attention(shape<{ limit?: number }>(input)),
      attentionReply: async (input) =>
        service.attentionReply(shape<{ id: number; text: string }>(input)),
      attentionChoose: async (input) =>
        service.attentionChoose(shape<{ id: number; option: string; confirm?: boolean }>(input)),
      appOpenAck: async (input) =>
        service.appOpenAck(shape<{ runUid: string; opened?: boolean; reason?: string }>(input)),
      runStop: async (input) => service.runStop(shape<{ runUid: string }>(input)),
      runTail: async (input) =>
        service.runTail(shape<{ runUid: string; cursor?: string; limit?: number }>(input)),
      checks: async (input) => service.checks(shape<{ slug: string }>(input)),
      recall: async (input) =>
        service.recall(shape<{ query: string; slug?: string; k?: number }>(input)),
    });

    /**
     * An event that cannot be emitted is a broken push, and silence would make it
     * look like a quiet machine. Say it once, with no payload in the message.
     */
    let emitted = false;
    const reportEmit = (what: string) => (error: unknown) => {
      if (emitted) return;
      emitted = true;
      console.error(`[perun] ${what} event failed: ${String((error as Error)?.message ?? error)}`);
    };

    // Push the one line the title bar needs on every change, coalesced by the
    // service. The window half may poll `overview` instead; both read the same
    // snapshot, so they can never disagree.
    // Perun's stream carries an activity event roughly every second, and every one
    // of them moves the snapshot. Emitting per event would put a broadcast on every
    // client for every frame; coalesce to ≤4 Hz, which is all a title bar can show.
    let pendingState: ReturnType<typeof setTimeout> | null = null;
    const flushState = () => {
      pendingState = null;
      const view = service.overview();
      void registration.events
        .emit("state", { seq: view.seq, detail: view.detail })
        .catch(reportEmit("state"));
    };
    const unsubscribe = service.subscribe(() => {
      if (pendingState) return;
      pendingState = setTimeout(flushState, 250);
      pendingState.unref?.();
    });

    // The tail is the first thing here that is push, not poll: the panel opens a
    // run once and then only receives deltas with a cursor it can resume from.
    // Text arrives as deltas, so a raw emit per line would be dozens of events a
    // second — batch per run into ~150 ms windows, the same rule as `state`.
    const tailPending = new Map<string, { count: number; timer: ReturnType<typeof setTimeout> }>();
    const unsubscribeTail = service.subscribeTails((tail, appended) => {
      const entry = tailPending.get(tail.runUid) ?? { count: 0, timer: null as unknown as ReturnType<typeof setTimeout> };
      entry.count += appended;
      if (!entry.timer) {
        entry.timer = setTimeout(() => {
          const lines = entry.count;
          entry.count = 0;
          entry.timer = null as unknown as ReturnType<typeof setTimeout>;
          const current = service.currentTail(tail.runUid);
          if (!current) {
            tailPending.delete(tail.runUid);
            return;
          }
          void registration.events
            .emit("run.tail", {
              runUid: current.runUid,
              lines,
              cursor: current.cursor,
              summary: tailSummary(current),
            })
            .catch(reportEmit("run.tail"));
          if (!current.open) tailPending.delete(current.runUid);
        }, 150);
        entry.timer.unref?.();
        tailPending.set(tail.runUid, entry);
      }
    });

    const namespace = { name: "perun", description: "Perun overseer: projects, runs, attention, spend" };

    const tools = await ctx.tool.transform((editor) => {
      editor.namespace(namespace);
      editor.add({
        name: "status",
        description:
          "Machine-wide Perun status: reachable, version, active runs, open attention, spend in the last 24h.",
        input: { type: "object", properties: {}, required: [], additionalProperties: false },
        options: { namespace: "perun", codemode: true },
        execute: async () => ({ content: JSON.stringify(service.overview()) }),
      });
      editor.add({
        name: "runs",
        description: "Active Perun runs, optionally filtered by project slug.",
        input: {
          type: "object",
          properties: { slug: { type: "string" }, limit: { type: "number" } },
          required: [],
          additionalProperties: false,
        },
        options: { namespace: "perun", codemode: true },
        execute: async (input) => ({
          content: JSON.stringify(service.runs(shape<{ slug?: string; limit?: number }>(input))),
        }),
      });
      editor.add({
        name: "attention",
        description: "Questions Perun is waiting for the operator to answer.",
        input: {
          type: "object",
          properties: { limit: { type: "number" } },
          required: [],
          additionalProperties: false,
        },
        options: { namespace: "perun", codemode: true },
        execute: async (input) => ({ content: JSON.stringify(service.attention(shape<{ limit?: number }>(input))) }),
      });
      editor.add({
        name: "tail",
        description:
          "The live tail of one Perun run (text, tool calls, errors), resumable with a cursor.",
        input: {
          type: "object",
          properties: {
            runUid: { type: "string" },
            cursor: { type: "string" },
            limit: { type: "number" },
          },
          required: ["runUid"],
          additionalProperties: false,
        },
        options: { namespace: "perun", codemode: true },
        execute: async (input) => ({
          content: JSON.stringify(
            service.runTail(shape<{ runUid: string; cursor?: string; limit?: number }>(input)),
          ),
        }),
      });
    });

    return async () => {
      if (pendingState) clearTimeout(pendingState);
      for (const entry of tailPending.values()) if (entry.timer) clearTimeout(entry.timer);
      tailPending.clear();
      unsubscribe();
      unsubscribeTail();
      await tools.dispose();
      service.stop();
    };
  },
});
