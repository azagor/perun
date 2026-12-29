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
 *  - **The one mutation is the operator's.** Answering an ask posts to Perun's own
 *    attention endpoint through the server half. Nothing here writes a file or
 *    touches a session.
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
  /** Dashboard URL for this inbox, built server-side (empty when offline). */
  link: string;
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

  const changed = ctx.CreateSignal();
  /** The reply field: host-owned text that survives a hot reload. */
  const replyEditor = ctx.CreateEditor();

  let overview: Overview = EMPTY;
  let project: ProjectView = EMPTY_PROJECT;
  let inbox: InboxItem[] = [];
  let tail: TailLine[] = [];
  let tailCursor = "";
  let tailRunUid = "";
  let tailStop = "";
  let lastError = "";
  let lastPushAt = 0;
  let sending = false;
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
      if (!res.ok || !res.json) throw new Error(String(res.error ?? "Perun RPC failed"));
      overview = res.json as Overview;

      const where = await Server.RpcAsync(RPC, "projectFor", { directory, sessionId });
      project = where.ok && where.json ? (where.json as ProjectView) : EMPTY_PROJECT;

      const asked = await Server.RpcAsync(RPC, "attention", { limit: 5 });
      inbox = asked.ok && asked.json ? ((asked.json as { items?: InboxItem[] }).items ?? []) : [];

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
        if (page.ok && page.json) {
          const batch = page.json as TailPage;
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
      if (!res.ok) openedRuns.delete(runUid);
    } catch (error) {
      // A failed ack is a retry, not a crash: keep the run pending on our side.
      openedRuns.delete(runUid);
      lastError = String((error as Error)?.message ?? error);
    }
  }

  /** Answer the top ask. The only call here that changes anything, and it is the operator's. */
  async function reply(text: string): Promise<void> {
    const target = inbox[0];
    const body = text.trim();
    if (!target || !body || sending) return;
    sending = true;
    changed.Fire();
    try {
      const res = await Server.RpcAsync(RPC, "attentionReply", { id: target.id, text: body });
      const out = res.ok && res.json ? (res.json as { ok?: boolean; reason?: string }) : null;
      if (out?.ok) {
        replyEditor.SetText("");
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
      const target = inbox[0];
      return view.Memo(
        "perun-panel",
        [
          overview.seq,
          overview.status,
          project.slug,
          inbox.length,
          inbox[0]?.id ?? 0,
          tail.at(-1)?.seq ?? 0,
          tailStop,
          mode,
          sending,
          lastError,
        ].join(":"),
        () =>
          ui.col({ w: "full", pad: 12, gap: 10, fill: "bg-base" }, [
            ui.row({ align: "center", gap: 8 }, [
              ui.badge({
                text: BADGE[overview.status],
                ...(overview.status === "waiting" ? { variant: "accent" } : {}),
              }),
              ui.text(LABEL[overview.status], { size: 13, weight: "medium" }),
              ui.text(mode === "live" ? "live" : "polling", {
                size: 11,
                color: mode === "live" ? "status-success" : "text-weak",
              }),
            ]),
            ui.text(projectLine(project), { size: 12, color: project.paused ? "status-warning" : "text-weak" }),
            ui.text(overview.detail || "…", { size: 12, color: "text-weak" }),
            ui.col({ gap: 4 }, [
              row("projects", String(overview.projects)),
              row("active runs", String(overview.activeRuns)),
              row("attention", String(overview.attention)),
              ...(overview.spend ? [row("spend 24h", overview.spend)] : []),
            ]),
            ...(inbox.length ? [waitingOnYou(inbox, overview.attention)] : []),
            ...(target
              ? [
                  // The question, not just its title: the panel's one action is
                  // answering, and answering blind is a guess.
                  ...(collapse(target.body)
                    ? [ui.text(collapse(target.body), { size: 11, color: "text-weak" })]
                    : []),
                  // A proposal only accepts its own buttons, and a typed answer to
                  // a permission card *is* a rejection - so say which one this is
                  // instead of letting the label invite the wrong action.
                  ...(target.targetKind === "proposal"
                    ? [ui.text("a proposal needs its own buttons - decide it in the dashboard",
                               { size: 11, color: "status-warning" })]
                    : [
                        ui.row({ gap: 6, align: "center" }, [
                          ui.field({
                            editor: replyEditor,
                            placeholder: target.targetKind === "permission"
                              ? "why this is denied…"
                              : `answer ${short(target.title || target.kind)}`,
                            size: "small",
                            readOnly: sending,
                            onSubmit: view.Handler((ev: any) => void reply(String(ev?.text ?? replyEditor.Text()))),
                          }),
                          ui.button({
                            text: sending ? "Sending…" : actionLabel(target),
                            size: "small",
                            disabled: sending,
                            onPress: view.Handler(() => void reply(replyEditor.Text())),
                          }),
                        ]),
                      ]),
                ]
              : []),
            ...(tail.length ? [liveTail(tail, tailStop)] : []),
            ...(lastError ? [ui.text(lastError, { size: 11, color: "status-danger" })] : []),
            ui.row({ gap: 8 }, [
              ui.button({
                text: "Refresh",
                size: "small",
                onPress: view.Handler(() => void refresh()),
              }),
            ]),
          ]),
      );
    },
  });

  ctx.AddTitlebarItem({
    id: "perun-status",
    alwaysInTitlebar: true,
    show: () => ({ icon: "activity", label: LABEL[overview.status] }),
    run: () => Layout.TogglePanel("perun"),
  });

  ctx.AddCommand({
    id: "perun-status",
    title: "Perun: status",
    bind: "mod+shift+p",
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

  /** The inbox, read-only until the operator types: the reply field is the action. */
  function waitingOnYou(items: InboxItem[], total: number) {
    const shown = items.slice(0, 3);
    // The count Perun knows, not the size of the page we fetched: with twelve
    // open asks the panel used to say "+2 more".
    const extra = Math.max(0, Math.max(total, items.length) - shown.length);
    return ui.col({ gap: 4 }, [
      ui.text("waiting on you", { size: 11, color: "text-weak", weight: "medium" }),
      ...shown.map((item) =>
        ui.row({ justify: "between", gap: 8 }, [
          ui.text(`${item.title || item.kind}`, { size: 12 }),
          ui.text(age(item.ageSeconds), { size: 11, color: "text-weak" }),
        ]),
      ),
      ...(extra
        ? [ui.text(`+${extra} more`, { size: 11, color: "text-weak" })]
        : []),
    ]);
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
