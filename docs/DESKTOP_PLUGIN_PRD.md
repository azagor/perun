# Perun Desktop Plugin — PRD

**Status:** prototype — server + GUI halves implemented in `packages/opencode-perun`, 54 tests,
both halves type-checked against the host's shipped declarations. The host loads and enables the plugin
(`--plugin-index`: `perun 0.2.0 (contract 1.22, Dev, On)` + panel + two commands); what remains is one click:
opening the panel (§21)  
**Target host:** OpenCode V2 — Desktop app (GUI contract `1.22`), TUI part `cli.json`, server part V2 plugin API  
**Perun baseline:** `0.22.10` (`perun/__init__.py`)  
**Package id:** `perun` (server `Plugin.define` id, GUI `plugin.toml` id, RPC id)  
**Working name:** `opencode-perun`

---

## 1. Summary

One plugin package that makes Perun a **first-class surface inside OpenCode Desktop**
instead of a browser tab: a session-anchored Perun panel, machine-wide status in the
title bar and home screen, an attention inbox you can answer without leaving the app,
and typed agent tools that already know which Perun project the session belongs to.

Four parts, one contract, one process boundary:

```
OpenCode Desktop (renderer)        OpenCode server (node)              Perun service (python)
┌─────────────────────────┐        ┌──────────────────────────┐        ┌──────────────────────┐
│ gui/plugin.toml         │        │ src/index.ts  (server)   │        │ FastAPI on loopback  │
│ init.ts  panels/slots   │◀─RPC──▶│  · reads <PERUN_HOME>/   │◀─HTTP─▶│  /api/health         │
│  capabilities:          │  typed │    api-token (never      │  +SSE  │  /api/projects       │
│   ["server-rpc"]        │ events │    crosses the boundary) │        │  /api/runs/active    │
│ no token, no network    │        │  · snapshot cache        │        │  /api/runs/{uid}/…   │
└─────────────────────────┘        │  · SSE tail → deltas     │        │  /api/stream         │
                                   │  · tools: perun_*        │        │  /api/attention      │
                                   └──────────────────────────┘        └──────────────────────┘
```

**Design thesis:** the plugin is a **read-only projection of Perun's own state**, not a
second control plane. Every mutation it offers is a call to an existing Perun endpoint
that keeps Perun's guard, approval and audit in force. Nothing about Perun's security
model moves into the plugin.

---

## 2. Goals / non-goals

### Goals

| # | Goal | Measure |
|---|---|---|
| G1 | Zero context switching: see and act on the session's Perun project without a browser | Panel + titlebar cover start / progress / attention / checks |
| G2 | One credential boundary | Perun token never reaches the renderer; GUI declares exactly one capability |
| G3 | Live, not polled | SSE-driven deltas; zero fixed-interval polling while a stream is healthy |
| G4 | Degrade honestly | Every failure mode renders a named cause + one remediation, never a spinner |
| G5 | Parity where it matters | TUI part gives the same status line and the same three commands |
| G6 | Ownable surface | `perun-disabled` is one config line; no writes into Perun's DB from the plugin |

### Non-goals (explicit)

- **No new execution engine.** The plugin never spawns `opencode run`, a terminal, or a shell.
  "Run" means `POST /api/runs` on a running Perun (which owns the lease, the process tracker,
  and the cancel path).
- **No approval bypass.** It can *open* a proposal diff and *call* approve; it cannot auto-approve,
  cannot write the approval hash, and cannot render an approve button whose target it re-derived.
- **No credential UI.** No password prompt for Perun secrets, no PerunChat key entry, no
  provider login. Those stay in the dashboard, where the encrypted-storage path already exists.
- **No second scheduler, no Telegram bridge, no memory writes** in v1.
- **No dashboard replacement.** Perun's own SPA stays the full management surface; the plugin
  deep-links to it (`AddLinkHandler` on `perun://`) for anything it does not model.

---

## 3. Why the server part owns all Perun I/O

Three independent reasons — any one alone would force this shape:

1. **Auth.** State-changing Perun calls need `X-Perun-Token` (`server._token_ok`), from
   `config.api_token()` → `<PERUN_HOME>/api-token`. A renderer that holds it has put a durable
   machine credential into a JS sandbox that loads third-party UI (and, per the GUI API, arbitrary
   plugin panels). Unacceptable. The server part reads the file at call time — the same
   read-per-call contract the dashboard relies on — and never caches it in a value that can be
   serialized across the RPC boundary.
2. **Perun's origin/Host guard.** `/api/*` rejects an unexpected `Host` and any cross-origin
   `Origin` (`server._host_allowed`, `_origin_ok`). A renderer `fetch` carries a non-web origin;
   the proxy from node carries neither, so it is on the path the guard was written for.
3. **Remote servers.** A GUI plugin runs against *the app's own server*. If that server is remote,
   only the server part can answer "is Perun reachable from where I am?" and say so once, instead
   of the UI hanging on a socket that can never connect.

---

## 4. Package layout

```text
opencode-perun/
├── package.json                 # exports: ".", "./tui", "./rpc", "./gui-experimental"
├── src/
│   ├── rpc.ts                   # SINGLE contract — imported by every part and by clients
│   ├── index.ts                 # server part: RPC host, snapshot cache, perun_* tools
│   ├── perun/
│   │   ├── client.ts            # token read, fetch, SSE parser, backoff  (pure, testable)
│   │   ├── discover.ts          # port/host discovery: config.json → PERUN_URL → probe
│   │   ├── snapshot.ts          # reducer: events → normalized state (pure)
│   │   └── project.ts           # directory → slug (longest-prefix), session → run
│   └── tui.ts                   # TUI part: status slot + 3 commands
├── gui/
│   ├── plugin.toml              # contract = "1.22", capabilities = ["server-rpc", "embeds"]
│   ├── init.ts                  # contributions (window half)
│   ├── app.js                   # app half: one background SSE watchdog (optional)
│   ├── views/                   # panel.tsx, inbox.tsx, overview.tsx, palette.tsx
│   ├── locales/en.json
│   └── icons/perun.svg
└── test/                        # vitest: reducer, backoff, slug match, contract snapshot
```

`package.json`:

```json
{
  "name": "opencode-perun",
  "type": "module",
  "version": "0.1.0",
  "exports": {
    ".": "./src/index.ts",
    "./rpc": "./src/rpc.ts",
    "./tui": "./src/tui.ts",
    "./gui-experimental": "./gui/plugin.toml"
  },
  "files": ["src", "gui"],
  "dependencies": { "@opencode/plugin": "latest" }
}
```

`gui/plugin.toml`:

```toml
#:schema ../node_modules/@opencode/plugin/gui-experimental/plugin.schema.json
id = "perun"
name = "Perun"
version = "0.1.0"
contract = "1.22"
entry = "init.ts"
app = "app.js"
description = "Perun overseer: project status, runs, attention"
capabilities = ["server-rpc", "embeds"]
[[stores]]
name = "prefs"
```

**Capability budget: 2, each tied to a call site.** `server-rpc` reads Perun through the
server half; `embeds` is what the host requires before it lets a plugin put a page in the
window's own browser pane (`Contracts.Use("browser").open()`). `embeds` was added on
2026-12-31 after the dashboard button turned out to be silently degrading to
`System.OpenExternal`: the host refuses the browser service to a plugin that did not
declare the capability, and `Available()` then reads false with no error anywhere.
Deliberately absent: `network` (proxy handles HTTP), `workspace-write`, `terminal`,
`process`, `secrets`, `clipboard-read`, `servers`, `shaders`, `windows`.
Any future part needing more ships as an **opt-in flag** that adds the capability to the
manifest, so the approval prompt visibly changes.

---

## 5. RPC contract (`src/rpc.ts`)

Read-only methods in v1, extended only by the operator's own reports (`attentionReply`, `attentionChoose`, `appOpenAck`);
every one answers from the server part's cache (no per-call fan-out).

| Method | Input | Output | Backing Perun call |
|---|---|---|---|
| `status` | `{}` | `{ok, version, uptime, port, home, activeRuns, projects}` | `GET /api/health` |
| `projectFor` | `{directory, sessionID?}` | `{slug, name, paused, git?}` \| `null` | `GET /api/projects` |
| `runs` | `{slug?, activeOnly?, limit?}` | `Run[]` | `GET /api/runs/active`, `/api/runs` |
| `runTail` | `{runUid, cursor?, limit?}` | `{runUid, cursor, open, dropped, lines[]}` | `GET /api/runs/{uid}/stream` (server-side ring buffer) |
| `attention` | `{slug?, limit?}` | `AttentionItem[]` (id, title, redacted body, age, typed target, `options[]`, dashboard link) | `GET /api/attention` |
| `checks` | `{slug}` | `Check[]` (name, last status, at) | `GET /api/projects/{slug}/checks` |
| `recall` | `{query, slug?, k?}` | `{facts: Fact[]}` | `POST /api/memory/search` |
| `overview` | `{}` | `{projects[], workPaused[], attentionCount, staleHeartbeat, appOpen[], dashboard}` | `/api/projects` + `/api/attention` + health |
| `attentionReply` | `{id, text}` | `{ok, id, closed, reason}` | `POST /api/attention/{id}/reply` (the operator's own answer) |
| `attentionChoose` | `{id, option, confirm?}` | `{ok, id, closed, reason}` | `POST /api/attention/{id}/choose` (the card's buttons; `confirm` for a persistent choice, §23) |
| `appOpenAck` | `{runUid, opened?, reason?}` | `{ok, runUid, reason}` | `POST /api/runs/{uid}/app-open` (the window's report, §22) |

Events (server part → all clients):

| Event | Payload | Emitted when |
|---|---|---|
| `state` | `{seq, patch}` | any snapshot change (coalesced ≤ 4 Hz) |
| `run.tail` | `{runUid, lines, cursor, summary}` | SSE run events |
| `health` | `{ok, version?, reason?}` | reachability transition only |

Errors: `offline` `{ reason }`, `unauthorized` `{ path, hint }`, `not_found` `{ ref }`,
`contract` `{ need, got }`.

Rules baked into the definition:

- Every method has an explicit `input`/`output` schema, `additionalProperties: false`.
- No method returns `undefined` (the RPC refuses it); "nothing" is `null` inside a shaped object.
- `runTail` is **cursor-based**, so a panel remount is O(1) rather than replaying a run.
- `errors` are reserved for *expected* states; an unexpected throw is a bug and surfaces as one.

---

## 6. Contribution surface (window half)

| Contribution | Id / target | Renders | Why here |
|---|---|---|---|
| `AddPanel` | `perun` — "Perun" | Project header (slug, branch, paused banner), active run card (phase, elapsed, last tool), run tail, attention list with inline reply, declared checks + last result, recall box | The session's side region is the only place that is always one click away |
| `AddTitlebarItem` | `perun.status`, `alwaysInTitlebar: true` | State dot: idle / working / waiting-for-input / offline; click toggles the panel, `mod+shift+p` | Ambient awareness across every session, incl. side-tab layout |
| `AddSlot` | `session.header` | `<run> …coroutine: nightly-docs` attribution badge when the session is a Perun run | Explains why a session exists |
| `AddSlot` | `home.main` | Machine-wide card: project grid, active runs, open attention count, scheduler heartbeat | The home screen is otherwise blind to the machine |
| `AddSlot` | `sidebar.footer` | One-line health pill (`Perun 0.22.10 · 3 runs`) | Cheap, always visible, honest |
| `AddComposerPill` | — | "context: `<slug>`" pill when the resolved project has instructions attached | Makes implicit routing visible |
| `AddCommand` | `perun.palette` (`mod+shift+p`, `/perun`) | Command palette: jump to project / run / check / attention item | Keyboard-first path |
| `AddCommand` | `perun.run` (`/perun-run`) | Dialog: project (default = current), prompt, agent/model → `POST /api/runs` | The only v1 write besides cancel |
| `AddCommand` | `perun.stop` | Stop the session's active run → `POST /api/runs/{uid}/cancel`, then `…/terminal/focus` path if standalone | Mirrors `card_controls.runControlSpec`: a working card never offers Run |
| `AddMenu` item | `composer.add` | "Insert Perun context" → `recall` → attaches facts as a fenced block | Feeds the agent without a copy-paste round trip |
| `AddMenuItem` | `session.message.menu` | Copy run uid · Open in dashboard | Debug-friendly |
| `AddCodeBlock` | fenced ```` ```perun-activity ```` | Timeline renderer (run events) | Perun's own activity already emits these blocks |
| `AddLinkHandler` | `perun://` | `perun://project/<slug>`, `perun://run/<uid>` → dashboard in the system browser | Deep links from chat into the SPA |
| `AddMentionProvider` | — | `@perun:<slug>` project context, `@run:<uid>` run summary; ≤ 8 items, 500 ms cache | Respects the 32-item / 500 ms / TTL budget |
| `AddSettingsPage` | — | Connection (port override, "test"), panel defaults, "copy diagnostics" | Removes the last reason to open a terminal |

**Not built in v1:** `AddDialog` for proposal approval (needs the pinned-hash view and its own
threat analysis), `AddFileViewer` for `perun.md`, `AddTheme`, `AddServerSource`.

---

## 7. TUI part (`./tui`)

Same contract, one third of the surface — enough that a terminal user is not a second-class
citizen, and small enough to stay a weekend of work:

- status slot: state dot + active run count + attention count;
- `/perun` pick a project, `/perun-runs` active runs + cancel, `/perun-recall <query>`;
- no panels, no dialogs, no writes beyond cancel.

It reaches Perun through `context.client.rpc(Perun)` — the same typed client the GUI uses,
so a contract change breaks one build, not two codebases.

---

## 8. Agent-facing tools (server part)

Namespace `perun`, `codemode: true`, read-only, all answered from the cache:

| Tool | Purpose |
|---|---|
| `perun_status` | Is the machine healthy, how many runs, is the scheduler alive |
| `perun_project` | Resolve the session's directory → slug, paused state, manifest anchors |
| `perun_runs` | Active/all runs with phase and elapsed |
| `perun_attention` | Open operator asks, typed target, age |
| `perun_recall` | Semantic memory search (delegates to `/api/memory/search`) |

Rationale: the `perun` MCP server already exists for full breadth. The plugin tools exist so an
agent *inside a session* can answer "what is Perun doing right now" without an MCP round trip,
and so the plugin's own panel and the agent see the same snapshot. **No tool may mutate.**

---

## 9. State, caching, performance

| Concern | Decision |
|---|---|
| Snapshot | One normalized object in the server part: `{health, projects, runs, attention, checks, seq}`; mutated only by the reducer (`snapshot.ts`), which is pure and unit-tested |
| Transport | `/api/stream` (SSE, `type: open` first, then run + activity events) as the only push channel; a 10 s reconcile against `/api/runs/active` + `/api/attention` catches a missed event (Perun's own "detection is event-driven, polling is the net" rule) |
| Coalescing | `state` events flush on `requestAnimationFrame` in the renderer and at most every 250 ms in the server part |
| Run tail | Ring buffer, 2 000 lines / 512 KB per run, LRU over 4 runs; a detached run keeps only its last 200 lines |
| Renders | `view.Memo(key)` where the key is `` `${slug}:${seq}:${phase}` ``; anything async in `task.spawn`; **no `await` in a render, label, `show` or `match`** |
| Lists | `ui.virtualList` for runs/activity/attention; attention cap 50, activity cap 500 in memory |
| Reconnect | exponential backoff 500 ms → 30 s with jitter, reset on first event; `AbortSignal` from the RPC context cancels in-flight fetches |
| Idle | panel unmount drops the tail subscription; the SSE stream is server-side and shared, not per window |
| Budget | panel first paint < 50 ms from cache; ≤ 1 % steady-state CPU idle; zero timers while detached and offline |

---

## 10. Trust & security model

| Property | How |
|---|---|
| Least privilege | `capabilities = ["server-rpc", "embeds"]`; the approval dialog shows two lines |
| Approval is hash-pinned | Any file change in the plugin re-triggers OpenCode's approval — documented, not worked around |
| Credential containment | Token read per call in the server part; never in a payload, a log line, a store, or an event |
| No writes into Perun's data | Only Perun REST endpoints; no `sqlite3`, no config edits, no `opencode.json` rewriting |
| Read-only v1 | The RPC has no mutating method; `perun.run` / `perun.stop` go through declared REST calls and appear in Perun's activity feed like any other actor |
| Redaction | A single `redact()` applied to every string crossing to the renderer (tokens, `?token=` URLs, absolute home paths in errors) |
| Local-only | If the OpenCode server's location is remote, the panel renders a "local-only" state and issues no requests |
| No telemetry | Nothing leaves the machine; the only outbound calls are to `127.0.0.1`/loopback |
| Diagnostics are copy-only | "Copy diagnostics" fills the clipboard with version + port + last error code — no tokens, no paths below home |

Explicitly rejected designs: token in `localStorage`; a `?token=` query param; a privileged
`AddMcpTool` that proxies Perun writes; auto-approve in the palette; a GUI part that talks to
`/api/runs` directly "because it is only localhost".

---

## 11. Degradation matrix

| Failure | Detected by | UI |
|---|---|---|
| Perun not running | `ECONNREFUSED` on discover | Health pill "not running" + one action: `perun serve` hint, dashboard URL |
| Wrong port / another app on it | `/api/health` 200 without `{ok:true}` | "port 8760 is not Perun" + settings deep link (Perun's own readiness rule) |
| Token missing/unreadable | `401` on the first write | Read paths keep working; writes disabled with "needs `<PERUN_HOME>/api-token`" |
| Remote OpenCode server | `location` has no local project | Panel: "Perun is local to this machine" — no requests, no retries |
| Contract skew | `/api/health.version` vs plugin's `KNOWN` range | One banner: "Perun 0.23 needs plugin ≥0.2" — never a silent partial panel |
| Stream drops | no event for 30 s | Dot → amber, backoff, reconcile-on-reconnect |
| Scheduler heartbeat stale | `/api/health` + overview | Red dot on the home card, same wording as the dashboard |
| Session is a TUI run | `run.standalone` | Stop offered; Run hidden (same rule as `card_controls.js`) |

---

## 12. Testing, DX, observability

- **Unit (vitest):** `snapshot.ts` reducer against recorded SSE fixtures; backoff schedule;
  longest-prefix project match; redaction; `runTail` cursor semantics.
- **Contract:** `rpc.ts` schemas are snapshot-tested, and a generator reads Perun's
  `/openapi.json` to assert that every endpoint the plugin calls still exists with the expected
  method — a Perun route rename fails the plugin build, not the user's panel.
- **Dev loop:** `opencode-desktop --plugin-dir ./opencode-perun --plugin-hot`;
  `opencode-desktop --plugin-index` in CI to assert the plugin contributed what the manifest
  claims (panel, 3 commands, 1 slot, 1 mention provider).
- **E2E:** boot `perun serve --port 0` in a fixture home, start a fake run, assert the panel shows
  phase + tail + attention, then kill Perun and assert the offline state within 2 s.
- **Perf gate:** a synthetic 5 000-event burst must keep the renderer under a 16 ms frame budget
  and CPU under 5 % for 10 s.
- **Observability:** structured `console.debug` gated by `perun.debug` option; error codes
  (`perun.offline`, `perun.unauthorized`, …) instead of free text.

---

## 13. Roadmap

| Phase | Deliverable | Exit criterion |
|---|---|---|
| P0 | Package skeleton, `plugin.toml`, discover + `status`, health pill | `--plugin-index` lists it; offline state correct — **done** |
| P1 | Panel: project header, active run, run tail (SSE) | Live tail within 1 s of a run start — **server half done and tested** (`runTail` + `run.tail` + ring/cursor); the panel draws it on the poll, the push subscription is §18 |
| P2 | Attention inbox + reply, home card, titlebar dot | Reply from the panel lands in the Telegram/dashboard inbox thread — **inbox read path done** (body, age, typed target, dashboard link, tests); the reply is deferred, see §18 |
| P3 | Palette, `perun.run` / `perun.stop`, checks display | Stop closes a TUI terminal run (same path as the dashboard) — **`perun.stop` and the panel's Stop delivered in §24; `perun.run` deliberately not built** |
| P4 | TUI part, agent tools, settings page | TUI shows the same status line |
| P5 | Proposal diff dialog (pinned hashes), publish `@perun/opencode-plugin` | Approve button refused on hash mismatch |

**Fitness functions** (fail the build, not the review):

1. GUI `capabilities` ⊆ `["server-rpc", "embeds"]`, and each declared capability is
   matched by a call in `gui/**` in both directions.
2. No `fetch(` in `gui/**` — only `Server.RpcAsync`.
3. No string matching `api-token|X-Perun-Token` in `gui/**`.
4. Every RPC method has `input` + `output` with `additionalProperties: false`.
5. `gui/**` imports no `node:` builtins.
6. At most **one** `setInterval` in `gui/**`, and only inside `refresh()` — the documented replacement point for the RPC `state` event.

---

## 14. Risks

| Risk | Mitigation |
|---|---|
| GUI plugin API is experimental (contract `1.22`), may change between releases | Pin `contract`, keep every host touch behind `gui/host.ts` (one adapter file), test on each desktop release; the TUI and server parts do not depend on it |
| Installed desktop build may target an older contract than the docs | P0 includes reading `opencode-desktop --plugin-index` on the actual install before choosing the contract number |
| Duplicating the dashboard's logic | Rule: the plugin may render state, never compute it; anything needing Perun business logic is a new REST call, not a port |
| Panel becomes a slow poller | Fitness function 6 + "SSE healthy ⇒ no timer" |
| Two UIs disagree about a run | Both read the same endpoints; the plugin adds no local optimistic state except "cancelling…" |
| Approval prompts annoy users after every edit during development | Use `--plugin-dir` for dev (no prompt), never disable approval in a shipped config |

---

## 15. Decisions log

| # | Decision | Alternative rejected |
|---|---|---|
| D1 | Server part owns all Perun I/O | token in renderer (credential in a UI sandbox) |
| D2 | Read-only RPC in v1, extended only by the operator's own reports (`attentionReply`, `attentionChoose`, `appOpenAck`) | full CRUD (approval surface without the pinned-hash view) |
| D3 | One capability per called host service (`server-rpc`, then `embeds` for the browser pane) | `network` + direct REST (double transport, double auth); declaring a capability "just in case" (an approval for something unused) |
| D4 | Plugin is a projection, not a control plane | reimplementing run/lease logic (two sources of truth) |
| D5 | GUI + TUI share the RPC contract | separate clients per surface (drift) |
| D6 | No terminal/`process` capability, ever | spawning `opencode` from the plugin (Perun's `ProcessTracker` owns that) |
| D7 | Doc lives in `docs/` as a PRD, implementation in its own package | vendoring into `perun/` (the public repo ships runtime only) |

---

## 16. Open questions

1. Package home: standalone repo, or a `packages/` workspace in this repo? (Affects the release
   pipeline in `tools/release.py` and whether the plugin version tracks `perun.__version__`.)
2. Should the home card show cost/usage (`/api/usage`) in v1, or wait for a per-run cost field?
3. Do we want `@run:<uid>` mentions to attach a **summary** (needs a model call) or the tail only?
4. Proposal approval dialog: is a second confirmation *inside* the plugin meaningful when Perun
   already re-checks the pinned hash on claim, or is it theatre?
5. Contract pinning: follow the desktop app's current contract automatically, or lag one release?

---

## 17. Findings — measured 2026‑12‑29

Answers to §14's top risk, obtained from the machine rather than the docs.

**The installed build was the old host.** OpenCode Desktop 2.2.5 (30 Oct 2026) is an Electron app
whose GUI loader wants a **prebuilt CommonJS** `./gui-experimental` bundle that default-exports
`Plugin.define` from `@opencode/plugin/gui` — string evidence in `app.asar`:
`"A plugin's ./gui-experimental bundle must default-export a \`Plugin.define\` from \`@opencode/plugin/gui\`"`,
`"gui-experimental.cjs"`, `"a plugin's GUI must have a window setup, a main setup, or both"`.
No `plugin.toml`, no `defineWindow`, no `--plugin-dir`, no `--plugin-index` anywhere in it.
The `plugin.toml` API in these docs simply did not exist there — the "may target an older contract"
risk was real, not theoretical.

**Upgraded to 2.6.7** (2026‑12‑22, sha256 verified against the published manifest; NSIS `/S`,
per-user, exit 0). It is a native/Rust app: `opencode-desktop.exe` + `opencode-desktop.dll` +
bundled `opencode-cli.exe` 2.6.7, no asar. The documented host is present — `plugin.toml is missing
in ./gui-experimental directory`, `plugin … does not declare required capability`, `--plugin-dir`,
`--plugin-hot`, `--plugin-index`, `@opencode/ui`, `defineWindow`, and the full `ctx.Add*` family.

**Contract.** `--plugin-index` reports each plugin's contract; built-ins ship 1.0 → 1.23, and a
`contract = "1.22"` plugin is accepted (state `Dev, Loading`, no rejection). Pin **1.22** and treat the
host's `plugin-index` output as the gate, not the docs' number.

**Bundled CLI drift.** The app now bundles server 2.6.7, while the `opencode` on `PATH` (what Perun
spawns for runs) is still 2.2.5. Plugins are loaded by whichever server is in play, so a desktop-only
upgrade leaves Perun's runs on the older server. Align the CLI before relying on plugin behaviour
inside orchestrated runs.

**What the index cannot tell you.** A GUI window half is instantiated *per window*, so a headless
`--plugin-index` shows the definition and its state (`Loading`) but not its contributions. Verifying a
panel needs a running window — that is a human-in-the-loop step, not a CI one.

**The packaging bug that hid the panel.** The prototype's `package.json` declared
`"./gui-experimental": "./gui/init.ts"` — the *module* instead of the *manifest*. The published rule is
that the export must resolve to a file named `plugin.toml`; anything else is ignored, and a local
directory **without** an export is looked up at its root only (`<dir>/plugin.toml`), never at
`<dir>/gui/plugin.toml`. The server therefore logged, on every load of the plugin:

```
WARN ignoring invalid ./gui-experimental export pluginID=perun
     reason="Unsupported ./gui-experimental target: file:///…/gui/init.ts"
```

`GET /api/plugin` still reported `features: {server: true, rpc: true}` and `state: active`, because the
server half was fine — the failure was invisible except in the log. Fixed by pointing the export at
`./gui/plugin.toml`. The resolution is cached per process: a fresh server (or a full desktop quit) is
required, `/reload` is not enough, and the desktop must then be approved again because approval is
bound to the plugin's file hashes. The lesson generalises: **when a GUI half does not appear, read the
server log for `ignoring invalid ./gui-experimental` before suspecting the manifest's contents** — a
wrong export target and a wrong `contract` produce the same silence on screen.

**What a live window added** (measured 2026‑12‑31, on 2.6.7 with the operator at the
keyboard). The rest could not be answered by reading the binary.

**The config entry is the install; `--plugin-dir` is only the dev override.** The app's
own onboarding says it ("help me add a plugin to my global OpenCode config"), and that is
literally enough: with `plugins: ["…/opencode-perun"]` in `~/.config/opencode/opencode.json`
the sidecar advertises the window half on `GET /api/plugin` (`features: {server, rpc, gui}`)
and `GET /api/plugin/gui?id=perun` answers with its directory, manifest and a content
revision. The app then keeps its own record — `plugin_trust(id='perun', sha256=…,
trusted_at=…)` in `RUNE_STORAGE_V2` (`%APPDATA%\rune-opencode.stable\opencode.sqlite`,
**not** the older `ai.opencode.desktop\drafts.sqlite`) — and launches it with no flags.
An empty `plugin` table is not "disabled": `enabled` defaults to 1 and the trust row is
what decides. Changing the manifest (a capability, a version, any byte) changes the
revision, so the app records a new `sha256` and asks again; that is the operator's click
and not something a tool may pre-seed. `--plugin-dir <dir> --plugin-hot` remains the fastest
loop for development: under it an edit lands without a restart, as a *Dev* plugin that
skips the trust record entirely.

**Both halves of that install are now the wizard's job.** `PerunSetup.exe` offers the
OpenCode desktop app as its own component and runs `installer/install-app.ps1` **as the
original user**: the app's setup is per user (`%LOCALAPPDATA%\Programs\ai.opencode.desktop`,
`HKCU`), so an elevated run could install it into whichever profile UAC resolved — the same
trap the VS Code companion step has always avoided with `runasoriginaluser`. The script pins
one version and its SHA256 (checked against the publisher's own update feed, not the moving
stable redirect) and calls the app's documented silent switches (`--silent --log <file>`,
which neither launches the app nor adds a desktop shortcut), and it leaves an installed copy
alone because the app updates itself. The plugin side is one `plugins[]` entry, written by
`python -m perun install` into the global config: the wizard registers the plugin, the
operator still approves it in the app, and an uninstall removes exactly that entry. A
machine without the app keeps the dashboard, the terminal surfaces and Telegram; the only
thing lost is the panel.

Two gaps are deliberate, and recorded so nobody "fixes" them by guessing. The macOS
`.pkg` does not fetch the app: it registers the plugin as part of `perun install`, but
`chat_surface.app_path()` only knows the Windows locations, so an installed app there
would still degrade to a terminal — with a reason, which is honest but not a feature. And
the web and cold-start installers (`setup.ps1`, `setup.sh`, `bootstrap.ps1`) do not
download it either: they clone a checkout and wire it, and the wizard is the path that
installs software.

```
plugin perun: reloaded: compile 1.402 ms off the UI thread, swap 1.500 ms on it
```

**`--plugin-index` proves the manifest parses, not that a window loaded it.** It lists
the contributions (`panel: perun.perun Perun`, `perun.perun-status`, `Dev, On`) with
`--plugin-dir`; a plain launch prints nothing about the plugin at all, and that silence is
the same whether the entry is wrong, the trust record is missing, or the export misses.

**`--write-plugin-types <dir>` is the schema oracle.** It writes `opencode.d.ts`,
`types/ui.d.ts`, `types/plugin.d.ts`, `plugin.schema.json` and `tsconfig.json`, and
prints the contract the build actually speaks (`contract 1.23` on 2.6.7). When the docs
and the build disagree, this is the build. The manifest schema confirms nothing about
*when* a plugin runs: there is no activation field, only `entry` (window half) and
`app` (app half), `capabilities`, `os`, `channels`, `stores`, `settings_search`.

**A plugin's own errors land in the app's stderr**, prefixed `plugin <id>:`. A render
that throws shows up per frame, with the plugin's stack — which is how the first real
bug was found:

```
plugin perun: Error: ui.text needs a string, got null
    at <anonymous> (init.ts:556:15)
```

**The RPC envelope is `{"output": …}`.** `Server.RpcAsync(id, method, input)` resolves
to `{ok, status, json, text, error}`; for `/api/rpc/<id>/<method>` the parsed `json` is
`{"output": <the method's return value>}`. Reading `json` as the result makes every
field `undefined` — no exception, no log, no tab, and then a `ui.text(null)` crash the
moment something indexes a map with `undefined`. Unwrap once, at the transport edge.

**Dormancy is real for the host's own plugins, and measured false for ours.** The
host parks plugins it is not showing (`plugins: goal sleeps again (nothing shows it)`,
`apps/desktop/src/plugin_host/runtime/dormant.rs`), and the prototype's polling lives in
the window half, so the tab claim looked like it would need a click. It does not: with
the plugin loaded by `--plugin-dir`, a **fresh launch** claimed a pending app run's tab
and acked it with **no click at all** (`app_open_at` cleared within one poll). The setup
body's `startPolling()` is enough; no `app` half is needed for this.

**The dashboard belongs in the app's own pane, not the OS browser.** `System.OpenExternal`
hands the URL to the browser, and the browser opens another tab on every call — nothing in
that path can focus the tab already showing the page, which is exactly the "new instance
every time" the operator reported. `Browser.OpenAsync({url, sessionId})` opens a page in
the session's side region, and `BrowserTab.Show()` selects the tab that is already there;
`browser.tabs.focus` is the built-in tool's name for the same call. Reuse is matched on the
**origin**, because every Perun page is one document with a hash route — `#/attention` and
`#/runs` are one tab, navigated. `System.OpenExternal` stays as the fallback for a build
without a browser engine, so the button never does nothing.

**Keybinds are readable, so do not guess them.** `command.catalog.v1` in `drafts.sqlite`
lists the catalog's bindings; the binary holds the defaults (`mod+k, mod+shift+p` →
`command.palette`, `mod+shift+u` free). A plugin command bound to a host key opens the
host's thing and looks broken.

**Verification recipe.** `POST /api/runs/app` with `{project, prompt}` creates the
session and the run; `app_open_at` set means "not opened yet". A window that claims it
clears the field (`POST /api/runs/{uid}/app-open` with `opened: true`), which is the
only end-to-end signal that the tab really opened — the session appearing in
`active_sessions` only says a turn is running.

---

## 18. P2 as delivered — headless half (2026‑12‑29)

The parts of P2 that do not need a window are done, tested and measurable:

**Run tail.** `src/perun/tail.ts` projects Perun's run-event vocabulary (`queued`, `start`, `session`,
`text`, `reasoning`, `tool`, `error`, `end`) into lines, with four properties that make it usable rather
than merely informative:

- **A ring, not a transcript.** 400 lines, `seq` keeps growing across eviction, `dropped` says how much
  scrolled off — so "you missed 12 lines" is knowable instead of silent.
- **A cursor.** `runTail({runUid, cursor})` returns only newer lines; a remount or a reconnect is O(1)
  and cannot re-render the same text twice.
- **Redaction on the way in.** Every line passes `redact()` (which now also catches a bare `token=…` in
  prose, not just a URL query) and is truncated, because a tail ends up on screen and in logs.
- **A finite stream.** Perun 404s a finished run, so `client.stream` gained `shouldRetry`; the tail loop
  stops instead of polling a dead run every 30 s. A closed run keeps its ring, so the panel can reopen it.

The service opens **one** tail at a time (the panel shows one run) and sweeps it after two minutes of
nobody asking — no timer of its own, the sweep rides the reconcile pass.

**Inbox.** `attention` now returns the body (redacted), the age, the typed target, and a `link` to the
dashboard inbox — built server-side so the renderer never assembles a Perun URL. Answering stays out:
`POST /api/attention/{id}/reply` is a mutation, and v1's whole premise (D2) is that the plugin is a
projection. A reply needs a decision, not a patch: it would turn the plugin from a lens into an actor,
with the pinned-hash/audit questions that implies.

**Project resolution.** `projectFor({directory, sessionId})` now falls back to the run's project when the
session's folder is unknown to the registry. A session surface may not know its directory; a run always
names its project, so the fallback is a fact rather than a guess.

**Verification.** 49 tests (was 34), including `test/service.test.ts`, which stands up a fake Perun over
real HTTP and drives `discover` → `overview` → `attention` → `runTail` → cursor resume → 404-on-a-ghost
run. A stream cannot be honestly tested with a stubbed object; this test covers the wire.

Still missing, and blocked on a window: the panel's **push** subscription. The server already emits
`state` and `run.tail`, but the GUI-side API for subscribing to *a plugin's* RPC events is not documented
(the documented `Server.OnEvent` covers host events, and the plugin-facing `events.on` needs an
OpenCode client the window half does not have). Guessing it is exactly the class of mistake the export
bug taught us to avoid, so the panel keeps one documented timer inside `refresh()`, and the swap is one
function when the API is confirmed on a running build.

---

## 19. Audit of the prototype (2026‑12‑29)

A pass over the package asking one question: *does the code do what the contract, the docs and the
tests claim?* Nine defects, all fixed, and seven accepted with reasons.

### Fixed

| # | Finding | Why it mattered | Fix |
|---|---|---|---|
| A1 | `tailSlice(limit)` returned the **newest** N lines but set `cursor` to the newest line, so a consumer with a small limit silently skipped everything before them | A slow or throttled reader loses output with no signal — the exact failure a tail exists to prevent | Drain semantics: oldest-first from the cursor, and `cursor` is the last line actually returned. A six-line run read two at a time now yields all six |
| A2 | The panel passed `limit: 40` and no cursor, then replaced its buffer with the response — so a run with more than 40 lines showed a frozen window | Silently stale UI | The window half keeps `tailCursor` + a 40-line buffer and appends pages, resetting both when the run changes |
| A3 | `state` was emitted once per Perun SSE frame (~1/s of activity plus every run event) to every client | A broadcast per frame for a one-line title bar | Coalesced to ≤4 Hz with one pending timer, flushed and cleared on teardown |
| A4 | `run.tail` was emitted per text delta | Dozens of RPC events per second during streaming | Batched per run into 150 ms windows carrying a line count |
| A5 | The idle sweep of tails lived inside `refresh()`, which returns early when Perun is unreachable | Tail entries (and their rings) accumulated while Perun was down | Swept on both paths |
| A6 | The global stream captured the client once, so if Perun moved ports the panel kept listening to a socket nobody owned | Silent staleness after an operator changes `config.json` | `refresh()` reopens the stream when the resolved base URL changes |
| A7 | `--json --tail` printed an empty `lines` array because the stream is asynchronous | Looks like "the run printed nothing" | Waits up to 3 s for the first lines, then reports honestly |
| A8 | Nothing tied the implementations to the contract — a missing `dropped` would only surface as `rpc.invalid_output` in a user's window | The contract was documentation, not a check | `test/validator.ts` (a JSON-Schema subset) + `conforms()` on the real output of every method, plus a test that the checker itself fails a bad shape |
| A9 | `redact()` missed a bare `token=…` outside a URL query | A model's error text or a tool title could carry a secret to the screen | New rule, with a test that it does not over-redact `token=` with nothing after it |

### Accepted, with the reason

| # | Finding | Decision |
|---|---|---|
| B1 | **One tail at a time**: opening a tail for run B closes run A, so the `perun_tail` tool can kill the panel's tail | Needs a cap policy (how many SSE connections may one plugin hold?). Deliberate for now: one panel, one run |
| B2 | The panel still **polls** | The GUI-side subscription API for a plugin's RPC events is undocumented; guessing it is how the export bug happened |
| B3 | No attention **reply** | A mutation; v1's premise (D2) is projection. Needs a decision, not a patch |
| B4 | `attention.link` points at `/#/attention`, the inbox, not one item | Per-item dashboard routes exist; I did not verify their shape, so a list link is honest where a deep link could be dead |
| B5 | `recall()` swallows every error and returns `[]` | A token-less search is indistinguishable from "nothing found". Should return a reason field |
| B6 | `Rpc.define(SPEC as never)` | The cast defeats checking, but `@opencode/plugin` is not installed here, so the spec cannot be typed. Revisit when the package is a dependency |
| B7 | The GUI half is unverified by eye | Needs a running window — panel, title bar, `/perun`, approval prompt |

**Verdict.** The transport and the projection are sound and now guarded by tests that would have caught
every defect above. The weak spots are exactly where the code cannot be executed here: the GUI contract
(B2, B7) and the one design limit I chose rather than discovered (B1).

---

## 20. Closing the audit (2026‑12‑29, later the same day)

"Fix all" — every accepted finding, closed with evidence rather than a promise. Two of them turned out to
be hiding real bugs, and one of those made the plugin inert while Perun was down.

### B1 — one tail at a time → rings are cheap, sockets are not

Rings cost 400 lines; a live SSE connection costs a socket on both sides. So they are now budgeted
separately: **8 rings kept, 2 live**, and the least recently read stream is the one frozen when a third is
asked for. A frozen tail keeps its lines, its `cursor` and its `dropped` count — it stops growing and says
`reason: "evicted"`. Re-subscribing was rejected on purpose: Perun replays a run from the start, so
reopening would duplicate every line, which is worse than honest staleness.

`runTail` therefore answered a question it could not answer before: *why* is this tail not moving —
`ended`, `evicted`, `unknown-run`, `unreachable`, or `""` (still live). The panel renders that instead of a
frozen list.

### B2 — push, with the poll as the net

The documented route in is `Server.OnEvent(prefix)`: "a signal for server events whose type starts with
`prefix`", and RPC events are published on that same feed as `rpc.<id>.<name>` (`packages/core/src/rpc.ts`
publishes them to the bus; `packages/protocol/src/groups/event.ts` admits every `rpc.*` type). The window
half now subscribes to `rpc.perun.state` and `rpc.perun.run.tail` and coalesces them into one refresh.

Verified on a real `2.6.7` server, not inferred: `GET /api/event` delivered `rpc.perun.state` frames
(`{"seq":5,"detail":"Perun is not running"}`) while the panel was closed.

Two things kept it honest. First, those subscriptions are **live only**, so the 30 s reconcile stays as the
net — and the panel shows `live` or `polling` from the last push it saw, so the mechanism is visible rather
than assumed. Second, the emit call used to end in `.catch(() => {})`; a push that cannot be emitted is a
broken push, so it is now reported once to the server log (never with a payload).

### The bug behind B2 — a plugin that started while Perun was down stayed down

`openStream()` returned early when no client had been resolved, and the reconcile timer was *inside* that
function. So a machine that booted before Perun left the plugin with no loop at all: `overview` answered
from a snapshot taken at startup, forever, and nothing ever re-resolved discovery. The panel would say
"Perun off" until the app was restarted.

The loop is now unconditional and the offline branch drops the dead client and stream so a later pass can
resolve a new one. Guarded by a test that starts the service against a closed port, then starts Perun on
that port and asserts the plugin notices **without anybody calling `refresh()`**.

### B3 - the operator's mutations, and nothing else's

An inbox you can read but not answer sends the operator to another window for the only thing left to do.
`attentionReply` posts to Perun's own `/api/attention/{id}/reply` with Perun's token; Perun's guard, approval
and audit stay where they are. Nothing in OpenCode changes - not a file, not a session, not a run. The second
mutation is the same shape (`appOpenAck`, §22): it reports that a window opened a tab. Both exist because a
panel with a button whose only effect is in another window is a tour, not a tool.

The line held on the other side: the agent-facing `perun_*` tools stay read-only. An agent must not be able
to answer a question that was asked *of* the operator. The panel's reply box is `ctx.CreateEditor` +
`ui.field` with `onSubmit`, both documented in the 1.22 contract; a refusal (`that ask is gone`, `already
answered`, `Perun needs its API token`) comes back as a sentence in the panel, not an exception.

### B4 — the deep link that does not exist

Verified instead of assumed: `web/js/perun.js` routes `#/attention` and nothing beneath it — `viewAttention()`
takes no argument and `parseHash()`'s `sub` is unused there. There is no per-item route to link to, so the
list link is not a shortcut, it is the only valid target. Recorded in the code beside the string.

### B5 — a search that cannot run says why

`recall` now returns `{reason, facts}`: `""` when the search ran, `an empty query matches nothing`,
`Perun is not reachable`, `Perun needs its API token: <PERUN_HOME>/api-token`, or the status Perun answered.
"Nothing found" and "you are not authorized" used to be the same empty array; only one of those is the
operator's to fix.

### B6 — `as never` is gone, and the spec type-checks

`@opencode/plugin@2.6.7` is published, so the real types are available (kept outside the package: a
`node_modules` tree inside a plugin folder is watched and hashed by the app). `Rpc.define(SPEC)` now compiles
without a cast, and `tools/typecheck.mjs` makes that a gate:

```
server half: typechecks clean
gui half: typechecks clean
```

The JSON-Schema values are `unknown` in TypeScript by design, so each handler narrows its input in one
`shape<T>(input)` call — the runtime has already validated it against the same schema, so the cast restates
something Perun guarantees instead of erasing the whole method signature.

The GUI half compiles against `gui-experimental/opencode.d.ts` (contract 1.23) — and immediately paid for
itself: `justify: "space-between"` is a valid-looking string the contract spells `"between"`, and the type
checker was the only thing that noticed. That is now a regression the gate catches (proved by re-introducing
the string and watching it fail).

### B7 — verified everywhere it can be, without a window

| Claim | How it was checked |
|---|---|
| The manifest resolves | fresh `opencode serve` → `GET /api/plugin` → `features: {server: true, rpc: true, gui: true}` |
| The bundle is exactly what the app reads | `GET /api/plugin/gui?id=perun&include=files` → `gui/init.ts`, `gui/plugin.toml`, `revision` sha256 (the approval hash) |
| The manifest survived editing | `capabilities = ["server-rpc", "embeds"]` in the served `plugin.toml`; `contract = "1.22"` |
| The RPC surface is live and conforms | six methods called over HTTP and validated against `PERUN_RPC` |
| Push reaches the window | `rpc.perun.state` frames on `/api/event` |
| The window half is not guesswork | `tsc` against the shipped 1.23 declarations |

What remains is what only a window can show: the panel tab, the title-bar item, the `/perun` command and the
approval prompt. One launch, and the same launch confirms the last open question — whether the desktop app's
**own** server, whose plugin resolution was poisoned before the export fix, re-resolves the manifest after a
full quit. Resolution is cached per process; `/reload` is not enough.

**Verdict.** The audit is closed except for the human check. The interesting finding was not on the list:
the plugin could not survive Perun being down at startup, which no test touched because every test started
Perun first. That is the shape of the risk that remains — not the code the tests run, but the boot orders
nobody thought to reproduce.

---

## 21. First launch on the real app (2026‑12‑29, evening)

The plugin was approved and reported as enabled, and **nothing appeared on screen**. That turned out to be
the expected behaviour of a panel, not a defect — but getting to that answer took four dead ends, recorded
here so the next person starts at the end.

### What the app itself says

`opencode-desktop.exe --plugin-index`, run inside the plugin folder, is the host's own inventory and the
strongest check available without eyes:

```
plugin index: plugin: perun 0.2.0 (contract 1.22, Dev, On) from …\opencode-perun\gui
plugin index: panel: perun.perun Perun
plugin index: command: perun.perun-status Perun: status [mod+shift+p] section None
plugin index: command: perun.perun-refresh Perun: refresh [] section None
```

Those contribution lines only exist if the window half's setup callback **ran**. So on a 1.22 host,
`Server.OnEvent`, `ctx.CreateSignal`, `ctx.CreateEditor`, `ctx.AddPanel`, `ctx.AddTitlebarItem` and
`ctx.AddCommand` all exist and all executed. `Dev` is the channel a folder plugin loads as; `On` means the
approval took.

The same launch closed the question §20 left open: the app's **own** server, whose plugin resolution was
poisoned before the export fix, resolves the manifest correctly in a new process —
`features: {server: true, rpc: true, gui: true}`, `revision 27ab7477…` over `gui/init.ts` + `gui/plugin.toml`.

### Checks that make "it is registered" more than a claim

| Claim | How it was checked |
|---|---|
| `gui/plugin.toml` is a valid manifest | validated against the host's own `gui-experimental/plugin.schema.json` (draft‑07, `additionalProperties: false`): every key used is declared, every required key present |
| The contributions are shaped right | read out of `opencode.d.ts`: `TitlebarItemView.label` (not `text`), `CommandSpec.slash.name`, `PanelSpec.launcher` defaulting to true, `alwaysInTitlebar` `@since 1.22` |
| The approval is what "enabled" means | the app's sqlite: `plugin_trust(id='perun', sha256='48be1a59…')` — and **no** row in `plugin`. An empty `plugin` table is not "not enabled" |
| Perun's side of the panel works on this machine | `perun-status --json` → reachable 0.22.10, 6 projects, idle, `$154.84 · 143M tok / 24h`; `--reply 999999` → `reply #999999: that ask is gone`; `--tail` → `no active run to tail` |

### Why nothing was on screen

A panel is a **tab in the side region**, not a surface the host opens for you. It is offered through the
launcher (`+` / New tab view), through `AddCommand { slash: { name: "perun" } }` as `/perun`, and through
the command's bind (`mod+shift+p`). The title-bar item is a separate contribution, and in the Side‑Tabs
layout the host moves it into the sidebar footer rather than the top bar. Expecting a button to appear was
the actual mistake.

### Dead ends, so they are not repeated

- **No DevTools.** `opencode-desktop.exe --remote-debugging-port=9222` does not open one (`/json/version`
  refused). The shell is a native host (`apps/desktop/src/plugin_host/…` inside `opencode-desktop.dll`), not
  a browser renderer, so there is no CDP to attach to.
- **The app logs to stderr, and a detached launch throws it away.** `last-fault.txt` is full of
  `stdio_print_failed` panics from exactly that. Launch with `-RedirectStandardError` and it prints GPU,
  jump-list, notification and `plugins:` lines — useful, but it never named a plugin error here.
- **`last-fault.txt` is a crash log, not a plugin log.** Its newest entry predates all of this.
- **"Nothing shows it".** The one plugin-ish line a fresh start emits, `plugins: goal sleeps again (nothing
  shows it)`, is the host's own scheduler note, not a verdict on this plugin.

### State of play

Everything the plugin does is verified except one click: whether the panel's `render` draws. If it opens
blank or shows an error row, `view.Memo` / `ui.*` signatures are the next suspect — they now compile against
the host's declarations but have never been executed. If the launcher shows no `Perun` card at all, the
`launcher` / `pane` defaults on a 1.22 host are, and they should be pinned explicitly.

Nothing is committed: `packages/opencode-perun/` is still untracked, and the changelog carries the prototype
entry under "Unreleased".

---

## 22. The app as a chat surface (2026-12-29, later)

The first thing the operator asked for on a real app was not a panel feature: **"when the app session is
active we can't use Focus from the project card"**. That is not a plugin bug, it is a product gap - Perun's
card could only focus a terminal *it* had spawned, so a chat living in the desktop app was invisible to it.

### What was decided

* **The surface is a property of the project**, with a machine-wide default: `projects.chat_surface` (empty =
  inherit `Settings.default_chat_surface`) resolving to `tui`, `vscode` or `app` in `perun/chat_surface.py`.
  A value that cannot work - `vscode` without a link, `app` without the executable - **degrades to `tui` with
  a reason** instead of storing a preference that silently does nothing.
* **An app run is a run.** `POST /api/runs/app` records the same row the TUI path records (Perun creates the
  OpenCode session, so usage, the tail and Stop all work), plus `surface="app"`. Nothing is spawned: the app
  is the operator's window.
* **Focus raises the app window.** No marker, no pid - Perun never spawned it, so the process name
  (`opencode-desktop.exe`) is the evidence, and a wrong window would be visible and harmless.
* **Stop interrupts, it never kills.** An app run has no process of Perun's; "stop" means `interrupt` on the
  session and mark the run cancelled, leaving the window - and every other tab in it - alone.
* **A chat the operator started in the app still lights its card.** `/api/runs/active` reports
  `app_sessions` (the service's active sessions, mapped to a project through the session's own
  `location.directory`), and the card offers Focus for it through `POST /api/app/focus`.

### The one hop that needed the window

The plugin had to open the session's tab, and the contract already had the tool: `Tabs.Open({ sessionId })`
in the window half, **no extra capability** (the schema lists none for `Tabs` or `Layout`; `embeds` was added
later and only for putting a *page* in the side pane, which `Tabs` never does — that grant is what the
Dashboard button needed and what §25 is about). The hop is a handshake,
not a command channel:

1. Perun sets `runs.app_open_at`; `overview` carries it as `appOpen: [{runUid, slug, sessionId, requestedAt}]`.
2. The window opens the tab (current server, then `local`, then every listed server key) and calls
   `appOpenAck`. Perun clears the flag, which is what stops the next poll from reopening a tab the operator
   has since closed. A refused open stays pending, so a window that was not ready retries.

### The title bar that lied

The pill read `overview.status`, which starts `offline`, and the only refresher was the panel's `render` -
so a window that never opened the panel showed **`Perun off`** about a healthy Perun. The first read and the
30 s reconcile now start with the window (the host re-runs `show()` after any signal the plugin fires, which
is documented on `TitlebarItemSpec.show`), and the panel's mount only covers the case where it happened
first. This was the actual bug behind the screenshot that started §22, not a daemon problem.

### Also fixed while here

An explicit `PERUN_URL` is now the whole discovery list. Falling back to `config.json` and then port 8760
after the operator named a URL could reach a *different* Perun - and made "Perun is down" untestable on a
machine running one (the plugin's own offline test failed for exactly that reason).


---

## 23. The whole window (2026-12-29, last)

Asked to check whether the plugin showed everything it should, the answer was no, and not only in the
places the README already admitted: the panel fetched an ask's redacted body, its typed target and its
dashboard link, then drew a title and an age. The one action the panel exists for - answering - was the
one it could not do honestly.

### What was wrong

* **The question was never shown.** `attention` returns `body` (server-redacted, 500 chars) and `link`;
  the window's `InboxItem` did not even declare them.
* **Every card got a "Reply" button.** Perun reads a typed answer to a permission card as a *rejection*
  carrying the operator's reason, and refuses text on a proposal outright ("this one needs one of the
  buttons"). Typing "allow" on a permission card denied it.
* **Only the newest ask could be answered**, though three were listed.
* **"+N more" counted the page it fetched** (five), not the inbox: twelve open asks read as "+2 more".
* `overview.paused` listed other paused projects and nothing drew it.

### What the window half is now

| Surface | Reads | Does |
|---|---|---|
| panel (+ launcher card) | status, project, other paused projects, counts, spend, **checks**, inbox, tail | selects an ask, replies, chooses, opens the dashboard |
| title bar | `overview.status` | opens the panel |
| composer pill | status, this session's run, paused, open asks | opens the panel; absent when it has nothing to say |
| settings page | the same snapshot | refresh, open the panel, open the dashboard; read-only |

The answer controls follow the card, not a guess: a permission card gets **Allow once / Always allow /
Deny** plus the text field (a typed answer is the denial with a reason), a proposal gets **Approve /
Reject** and the sentence saying text cannot land, a card with `options` gets one button per label, and a
plain ask gets the field. `Always allow` opens `Dialog.ConfirmAsync` first because Perun refuses a
persistent choice without confirmation - a stray tap must not become a standing rule.

Two contract additions carry it: `attention.options` (the card's own labels) and `attentionChoose`
(`POST /api/attention/{id}/choose`, with `confirm`), plus `overview.dashboard` so the window never
assembles a Perun URL itself. Both mutations keep the rule from §20: they change Perun, never OpenCode.

### What is still not there

The **TUI half** - OpenCode's terminal UI is a different runtime (its own plugin entry and components),
not this package's `gui/`, and the terminal already gets Perun through the `perun_*` tools. A per-item
dashboard deep link still has no route to point at (`#/attention` only), so the link opens the inbox.
Everything else the README used to list as "not done yet" is built and type-checked; whether `render`
paints is the one thing no test here can answer.

## 24. Stop, from inside the app (2026-12-30)

The one thing a panel that reads runs could not do was the thing a working card exists for: stop one.
Stop lived in the dashboard, which meant an operator watching a run in the app had to switch windows to
end it. P3 asked for `perun.stop`; this is it.

* **`runStop`** is an RPC method, not a second implementation. The window asks the server half, and the
  server half calls Perun's own `POST /api/runs/{uid}/cancel` with Perun's token - the same call the
  dashboard card makes, so the meaning of Stop cannot drift between the two: a headless run is
  cancelled, a terminal run closes the window Perun opened, an app run's turn is interrupted through the
  OpenCode service and every tab stays open. No capability is added (`server-rpc` only).
* **The answer is carried, not assumed.** `interrupted` is false when the app chat was merely idle and
  nothing was interrupted, and the panel says so instead of a cheerful "Stopped" that did nothing.
* **It only ever stops this session's run.** The panel button appears when `projectFor` reports a
  `runUid` for the panel's own session. The palette command has no props, so it asks the host which
  session is routed (`Sessions.Routed()`), maps that to a run through the same method, and declines
  politely when the chat was started inside the app and Perun has no record to stop - the app's own stop
  key is the honest answer there.
* **`perun.run` is not included.** Opening a chat in the app is what the app already does; a command that
  merely opens another tab would be a second way to do the same thing, and the plugin's rule is that a
  mutation it offers must change something only Perun can change.

The other half of the same complaint was the dashboard calling a chat "working" for as long as its row
lived - up to 24 h - because an app run has no process to watch. `/api/runs/active` now marks each run
`working_now`, false when an app run's session is not among the active ones, and the card treats such a
run as *awake*: the record and its Stop are still there, but the pip no longer claims the agent is
working. `app_sessions` already reported a turn that is running now; this is the same fact applied to
the run row itself.

## 25. The Dashboard button, and what the host kept silent about (2026-12-31)

The operator asked for one thing: pressing Dashboard must not add another page every time. Four
presses produced four pages, three times in a row, because each layer of the host answers a different
question and says nothing when it refuses.

* **The capability is the gate, and its refusal is invisible.** The browser service and the `browser`
  contract both require `embeds`. Without it in the manifest, `Browser.Available()` reads false, the
  service is refused without an error, and the panel's fallback (`System.OpenExternal`) hands the URL
  to the OS browser - which cannot focus a tab it already opened, so every press was a new browser tab.
  Nothing in any log said "capability". The manifest now declares `["server-rpc", "embeds"]`, and the
  fitness test ties each declared capability to a call site in both directions.
* **`Browser.OpenAsync` is not the entry point.** It resolves `null` when it declines, and `null` is all
  it says. `Contracts.Use("browser")` is the documented door: `canOpen(session)` answers whether this
  session may take a page (false unless it is the routed, browser-eligible one) and `open(session, url)`
  puts it in the side pane. A press is also the sign of intent that starts the engine, so it is
  `Browser.Prepare(20)` then `open`.
* **`Browser.Tabs()` cannot see the pages this plugin opened.** A page opened through the contract is
  `agentDriven`, and the live list left them out entirely - a press with two of them on screen logged
  `0 page(s) open`. The stored list knows: `Layout.StoredPanels(session)` names the side-region tabs
  (`browser:4`), `Browser.List(session, names)` turns those names into records.
* **A closed tab has no address, so it cannot be matched by URL.** After a restart the record reads
  `browser:4(closed):no-url`: the tab exists, the address is gone. Matching on origin therefore found
  nothing and opened another page - the bug, stated by the host itself. The name survives, so reuse is
  by name: the tab this button opened is remembered per session (`Store.SessionValue`) and restored with
  `Layout.OpenPanel("browser:4", { mode: "select" })`, which starts the page in the existing tab.
* **The page is the overview, not the inbox.** The snapshot published `/#/attention` as `dashboard`, so
  the button named "Dashboard" landed on "Needs you" on every press. It publishes `/#/dashboard`; an item
  that needs the operator carries its own `/#/attention` link, and a test now pins both.
* **One line per press, in the plugin console.** `dashboard: opened … (0 stored tab(s) […])`,
  `dashboard: selected browser:11`, or `dashboard: opening in the system browser (<reason>)`. A button
  whose failure mode is "nothing happened, or something extra happened" has to say which it did; every
  round of this bug was diagnosed from that line.

Measured on 2.6.7 with the plugin installed the ordinary way (config entry + one trust click, no flags):
press 1 opened a page and recorded it, presses 2 and 3 reported `selected browser:11` with no new tab.

**The trade-off, stated once.** A page in the side pane can be focused, navigated and closed with the
session it belongs to; a page in the OS browser survives the app but cannot be focused by any caller.
Perun chooses the pane, because "don't make a second one" is impossible in the other direction.
