/**
 * The single contract every part of the plugin shares.
 *
 * JSON Schema objects, not a runtime dependency: the same table feeds the V2 RPC
 * registration, the legacy IPC bridge, and `test/contract.test.ts`, and it is
 * readable by a client that has no `@opencode/plugin` installed.
 *
 * Rules this file enforces (see docs/DESKTOP_PLUGIN_PRD.md §5):
 *  - every method declares `input` and `output`, both `additionalProperties: false`;
 *  - no method returns `undefined`; "nothing" is `null` inside a shaped object;
 *  - errors are reserved for expected states, not for bugs.
 */

export const RPC_ID = "perun";

const empty = { type: "object", properties: {}, required: [], additionalProperties: false } as const;

const str = (description: string) => ({ type: "string", description }) as const;
const num = (description: string) => ({ type: "number", description }) as const;
const bool = (description: string) => ({ type: "boolean", description }) as const;
const nullable = (schema: object) => ({ anyOf: [schema, { type: "null" }] }) as const;

const runSchema = {
  type: "object",
  properties: {
    runUid: str("Perun run uid"),
    slug: str("project slug"),
    phase: { type: "string", enum: ["working", "queued", "done", "unknown"] },
    standalone: bool("started as a TUI run; Stop is offered, Run is not"),
    prompt: str("first 200 chars of the prompt"),
    startedAt: nullable(num("epoch ms")),
  },
  required: ["runUid", "slug", "phase"],
  additionalProperties: false,
} as const;

const attentionSchema = {
  type: "object",
  properties: {
    id: num("attention id"),
    kind: str("request kind"),
    title: str("title"),
    body: str("body, redacted"),
    ageSeconds: num("age"),
    targetKind: str("typed target kind"),
    targetId: str("typed target id"),
    options: {
      type: "array",
      items: str("a button label the card offers, when it offers one"),
    },
    link: str("dashboard URL for this inbox, empty when Perun is unreachable"),
  },
  required: ["id", "kind", "title", "body", "ageSeconds", "targetKind", "targetId", "options", "link"],
  additionalProperties: false,
} as const;

const tailLineSchema = {
  type: "object",
  properties: {
    seq: num("monotonic line number within this tail"),
    at: num("epoch ms"),
    kind: {
      type: "string",
      enum: ["queued", "start", "session", "text", "reasoning", "tool", "error", "end"],
    },
    text: str("redacted, truncated line"),
  },
  required: ["seq", "at", "kind", "text"],
  additionalProperties: false,
} as const;

export const PERUN_RPC = {
  id: RPC_ID,
  methods: {
    status: {
      input: empty,
      output: {
        type: "object",
        properties: {
          reachable: bool("Perun answered /api/health"),
          version: str("Perun version"),
          uptimeSeconds: num("server uptime"),
          baseUrl: str("resolved loopback URL"),
          reason: str("why it is unreachable, when it is"),
        },
        required: ["reachable", "version", "uptimeSeconds", "baseUrl", "reason"],
        additionalProperties: false,
      },
    },
    overview: {
      input: empty,
      output: {
        type: "object",
        properties: {
          status: { type: "string", enum: ["offline", "idle", "working", "waiting", "stale"] },
          projects: num("registered projects"),
          activeRuns: num("runs not finished"),
          attention: num("open operator asks"),
          spend: str("cost · tokens / window"),
          paused: { type: "array", items: { type: "string" } },
          detail: str("one line for the title bar"),
          dashboard: str("the dashboard's inbox URL, empty when Perun is unreachable"),
          seq: num("monotonic snapshot sequence"),
          /**
           * App runs whose session tab Perun is waiting for this window to show.
           * Empty is the normal state: an entry appears only after the operator
           * pressed Run on an app-surface project, and disappears when the tab
           * is open.
           */
          appOpen: {
            type: "array",
            items: {
              type: "object",
              properties: {
                runUid: str("Perun run uid"),
                slug: str("project slug"),
                sessionId: str("OpenCode session id to open"),
                requestedAt: num("epoch ms"),
              },
              required: ["runUid", "slug", "sessionId", "requestedAt"],
              additionalProperties: false,
            },
          },
        },
        required: ["status", "projects", "activeRuns", "attention", "spend", "paused", "detail", "dashboard", "seq", "appOpen"],
        additionalProperties: false,
      },
    },
    projectFor: {
      input: {
        type: "object",
        properties: { directory: str("session directory"), sessionId: str("opencode session id") },
        required: ["directory"],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: {
          slug: nullable({ type: "string" }),
          name: nullable({ type: "string" }),
          paused: bool("project work is paused"),
          runUid: nullable({ type: "string" }),
        },
        required: ["slug", "name", "paused", "runUid"],
        additionalProperties: false,
      },
    },
    runs: {
      input: {
        type: "object",
        properties: { slug: str("filter by project, empty for all"), limit: num("1..200") },
        required: [],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: { runs: { type: "array", items: runSchema } },
        required: ["runs"],
        additionalProperties: false,
      },
    },
    attention: {
      input: { type: "object", properties: { limit: num("1..50") }, required: [], additionalProperties: false },
      output: {
        type: "object",
        properties: { items: { type: "array", items: attentionSchema } },
        required: ["items"],
        additionalProperties: false,
      },
    },
    /**
     * The one method that changes something, and it changes it in *Perun*: the
     * operator answering their own question. It is here because the plugin shows
     * the inbox, and a question you can read but not answer sends you to another
     * window for the only thing left to do.
     */
    attentionReply: {
      input: {
        type: "object",
        properties: {
          id: num("attention id"),
          text: str("the operator's answer"),
        },
        required: ["id", "text"],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: {
          ok: bool("Perun accepted the reply"),
          id: num("attention id"),
          closed: bool("the item left the open inbox"),
          reason: str("why it was refused, empty on success"),
        },
        required: ["ok", "id", "closed", "reason"],
        additionalProperties: false,
      },
    },
    /**
     * Pick one of a card's buttons instead of typing an answer.
     *
     * The same mutation as `attentionReply` (Perun's own endpoint, token, guard
     * and audit), for the asks where text is the wrong instrument: a permission
     * card decides allow/always/deny, a proposal approves or rejects, and a card
     * with `options` means one of those labels. A persistent choice (`always`)
     * needs `confirm`, which is the operator answering a second question.
     */
    attentionChoose: {
      input: {
        type: "object",
        properties: {
          id: num("attention id"),
          option: str("the card's option (a label), or once/always/reject, or approve/reject"),
          confirm: bool("the operator confirmed a persistent choice such as 'always'"),
        },
        required: ["id", "option"],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: {
          ok: bool("Perun accepted the choice"),
          id: num("attention id"),
          closed: bool("the item left the open inbox"),
          reason: str("why it was refused, empty on success"),
        },
        required: ["ok", "id", "closed", "reason"],
        additionalProperties: false,
      },
    },
    /**
     * The window reports that it opened (or could not open) an app run's session
     * tab. It clears Perun's pending flag, which is what keeps a poll from
     * reopening a tab the operator closed. Like `attentionReply`, this mutates
     * Perun only — never an OpenCode session or file — and both exist because the
     * panel would otherwise show a button whose only effect is in another window.
     */
    appOpenAck: {
      input: {
        type: "object",
        properties: {
          runUid: str("Perun run uid"),
          opened: bool("the tab is open, default true"),
          reason: str("why it could not be opened"),
        },
        required: ["runUid"],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: {
          ok: bool("Perun accepted the report"),
          runUid: str("Perun run uid"),
          reason: str("why it was refused, empty on success"),
        },
        required: ["ok", "runUid", "reason"],
        additionalProperties: false,
      },
    },
    /**
     * Stop the run this session is working in.
     *
     * The dashboard card's Stop, from the window: a headless run is cancelled, a
     * terminal run closes the window Perun opened for it, and an app run's turn is
     * interrupted through the OpenCode service while every tab stays open. It is
     * the operator's own action on Perun's own record, so it needs no capability
     * beyond `server-rpc` - the server half calls `/api/runs/{uid}/cancel` with
     * Perun's token, exactly like the dashboard.
     */
    runStop: {
      input: {
        type: "object",
        properties: { runUid: str("Perun run uid") },
        required: ["runUid"],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: {
          ok: bool("Perun accepted the stop"),
          runUid: str("Perun run uid"),
          cancelled: bool("the run is no longer active"),
          via: str("how it was stopped: app (the turn was interrupted), vscode (the companion closed the terminal), empty (a headless run or a terminal Perun closed)"),
          interrupted: bool("an app session's turn was interrupted"),
          idle: bool("nothing was running in that app chat; the only outcome that reads as idle"),
          reason: str("why nothing was stopped, empty when it was"),
        },
        required: ["ok", "runUid", "cancelled", "via", "interrupted", "idle", "reason"],
        additionalProperties: false,
      },
    },
    runTail: {
      input: {
        type: "object",
        properties: {
          runUid: str("run uid"),
          cursor: str("resume after this cursor, empty for the whole ring"),
          limit: num("1..400, drained oldest first from the cursor"),
        },
        required: ["runUid"],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: {
          runUid: str("run uid"),
          cursor: str("cursor to pass on the next call"),
          open: bool("true while this ring is still being fed by a live stream"),
          dropped: num("lines evicted by the ring since the tail started"),
          reason: str("why a closed or frozen tail stopped: ended, evicted, unknown-run, unreachable"),
          lines: { type: "array", items: tailLineSchema },
        },
        required: ["runUid", "cursor", "open", "dropped", "reason", "lines"],
        additionalProperties: false,
      },
    },
    checks: {
      input: {
        type: "object",
        properties: { slug: str("project slug") },
        required: ["slug"],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: {
          checks: {
            type: "array",
            items: {
              type: "object",
              properties: {
                name: str("declared check name"),
                lastStatus: str("last result"),
                lastRunAt: nullable(num("epoch ms")),
              },
              required: ["name", "lastStatus", "lastRunAt"],
              additionalProperties: false,
            },
          },
        },
        required: ["checks"],
        additionalProperties: false,
      },
    },
    recall: {
      input: {
        type: "object",
        properties: { query: str("natural-language query"), slug: str("scope to a project"), k: num("1..20") },
        required: ["query"],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: {
          reason: str("why there are no facts, empty when the search ran"),
          facts: {
            type: "array",
            items: {
              type: "object",
              properties: {
                id: num("fact id"),
                text: str("fact text"),
                project: nullable({ type: "string" }),
                score: num("rank score"),
              },
              required: ["id", "text", "project", "score"],
              additionalProperties: false,
            },
          },
        },
        required: ["reason", "facts"],
        additionalProperties: false,
      },
    },
  },
  events: {
    state: {
      schema: {
        type: "object",
        properties: { seq: num("snapshot sequence"), detail: str("one line") },
        required: ["seq", "detail"],
        additionalProperties: false,
      },
    },
    "run.tail": {
      schema: {
        type: "object",
        properties: {
          runUid: str("run uid"),
          lines: num("lines appended since the last event"),
          cursor: str("resume cursor"),
          summary: str("one line for the title bar"),
        },
        required: ["runUid", "lines", "cursor", "summary"],
        additionalProperties: false,
      },
    },
    health: {
      schema: {
        type: "object",
        properties: { reachable: bool("reachable"), reason: str("when not") },
        required: ["reachable", "reason"],
        additionalProperties: false,
      },
    },
  },
  errors: {
    offline: {
      type: "object",
      properties: { reason: str("why"), tried: { type: "array", items: { type: "string" } } },
      required: ["reason"],
      additionalProperties: false,
    },
    unauthorized: {
      type: "object",
      properties: { path: str("endpoint"), hint: str("remediation") },
      required: ["path"],
      additionalProperties: false,
    },
    not_found: {
      type: "object",
      properties: { ref: str("what was not found") },
      required: ["ref"],
      additionalProperties: false,
    },
  },
} as const;

export type PerunRpc = typeof PERUN_RPC;
export type PerunMethod = keyof PerunRpc["methods"];
