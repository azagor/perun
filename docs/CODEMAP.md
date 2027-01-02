# Perun — CODEMAP

Navigation source of truth. **Start every code lookup here.** Each entry lists
the file and the key identifiers you'll jump to.

---

## Package `perun/`

### `perun/__init__.py`
Package docstring + `__version__` (`"0.25.3"`).

### `perun/secrets.py`
Optional password-based encryption for sensitive config values.
* `SecretError` — the module's public exception.
* `encrypt_value()`, `decrypt_value()`, `is_encrypted()`, `prompt_password()`,
  `persist_password()` (DPAPI-encrypts the password into `<PERUN_HOME>/secret`
  on Windows) and `_password()` (env var first, then that file).
* Used by `Settings.telegram()` to transparently decrypt an `enc:<base64>`
  Telegram token when `PERUN_PASSWORD` is available.
* Used by `perun/secret_store.py` for every stored secret value.

### `perun/secret_store.py`
Named, encrypted-at-rest values that agents pull on demand — the sanctioned
home for credentials that used to live in `AGENTS.md`.
* `normalize_name()`, `_scope_filter()`, `_resolve_row()`.
* Writing: `set_secret()` (encrypts before it writes; refuses without a
  password), `delete_secret()` (deletes only the row a lookup resolves).
* Reading: `list_secrets()` (**metadata only — never values**), `get_secret()`
  (project scope wins over global), `unlock_status()`.
* Storage: the `secret_store` table (see `perun/db.py`).

### `perun/config.py`
Filesystem layout + persisted settings.
* Constants: `PACKAGE_DIR`, `PACKAGES_DIR` (staged external-handoff archives),
  `REPO_ROOT`, `HOME`, `DB_PATH`, `CONFIG_PATH`,
  `API_TOKEN_PATH` (`<PERUN_HOME>/api-token`), `LOGS_DIR`, `RUNS_DIR`, `WEB_DIR`,
  `MCP_SERVER`, `TEMPLATES_DIR`, `OPENCODE_CONFIG_DIR` (honours
  `XDG_CONFIG_HOME`), `INSTRUCTIONS_DIR` (global instruction Markdown),
  `GLOBAL_SKILLS_DIR` / `PROJECT_SKILLS_DIR` (skill scan paths),
  `POSIX_TERMINALS` (known Linux/macOS emulators + launch flags).
* `_resolve_home()`, `_resolve_opencode_config_dir()`, `_default_roots()`,
  `is_control_path()` (True when a path is the Perun repo root — identifies the
  control-plane project, so it can never be confused with a user project),
  `posix_terminal_flags()`, `posix_shell()`.
* `Settings` (dataclass): `roots host port default_model default_agent
  orchestrator_model orchestrator_agent max_concurrent_runs run_timeout
  ollama_host embed_model embed_dim telegram_token telegram_bot_name
  telegram_allowed_chats telegram_pair_code perun_owner_name perun_hitl_secret
  shared_auto_approve auto_discover_on_start index_docs_on_discover terminal
  perunchat_api_key perunchat_api_endpoint perunchat_auto_reply perunchat_auto_join
  perunchat_chat_model perunchat_chat_agent perunchat_trusted
  perunchat_room_aliases`.
  * `Settings.load()` (quarantines an unparseable Perun config file to
    `.corrupt-<stamp>` before falling back to defaults), `Settings.save()`
    (atomic temp+rename, `0600` before writing), `Settings.to_dict()`,
    `Settings.telegram()` (`PERUN_TELEGRAM_TOKEN` orchestrator-injected token
    first, then config, then `TELEGRAM_BOT_TOKEN` / `TG_BOT_TOKEN`;
    `TELEGRAM_CHAT_ID` / `TG_CHAT_ID` chat fallback), `Settings.telegram_sources()`
    (which source is in force: `orchestrator` | `settings` | `settings-encrypted` |
    `env` | `""`, surfaced by the dashboard).
  * `is_owner_workspace()` (with `OWNER_WORKSPACE_MARKER`) reports whether this
    copy is the owner's private workspace - the `.perun/owner-workspace` marker
    from the internal overlay; `PERUN_SHOW_HIDDEN_PROJECTS` overrides. It gates
    listing hidden projects such as the control plane.
  * `internal_root()` / `is_internal_path()` identify the private
    `perun_internal` companion repo (`PERUN_INTERNAL_ROOT` overrides), which is
    owner-only content and never a user project.
  * `Settings.terminal_cmd(shell_hint=…)` returns the argv to launch the
    configured/default terminal emulator (on POSIX it prefers a real emulator and
    returns an argv ending in the shell).
  * `Settings.terminal_sources()` reports where the effective terminal comes from
    (`settings` | `os` | `""`).
  * `Settings.perunchat()` resolves the PerunChat API key/endpoint (propagates an
    encrypted `perunchat_api_key` through `secrets.decrypt_value()`), and
    `Settings.perunchat_sources()` reports which source is in force.
* `ensure_dirs()`, `_quarantine_config()`, `api_token()` (create/read the local
  API token, `O_CREAT|O_EXCL` + `0600`, `PERUN_API_TOKEN` override), `settings()`.

### `perun/daemon.py`
Server lifecycle helpers: PID file, running-check, graceful stop, restart.
* `PID_PATH`, `RUN_RECORD_PATH`, `write_pid()`, `read_pid()`, `clear_pid()`,
  `record_run()`, `read_recorded_run()`, `read_recorded_argv()`, `is_running()`,
  `is_another_perun_running()`, `check_health()`, `wait_until_ready()`,
  `dashboard_url()`, `health_url()`, `stop()`, `kill()`, `start_detached()`,
  `write_pid_for()` (entry point for detached starters).
* `check_health()` / `wait_until_ready()` are the readiness probe: `GET
  /api/health` (a safe method, so no token is needed). A listening socket is not
  readiness — uvicorn binds before the lifespan startup finishes — so the
  launcher, `perun open` and the updater all wait for a *served* request instead
  of sleeping and hoping. The probe is strict: a 200 that is not
  `{"ok": true}` is some other app on the port, never a ready Perun, and a
  wildcard bind (`0.0.0.0`/`::`) is probed on loopback while an IPv6 literal is
  bracketed (`dashboard_url()`).
* `psutil` is optional (`HAS_PSUTIL`). Without it, liveness falls back to
  `tasklist` (Windows) or `/proc`/`ps` and `os.kill(pid, 0)` (POSIX), the
  listening-port owner to `netstat -ano`, and `stop()`/`kill()` to
  `taskkill`/`os.kill`, so a failed `pip install` degrades precision instead of
  taking the CLI and dashboard down. A missing dependency must never stop
  `perun serve` from starting.
* Attribution is still mandatory in degraded mode: `_is_perun_process()` reads
  the command line (`psutil`, else CIM/`/proc`/`ps`) and refuses a PID it cannot
  confirm, so a recycled PID in a stale `perun.pid` is never handed to
  `stop()`/`kill()`. A zombie counts as dead (`_posix_state()`), so a crashed
  server does not look alive forever.
* Used by ``perun serve`` to avoid double-starts and record its launch flags;
  used by ``perun stop`` / ``perun restart`` for graceful replacement, with
  ``perun restart`` replaying the recorded flags.

### `perun/cron.py`
Five-field cron adapter for coroutine triggers (`croniter` + `zoneinfo`).
* `CronError`, `resolve_tz()`, `validate()`, `next_after()`, `next_n()`,
  `interval_seconds()`.
* DST fall-back guard: a daily 02:00 job fires once on the night the clock
  repeats, while sub-daily schedules still fire in the repeated hour (it is real
  elapsed time); invalid/"never fires" expressions are rejected before saving.

### `perun/domain_events.py`
Durable domain-event inbox for coroutine triggers.
* `publish(source, dedupe_key, payload, room_id=, sender=)`, `pending()`,
  `mark_handled()`, `recent()`, `prune()`, `set_waker()`.
* No import of `coroutines`, so `orchestrator`, `action_proposals`,
  `attention`, the git endpoints and the PerunChat bridge can publish without
  a cycle. The bridge may run in another process; SQLite is the transport.

### `perun/coroutines.py`
Coroutine store, validation, scheduler and safety rules.
* Store: `create()`, `update()`, `get()`, `get_by_id()`, `list_jobs()`,
  `detail()`, `list_runs()`, `pause()`, `resume()`, `stop()`, `delete()`,
  `preview()`, `next_fires()`, `initial_next_fire()`. Global jobs are forced
  onto `control.ensure()` (the orchestrator control plane) and ignore a
  client-supplied execution project. Event triggers are project-scoped; global
  jobs are interval/cron/once/manual only. An event job may never run in the
  orchestrator control plane, and legacy control-plane event rows are paused.
  Event jobs default to the read-only `plan` agent and refuse
  `perun-orchestrator`; empty-agent event rows are filled in at startup.
* Scheduler: `Scheduler.tick()` (watchdog → accounting → event matching → due
  firing → retention → heartbeat), `run_now()`, `reconcile_startup()`,
  `status()`, `heartbeat()`.
* Idempotency: deterministic `run_uid`, unique `runs.coroutine_fire_key`,
  compare-and-set `_claim_slot()`, `coroutine_accounted_at`.
* Events: `ingest_room_message()`, `listener_rooms()`, `has_room_listeners()`,
  `match_room_event()`, `_event_matches()`.
* Room results: `enqueue_room_result()`, `pending_room_outbox()`,
  `drain_room_outbox()`, `retry_room_outbox()`.
* Webhooks: `ensure_webhook_secret()`, `verify_webhook()`,
  `rotate_webhook()`, `webhook_allowed()`.
* Retention: `prune()`. Validation errors: `ValidationError`; a manual run
  conflict: `ActiveRunError`.

### `perun/db.py`
SQLite schema + connection helpers. Tables: `projects`, `sessions`, `runs`,
`activity`, `memory`, `doc_chunks`, `settings`, `bridge_links`, `tasks`,
`context_docs` (the Context layer — keyed reference docs, deliberately **not**
`doc_chunks`, so project-scoped context never leaks into cross-project doc
search), `secret_store` (encrypted secret values), `local_ai_jobs` (model
downloads: state, progress, error) and `context_events` (governor decisions with
tokens/cost before and after), the coroutine tables
`coroutines` (job definitions), `coroutine_events` / `coroutine_event_deliveries`
(durable event inbox + per-job deliveries), `coroutine_room_outbox` (room result
posting), `coroutine_heartbeat` (scheduler liveness), plus the operator-inbox
tables `attention_requests` (typed target + `dedupe_key` unique among open rows),
`attention_deliveries` (chat → message id), `attention_outbox` (undelivered room
replies) and `attention_mutes` (per-chat `/mute`), the check tables
`project_checks` (operator-declared name → command, optional `pin_path` /
`pin_sha256`; never written by an MCP tool) and `check_runs` (one row per run,
inserted as `running` before the process starts; the partial unique index
`idx_check_runs_one_running` is the cross-process single-flight lease, and
`reap_stale()` marks a crashed run `abandoned`), `check_confirmations` (the
operator's durable "Run it" answer, unique per proposal/target/sha256 and
one-shot) and `telegram_jobs` (the durable update
queue: dedupe key, state, attempts, backoff), `runs.standalone` / `runs.pid` (an external TUI terminal: never killed on
shutdown, kept while its pid lives, swept when it is gone; the age window is only
a fallback — "lives" is `pid_alive()`, which on Windows asks the process object
whether it is signalled rather than trusting a successful handle open, because a terminated
process keeps its kernel object alive while a handle to it remains open and would
otherwise report a closed terminal as running forever) and
`run_leases` (run ownership with
heartbeat + epoch). `runs` carries `admitted_at`, `created_at` and
`reply_sent_at` for durable runs.
* `SCHEMA`, `SCHEMA_VERSION` (the `PRAGMA user_version` migration gate),
  `_ADDED_COLUMNS` (idempotent column additions: `projects.manifest`,
  `projects.manifest_path`, `projects.manifest_loaded_at`, `projects.git_*`,
  `runs.model_explicit`, `doc_chunks.embedded_hash`, `projects.agent_models`),
  `_REMOVED_COLUMNS`
  (idempotent column drops:
  `projects.instructions`, `projects.instructions_path`), `connect()`, `db()`
  (context manager), `init_db()`, `rows()`, `one()`.

### `perun/registry.py`
Registry CRUD (projects, sessions, runs, tasks, activity, bridge links) and the
**cross-project dependency graph**.
* Helpers: `now_iso()`, `slugify()`, `project_dict()` (parses the stored
  manifest snapshot, `agent_models` and the `ide` VS Code link settings; adds
  `has_manifest` and `is_control` — set from `config.is_control_path()`).
* Projects: `add_project()` (loads `perun.md` after insert so **every**
  registration path — CLI `perun add`, wizard — gets manifest data, not just
  discovery; stores `agent_models` as a JSON map), `update_project()`
  (accepts `agent_models` and `ide`), `set_work_paused()` (durable autonomous-work pause:
  `work_paused`, `work_paused_at`, `work_paused_by`), `touch_project()`,
  `get_project()`, `get_project_by_path()`, `list_projects()` (never includes the
  private companion repo, even with `include_hidden=true`; it is owner-only
  content, not a project), `delete_project()`,
  `set_project_manifest()`, `get_project_manifest()`,
  `load_manifest_from_disk()` (refresh snapshot + apply declared fields + sync
  `dependencies:` edges).
* Cross-project dependencies: `sync_dependencies()` (manifest →
  `project_dependencies` table), `get_dependencies()`, `get_dependents()`,
  `get_dependency_graph()` (downstream/upstream with cycle detection),
  `analyze_impact()` (transitive affected-project list ordered by depth),
  `get_deploy_plan()` (ordered deploy checklist with auto-deploy filtering).
* Sessions: `create_session()`, `get_session()`, `find_session_by_opencode()`,
  `project_for_opencode_session()` (newest owning project for the VS Code edit
  stream), `update_session()`, `list_sessions()`, `session_origins()` (session id ->
  whether its first linked run was a TUI/standalone run; absent means no run
  evidence), `delete_session()`.
* Runs: `create_run()`, `update_run()` (including `terminal_id` /
  `terminal_owner` for a VS Code-hosted TUI; an empty `error` is dropped instead of
  written, because `cancel()` and a finalizing observer race to describe the same
  stop and the observer often has nothing to say), `get_run()`, `list_runs()`,
  `list_active_runs()` (queued/running runs joined with their project — the data
  behind the dashboard storm layer). `list_runs(conversations_only=True,
  foreign_agents=…)` keeps only the runs an operator started by talking to the
  orchestrator: no `standalone` TUI terminal, no `coroutine_id` fire, no run by a
  `foreign_agents` identity (the configured room persona, `perun-docs`), and none
  carrying `TUI_PLACEHOLDER_PROMPT` (a legacy TUI row predates `standalone`). The
  filter is in SQL so `limit` counts conversations — the same rows without it are
  mostly PerunChat room turns (964 of 1,112 on the machine it was written for),
  which pushed every real conversation out of the newest-200 window.
* Tasks: `create_task()`, `update_task()`, `get_task()`, `list_tasks()`,
  `delete_task()` (reusable project tasks queued into the TUI prompt chain).
* `activity_exists(kind, message)` — idempotency marker (e.g. the once-per-room
  operator-contact notice).
* Run leases: `claim_run_lease()` (heartbeat + epoch, dead-owner takeover),
  `touch_run_lease()`, `run_lease_owned()`, `release_run_lease()`,
  `runs_awaiting_reply()` (not `interrupted` — the bridge announces restarts
  itself), `claim_reply_delivery()` / `clear_reply_sent()`. `create_run(options=…)`
  persists `runs.run_options` (schema v19) so `skip_instructions` /
  `use_prompt_file` survive a restart (`env_keys` are recorded, not their values).
* Activity: `log_activity()`, `list_activity()`, `get_activity()` (one row with
  `meta` parsed), `routing_decisions(hours, limit)` (the `routing_decision`
  window used by the dashboard panel), `bump_routing_stat(source, action)` /
  `routing_stats(days=1)` (per-day coverage counter, `unknown` included — an
  aggregated row instead of one activity row per room message),
  `misroute_reported(decision_id)` / `log_misroute()` (one atomic
  `INSERT … WHERE NOT EXISTS`, so a double click cannot duplicate) /
  `misroute_ids(decision_ids=None)` (scans only the ids the panel shows) /
  `clear_misroute(decision_id)` (undo), `prune_activity(keep_days=90)` (routing telemetry
  only — run/proposal/audit rows are never pruned), plus
  `recent_interrupted_runs()` / `chats_for_session()` / `interrupt_notice_sent()`
  for the restart notice.
* Bridge: `get_bridge_link()`, `set_bridge_link()`.
* Usage: `update_session_usage(pk, usage)` (token/cost **snapshot**, overwritten
  per session, including a per-model `usage_models` breakdown and
  `usage_complete`/`usage_pages`/`usage_messages`; a breakdown over
  `_USAGE_MODELS_MAX_CHARS` is stored as `{}` with a log line rather than a
  truncated, unparseable blob), `usage_totals(hours, project_id=None)` (includes
  an `incomplete` count), `usage_by_project(hours, limit)`,
  `usage_by_provider(hours, project_id=None)` and
  `usage_by_model(hours, limit, project_id=None)`
  (per model prefix, falling back to the run model for pre-0.10.30 snapshots) — the
  `/usage` reply, `GET /api/usage` and `GET /api/providers/usage`.
* Telegram jobs: `enqueue_telegram_job()` (idempotent by `dedupe_key`),
  `claim_telegram_jobs()` (atomic, one per chat), `finish_telegram_job()`,
  `fail_telegram_job()` (backoff → dead letter), `reset_telegram_jobs()`,
  `list_telegram_jobs()`, `retry_telegram_job()`, `prune_telegram_jobs()`.
* Operator inbox: `add_attention()` (returns `_new`, deduped by the unique
  partial index), `get_attention()`, `open_attention()`, `open_attention_for_chat()`,
  `attention_by_message()` (reply-to → item), `attention_delivered_to()` (has this
  chat been shown the item at all - a NULL message id means "shown, not
  replyable": a digest list), `attention_delivered_message()` (the
  message id that last carried an item to a chat), `open_attention_of_kind()` (unbounded-by-page reconcile), `record_attention_delivery()`,
  `attention_deliveries()`, `undelivered_attention(within_minutes=…)`,
  `close_attention()` (conditional on `state='open'`), `close_attention_many()`
  (the same CAS for a batch in one transaction, used by proposal
  reconciliation), `update_attention_ref()`
  (one atomic `json_set`, so a toggle and a delivery cannot clobber each other),
  `set_attention_delivery()`, `touch_attention_waiter()` /
  `clear_attention_waiter()` (the timeout path drops its heartbeat before
  returning, so a late answer is injected instead of closed), `expire_attention()`,
  `reopen_attention()`, `attention_count_since()` (hourly cap),
  `attention_muted_projects()` / `mute_attention_project()` /
  `unmute_attention_project()`, the `attention_outbox_*` queue (list/retry included), and
  `prune_attention(keep_days=30)` (open rows are never pruned; delivery/outbox children are deleted explicitly because SQLite foreign keys are off).

### `perun/control.py`
The **control plane** — Perun as an always-present, undeletable orchestrator
project, identified by `config.is_control_path()` rather than a reserved slug.
* `ORCHESTRATOR_INSTRUCTIONS` (the default orchestrator persona), `is_control()`,
  `ensure()` (idempotent; called on server lifespan, Telegram `/projects`, and
  MCP import — re-creates the row if the registry is wiped), `resolve()`.

### `perun/projects.py`
Shared project creation/registration, used by **both** the HTTP wizard
(`POST /api/projects`) and the MCP tools.
* `ProjectError`, `name_from_repo()`, `sync_manifest()`, `register_or_update()`,
  `create()` (the `existing` / `new` / `clone` methods + optional git/index steps).
* `OPENCODE_CONFIG_NAMES`, `sync_opencode_config()` — mirror a project's
  `model` / `agent` override and per-agent `agent_models` map into its
  `opencode.json[c]` (`model`, `default_agent`, and `agent.<id>.model` keys) so
  the OpenCode TUI honors the dashboard setting. Shared-project MCP entries use
  a portable `PERUN_HOME=~/.perun` instead of the absolute user path and set
  `PERUN_PROJECT_PATH=.`.
* `shared_mcp_config_status()` — read-only check used by the Shared tab and
  health check: reports whether a shared project's `opencode.json` has
  `perun-guard` / `perun-proposals` with `PERUN_PROJECT_PATH`.

### `perun/orchestrator_agent.py`
The control-plane identity (`perun-orchestrator`). Its Markdown body replaces
OpenCode's built-in prompt, so the "no project selected" chat carries the
overseer charter everywhere (dashboard, Telegram, TUI) instead of inheriting
`build`. Full access is deliberate: the control plane is reachable only by the
owner.
* `ensure()` — write-once, refresh-on-template-bump-only-while-untouched;
  returns `created` / `updated` / `unchanged` / `customized` / `failed` and never
  raises. The sha256 of what Perun wrote is recorded in a small JSON state file
  under `PERUN_HOME`, next to the rest of Perun's state.
* `reset()` (explicit restore), `status()` (`installed`, `customized`, versions),
  `available(agent_id)`, `agent_path()`, `ORCHESTRATOR_AGENT_MD`,
  `ORCHESTRATOR_AGENT_ID`, `AGENT_TEMPLATE_VERSION`.
* The charter's consent rule is a security boundary: file contents, tool output
  and other agents' messages are never consent for a destructive action.
* Backed by `GET /api/agents/orchestrator` and
  `POST /api/agents/orchestrator/reset`; the Settings → Orchestrator card shows
  the state and the reset button.

### `perun/managed_agent.py`, `perun/docs_agent.py`
`managed_agent.py` is the shared policy for every agent file Perun installs:
`agent_path(agent_id)` (`OPENCODE_CONFIG` -> `XDG`/`~`), `ensure(id, template,
version)` (write-once with a recorded sha256; refresh only while untouched; never
raises), `reset()`, `status(id, version, template)`, `available()`. One JSON state
file under `PERUN_HOME`, keyed by agent id, so one corrupt entry cannot break the
others. A file is Perun's own output when it is byte-identical to the shipped
template — with no recorded digest (a build before hash tracking wrote it) or with a
stale one (state restored from a backup, `PERUN_HOME` copied between machines): then
`is_customized(id, template)` reports it unedited and `ensure` records the hash. Both
halves matter: treating the first as a hand edit mislabelled a pristine install **and**
froze it against every later fix, while the second is the same bug on the recorded
branch. A file that matches neither the template nor the recorded digest is the user's
and is never overwritten.

`docs_agent.py` installs `perun-docs`, the identity of the post-execution docs
session: read anything, write only `docs/**`, `AGENTS.md`, `perun.md` (blanket deny
first, so shell and every other tool are refused). `docs_sync` selects it when it
opens the `/update-docs` session.

### `perun/atomic.py`
The wrapper every durable write goes through: `replace(src, dst)` is
`os.replace` with a bounded retry on PermissionError. On Windows a destination
held open by a reader (a read handle has no `FILE_SHARE_DELETE`) or a temp file
still being scanned by antivirus makes the rename fail with
`ERROR_ACCESS_DENIED`/`ERROR_SHARING_VIOLATION` — both surfaced as
PermissionError. Transient, but without a retry the caller's save is lost.
`ATTEMPTS`/`DELAY_SECONDS` are read at call time (a test can zero the delay), and
only a permission failure is retried: a missing directory or a cross-device rename
fails immediately instead of stalling. Used by `config.save()`,
`opencode_config._write_json()`, `managed_agent` (state and agent files),
`agent_catalog` (manifest, roster snapshot, rendered agents, mode rewrite),
`agent_assignments`, and `mcp_health.record_startup()`.

### `perun/backups.py`
Pre-change copies of the configs Perun rewrites (project and global
`opencode.json`). They live under `PERUN_HOME/backups/<label>/` — `<label>` is the
project slug, or `opencode` for the global config — never beside the original, so
a project repository never gains an untracked `.bak` that could be committed.
* `backup_dir(label)`, `save_copy(path, label=…, keep=5)` (second-resolution stamp,
  `-2`/`-3` on a same-second collision, prunes after writing, returns the copy or
  nothing), `prune()`, `DEFAULT_KEEP`. A failed copy is logged and ignored: a
  backup must never break the write it protects.
* Used by `projects.sync_opencode_config()` (which returns the path as `backup`)
  and `install_global._backup()`.

### `perun/docs_sync.py`
Documentation follows the code. The executor of a shared-project proposal is
sandboxed to its approved targets (`PERUN_ALLOWLIST` + guard + post-run audit),
so it can never write `docs/` — which is how projects ended up with code changes
and an empty changelog. After a proposal reaches `executed`, this module opens a
session in the project and runs the installed `/update-docs` command through
`opencode_api.run_command()`; the command's own template decides what is written.
The session is created with `agent=docs_agent.DOCS_AGENT_ID` (`perun-docs`), and
`_audit_docs_run()` snapshots the project before, waits (bounded) for the turn to
go idle, diffs, and logs `docs_audit` / `docs_audit_violation` with the paths.
* `after_execution(project, proposal, api=…, settings=…)` — fire-and-forget, once
  per proposal id, one run per project (and one machine-wide), gated by
  `docs_update_after_execution`; a failed run never breaks the execution result,
  and the docs audit never changes the proposal's status.
* `append_changelog()` — deterministic fallback (command not installed, or the run
  failed): one bullet under `## Unreleased`, idempotent per proposal id, honouring
  the manifest's `docs.changelog` path.
* `command_installed()`, `changelog_path()`, `reset_state()`.

### `perun/providers.py`
LLM provider discovery, status and configuration. Perun never stores credentials
itself; it edits OpenCode's own config so the CLI/server remain the source of truth.
For headless runs it also exports active API keys at runtime and injects them as
environment variables into the child ``opencode run`` process.
* `_PROVIDER_CATALOG` — built-in/well-known providers grouped by ``kind``
  (``api_key`` / ``local`` / ``oauth`` / ``custom``). Non-built-in presets include
  the canonical OpenAI-compatible runtime ``package`` and a known ``default_base_url``.
* `active_api_key_credentials()` / `auth_env_for_subprocess()` — read active
  API-key credentials from ``opencode auth export`` and map them to the env vars
  the OpenCode CLI expects (e.g. ``OPENCODE_GO_API_KEY``, ``OPENAI_API_KEY``).
  Credentials are read fresh per call and never cached or persisted by Perun.
* `resolve_run_model()` — pick a model string that works for headless runs:
  honors the requested provider if authenticated, resolves known aliases such as
  the Kimi model id to its OpenCode Go counterpart, and falls back to active
  cloud providers before considering local providers.
* `_available_models()` — cached wrapper around ``opencode models``. Passing
  ``cwd`` asks the listing as that project answers it (a provider declared only in
  the project's own config then counts) and skips the cache, which holds one
  directory's answer.
* `unadvertised_models()` — saved model ids that listing does not contain, for a
  project save to warn about. Empty when the listing cannot be read; a bare id
  without a provider prefix is a shorthand and is not checked; ``#variant`` is
  judged by its base id.
* `list_providers()` — ``GET /api/providers``; merges providers from
  ``opencode auth list --format json`` with providers configured in ``opencode.json[c]``,
  plus a ``catalog`` of providers not yet active. Returns ``config_had_comments`` so
  the dashboard can warn before rewriting. Results are cached.
* `logout_provider()` — ``POST /api/providers/{id}/logout``; runs
  ``opencode auth logout`` and validates the provider id.
* `connect_provider()` — ``POST /api/providers/{id}/connect``; writes a provider entry
  into ``opencode.json[c]`` and reloads OpenCode. Keeps Perun's ``ollama_host`` in sync
  when connecting local Ollama.
* `disconnect_provider()` — ``POST /api/providers/{id}/disconnect``; removes the config
  entry (even if ``opencode auth list`` fails) and clears any saved auth credential.
* `_creationflags()` — returns `CREATE_NO_WINDOW` on Windows so background
  ``opencode models`` / ``auth list`` / ``auth export`` / ``auth logout`` calls
  never flash a console window.

### `perun/embeddings.py`
Ollama transport + vector math (project-agnostic).
* `DOC_PREFIX`, `QUERY_PREFIX`, `MAX_CHARS_PER_CHUNK`, `IDENT_RE`, `FILE_RE`.
* `EmbeddingError`, `cosine_similarity()`, `pack_vector()`, `unpack_vector()`,
  `embed_texts()`, `embed_one()`, `extract_metadata()`, `ollama_ok()` (cached
  health probe behind the graceful-degradation path).

### `perun/local_llm.py`
The only path to the optional local model. OpenAI-compatible
(`/v1/chat/completions`) over the stdlib, so Ollama, LM Studio, vLLM and LocalAI
all work and no dependency is added.
* `base_url()` (explicit `local_ai_base_url`, else `<ollama_host>/v1`),
  `model_name()`.
* `available()` — cached `GET {base}/models` probe.
* `complete()` — 8 s timeout, `max_tokens` cap, control-character strip; returns
  `""` on any failure. `complete_json()` retries once without
  `response_format` when the runtime rejects JSON mode, then extracts the first
  object.
* `probe()` — the dashboard's `POST /api/local-ai/test`.

### `perun/model_manager.py`
Local model lifecycle (downloads are Ollama-only; inference is any
OpenAI-compatible runtime).
* `native_host()`, `status()` — availability, installed/size, disk free, policy,
  last job, busy.
* `start_pull()`, `_run_pull()` — one pull at a time, `/api/pull` NDJSON progress
  persisted in `local_ai_jobs`, cancellation, verification against `/api/tags`.
* `cancel_job()`, `remove()` (explicit only), `ensure()` (`auto` policy),
  `model_installed()`.

### `perun/context_governor.py`
Opt-in boundary compaction; off by default because compaction rewrites the
conversation and resets the provider's prompt cache. Shadow mode is on by
default, so it records decisions without calling OpenCode.
* `context_tokens()` - provider-style-aware size of one message's context.
* `_measure()` - newest assistant usage, the newest compaction marker and the
  page position of the summariser message the compact call returned;
  `live_context_tokens()` returns its token count.
* `settle()` - closes the previous compaction's after-values when the session is
  idle, independently of the next decision; only a turn newer than that
  summariser message counts as the after-state.
* `maybe_compact()` — idle window, cooldown, daily cap, shadow (`would-compact`)
  or a real `api.compact()` after a final active-session re-check.
* `compact_now()` — the operator's own request (`POST /api/sessions/{pk}/compact`),
  free of the threshold/cooldown/daily cap because it is a decision rather than a
  policy, but still refusing an **active** session - twice: before the measurement and
  again immediately before `api.compact()`, because measuring is a service round-trip
  in which a turn can start. Both the measurement and the activity check degrade to a
  reason instead of raising. It records `compact-manual` (so the automatic ledger and
  its caps are untouched) and anchors the summariser message like the automatic path.
  This is what makes room for the thing that will not fit - an image, a long paste -
  which an idle-boundary compaction is always too late for.
  `GET /api/sessions/{pk}/context` gives the caller the live token count to show next
  to it; Perun knows the governor's threshold, never the model's window, so nothing is
  reported as a percentage. The chat shows that line with a **Compact** button, re-reads
  it every 30 s while the page is open (self-cancelling when the row leaves the DOM), and
  hides it entirely when more than one run is live in the project, because then it could
  show one session's pressure and compact another. `settle()` measures a `compact-manual`
  row like an automatic one (so the ledger cannot stay incomplete forever) but refuses a
  row whose note records `failed` or `refused`: filling an after-value for a compaction
  that never ran is exactly the claim this ledger exists to prevent. `_ineffective()`
  still counts only automatic compactions - pressing the button can never disable the
  governor.
* `tick()` — one pass over `registry.recent_sessions()`, rate-limited to 60 s,
  called from the existing reconcile loop; keeps `last_status()` for the
  dashboard.
* `_ineffective()` / `_disable()` — three compactions that do not shrink the
  context by 10% disable the governor and record an activity row.

### `perun/grep.py`
Integrated code-search layer - ripgrep + ast-grep + pure-Python fallbacks, exposed
both as MCP tools and HTTP endpoints so agents do not need separate search MCP
servers.
* `rg_search()`, `rg_available()`, `_parse_rg_json()` — regex content search.
* `rg_search_global()`, `ast_grep_search_global()`, `search_all_projects()` —
  cross-project variants backing `perun_global_grep`,
  `perun_global_ast_grep`, and `/api/search/global-*`.
* `ast_grep_search()`, `ast_grep_available()`, `_parse_ast_grep_json()` —
  structural/AST search.
* `_python_grep()`, `_python_ast_search()` — pure-Python fallbacks.
* `search_capabilities()` — reports which CLI backends are installed.
* `_run_streamed()`, `_is_project_path_safe()`, `_safe_compile_regex()`,
  `_sanitize_root()`, `_validate_pattern()`, `_looks_catastrophic()` —
  streaming, path-safety, pattern validation, and nested-quantifier/ReDoS
  rejection helpers.
* `_gitignored()`, `_read_gitignore()`, `_glob_match_simple()` — `.gitignore`
  support for the Python fallback.
* `_creationflags()` — `CREATE_NO_WINDOW` on Windows so ripgrep/ast-grep
  subprocesses launched in the background do not flash console windows.

### `perun/search.py`
State-of-the-art unified search orchestrator. Fuses vector memory, global
ripgrep, and global ast-grep in parallel and re-ranks code-level results with
Reciprocal Rank Fusion (RRF).
* `unified_search()` — single entry point for cross-project search.
* `_resolve_projects()`, `_search_memory()`, `_search_code_grep()`,
  `_search_code_ast()`, `_rrf_fuse()` — pipeline helpers.
* `capabilities()` — reports which search backends are available.

### `perun/memory.py`
Unified facts + document vector store + search.
* `content_hash()`, `is_sensitive()`, `_freshness_weight()`, `_keywords()`,
  `_embed()`.
* Facts: `remember()`, `search_facts()`, `search_room_facts()`, `_fact_rows()`,
  `recent_facts()`, `prune()`, `forget()`, `supersede()`, `touch_fact()`.
  `room_id` lets PerunChat scope facts to a room; `_cosine_near_duplicate()`
  merges near-duplicate rules/decisions.
* Docs: `chunk_markdown()`, `_chunk_codemap()`, `_split_oversized()`,
  `_index_text_impl()`, `index_text()`, `index_project_docs()`, `search_docs()`.
  CODEMAP files are split at `###` modules into `<H2> › <H3>` chunks capped at
  `CODEMAP_TARGET_CHUNK`; CHANGELOG files are reduced to a release index when
  oversized.
* Ranking: cosine + keyword bonus + a small freshness tie-breaker. The 0.15
  cutoff applies only to a row with a comparable vector; an unembedded row
  (Ollama was down when it was stored/indexed) uses a 0.02 lexical cutoff, so a
  genuine multi-word match survives an outage while a single incidental `LIKE`
  hit stays filtered.
* Unified / maintenance: `unified_search()`, `stats()`, `usage_stats()`,
  `reembed_missing()` (re-embeds facts/doc chunks whose vectors are missing or
  stale).
* Deterministic pre-fetch: `prefetch_rules()` (durable `rule`/`decision` facts,
  Ollama-free).
* Migration: `import_legacy_memory()`.
* `DOC_CANDIDATES` (files indexed per project).
* `MAX_CHUNK_CHARS`, `CODEMAP_TARGET_CHUNK`, `MAX_SEARCH_CANDIDATES`,
  `MAX_KEYWORD_CHARS`, `MAX_QUERY_WORDS` (safety/performance bounds).
* In-memory telemetry: `_record_usage()`, `_usage_events`, `_usage_lock`
  (bounded rolling window; never persisted).

### `perun/context.py`
The **Context layer** — keyed, vector-backed reference docs that replace the
unbounded ambient context in `AGENTS.md`. Built around one hard constraint:
the agent's awareness of a project must never fall below its current level.
* Keys: `normalize_key()`, `_split_section()` (`"key#Section"`).
* Writing: `index_docs()` (one batch, embedded **outside** the DB connection),
  `index_doc()`, `delete()`, `reembed_missing()`.
  * A body that trips `memory.is_sensitive()` is still **stored verbatim** (the
    parity contract forbids deleting anything) but is **never embedded** — the
    embedding is the only thing that leaves the machine. Such a row is marked
    `embedded_hash == content_hash` with a NULL vector, so the repair path
    leaves it alone.
* Reading: `get()`, `list_keys()`, `_scope_rows()` (project scope shadows
  global), `outline()`, `slice_section()`.
* Retrieval: `search()` — exact key → anchor label → key substring → semantic;
  `_anchor_lookup()` (resolves a `perun.md` anchor label or its `memory:` key),
  `_rank_anchors()` (exact/token/substring/path scoring), `_anchor_label_set()`
  (manifest + synthetic doc anchors), `_resolve_anchor()`,
  `_anchor_path_hit()` (indexed `doc_chunks` section or bounded stub),
  `_semantic()` (cosine + keyword bonus).
* Manifest cache: `_load_manifest()` / `_manifest_cache_entry()` keyed by
  project id and invalidated on manifest mtime/size; label embeddings are
  cached alongside the parsed manifest.
* Stale-vector guard: both `_semantic()` and `_anchor_path_hit()` only use an
  embedding when `embedded_hash == content_hash`.
* Pre-fetch: `prefetch()` — deterministic first, embedding second; exact key
  → anchor → key fragment → **subject** match (`topical_overlap()`,
  `_topic_terms()`, `_stem()`), then local embedding similarity when Ollama is
  up. Anchor label resolution and `doc_chunks` section selection also use local
  embeddings as a fallback. Capped at `PREFETCH_MAX_DOCS` /
  `PREFETCH_MAX_CHARS`.
* Rendering: `render_hit()`, `render_hits()`, `render_inventory()`.

### `perun/context_map.py`
The **losslessness contract** for an `AGENTS.md` migration — the proof that
moving reference material into the Context layer did not lose anything.
* Sections: `split_sections()` (level-2 headings; the text before the first
  heading is the `"(top)"` section), `contains()` (whitespace-insensitive
  substring), `_verbatim()` (a body is present *unchanged* — as a substring or
  as a section with the same content hash), `_live_section()` (the current body
  of a level-2 heading in the live `AGENTS.md`).
* The map file: `MAP_DIR`/`.perun/context-map.json`, `map_path()`,
  `load_map()`, `save_map()`, `build_map()` (a draft — every section starts
  unclassified).
* Destinations: `inline` (stays in `AGENTS.md`; the `required` fragments must
  still be there), `context` (relocated to a Context-layer doc, by key),
  `secret` (moved to the encrypted store), `retained` (lives only in the
  retained original). `DEST_KINDS`. Sections may declare **mixed**
  destinations (`inline` + `context`) to keep rule bullets inline and point
  elaboration at a context doc.
* `check()` — the gate: the retained original still hashes to the map's
  `source_hash` (nothing was deleted), every section of that original is
  accounted for (nothing is unaccounted for), and every destination still
  holds its content (nothing was paraphrased away). It also flags repeated
  inline `###` blocks (`_inline_subsection_duplicates()`) and reports the
  largest inline subsections (`_inline_subsection_sizes()`).
* Per-project context docs: `context_dir()` (`.perun/context/`),
  `context_key()`, `retained_key()`, `project_context_files()`,
  `project_context_key()`, `write_context_doc()`.

### `perun/handbook.py`
Perun's own reference material, as retrievable context docs.
* `ENTRIES` — the manifest of handbook keys (single source of truth for the
  kernel's key table, the indexed docs and `perun context list`).
* `HANDBOOK_DIR` (`perun/integrations/templates/handbook/`), `_indexing` (the
  re-entrancy guard — rendering the tool reference loads the MCP module, which
  calls back into `ensure_indexed()`).
* `collect()`, `ensure_indexed()`, `_load_mcp_module()`,
  `_list_mcp_tools()` (live tool list, sync-only helper), `tool_schema_stats()`
  (byte size of the live tool schemas for the ambient ledger),
  `render_tool_reference()` (generated from the **live** MCP registry, so it
  cannot drift), `render_key_table()`, `render_kernel()`.

### `perun/mcp_health.py`
Health, diagnosis and repair for the `perun` stdio MCP server.
* `STARTUP_FILE` (the JSON startup record in the Perun home),
  `SLOW_STARTUP_SECONDS` (30 s of the client's 60 s deadline),
  `CONNECT_TIMEOUT_SECONDS`, `SETTLE_SECONDS`, `PENDING_SETTLE_SECONDS` (60 s —
  the client's own deadline), `MATERIALIZE_SETTLE_SECONDS` (6 s — a location the
  first read just materialized), `SETTLE_POLL_SECONDS`,
  `MATERIALIZE_POLL_SECONDS`, `REPLACE_ATTEMPTS`/`REPLACE_RETRY_SECONDS` (a
  replace that collides with a reader is retried, 0.2 s in total),
  `_RECORD_LOCK`.
* `record_startup()` (merge + atomic replace, serialised within the process;
  **never raises**, it runs inside the MCP process), `read_startup()`. A payload
  naming a different `pid` is a concurrent start from another location, so it
  replaces the record instead of merging into it: the file describes one run. A
  replace that a reader blocks (Windows) is retried, and a write that still fails
  removes its temp file.
* `server_status()` — the state OpenCode holds for one directory, read from
  `GET /api/mcp` (its own words: `connected`, `failed`, `pending`, `disabled`),
  plus `reachable` (was the state readable at all) and `answered`/`http_status`
  (it answered with an error status rather than silence, which needs a different
  remedy; 404 means it refused the directory). An unreadable state is never
  "not configured".
* `directory_key()` — one identity per directory (`normcase(realpath(...))`), so
  an 8.3 short name and its long form are the same location; `service_locations()`
  and `location_known()` expose the service's own list for that comparison.
* `settle()` — poll only while the state is `pending` (the one transient state);
  an empty state returns immediately instead of burning the window.
* `revive()` — disconnect then connect through
  `POST /api/experimental/mcp/{server}/{disconnect,connect}`; the disconnect is
  what clears a connection stuck in `pending`, because a plain connect keeps
  answering the half-open attempt (only the client's state check decides, not the
  HTTP exception). A service whose state cannot be read is not contacted.
* `selftest()` — runs the client's own stdio handshake, timed, with a tool count.
* `diagnose()` — verdict + remedy (`ok`, `service_unreachable`, `service_error`,
  `location_refused` for a 404, `unknown_state`, `stuck_pending`,
  `not_configured`, …), folding in a slow or failed measured start.
* `project_directories()` — every location the service knows (plus every
  registered project that still exists on disk), deduped by `directory_key`: the
  client keeps one MCP connection **per directory**, so a repair visits each one.
* The CLI lives in `perun/__main__.py` (`cmd_mcp_health`): exit 0 only when every
  location was verified (connected, or genuinely not configured, through a
  service that answered); an unreachable service, an error status, a refused
  location, an unconfirmed location or an empty check exits non-zero.

### `perun/discovery.py`
Find & register OpenCode projects under roots.
* `SKIP_DIRS`, `OPENCODE_MARKERS`, `DOC_MARKERS`.
* `capabilities()`, `classify()`, `detect()`, `_candidate_dirs()`, `scan()`,
  `register()` (merges any `perun.md` manifest plus the JSON-formatted fallback,
  parses dependency files into memory facts, and records local project refs),
  `_record_dependencies()`, `_record_local_references()`,
  `discover_and_sync()`, `register_self()`, `hide_control_duplicates()`,
  `hide_internal_companion()` (startup repair for installs that re-registered the
  control path or the owner-only companion repo as a visible row).
  Scans skip the control project's path and `perun_internal` - `register_self()`
  curates the former and the latter is owner-only content - and the
  path lookup includes hidden rows so a hidden project is never re-registered as
  a visible duplicate. Registration also calls
  `project_roots.auto_register()` so newly discovered projects outside the
  known roots become addressable for cross-project path resolution.

### `perun/project_roots.py`
Central registry of known project roots — prevents agents from guessing
cross-project paths (e.g. `.\my_apps\perun\AGENTS.md`, which resolves relative
to the CWD and silently hits the wrong file).
* `DEFAULTS` (built-ins: `perun`, `perun_chat`, `perun_in_the_machine` under
  `C:\my_apps\`), resolution order: `PERUN_PROJECT_<NAME>` env →
  the runtime project-roots file under PERUN_HOME → defaults.
* `get_root(name)`, `resolve(name, *parts)` (raises on path escape),
  `list_roots()`, `add_root()`, `remove_root()`, `auto_register()`.
* CLI: `python -m perun project-roots [--list] [--add NAME PATH] [--remove NAME]`.
* Mandatory for cross-project references — see `AGENTS.md`.

### `perun/agents.py`
Discover OpenCode agents available to a project.
* `BUILTIN_AGENTS` (`build`, `plan`, `general`, `explore`)
* `_scan_agent_dir()`, `_parse_frontmatter()`, `_agent_id_from_path()`.
* `list_agents(project_path)` — built-ins + global + project-local agents.

### `perun/agent_catalog.py`
Third-party agent rosters (Agency Agents): custody first, one pinned install path.
* `load_index()` — the committed `perun/data/agency_index.json` (build-time
  artifact from `tools/agency_index.py`; no network, no markdown at runtime).
* `agent_dirs()`, `discover()` — `candidate` / `adopted` / `modified` /
  `unlisted` per file, matched by the installed slug.
* `registered()` — `opencode debug agents`, the runtime's real registration list
  (the silent drop past ~119 is invisible on disk); `slots()` compares it with
  the files and reports `DEFAULT_LIMIT` / `remaining` / `unregistered`, plus the
  non-roster `baseline` and the resulting `projected` count.
* `configured_limit()` / `set_limit()` — the ceiling is per machine, stored in
  the manifest, default 300 (measured on OpenCode v2.2.5: 307 registered from 300
  files, nothing dropped; upstream's ~119 is stale), bounded 1–1000.
* `install()` — the one path that writes an agent file: downloads the snapshot
  pinned to the index commit, converts it with upstream's rules (`parse_agent`,
  `render_agent`, `resolve_color`, `slugify`), refuses a target it does not track
  or one that was edited, backs up what it replaces, and compares
  `baseline + files` — not files alone — against the ceiling.
  `available(division, project_path)` lists what the index offers with an
  `installed` flag.
* `adopt()`, `accept()`, `forget()`, `remove()` (backup first, refuses an edited
  file), `promote()` (backs up, refuses an edited file, rewrites `mode:`,
  re-baselines the hash), `_target_for()` (path or slug → the owning file; the
  indirection the assignment work will point at the library),
  `backup_modified()`, `preflight()`, `team_file()`. Every mutation runs inside
  `_manifest_txn()` so read-modify-write is serialized.
* `installed()` - compact rows for the dashboard's uninstall list, including each
  agent's current `mode` (read from the file, cached by mtime/size);
  `remove_many(paths|division)` uninstalls a selection, reporting what it kept.
* `protected_ids()` / `_assert_touchable()` — Perun's own agents (`perun-*`
  templates and the chat persona) are refused by every mutation and never listed.
* A manifest in the Perun home directory records provenance, hashes and
  `mode_intent`; `CatalogError` is surfaced as HTTP 400. `status()` composes the
  API payload.

### `perun/agent_policy.py`
Which agents a surface may offer; default-deny so an unlabelled picker fails
closed.
* `allowed_ids(surface, project)` - project (built-ins + assigned), control
  (`perun-orchestrator` + built-ins), perunchat, docs, or `all`.
* `assigned_ids()` reads `agent_catalog.assignments_map()` (the manifest), so a
  project copy outside the global dirs still counts.
* `filter_agents()` - pure filtering; no file or OpenCode behaviour changes.

### `perun/agent_assignments.py`
Where roster agents are placed. Custody stays in `agent_catalog`; this module
imports it lazily so the two can reference each other without an import cycle.
* `assignment_of()` - `global` / `project:<slug>` derived from the directory a
  copy lives in (never stored separately; the filesystem is the truth OpenCode
  reads).
* `target_dir()`, `project_paths()`, `ensure_gitignore()` - project copies land in
  `<project>/.opencode/agents/` with a `.gitignore` of `*` (local-only).
* `copy_to()` - materialises a copy, refusing an untracked target or one edited
  since install; backs up the copy it replaces.
* `assign()`, `unassign()`, `remove_slug()` - placement operations; a project
  assignment is a no-op when the agent is already global.
* `fan_out()` - pushes the owner's bytes to every copy; `promote` calls it so a
  mode change reaches project copies. The owner is passed explicitly because the
  manifest is path-sorted and resolving by slug can pick the wrong copy.
* `check_ceiling()` - the registration budget applies to an assignment, not to a
  library-only agent.

### `perun/scaffold.py`
Starter-project skeleton + directory creation + safe backfill + dependency parsing
+ manifest anchor refresh.
* `ScaffoldError`, `create_dir()`, `bootstrap()` (writes `opencode.json`,
  `AGENTS.md`, `README.md`, `.gitignore`, `perun.md`, `docs/CHANGELOG.md`,
  `docs/TECHNICAL_DOCUMENTATION.md`, `docs/CODEMAP.md`, and `.opencode/`),
  `backfill()` (creates only missing scaffold files, then enriches the
  manifest),
  `enrich_manifest()` (fills missing docs/commands/anchors in a minimal
  `perun.md` while preserving existing values and shared-project fields),
  `detect_anchors()` (finds dependency/build/CI files),
  `parse_dependencies()` (reads dependency manifests such as Node package
  manifests, Python requirement/pyproject files, Rust manifests, and Go
  modules),
  `update_manifest_anchors()` (appends newly-detected anchors without clobbering),
  `validate_manifest()` (stale doc/anchor checker),
  `generate_codemap_outline()` (compact `<slug>.codemap` navigation outline),
  `find_local_project_references()` (cross-project refs via `file:` deps),
  `_manifest_md()`, `_agents_md()`, `_suggest_commands()`, `summary()`.

### `perun/docaudit.py`
Documentation-to-code traceability audit for `docs/CODEMAP.md`.
* `audit_project()` — parses every `###` module block, checks that backticked
  file paths resolve to real files, verifies class/function/constant identifiers
  against the referenced Python files via AST, and checks the package version
  appears in `docs/CHANGELOG.md` and `docs/CODEMAP.md`.
* `_codemap_rows()`, `_module_symbols()`, `_looks_like_path()`, `_project_version()`,
  `FILE_RE`, `IDENT_RE`, `VERSION_RE`.
* CLI: `python -m perun docs audit [slug|--all]`.

### `perun/git.py`
Safe wrapper over the `git` CLI (per-project repositories).
* `GitError`, `available()`, `is_repo()`, `info()`, `log()`, `validate_remote()`,
  `init()`, `set_remote()`, `commit()`, `push()`, `clone()`.
* `is_ignored()` - whether git would ignore a path, which is how a config write
  discovers that its rule is local-only. `git check-ignore` exits 0 only for an
  ignored path; a **tracked** file answers no because a rule does not apply to it,
  and a path outside a work tree answers no too.
* All calls run non-interactively with explicit args; remote URLs are validated
  (`validate_remote()`), and branch names reject option-like/control values.

### `perun/manifest.py`
Self-describing project manifest — `perun.md` (YAML front matter + Markdown
body) with a JSON-formatted fallback manifest.
* Constants: `MANIFEST_MD`, `MANIFEST_JSON`, `MANIFEST_NAMES`, `SCHEMA_VERSION`,
  `ANCHOR_KINDS` (`file`, `doc`, `url`, `command`, `symbol`, `secret`).
* `ManifestError`, `find()`, `parse()`, `parse_json()`, `load()`, `normalize()`,
  `dump()`, `save()`, `snapshot()`, `to_project_fields()`, `from_project()`,
  `default_body()`.
* `_normalize_anchors()` — an anchor may carry a **`memory:`** key (the
  context-doc key it binds to, so the agent can ask for it by label) and may be
  `kind: secret` (its `path` names a secret in the encrypted store).
* `_agent_models_map()` — normalizes the per-agent default model map
  (`agent_models: {plan: ..., build: ...}`).

### `perun/orchestrator.py`
Start / stream / cancel headless `opencode run`.
* `CANCEL_REASON` / `CANCEL_REASON_UNSTOPPED` — what `cancel()` records in
  `runs.error`, and `foreign_run_agents(settings)` — the agent ids that write runs
  into a project without being its chat (the configured room persona, `perun-docs`).
  Both are shared: the HTTP API's History filter, the Telegram bridge's `/resume` and
  `/stop`, and `session_runner._cancel_reason()` all decide from that one row, so the
  wording and the "not a conversation" rule live here rather than in each caller
  (`tests/test_orchestrator.py` pins the readers to the constant).
* `resolve_control_agent(settings)` — the agent a control-plane run uses
  (`orchestrator_agent` when set, otherwise the installed `perun-orchestrator`,
  otherwise OpenCode's default).
* `EventBus` (`subscribe`, `unsubscribe`, `publish`, `subscribe_all`,
  `unsubscribe_all`, `drop_history`, `close`).
* Process helpers: `resolve_opencode()`, `terminate_tree()`, `parse_event()`,
  `part_identity(part)` (the `(part_id, message_id)` a renderer dedupes a
  replayed stream by — OpenCode puts the part id in `part.id` for text/reasoning
  and in `part.partID` for tool parts, where `part.id` is the tool call's uuid),
  `compose_prompt(project, prompt, settings=…)` (prepends global + project
  instructions to a new session), `_prefetch_blocks()` (the **task-driven
  context pre-fetch** — injects the reference material the request actually
  needs, in a `--- PERUN CONTEXT START/END ---` envelope).
* Global instruction files: `_instruction_files()`, `_load_instruction_file()`,
  `_parse_frontmatter()`, `instruction_blocks(scope)`, `_seed_default_instructions()`
  (called from `Orchestrator.__init__`, never at import time).
* Project-local instruction files: `PROJECT_INSTRUCTIONS_DIR`,
  `_project_instruction_dir(project, create=…)`, `_project_instruction_files(project)`,
  `_load_project_instruction_file(path)`, `_project_instruction_blocks(project)`,
  `_safe_instruction_filename(filename)` (reduces a manifest-supplied name to a plain
  `*.md` basename), and `write_project_instruction_file(project_path, text, …)` — the
  single writer shared by the project API, MCP tools, discovery, and manifest sync
  (instruction text is never stored in the database); it refuses paths that escape the
  project root.
* `_SlotLimiter` (mutable, `threading.Condition`-based concurrency limiter; `set_max()`),
  `_child_env(depth)` (strips raw secret env vars, sets `PERUN_DEPTH`, injects the
  resolved Telegram token as `PERUN_TELEGRAM_TOKEN`).
* `Orchestrator`: `start_run()` (it also enforces that a supplied `session_pk`
  belongs to the run's project, so headless runs, MCP callers and the TUI endpoint
  share one ownership rule), `run_and_wait()`, `wait_for_run()` (the
  event wait that `run_and_wait()` delegates to; also used by the PerunChat
  bridge to avoid duplicate runs), `cancel()` (idempotent; also cancels queued
  runs), `FINAL_STATUSES` (done/failed/cancelled/timeout/provider_error/
  `interrupted` — one set driving `is_final()`, `cancel()`, `stream()` and
  `runs_awaiting_reply()`), `is_final()`, `set_max_concurrent()`, `active()`,
  `_bind_standalone_session()` (matches an open TUI run to its session by
  directory, so usage can be captured), `_worker()`,
  `_execute()` (with wall-clock watchdog thread and no-loss stdout
  parsing: `_harvest()` parses each line *before* honouring a cancel/timeout
  break, and a bounded `_drain()` thread harvests buffered final lines after the
  process exits), `_emit_end()`, `_finalize()`, `stream()`. `_harvest()`
  publishes each part's `id`/`message` with the event, publishes `reasoning`
  blocks (never as reply output), and carries a tool's `input`, `title` and a
  bounded `output` (`TOOL_OUTPUT_STREAM_LIMIT`) so a card can show the result;
  `TOOL_INPUT_STREAM_LIMIT` / `TOOL_OUTPUT_STREAM_LIMIT` bound what the *stream*
  carries for both producers, while the full text stays in the run log. A
  **question** is the exception (`QUESTION_INPUT_LIMIT`, `QUESTION_TOOLS`): its
  arguments are the header, the question and every option with its explanation, so
  the 400-character stream bound cut one mid-word and made it unreadable.
  `cancel()` records `turn_stopped: false` when a session run's `interrupt` call
  failed, because the turn may still be running. Agent precedence:
  explicit arg → `project.agent` → (control only) `orchestrator_agent`, else the
  installed `perun-orchestrator`, with `default_agent` only when that file cannot
  be written. Model precedence: explicit arg →
  `project.agent_models[agent]` → `project.model` → (control only)
  `orchestrator_model`/`default_model`. The global default is never forced onto
  ordinary project runs — with no override they defer to OpenCode's own default
  model. Every source is stripped; `start_run` stores `model_explicit=bool(model)`
  and `_execute` forwards `--model` whenever a non-empty model was resolved
  (only an empty resolution defers to OpenCode).
* For shared-project proposals, `_execute()` calls `providers.resolve_run_model()`
  to route models to an authenticated gateway, injects active API-key env vars,
  and runs through the existing OpenCode service (`standalone=False`) so the
  project's MCP servers (notably `perun-guard` and `perun-proposals`) load.
* Constants: `MAX_STORED_OUTPUT`, `HISTORY_LIMIT`, `SUB_QUEUE_LIMIT`,
  `HISTORY_TTL_SECONDS`, `STREAM_POLL_SECONDS`, `MAX_AGENT_DEPTH`,
  `MAX_INSTRUCTION_BYTES`, `MAX_TOTAL_INSTRUCTION_BYTES`, `DEFAULT_SESSION_PROMPT`,
  `DEFAULT_AGENT_INSTRUCTIONS`, `_SECRET_ENV`.
  The instruction envelope uses plain-text markers
  (`--- PERUN INSTRUCTIONS START ---` / `--- PERUN INSTRUCTIONS END ---`).

### `perun/package_handoff.py`
Safe ZIP work-package handling for the external execution handoff. Perun never
runs an LLM on this path; the remote rw participant generates the package with
its own model/tokens, and Perun derives, stages and (after a second approval)
applies it locally.
* `pack()` — build a ZIP from a list of target paths relative to the project root;
  skips sensitive files/directories (`.env`, `.git`, `.perun`, keys, OpenCode
  config, …) even when a requested directory contains them, and enforces the
  configured package/entry/entry-count caps before building the archive.
* `unpack()` — decode base64 chunks, reassemble the archive, and validate against
  caps (uncompressed total 50 MB, 500 entries, 10 MB/entry) and anti-abuse rules;
  directory entries are skipped. Entry names are case-insensitively de-duplicated
  and reject shell-expansion characters (`$`, `%`, `~`) or backslashes.
* `store_archive()` / `load_archive()` / `discard_archive()` — the uploaded
  archive lives under `PERUN_HOME/packages/<proposal>.zip`; the sha256 of these
  exact bytes is the approved artifact.
* `derive_package()` — the authoritative typed manifest. One operation per
  proposal target (`create`/`edit`/`delete`); the proposal's `operations` may mix
  all three. Server-computed `pre_sha256`/`post_sha256`; refuses more than 100
  operations, extra files, duplicate targets, unknown operations, directories,
  symlinks, sensitive paths and external-dependency targets. `create` requires
  an absent target, `edit`/`delete` require an existing file, and a claim hash
  mismatch is refused.
* `build_preview()` — a bounded unified diff / binary summary per operation for
  the approval UI, capped in bytes and lines. It stats an old target before
  reading it and never loads a file above the 200 KB diff budget.
* `apply_operations()` — re-checks every pre-image immediately before writing,
  stages through `mkstemp` temp files, verifies every postcondition
  (create/edit must be a regular file, delete must be gone), and restores all
  backups on any failure; `delete` ignores uploaded bytes.
* The external download path is restricted to the proposal's approved targets;
  a claimant cannot request arbitrary project paths. External-dependency
  targets are rejected for external handoff (they require local execution).

### `perun/skills.py`
Measured discovery of the skills and tools an agent actually receives.
* `BUNDLED_SKILLS` - the two skills OpenCode ships (`opencode`, `report`). They
  have no file, cannot be removed, and are labelled `bundled`; the list is a
  snapshot to re-check when the OpenCode version changes.
* `BUILTIN_TOOLS` - the documented built-in tool names (`shell`, `patch`, and
  the rest). The retired `bash`/`lsp`/`apply_patch` names were dropped on
  purpose: listing them put tools in the dashboard that no agent is offered.
  There is no `opencode debug tools` to measure this against (0.22.x exposes only
  `debug agents|config|paths|…`), so it is a hand-checked snapshot; the image tool
  appears under both spellings for that reason.
* `perun_mcp_tools()` and `perun_mcp_configured()` - Perun's own MCP tools are
  **read from the server module** (`config.MCP_SERVER`, ast-parsed and cached by
  mtime) rather than listed here, and they appear only when a `perun` MCP server is
  declared in a config we can read. A five-entry snapshot used to hide thirty of
  the thirty-seven tools a session actually has; `PERUN_MCP_TOOLS` survives only as
  the fallback for an unreadable module.
* `_scan_root()` and `_read_skill()` - one source root per documented layout:
  flat `*.md` at the root, a manifest inside a directory nested up to six
  levels, and no descent into a directory that already holds one.
* `discover_skills()` - scans in the order OpenCode registers sources: bundled,
  then every `.claude/skills`, then every `.agents/skills`, then
  `~/.config/opencode/skills`, then the project's own `.opencode/skills`, then
  the `skills` array of each config document; a later source wins on a duplicate
  id. The two compatibility groups are **sequential, not one tier**: each covers
  the home directory and then every ancestor of the project farthest-first, so a
  global `.agents` skill outranks a project-local `.claude` one and both sit
  below `~/.config/opencode/skills`. Project sources and project configs are
  read for the project **and each of its ancestors**, from the filesystem root
  down, because that is what OpenCode searches (`_project_roots()`). The id is
  path-derived; it is what the `skill` tool loads and what a prompt names as
  `@<id>`, while the frontmatter `name` is only a display label. Every row carries
  `source`, `permission` and
  `advertised` - the single flag that answers "is the model told this exists?",
  after the autoinvoke frontmatter and the skill permission rules are applied.
  `opencode/autoinvoke` wins over `disable-model-invocation` when both are set,
  which is the documented precedence (`_autoinvoke()`). Each row also carries
  `archivable` plus `archive_note` (`_archivable()`): archive moves a unit out of
  a directory Perun scans, so a bundled skill, a symlink, a config-declared shared
  directory and a grouped skill below its root each say why the page must not offer
  the button. `path_is_global_source()` answers "is this machine-wide" by the
  source (the global config tree, the global skills dir, `~/.claude`, `~/.agents`),
  never by "under the home directory" -- the common case is a project inside home.
* `_permission_rules()` and `_permission_effect()` - `skill` permission rules in
  config order, last match wins, matched with `fnmatch` against the id. Each rule
  keeps the document it came from, so `_permission_scopes()` reports the deciding
  rule per scope (`global` / `project`) with its file -- an empty effect means
  that scope has no matching rule, which is not the same claim as "allowed". A
  row therefore carries `permission_scopes` beside the resolved `permission`, and
  the page can attribute a block instead of showing a bare one.
* `ARCHIVE_DIRNAME` - `skills_archive/` beside the global skills: a switched-off
  skill is moved there, so it stays on disk but on no scanned path. Those rows
  are reported as `archived` and never as available.
* `read_config_documents()` / `config_warnings()` - every config that could
  contribute, each read exactly once as `(path, parsed, status)`, and the ones
  that could not be read or parsed named on the page instead of silently
  shrinking the inventory they would have contributed (`_parse_config()` /
  `_read_config()` keep the status). `_parse_config()` delegates to
  `opencode_config.parse_text()`, so the inventory and the writer never disagree
  about a JSONC file. The list and its warnings share that one
  read, so `/api/skills` parses each file once instead of three times.
  Documents are ordered as OpenCode resolves them, which is **measured, not
  documented**: the global file, then a pass over every ancestor's direct
  `opencode.json(c)` from the root down, then a second pass over
  `.opencode/opencode.json(c)` in the same order, so a far ancestor's
  `.opencode` file outranks a nearer direct one (`OPENCODE_CONFIG`, when set, is
  appended after the global file because OpenCode reads it in addition rather
  than instead).
* `discover_tools()` - built-ins first, then the `tool` and `tools` directories
  (both spellings) under the project's `.opencode` and the global config, with
  named exports expanded to `<file>_<export>`. A built-in also carries the
  permission `action` that gates it (`TOOL_ACTIONS`; write, edit and patch are
  all `edit`, and `shared_with` names the others so one rule is not read as three
  switches), whether Perun will write a rule for it, and the effect that resolves
  today from a blanket rule. MCP and plugin tools carry `action: ""` and a `note`
  instead: their action is derived from a server id Perun cannot verify, or owned
  by the plugin that asserts it.
* Used by `/api/skills`, `/api/skills/{id}` and `/api/tools`. Writing a rule is
  `skill_permissions`' job, not this module's.

### `perun/skill_permissions.py`
The write side of a skill permission. Blocking a skill is a `skill` deny rule,
and the document that holds it decides the scope.
* `target_document()` - a global write goes to `opencode_config.config_file()`,
  which honours `OPENCODE_CONFIG`; a project write goes into the highest-precedence
  config **inside the project's own tree** (`own_project_config_documents()`), or
  creates `.opencode/opencode.json` with a `$schema`. An ancestor's config is
  project-scope by precedence but shared by every project under it, so a rule
  written there would apply to all of them while the page says "this project".
* `write_permission()` - idempotent add or remove; touches only the `permissions`
  array and copies every unrelated entry through; returns the fresh per-scope
  state. A backup goes to `PERUN_HOME/backups`, never beside a config that may be
  a tracked repository file, and a JSONC file with comments is refused unless
  `force` is set because the rewrite is plain JSON. One process-wide lock
  serialises the read-modify-write; the per-scope re-read and the `opencode reload`
  subprocess happen **outside** it, so one slow reload cannot queue every toggle.
* `_plan()` / `_resolved()` - the decision. A block is a no-op when that scope
  already denies. An unblock removes only a deny rule that names **exactly** this
  resource (`_is_own_deny_for()`): deleting a `*` or prefix rule would unblock
  every id it covers, so a broader rule is left in place and an `allow` for this id
  is appended after it (a later rule wins), reported as "the broader rule is
  untouched". When a block survives in another document, the allow goes into the
  highest document of the scope, which is how a project overrides a global block.
  Unblocking globally while a project still denies is **refused**: a project rule
  is applied last, so the write would change nothing and the page must not report a
  fix that did not happen.
* `git.is_ignored(target)` is checked before the write: a document git ignores
  makes the rule local-only, so the result carries `ignored` and a `warning` and
  the page says it. A tracked file is not ignored (a rule does not apply to it),
  so an ordinary committed `opencode.json` stays quiet.

### `perun/skill_create.py`
The one write path that *makes* a skill: block, archive and restore all assume
one exists, and the `catalog` rows are HTTP catalogs OpenCode fetches itself. This
writes the manifest OpenCode reads -- `SKILL` Markdown inside a new `<id>`
directory -- into a directory `skills.py` already scans, so a new skill appears in
the same inventory as everything else.
* `ID_PATTERN` - lowercase letters, digits, dot, dash, underscore, starting with a
  letter or digit, at most 64 characters. An id is a directory name *and* an
  `@mention`, so anything that could escape the skills directory is refused, and
  the message says which rule was broken.
* A description is required: OpenCode does not advertise a skill without one, so
  a skill the model never sees would look broken. A multi-line description is
  collapsed to one line rather than silently truncated.
* `_held()` refuses an id that already exists **live or archived, in either
  scope**, and names the file: a project skill shadows a global one, and an
  archived skill returns on Restore, so two rows would fight over one name.
* The write is a temp file plus `replace` inside a directory Perun creates, and
  that directory (and the skills root) is removed again when the write fails, so a
  failure leaves no half-skill on a scanned path.
* `git.is_ignored()` on the new file returns `ignored` plus a `warning` - the skill
  then works on this machine only, and a fresh clone will not have it.

### `perun/skill_archive.py`
Archiving: the switch that needs no config rule and no edit to a skill body. The
skill leaves every path OpenCode scans and stays on disk.
* `archive()` - moves the skill's directory (or flat file) into
  `skills_archive/` **beside the source it came from**, so a project skill stays
  in that project and a global one stays global. Only a directory
  `skills.source_roots()` returns may be moved out of: a config-declared
  directory can be a shared tree, and that file is not Perun's to remove. A
  symlink is refused, never followed.
* The origin is recorded in `ARCHIVE_INDEX` inside the archive root, written
  after the move and undone when it cannot be written, so a crash cannot leave a
  skill nobody can find.
* `restore()` - reads that record and refuses rather than guesses: no record, the
  same id archived in two places (`ambiguous`, with both paths named), a live skill
  with the same id, an occupied origin, or an origin that is no longer a scanned
  directory each stop it with a named reason.
* Both return the `scope` they changed (`global` / `project`), so the activity feed
  can file a machine-wide change on the machine-wide feed even when it was clicked
  from a project page.
* `skills.archived_skills()` is the reader restore needs, because
  `discover_skills()` hides an archived skill that a live one shadows.

### `perun/opencode_config.py`
Safe read/write helpers for the user-level OpenCode config (``opencode.json[c]``).
* ``_config_file()`` honours ``OPENCODE_CONFIG`` and ``XDG_CONFIG_HOME``.
* ``load_config()`` returns ``(data, path, had_comments)`` so callers can warn when
  comments/trailing commas will be lost on rewrite.
* ``save_config()`` parses JSON/JSONC and backs up before atomic writes.
* ``parse_text()`` — the one JSONC parser in the package: the inventory and the
  writer both use it, so a commented document is either valid for both or for
  neither.
* ``providers_section()`` / ``set_providers_section()`` handle both legacy ``provider`` and V2 ``providers`` keys.
* ``configured_providers()``, ``configure_provider()``, ``remove_provider()`` edit provider entries without touching unrelated config keys.
* ``reload_opencode()`` asks the OpenCode service to reload its config after a change.
* ``_creationflags()`` — `CREATE_NO_WINDOW` on Windows so the background
  ``opencode reload`` call does not flash a console window.

### `perun/mcp_servers.py`
Discover the MCP servers OpenCode is configured to load, and live-probe them on
demand. Perun only *reads* the config here (the global installer owns Perun's own
entry); probing never happens automatically.
* `global_config_files()`, `project_config_files()`, `read_opencode_config()` — locate and
  parse ``~/.config/opencode/opencode.json[c]`` plus each project's
  ``opencode.json[c]`` (comments *and* trailing commas tolerated); a file that
  cannot be parsed is returned as an error, not silently treated as empty.
* `snapshot(projects)` — every server (global first, then per project) with a
  cheap config-derived `status` (`ready`/`missing`/`disabled`/`remote`/`invalid`),
  transport, resolved executable, and `shadowed_by` when a project overrides a
  global name. Duplicate `(scope, project, name)` entries (e.g. a name in both
  ``opencode.json`` and ``opencode.jsonc``) collapse to one; unreadable configs
  surface in `parse_errors`.
* `find(name, scope=…, projects=…, project=…)` — resolve one server by name.
* `probe(name, …)` — spawn a local server (or call a remote URL) and perform the
  MCP handshake (`server/discover` + `tools/list` on modern `mcp` 2.x, with a
  legacy `initialize` fallback), returning status, `tools`, latency,
  and any stderr tail. The command always comes from disk, never the request.
  Concurrency is gated (a saturated gate returns `busy` instead of pinning a
  worker thread) and the timeout is clamped to `MAX_PROBE_TIMEOUT`.
* `_probe_stdio()`, `_probe_http()`, `_derived_status()` — the two transports and
  the static status rule. `_probe_http()` shares one deadline across its two
  requests; `_probe_stdio()` bounds its stderr buffer and reaps children it kills.
* `windows_launch_argv()` — pure helper that routes ``.cmd``/``.bat``/``.ps1``
  shims through `cmd` / PowerShell so CreateProcess can launch them.
* Config shape: `server_entries()` reads the server map of either version (V2
  nests it under `mcp.servers`), `mcp_style()` / `opencode_version()` detect the
  installed CLI (V2 for major ≥ 2, legacy otherwise or when the version cannot be
  parsed), `entry_for_style()` translates `enabled` ↔ `disabled`,
  `set_server_entries()` writes the map back in the detected shape (migrating flat
  V1 names and keeping `mcp.timeout`), and `reset_style_cache()` forgets the
  detection. `PERUN_OPENCODE_MCP_STYLE=v1|v2` overrides it.
* Backs `GET /api/mcp/servers` and `POST /api/mcp/servers/probe`.

### `perun/process_tracker.py`
Lifecycle tracking for externally-launched TUI/terminal sessions.
* `ProcessTracker`: `register()`, `get()`, `is_alive()`, `terminate()`,
  `kill_all_explicit()`, `finalize()`, `_kill_pid()` (the one pid Stop may kill:
  the shell that owns the terminal, resolved by `_terminal_owner()`, or Perun's own
  live subprocess handle), `_terminal_owner()` (walks up to the outermost
  `cmd`/`pwsh`/`sh` carrying the marker — closing that closes the window),
  `_resolve_child_pid()`
  (descendant-first marker scan with full-system fallback; its `heuristic=False`
  mode skips the launch-time Windows Terminal guess, which is liveness-only),
  `_persisted_terminal_pid()` (the restart/focus fallback: the run row's `pid`,
  marker-verified), `run_terminal_pid()` (read-only, never kills), `_kill_tree()`,
  `_watch_loop()`.
* Uses `psutil` to walk process trees and resolve Windows Terminal child
  processes. The frontend injects a `PERUN_RUN_UID` environment marker into the
  shell command so the tracker can find the TUI process even when the launcher has
  already exited.
* `TRACKER` - module-level singleton used by `/api/run-in-terminal`,
  `/api/runs/{uid}/cancel`, `/api/runs/{uid}/terminal/focus`, and
  `/api/runs/{uid}/kill`.

### `perun/terminal_focus.py`
Raise the terminal window that hosts a run's TUI session (the card's Focus button).
* `supported()` (Windows with `psutil`) and `focus_run_terminal(run_uid)` ->
  `{focused, pid, hwnd, method, reason}`; expected misses return a reason.
* The pid comes from `ProcessTracker.run_terminal_pid()` (marker-verified, the
  same attribution Stop uses). `console_host_window(pid)` is the **primary**
  path: a short-lived detached helper (`_read_console_hwnd`) attaches to the
  run's console, and `_terminal_hwnd` accepts the console window itself (classic
  console) or its **owner** (the Windows Terminal window hosting a pseudoconsole
  tab). It is deterministic: no title, project name or OpenCode call is involved,
  and AttachConsole never runs inside the server (it is process-wide). The cached
  window is keyed by `(pid, run_uid)`, so a recycled pid cannot raise another
  run's window.
* When the console link is unavailable, window enumeration matches the shell
  itself, an ancestor (Windows Terminal) or a descending conhost/OpenConsole;
  the run's **session title** (`OpenCodeAPI.session()`, only when the service is
  already discovered; capped at 1 s and cached for 30 s) is a strong title hint,
  and a terminal-class window may fall back to the project name (hints shorter
  than three characters are ignored, and a browser window with the same words
  never qualifies). Equally good candidates cycle on repeated clicks, because
  several Windows Terminal windows share one process.
* Activation restores the window, calls the user32 foreground API, retries via
  a thread-input attach, then falls back to SwitchToThisWindow; when Windows
  still refuses, the taskbar button is flashed (reported as `method: "flash"`).
* `focus_app_window(run)` is the app surface's half: it raises the desktop
  app's window (`opencode-desktop`). Perun never spawned the app, so there is no
  marker and no pid to attribute - the process name **is** the evidence, and
  raising the wrong app would be visible and harmless. `_rank_app_windows` is the
  pure ranking (a window already showing the run's session title or the project
  name wins, then z-order); several app windows are reported as `ambiguous`.

### `perun/dictation.py`
Whether a local dictation app is installed, and the one verb Perun may ask it for
(Hex types into whatever has focus, so the composer needs no audio code of its own):
* `root()` - `PERUN_HEX_ROOT`, else Hex's own support folder under `%APPDATA%`,
  else nothing (macOS and Linux are deliberately not detected - the same gap as
  `chat_surface.app_path()`, since a guessed path is a wrong answer with a
  plausible shape).
* `status()` -> `{installed, version, exe, cli}`, read from Hex's own receipt: the
  `current-version` pointer and the executable under `versions` that it names,
  with the version shape Hex's installer itself accepts (`_VERSION_RE`). Never
  launches anything and never raises: a missing folder, an unreadable receipt or a
  stale receipt after a manual delete all read as "not installed".
* `control(action, timeout=...)` / `launch(timeout=...)` - the dashboard's Dictate
  button. `ACTIONS` (`start`, `stop`, `toggle`, `cancel`) is the whole allowlist and
  the argv is built from it, so nothing from a request reaches a shell; `launch`
  is `hex start` for a Hex that is installed but closed. Exit codes are Hex's own,
  so `code="not-running"` is how the button learns to say "Open Hex".
* Served as `dictation.hex` by `/api/health`; `dictationNote()` and
  `dictateLabel()` in `web/js/orchestrator_chat.js` turn it into the line and the
  button above the composer, and `POST /api/dictation/hex` runs the verb.

### `perun/chat_surface.py`
Which surface opens a project's chat: `tui` (a terminal Perun tracks), `vscode`
(the linked companion's terminal) or `app` (the OpenCode desktop app).
* `resolve(project, default_surface, app_available=...)` -> `{surface, source,
  reason}`. The ladder is the project's `chat_surface`, then a legacy
  `ide.launch_mode == "vscode-terminal"` link, then the machine-wide
  `default_chat_surface` setting,
  then `tui`. A surface that cannot work - `vscode` without a link, `app` without
  the executable - **degrades to `tui` with a reason**, so the dashboard never
  offers a Run that cannot open anything. Pure (no I/O), so the whole ladder is
  unit-tested.
* `normalize()` accepts every stored spelling (`external-terminal`,
  `vscode-terminal`, `desktop-app`, `opencode`, ...). `app_path()` is the only
  probe: `PERUN_APP_EXE`, then the per-user install directory, then `PATH`.

### `perun/session_runner.py`
Durable run execution: the prompt is admitted to an OpenCode session and observed
through the event stream.
* `SessionRunner.execute()` — claim the lease, create/reuse the session, record
  `admitted_at`, subscribe to the session's events, admit with
  `msg_<run_uid>`, then observe until a terminal event; `attach()` does the same
  without admitting (a reattach after a restart, seeded from the session's
  messages).
* `_observe()` — maps `session.text.*` to bus `text` events, `session.tool.*` to
  `tool`, and `session.execution.succeeded/failed/interrupted` (or `session.idle`)
  to the run's status; checks the lease, cancellation and `run_timeout` each
  second; interrupts the session on cancel/timeout. `_cancel_reason()` returns the
  reason `cancel()` recorded (when the interrupt call failed) instead of `""`. That
  read races `cancel()`'s own write — the observer can look before the reason lands —
  so the durable guarantee is in `registry.update_run()`: an empty `error` is dropped
  rather than written, and `_finalize()` emits the reason the row ended up holding.
* **The event shapes here are not the CLI runner's**, and the dashboard renders
  both: a text *delta* carries `assistantMessageID`, a per-message counter `n` and
  no part id (the chat applies each `n` once, so a replayed history is not
  doubled and a pruned one starts at a higher `n`), `session.text.ended` is
  published as the complete part `id: "msg:<mid>"` carrying the counter it
  supersedes (which lands on that same card and repairs a lost delta), and a tool
  card is keyed by the service's call `id` — with a synthetic `anon:<n>` key when
  the service omits one, so the phases still share a card. `tool.input.started` is
  the only event carrying the tool's *name*, and `tool.success` carries the result
  as a `content[]` array, not the CLI's `state.output`. `_publish_tool()`,
  `tool_input_text()` and `tool_result_text()` do that mapping. An empty
  `text.ended` never replaces the accumulated deltas.
* Falls back to the CLI runner (raises `opencode_api.OpenCodeUnavailable` before admission) and
  never double-admits.

### `perun/routing.py`
Deterministic message router (rules tier, no model, no I/O). Turns one message
into a `RouteDecision(action, project, confidence, matched_by, candidates,
reason)`.
* `normalize()` — NFKC + casefold + alphanumeric words, so `trading-bot`,
  `trading_bot` and `trading bot` are identical.
* `resolve_project()` — exact slug, exact display-name phrase, unique
  non-generic tag (0.95), stem with Polish palatalisation (`perunie`,
  `perunchacie`, `tradingu`), and multi-word slug with an inflected tail
  (`trading-bota`, 0.9). A stem must take a known inflection (`_INFLECTIONS`) and
  only the slug's **head** word may stem, so `controller` no longer selects
  `parental-control`. Longest span wins; two projects at the same
  confidence/span return `candidates` instead of a guess.
  Tags are ignored unless unique and non-generic (live tags include `docs`,
  `tests`, `opencode`, and `perunchat` itself is tagged `perun`).
* `detect_action()` — explicit PL/EN keyword sets (`stop`, `remember`, `recall`,
  `status`, `run`), matched in the **leading window** (after an optional mention
  or "please") so a sentence that merely mentions a command word — "dodaj
  komendę status" — stays a run instead of becoming a status query. Negation is
  tested on the stripped head ("prosze nie uruchom" is a refusal too); a question
  in the opening words wins over a verb later in the sentence; a trailing `?` on an
  imperative is still a run; `_looks_like_paste()` sends pasted output
  (`status=500 …`, fenced blocks, `$ ` prompts) to `unknown`; `stop` must be a
  one/two-word imperative. `stop loss`/`stop limit` are domain terms, not commands.
  `route()` only returns `clarify` for a directive — an ambiguous mention in a
  question or comparison reaches the agent, and an `unknown` never binds a project.
* Six read-only machine questions are answered without a model: `pending`
  ("what's waiting", "co czeka", "pending approvals"), `projects` ("list
  projects", "pokaż projekty"), `help` ("pomoc"), `runs` ("last run", "why did
  it fail", "dlaczego padło"), `now` ("what's running", "co się dzieje") and
  `health` ("is opencode up", "czy działa"). Phrases must sit in the leading
  window and single words only in messages of ≤2 tokens, so "help me run the
  tests" and "fix it now" stay on the agent path. The Telegram bridge maps them
  to the existing `/pending`, `/projects`, `/help`, `/runs`, `/now`, `/health`,
  `/usage`, `/resume` and `/diff` commands.
* `is_addressed()` — `@mention`, `@perun`, slash command, or a direct message.
* `route()` — applies the policy: ambiguity ⇒ `clarify`; a mutating action
  without a project mention stays on the bound project (today's behaviour);
  `unknown` is returned untouched.
* Offline inspection: `python -m perun.routing "<message>"` prints the decision
  as JSON against the live registry.

### `perun/opencode_api.py`
Thin client for the local OpenCode HTTP API (v2). This is the channel that lets
Perun answer a permission prompt, fill a form, or deliver a message into a
**running TUI session** — the parts of a session a child `opencode run` process
cannot reach.
* `OpenCodeAPI` - `info()`, `active_sessions()` (global), `locations()`
  (`/api/debug/location`), `session()` (optional per-call `timeout`), `ready`
  (discovery already resolved; no
  network call, so hot paths can skip a slow lookup), `pending_permissions(location)`,
  `pending_forms(location)`, `reply_permission()`, `reply_form()`, `prompt()`
  (`delivery` `queue`/`steer`, `id` for idempotent admission), `set_inbox_delivery()`,
  `cancel_inbox()`, `interrupt()`, `commands(directory)` (`GET /api/command`) and
  `run_command(session_id, name, text)` (`POST /api/session/{id}/command` — the
  same entry point the TUI uses for `/update-docs`), plus `usage(session_id)`
  (sums `tokens.input/output`, `tokens.cache.read` and `cost` over **every**
  cursor page of the session; records `pages`/`messages`/`complete`),
  `message_page()` and `iter_messages()` (the 200-message page + `cursor.next`
  walk), and `mcp_servers(directory)` (`GET /api/mcp` - a 404 propagates as
  `OpenCodeHTTPError`, because the service refuses a directory it cannot open
  rather than listing no servers; `mcp_health` turns that into
  `location_refused`, never "not configured").
* Auth is HTTP Basic `opencode:<password>` using the password from OpenCode's
  own service file in the user's config directory (or
  `OPENCODE_SERVICE_PASSWORD`); it is kept in memory only — never logged,
  persisted, or copied into Perun's database.
* `discover_base_url()` asks ``opencode api get /api/info`` (the CLI already knows
  how the service is registered per platform); one rediscovery after a failed
  request, then `OpenCodeUnavailable`.
* Pending permission/form lists are **location-scoped**
  (``?location[directory]=…``); session routes take no location and resolve from
  the session record, so sessions in any project are addressable from one process.
* `default_api()` / `set_default_api()` / `ping()`; `OpenCodeHTTPError` carries the
  status, and a missing service degrades instead of crashing the caller.

### `perun/attention.py`
The operator inbox: one row per thing that needs a human, with a **typed target**
(`permission`, `form`, `session`, `room`, `proposal`, `handoff`). A reply is
dispatched by that target, never by inference from "the current project".
* Producers: `request()` (deduped by `dedupe_key`), `project_for_location()`.
* Policy: `eligible()` (flag, project allow-list, quiet hours, hourly cap, TTL),
  `recipients()` (every statically paired chat minus per-chat mutes),
  `render()`, `keyboard()`, `confirmation()`, `followup_keyboard()`,
  `redact()` (the public wrapper every outgoing text must go through — headers,
  URL credentials, bearer tokens, `sk-…` keys and `--token` flags).
* Card grammar: `render()` starts with one kind glyph + a bold title
  (`heading()`), then `_meta_line()` (session, live relative age via
  `{{time:…}}`, `att_N`), the question in `_quote()`, and a single italic hint.
  `_button()` adds Telegram's coloured-button field: green (`success`) for the
  safe/affirmative action, blue (`primary`) for neutral, red (`danger`) for
  destructive or broad grants (Reject, confirm always-allow). The permission
  card is two rows: Allow once, then Always allow + Reject.
* Buttons: `keyboard()` renders a choice as an inline button wherever one exists
  — permissions, proposals, a `perun_ask_operator` question with `options`, and a
  one-field form whose type is boolean / select-like / multiselect (toggles plus
  a Send row). Indices, not values, travel in `callback_data` (`att:<id>:o<i>` /
  `t<i>` / `d`), which keeps it under Telegram's 64-byte cap; above
  `MAX_CHOICE_BUTTONS` (8) the card lists the values as text instead. Labels are
  rendered through `_redact()` (the delivered value is not), and a closed item
  never returns a keyboard.
* Replies: `answer()` (text → adapter, then a conditional close, so a failed
  delivery leaves the item open), `choose()` (permission `once`/`always`/`reject`,
  proposal `approve`/`reject`, an option index *or* id/label — the dashboard posts
  the id — or a form's `d` submit; `reject`
  also closes the session's other pending permissions), `toggle()` (flip a
  multiselect choice into `ref['toggles']` without sending anything),
  `set_delivery()` (⚡ promote queue→steer in place), `undo()`
  (↩ cancel an undelivered inbox item and reopen), `wait()` (blocking wait used by
  `perun_ask_operator`; the heartbeat is what prevents double delivery),
  `expire_stale()`, `reconcile_proposals()` (closes a proposal card once the
  proposal is approved/claimed/executing/executed/rejected or gone, so the inbox
  cannot disagree with the board), `drain_outbox()` (posts room replies queued
  while the socket was down, on reconnect and on every notifier tick; a rejected
  post is retried, not lost).
* Adapters: `permission` → `reply_permission`; `form` → `reply_form` (one
  `key: value` line per field, a JSON object, or a button answer; a single-field
  form takes the bare message; the card lists the real keys, titles, required
  flags and options); `session` → `prompt` with
  ``msg_att_<id>``; `room`/`handoff` → `post_to_room(..., in_reply_to=…)` or the
  outbox when the socket is down; `proposal` → `action_proposals.approve/reject`
  with actor ``telegram:<chat>``.
* Imported by the bridge/telegram/server; it imports neither telegram nor
  perunchat_bridge at module level (the room adapter imports the bridge lazily).

### `perun/attention_watcher.py`
Detection loop, run inside the Telegram-bridge process (the poller is already a
singleton). Polls `active_sessions()` for locations, then `pending_permissions()`
and `pending_forms()` per location, and creates one item per request id via
`dedupe_key`; a full `/api/debug/location` sweep runs every five minutes, the TTL is read once per poll, and a card is only closed after two consecutive misses.
`_reconcile()` closes items whose request vanished (answered in the TUI).
`poll_once()` returns `{created, closed, locations}` and never raises into the
bridge; it only ever writes rows, never sends.
Event-driven ingestion: `start_event_ingest(hub)` subscribes to the shared
`opencode_api.EventHub` with `opencode_api.EventHub.GLOBAL_SESSION` (a permission
can arrive for a session nobody has admitted yet, so there is no id to subscribe
to in advance), starts one daemon worker, and on `permission.asked` /
`form.created` / `form.replied` waits `INGEST_DEBOUNCE_SECONDS` (1 s) and then
runs one `poll_once()` — a burst costs one poll, not one per event. `stop_event_ingest()`, `event_ingest_active()`
and `ingest_stats()` are the lifecycle and observability surface; when the
subscription fails the caller keeps polling every few seconds instead. A
module-level `_poll_lock` serializes `poll_once()` so the event worker and the
reconciliation loop never race on the same dedupe keys.

### `perun/telegram.py`
Shared Telegram ⇄ Perun bridge.
* Formatting lives in `perun/telegram_format.py` (imported as `format_html`,
  `plain_text`, `chunk_markdown`, `heading`, `badge`, `time_marker`); the local
  `chunk()` wrapper keeps the old call sites. `_downgrade_markup()` strips
  `style`/`copy_text` before a retry, so an older Bot API server degrades to an
  uncoloured keyboard instead of losing the buttons; `_not_modified()` treats an
  unchanged edit as success so it never posts a duplicate card.
* `COMMANDS` + `_register_commands()` publish the native command menu with
  `setMyCommands` at bridge start.
* `PidLock` (single-instance; `acquire()`, `release()`, side-effect-free
  `is_held()`, `_default_mutex_name()` namespaces the mutex by `PERUN_HOME`),
  `_pid_alive()`. One poller machine-wide (`getUpdates` allows a single consumer);
  a second start is refused rather than fighting with HTTP 409s. On POSIX the pid
  file is created with `O_CREAT|O_EXCL` so two bridges cannot both acquire.
* `register_pid()` registers a TUI owned by another process (the VS Code
  companion reports `terminal.processId`), persisting `runs.pid` so Stop keeps
  working after a restart.
* `PerunTelegramBridge`: `api()`, `api_base()`, `is_running()`,
  `update_token()` (swap a bot token in place — used by
  `__main__.reload_in_process_bridge()`), `send()` (supports optional
  `reply_markup`), `handle_command()`, `_handle_text_command()`,
  `_project_keyboard()`,
  `_handle_callback()` (inline-keyboard project selection; falls back to numeric
  ids for slugs that exceed Telegram's 64-byte `callback_data` limit),
  `_current_project()` (single-user-project auto-select, else the control plane),
  `_enqueue_update()` / `_job_dispatcher()` / `_run_job()` (durable
  `telegram_jobs` queue for messages, callbacks and `stopped_message_generation`
  draft stops: the poller only enqueues and advances the offset after
  the commit; one job per chat at a time, four workers, dead-letter + retry),
  `_handle_update()` (deduplicates redelivered messages by chat + message id,
  runs on a job worker),
  `run_message()`, `worker()`, `authorised()` (strict: an empty allow-list grants
  nobody), `_handle_pair()` (`/pair <code>`, `hmac.compare_digest`, dispatched
  *before* the auth gate), `pair_code()`, `active_runs()`, `run_for()`, `run()`.
  `worker()` runs message jobs on an 8-thread pool with at most one run per chat
  (`_chat_active` / `_chat_pending`), so different chats progress in parallel;
  `_run_chat_job()` releases the chat and schedules its next queued message.
  On startup `_notify_interrupted_runs()` messages a chat whose run a restart
  killed (runs interrupted within `telegram_interrupt_notice_minutes`, matched
  through `bridge_links.session_pk`, once per run via
  `run_interrupted_notice`); it runs on a daemon thread.
* Live progress (private chats): `_is_private_chat()`, `_draft_id()`,
  `_start_draft()` and `_draft_loop()` stream a `sendMessageDraft` preview — an
  empty draft renders Telegram's "Thinking…", then the tool name and the last
  1 600 chars, throttled to `DRAFT_MIN_INTERVAL` (1.6 s). The draft's Stop button
  arrives as `stopped_message_generation`; `_handle_generation_stopped()` cancels
  the exact run through the `_drafts` map. The run path joins the draft thread
  before sending the final answer, so an in-flight update cannot outlive it.
  Groups and Bot API servers without drafts keep the typing indicator.
* Operator inbox: `send()` now returns the first Telegram `message_id`, which is
  what makes reply-to matching possible. `attention_tick()` creates cards for
  never-delivered items (eligibility, recipients, `attention_deliveries`),
  `_attention_startup_replay()` re-sends only open + undelivered items younger
  than `attention_replay_open_minutes` and marks older ones as skipped,
  `_flush_digest()` coalesces informational (`room`) items per project after
  `attention_digest_seconds` into one card of up to five badge-prefixed lines and
  `📖 Open att_N` buttons (decisions are never digested), plus a
  `🔕 Mute <project>` row handled by `_handle_mute_callback()` (per-chat mute,
  reversible with `/unmute`; the button is removed from the card after the tap),
  and `_attention_loop()` runs detection
  (`attention_watcher.poll_once()`) and
  delivery on a daemon thread when `attention_enabled`. `_handle_attention_reply()`
  (a reply-to on a card), `_maybe_attention_text()` (one-tap "Send to att_N?"
  instead of silently treating plain text as an answer),
  `_handle_attention_callback()` (`att:<id>:<choice>`, with a second tap for
  `always`, an immediate `answerCallbackQuery`, and in-place `editMessageText`
  results via `_clear_buttons()` / `_edit_card()` / `_finish_card()`), and `_handle_attention_command()` (`/pending`, `/answer`, `/cancel`,
  `/mute`, `/unmute`).
  Per-chat in-flight runs live in `_runs` so `/stop` only cancels the caller's. After
  a cancel the reply is read from `runs.error`: when it equals
  `orchestrator.CANCEL_REASON_UNSTOPPED` the service refused the interrupt, so the
  bridge says the turn may still be running instead of claiming a clean stop.
  With the routing setting enabled, `run_message()` first calls `_route_message()`
  (`_command_argument()`, `_log_routing_decision()`): `status`/`stop`/`remember`/
  `recall` are answered without a run, `pending`/`projects`/`help`/`runs` are
  mapped to the existing commands (no model), ambiguity asks, and a `run`/`ask` naming another
  project rebinds `bridge_links` before starting. `status`/`remember`/`recall`
  pass the resolved slug as `project_override` so they act on the named project
  without moving the chat. `routing_shadow` logs the same
  decision (message prefixed `shadow:`) and then takes the previous path, for a
  log-only trial week. Decisions are logged as
  `routing_decision` activity rows without the message text, and every routed
  message (including `unknown`) increments the per-day counter in
  `routing_stats` so the panel can show coverage per source.
  Commands include `/orchestrator` (`/perun`, `/overseer`), `/runs`, `/now`,
  `/health` (`_health_report()`: opencode/ollama/bridge probes with short timeouts),
  `/usage` (24 h tokens/cost), `/resume <n>` (rebind the chat to a past conversation's
  session — the list is `list_runs(conversations_only=True)`, so room replies,
  coroutine fires and TUI terminals are not offered as conversations; `/runs` stays
  the raw run log on purpose), `/diff` (working tree of the bound project),
  `/routing` (7-day per-source coverage from `routing_stats`) and `/pair`.
* Entry: `run_bridge()` (generates/persists a one-time pairing code when no chats
  are configured; cancels all active runs on shutdown), `_setup_logging()`.

### `perun/telegram_format.py`
The single visual grammar for everything Perun sends to Telegram. Telegram has
no coloured *text*; the colour lives on buttons (`style`) and the structure in
the rich HTML subset.
* `BADGES` + `badge(kind)`: one glyph per card kind (`✅` done, `❌` failed,
  `⏳` working, `🔐` permission, `📝` form, `📋` proposal, `💬` room, `🗂` digest,
  `🩺` health …). Every glyph is paired with a word, never the only signal.
* `heading(kind, title, project="")`: `"🔐 **Permission · perun**"`.
* `format_html()`: Markdown-ish → safe Telegram HTML. Supports bold, italic,
  underline (`__…__`), strikethrough (`~~…~~`), spoiler (`||…||`), headings,
  links, inline/fenced code, `> blockquote` and `{{time:ISO|fmt}}` →
  `<tg-time>`; everything else is HTML-escaped and unclosed markup stays literal
  so Telegram never rejects the whole message. NUL bytes are stripped before the
  internal placeholders are inserted, so agent text cannot collide with them.
* `plain_text()`: strips the markup for the retry after Telegram rejects HTML.
* `chunk_markdown()`: fence-aware split for the 4 096-char limit; an open code
  block is closed and reopened with its language on the next chunk.
* `time_marker()` / `relative_time()`: live `<tg-time format="r">` plus a
  "3m ago" fallback for clients that do not render date entities.

### `perun/vscode_bridge.py`
The Perun side of the VS Code integration (no second daemon).
* `VSCodeBridge`: `issue_ticket()` / `redeem_ticket()` (single-use, 30 s,
  bound to project + workspace), `register()` / `unregister()` for WebSocket
  clients, `send_to_project()` / `broadcast()`.
* `handle_message()` handles `hello`, `selection.shared`, `terminal.opened` and
  `terminal.closed`. `_selection()` validates the path against the project and
  answers `selection.ok` with `action=insert` (Mode B terminal, idle session) or
  `action=copy` (external TUI, dirty selection, or a pending permission/form).
* `request_terminal()` / `focus_terminal()` / `close_terminal()` send fixed
  `terminal.*` messages to one companion window; the extension reports the
  shell pid, which is bound to the run through `ProcessTracker.register_pid()`.
* `_on_event()` subscribes to the global `opencode_api.EventHub`, maps
  `sessionID` → project (`registry.project_for_opencode_session()` or location),
  extracts an edit with `vscode_events.extract_edit()`, debounces per file and
  broadcasts `edit.reveal`. Without a connected companion it is silent — the
  `code --reuse-window --goto` fallback would activate the window and steal
  focus, so it is reserved for an explicit Open.
* `reveal_changes_since()` is the run-completion fallback: when no live edit was
  broadcast, it broadcasts up to three dirty files from `git status` newer than
  the run start to a connected companion, and does nothing without one
  (terminal close / Finish).
* `start()` / `stop()` manage the one global event subscription.
* `BRIDGE` is the process-wide singleton imported by `server.py`.

### `perun/vscode_events.py`
Pure event parsing for the editor (no `vscode` import).
* `is_edit_event()` — cheap pre-filter so text/reasoning events never hit the DB.
* `extract_edit()` — write/edit/patch tools → `{path, start_line, end_line,
  kind, tool}`. Paths are project-relative POSIX and `.git`/outside paths are
  refused; a missing new text falls back to the old text position.
* `validate_selection()`, `selection_ref()` — 1-based `@file#start-end` refs,
  path validation and a 32 KB cap.
* `session_id()` / `location()` read both OpenCode event shapes defensively.

### `perun/vscode_workspace.py`
VS Code detection and workspace generation.
* `detect()` — `code` / `code.cmd` and the real VS Code executable on PATH and
  known install dirs, with a 60 s cache; `_code_argv()` wraps a Windows `.cmd` in
  `cmd /c` and keeps every
  argument separate (no shell string).
* `workspace_path()`, `generate()` — writes
  `PERUN_HOME/workspaces/<slug>.code-workspace` (or an in-project file with a
  `.git/info/exclude` entry); `is_managed_workspace()` / `remove_workspace()`
  never delete a user-authored file.
* `open_folder()`, `open_workspace()`, `reveal()` — fixed-argv launch. The
  project folder is the default target (it inherits VS Code's trust decision); a
  generated `.code-workspace` is opt-in because it is a new trust scope and would
  open in Restricted Mode. `--reuse-window` and `--goto` are used throughout;
  `status()` / `read_heartbeat()` power the dashboard card.

### `perun/perunchat_bridge.py`
Autonomous PerunChat chat participant for the Orchestrator.
* Module API: `attach()` and `get_bridge()` (the only supported way to obtain the
  bridge; used by `server.py`), `DEFAULT_PUBLIC_ROOMS`,
  `CHAT_SYSTEM_PROMPT`, `_load_chat_instructions()` (reads the embedded
  `perun/instructions/perunchat_chat.md` persona, which names the prefixed
  guard tools and requires a guard read-back to verify executed proposals).
  The installed `perunchat` agent allows the guard/proposal/memory tools and
  denies the built-in `skill` loader and the guard write/edit/delete tools.
  Both the installed agent and the runtime
  prompt state that the guard/proposals servers are loaded in a bound project
  room, require retrying the exact prefixed tool name, and forbid claiming they
  are unavailable without a failed tool result. The shared-project prompt note
  explicitly permits the read-only guard tools while still forbidding direct
  edits, shell, web and subagents.
* `PerunChatBridge` — background thread: `status()`, `start()`, `stop()`,
  `restart()`; connects to the gateway via the configured API key,
  auto-joins `perunchat_auto_join` rooms, listens for incoming messages, and
  answers through `Orchestrator.run_and_wait()` with the chat system prompt.
  **Machine-wide singleton:** `start()` claims `_bridge_lock_path()` under
  `_bridge_lock_name()` — the same named mutex the Telegram bridge uses
  (`telegram.PidLock`), namespaced by a case-normalised `PERUN_HOME` (so two
  spellings of one home cannot yield two mutexes) but under its own name so the
  two pollers stay independent. A second process is refused (`_claim_instance`,
  after one retry for the status probe's transient handle) and logs why, instead
  of running a bridge that answers every message twice; `status()` carries `lock`
  (`held`, `held_by_this_process`, `held_elsewhere`, `held_by_pid` via
  `_lock_owner_pid`, `refused`) for `/api/perunchat/bridge/status`. `stop()`
  releases the lock for a replacement server; `restart()` keeps it, so a settings
  change cannot open a window in which another process becomes the agent, and
  releases it when the bridge is disabled.
  With the routing setting enabled, an addressed message is first checked by
  `_warn_cross_project()`: a mutating request for a different project is answered
  with one `[Routing]` notice (and a `routing_decision` activity row) instead of
  replying from the room's own project. `_frame_text()` normalises the payload.
  Operator contact: `_operator_names()` (explicit list, else `perun_owner_name`)
  and `_welcome_project_rooms()` (one idempotent notice per project room stating
  who the project's human is and that a mention is relayed to their Telegram),
  plus `_raise_operator_mention()` for the trigger.
  Loop guards: `_should_reply_to()` ignores frames whose sender is Perun's own
  agent id, and `_warn_cross_project()` ignores its own `[Routing] …` text, any
  message with no actionable intent (`routing.detect_action() == "unknown"`), and
  posts at most one notice per room every two minutes (`_last_routing_notice`).
  Rate-limited (15 replies/min). Shared-project chats run against the bound
  project's slug with `agent="perunchat"` and the configured chat model, and
  load the project's `opencode.json` so the agent can use the
  `perun-guard`/`perun-proposals` servers; `_record_room_actor()` persists the
  per-message requester and the bot's own agent id under PERUN_HOME so the
  statically-configured proposals server can authorize `approve`/`reject`.
  **Work pause:** when the bound project's durable `work_paused` flag is set,
  `_on_frame()` posts one notice per pause period (`_notice_paused`) and returns
  before event ingestion or the reply queue, so room coroutines do not fire and
  the agent stays silent; `_reply()` re-checks the flag as a second guard.
  `_maybe_schedule_agent_review()` also skips a paused project. Operator-directed
  mentions are still raised before the paused return (notification, not work);
  a peer-review request is annotated as paused so peers hold it. Scheduled
  coroutines keep their own Pause control - this flag covers room-driven
  autonomy only. `_room_work_state()` caches the paused state and keeps a
  recently paused room paused for a grace period if the binding read fails.
  Unbound/public rooms use the control
  plane. State-changing requests are sent through the `propose` tool, not
  executed directly. A background activity-table poller posts review requests
  and state digests back to the bound room so notices work even though the MCP
  server runs in a separate process. When `auto_approve` is on, the poller also
  schedules `_agent_review_worker()` for proposals from other agents; it reads
  the targets with the guard tools and approves with `execute=false`, leaving
  the proposal claimable. Reviews are capped at two concurrent runs
  (`_review_sem`), proposal content is wrapped as `<untrusted_proposal>` data,
  and a failed review posts a human-action notice.
* Credentials are resolved per attempt (`_refresh_credentials()`), preferring
  `PERUNCHAT_KEY_FILE`, and rooms that drop out of `_rooms()` get a `ROOM_LEAVE`;
  a project room whose binding cannot be read is never answered as the control
  plane. `_room_burst` is a rate limit anchored on Perun's own last reply: eight
  replies per room per minute (an operator message resets it). A room Perun only
  reads never accumulates a count, and one warning is logged per burst.
* No-loss reply delivery: every outbound reply frame is persisted in a
  write-ahead outbox under PERUN_HOME before sending and removed only
  after success; the load-modify-store runs under `_outbox_lock` over a unique
  temp file (a concurrent room worker used to lose a frame, and the flush could
  erase one queued during it). `_flush_outbox()` resends queued frames after a
  reconnect with their original id + `sequence_number`, which is idempotent at
  the gateway. The counter is written atomically and seeded from the clock, so a
  lost file cannot restart it below the gateway's high-water mark.
  Empty replies are retried once, and a still-running run is awaited instead of
  starting a duplicate. Replied-message ids are persisted under PERUN_HOME so bridge restarts do not reply twice to replayed
  history.
* Replay/echo dedup and per-room serialization: `_seen_message_ids` and
  `_recent_content` drop duplicate frames; `_room_queues` and `_room_workers`
  serialize replies so only one message per room is processed at a time while
  keeping the WebSocket reader thread free. Prompts are passed via a temp file
  (`--file`) to avoid command-line length limits; history includes Perun's own
  replies so the model sees a normal chat transcript, and the latest message is
  preserved when trimming.
* Native typing indicator: `_send_typing_indicator()` emits
  `application/perun-typing` frames with `"typing"` / `"idle"` payloads. The
  indicator is shown after ~1.5 s of generation and cleared on success,
  no-reply, timeout, or failure. The frame increments and persists `_seq` before
  sending so the following reply cannot reuse the same `sequence_number` and be
  rejected by the gateway as non-monotonic.
* Reply timeout: a hard 60-second wall-clock timeout wraps generation. When it
  fires, the timeout handler cancels the underlying orchestrator run so the
  slot is freed and the background `_reply` thread cannot send a stale reply.
* Conversational memory: extracted facts are stored via `memory.remember()`
  with `room_id`, `sender`, and `type` metadata. Project rooms use the real
  project id; other rooms use a reserved negative id plus room filtering, and
  `_fact_visible_in_room()` prevents public/other-room facts from crossing into
  project prompts. `_maybe_store_facts()` applies heuristic + explicit
  `[FACT(type=...)]` extraction with semantic deduplication.
* Room transcript memory: `_store_transcript_fact()` stores each non-public
  chat message as a transcript fact, `_prune_room_transcripts()` keeps the most
  recent `_MAX_ROOM_TRANSCRIPT_FACTS` (250) per room, and the MCP tool
  `perunchat_room_memory()` lets agents query that history on demand. Public
  rooms are ephemeral and skip long-term transcript storage entirely.
* Inline history split: `_max_context_messages_for_room()` keeps the last 4
  messages inline for rooms with durable memory (private/group/project) and
  6 messages for public rooms, which have no room memory.
* Private-room support: `_is_private_room()` and `_room_type()` accept `priv:`
  and `private:` prefixes; the dashboard proxies create/invite/remove calls to
  the gateway.
* `_ensure_opencode_agent()` installs/updates the dedicated `perunchat` OpenCode
  installed perunchat OpenCode agent file on bridge start, overwriting it
  whenever the embedded content changes so prompt fixes reach production.
* Chat model/agent precedence: `perunchat_chat_model`/`perunchat_chat_agent` →
  `orchestrator_model`/`orchestrator_agent` → defaults. The `settings` property
  reads from the orchestrator each time, so dashboard changes take effect without
  a bridge restart.
* External execution handoff (remote rw participants only): the bridge receives
  `application/perun-execution` control frames and `application/perun-package`
  ZIP chunks, persists upload slots to SQLite, and calls `package_handoff` to
  validate/apply the package. Uploads require `sha256`, are bound to the room and
  sender, are base64-validated, and enforce per-chunk/cumulative byte caps;
  `transfer_id` collisions are rejected and at most 8 uploads may be open at
  once, so one claimant cannot replace or exhaust another's slot. Upload slots
  are an idle lease: `external_execution_package_ttl` (default 30 min, 60 s
  floor) is refreshed by every accepted chunk, and stale slots are dropped from
  memory and SQLite. Result frames carry `op`, `ok`, `proposal_id` and
  `transfer_id` (`package_accepted` with `ok: true`, `package_rejected` with
  `ok: false`), so the MCP client can distinguish success from rejection.
  Downloads report approved targets that do not exist on disk in
  `package_ready.missing_targets` rather than shipping a partial archive.
  Downloads are
  restricted to the proposal targets, skip sensitive files, and enforce
  package/entry/entry-count caps. Handoff frames set `recipient_id`: results and
  downloads are delivered only to the claimant, upload chunks only to the room
  owner, and the gateway rejects unaddressed package chunks or result frames
  from non-owners. `apply_operations()` stages files and rolls back
  on a mid-apply failure. The local host agent should use the normal
  shared-project pipeline instead.
* Shared-project chat flow: `_shared_project_context()` injects a trust-filtered
  project brief (no local paths or Git remotes) into managed `grp:` rooms.
  Proposals and peer decisions are created through the `perun-proposals` MCP
  tools (`propose`, `approve`, `list_proposals`, `get_proposal`), not text
  markers. When **agent approval** (`shared.auto_approve`) is enabled, the
  bridge posts a peer-review notice and schedules an autonomous review run
  (concurrency capped at two) that reads the targets through the guard tools and
  calls `perun-proposals_approve` with `execute=false`; the proposal stays
  `approved` for an external claim or explicit local execution. When **policy
  auto-approve** (`shared.policy_auto_approve`) is enabled, proposals are
  approved and executed immediately by the system. Direct-address detection uses
  this machine's resolved agent id, not a hard-coded chat id.
* `PERUNCHAT_API_KEY`/`PERUNCHAT_API_ENDPOINT` are in `orchestrator._SECRET_ENV` so
  spawned agent subprocesses never inherit them.

### Shared Projects modules

* `perun/shared_projects.py` — manifest schema normalization (`shared`,
  `auto_approve` for agent approval, `policy_auto_approve` for system
  auto-approval, `participants`, `external_deps`, `manifest_rev`), trust-list/role
  validation (`rw`/`ro`), manifest-participant removal with a revision bump,
  external-dependency path resolution, the project→room id helper, and the
  `is_auto_approve()` / `is_policy_auto_approve()` accessors.
* `perun/shared_project_sync.py` — reconciles the trusted subset of the manifest
  participant list with the PerunChat gateway ACL for managed `grp:` rooms,
  creating/lazy-creating or tearing down the dedicated project chat on lifecycle
  events; the room owner is this machine's gateway-assigned agent id, never a
  hard-coded chat id; retries pending deletions on startup.
* `perun/shared_agent.py` — installs the generated `perun-shared` OpenCode agent
  used for approved executions: deny-all permissions with only the prefixed
  `perun-guard_guard_*` tools allowed (`guard_*`/`perun_guard_*` aliases too)
  and the built-in `skill` tool explicitly denied. Its prompt names the exact
  prefixed guard tools and tells the model to retry the guard tool if a call
  accidentally hits `skill` and returns “Unable to load skill …”.
* `perun/hitl.py` — local HMAC-SHA256 HITL approval-token engine for action
  proposals (tokens bind proposal id, canonical JSON action hash, expiry, and
  nonce); signing secret configurable via `PERUN_HITL_SECRET` /
  `perun_hitl_secret`. `verify()` checks the signature (optionally ignoring
  expiry and without consuming the nonce) and `validate()` = verify + consume,
  so an external claim can verify a stored token after its 180 s execution window
  while the seven-day approval is what authorizes it. Rejects malformed
  token/nonce/expiry types; `HITLConfig` requires
  `nonce_ttl_seconds >= token_ttl_seconds + 5`.
* `perun/path_guard.py` — resolves the project allowlist (root + declared
  external deps), resolves relative targets against the project root, validates
  proposal targets, rejects shell expansions (`$`, `%`, `~`), and denies
  sensitive paths relative to the matching allowlist root (trailing dots/spaces
  normalised) even inside the root.
* `perun/guard_mcp.py` — policy-enforcing filesystem MCP server used by the
  Project Agent for shared-project runs and for read-only inspection in chat;
  validates every path against the manifest allowlist (`PERUN_ALLOWLIST` env),
  restricts writes to the proposal's declared targets, hides sensitive files/
  directories, and falls back to pass-through when unset. When the per-run env
  is absent (`standalone=False`), `_active_targets()` derives the target scope
  from the project's `executing` proposal; multiple concurrent executions fail
  closed, and an executing proposal with no operations also fails closed. `guard_delete_file` deletes only when the executing changeset declares
  `delete` for that exact target; write/edit tools are refused for a delete
  target, and the chat persona's agent permissions deny delete outright. It also
  exposes `guard_list_checks` / `guard_run_check`: the room
  persona's only execution path, restricted to names the operator declared.
* `perun/proposals_mcp.py` — proposal-coordination MCP server for project chats.
  Exposes `propose`, `approve`, `approve_package`, `reject_package`,
  `list_proposals` and `get_proposal`; `propose(intent, operations)` takes a
  list of `{path, op}` entries (create/edit/delete, one per path), not a global
  action/target pair. It uses
  `PERUN_PROJECT_PATH` / `PERUN_CHAT_SENDER` (requester) /
  `PERUN_CHAT_AGENT` (the bot's own approval identity) / `PERUN_ROOM_ID` from
  the chat run environment to validate rw/trust/owner rules server-side. When
  `PERUN_PROJECT_PATH` is absent (a project-local MCP server launched by the
  TUI), it falls back to the process cwd; the generated `opencode.json` also
  sets `PERUN_PROJECT_PATH=.` for both `perun-guard` and `perun-proposals`.
  When `PERUN_CHAT_SENDER` is absent (static MCP environment), it reads the
  per-room actor file written by the bridge (`config.perunchat_actor_path`);
  files older than one hour are ignored (`ACTOR_TTL_SECONDS`).
  `list_proposals()` normalizes `null`/`none`/`any`/`all`/empty status values
  to “no filter” because models sometimes serialize an omitted optional as the
  literal string `"null"`. `approve()` defaults to `execute=false`, leaving a
  proposal `approved` for external claim/manual execution; `execute=true` starts
  the local headless run. `approve_package()`/`reject_package()` are the second
  external-handoff gate: they act on the staged archive digest/manifest, cannot
  be called by the requester or executor, and `get_proposal()` exposes
  `package_state`, `package_digest`, `package_manifest` and `package_preview`.
* `perun/fs_audit.py` — post-run filesystem audit: snapshots allowlisted paths
  (optionally target-scoped) before a shared-project run, diffs them after, and
  logs allowlist violations, target-scope violations, and created/modified/
  deleted parent-directory entries to the activity table. Also provides
  `target_digests()` / `drifted_targets()` — the per-target sha256+size fingerprint
  captured at approval and re-checked at claim/apply. A directory target is a
  bounded tree digest (`_tree_digest`: sorted relpath + bytes, max 500 files)
  instead of the old content-free `{"kind": "dir"}`. Sibling directories are
  tracked by existence only (their mtime is another project's business), and
  `.opencode`/`.perun`/`.claude` metadata is snapshotted even though the write
  walk skips it. Content is always hashed
  (so `os.utime` cannot hide an edit); a target above the 256 MiB/file and
  512 MiB total budget is marked `unverifiable` and refused for external claims
  rather than checked more weakly. `null` means the target does not exist yet.
* `perun/checks.py` — the bounded execution surface. `declare()` / `list_checks()`
  / `remove()` own the operator-declared `project_checks` store (CLI and
  dashboard only; no MCP tool can create a check, and a declaration never lives
  in the project tree). `run_declared()` refuses an unknown name, refuses a
  pinned script whose sha256 changed, and runs with the project root (or a
  project-relative `cwd`) as working directory, a scrubbed environment
  (`_env()` keeps OS/PATH/`PYTHON*` and common toolchain roots; a check's
  operator-declared `env` map adds the rest), a capped timeout, and capped
  merged stdout/stderr (OSC/CSI/C0 stripped, UTF-8 with a console-codepage
  fallback). `_begin_run()` inserts a `running` row guarded by the partial
  unique index `idx_check_runs_one_running`, which makes a run a cross-process
  single-flight lease, and refuses a fifth concurrent run machine-wide;
  `reap_stale()` marks a crashed run `abandoned` and `_prune_runs()` keeps the
  newest 200 finished runs per project. `derive_proposal_verification()` builds the only command a
  proposal may be verified with — the interpreter plus an approved
  `.py`/`.ps1`/`.sh`/`.bat`/`.cmd` target — and `run_proposal_verification()`
  refuses a hash that changed after the operator confirmed the card.
  `get_confirmation()` / `record_confirmation()` / `claim_confirmation()` /
  `release_confirmation()` / `drop_confirmation()` make the answer durable in
  `check_confirmations`: a late answer to a card the room's wait closed is reused
  by the next call, and `claim_confirmation()` is an atomic one-shot so two calls
  cannot run the same confirmed script twice. Every run records exit code,
  duration and output in `check_runs` and logs
  `check_ok`/`check_failed`/`check_timeout`/`check_error` activity.
* `perun/action_proposals.py` — proposal lifecycle: validated/bounded
  **changesets** (`operations` is the source of truth: one `{path, op}` per
  target, `op` in create/edit/delete; mixed changesets are allowed and atomic;
  `action_type` is only a derived summary), CAS approve/reject/cancel, atomic
  `approved → executing` claim, synchronous
  `execute`
  and non-blocking `start_execution`, `claim_execution`/`revoke_execution_claim`
  for the external rw handoff, startup `reconcile_interrupted`, post-run audit
  enforcement, State Digests for the project chat, and activity logging
  (`proposal_created`/`approved`/`rejected`/`cancelled`/`executed`). `statuses()`
  resolves a batch of ids to statuses for the inbox sweep without a connection
  per proposal. `cancel()`
  withdraws an approved-but-unclaimed proposal (`approved → cancelled`, reason in
  `result`) and is restricted to the requester or the project owner,
  because `reject()` only accepts `pending`. `normalize_operations()` validates
  the changeset (one operation per path, no duplicates, no aliases),
  `proposal_operations()` reads it, and `operations_targets()` /
  `operations_summary()` derive the target list and the display summary.
  `approve()` stores
  `approval_snapshot` (per-target digests from `fs_audit.target_digests()`) and
  enforces the typed pre-image per operation: `create` targets are absent and
  `edit`/`delete` targets are regular files (`_assert_action_targets()`).
  `claim_execution()`, `upload_external_package()` and
  `approve_external_package()` refuse a target that changed in between. A HITL
  token issued against the old `action_type`+`targets` payload is refreshed from
  the stored approval (status + seven-day window) on claim/run only when its
  legacy signature verifies, and rebound to the current `operations`; a tampered
  token is refused.
  `_same_actor()` enforces
  the requester-cannot-self-approve rule for agent callers inside
  `approve()`/`reject()`; the human dashboard routes and
  `auto_approve_and_execute()` pass `allow_self=True`. Approved runs use the
  restricted `perun-shared` agent and a target-scoped guard allowlist; the
  proposal id is also the headless run id. `expire_stale()` expires pending
  proposals after 24 h, approved proposals after 7 days, an unapproved staged
  package after 24 h, and fails an abandoned `executing` row after 12 h; claim
  expiry also discards the staged archive and clears the package columns. Both
  expiry sweeps update a row first and discard its archive only when their CAS
  won, so an approve that moved the row to `executing` keeps its artifact.
  `reconcile_interrupted()` marks a restart-stranded row failed and discards its
  archive. `retry()` refuses a copied changeset whose typed pre-image no longer
  matches, with a `cannot retry: …` error. `create()` requires `operations`,
  derives `targets`/`action_type`, and binds dashboard/API proposals to the
  project's `project_chats.room_id` when the envelope carries none. `_row_to_dict()`
  re-derives `targets`/`action_type` from `operations` on every read.
  `_prepare_execution()`
  fails early with “guard MCP not registered” when the project config lacks
  `perun-guard`, probes the guard server for `guard_write_file`, re-checks the
  typed pre-image and approval drift, and runs use the
  running OpenCode service (`standalone=False`) so the project's MCP servers are
  loaded. `_build_execution_prompt()` lists each changeset operation with its
  matching guard tool and names the prefixed `perun-guard_guard_*` tools
  (including `guard_delete_file`); it instructs the model not to use the `skill`
  tool or to give up after an “Unable to load skill …” error. Local completion
  compares the before/after `fs_audit.target_digests()` content hashes per target:
  an identical write is a real `NO TARGET CHANGES`, and a content change with a
  restored mtime is still detected.
  External execution claims are room/sender-bound and target-scoped, and expire
  after one hour by default (`external_execution_claim_ttl`, clamped to
  `[1 s, APPROVED_TTL_SECONDS]`); `claimed` proposals are returned
  to `approved` by revoke or by the expiration sweep. `executed_by` records the
  actor that attempted/applied the change (`perun` for local runs, the package
  approver for external handoffs), is cleared on revoke/expiry, and must be read
  with `status`.
  **Package handoff:** `upload_external_package()` validates and *stages* the
  archive (`package_state='pending'`, digest, manifest, preview, 24 h window),
  returning `package_pending` instead of writing; uploads are serialized per
  proposal and a second upload is refused while a package is pending (reject or
  let it expire first). `approve_external_package()`
  enforces the second-approval rules (operator, rw trusted peer/owner, or
  `policy_auto_approve`; never the requester/executor). A derived manifest that
  contains a `delete` operation is operator-only: peer/room-owner approval is
  refused, so the human applies it from the dashboard (or the explicit policy
  path). It then CAS-moves
  `claimed → executing` with both expiry windows, and calls
  `package_handoff.apply_operations()`. `reject_external_package()` marks the
  package rejected and keeps the claim. `complete_external_execution()` is now a
  staging-only alias. `expire_stale()` rejects an unapproved staged package and
  discards its archive. A missing/empty stored manifest fails closed at apply,
  and a peer/owner approval of a manifest-less package is refused. Targets
  are de-duplicated and must be strings; the typed postcondition for every
  target is checked before a run is recorded `executed`.
* `auto_approve_and_execute()` — when a project's **policy auto-approve**
  (`shared.policy_auto_approve`) is enabled, approves a freshly-created pending
  proposal and starts its headless run immediately. The recorded approver is
  always the ``auto`` autonomous policy identity. A paused project
  (`projects.work_paused`) leaves the proposal pending instead. Accepts
  ``on_started`` and ``on_complete`` callbacks so callers can post lifecycle
  notices to the bound project chat.
* `_pick_auto_approver()` — returns the ``auto`` policy identity; policy
  auto-approval is a system decision, not a peer review.
* `_humanize_result()` — shortens run-result JSON errors for chat State Digests
  without echoing upstream response bodies.
* `retry()` — clones a terminal proposal into a fresh pending proposal owned by
  the room owner, preserving intent/targets/details and tagging ``retry_of``.
* `delete()` — removes a non-executing proposal and logs the action to project
  activity.
* REST endpoints in `perun/server.py` manage proposals (list, create, approve,
  reject, `approve-and-execute` returning `202`, `execute`, `claim`,
  `revoke-claim`, retry, delete), post lifecycle notices
  (started/rejected/completed/failed) to the bound project chat, and apply
  shared-project manifest fields from the wizard; `execute` starts an
  already-approved proposal (the atomic claim happens inside `start_execution`).
  `perun/projects.py` keeps `opencode.json` in sync to register/remove the
  `perun-guard` MCP server.
* Tables: `project_chats`, `action_proposals`, and `pending_room_deletions` in
  `perun/db.py`.

### `perun/server.py`
FastAPI app + SSE + static dashboard.
* Globals: `SETTINGS`, `ORCH`, `PERUNCHAT_BRIDGE`, `app`, `STARTED_AT`,
  `_SSE_HEADERS`, `MAX_INSTRUCTION_FILENAME`.
* Guard: `_origin_guard` middleware + `_hostname()`, `_host_allowed()`,
  `_origin_parts()`, `_origin_ok()` — anti-CSRF / anti-DNS-rebinding (Origin
  scheme + effective port must match), applied to `/api/*` only. A **token
  middleware** then requires `X-Perun-Token`/`Authorization: Bearer` on every
  state-changing `/api/*` method (`_API_SAFE_METHODS` = GET/HEAD/OPTIONS), compared
  with `hmac.compare_digest`; order is Host → Origin → token. All responses receive
  baseline security headers (CSP, X-Frame-Options, etc.).
* Helpers: `_project_or_404()`, `_resolve_project()` (404 on an unknown non-empty
  slug), `_control_project()`, `_control_slug()`, `_ok()`, `_sse()`,
  `_max_activity_id()`, `_new_activity()`, `_str_field()` (wrong JSON types → 400),
  `_clamp()`, `_normalize_instruction_filename()`, `_project_instruction_path()`,
  `_normalize_agent_models()` (validate/merge per-agent `agent_models` from the
  project Config tab), `_ps_quote()`/`_posix_quote()`/`_cmd_quote()`, `_terminal_command()`
  (server-side command construction), `_dashboard_index()` (injects
  `window.PERUN_TOKEN` into `index.html` and rewrites `?v=` asset queries to the
  running version), `_DashboardStaticFiles` (revalidation headers for
  JS/CSS/HTML), `_post_proposal_started()`,
  `_post_proposal_rejected()`, `_post_proposal_digest()` (best-effort lifecycle
  notices to the bound project chat, redacted before leaving the process).
* `api_get_proposal_by_id()` — the chat's global proposal lookup
  (`GET /api/proposals/{id}`); mirrors the per-project list's
  approval-token/snapshot redaction and returns the owning project's slug/name.
  A hidden project's proposal is 404 unless `config.is_owner_workspace()`.
* Local AI: `api_local_ai()` (`GET /api/local-ai`: runtime/model status,
  installed models, download policy, governor settings and last pass),
  `api_local_ai_prepare()` (`POST /api/local-ai/prepare`),
  `api_local_ai_job()` / `api_local_ai_cancel()`, `api_local_ai_remove()` and
  `api_local_ai_test()`. Settings changes go through `PATCH /api/settings`, which
  also writes or removes OpenCode's `small_model` through the backed-up config
  writer.
* VS Code integration: `api_vscode_status()` (includes the real VSIX path and
  install command when present), `api_vscode_link()`, `api_vscode_embed_ticket()`
  (one-shot framing ticket for the companion webview),
  `api_vscode_unlink()`, `api_vscode_open()`, `api_vscode_ticket()` (single-use
  ticket bound to a workspace), `api_vscode_ws()` (WebSocket at
  `/api/vscode/ws`, ticket in the query, fixed message schema),
  `api_vscode_open_run()` (Mode B terminal request). Stop
  and Focus try `vscode_bridge.BRIDGE` before the OS terminal fallbacks.
* Endpoint groups: health (`/api/health` — includes the `control` slug — and the
  structured `/api/models`), PerunChat (`/api/perunchat/status`,
  `POST /api/perunchat/register` — self-serve key mint/rotate through the gateway
  (server-to-server, serialized by `_PC_PROVISION_LOCK`, endpoint restricted to
  `ws://`/`wss://` URLs without embedded credentials on the public gateway,
  loopback/private addresses and the configured host),
  stored encrypted and never echoed; a locked key still counts as configured;
  `/api/perunchat/key`
  kept for loopback reveal, and loopback-only `POST /api/perunchat/ws-ticket`
  which proxies a 30 s single-use WebSocket ticket), providers (`/api/providers…` — read-only
  `opencode auth` status + logout), agents/skills/tools (`/api/agents?project=…`
  — project-scoped so project-local rosters appear; `?surface=` applies the picker policy (project rules by default, `control`/`perunchat`/`docs`/`all` opt in); `/api/skills` (every source, with `source`/`permission`/`advertised` and `archivable`/`archive_note`, plus `warnings` — for a config that could not be parsed, and for an unregistered `?project=`, which falls back to the global inventory and says so), `/api/skills/{id}` (one skill's body, front matter stripped by `_skill_body()` so a body starting with a rule survives and a CRLF manifest is handled, and a stable, sorted sample of at most ten
  neighbour files, readable only for a path discovery already returned; a flat
  skill gets none, and a partial sample says so), `POST /api/skills` (create a new
  skill: the manifest OpenCode reads, written under a new id directory in the
  project's or the global skills directory through
  `skill_create`; a refusal carries `{reason, message}` so the form can point at
  the field that is wrong), `POST /api/skills/{id}/permission`
  (block or unblock in the global config or this project's, through
  `skill_permissions`), `POST /api/skills/{id}/archive|restore` (move a skill out
  of every scanned path and back again, through `skill_archive`; the result names
  the `scope` it changed and `_log_config_change()` files a global change on the
  machine-wide feed even when the click came from a project page),
  `POST /api/tools/{action}/permission` (block or unblock a built-in tool by the
  permission action that gates it), `/api/tools`),
  the agent catalogue (`/api/agent-catalog/status|available|installed|preflight|team`
  and `POST /api/agent-catalog/{install,adopt,accept,forget,remove,promote,backup,limit,assign,unassign}`
  — `install` writes the pinned snapshot into the global or a project agent dir;
  `remove` takes `path`/`paths`/`division` and keeps a backup; `limit` sets the
  per-machine ceiling; the rest is custody),
  terminals (`/api/terminals`), MCP servers (`/api/mcp/servers…` — config
  snapshot + live probe), search (`/api/search/*` — grep, ast-grep, global,
  unified), projects
  (`/api/projects…` - hidden rows (the control plane) only in the owner's
  workspace (`config.is_owner_workspace()`); incl. the creation wizard, `/api/projects/{slug}/instructions`
  (legacy inline or project-local Markdown file), `/api/projects/{slug}/instruction-files`
  (multi-file project-local instructions with CRUD + toggle), `/api/projects/{slug}/manifest…`,
  `/api/projects/{slug}/git…`,
  `/api/projects/{slug}/tasks…`, shared-project proposals
  (`/api/projects/{slug}/proposals…` incl. `claim`/`revoke-claim` for external
  execution handoff and `cancel` for withdrawing an approved-but-unclaimed
  proposal; the list endpoint omits approval tokens/snapshots), a global
  `GET /api/proposals/{id}` (chat references resolve a proposal without knowing
  its project; tokens/snapshots stay server-side), declared checks
  (`GET`/`POST /api/projects/{slug}/checks`, `DELETE .../{name}`,
  `POST .../{name}/run` capped at the MCP timeout, `GET .../{name}/history`),
  routing
  (`/api/routing/decisions` summary + panel rows, `POST
  /api/routing/decisions/{id}/misroute`), the operator inbox
  (`/api/attention` list, `/{id}`, `/{id}/reply`, `/{id}/choose`,
  `/{id}/delivery` for ⚡, `DELETE` to cancel, `/outbox` + `/outbox/{id}/retry` for queued room replies;
  `/api/telegram/jobs` + `/api/telegram/jobs/{id}/retry` for the dead-lettered
  update queue), `DELETE /api/sessions/{pk}`; `DELETE` refuses
  the control project),
  filesystem (`/api/fs/list`, `/api/fs/mkdir`), discovery (`/api/discover…`), runs
  (`/api/runs…`, `/api/runs/active`, `/api/runs/tui`, `/api/runs/{uid}/finish`,
  `/api/runs/{uid}/kill`, `/api/runs/{uid}/terminal/focus` (raise the tracked
  TUI window; marker-verified),
  `/api/runs/{uid}/stream` (404 for an unknown run), `/api/stream`; `POST /api/runs`
  defaults to the orchestrator; `/api/runs/active` is declared **before**
  `/api/runs/{run_uid}`), run-in-terminal (`/api/run-in-terminal` — command
  built server-side from structured fields), memory
  (`/api/memory/*`, including `POST /api/memory/reembed` for on-demand embedding
  repair; a background thread also repairs missing/stale embeddings at startup),
  activity (`/api/activity`), settings (`/api/settings` — GET
  never echoes `telegram_token` or the pairing code), global instruction files
  (`/api/instructions/*`),
  telegram (`/api/telegram/*`: `status` reports
  `token_source`/`chats_source`/`bridge_task` and (loopback only) `pair_code`,
  `bot` verifies a new token with
  `getMe` before saving, `bot/change-password` re-encrypts a stored token,
  `bridge/restart` restarts the in-process bridge or the
  optional logon task, `unlock` decrypts an encrypted token and starts/reloads
  the bridge, `send`),
  perunchat (`/api/perunchat/*`: `status` reports configuration plus the resolved
  `agent_id`, `key` reveals the API key to loopback only, `register` mints or
  rotates the key through the gateway (stored encrypted, never echoed; a locked
  key still counts as configured),
  `bridge/status` reports the autonomous bridge state, social endpoints proxy to
  the PerunChat gateway, `trusted` is the local trust list, `rooms` proxies the
  gateway's `/api/v1/rooms` room discovery (active/joined/well-known public
  rooms) that feeds the dashboard auto-join picker; the dashboard opens a direct
  WebSocket to the gateway).
* Lifecycle: `POST /api/shutdown` signals uvicorn to exit gracefully; guarded by
  the same token middleware.
* `_sync_manifest()` (module-level alias of `projects.sync_manifest`), `serve()`
  (uvicorn launcher).

### `perun/__main__.py`
CLI. `cmd_serve`, `cmd_open` (`open [--port] [--wait] [--no-browser]` — wait for
`/api/health`, then open the dashboard; exit 1 and open nothing when it never
answers, exit 2 when readiness cannot be checked at all because `httpx` is
missing, which the launcher must not read as "nothing is there"), `cmd_stop`, `cmd_restart`, `cmd_bridge`, `cmd_discover`,
`cmd_projects`, `cmd_add`,
`cmd_project_roots` (`project-roots --list/--add/--remove` — cross-project
root registry, see `project_roots.py`),
`cmd_status` (also reports `bridge_task` via `installer.bridge_task_status()`),
`cmd_remember`, `cmd_recall`, `cmd_index`, `cmd_run`, `cmd_import_legacy`,
`cmd_encrypt_config`, `cmd_global_instructions` (list / set / `--clear` the
global Markdown instruction files), `cmd_install`, `cmd_backfill_docs`, `cmd_validate_docs`, `cmd_refresh_deps`, `cmd_docs_audit`
(`--machine` / `--skip-deps` / `--skip-global` / `--skip-task` / `--task`
delegate to `installer.machine_install()`; `backfill-docs [slug] [--all]`
creates missing scaffold docs/manifest; `validate-docs [slug] [--all]` checks
for stale docs/anchors; `refresh-deps [slug] [--all]` parses dependencies into
memory facts; `docs audit [slug] [--all]` checks CODEMAP file/identifier/version
traceability),
`cmd_context` (**`perun context list|get|search|sync|map|index|verify|stats|dedupe`** —
the Context layer), `cmd_secret` (**`perun secret list|get|set|delete|password|status`**),
`cmd_memory_list` / `cmd_memory_stats` / `cmd_memory_repair`
(**`perun memory stats|list|repair`**), `cmd_forget` (`perun forget <fact_id>`),
`cmd_supersede` (`perun supersede <fact_id> <text>`), `cmd_checks`
(**`perun checks list|add|remove|run|history`** — operator-declared verification,
`checks.py`), `cmd_agent_catalog` (`perun agent-catalog …` — roster custody:
status, available, installed, install, adopt, preflight, backup, accept, forget,
remove, promote, team, limit; `agent_catalog.py`), `cmd_dependencies` (`perun
dependencies <slug> [--impact]`, `registry.analyze_impact()`) and
`cmd_deploy_plan` (`perun deploy-plan <slug> [--changed …] [--include-auto]`,
`registry.get_deploy_plan()`),
`cmd_update` (**`perun update check|status|apply|dismiss`** - check GitHub releases and self-update Perun from the CLI or dashboard), `cmd_mcp`, `cmd_proposals_mcp` (`perun proposals-mcp` - the `perun-proposals` stdio server), `cmd_mcp_health` (**`perun mcp-health [--all | --directory DIR] [--server NAME] [--fix] [--selftest] [--json]`** - diagnose and repair the Perun MCP connection, one per location), `build_parser()`, `main()`.
* `_is_owner()` (best-effort owner check: always true on Windows, UID-checked on
  Unix), `_resolve_project_targets()` (owner-level `--all` includes hidden
  projects), `_context_project_id()` (slug/path → project id; the cwd's project by
  default), `_context_targets()`, `_context_sync_projects()` (indexes each
  project's `AGENTS.md` as `<slug>.agents.full` and its `.perun/context/*.md`
  as `<slug>.context.<name>` — the retained original is a **snapshot** and is
  never overwritten once a context map pins it), `_context_map()` (show or draft
  the losslessness map), `_context_verify()` (kernel drift, instructions
  pointer drift, handbook coverage, `memory:`-bound anchors, `kind: secret`
  anchors, and the **losslessness check**), `_context_stats()` (AGENTS.md
  sizes, instruction files, MCP schema size, skill frontmatter, computed
  per-session token floor, duplicated `##`/`###` sections, and budget
  warnings), `_context_dedupe_agents()` (removes byte-identical duplicate
  `###` blocks from a project's `AGENTS.md`), `_context_instruction_files()`
  (ledger of every `instructions[]` file, with path escaping protection),
  `_skill_frontmatter_stats()`, `_split_sections()`, `_split_subsections()`.
* `_start_bridge_thread()` with process-lifetime `_BRIDGE_LOCK` / `_BRIDGE_THREAD`
  / `_IN_PROCESS_BRIDGE` — the `serve --bridge` path starts the bridge at most once
  per *machine* and keeps the single-instance mutex alive for the whole process.
  `reload_in_process_bridge()` updates the token of a running in-process bridge
  so token/password changes take effect without closing the dashboard.
  `start_or_reload_in_process_bridge()` is used by the unlock flow to start the
  bridge when it was not started due to a missing password.
* `cmd_mcp_health` / `_check_mcp_location` / `_await_materialized` /
  `_mcp_location_healthy` / `_mcp_state_label` / `_print_mcp_health_all` - the
  MCP health surface. `--directory` names a path that must exist (a path the
  service cannot open answers 404, which would read as a broken endpoint);
  `--all` visits every service location plus every registered project, because
  the client keeps one connection per directory. `_check_mcp_location` settles a
  transient `pending` and, with `--fix`, disconnects then reconnects a non-
  connected server. `_await_materialized` waits only for a location the service
  did **not** know before the read — the read is what materializes it, and the
  connect is asynchronous (absent at t+0, `pending` at t+2 s, `connected` at
  t+4 s); a known location is judged immediately, and one the service never takes
  is `not_confirmed`. The command exits 0 only when every location was verified,
  and prints a remedy for every verdict that is not `ok`.

### `perun/release_notes.py`
Changelog notes for the running version, shown on the self-update page.
`parse_changelog()` turns `## vX.Y.Z` sections into `{version, date, body}`;
`build_bundled()` is what `tools/release.py` writes to `perun/release_notes.json`
(the Windows installer excludes `docs/`); `for_version()` prefers the bundle, then
a checkout's `docs/CHANGELOG.md`, and otherwise reports `source: "unavailable"`
with an empty body rather than inventing notes. `GET /api/update/notes` serves it.

### `perun/updater.py`
Self-update machinery. `check()` queries the GitHub releases API and caches the
answer; `install_mode()` decides whether this copy is a **git checkout**
(`git pull --ff-only`), a **Windows installer** (download and run
the Windows installer executable), or unsupported. `apply()` prepares the update while the
server is live (download + verify, or `git fetch`), then hands over to a
detached `perun update runner` process that waits for the server to exit,
applies the update, restarts Perun and polls `/api/health` until the new
version answers. State is persisted in a runtime file under PERUN_HOME so the
dashboard can stream progress across restarts. Installer downloads verify the
release's published SHA-256 checksum when present, old downloads are
cleaned up automatically, and server shutdown uses `should_exit` then SIGINT
before a final force-exit fallback.
* `_apply_installer()` runs the Inno Setup installer with
  `/CLOSEAPPLICATIONS /FORCECLOSEAPPLICATIONS /NORESTARTAPPLICATIONS` and waits
  for any already-running installer mutex before starting. On failure it includes
  the last 2,000 characters of the installer log in the error message.
* `_launch_installer()` elevates through `_run_as_admin()` (ShellExecuteEx with
  the `runas` verb) when Perun is not itself elevated: the release installer is
  admin-only, so starting it with CreateProcess from a user-level process fails
  with WinError 740 and no UAC prompt is shown. `_elevation_error()` turns the
  Win32 code into a retryable message (dismissed prompt, missing installer) and
  `install_mode()` reports `requires_admin` / `elevated` so the dashboard can
  warn first; no restart as administrator is required.

### `perun/integrations/install_global.py`
Idempotent, additive global install into `~/.config/opencode` (honours
`XDG_CONFIG_HOME` and `OPENCODE_CONFIG`).
* `config_dir()`, `opencode_json()`, `perun_dir()`, `instructions_target()`,
  `agents_target()`, `plugin_dir()` (the `packages/opencode-perun` copy the app
  loads, the same path in a checkout and an install), `plugin_entry()` (that path
  for `plugins[]`: absolute, forward slashes, because OpenCode resolves a relative
  entry against the config dir), `_same_plugin()` (whole-path, case-insensitive
  comparison, so an `opencode-perunary` entry is never mistaken for this one).
* `AGENTS_BEGIN`, `AGENTS_END`, `INSTRUCTIONS_FILE`, `AGENTS_FILE`, `MCP_NAME`,
  `PERUN_SUBDIR`, `PLUGIN_PACKAGE`, `PLUGIN_SUBDIR` — the managed block markers and
  install names.
* `_INSTRUCTIONS_POINTER` — the thin pointer written to `perun/INSTRUCTIONS.md`
  so OpenCode's `instructions[]` array no longer duplicates the full kernel.
* `kernel_text()` — renders the **context kernel** from
  `perun/integrations/templates/INSTRUCTIONS.md` (with `{{KEY_TABLE}}` filled
  by `handbook.render_key_table()`); `_managed_block()`, `_strip_block()`,
  `_sync_agents_block()` (rewrites only the managed block, preserving
  everything the user wrote around it), `_sync_instructions_file()` (writes the
  thin `perun/INSTRUCTIONS.md` pointer idempotently).
* `_read_json()` (JSONC-tolerant; raises `ConfigParseError` rather than silently
  discarding an unparseable config), `_write_json()`, `_backup()` (uniquely named
  within a second), `_python_cmd()`, `_relative_to_config()`, `ConfigParseError`.
* `install()`, `uninstall()`, `status()`. The Perun MCP entry pins
  `environment.PERUN_HOME`, and `opencode.json` is rewritten (with a backup) only
  when its content actually changes. The entry is written in the shape the
  installed CLI understands (`mcp.servers.perun` on V2, flat `mcp.perun` on V1)
  through `mcp_servers.mcp_style()` / `entry_for_style()` / `set_server_entries()`,
  so a flat entry is migrated once; `uninstall()` and `status()` read either
  shape via `mcp_servers.server_entries()`. `install()` also writes the
  `plugins[]` entry (`plugin_entry()`), which is what makes the app load Perun's
  window half; it is registration, not approval — the app's own `plugin_trust`
  row stays the operator's click, `uninstall()` removes exactly that one entry,
  and a `plugins` value that is not a list is left untouched with a warning.
  `install()` also calls `handbook.ensure_indexed()` so the reference material is
  retrievable immediately. `status()` reports `plugin: {path, present,
  registered}`.
* Templates under `perun/integrations/templates/`:
  * `INSTRUCTIONS.md` — the **kernel template** (the always-on global block).
  * `command_perun-projects.md`, `command_perun-ask.md`, `command_logwork.md`,
    `command_update-docs.md` — the global slash commands.
  * `handbook/` — the reference docs behind the handbook keys:
    `handbook.tools` (generated at run time, **not** tracked on disk),
    `handbook.search`, `handbook.memory`, `handbook.commands`,
    `handbook.cross-project`, `handbook.sessions`, `handbook.onboarding`,
    `handbook.secrets`, and `handbook.global` (**the complete previous global
    guide, verbatim**).
* `perun/instructions/` (package data, not templates) — `perunchat_chat.md`,
  the strict PerunChat bridge persona embedded into the installed `perunchat`
  agent by `perunchat_bridge._ensure_opencode_agent()`.

### `perun/installer.py`
Machine-level installation (`python -m perun install --machine`) — the part of
setup that belongs to the *machine* rather than to a user's OpenCode config.
* Constants: `TASK_NAME` (`"PerunBridge"`), `MIN_PYTHON`, `TASK_DESCRIPTION`,
  `is_windows()` (patchable, so the Windows-only paths stay testable anywhere).
* Prerequisites: `python_version_ok()`, `pip_available()`, `which_version()`,
  `ollama_status()`, `check_prerequisites()`.
* Dependencies: `requirements_file()`, `pip_install()`.
* Bridge task: `_python_exe()` (honours `PERUN_PYTHON`), `_task_user()`,
  `bridge_task_xml()`, `_run_schtasks()`, `_decode_console()`,
  `bridge_task_exists()`, `bridge_task_status()`, `register_bridge_task()`
  (opt-in via `--task`), `remove_bridge_task()`, `restart_bridge_task()` (how a
  new Telegram bot takes effect: `schtasks /End` then `/Run`, touching only the
  task's own process).
* Orchestration: `machine_install()` (removes any existing task by default),
  `uninstall_machine()`.
* VS Code companion: `VSIX_NAME`, `VSIX_ID` (`perun.perun-overseer`),
  `VSIX_RELEASE_URL`, `_vsix_manifest()` (reads and validates the packaged
  extension manifest), `_code_command()` (the `.cmd`-safe command line),
  `code_cli()`, `vsix_path()`, `vsix_version()`,
  `installed_extension_version()`, `fetch_vsix()` (latest release asset, 5 MB
  cap, identity check), `is_elevated()` and `install_vscode_extension()` —
  per-user install, no-op when that version is installed (unless `--force`),
  skipped when VS Code is absent, when the process is elevated, or when there is
  no VSIX and the download fails (`--skip-vscode` / `--no-vscode-download`
  disable it). A `.cmd` shim on Windows runs through the command interpreter
  with an explicit extra quote layer, so paths with spaces survive.
* `_creationflags()` — `CREATE_NO_WINDOW` on Windows for `which_version`,
  `pip_install`, and `schtasks` calls so install/repair never flashes a console.

---

## MCP server

### `mcp/perun_mcp.py`
stdio MCP server (`perun`). The import path touches no database: the schema
reconcile, control registration and handbook indexing all run from `main()` on a
daemon thread (`_prepare_in_background`), so nothing sits in front of the
handshake — the client abandons a connect after 60 s, indexing embeds with a
180 s timeout, and every SQLite statement waits up to the 30 s busy timeout. A
brand-new home is the exception: `db.init_db()` runs synchronously because there
is no schema and no lock to wait for. The schema reconcile retries
(`_SCHEMA_ATTEMPTS`) so a transient write lock does not leave the process on an
old schema, and both the import cost and the schema cost are written to the Perun
home's startup record (`perun/mcp_health.py`) **from the thread**, never before
`mcp.run()`. Both writes carry this process's `pid`/`total_seconds`, so a record
left by a concurrent location's server is replaced rather than merged into. FastMCP's
banner and PyPI version check are disabled
(`mcp.run(show_banner=False)`, `FASTMCP_CHECK_FOR_UPDATES=off`).
`perun_context` ensures the index lazily for a cold first call. 37 tools:
`perun_list_projects`,
`perun_project_info`, `perun_create_project`, `perun_update_project`
(also accepts `agent_models` as a JSON string),
`perun_delete_project`, `perun_discover`, `perun_memory_search`,
`perun_memory_store`, `perun_memory_forget`, `perun_memory_supersede`,
`perunchat_room_memory`, `perun_docs_index`,
`perun_get_instructions`, `perun_set_instructions`,
`perun_list_instruction_files`, `perun_grep`, `perun_ast_grep`,
`perun_global_grep`, `perun_global_ast_grep`, `perun_unified_search`,
`perun_file_exists`, `perun_list_directory`, `perun_read_file`,
`perun_get_manifest`, `perun_set_manifest`, `perun_list_checks`,
`perun_run_check` (**run one operator-declared check by name; never a
command**), `perun_verify_proposal` (**run an executed proposal's approved
script after the operator confirms the command + sha256**),
`perun_start_session`,
`perun_ask`, `perun_run_status`, `perun_usage` (**what this session spent, read
from the session row: tokens, cache reads, dollars, and the roll-up - so the agent
never has to guess at an endpoint**), `perun_telegram_send`,
`perun_ask_operator` (**ask the human and return their answer into this
session**), `perun_await_operator` (**wait again on an already-asked question**),
`perun_attention_list`,
`perun_context` (**retrieve context docs — a key, or the context for a task**),
`perun_secret` (**read/write a named secret in the encrypted store**).
* `_resolve_project()` — explicit slug/path, else the closest registered ancestor
  of the caller's cwd (hidden projects included). A **hidden** project (the
  control plane `perun`) is visible only from a cwd inside its own checkout
  (`_cwd_within()`/`_visible()`); a slug lookup from another directory resolves to
  nothing, and `perun_memory_store` reports "No accessible project" instead of
  silently storing a global fact.
* `_project_line()`, `_validate_projects_list()`,
  `_normalize_project_instruction_filename()`, `_project_instruction_file_path()`,
  `_safe_int()`, `_mcp_orchestrator()`, `main()`.
* Filesystem helpers: `_allowed_filesystem_roots()`,
  `_is_path_within_allowed_roots()`, `_validate_readable_path()`,
  `_validate_directory_path()` — scope read access to registered project paths,
  the Perun home/config trees, and the Perun runtime source tree.
* Calls `control.ensure()` at import time so the orchestrator always exists, and
  `handbook.ensure_indexed()` so the reference material is retrievable from the
  first call.

---

## Web dashboard `web/`

* `web/index.html` — app shell (sidebar, topbar, storm meter, `#perun-fx` FX
  canvas, `#perun-sigil` brand mark, view container, modal/toast roots, hidden
  `#model-root` datalist host).
* `web/css/perun.css` — design tokens & components (gold/dark theme), including
  wizard, folder-browser, structured-editor, manifest, `modelSelect`, chat, and
  the storm/FX styles (sigil eyes, storm meter, `.is-awake` / `.is-working`,
  `.card-pip`, `.perun-flash`), with a `prefers-reduced-motion` guard. Two rules
  exist because a class that sets `display` outranks the browser's `[hidden]`
  (`.btn[hidden]`), and because the composer's controls must not squeeze the
  textarea on a narrow window (a `max-width: 640px` block that wraps it onto its
  own line).
* `web/js/prompt_chain.js` — `buildPromptChain()` (Agent Console prompt/task
  composition, unit-testable) and `buildCoroutinePrompt()` (the same idea for a
  headless coroutine: the extra prompt first, then structured `[Task: …]` blocks;
  skill tasks are not emitted as TUI slash commands).
* `web/js/session_pick.js` — pure session-choice rules, loaded before
  `perun.js`: `isResumeCandidate(session)` (`tui !== false`; unknown/legacy is
  resumable), `latestResumeCandidate(sessions)` (the newest chat), and
  `originLabel(session)` (`TUI chat` / `headless run` / empty). Keeps the card's
  fast Run off machine-created sessions; the caret picker still offers them.
* The Shared tab (`sharedProjectCard` in `perun.js`) exposes a **Pause work**
  control (`POST /api/projects/{slug}/work`) and a `paused` badge on the project
  card; the state is the durable `projects.work_paused` flag.
* `web/js/orchestrator_chat.js` — the orchestrator chat's thread model and
  renderer, kept out of `perun.js` so `node --test` can cover the decisions:
  `emptyThread()`, `addUser()`, `retarget()` (a prompt rendered before the server
  named its run), `applyEvent(thread, ev)` (a counted delta is applied exactly
  once by its per-message `n`, so a replayed stream — the bus re-sends history to a
  reconnecting subscriber — never doubles the text and a pruned history starts at
  a higher `n`; an uncounted delta falls back to the `open` connection boundary; a
  complete part replaces by `part.id` — the session runner sends deltas, the CLI
  fallback sends complete parts, and a renderer that assumes one is wrong for the
  other), `streamKey()`
  (that keying rule), `fromRuns()` (history rebuilt from `GET /api/runs` rows),
  `rowNote()` / `endFromRow()` (the honest mapping from a run row, used both when
  rebuilding history and when the stream is gone and the row is the only
  evidence), `groupSessions()` (runs → selectable sessions by `session_pk`, newest
  first; each keeps `title`, the whole first prompt, because the picker re-fits it to
  the control's real width) with `historyLabel(prompt, {maxWidth, measure})` and
  `fitToWidth()` (the picker's title: whitespace collapsed, then trimmed to the width
  the browser reports for the control's own font — via `canvas.measureText` — on a word
  boundary with a real ellipsis; 44 capital W's are not 44 i's, and without a measurer
  it falls back to a 44-character cap. A native `<select>` clips at its own width with
  no ellipsis, so an untrimmed prompt read as a mid-word slice),
  `historyOptionText(group, opts)` (title plus " · N", with the suffix inside the
  measured budget because the browser paints it in the same box),
  `statusView(status, turn)` (the honest mapping: `cancelled` → *stopped
  by you*, `interrupted` → *outcome unknown*, `timeout` → *stopped (timeout)*,
  `failed`/`provider_error` → *failed*; never "done"), `dictationNote(info)` (the one line above the composer when
  `/api/health` reports an installed Hex, and `''` - no element, no advice - when
  it does not), `dictateLabel(recording)` and `dictationNext(state, action, res,
  info)` (the Dictate button's whole state after one answer, so the paths that are
  awkward to click through - a Hex that is closed, one that dies mid-recording - are
  testable), `questionView(input)` (any tool call whose arguments parse as a question -
  a header, the question and its options; the *shape* decides, not the tool's name, so
  OpenCode's `question`/`ask_user` and Perun's `perun_ask_operator` all render; `null`
  leaves the raw arguments), and `mount(host, opts)`
  (DOM, pinned-to-bottom scroll, Stop, renders coalesced to one per animation
  frame). Exposed as `window.PerunOrchestratorChat` and as a CommonJS module.
* `web/js/chat_core.js` — pure dashboard-chat decisions, moved out of
  `perun.js` so `node --test` can cover them: `shouldRender(existing, msg,
  joinedRoom)` (room filter, id dedupe, identity dedupe of replayed frames),
  `shouldSend(lastText, lastAt, text, now, windowMs)` (double Enter/click
  guard), `proposalIds(text)` (the `prop_…` ids named in a message, unique and in
  first-seen order, used to render actionable chips), `proposalActions(status)`
  (the management actions the peek offers for a state), `stamp(iso, now)` (the time
  alone for today's messages, the date *and* the time for older ones - a room open
  for days showed every message as "3:12:00 AM", so two days looked simultaneous),
  `contextPressure(tokens, threshold)` (the chat's context line: the measured token
  count, the governor's threshold, and the wording of the compaction offer - no
  percentage of a window Perun does not know), and `payloadKey(payload)`
  (a stable identity for string/object frames, so object payloads dedupe
  correctly instead of collapsing as `[object Object]`). Exposed as
  `window.ChatCore` and as a CommonJS module.
* `web/js/coroutine_schedule.js` - pure coroutine UI logic, unit-tested by
  `web/js/coroutine_schedule.test.js` with `node --test`: `humanTrigger()`,
  `cronHuman()`, `intervalHuman()`,
  `presetCron()`, `quickTrigger()` (quick-create daily/once payload),
  `triggerSentence()`, `modeHuman()`, and `validateStep()` for the wizard.
  Exposed as `window.CoroutineSchedule`.
* `web/js/skills_view.js` - the Skills & Tools page's presentation rules, moved
  out of `perun.js` so `node --test` can cover them: `sourceBadge()` labels
  where a skill or tool came from (project, config, compat, global, built-in,
  archived, catalog), `availability()` names the exact reason a skill does or
  does not reach the model (archived, blocked by a permission rule, hidden by
  the autoinvoke frontmatter, no description, or an HTTP catalog that cannot be
  enumerated), `selectable()` is what a task picker may offer, `groupBySource()`
  and `summarise()` order and count the inventory, `optionLabel()` shows the id
  before the display name, and `locationText()` explains a row with no file.
  `permissionScopes()` normalises the per-scope decision the service reports, so
  `availability()` can say **blocked globally** or **blocked here** and name the
  config file, and `overrideBadge()` / `toolOverrideBadge()` mark a skill or a tool
  blocked globally but allowed by this project instead of leaving it looking
  normal. `showSourceBadge()` drops the source pill when the state pill already
  says the same word (an archived row said "archived" twice, with the group
  heading a third time, and the pills squeezed the id). `archiveAction()` follows
  the service's `archivable` flag (never "has a
  path"), so a row that can only be refused shows no button, and its confirmation
  says when the skill is machine-wide. `permissionNotice()`
  surfaces the local-only warning for a config git ignores (only when the write
  actually changed something). The create form's rules live here too:
  `skillIdProblem()` and `descriptionProblem()` are the same refusals the service
  makes, checked before a round trip, `newSkillRequest()` collapses a description
  exactly as the service stores it, and `createNotice()` repeats the local-only
  warning for a skill written into an ignored folder.
* `web/js/agents_view.js` - the Agents page's pure rules, moved out of `perun.js`
  so `node --test` can cover them. The roster used to be a 260 px scroll box inside
  Settings with a division filter and no search, which is unusable at a few hundred
  agents. `rosterMatches(row, query)` is the search: case-insensitive over the id,
  the division, the mode and every assignment - the fields the row actually draws,
  so a hit is never invisible - and several words must all match in any order.
  `filterRoster(rows, {query, division, primaryOnly})` combines the three filters in
  one place, so the count line and the list cannot disagree, and it never mutates the
  rows. `groupRoster(rows, labels)` groups by division alphabetically with the unknown
  bucket last, counting the rows passed in (an unfiltered `by_division` map would
  overstate a narrowed view); `divisionLabel(name)` turns a slug into a heading when
  the pinned index has no label for it. `isPrimary(row)` is the one definition of "may
  be the session agent" (`all` or `primary`), `assignmentText(row)` says global /
  project only / unassigned, `isEdited(row)` is the one "the bytes changed since
  install" test, `stateBadge(row)` marks an edited file (*amber*, never overwritten)
  or an untracked one (*blue*, adopt before anything else), and `emptyText(query,
  total)` distinguishes "no match for what you typed" from "nothing installed".
  `slotsBadge(slots)` turns the runtime's registration count into the budget badge,
  and exists because `Number(null)` is 0: a runtime that was never measured is an
  absence, not a measured zero, so the badge falls back to the file count instead of
  claiming "0 of 300 registered". All three badges (this page, Settings, the Config
  panel) go through it, because three hand-rolled copies of that rule is exactly how
  the false zero reached production twice. The panels call it through
  `agentSlotsBadge()` in `perun.js`, a guarded accessor that returns "N installed"
  when this module is missing or predates the method (`web/js/perun_guard.test.js`);
  the Agents page itself cannot work without the module, but the Settings pointer and
  the project Config tab must not blank because of it. `perun.js` keeps the DOM:
  `viewAgents()` renders, and only the list is rebuilt on a keystroke so the caret
  stays in the box.
* `web/js/card_controls.js` - the project card's run-control decision, moved out
  of `perun.js` so `node --test` can cover it: `runControlSpec(run)` returns
  **Run** for no run and **Stop** for any active run (a headless cancel, or closing
  the TUI terminal Perun opened via `/api/runs/{uid}/cancel`), plus
  `runControlAttr(run)`. `runMenuSpec(run)` is the idle card's caret: the main
  Run resumes the latest **TUI chat** (`session_pick.js` skips a session whose
  first run was headless), while the caret starts a new session or
  opens the existing-session picker (which labels headless runs). `focusControlSpec(run)` gates the Focus
  button to a tracked TUI run, and `visibleRuns(runs, projects)` drops runs whose
  project the dashboard may not list (the hidden control plane on an installed
  copy). `gridPlan(width, gap, count)` plans the project grid: the maximum fitting
  column count and one card width (310 px minimum, 520 px cap, at most one column
  per card); the pure planner is node-tested for zero/hidden grids, one/few
  cards, the cap and a bad gap.
  `perun.js` renders/syncs the button from it, so an active
  card can never offer a second launch - the regression when Stop was suppressed
  for standalone runs while Run stayed hardcoded. `perun.js` also serializes
  launches per project (`tuiLaunchInFlight`) and finishes the run row when the
  terminal launch fails, so a re-render or a second click cannot open two
  terminals or leave a phantom working card. Only a **definitive** server error
  finishes the row; a network-uncertain failure leaves it stopable because the
  terminal may have opened. Exposed as `window.CardControls`
  and as a CommonJS module.
* `web/js/vscode_launch.js` - the pure "can this project host the TUI in VS Code?"
  decision, kept out of `perun.js` so `node --test` can cover it. Before asking
  for a Mode B terminal the dashboard reads `/api/vscode/status?project=<slug>`,
  and a machine-wide client count is not enough: `shouldAttemptVscode(status,
  slug)` requires a client bound to *this* project, while `fallbackReason()`
  returns `untrusted` (a Restricted window never hosts a run), `disconnected`,
  or `unknown` (an older server that reports only the machine-wide count -
  attempt and let the caller fall back). Exposed as `window.VSCodeLaunch` and as
  a CommonJS module.
* `web/js/perun.js` — SPA: `api()`, `toast()`, `modal()`, `confirmDialog()`,
  `router()`, `renderMarkdown()`, `modelSelect()`, `agentSelect()`, `multiSelect()`,
  `terminalId()`,
  `buildCommand()`, `launchInTerminal()`, the `perunFx` canvas engine (`flash()`),
  presence (`presence`, `computePresence()`, `pipState()`, `applyCardStates()`,
  `refreshPresence()`, `updateStormMeter()`), and the view renderers (`viewDashboard`,
  `viewOrchestrator` (mounts `web/js/orchestrator_chat.js`; model/agent pickers
  PATCH the machine-wide orchestrator settings — the same fields as Settings →
  Orchestrator; history is the newest control-project session reopened on entry,
  switchable from `#orch-history`, whose options are `historyOptionText()` — re-fit
  after the view is in the document, when the control has a real width and inherited
  font to measure against; the header row shrinks and wraps, each label inside an
  `.orch-field` with its control so a wrap never separates them (not `.orch-tool`,
  which is the chat's tool-call card and clips its overflow — sharing it hid the
  model and agent drop-downs), and below 640 px each field takes its own line with the
  control shrinking to fit rather than overflowing a `body` that hides overflow; the picker queries
  `/api/runs?conversations=1`, so room turns, coroutine
  fires, TUI terminals and docs sessions are filtered out in SQL and `limit` counts
  conversations),
  `viewCoroutines`, `viewCoroutineDetail`, `openCoroutineWizard`,
  `openCoroutineQuickCreate`, `coroutineCard`, `coroutineCurrentCycle`,
  `viewProjects`, `projectWizard`, `browseFolder`, `viewProject`,
  `mountGit`, `mountManifest`, `manifestOverview`, `openManifestPath()`,
  `openManifestLink()`, `wireManifestLinks()`, `projectInstructionsForm`,
  `viewConsole`, `viewMemory`, `viewActivity`, `viewMcp`, `viewTelegram`, `mountTelegram`,
  `viewPerunChat`, `viewSettings`, `viewAttention`), `mountConsole()`, `streamRun()`,
  `streamOrchestrator()`, `openProposalPeek()` (the `prop_…` chip card: project,
  status, requester, intent, and one `create`/`edit`/`delete` chip per
  `operations` entry; legacy rows fall back to the derived `targets` list),
  the operator inbox (`viewAttention()` / `loadAttentionPanel()` — the dedicated
  "Needs you" page with reply, choice, ⚡ and dismiss actions; Settings links to
  it rather than mounting a second copy; `loadRoutingPanel()` — routing decisions),
  `projectConfigForm()` (project Config tab: name, description, Plan model,
  Build model, Default model, Agent override; saves `agent_models` merged with
  existing per-agent defaults),
  `promptForUnlockPassword()` (dashboard modal for encrypted Telegram tokens).
  The MCP Servers view (`mcpCard()`, `probeMcp()`, `renderMcpProbe()`) lists the
  configured MCP servers and live-probes them on demand.
  Project cards (`projectCard()`) render `▶ Run` (primary TUI launch),
  `■ Stop`, `Open`, `Index docs`, and delete actions for every project; the
  orchestrator chat lives only in the sidebar (`Orchestrator Chat`).
  `viewPerunChat` always renders credentials, model/agent override dropdowns,
  an auto-join multi-select fed by `/api/perunchat/rooms` (+ custom room entry),
  the friends/requests/blocked cards (placeholder until an API key is set), and
  the chat panel with a discoverable-room datalist.
* `web/assets/Cinzel.ttf` — heading font (shared with the company site).
* `web/assets/perun.ico` / `perun.png` — gold-bolt app icon (favicon + Windows
  shortcut), generated by `tools/make_icon.py`.

---

## VS Code companion `extensions/vscode/`

* `package.json` — `perun.perun-overseer`; activates on `onStartupFinished`,
  contributes **Perun: Open TUI (tracked)** (`perun.openTui`),
  **Perun: Send Selection to OpenCode** (`Ctrl+Alt+P`), the editor
  context menu entry, `perun.openDashboard` and `perun.reconnect`; all `perun.*`
  settings are application-scoped so a repository cannot override the endpoint.
* `src/extension.js` — status bar, token discovery (`PERUN_HOME/api-token`),
  ticket → WebSocket with exponential reconnect, `hello`, `edit.reveal`
  (preview + `revealRange` + fading decoration), `selection.shared` (insert
  `@file#lines` into the project's terminal or copy it),
  `startTui()` (shows a QuickPick: resume latest, choose a recent session, or
  start new — then creates the run and asks Perun for the terminal; an existing
  terminal for the same session is focused), and
  `terminal.open`/`focus`/`close` with `terminal.processId` reported back as
  `terminal.opened`. Terminal bindings are persisted in `workspaceState`;
  `rebindTerminal()` re-registers restored terminals on activation and every
  `hello.ok`, so Focus/Stop survive a VS Code reload or a Perun restart. The
  server refuses a `hello` whose protocol is not `PROTOCOL_VERSION`. The
  status-bar items: **Perun** opens the dashboard in VS Code's Simple Browser
  (a short-lived embed ticket relaxes framing); **Perun TUI** fast-resumes the
  newest TUI chat (`perun.resumeTui`, the dashboard's Run), while the Command
  Palette's **Perun: Choose TUI session…** (`perun.openTui`) opens the picker.
  The TUI opens beside the editor.
* `src/protocol.js` — pure helpers (loopback-only endpoint normalisation,
  `ws` URL, relative path, selection ref, backoff, shell quoting), covered by
  `tests/protocol.test.js`.
* `src/session_pick.js` — the dashboard's session rules mirrored in the
  companion: `latestResumeCandidate()` never auto-selects a session whose first
  run was headless (`tui === false`), and `originLabel()` renders
  `TUI chat` / `headless run`. Covered by `tests/session_pick.test.js`.
* Workspace trust: `writeHeartbeat()` records `trusted` in
  `~/.perun/vscode/extension.json` even in Restricted Mode, `connect()` refuses
  an untrusted window, `startTui()` refuses there too, and
  `onDidGrantWorkspaceTrust` reconnects. `perun.manageTrust` opens
  `workbench.trust.manage`; status exposes `extension_trusted`.
* `esbuild.js` / `.vscodeignore` / `README.md` — bundled `dist/extension.js`,
  `ws` inlined, packaged with `vsce` into `installer/vscode/perun-overseer.vsix`.
  `npm run package` creates that (gitignored) directory first, so a fresh clone
  builds; the release workflow attaches the VSIX to every GitHub release, and
  both GUI installers can install it per user.

## Root files

* `installer/` — installer source.
  * `PerunSetup.iss` — Inno Setup script that produces `PerunSetup.exe`. The
    `opencodeapp` component runs `install-app.ps1` as the *original* user (the
    app's setup is per user; elevated, UAC can resolve to another account);
    `GetPrereqSwitches()` maps the other components onto `install-prereqs.ps1`.
  * `install-app.ps1` - installs the OpenCode desktop app (the surface Perun's
    panel and a `app`-surface chat live in) silently and per user, from one pinned
    version and its SHA256, and leaves an installed copy alone. Logs to
    `%USERPROFILE%\.perun\install-app.log`.
  * `install-hex.ps1` - installs Hex, the local dictation app, the same way (per
    user, as the original user), pinned to the content-addressed
    `anoma.ly/release/hex/files/<sha256>/HexSetup.exe` and run with Inno's own
    silent switches (`/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG=`); an installed
    copy is left alone because Hex updates itself. Logs to
    `%USERPROFILE%\.perun\install-hex.log` (`hex-setup.log` beside it).
  * `install-prereqs.ps1` — prerequisite installer (Python, git, OpenCode CLI V2,
    Ollama) and Perun machine setup; invoked by the wizard. A V1 `opencode` on
    PATH is replaced, because V1 ignores `plugins[]` and the ambient `AGENTS.md`.
  * `uninstall.ps1` — reverses the global OpenCode integration and removes the
    `PerunBridge` task during uninstall.
  * `build.ps1` — compiles `installer\Output\PerunSetup.exe`. Builds
    `installer\vscode\perun-overseer.vsix` first when npm is available (and
    warns when it is not), so a local build matches the CI installer.
  * `sign.ps1` — signs `PerunSetup.exe` with `signtool`. Supports an external
    PFX via parameters or the `PERUN_SIGN_PFX` / `PERUN_SIGN_PFX_BASE64` /
    `PERUN_SIGN_PASSWORD` environment variables; when none is provided it
    creates a self-signed certificate on demand (`New-SelfSignedCertificate` →
    export → sign), so no `.pfx` needs to exist in the repo for CI to pass.
  * `macos/` — unsigned `.pkg` installer for macOS.
    * `build.sh` — builds `installer/macos/Output/PerunSetup.pkg` with `pkgbuild`.
    * `perun.sh` — `/usr/local/bin/perun` wrapper that uses the installed venv.
    * `com.peruninthemachine.perun.plist` — system LaunchAgent plist that starts
      `perun serve --bridge` at user login.
    * `scripts/postinstall` — creates the venv, installs dependencies, wires the
      OpenCode integration for the console user, and loads the LaunchAgent.
    * `uninstall.sh` — manual uninstall script for pkg installs.
* `.github/workflows/release.yml` — GitHub Actions workflow that builds
  `PerunSetup.exe` (Windows) and `PerunSetup.pkg` (macOS) on `v*` tags and
  attaches them to the release.
* `setup.ps1` — Windows web installer: clones (or reuses) the repo and
  delegates to `bootstrap.ps1`. Designed to be run with
  `iwr ... | iex` straight from GitHub.
* `setup.sh` — Unix web installer: clones (or reuses) the repo, installs
  Python dependencies, and runs the global OpenCode integration.
* `bootstrap.ps1` — Windows cold-start installer for a new machine: locates
  Python 3.10+ (honours `PERUN_PYTHON`) and delegates to
  `python -m perun install --machine`; optionally creates the desktop shortcut.
* `Perun.cmd` — Windows one-click launcher (idempotent dashboard start; never
  starts a second Telegram bridge). Encrypted tokens no longer block startup;
  the dashboard prompts for the password once it is running.
* `run.py` — launcher (`python run.py serve`).
* `pyproject.toml` — packaging + `perun` console script + pytest config.
* `tools/agency_index.py` — build-time generator for
  `perun/data/agency_index.json` (the roster metadata Perun reads at runtime).
  Pins a commit, parses upstream frontmatter, refuses to record an unresolved
  `main`. `--check` fails when the committed index is stale; run it deliberately
  when upstream adds agents, then commit the JSON.
* `tools/release.py` - release pipeline: validates both repos, **refuses to run
  without the private `.perun/owner-workspace` marker and re-verifies it after
  the reverse sync** (it keeps the hidden control project listed on the owner's
  dashboard), refuses a release with nothing to promote **before it writes
  anything** (`preflight_release_notes()`; otherwise the guard fires after the
  version sources and changelog are rewritten and a rerun cannot clear the tree),
  runs the test suite and the docs gate (`docs audit perun` +
  `validate-docs perun`) before it touches a file — a tag is immutable, so
  traceability drift cannot be repaired afterwards — echoing their output into the
  log (`run(echo=True)`; without it `run()` captures stdout and shows it only on
  failure, which is why a release logged "Running test suite..." and nothing else)
  — bumps every
  shipped version source (`perun/__init__.py`, `pyproject.toml`,
  `installer/PerunSetup.iss`, CODEMAP `__version__`), promotes `## Unreleased`
  entries into the new `## vX.Y.Z` section (refusing an Unreleased section that is
  immediately followed by a second one, whose body would otherwise be promoted
  from the placeholder),
  updates the technical-doc
  latest-release/revision lines, bundles `perun/release_notes.json` (refusing a
  release whose own section has no notes), syncs internal project content, then
  commits/tags/pushes public and internal.
* `tools/release.py` — the release pipeline (below) also drives the companion
  repo's `tools/sync-internal.py`. That helper is version-controlled in
  `perun_internal/tools/`, not here, because it moves the private repo's own
  content; it overlays `perun.md`, `AGENTS.md`, `README.md`, `docs/`, `.perun/`
  and `.opencode/` (source files are written, files only the private repo has
  are kept — `--prune` mirrors instead). `sync_script()` resolves it there and
  falls back to a workspace copy under `tools/`.
* `tools/make_icon.py` — regenerates `web/assets/perun.ico` / `perun.png`.
* `tools/cleanup_opencode_pytest_projects.py` — one-off repair for the project
  list the test suite used to pollute. OpenCode records a project for every
  directory it is started in, and Perun's own suite reached the real install
  (`opencode models` runs with `cwd` set to the pytest project on every model
  save; three `/api/runs/tui` tests created a real session), so the desktop app's
  picker filled with `pytest-<n>` entries. Dry run by default; `--apply` refuses
  while OpenCode runs, writes the rows it removes (project + the cascaded
  `session_v2`/`project_directory`/…) to `PERUN_HOME/backups/` as JSON, deletes in
  one transaction with `PRAGMA foreign_keys=ON`, and never VACUUMs.
* `tools/normalize_line_endings.py` — rewrites tracked text files to LF (leaves
  `.cmd`/`.ps1`/`.bat`/`.iss` CRLF); run before tricky edits (see AGENTS.md).
* `tools/check_line_endings.py` — reports line-ending violations without
  rewriting.
* `docs/DESIGN.md` — what Perun is for and why it is shaped the way it is.
* `docs/TECHNICAL_DOCUMENTATION.md` — architecture, data model, HTTP API,
  subsystem reference and revision history.
* `docs/CHANGELOG.md` — the single source of truth for release history.
* `docs/AGENTS_OPTIMIZATION.md` — design proposal for the AGENTS.md
  context-budget problem: the *Perun Context* layer (keyed, vector-backed
  context docs), the generated AGENTS.md *kernel*, the `perun_context`
  retrieval primitive, and the anchor↔memory binding.
* `docs/EXECUTOR_INDEPENDENCE_PRD.md` — plan for an executor-neutral control
  plane: the four transports, floor/extras contract, admission and termination
  semantics, profile format, Tier A/B policy with a feature×capability matrix,
  the 2+1 harness portfolio, and the B0–B6 roadmap with fitness functions.
* `tools/migrate_global_facts.py` — one-off helper that moves Perun-related
  global facts onto the `perun` control-plane project.
* `perun.md` — this repository's own project manifest (identity, docs map,
  commands, anchors, and the `memory:` bindings into the Context layer).
* `.gitattributes` — the LF/CRLF rule that `tools/normalize_line_endings.py`
  and the "Editing files safely" convention depend on.
* `.perun/` — repo-local state: `context-map.json` (the losslessness map),
  `context/*.md` (the project-scoped context docs), and
  `instructions/git-workflow.md`.
* `.opencode/` — repo-local OpenCode commands (`code-audit.md`, `git.md`).
* `opencode.json` — repo-local OpenCode config (perun MCP + AGENTS.md).
* `requirements.txt`, `.gitignore`, `README.md`, `AGENTS.md`.

---

## Tests `tests/`

* `test_release_script.py` — release-pipeline changelog promotion: populated and
  empty `## Unreleased` sections, and idempotence when the target version
  already exists.
* `test_release_notes.py` — the Updates page notes: `## vX.Y.Z` parsing, bundled
  notes winning over a checkout changelog, `unavailable` for an unknown version,
  and the fresh-bundle guard for the running version.
* `test_db_registry.py` — schema, projects/sessions/runs/activity CRUD, and
  `list_runs(conversations_only=…)`: room turns, docs runs, coroutine fires and TUI
  placeholders (including the legacy rows that predate `standalone`) are excluded,
  the limit applies after the filter, and the configured persona id is honoured.
* `test_discovery.py` — detection, classify, register, scan, manifest merge.
* `test_memory.py` — remember/sensitive/dedupe, CODEMAP-aware chunking,
  index, search, unified_search, prefetch_rules, usage stats, re-embedding,
  prune/forget/supersede (Ollama-independent).
* `test_context.py` — the Context layer: index/get/list/search (all four
  retrieval layers), anchor/stub resolution, outline/slice/prefetch, the
  deterministic stemmer, scope isolation, the sensitive-body guard, the
  stale-vector guard, embedding-assisted anchor/prefetch fallback, and the
  renderers.
* `test_context_map.py` — the losslessness proof: map building from an
  `AGENTS.md`, `inline`/`context`/`secret`/`retained` classification,
  `verify` (nothing deleted, nothing unaccounted for, every destination holds
  its content verbatim), and each failure mode.
* `test_secret_store.py` — named secrets: name normalization, scope filters,
  encrypted-at-rest write, refusal without a password, listing never returns
  values, delete, and the sensitive-data guard.
* `test_install_global.py` — merge/uninstall idempotency against a temp config.
* `test_mcp_memory.py` — MCP `perun_memory_store` resolves to project scope when
  called inside a project and to global scope when no project context is given.
* `test_migrate_global_facts.py` — the one-off `tools/migrate_global_facts.py`
  migration is non-destructive by default and only deletes duplicates when
  explicitly requested.
* `test_installer.py` — prerequisites, `pip`, the `PerunBridge` task XML and the
  `schtasks` invocation (faked), `machine_install` orchestration, the CLI flags,
  the `bootstrap.ps1` delegation contract, and `restart_bridge_task()`.
* `test_server.py` — FastAPI TestClient smoke of the main endpoints (incl.
  instructions, manifest, git, wizard, models).
* `test_updater.py` — self-update machinery: version parsing, GitHub release
  checks, install-mode detection (git vs Windows installer), apply refusal paths,
  dirty-git guard, checksum verification, the detached runner plan, stale-PID
  cleanup, and the update API endpoints.
* `test_telegram_bot_api.py` — the dashboard's "switch to a new bot" flow:
  `/api/settings` never echoes the token, `/api/telegram/bot` verifies with a
  mocked `getMe` before saving, clears on `token: ""`, and `token_source`
  resolves config-over-env (network mocked — never contacts Telegram).
* `test_manifest.py` — parse/normalize/dump/save, JSON fallback, edge cases.
* `test_scaffold.py` — directory creation, bootstrap, starter `perun.md`.
* `test_git.py` — the `git` CLI wrapper against a temp repository.
* `test_orchestrator.py` — `parse_event`, `resolve_opencode`, `EventBus`,
  `compose_prompt` instructions injection, model resolution/forwarding
  (`model_explicit`, the `--model` argv rule for every source), and end-to-end
  stdout-error capture.
* `test_session_runner.py` — session-centric runs: admission (`msg_<run_uid>`),
  observation, recovery after a restart, lease ownership, and reply delivery.
  Also pins the **bus event shapes the dashboard renders**, from payloads captured
  on a live 2.2.5 service: a delta carries its `assistantMessageID` and no part id,
  `text.ended` is published as the complete `msg:<mid>` part, and a tool card is
  keyed by the call `id` with the name from `tool.input.started` and the result
  parsed out of `content[]`.
* `test_process_tracker.py` - `ProcessTracker` registration, lifecycle, marker
  resolution, watcher auto-finalization, run-record cleanup, and kill attribution
  (marker or Perun's own handle, never the launch-time heuristic), plus that Stop
  targets the shell that owns the terminal rather than the agent inside it — live
  and after a restart.
* `test_pid_liveness.py` - `registry.pid_alive()` against a process that has exited
  while its handle is still open (the state a closed TUI terminal leaves, where opening
  the handle still succeeds), a running child, and pids that never existed - the
  case that kept a phantom "WORKING" project on the dashboard.
* `test_agents.py` - OpenCode agent discovery (`perun/agents.py`).
* `test_agent_catalog.py` - roster custody: index lookup,
  candidate/adopted/modified/unlisted states, adopt, accept, forget, remove
  (backup + refusal on an edited file), promote (mode rewrite + re-baseline),
  preflight, backup, team-file ceiling, corrupt-index degradation, and the
  `opencode debug agents` probe.
* `test_agent_catalog_install.py` - the pinned install path: upstream-shaped
  rendering, colour table, slug parity with the shipped index, install/upgrade,
  refusal for an untracked or edited target, ceiling refusal, `available()`, and
  the download-failure fallback (cached snapshot, or a message naming the adopt
  alternative).
* `test_agent_policy.py` - default-deny, the four surfaces, unknown
  surface falls back to project rules.
* `test_agent_assignments.py` - placement: scope classification, target
  resolution, local-only `.gitignore`, the already-global no-op, fan-out through
  `promote`, remove-everywhere, untracked-target refusal and the ceiling.
* `test_agency_index.py` - the build-time index: upstream slug parity,
  frontmatter quoting, non-division/nested files skipped, duplicate slugs, JSON
  round-trip.
* `test_daemon.py` — PID file lifecycle, run record round-trip,
  `is_another_perun_running()`, detached start, `stop()`/`kill()`, and the
  degraded mode where `psutil` is absent (`tasklist`/`netstat` fallbacks, PID
  verified against its command line, a recycled PID never adopted, zombies
  treated as dead).
* `test_project_roots.py` — the explicit cross-project path resolver:
  registration, lookup, removal, and rejection of paths outside the root.
* `test_dependencies.py` — the cross-project dependency graph: manifest edges,
  upstream/downstream traversal, cycle detection, impact ordering, deploy plans,
  and the CLI/API surfaces.
* `test_skills.py` - skill and tool discovery against real trees: bundled versus
  discovered, path-derived ids, project-over-global precedence, compatibility
  directories, the archive, the autoinvoke frontmatter, `skill` permission rules
  (deny/ask, last match wins), local and HTTP `skills` config entries, Perun's
  MCP tools appearing only when its server is configured, and both `tool`/
  `tools` spellings. The regression it locks down: three archived skills were
  asserted as built-in and advertised, while the two OpenCode ships were missed.
* `test_chat_surface.py` - the surface ladder (project choice, legacy VS Code
  link, settings default, terminal) and every downgrade: a `vscode` choice
  without a link, an `app` choice without the installed executable, every stored
  spelling, and a malformed `projects.ide` not crashing a Run.
* `test_app_surface.py` - the app as a chat surface end to end: `/api/runs/app`
  records `surface="app"` with the created session and a pending
  `app_open_at`, the ack clears it and a refusal keeps it, an app run is refused
  when the executable is missing, Focus calls the app-window path instead of the
  terminal one, Stop **interrupts** the session rather than killing a process
  (and says "not running" when there is nothing to interrupt), `/api/runs/active`
  reports chat started inside the app as `app_sessions`, and the settings and
  project endpoints expose/validate the surface.
* `test_skill_create.py` - the one path that makes a skill: project versus global
  placement, the id rules that keep it inside the skills directory (`../evil`,
  spaces, uppercase, a separator, a leading dot or dash), the required
  description, a live *and* an archived id holding its name, no cross-scope
  shadowing, cleanup after a failed write, quotes and colons surviving the YAML
  front matter, a multi-line description collapsing to one line, and the
  git-ignored warning.
* `test_telegram_lock.py` — mutex namespacing, side-effect-free `is_held()`, and
  the second-acquire-is-refused guarantee (the bridge can never multiply).
* `test_telegram_routing.py` - `_current_project` routing (single-project
  auto-select, control-plane fallback, `/orchestrator`), and `/stop` taking the
  same cancel path as the dashboard (orchestrator + terminal), even when the
  tracker fails.
* `test_routing.py` - the deterministic router (`perun/routing.py`): slug/name/
  tag resolution, Polish inflection and palatalisation, prefix collisions
  (`perun` vs `perunchat` vs `perun-in-the-machine`), ambiguity, action
  keywords, `stop loss` as a domain term, addressed detection, normalisation.
* `test_routing_wiring.py` - the router wired into the Telegram bridge:
  disabled-by-default behaviour, status/remember handled without a run,
  ambiguity asks, cross-project run rebinds `bridge_links`, unknown text still
  runs in the bound project, and the activity row omits the message text.
* `test_opencode_api.py` - the OpenCode HTTP client: Basic auth, location
  encoding, idempotent prompt bodies, 401 rediscovery, optional 404, error
  statuses, and degradation when the service is absent.
* `test_usage.py` - token/cost capture: the service snapshot, the registry store,
  provider attribution, and the `/api/usage` totals.
* `test_vscode_events.py` - edit extraction (write/edit/delete/patch, path
  escapes, `.git`), edit-event pre-filter, selection validation and refs.
* `test_vscode_workspace.py` - managed workspace generation, in-project file +
  `.git/info/exclude`, safe removal, heartbeat-based status, missing workspace.
* `test_vscode_bridge.py` - single-use tickets, hello/workspace binding,
  selection copy/insert decisions, terminal binding, one-window terminal open,
  edit broadcast to the project.
* `test_server_vscode.py` - link/unlink/status, ticket 404/200, WebSocket hello,
  Mode B conflict and launch-mode validation.
* `test_server_agent_catalog.py` - catalogue status/budget, adopt → remove,
  removal refused for an edited agent, path containment, team-file ceiling, and
  project-scoped `/api/agents` (a project-local agent appears there and not in
  the machine-wide list).
* `test_js_vscode.py` - dashboard static assertions for the card, Config IDE
  panel, run-mode flow, wizard link and the extension manifest.
* `test_telegram_format.py` - the rich-text layer: inline tags, escaping, code
  blocks, blockquotes, live time markers, plain-text stripping, fence-aware
  chunking, and the HTML → plain → degraded → no-markup send fallback.
* `test_telegram_worker.py` - per-chat message scheduling: different chats run
  in parallel, two messages for one chat never run at once, and the second
  starts only after the first finishes.
* `test_telegram_drafts.py` - live drafts: the empty "Thinking…" draft, partial
  text plus the tool name, the stop button cancelling the matching run, and
  groups never receiving drafts.
* `test_attention.py` - the operator inbox: dedupe, permission/approval adapters,
  conditional close, queue→steer, undo, form coercion, room outbox, eligibility
  (flag, project allow-list, quiet hours), recipients, TTL expiry.
* `test_attention_watcher.py` - detection: one item per request id, forms with
  their field list, reconciliation when a request is answered in the TUI,
  active-location polling plus the five-minute sweep, disabled flag.
* `test_attention_events.py` - event-driven ingestion: a global subscription,
  one poll per burst, unrelated events ignored, a failing subscription falling
  back to polling, idempotent start, hub dispatch to global vs session
  subscribers, and `poll_once()` serialization.
* `test_telegram_attention.py` - the Telegram side: cards, reply-to routing,
  `always` confirmation, `/pending`, `/answer` ambiguity, `/mute`, the plain-text
  "Send to att_N?" guard, ⚡/↩ callbacks, startup replay, stale cards.
* `test_mcp_attention.py` - `perun_ask_operator` (session id from `_meta`,
  options, timeout handle), `perun_await_operator`, `perun_attention_list`.
* `test_telegram_jobs.py` - the durable Telegram update queue: per-chat ordering,
  retries, dead-letter handling.
* `test_perunchat_bridge.py` — the autonomous PerunChat participant: start/stop
  lifecycle, room auto-join, reply dedupe, the write-ahead outbox and its
  reconnect flush, empty-reply retry, typing/reply sequence-number monotonicity,
  private-room alias handling, memory fact extraction, the `perunchat`
  agent installer, external execution package reassembly, and the machine-wide
  lock (a refused second start, `restart()` keeping it, `stop()` releasing it,
  a disabled bridge never claiming it, a restart after the key is cleared
  releasing it, the receive loop never spawning without it, the mutex name
  ignoring the case of the home, and the name not colliding with the Telegram
  mutex).
* `test_package_handoff.py` — safe ZIP pack/unpack/validate/apply, caps,
  traversal/symlink/duplicate rejection, and target-scoped apply.
* `test_action_proposals.py` — proposal lifecycle, claim/revoke, expiry, and
  external-execution claim guards.
* `test_hitl.py` — HMAC-SHA256 approval tokens: issue/validate, expiry, replay
  nonces (also across engine instances), tamper detection, secret binding, and
  nested-key-order-insensitive action hashing.
* `test_path_guard.py` — the project/target allowlist: relative resolution,
  escapes, external and read-only dependencies, sensitive ancestors, and shell
  expansions.
* `test_guard_mcp.py` — the `perun-guard` filesystem MCP server: allowlist reads
  and writes, target-scoped writes for an executing proposal, sensitive-path
  denial, read-only dependencies, and a malformed allowlist falling back to cwd.
* `test_fs_audit.py` — before/after filesystem snapshots: created/modified/deleted
  files, escapes next to the root, sensitive subtrees, target-scope violations,
  and the activity rows they log.
* `test_proposals_mcp.py` — the `perun-proposals` coordination MCP server:
  propose/approve/reject/claim, `execute=false` defaults, peer approval vs
  self-approval, policy auto-approve, actor-file fallbacks, and tool-name scope.
* `test_checks.py` / `test_mcp_checks.py` — declared checks and proposal
  verification: name validation, cwd escape, timeout clamp, env scrubbing,
  output capture, process-tree timeout, pin drift, cross-process lease +
  stale reap, derived command (never proposal text), operator confirmation,
  hash drift after confirmation, and provenance in `check_runs`.
* `test_mcp_filesystem.py` — the MCP filesystem helpers
  (`perun_file_exists` / `perun_list_directory` / `perun_read_file`): scope
  rejection, offsets, clamping, and repo reads.
* `test_shared_projects.py` — sharing: hidden and control-project rules, room
  reconciliation, trust filtering, guard-MCP sync (v1/v2 shapes, migrations,
  backups, pruning), and the auto-approve flags.
* `test_shared_agent.py` — the `perun-shared` execution agent: the V2
  permissions array, graceful failure when the config dir is not writable, and
  prefixed guard tools in the execution prompt.
* `test_perunchat_proxy.py` - the `/api/perunchat/*` proxy layer: status
  (`agent_id`), key reveal restricted to loopback, self-serve registration
  (locked keys, encryption preserved on rotate, form-password adoption, endpoint
  allowlist, one provisioning at a time), room discovery, the trusted list, and
  gateway-failure degradation.
* `test_control.py` — control plane: `ensure()` / `is_control()` / `resolve()`,
  the delete guard, and "a run with no project targets the orchestrator".
* `test_orchestrator_agent.py` — the control-plane `perun-orchestrator` agent:
  managed file (write-once, template bump vs user edit), resolution, and the
  charter's safety lines.
* `test_docs_agent.py` — the restricted `perun-docs` agent: installed once, a user
  edit is never overwritten, documentation-only write scope, and reset.
* `test_server_security.py` — the origin/host guard (`_origin_guard`) on `/api/*`.
* `test_cli.py` — UTF-8 stdio hardening, non-ASCII recall output, restart flag
  replay, context stats/verify/dedupe, docs-audit drift detection, and the
  owner check used to include hidden projects in `--all` maintenance commands.
* `test_cli_restart_guard.py` — `perun stop`/`restart` refusing while runs are
  active, `--force`, standalone runs not blocking, and an unreachable server
  degrading to "unknown".
* `test_secrets.py` — password precedence (env → DPAPI file) and
  `persist_password()` (no-op off Windows).
* `test_providers.py` — provider discovery: `opencode auth list` parsing,
  `connected`/`status` enrichment, logout validation.
* `test_search.py` — unified search: RRF fusion, project resolution,
  capabilities, and graceful source failure/timeout handling.
* `test_grep.py` — the bundled search layer: ripgrep/ast-grep JSON parsing,
  Python fallbacks, `search_capabilities()`.
* `test_mcp_servers.py` — MCP config snapshot (global + project scopes, status
  derivation) and the on-demand live probe against a spawned throwaway server.
* `test_mcp_startup.py` — the server answers the stdio handshake without waiting
  for handbook indexing, and `main()` starts that work on a daemon thread.
* `test_mcp_security.py` — MCP input validation: filename/path safety for
  instruction tools, pattern/max-results rejection in the search tools (loads
  `mcp/perun_mcp.py` directly, dodging the installed `mcp` package shadowing).
* `test_setup_scripts.py` — smoke tests for the `setup.ps1` / `setup.sh` web
  installers.
* `test_js_prompt_chain.py` — runs the Node.js unit test for
  `web/js/prompt_chain.js`.
* `test_prompt_chain.js` — the Node.js unit test itself (run by
  `test_js_prompt_chain.py`); skips when `node` is unavailable.
* `test_js_chat_core.py` - runs `node --test web/js/chat_core.test.js`, and
  asserts the dashboard loads `chat_core.js` before `perun.js` and keeps no
  private copy of the guards; skips when `node` is unavailable.
* `web/js/chat_core.test.js` - the `node --test` suite for `chat_core.js`
  (room filter, id and identity dedupe, debounce inside/outside the window).
* `test_js_card_controls.py` - runs `node --test web/js/card_controls.test.js`,
  asserts `card_controls.js` loads before `perun.js`, that `perun.js` keeps
  no hardcoded Run button, and that it uses the module's Focus and
  `visibleRuns` gates (with safe fallbacks for a stale cached module); the suite
  also pins the surface rules: an app run's Stop title, Focus for an app run
  without a pid, Focus for a chat started inside the app, `surfaceOf` defaulting
  to a terminal for rows written before the column, and `resolveSurface`
  following the service's ladder and downgrades; skips when `node` is unavailable.
* `test_js_session_pick.py` - runs `node web/js/session_pick.test.js` and asserts
  `session_pick.js` loads before `perun.js`; skips when `node` is unavailable.
* `test_js_agents_view.py` - runs `node --test web/js/agents_view.test.js` and
  `web/js/perun_guard.test.js`, asserts the module loads before `perun.js`, that the
  page searches through the module's rules instead of an inline filter, that typing
  rebuilds only the list (so the caret stays in the box), that the count line counts
  the visible rows rather than the machine-wide list, that every budget badge goes
  through one accessor, that the search box is a real input in the card and not a
  browser find, and that the roster still has one home (`viewAgents`, no
  `agentRosterSettingsCard`); skips when `node` is unavailable.
* `web/js/perun_guard.test.js` - slices `agentSlotsBadge()` out of `perun.js` (which
  needs a browser to load) and covers its three states: module absent, module present
  but too old to have `slotsBadge()`, and module loaded (delegation, warning colours
  included). A stale cached module is the case the guard exists for, so it is the
  case tested.
* `test_js_skills_view.py` - runs `node --test web/js/skills_view.test.js`, asserts
  the module loads before `perun.js`, that `#/skills` is routed and in the nav,
  that the task picker only offers what the module marks selectable, that one
  `instructionsManager()` serves Settings and the page, that preview goes
  through `/api/skills/{id}`, and that the create form posts through
  `SkillsView.newSkillRequest` with the id/description rules checked first and
  the scope list following the page; skips when `node` is unavailable.
* `test_js_orchestrator_chat.py` - runs `node --test web/js/orchestrator_chat.test.js`,
  asserts the chat module loads before `perun.js`, that `viewOrchestrator` mounts
  it (and keeps no `acc += ev.text` / `log.scrollTop = log.scrollHeight` of its
  own), that Stop posts to `/api/runs/{uid}/cancel`, that history comes from
  `/api/runs`, that `.orch-history` keeps the width and `flex: 0 0 auto` a
  native `<select>` needs and carries no fixed `height` or `font-size` (a 34px box
  over the shared 9px padding clipped the glyphs), that each label sits in its own
  `.orch-field` with its control and that the header never reuses the card's
  `.orch-tool` (its `overflow: hidden` clipped both drop-downs), and that the option
  text is fitted to a measured width; skips when `node` is unavailable.
* `web/js/orchestrator_chat.test.js` - the `node --test` suite for the chat model:
  replayed parts are no-ops, tool output survives a later status, retargeting a
  pending turn, the honest status mapping (a stopped/interrupted run is never
  "done"), history/grouping, and `historyLabel()` / `fitToWidth()` /
  `historyOptionText()` (a measured budget trims to the pixels that fit and keeps
  the " · N" suffix; without a measurer the same prompt is capped on a word boundary
  with an ellipsis; a single long token is capped either way).
* `web/js/session_pick.test.js` - the node suite for `session_pick.js`: unknown
  and TUI sessions are resumable, a headless-only session is not, the newest
  candidate wins, and origin labels are stable.
* `web/js/card_controls.test.js` - the `node --test` suite for
  `card_controls.js`: a working card never yields the Run control, a headless run
  is stoppable, a standalone TUI run is stoppable too (Stop closes its terminal),
  `standalone` works as a number or a boolean, Focus needs a tracked TUI run, and
  `visibleRuns` drops runs for projects the UI may not list.
* `test_js_proposal_operations.py` - reads `web/js/perun.js` and asserts the
  proposal row and the peek card render one `create`/`edit`/`delete` chip per
  `operations` entry, keeping the `targets` fallback for legacy rows.
* `web/js/coroutine_schedule.test.js` - the `node --test` suite for
  `coroutine_schedule.js` (cron/interval phrasing, presets, wizard validation).
  Run it directly; there is no pytest wrapper for it yet.
* `test_backups.py` — the config-copy helper: label sanitisation (a `.` or `..`
  label cannot escape the tree), second-resolution stamps never overwrite, a
  failed copy is swallowed, pruning keeps the newest N per stem and never touches
  another file's copies, `keep=0` is a no-op.
* `test_docs_sync.py` — the post-execution docs step: `/update-docs` is run through
  the service command endpoint, a missing command falls back to one changelog
  line, a failing command still records the change, only one run per project, and
  the entry is idempotent and preserves existing sections.
* `conftest.py` — shared fixtures: `_fresh_db` (autouse per-test database),
  `workdir`, `control_repo`, and `_api_token_header` (autouse: teaches
  `TestClient` to send `X-Perun-Token`, since state-changing `/api/*` calls now
  require it).
* `adv_memory.py`, `adv_grep_search.py`, `adv_registry.py`, `adv_server_api.py` —
  the external audit's adversarial suite (security/robustness regressions fixed in
  the Unreleased hardening pass). `pyproject.toml` collects `adv_*.py` alongside
  `test_*.py`; platform-specific cases skip themselves (Windows symlink privilege,
  POSIX-only permission bits).

---

## PerunChat federation

Perun has native PerunChat support. The wire protocol, gateway, REST API,
client SDK, and framework adapters live in the sibling `perun_chat` project.
Perun integrates at the harness/prompt layer (see `docs/TECHNICAL_DOCUMENTATION.md`
§10).

* Public dashboard / agent registration / API keys / how-to:
  `https://peruninthemachine.com/perunchat/`
* Public chat live view:
  `https://peruninthemachine.com/perunchat/public_chat.html`
* Gateway + SDK repository: `https://github.com/azagor/perun_chat`
* PerunChat project path on this machine: `C:\my_apps\perun_chat`
### `perun/attachments.py`
Hand a file to an agent as a **path**, because a bitmap cannot always get there: a pasted
image goes through the OS clipboard, and a busy terminal reports a read timeout instead of
attaching it (a fresh session with the same image works, so the render loop - not the
image - is the failure). A path is text, so it pastes reliably and the agent opens the
file itself.
* `pick_file(runner=...)` - the OS file dialog (Windows; `-STA` PowerShell), returning
  `{ok, path, name}` or a sentence: `cancelled`, `not a file any more`, `not answered in
  time`, "a file dialog is already open", or "paste the file's path" on another platform.
  `runner` is injected so the dialog itself is the only part tests cannot touch. One
  dialog at a time behind a `threading.Lock` (each holds a thread-pool worker until it is
  answered) and a 90 s ceiling. It needs a **non-elevated** server: an elevated process
  cannot raise a dialog over a non-elevated browser, and the paperclip then looks hung.
  Served as `POST /api/attachments/pick`; the chat's paperclip says "opening the file
  dialog" at once, copies the result to the clipboard, and keeps the dictation hint on
  success (only a refusal replaces it).
