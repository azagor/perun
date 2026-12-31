/**
 * The composition: discovery + HTTP + SSE + reducer, exposed as the RPC methods.
 *
 * This class is the *only* thing the host adapters (V2 server part, legacy main
 * half, CLI harness) have to know about. Keeping it host-free is what lets the
 * same code run in three places with three different plugin APIs.
 */

import { PerunClient, PerunError, redact } from "./client.ts";
import { discover, perunHome } from "./discover.ts";
import { isPaused, runForSession, runPhase, resolveProject } from "./project.ts";
import {
  appendTail,
  emptyTail,
  tailSlice,
  type PerunTail,
} from "./tail.ts";
import {
  applyEvent,
  deriveView,
  emptyState,
  reconcile,
  withAttention,
  withProjects,
  withUsage,
} from "./snapshot.ts";
import type {
  PerunAttentionItem,
  PerunCheck,
  PerunHealth,
  PerunProject,
  PerunRun,
  PerunState,
  PerunUsage,
} from "./types.ts";

export interface ServiceOptions {
  env?: NodeJS.ProcessEnv;
  home?: string;
  /** Reconcile interval while the stream is healthy. Perun's own rule: the poll is the net. */
  reconcileMs?: number;
  fetchImpl?: typeof fetch;
}

export type Listener = (state: PerunState) => void;
/** Tail updates carry the whole projected tail; `appended` says how much is new. */
export type TailListener = (tail: PerunTail, appended: number) => void;

const ATTENTION_LIMIT = 50;
const RUN_LIMIT = 200;
/**
 * A tail is two things with very different costs: a ring of 400 lines (cheap) and
 * an open SSE connection (not cheap). So rings are kept generously and sockets
 * are capped — with the *panel's* tail safe from a one-off `perun_tail` call,
 * because the cap is two and the least recently asked one is the one frozen.
 */
const TAIL_IDLE_MS = 120_000;
const TAIL_LIMIT = 400;
const TAIL_MAX_RUNS = 8;
const TAIL_MAX_STREAMS = 2;

/** Why a tail is not being fed. `""` means it still is. */
export type TailStop = "" | "ended" | "evicted" | "unknown-run" | "unreachable";

interface TailEntry {
  tail: PerunTail;
  abort: AbortController;
  lastAccess: number;
  /** True while a socket is feeding this ring. */
  streaming: boolean;
  reason: TailStop;
}

export class PerunService {
  state: PerunState = emptyState();
  private client: PerunClient | null = null;
  private readonly options: ServiceOptions;
  private readonly listeners = new Set<Listener>();
  private readonly tailListeners = new Set<TailListener>();
  private readonly tails = new Map<string, TailEntry>();
  private abort: AbortController | null = null;
  private timer: NodeJS.Timeout | null = null;
  private streamBaseUrl = "";
  private started = false;

  constructor(options: ServiceOptions = {}) {
    this.options = options;
  }

  get home(): string {
    return this.options.home ?? perunHome(this.options.env ?? process.env);
  }

  subscribe(listener: Listener): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  subscribeTails(listener: TailListener): () => void {
    this.tailListeners.add(listener);
    return () => this.tailListeners.delete(listener);
  }

  private emit(): void {
    for (const listener of this.listeners) {
      try {
        listener(this.state);
      } catch {
        // A broken listener must not stop the others.
      }
    }
  }

  private emitTail(tail: PerunTail, appended: number): void {
    for (const listener of this.tailListeners) {
      try {
        listener(tail, appended);
      } catch {
        // Same rule as emit(): one bad subscriber is its own problem.
      }
    }
  }

  /** Resolve Perun, fetch a first snapshot, then keep it fresh. Idempotent. */
  async start(): Promise<void> {
    if (this.started) return;
    this.started = true;
    await this.refresh();
    this.openStream();
  }

  stop(): void {
    this.started = false;
    this.abort?.abort();
    this.abort = null;
    this.streamBaseUrl = "";
    for (const entry of this.tails.values()) entry.abort.abort();
    this.tails.clear();
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  }

  /** One full reconcile. Safe to call at any time; single-flight by construction. */
  async refresh(): Promise<PerunState> {
    const found = await discover({ env: this.options.env });
    if (!found.ok) {
      // Nothing to talk to: drop the client *and* its stream, then keep the loop
      // running. A plugin that gave up here would report "offline" for as long as
      // the machine stayed up, even after Perun was started a second later.
      if (this.client) {
        this.abort?.abort();
        this.abort = null;
        this.streamBaseUrl = "";
      }
      this.client = null;
      this.state = { ...this.state, reachable: false, health: null, seq: this.state.seq + 1 };
      this.sweepTails();
      this.emit();
      return this.state;
    }
    this.client = new PerunClient({
      baseUrl: found.baseUrl,
      home: this.home,
      fetchImpl: this.options.fetchImpl,
    });

    // Perun can be moved to another port while we are running (the operator owns
    // the config). Discovery finds it; the stream must follow, or the panel keeps
    // listening to a socket nobody owns any more.
    if (this.started && this.streamBaseUrl !== found.baseUrl) this.openStream();

    const [projects, runs, attention, usage] = await Promise.all([
      this.get<{ projects: PerunProject[] }>("/api/projects").then((r) => r?.projects ?? []).catch(() => []),
      this.get<{ runs: PerunRun[] }>("/api/runs/active").then((r) => r?.runs ?? []).catch(() => []),
      this.get<{ items: PerunAttentionItem[] }>(`/api/attention?state=open&limit=${ATTENTION_LIMIT}`)
        .then((r) => r?.items ?? [])
        .catch(() => []),
      this.get<PerunUsage>("/api/usage?hours=24").catch(() => null),
    ]);

    let next = reconcile(this.state, {
      health: found.health,
      runs,
      attention,
    });
    next = withProjects(next, projects);
    if (usage) next = withUsage(next, usage);
    this.state = next;
    this.sweepTails();
    this.emit();
    return this.state;
  }

  /**
   * Close tails nobody has asked about; called from the reconcile pass, not a timer.
   */
  private sweepTails(now = Date.now()): void {
    for (const [runUid, entry] of this.tails) {
      if (now - entry.lastAccess < TAIL_IDLE_MS) continue;
      entry.abort.abort();
      this.tails.delete(runUid);
    }
  }

  /** How many rings are kept for runs nobody is reading any more. */
  private pruneRings(): void {
    while (this.tails.size >= TAIL_MAX_RUNS) {
      const idle = [...this.tails.entries()]
        .filter(([, entry]) => !entry.streaming)
        .sort((a, b) => a[1].lastAccess - b[1].lastAccess)[0];
      if (!idle) return;
      this.tails.delete(idle[0]);
    }
  }

  /**
   * Freeze the least recently used live tail so a new one can open.
   *
   * The ring and its cursor survive — a frozen tail is still readable, it just
   * stops growing, and `reason` says so. Re-subscribing would replay the run
   * from the start and duplicate every line, which is worse than honest staleness.
   */
  private freezeOldestStream(keep: string): void {
    const live = [...this.tails.entries()].filter(([uid, entry]) => entry.streaming && uid !== keep);
    if (live.length < TAIL_MAX_STREAMS) return;
    const oldest = live.sort((a, b) => a[1].lastAccess - b[1].lastAccess)[0];
    if (!oldest) return;
    const [, entry] = oldest;
    entry.abort.abort();
    entry.streaming = false;
    entry.reason = "evicted";
    entry.tail = { ...entry.tail, open: false };
    this.emitTail(entry.tail, 0);
  }

  private async get<T>(path: string): Promise<T | null> {
    if (!this.client) return null;
    try {
      return await this.client.get<T>(path, this.abort?.signal);
    } catch (error) {
      if (error instanceof PerunError && error.code === "offline") {
        this.state = { ...this.state, reachable: false, seq: this.state.seq + 1 };
        this.emit();
      }
      return null;
    }
  }

  private openStream(): void {
    // The net first, and unconditionally: the reconcile loop is what notices that
    // Perun appeared (or moved, or went away), so it must not be a privilege of a
    // live stream. Events drive the UI; this closes the gaps between them.
    const every = this.options.reconcileMs ?? 10_000;
    if (this.timer) clearInterval(this.timer);
    this.timer = setInterval(() => {
      void this.refresh();
    }, every);
    this.timer.unref?.();

    if (!this.client) return;
    this.abort?.abort();
    this.abort = new AbortController();
    const signal = this.abort.signal;
    const client = this.client;
    this.streamBaseUrl = client.baseUrl;

    void (async () => {
      for await (const event of client.stream("/api/stream", { signal })) {
        if (signal.aborted) return;
        this.state = applyEvent(this.state, event);
        this.emit();
      }
    })();
  }

  // --------------------------------------------------------------------- //
  // RPC method implementations
  // --------------------------------------------------------------------- //
  status() {
    const health: PerunHealth | null = this.state.health;
    return {
      reachable: this.state.reachable,
      version: health?.version ?? "",
      uptimeSeconds: Number(health?.uptime ?? 0),
      baseUrl: this.client?.baseUrl ?? "",
      reason: this.state.reachable ? "" : redact(deriveView(this.state).detail),
    };
  }

  overview() {
    const view = deriveView(this.state);
    return {
      status: view.status,
      projects: view.projects,
      activeRuns: view.activeRuns,
      attention: view.attention,
      spend: view.spend,
      paused: view.pausedProjects.slice(0, 20),
      detail: redact(view.detail),
      // The dashboard's home, not its inbox: "Dashboard" promises the overview, and
      // an item that needs the operator carries its own inbox link (`attention.link`),
      // so landing every press on "Needs you" hid the page the button names.
      dashboard: this.client ? `${this.client.baseUrl}/#/dashboard` : "",
      seq: this.state.seq,
      appOpen: appOpenRequests(this.state.activeRuns),
    };
  }

  projectFor(input: { directory: string; sessionId?: string }) {
    const run = input.sessionId ? runForSession(this.state.activeRuns, input.sessionId) : null;
    let project = resolveProject(this.state.projects, input.directory ?? "");
    // A session surface may not know its folder (or the folder may be outside the
    // registry). If the session maps to a run, the run names the project — that is
    // a fact, not a guess, so it is allowed to be the fallback.
    if (!project && run) {
      const slug = run.project_slug ?? run.project ?? "";
      project = this.state.projects.find((entry) => entry.slug === slug) ?? null;
    }
    return {
      slug: project?.slug ?? null,
      name: project?.name ?? null,
      paused: isPaused(project),
      runUid: run?.run_uid ?? null,
    };
  }

  runs(input: { slug?: string; limit?: number } = {}) {
    const limit = Math.max(1, Math.min(Number(input.limit ?? RUN_LIMIT), RUN_LIMIT));
    const slug = (input.slug ?? "").trim();
    const rows = this.state.activeRuns
      .filter((run) => (slug ? (run.project_slug ?? run.project) === slug : true))
      .slice(0, limit)
      .map((run) => ({
        runUid: run.run_uid,
        slug: run.project_slug ?? run.project ?? "",
        phase: runPhase(run),
        standalone: run.standalone === 1 || run.standalone === true,
        prompt: String(run.prompt ?? "").slice(0, 200),
        startedAt: toEpoch(run.started_at ?? run.created_at ?? null),
      }));
    return { runs: rows };
  }

  attention(input: { limit?: number } = {}) {
    const limit = Math.max(1, Math.min(Number(input.limit ?? ATTENTION_LIMIT), ATTENTION_LIMIT));
    const now = Date.now();
    const base = this.client?.baseUrl ?? "";
    return {
      items: this.state.attention.slice(0, limit).map((item) => ({
        id: Number(item.id),
        kind: String(item.kind ?? "ask"),
        title: redact(String(item.title ?? item.body ?? "").slice(0, 200)),
        body: redact(String(item.body ?? "").slice(0, 500)),
        ageSeconds: Math.max(0, Math.round((now - (toEpoch(item.created_at) ?? now)) / 1000)),
        targetKind: String(item.target_kind ?? ""),
        targetId: String(item.target_id ?? ""),
        // The card's own buttons. A permission or proposal card has none here:
        // its choices are fixed, and the panel knows them by `targetKind`.
        options: (Array.isArray(item.options) ? item.options : [])
          .map((option) => String(
            (option && (option.label ?? option.id ?? option.value)) ?? "",
          ).trim())
          .filter((label) => label !== ""),
        // Built here, not in the renderer: the UI gets a URL it may open, and it
        // never has to know how Perun's dashboard routes attention items.
        link: base ? `${base}/#/attention` : "",
      })),
    };
  }

  /**
   * The run tail: subscribe on first use, project every event, answer from the
   * ring. `cursor` makes it idempotent — a reconnect asks for what it missed
   * instead of re-rendering everything.
   */
  runTail(input: { runUid: string; cursor?: string; limit?: number }) {
    const runUid = String(input.runUid ?? "").trim();
    const limit = Math.max(1, Math.min(Number(input.limit ?? TAIL_LIMIT), TAIL_LIMIT));
    const entry = runUid ? this.ensureTail(runUid) : null;
    if (!entry) {
      // Nothing to read: Perun is not resolved, or the uid was empty. The cursor
      // the caller passed is echoed back so a later call resumes where it was.
      return {
        runUid,
        cursor: String(input.cursor ?? "0") || "0",
        open: false,
        dropped: 0,
        reason: "unreachable" as TailStop,
        lines: [],
      };
    }
    entry.lastAccess = Date.now();
    const { lines, cursor } = tailSlice(entry.tail, input.cursor, limit);
    return {
      runUid,
      cursor,
      open: entry.streaming,
      dropped: entry.tail.dropped,
      reason: entry.reason,
      lines,
    };
  }

  private ensureTail(runUid: string): TailEntry | null {
    const existing = this.tails.get(runUid);
    if (existing) {
      // A finished or frozen run keeps its ring: the panel may reopen it, and the
      // cursor still means something. Only the socket is gone.
      existing.lastAccess = Date.now();
      return existing;
    }
    const client = this.client;
    if (!client) return null;

    this.pruneRings();
    this.freezeOldestStream(runUid);

    const entry: TailEntry = {
      tail: emptyTail(runUid),
      abort: new AbortController(),
      lastAccess: Date.now(),
      streaming: true,
      reason: "",
    };
    this.tails.set(runUid, entry);
    const signal = entry.abort.signal;

    void (async () => {
      const path = `/api/runs/${encodeURIComponent(runUid)}/stream`;
      let refused = false;
      try {
        for await (const event of client.stream(path, {
          signal,
          // A finished run 404s; retrying a closed stream would be a busy loop.
          shouldRetry: (error) => {
            if (error instanceof PerunError && error.status === 404) {
              refused = true;
              return false;
            }
            return true;
          },
        })) {
          if (signal.aborted) break;
          const { tail, appended } = appendTail(entry.tail, event);
          entry.tail = tail;
          if (appended > 0) this.emitTail(tail, appended);
          if (!tail.open) break;
        }
      } finally {
        // The ring outlives the stream, so the entry is only marked, never deleted
        // here: the idle sweep decides when the memory goes. An aborted stream was
        // frozen on purpose, and keeps the reason it was given.
        if (!signal.aborted) {
          entry.streaming = false;
          entry.tail = { ...entry.tail, open: false };
          entry.reason = refused ? "unknown-run" : "ended";
          this.emitTail(entry.tail, 0);
        }
      }
    })();
    return entry;
  }

  /** Exposed for the CLI harness: the projected tail, without opening a stream. */
  currentTail(runUid: string): PerunTail | null {
    return this.tails.get(runUid)?.tail ?? null;
  }

  async checks(input: { slug: string }) {
    const slug = (input.slug ?? "").trim();
    if (!slug) return { checks: [] };
    const res = await this.get<{ checks: PerunCheck[] }>(
      `/api/projects/${encodeURIComponent(slug)}/checks`,
    );
    return {
      checks: (res?.checks ?? []).map((check) => ({
        name: String(check.name ?? ""),
        lastStatus: String(check.last_status ?? "never"),
        lastRunAt: toEpoch(check.last_run_at ?? null),
      })),
    };
  }

  async recall(input: { query: string; slug?: string; k?: number }) {
    const query = (input.query ?? "").trim();
    if (!query) return { reason: "an empty query matches nothing", facts: [] };
    const k = Math.max(1, Math.min(Number(input.k ?? 6), 20));
    const body: Record<string, unknown> = { query, k };
    if (input.slug) body.project = input.slug;
    if (!this.client) return { reason: "Perun is not reachable", facts: [] };
    try {
      const res = await this.client.post<{ results: Array<Record<string, unknown>> }>("/api/memory/search", body);
      return {
        reason: "",
        facts: (res?.results ?? []).slice(0, k).map((row, index) => ({
          id: Number(row.id ?? index),
          text: redact(String(row.text ?? row.content ?? "").slice(0, 600)),
          project: (row.project as string) ?? (row.project_slug as string) ?? null,
          score: Number(row.score ?? row.similarity ?? 0),
        })),
      };
    } catch (error) {
      // A token-less search and an empty result set must not look the same: the
      // panel says "no results" for one and "Perun needs its api-token" for the
      // other, and only one of those is something the operator can fix.
      return { reason: explain(error), facts: [] };
    }
  }

  /**
   * Answer one operator ask.
   *
   * The only mutating method in the plugin, and it deliberately mutates *Perun*,
   * through Perun's own endpoint (with Perun's token, guard and audit). The plugin
   * stays a lens on OpenCode's state: nothing here touches a session, a file or a
   * run. A refusal comes back as `{ok: false, reason}` — an expected state, not a
   * thrown error — because "already answered" is a normal thing to find.
   */
  async attentionReply(input: { id: number; text: string }) {
    const id = Number(input.id);
    const text = String(input.text ?? "").trim();
    if (!Number.isFinite(id) || id <= 0) {
      return { ok: false, id: 0, closed: false, reason: "no attention item selected" };
    }
    if (!text) return { ok: false, id, closed: false, reason: "a reply needs text" };
    if (!this.client) return { ok: false, id, closed: false, reason: "Perun is not reachable" };
    try {
      await this.client.post(`/api/attention/${encodeURIComponent(String(id))}/reply`, { text });
    } catch (error) {
      return { ok: false, id, closed: false, reason: explainReply(error) };
    }
    await this.reloadAttention();
    const stillOpen = this.state.attention.some((item) => Number(item.id) === id);
    return { ok: true, id, closed: !stillOpen, reason: "" };
  }

  /**
   * Pick one of a card's buttons.
   *
   * `attentionReply` cannot express "allow", "approve" or one of a card's own
   * options: a typed answer to a permission card *is* a rejection, and a proposal
   * refuses text outright. This is the same mutation through Perun's own
   * `/choose` endpoint, with `confirm` for a persistent choice (`always`), which
   * Perun requires so a stray tap cannot become a standing rule.
   */
  async attentionChoose(input: { id: number; option: string; confirm?: boolean }) {
    const id = Number(input.id);
    const option = String(input.option ?? "").trim();
    if (!Number.isFinite(id) || id <= 0) {
      return { ok: false, id: 0, closed: false, reason: "no attention item selected" };
    }
    if (!option) return { ok: false, id, closed: false, reason: "a choice needs an option" };
    if (!this.client) return { ok: false, id, closed: false, reason: "Perun is not reachable" };
    try {
      await this.client.post(`/api/attention/${encodeURIComponent(String(id))}/choose`, {
        option,
        confirm: input.confirm === true,
      });
    } catch (error) {
      return { ok: false, id, closed: false, reason: explainReply(error) };
    }
    await this.reloadAttention();
    const stillOpen = this.state.attention.some((item) => Number(item.id) === id);
    return { ok: true, id, closed: !stillOpen, reason: "" };
  }

  /**
   * Report whether the window opened an app run's session tab.
   *
   * An app run is recorded by Perun and shows up in `overview.appOpen` until a
   * window says it opened the tab. The ack is what stops a poll from reopening a
   * tab the operator closed: Perun's pending flag is cleared, and the request is
   * only ever made in the first place because the operator pressed Run.
   */
  async appOpenAck(input: { runUid: string; opened?: boolean; reason?: string }) {
    const runUid = String(input.runUid ?? "").trim();
    if (!runUid) return { ok: false, runUid: "", reason: "no run selected" };
    if (!this.client) return { ok: false, runUid, reason: "Perun is not reachable" };
    try {
      await this.client.post(`/api/runs/${encodeURIComponent(runUid)}/app-open`, {
        opened: input.opened !== false,
        reason: String(input.reason ?? ""),
      });
    } catch (error) {
      return { ok: false, runUid, reason: explainReply(error) };
    }
    await this.refresh().catch(() => this.state);
    return { ok: true, runUid, reason: "" };
  }

  /**
   * Stop the run this session is working in — the dashboard card's Stop, here.
   *
   * Perun owns the meaning, and it differs by surface: a headless run is
   * cancelled, a terminal run closes the window Perun opened for it, and an app
   * run's turn is interrupted through the OpenCode service while the app and
   * every other tab stay open. The window half must not invent its own rule, so
   * this reports back what actually happened: `idle` is true only when the app chat
   * had nothing running, and `interrupted: false` with `idle: false` is a failure the
   * window half shows as one.
   */
  async runStop(input: { runUid: string }) {
    const runUid = String(input.runUid ?? "").trim();
    const failed = (reason: string) =>
      ({ ok: false, runUid, cancelled: false, via: "", interrupted: false, idle: false, reason });
    if (!runUid) return failed("no run selected");
    if (!this.client) return failed("Perun is not reachable");
    try {
      const res = await this.client.post<{
        ok?: boolean;
        cancelled?: boolean;
        via?: string;
        interrupted?: boolean;
        idle?: boolean;
        reason?: string;
      }>(`/api/runs/${encodeURIComponent(runUid)}/cancel`, {});
      await this.refresh().catch(() => this.state);
      return {
        ok: res?.ok !== false,
        runUid,
        cancelled: res?.cancelled !== false,
        // Only `via` tells an app interrupt apart from a closed terminal: both
        // answer `cancelled: true`, and only the app one can leave work running.
        via: String(res?.via ?? ""),
        interrupted: res?.interrupted === true,
        idle: res?.idle === true,
        reason: String(res?.reason ?? ""),
      };
    } catch (error) {
      return failed(explainStop(error));
    }
  }

  /** Cheap "is this still us" check used by the settings page. */
  async ping(): Promise<{ reachable: boolean; version: string; reason: string }> {
    await this.refresh();
    return {
      reachable: this.state.reachable,
      version: this.state.health?.version ?? "",
      reason: this.state.reachable ? "" : deriveView(this.state).detail,
    };
  }

  /** Fresh attention list, for the inbox reply path. */
  async reloadAttention(): Promise<void> {
    const res = await this.get<{ items: PerunAttentionItem[] }>(
      `/api/attention?state=open&limit=${ATTENTION_LIMIT}`,
    );
    if (res) {
      this.state = withAttention(this.state, res.items ?? []);
      this.emit();
    }
  }
}

/**
 * The app runs Perun is waiting to have shown, oldest first.
 *
 * `app_open_at` is Perun's pending flag: it is set when the run is created and
 * cleared by the ack, so a closed tab is never reopened by a poll. A run without
 * a session id cannot be opened at all and is skipped rather than reported as a
 * failure the operator cannot act on.
 */
function appOpenRequests(runs: PerunRun[]) {
  return (runs ?? [])
    .filter((run) => String(run.surface ?? "tui") === "app")
    .filter((run) => String(run.app_open_at ?? "").trim() !== "")
    .filter((run) => String(run.opencode_session_id ?? "").trim() !== "")
    .slice(0, 4)
    .map((run) => ({
      runUid: String(run.run_uid ?? ""),
      slug: String(run.project_slug ?? run.project ?? ""),
      sessionId: String(run.opencode_session_id ?? ""),
      requestedAt: toEpoch(run.app_open_at ?? null) ?? 0,
    }));
}

function toEpoch(value: string | number | null | undefined): number | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  const asNumber = Number(value);
  if (Number.isFinite(asNumber) && String(value).trim() !== "") return asNumber;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : parsed;
}

/**
 * One sentence the panel can show, for a failure it must not swallow.
 *
 * Redacted, because an error string can carry a URL with a token in it, and never
 * thrown: "Perun is not running" is a state the panel renders, not an exception.
 */
function explain(error: unknown): string {
  if (error instanceof PerunError) {
    if (error.code === "unauthorized") {
      return "Perun needs its API token: <PERUN_HOME>/api-token";
    }
    if (error.code === "offline") return "Perun is not reachable";
    if (error.status) return `Perun answered ${error.status}`;
    return redact(error.message);
  }
  return redact(String((error as Error)?.message ?? error));
}

/** A reply has three normal refusals worth naming, so they are not a bare status. */
function explainReply(error: unknown): string {
  if (error instanceof PerunError) {
    if (error.status === 404) return "that ask is gone";
    if (error.status === 409) return "that ask was already answered";
    if (error.status === 400) return "Perun refused the reply";
  }
  return explain(error);
}

/**
 * Why a Stop did not happen, in the operator's terms.
 *
 * `explainReply`'s words are about an ask ("that ask is gone"), and a 404 on
 * `/api/runs/{uid}/cancel` means something else entirely: the row Perun would have
 * stopped is not there, usually because another window already ended it.
 */
function explainStop(error: unknown): string {
  if (error instanceof PerunError) {
    if (error.status === 404) return "that run is no longer in Perun's records";
    if (error.status === 401) return "Perun did not accept the token";
  }
  return explain(error);
}
