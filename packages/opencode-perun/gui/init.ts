/**
 * Perun for OpenCode Desktop — window half (GUI contract 1.22).
 *
 * Deliberately thin: one panel, one title-bar item, two commands. Everything it
 * shows comes from the server half through RPC (`server-rpc` capability), so the
 * renderer never holds a Perun token and never talks to Perun's HTTP API.
 *
 * Two rules it keeps, both from the PRD:
 *
 *  - **Push first, poll as the net.** `Server.OnEvent` delivers this plugin's own
 *    RPC events (`rpc.perun.state`, `rpc.perun.run.tail`) to the window, so a run
 *    that prints a line shows it without waiting for a timer. The timer stays at a
 *    slow 30 s because those subscriptions are live-only: an event emitted while
 *    the window was disconnected is simply gone, and a panel that trusted push
 *    alone would freeze silently. The panel says which one it is currently using.
 *  - **The mutations are the operator's.** Answering an ask and stopping this
 *    session's run both go through the server half to Perun's own endpoints.
 *    Nothing here writes a file or opens a session.
 */

import plugin from "@opencode/plugin";
import ui from "@opencode/ui";

const RPC = "perun";
/** The net: RPC events are live-only, so a slow reconcile closes the gaps. */
const NET_MS = 30_000;
/** A burst of events must not become a burst of RPC calls. */
const COALESCE_MS = 250;
/** No push for this long and the panel admits it is polling. */
const LIVE_MS = 90_000;
const TAIL_LINES = 10;
const TAIL_BUFFER = 40;

type Status = "offline" | "idle" | "working" | "waiting" | "stale";

interface Overview {
  status: Status;
  projects: number;
  activeRuns: number;
  attention: number;
  spend: string;
  paused: string[];
  detail: string;
  /** The dashboard's inbox URL, built by the server half (empty offline). */
  dashboard: string;
  seq: number;
  /** App runs waiting for this window to open their session tab. */
  appOpen: AppOpen[];
}

interface AppOpen {
  runUid: string;
  slug: string;
  sessionId: string;
  requestedAt: number;
}

interface ProjectView {
  slug: string | null;
  name: string | null;
  paused: boolean;
  runUid: string | null;
}

interface InboxItem {
  id: number;
  kind: string;
  title: string;
  /** The question itself, redacted and truncated by the server half. */
  body: string;
  ageSeconds: number;
  targetKind: string;
  targetId: string;
  /** The card's own buttons, when it offers any (permissions/proposals do not). */
  options: string[];
  /** Dashboard URL for this inbox, built server-side (empty when offline). */
  link: string;
}

interface CheckItem {
  name: string;
  lastStatus: string;
  lastRunAt: number | null;
}

interface TailLine {
  seq: number;
  at: number;
  kind: string;
  text: string;
}

interface TailPage {
  lines?: TailLine[];
  cursor?: string;
  open?: boolean;
  reason?: string;
}

const EMPTY: Overview = {
  status: "offline",
  projects: 0,
  activeRuns: 0,
  attention: 0,
  spend: "",
  paused: [],
  detail: "connecting…",
  dashboard: "",
  seq: 0,
  appOpen: [],
};

const EMPTY_PROJECT: ProjectView = { slug: null, name: null, paused: false, runUid: null };

const LABEL: Record<Status, string> = {
  offline: "Perun off",
  idle: "Perun",
  working: "Perun · working",
  waiting: "Perun · waiting",
  stale: "Perun · no reply",
};

const BADGE: Record<Status, string> = {
  offline: "offline",
  idle: "idle",
  working: "working",
  waiting: "attention",
  stale: "stale",
};

/**
 * The status word, and the badge, for a value that is data rather than a type.
 *
 * The snapshot arrives as JSON across an RPC boundary, so `status` can be
 * anything: a field renamed upstream, an error envelope, a partial payload from
 * a server that is still starting. `LABEL[unknown]` is `undefined`, and the host
 * renders `undefined` as `ui.text(null)`, which throws — one missing word took
 * the whole panel down instead of showing a wrong one. Every read of the two
 * maps goes through here so that cannot happen again.
 */
function statusLabel(status: unknown): string {
  return LABEL[status as Status] ?? "Perun";
}

function statusBadge(status: unknown): string {
  return BADGE[status as Status] ?? "unknown";
}

/** Diagnostics go to the host's stderr, which is where a plugin's own errors land. */
const log = (message: string): void => {
  try {
    if (typeof console !== "undefined") console.error(message);
  } catch {
    // A window with no console is not a reason to fail a render.
  }
};

/**
 * The RPC result, whatever envelope the transport put it in.
 *
 * `/api/rpc/<plugin>/<method>` answers `{ "output": <the method's return value> }`
 * - the same envelope code mode uses - and `Server.RpcAsync` hands that body back
 * as `json`. Reading the envelope as if it were the result is what made every
 * field `undefined`: the panel crashed on `ui.text(null)`, and the pending app run
 * was never seen because `overview.appOpen` did not exist. A build that answers the
 * bare value is accepted too, so the unwrapping lives here instead of at thirteen
 * call sites.
 */
function unwrap<T>(json: unknown): T | null {
  if (json === null || json === undefined) return null;
  if (typeof json === "object") {
    const holder = json as Record<string, unknown>;
    if ("output" in holder) return (holder.output ?? null) as T | null;
  }
  return json as T;
}

/**
 * The snapshot, made safe to render: anything missing keeps its default.
 *
 * Copying only the fields this file knows about is what turns a partial payload
 * into a partial panel rather than an exception. A payload that carries no
 * readable `status` is reported once, so the next surprise leaves a trace in the
 * app's stderr instead of a stack trace where the operator expected a panel.
 */
function normaliseOverview(raw: unknown): Overview {
  const payload = (raw && typeof raw === "object" ? raw : {}) as Partial<Overview>;
  const known = typeof payload.status === "string" && payload.status in LABEL;
  if (!known) {
    let shown = "";
    try {
      shown = JSON.stringify(raw ?? null).slice(0, 400);
    } catch {
      shown = String(raw);
    }
    log(`[perun] unexpected overview payload: ${shown}`);
  }
  return {
    ...EMPTY,
    ...payload,
    status: known ? (payload.status as Status) : "stale",
    detail: known ? String(payload.detail ?? "") : "Perun answered with a snapshot this build cannot read",
    paused: Array.isArray(payload.paused) ? payload.paused : [],
    appOpen: Array.isArray(payload.appOpen) ? payload.appOpen : [],
  };
}

/** What a stopped tail says, in words instead of a bare flag. */
const STOP_TEXT: Record<string, string> = {
  ended: "run ended",
  evicted: "tail frozen · another run is streaming",
  "unknown-run": "run not found",
  unreachable: "Perun unreachable",
};

export default plugin.defineWindow((ctx) => {
  const Server = ctx.GetService("Server");
  const Layout = ctx.GetService("Layout");
  const Tabs = ctx.GetService("Tabs");
  const Servers = ctx.GetService("Servers");
  const System = ctx.GetService("System");
  const Toast = ctx.GetService("Toast");
  const Dialog = ctx.GetService("Dialog");
  const Sessions = ctx.GetService("Sessions");

  const changed = ctx.CreateSignal();
  /** The reply field: host-owned text that survives a hot reload. */
  const replyEditor = ctx.CreateEditor();

  let overview: Overview = EMPTY;
  let project: ProjectView = EMPTY_PROJECT;
  let inbox: InboxItem[] = [];
  let checks: CheckItem[] = [];
  let tail: TailLine[] = [];
  let tailCursor = "";
  let tailRunUid = "";
  let tailStop = "";
  let lastError = "";
  let lastPushAt = 0;
  let sending = false;
  /** A Stop is in flight: the button says so and cannot be pressed twice. */
  let stopping = false;
  /** The ask being answered: 0 means "the newest one", which is the default. */
  let selectedAsk = 0;
  let timer: ReturnType<typeof setInterval> | null = null;
  let coalesce: ReturnType<typeof setTimeout> | null = null;
  let inFlight = false;
  let mounted = false;
  let directory = "";
  let sessionId = "";
  /** App runs this window already opened, so one poll cannot open two tabs. */
  const openedRuns = new Set<string>();

  /**
   * Push: the server half already emits these, coalesced on its side. Subscribing
   * to the prefixed type is the documented way in — `Server.OnEvent` matches the
   * start of an event's type, and RPC events arrive as `rpc.<id>.<name>`.
   */
  Server.OnEvent("rpc.perun.state").Connect(() => {
    lastPushAt = Date.now();
    scheduleRefresh();
  });
  Server.OnEvent("rpc.perun.run.tail").Connect(() => {
    lastPushAt = Date.now();
    scheduleRefresh();
  });

  /** One refresh per burst, and never two at once. */
  function scheduleRefresh(): void {
    if (!mounted) return;
    if (coalesce) return;
    coalesce = setTimeout(() => {
      coalesce = null;
      void refresh();
    }, COALESCE_MS);
  }

  /** Every panel read goes through here; the renderer never computes state. */
  async function refresh(): Promise<void> {
    if (inFlight) return;
    inFlight = true;
    try {
      const res = await Server.RpcAsync(RPC, "overview", {});
      const body = unwrap<Overview>(res.json);
      if (!res.ok || !body) throw new Error(String(res.error ?? "Perun RPC failed"));
      overview = normaliseOverview(body);

      const where = await Server.RpcAsync(RPC, "projectFor", { directory, sessionId });
      project = unwrap<ProjectView>(where.ok ? where.json : null) ?? EMPTY_PROJECT;

      const asked = await Server.RpcAsync(RPC, "attention", { limit: 5 });
      inbox = unwrap<{ items?: InboxItem[] }>(asked.ok ? asked.json : null)?.items ?? [];
      // A selected ask that was answered elsewhere must fall back to the newest.
      if (selectedAsk && !inbox.some((item) => item.id === selectedAsk)) selectedAsk = 0;

      // Checks are the project's own declared commands: the card shows their last
      // result, which is the one thing about "is this project healthy" Perun
      // already knows and the panel can answer without guessing.
      if (project.slug) {
        const passed = await Server.RpcAsync(RPC, "checks", { slug: project.slug });
        checks = unwrap<{ checks?: CheckItem[] }>(passed.ok ? passed.json : null)?.checks ?? [];
      } else {
        checks = [];
      }

      // The tail follows the run this session owns: never an arbitrary global one,
      // because the panel is a session surface. The cursor is kept here so a poll
      // drains the stream instead of re-reading the same ring every 30 s.
      const runUid = project.runUid ?? "";
      if (runUid !== tailRunUid) {
        tailRunUid = runUid;
        tailCursor = "";
        tail = [];
        tailStop = "";
      }
      if (runUid) {
        const page = await Server.RpcAsync(RPC, "runTail", { runUid, cursor: tailCursor, limit: 40 });
        const batch = unwrap<TailPage>(page.ok ? page.json : null);
        if (batch) {
          if (batch.lines?.length) tail = [...tail, ...batch.lines].slice(-TAIL_BUFFER);
          tailCursor = batch.cursor ?? tailCursor;
          tailStop = batch.open ? "" : String(batch.reason ?? "");
        }
      }
      lastError = "";
      claimAppOpens();
    } catch (error) {
      lastError = String((error as Error)?.message ?? error);
    } finally {
      inFlight = false;
      changed.Fire();
    }
  }

  /**
   * Open the session tab for an app run the operator started from the dashboard.
   *
   * This is the last hop of "Run in the OpenCode app": Perun creates the
   * session and records the run, the panel sees it pending, and the window
   * opens it. Opening a tab is the window's own business (no capability, no
   * file, no session change), and the ack is what keeps a later poll from
   * reopening a tab the operator has since closed.
   */
  function claimAppOpens(): void {
    const pending = Array.isArray(overview.appOpen) ? overview.appOpen : [];
    for (const entry of pending.slice(0, 2)) {
      if (!entry?.sessionId || openedRuns.has(entry.runUid)) continue;
      openedRuns.add(entry.runUid);
      if (openSessionTab(entry.sessionId)) {
        void ackAppOpen(entry.runUid, true, "");
      } else {
        // Keep it pending on Perun's side and try again on the next poll: the
        // app may still be starting, or the session may not be listed yet.
        openedRuns.delete(entry.runUid);
      }
    }
  }

  /** Open or focus a session tab, on whichever server actually has it. */
  function openSessionTab(session: string): boolean {
    const attempts: Array<() => string | null | undefined> = [
      () => Tabs.Open({ sessionId: session }),
      () => Tabs.Open({ sessionId: session, server: "local" }),
    ];
    for (const info of (() => {
      try {
        return Servers.List() || [];
      } catch {
        return [];
      }
    })()) {
      const key = (info as { key?: string })?.key;
      if (key) attempts.push(() => Tabs.Open({ sessionId: session, server: key }));
    }
    for (const attempt of attempts) {
      try {
        if (attempt()) return true;
      } catch {
        /* the next server, or none */
      }
    }
    return false;
  }

  async function ackAppOpen(runUid: string, opened: boolean, reason: string): Promise<void> {
    try {
      const res = await Server.RpcAsync(RPC, "appOpenAck", { runUid, opened, reason });
      const out = unwrap<{ ok?: boolean }>(res.json);
      // An ack that did not land leaves the run pending on our side, so the next
      // poll offers the tab again instead of a closed tab being reopened forever.
      if (!res.ok || out?.ok === false) openedRuns.delete(runUid);
    } catch (error) {
      // A failed ack is a retry, not a crash: keep the run pending on our side.
      openedRuns.delete(runUid);
      lastError = String((error as Error)?.message ?? error);
    }
  }

  /** The ask the answer controls target: the one selected, else the newest. */
  function currentAsk(): InboxItem | undefined {
    if (!inbox.length) return undefined;
    return inbox.find((item) => item.id === selectedAsk) ?? inbox[0];
  }

  /** Answer the selected ask. The only call here that changes anything, and it is the operator's. */
  async function reply(text: string): Promise<void> {
    const target = currentAsk();
    const body = text.trim();
    if (!target || !body || sending) return;
    sending = true;
    changed.Fire();
    try {
      const res = await Server.RpcAsync(RPC, "attentionReply", { id: target.id, text: body });
      const out = unwrap<{ ok?: boolean; reason?: string }>(res.ok ? res.json : null);
      if (out?.ok) {
        replyEditor.SetText("");
        selectedAsk = 0;
        lastError = "";
      } else {
        // A refusal is a state, not a crash: show Perun's own words.
        lastError = out?.reason || String(res.error ?? "reply refused");
      }
    } catch (error) {
      lastError = String((error as Error)?.message ?? error);
    } finally {
      sending = false;
      await refresh();
    }
  }

  /**
   * Pick one of a card's buttons.
   *
   * Text cannot express these: a typed answer to a permission card is a
   * rejection, and a proposal refuses text. "Always" is a standing rule, so it
   * asks the operator a second question first - Perun refuses it without that
   * confirmation, and so does this.
   */
  async function choose(target: InboxItem, option: string): Promise<void> {
    if (sending) return;
    const persistent = option.trim().toLowerCase() === "always";
    if (persistent) {
      const yes = await Dialog.ConfirmAsync({
        title: "Always allow this?",
        body: "Perun records a standing rule for this project, not just this request.",
        confirmLabel: "Always allow",
      });
      if (!yes) return;
    }
    sending = true;
    changed.Fire();
    try {
      const res = await Server.RpcAsync(RPC, "attentionChoose", {
        id: target.id, option, confirm: persistent,
      });
      const out = unwrap<{ ok?: boolean; reason?: string }>(res.ok ? res.json : null);
      if (out?.ok) {
        selectedAsk = 0;
        lastError = "";
        Toast.Success("Answered", short(target.title || target.kind || "ask"));
      } else {
        lastError = out?.reason || String(res.error ?? "that choice was refused");
      }
    } catch (error) {
      lastError = String((error as Error)?.message ?? error);
    } finally {
      sending = false;
      await refresh();
    }
  }

  /**
   * Stop the run this session is working in.
   *
   * The dashboard card's Stop, in the window. Perun owns what it means - cancel a
   * headless run, close the terminal it opened, interrupt an app session's turn
   * and leave every tab open - and the panel only ever stops *this* session's run,
   * so a stray click cannot end work in another project.
   *
   * The reply is shown as it is: an idle app chat has nothing to interrupt, and
   * "Stop requested" for a chat that was not working is what reads as a broken
   * button.
   */
  async function stopRun(runUid: string): Promise<void> {
    const uid = String(runUid ?? "").trim();
    if (!uid || stopping) return;
    stopping = true;
    // `refresh()` clears `lastError` on a successful read, so a refusal has to be
    // held here and put back after it: the operator must not lose the sentence
    // that says why Stop did nothing.
    let problem = "";
    changed.Fire();
    try {
      const res = await Server.RpcAsync(RPC, "runStop", { runUid: uid });
      const out = unwrap<{
        ok?: boolean;
        cancelled?: boolean;
        via?: string;
        interrupted?: boolean;
        idle?: boolean;
        reason?: string;
      }>(res.ok ? res.json : null);
      if (out && out.ok !== false) {
        lastError = "";
        // Only an app run can leave work behind: its Stop interrupts a turn. A
        // terminal or headless stop closed what Perun launched, so `interrupted`
        // is simply false there. `idle` is the one outcome that means "nothing was
        // running"; anything else from the app is a failure, shown as one.
        if (out.via !== "app") {
          Toast.Success("Stopped", "The run is no longer active");
        } else if (out.interrupted) {
          Toast.Success("Stopped", "The app session's turn was interrupted; every tab stays open");
        } else if (out.idle) {
          Toast.Success("Stopped", "That chat was idle; Perun stopped tracking the run");
        } else {
          Toast.Error(
            "Stop failed",
            String(out.reason || "Perun stopped tracking the run but could not interrupt the session"),
          );
        }
      } else {
        problem = out?.reason || String(res.error ?? "the stop was refused");
      }
    } catch (error) {
      problem = String((error as Error)?.message ?? error);
    } finally {
      stopping = false;
      await refresh();
      if (problem) lastError = problem;
    }
  }

  /**
   * The palette's Stop: the run of the session this window shows.
   *
   * The panel knows its session from `render`; a command has no props, so it asks
   * the host which session is routed and lets the server half decide whether that
   * session owns a run. It declines politely when there is nothing to stop rather
   * than stopping some other project's work.
   */
  async function stopRouted(): Promise<void> {
    const routed = Sessions.Routed();
    const sid = String(routed?.id ?? sessionId ?? "");
    const dir = String(routed?.directory ?? directory ?? "");
    if (!sid) {
      Toast.Info("Perun: nothing to stop", "No session is open in this window");
      return;
    }
    let uid = "";
    try {
      const where = await Server.RpcAsync(RPC, "projectFor", { directory: dir, sessionId: sid });
      uid = String(unwrap<ProjectView>(where.ok ? where.json : null)?.runUid ?? "");
    } catch (error) {
      lastError = String((error as Error)?.message ?? error);
      return;
    }
    if (!uid) {
      Toast.Info(
        "Perun: nothing to stop",
        "This session was not started by Perun, so the app's own stop key applies",
      );
      return;
    }
    await stopRun(uid);
  }

  /**
   * Open a Perun page in the app's own browser pane, reusing the tab that already
   * shows it.
   *
   * `System.OpenExternal` is the wrong tool for a page this window owns: the OS
   * browser reads every call as "open this URL", so a second click is a second tab
   * and the operator ends up hunting for the dashboard they already had open. The
   * app's pane keeps one page per session and can select it — `Show()` brings the
   * tab that is already there to the front and only a first click creates one.
   *
   * The test is the origin, not the whole URL: every Perun page is one document with
   * a hash route, so `#/attention` and `#/runs` are the same tab on a different route
   * — navigate the reused tab instead of opening a second copy of the app.
   *
   * The system browser stays as the fallback for a build with no browser engine, and
   * for a pane that refuses the URL, so the button always does something.
   */
  function openDashboard(link: string): void {
    if (!link) return;
    const toSystem = (why: string): void => {
      // The pane is the only surface that can focus a page it already has; the OS
      // browser opens another tab on every call. Say why we left, so a build that
      // refuses the capability is visible in the plugin console instead of
      // looking like a button that ignores its second press.
      log(`dashboard: opening in the system browser (${why})`);
      System.OpenExternal(link);
    };
    try {
      // Opening a page is the host's `browser` contract, not `Browser.OpenAsync`:
      // the contract answers *which* session may take a page (`canOpen`), and a
      // null from `OpenAsync` says nothing about why. `open` is the documented way
      // in and takes the session explicitly.
      const contracts = (ctx as any).GetService("Contracts");
      const live = contracts ? contracts.Use("browser") : null;
      const page = live && typeof live.Get === "function" ? live.Get() : null;
      const browser = (ctx as any).GetService("Browser");
      const layout = (ctx as any).GetService("Layout");
      const routed = String((Sessions as any)?.Routed?.()?.id ?? "");

      // The tab lives in one session's side region, so reuse is scoped to that
      // session: a dashboard opened while working on project A must not be dragged
      // into project B's pane. Without props (the settings page) the routed session
      // is the one the operator is looking at, and the host only takes a page for a
      // session it has attached, so the first candidate that qualifies wins.
      const candidates = [sessionId, routed].filter((id) => !!id) as string[];
      const attached = (id: string): boolean =>
        !page || typeof page.attached !== "function" || page.attached(id) !== false;
      const target = candidates.find(attached) ?? candidates[0] ?? "";

      const addressOf = (candidate: any): string =>
        String((typeof candidate.Url === "function" ? candidate.Url() : candidate.url) ?? "");
      const titleOf = (candidate: any): string =>
        String((typeof candidate.Title === "function" ? candidate.Title() : candidate.title) ?? "");
      const openOf = (candidate: any): boolean =>
        typeof candidate.IsOpen === "function" ? candidate.IsOpen() !== false : candidate.open !== false;
      const isDashboard = (candidate: any): boolean =>
        sameSite(addressOf(candidate), link) || /perun/i.test(titleOf(candidate));

      // This session's side-region tabs, by name (`browser:4`), and a record for each.
      // A closed one is listed with no address — the reason matching by URL alone
      // never found the tab that was already there.
      const stored: string[] = target && layout && typeof layout.StoredPanels === "function"
        ? ((layout.StoredPanels(target) ?? []) as unknown[])
          .map(String)
          .filter((key: string) => key.startsWith("browser:"))
        : [];
      const infos: any[] = [];
      const available = (): boolean =>
        !!browser && typeof browser.Available === "function" && browser.Available();
      if (target && available()) {
        try { infos.push(...(((browser.List(target, stored) ?? []) as any[]))); } catch { /* no stored list */ }
      }
      const livePages: any[] = [];
      if (available()) {
        try { livePages.push(...((browser.Tabs(target) ?? []) as any[])); } catch { /* no live list */ }
        try { livePages.push(...(((browser.Tabs() ?? []) as any[]))); } catch { /* ditto */ }
      }

      // Which tab is the dashboard here, remembered by name for this session: a closed
      // tab cannot be recognised by address, and guessing from "there is only one" alone
      // would steal a tab the operator is using for something else.
      const store = (ctx as any).GetService("Store");
      const memory = store && typeof store.SessionValue === "function"
        ? store.SessionValue("dashboard.tab", "")
        : null;
      const remembered = target && memory ? String(memory.Get(target) ?? "") : "";
      const remember = (key: string): void => {
        if (!key || !target || !memory) return;
        try { memory.Set(target, key); } catch { /* a full store is not a wrong answer */ }
      };
      const ours = stored.filter((_key, index) => infos[index] && isDashboard(infos[index]));
      const key = remembered && stored.includes(remembered)
        ? remembered
        // A closed tab is listed by name, and its record may carry no title either:
        // when the session's side region holds exactly one browser tab, that tab is the
        // dashboard this button opened, and selecting it is still better than adding one.
        : ours.length === 1 ? ours[0] : stored.length === 1 ? stored[0] : "";

      // 1. A page that is open right now: navigate it when the route differs (every
      // Perun page is one document with a hash route) and bring its tab forward.
      const at = infos.findIndex((info) => info && openOf(info) && sameSite(addressOf(info), link));
      const open = at >= 0
        ? infos[at]
        : livePages.find((candidate) => candidate && sameSite(addressOf(candidate), link)) ?? null;
      if (open) {
        const known = at >= 0 ? stored[at] || "" : "";
        if (known) remember(known);
        const address = addressOf(open);
        const tab = typeof open.Navigate === "function" ? open : null;
        if (tab) {
          if (address !== link && typeof tab.Navigate === "function") tab.Navigate(link);
          tab.Show({ sessionId: target });
          return;
        }
      }

      // 2. The tab exists but its page is not running (after a restart, say): selecting
      // its tab is what starts it, and is the only way to bring back the tab that is
      // already there instead of adding one.
      if (key && layout && typeof layout.OpenPanel === "function") {
        try {
          layout.OpenPanel(key, { sessionId: target || undefined, mode: "select" });
          const started = available() && typeof browser.Get === "function"
            ? (browser.Get(key) ?? browser.Selected?.(target) ?? browser.Active?.(target) ?? null)
            : null;
          if (started) {
            if (addressOf(started) !== link && typeof started.Navigate === "function") started.Navigate(link);
            started.Show({ sessionId: target });
          }
          remember(key);
          log(`dashboard: selected ${key}`);
          return;
        } catch (error) {
          // A refused panel key is not a reason to leave the window: fall through and
          // open the page, so the press still does something.
          lastError = String((error as Error)?.message ?? error);
        }
      }

      // 3. Nothing to reuse: open the page, then learn the name the host gave its tab so
      // the next press can select it instead of opening another.
      if (page && target && page.canOpen(target)) {
        // A press is the sign of intent the engine waits for, so it is running by the
        // time the tab asks for its first paint.
        if (browser && typeof browser.Prepare === "function") browser.Prepare(20);
        page.open(target, link);
        if (layout && typeof layout.StoredPanels === "function") {
          try {
            const after = ((layout.StoredPanels(target) ?? []) as unknown[])
              .map(String)
              .filter((name: string) => name.startsWith("browser:"));
            const fresh = after.find((name: string) => !stored.includes(name));
            if (fresh) remember(fresh);
          } catch { /* learned on the next press instead */ }
        }
        log(`dashboard: opened ${link} (${stored.length} stored tab(s) [${stored.join(", ")}], ${infos.length} listed, ${livePages.length} live)`);
        return;
      }

      if (!page) {
        toSystem(`no browser contract (${live ? live.State() : "no Contracts service"})`);
      } else if (!target) {
        toSystem("no session to open a page in");
      } else if (typeof page.canOpen !== "function") {
        toSystem("this build's browser contract cannot open pages");
      } else {
        toSystem(`the session cannot take a page (attached ${attached(target)})`);
      }
      return;
    } catch (error) {
      lastError = String((error as Error)?.message ?? error);
      toSystem(`the browser contract raised: ${lastError}`);
    }
  }

  /** Scheme, host and port: one document, whatever its hash route. */
  function sameSite(left: string, right: string): boolean {
    return originOf(left) !== "" && originOf(left) === originOf(right);
  }

  function originOf(url: string): string {
    const match = /^([a-z][a-z0-9+.-]*:\/\/[^/?#]+)/i.exec(String(url ?? "").trim());
    return match ? match[1].toLowerCase() : "";
  }

  function startPolling(): void {
    if (timer) return;
    void refresh();
    timer = setInterval(() => void refresh(), NET_MS);
  }

  // The title bar is a surface of its own, so the first read (and the timer that
  // keeps it honest) starts with the window, not with the panel's render. Without
  // this the pill sat on "Perun off" forever whenever the panel was never opened.
  startPolling();

  function live(): boolean {
    return Date.now() - lastPushAt < LIVE_MS;
  }

  ctx.AddPanel({
    id: "perun",
    title: "Perun",
    // The launcher card's second line: what opening this panel buys.
    description: "This session's run, the operator inbox and the project's checks.",
    icon: "activity",
    render: (view: any, props: any) => {
      directory = String(props?.directory ?? directory ?? "");
      sessionId = String(props?.sessionId ?? sessionId ?? "");
      mounted = true;
      // Idempotent: the window already started it, this only covers a panel that
      // mounted before the setup body finished.
      startPolling();
      void refresh();
      const mode = live() ? "live" : "poll";
      const target = currentAsk();
      return view.Memo(
        "perun-panel",
        [
          overview.seq,
          overview.status,
          project.slug,
          project.paused ? 1 : 0,
          inbox.length,
          inbox[0]?.id ?? 0,
          selectedAsk,
          checks.map((check) => `${check.name}:${check.lastStatus}`).join(","),
          tail.at(-1)?.seq ?? 0,
          tailStop,
          mode,
          sending,
          stopping,
          project.runUid ?? "",
          lastError,
        ].join(":"),
        () =>
          ui.col({ w: "full", pad: 12, gap: 10, fill: "bg-base" }, [
            ui.row({ align: "center", gap: 8 }, [
              ui.badge({
                text: statusBadge(overview.status),
                ...(overview.status === "waiting" ? { variant: "accent" } : {}),
              }),
              ui.text(statusLabel(overview.status), { size: 13, weight: "medium" }),
              ui.text(mode === "live" ? "live" : "polling", {
                size: 11,
                color: mode === "live" ? "status-success" : "text-weak",
              }),
            ]),
            ui.text(projectLine(project), { size: 12, color: project.paused ? "status-warning" : "text-weak" }),
            ...(otherPaused(project)
              ? [ui.text(otherPaused(project), { size: 11, color: "status-warning" })]
              : []),
            ui.text(overview.detail || "…", { size: 12, color: "text-weak" }),
            ui.col({ gap: 4 }, [
              row("projects", String(overview.projects)),
              row("active runs", String(overview.activeRuns)),
              row("attention", String(overview.attention)),
              ...(overview.spend ? [row("spend 24h", overview.spend)] : []),
            ]),
            ...(checks.length ? [checkList(checks)] : []),
            ...(inbox.length ? [waitingOnYou(view, inbox, overview.attention)] : []),
            ...(target ? [answerControls(view, target)] : []),
            ...(tail.length ? [liveTail(tail, tailStop)] : []),
            ...(lastError ? [ui.text(lastError, { size: 11, color: "status-danger" })] : []),
            ui.row({ gap: 8, wrap: true }, [
              ui.button({
                text: "Refresh",
                size: "small",
                onPress: view.Handler(() => void refresh()),
              }),
              // Stop belongs where the counts are, and only when this session
              // owns a run. A chat started inside the app has none: Perun has
              // nothing to stop, so the app's own stop key is the honest answer.
              ...(project.runUid
                ? [
                    ui.button({
                      text: stopping ? "Stopping…" : "Stop this run",
                      size: "small",
                      variant: "danger",
                      disabled: stopping,
                      onPress: view.Handler(() => void stopRun(project.runUid ?? "")),
                    }),
                  ]
                : []),
              ...(overview.dashboard
                ? [
                    ui.button({
                      text: "Dashboard",
                      size: "small",
                      variant: "ghost",
                      onPress: view.Handler(() => openDashboard(overview.dashboard)),
                    }),
                  ]
                : []),
            ]),
          ]),
      );
    },
  });

  ctx.AddTitlebarItem({
    id: "perun-status",
    alwaysInTitlebar: true,
    show: () => ({ icon: "activity", label: statusLabel(overview.status) }),
    run: () => Layout.TogglePanel("perun"),
  });

  ctx.AddCommand({
    id: "perun-status",
    title: "Perun: status",
    // Not mod+shift+p: the app binds that to `command.palette` (read out of the
    // 2.6.7 binary), so the shortcut would open the palette instead of this
    // command and read as a dead key. `mod+shift+u` is free in its catalog.
    bind: "mod+shift+u",
    slash: { name: "perun" },
    run: () => {
      mounted = true;
      Layout.TogglePanel("perun");
      void refresh();
    },
  });

  ctx.AddCommand({
    id: "perun-refresh",
    title: "Perun: refresh",
    run: () => void refresh(),
  });

  ctx.AddCommand({
    id: "perun-stop",
    title: "Perun: stop this session's run",
    description: "Cancel the run Perun started for this session, or interrupt its app chat's turn",
    keywords: "stop cancel interrupt run kill",
    requiresSession: true,
    run: () => void stopRouted(),
  });

  /**
   * The composer pill: this session's state where the operator is already typing.
   *
   * `show` runs synchronously on every frame, so it reads the snapshot the poller
   * filled instead of waiting on anything, and it stays out of the way: no pill
   * when there is nothing to say about this session.
   */
  ctx.AddComposerPill({
    id: "perun-status",
    show: () => {
      if (overview.status === "offline") return null;
      const waiting = overview.attention;
      const working = overview.status === "working";
      if (!waiting && !working && !project.runUid && !project.paused) return null;
      const label = waiting
        ? `Perun \u00b7 ${waiting} waiting`
        : working ? "Perun \u00b7 working" : "Perun";
      const tone = waiting ? "warning" : working ? "accent" : "";
      return {
        label,
        icon: "activity",
        // Omitted rather than set to undefined: the host serialises these props,
        // and a null tone is not one of its tokens.
        ...(tone ? { tone } : {}),
        title: "Perun",
      };
    },
    run: () => {
      mounted = true;
      Layout.TogglePanel("perun");
      void refresh();
    },
  });

  /**
   * Settings > Plugins > Perun.
   *
   * Read-only on purpose: nothing here changes Perun's configuration, it says
   * what this window is connected to and offers the two exits (the panel, the
   * dashboard). A plugin that edits the product's settings from its own page
   * would be a second, hidden place to configure Perun.
   */
  ctx.AddSettingsPage({
    id: "perun",
    title: "Perun",
    description: "What this window knows about Perun, and where to go next.",
    icon: "activity",
    render: (view: any) => view.Memo(
      "perun-settings",
      [overview.seq, project.slug ?? "", lastError].join(":"),
      () =>
        ui.col({ w: "full", pad: 12, gap: 10, fill: "bg-base" }, [
          ui.row({ align: "center", gap: 8 }, [
            ui.badge({ text: statusBadge(overview.status) }),
            ui.text(statusLabel(overview.status), { size: 13, weight: "medium" }),
          ]),
          ui.text(overview.detail || "…", { size: 12, color: "text-weak" }),
          ui.col({ gap: 4 }, [
            row("projects", String(overview.projects)),
            row("active runs", String(overview.activeRuns)),
            row("attention", String(overview.attention)),
            ...(overview.spend ? [row("spend 24h", overview.spend)] : []),
            ...(project.slug ? [row("this folder", project.slug)] : []),
          ]),
          ui.text(
            "The panel shows this session's run tail, the inbox and the project's checks; "
            + "the title bar and the composer pill read the same snapshot.",
            { size: 11, color: "text-weak" },
          ),
          ui.row({ gap: 8, wrap: true }, [
            ui.button({
              text: "Refresh",
              size: "small",
              onPress: view.Handler(() => void refresh()),
            }),
            ui.button({
              text: "Open the panel",
              size: "small",
              variant: "ghost",
              onPress: view.Handler(() => Layout.TogglePanel("perun")),
            }),
            ...(overview.dashboard
              ? [
                  ui.button({
                    text: "Open the dashboard",
                    size: "small",
                    variant: "ghost",
                    onPress: view.Handler(() => openDashboard(overview.dashboard)),
                  }),
                ]
              : []),
          ]),
          ...(lastError ? [ui.text(lastError, { size: 11, color: "status-danger" })] : []),
        ]),
    ),
  });

  return () => {
    mounted = false;
    if (timer) clearInterval(timer);
    if (coalesce) clearTimeout(coalesce);
    timer = null;
    coalesce = null;
  };

  function row(label: string, value: string) {
    return ui.row({ justify: "between", gap: 8 }, [
      ui.text(label, { size: 12, color: "text-weak" }),
      ui.text(value, { size: 12, weight: "medium" }),
    ]);
  }

  function projectLine(view: ProjectView): string {
    if (!view.slug) return "no Perun project owns this folder";
    const paused = view.paused ? " · work paused" : "";
    return `${view.name ?? view.slug} (${view.slug})${paused}`;
  }

  function short(text: string): string {
    const clean = text.trim();
    return clean.length > 28 ? `${clean.slice(0, 28)}…` : clean;
  }

  /**
   * The inbox: three rows, and any of them can be the one being answered.
   *
   * A list you can read but not pick from turns "answer the second ask" into
   * "answer the first one first", which is why the press is on the row.
   */
  function waitingOnYou(view: any, items: InboxItem[], total: number) {
    const shown = items.slice(0, 3);
    // The count Perun knows, not the size of the page we fetched: with twelve
    // open asks the panel used to say "+2 more".
    const extra = Math.max(0, Math.max(total, items.length) - shown.length);
    const active = currentAsk();
    return ui.col({ gap: 4 }, [
      ui.text("waiting on you", { size: 11, color: "text-weak", weight: "medium" }),
      ...shown.map((item) => {
        const picked = active?.id === item.id;
        return ui.row(
          {
            justify: "between", gap: 8, pad: 4, radius: 4,
            fill: picked ? "surface-selected" : "bg-base",
          },
          {
            key: `ask-${item.id}`,
            onPress: view.Handler(() => { selectedAsk = item.id; changed.Fire(); }),
          },
          [
            ui.text(`${picked ? "\u25b8 " : ""}${item.title || item.kind || "ask"}`, {
              size: 12, weight: picked ? "medium" : "regular",
            }),
            ui.text(age(item.ageSeconds), { size: 11, color: "text-weak" }),
          ],
        );
      }),
      ...(extra
        ? [ui.text(`+${extra} more`, { size: 11, color: "text-weak" })]
        : []),
    ]);
  }

  /**
   * The answer controls for one ask, in the shape that ask accepts.
   *
   * Text cannot express every decision: a permission card decides once/always/
   * deny (a typed answer is a denial carrying the reason), a proposal only
   * approves or rejects, and a card with options means one of those labels.
   */
  function answerControls(view: any, target: InboxItem) {
    const body = collapse(target.body);
    const options = choiceOptions(target);
    return ui.col({ gap: 6 }, [
      ...(body ? [ui.text(body, { size: 11, color: "text-weak" })] : []),
      ...(options.length
        ? [
            ui.row({ gap: 6, align: "center", wrap: true },
              options.map((option) =>
                ui.button({
                  key: `choose-${option.value}`,
                  text: option.label,
                  size: "small",
                  variant: option.variant,
                  disabled: sending,
                  onPress: view.Handler(() => void choose(target, option.value)),
                }))),
          ]
        : []),
      ...(target.targetKind === "proposal"
        ? [ui.text("the decision is the pair above; a written answer cannot land",
                   { size: 11, color: "text-weak" })]
        : [
            ui.row({ gap: 6, align: "center" }, [
              ui.field({
                editor: replyEditor,
                placeholder: target.targetKind === "permission"
                  ? "why this is denied…"
                  : `answer ${short(target.title || target.kind || "ask")}`,
                size: "small",
                readOnly: sending,
                onSubmit: view.Handler((ev: any) => void reply(String(ev?.text ?? replyEditor.Text()))),
              }),
              ui.button({
                text: sending ? "Sending…" : actionLabel(target),
                size: "small",
                variant: target.targetKind === "permission" ? "danger" : "primary",
                disabled: sending,
                onPress: view.Handler(() => void reply(replyEditor.Text())),
              }),
            ]),
          ]),
      ...(target.link
        ? [
            ui.button({
              text: "Open in dashboard",
              size: "small",
              variant: "ghost",
              onPress: view.Handler(() => openDashboard(target.link)),
            }),
          ]
        : []),
    ]);
  }

  /** A card's buttons: its own labels, or the fixed set its kind accepts. */
  function choiceOptions(target: InboxItem): Array<{
    label: string; value: string; variant: "outline" | "primary" | "danger";
  }> {
    if (target.targetKind === "permission") {
      return [
        { label: "Allow once", value: "once", variant: "outline" },
        { label: "Always allow", value: "always", variant: "outline" },
        { label: "Deny", value: "reject", variant: "danger" },
      ];
    }
    if (target.targetKind === "proposal") {
      return [
        { label: "Approve", value: "approve", variant: "primary" },
        { label: "Reject", value: "reject", variant: "danger" },
      ];
    }
    return (Array.isArray(target.options) ? target.options : [])
      .map((label) => ({ label: String(label), value: String(label), variant: "outline" as const }));
  }

  /** The project's declared checks: the one health signal Perun already holds. */
  function checkList(items: CheckItem[]) {
    return ui.col({ gap: 4 }, [
      ui.text("checks", { size: 11, color: "text-weak", weight: "medium" }),
      ...items.slice(0, 4).map((check) =>
        ui.row({ justify: "between", gap: 8 }, [
          ui.text(check.name || "check", { size: 12 }),
          ui.text(checkLine(check), { size: 11, color: checkTone(check) }),
        ]),
      ),
    ]);
  }

  function checkLine(check: CheckItem): string {
    const status = check.lastStatus || "never";
    if (!check.lastRunAt) return status;
    const seconds = Math.max(0, Math.round((Date.now() - check.lastRunAt) / 1000));
    return `${status} \u00b7 ${age(seconds)} ago`;
  }

  function checkTone(check: CheckItem) {
    const status = (check.lastStatus || "").toLowerCase();
    if (status === "ok" || status === "passed") return "status-success";
    if (status === "failed" || status === "timeout" || status === "error") return "status-danger";
    return "text-weak";
  }

  /** Other projects whose autonomous work is paused: a fact this window must not hide. */
  function otherPaused(current: ProjectView): string {
    const others = overview.paused.filter((slug) => slug && slug !== current.slug);
    if (!others.length) return "";
    const shown = others.slice(0, 3).join(", ");
    return others.length > 3
      ? `work paused: ${shown} +${others.length - 3}`
      : `work paused: ${shown}`;
  }

  function liveTail(lines: TailLine[], stop: string) {
    const shown = lines.slice(-TAIL_LINES);
    return ui.col({ gap: 2 }, [
      ui.row({ justify: "between", gap: 8 }, [
        ui.text(`run ${project.runUid}`, { size: 11, color: "text-weak", weight: "medium" }),
        ...(stop
          ? [ui.text(STOP_TEXT[stop] ?? stop, { size: 11, color: "text-weak" })]
          : []),
      ]),
      ...shown.map((line) =>
        ui.text(`${stamp(line.at)} ${line.text}`, {
          size: 11,
          color: line.kind === "error" ? "status-danger" : line.kind === "reasoning" ? "text-weak" : "text-base",
        }),
      ),
    ]);
  }

  function age(seconds: number): string {
    if (seconds < 60) return `${seconds}s`;
    if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
    return `${Math.round(seconds / 3600)}h`;
  }

  /** What the button does, in the words of the card it answers. */
  function actionLabel(target: InboxItem): string {
    // Perun reads a typed answer to a permission card as a rejection carrying
    // the operator's reason, so the button must not be called "Reply".
    return target.targetKind === "permission" ? "Reject with this note" : "Reply";
  }

  /** One paragraph from a redacted body: a sidebar is not a page. */
  function collapse(text: string): string {
    const clean = String(text || "").replace(/\s+/g, " ").trim();
    return clean.length > 160 ? `${clean.slice(0, 160)}…` : clean;
  }

  function stamp(at: number): string {
    const date = new Date(at);
    return Number.isNaN(date.getTime()) ? "--:--:--" : date.toISOString().slice(11, 19);
  }
});
