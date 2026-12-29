# opencode-perun — prototype

Perun for **OpenCode Desktop**: project state, active runs, a live run tail, open
attention and 24 h spend, in a side panel next to the session you are in — and a
reply box for the ask that is waiting on you.

Status: **prototype (P0 + P1/P2 of `docs/DESKTOP_PLUGIN_PRD.md`, plus §22)**. The transport,
the projection, the tail, the inbox, the reply and the contract are done and tested.
The GUI half is written against contract `1.22`, type-checks against the host's own
`1.23` declarations, and the host **loads, approves and enables it**: the app's own
plugin index reports `perun 0.2.0 (contract 1.22, Dev, On)` plus the panel and both
commands (`docs/DESKTOP_PLUGIN_PRD.md` §21). It also opens the tab for a run started
from Perun's dashboard on the app surface (§22). What is left is one click — opening
the panel — because a panel is a side tab, not a button the host invents.

## What is verified (2026‑12‑29)

| Fact | Evidence |
|---|---|
| OpenCode Desktop **2.6.7** is installed (was 2.2.5, an Electron build with the *legacy* `.cjs` GUI host) | installer sha256 matched, `install.json`, `opencode-desktop.dll` |
| The GUI host resolves this package's manifest | fresh server: `GET /api/plugin` → `features: {server: true, rpc: true, gui: true}` |
| …and serves the exact bundle the app will read | `GET /api/plugin/gui?id=perun&include=files` → `gui/init.ts`, `gui/plugin.toml`, `revision` = sha256 |
| The app loads, trusts and enables it | `opencode-desktop.exe --plugin-index` → `plugin: perun 0.2.0 (contract 1.22, Dev, On)`; the window half's setup therefore ran |
| …and the contributions are really registered | same index: `panel: perun.perun Perun`, `command: perun.perun-status [mod+shift+p]`, `command: perun.perun-refresh` |
| `plugin.toml` is a valid manifest by the host's own rules | checked against `@opencode/plugin/gui-experimental/plugin.schema.json` (`additionalProperties: false`) |
| The GUI export must point at **`plugin.toml`**, not the entry module | server log: `ignoring invalid ./gui-experimental export … Unsupported target: …/gui/init.ts`; resolution is cached per process, so the app has to be fully quit, not reloaded |
| Push works: the plugin's own RPC events reach the event feed | `GET /api/event` on a live server → `rpc.perun.state` frames, types `rpc.<id>.<name>` |
| Every method's output conforms to the contract on disk | live calls to `status`, `overview`, `attention`, `runTail`, `attentionReply`, `attentionChoose`, `recall` validated against `PERUN_RPC` |
| `X-Perun-Token` is required only for unsafe methods | `perun/server.py::_token_ok`, safe-method middleware |
| Perun's run vocabulary is `queued·start·session·text·reasoning·tool·error·end` | `perun/orchestrator.py` publishes exactly these on `/api/runs/{uid}/stream` |

## Layout

```
src/perun/discover.ts   where is Perun (PERUN_URL → config.json → default), and is it really Perun
src/perun/client.ts     token (per call), fetch, SSE parser, backoff, redact
src/perun/project.ts    session directory → project slug, session → run, phase/paused normalization
src/perun/snapshot.ts   pure reducer: SSE + HTTP → one state; deriveView() is all the panel reads
src/perun/tail.ts       pure run tail: event → line, ring buffer, cursor, summary
src/perun/service.ts    composition; the only thing host adapters touch
src/rpc.ts              the single contract (JSON Schema), shared by every half
src/index.ts            server half: `perun` RPC + read-only perun_* tools  (needs @opencode/plugin)
gui/plugin.toml         contract 1.22, capabilities = ["server-rpc"]
gui/init.ts             window half: panel (project, tail, inbox, reply) + title bar + 2 commands
bin/perun-status.ts     the panel, in a terminal — the acceptance test
tools/check-syntax.mjs  every .ts strips cleanly (no typescript needed)
tools/typecheck.mjs     both halves against the host's real types (needs them installed)
test/                   54 tests: projection, tail, SSE, backoff, discovery, service-over-HTTP, contract
```

## Run it

```sh
cd packages/opencode-perun
node --test "test/*.test.ts"          # 54 pass
node tools/check-syntax.mjs           # 20/20 files strip cleanly
node tools/typecheck.mjs              # both halves against @opencode/plugin's types
node tools/typecheck.mjs --install    # fetch those types first (into %TEMP%/opencode/typecheck)
node bin/perun-status.ts              # live: state, runs, inbox, checks
node bin/perun-status.ts --watch      # follow /api/stream
node bin/perun-status.ts --tail       # live tail of the first active run
node bin/perun-status.ts --tail <uid> # live tail of one run
node bin/perun-status.ts --reply 12 --text "ship it"   # answer one ask
node bin/perun-status.ts --json       # the panel payload
```

`typecheck.mjs` keeps the host types *outside* this folder on purpose: a
`node_modules` tree inside a plugin folder would be watched and hashed by the app.

Load the GUI half into the desktop app without touching any config:

```sh
& "$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-desktop.exe" `
  --plugin-dir C:\my_apps\perun\packages\opencode-perun
```

or permanently, in `~/.config/opencode/opencode.json`:

```jsonc
{ "plugins": ["C:/my_apps/perun/packages/opencode-perun"] }
```

The app asks once for permission, listing where the plugin came from and the one
capability it wants. Approval is bound to the files' SHA-256, so editing any file
asks again.

### Open the panel

The host does not open a panel for you, it offers it. Three ways in, from a session:

- the **`+` / New-tab view** in the side tab strip → a launcher card titled **Perun**;
- **`/perun`** in the composer (`AddCommand { slash: { name: "perun" } }`);
- **`Ctrl+Shift+P`** (`mod+shift+p`), the command's own bind.

The title-bar item is a separate contribution: a small **Perun** label that becomes
`Perun · working` / `Perun · waiting`, or `Perun off` when the daemon cannot be reached.
In the Side-Tabs layout the host moves it into the sidebar footer rather than the top
bar; clicking it toggles the panel.

If nothing appears at all, that is a load question, not a panel question — ask the host:

```sh
cd packages/opencode-perun
& "$env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-desktop.exe" --plugin-index
# plugin index: plugin: perun 0.2.0 (contract 1.22, Dev, On) from …\opencode-perun\gui
# plugin index: panel: perun.perun Perun
# plugin index: command: perun.perun-status Perun: status [mod+shift+p] section None
```

No `Dev, On` line means the app has not trusted this folder. No `panel:` line means the
window half did not run — and those contribution lines only exist if its setup body did.

## Push, with the poll as the net

The server half emits two RPC events (`state` at most 4 Hz, `run.tail` batched into
150 ms windows). The window half subscribes with `Server.OnEvent("rpc.perun.…")`,
which is the documented way to receive a plugin's own events — RPC events arrive
prefixed, `rpc.<id>.<name>`, and `OnEvent` matches the start of a type.

It is not fire-and-forget: those subscriptions are **live only**, so an event
emitted while the window was disconnected is simply gone. A slow 30 s reconcile
stays, and the panel shows `live` or `polling` so the difference is visible instead
of a mystery. That is the same rule Perun itself follows — events for immediacy, a
poll for the truth.

## Run from the dashboard, here

A project whose chat surface is the app (`projects.chat_surface = "app"`, or the
`Settings.default_chat_surface`) is started from Perun's project card like any
other run: Perun creates the OpenCode session, records the run with
`surface="app"`, and marks it pending. This window opens that session's tab on
its next refresh (`Tabs.Open({ sessionId })` — the current server, then `local`,
then every listed server key) and acks it, which is what keeps a later poll from
reopening a tab you closed. A failed open stays pending and is retried.

That is deliberately a handshake, not a command channel: `overview` carries
`appOpen` (run uid, slug, session id), the window decides, and `appOpenAck` is the
only thing that travels back. The tab it opens is a normal session tab — nothing
about the session, the file, or the model is the plugin's business.

The title bar reads the same snapshot, and it is refreshed from window setup
rather than from the panel's first render: a panel that was never opened used to
leave it on `Perun off` about a healthy daemon.

## Where it shows up

Four surfaces, all reading one snapshot:

- **The panel** (a side tab, also the launcher card in `+`): status, the project
  this folder belongs to and any *other* paused project, counts and 24 h spend,
  the project's declared checks with their last result, the operator inbox
  (three rows, any of which can be picked with a click), the selected ask's body
  and the controls that ask accepts, and the tail of the run this session owns.
- **The title bar**: `Perun`, `Perun · working`, `Perun · waiting`, `Perun · no
  reply`, `Perun off` — kept honest from window setup.
- **The composer pill**: appears only when there is something to say about this
  session (a run of ours, paused work, open asks) and opens the panel.
- **Settings → Plugins → Perun**: the connection, the counts and the two exits
  (the panel, the dashboard). Read-only on purpose: Perun's own configuration is
  not a plugin's to change.

## Answering an ask

The inbox is where the panel does something rather than shows something, so it is
the shape of the card that decides the controls:

| card | what the panel offers |
|---|---|
| a permission request | **Allow once / Always allow / Deny**, plus a text field — Perun reads typed text as a *denial* carrying the reason, which is what the dashboard's own card says too |
| a proposal | **Approve / Reject** only; text cannot land, and the panel says so instead of accepting it |
| an ask with its own buttons | one button per label, plus the text field |
| a plain ask | the text field |

`Always allow` asks a second question first (`Dialog.ConfirmAsync`): Perun refuses
a persistent choice without that confirmation, because a stray tap on "always" is
a standing rule. Every card also offers **Open in dashboard** with the URL the
server half builds — the window never assembles a Perun address itself.

## The run tail

Perun streams a live run on `/api/runs/{uid}/stream`. The tail turns that into
something a panel can draw, with four properties it keeps on purpose:

- **bounded** — 400 lines, `seq` keeps growing past eviction, `dropped` counts what scrolled off;
- **resumable** — every call takes a `cursor` and drains only newer lines, oldest first, so a
  slow reader never loses one and a remount is O(1);
- **redacted** — every line passes `redact()` (URLs, headers, JSON, and a bare `token=…`) and is truncated;
- **finite** — a finished run 404s, so the stream stops instead of reconnecting forever.

Rings are cheap and sockets are not, so up to 8 rings are kept while at most 2 are
live. Opening a third freezes the least recently read one — its lines and cursor
survive, it just stops growing, and `reason: "evicted"` says so. A one-off
`perun_tail` call therefore cannot starve the panel.

```sh
node bin/perun-status.ts --tail
# --- tail 9503f391afc64080 (ctrl-c to stop) ---
#   02:41:07 tool  bash completed · npm test
#   02:41:09 text  all green, updating the changelog
#   02:41:31 end   ended (finished)
```

## Rules this prototype already enforces

- **One capability**: `server-rpc`. No `network`, `terminal`, `process`,
  `workspace-write`, `secrets` (`test/contract.test.ts`).
- **The token never reaches the renderer**: `gui/**` may not contain `fetch(`,
  `X-Perun-Token` or `node:` imports (tested).
- **Three mutations, all the operator's, and all of them Perun's**: `attentionReply`
  posts to Perun's own `/api/attention/{id}/reply`, `attentionChoose` to its
  `/choose` (the card's buttons, with `confirm` for a persistent choice), and both
  carry Perun's token, guard and audit. They change nothing in OpenCode — not a
  file, not a session, not a run — and the agent-facing `perun_*` tools stay
  read-only, because an agent must not answer a question that was asked of the
  operator. The third has the same shape: `appOpenAck` tells Perun a window opened
  a tab (see "Run from the dashboard" above), and it changes only Perun's own
  pending flag.
- **One timer**, in one function, plus one coalescer; push is the primary path (tested).
- **Degrades honestly**: offline / not-Perun-on-this-port / stale heartbeat / frozen
  tail / no API token are five distinct states with five sentences, not a spinner.
- **Type-checked**: both halves compile against the host's shipped declarations, and
  the contract is enforced on every method's real output (`test/validator.ts`).

## Not done yet

- **The panel drawn once.** The host loads it and lists `panel: perun.perun Perun`
  with both commands, so registration is settled; whether `render` — `view.Memo` and the
  `ui.*` builders, which now compile against the host's declarations but have never
  been executed — actually paints is the one thing left. Open it (`+` → Perun, or
  `/perun`). If it opens blank, the fix is in those call signatures; if the launcher
  shows no card at all, pin `launcher` / `pane` explicitly instead of relying on the
  1.22 defaults.
- **The TUI half.** OpenCode's terminal UI is a different runtime from the desktop
  window (its own plugin entry and components), so it is not this package's
  `gui/`. The terminal still gets Perun through the agent-facing `perun_*` tools.
- A per-item dashboard deep link — the dashboard's router has no such route
  (`#/attention` only), so the link opens the inbox rather than one item.
