/**
 * Wire types for the subset of Perun's API this plugin consumes.
 *
 * Field names are Perun's, not ours: the plugin is a projection, so any rename
 * here is a bug the moment `perun/server.py` changes. `test/contract.test.ts`
 * pins the endpoints these shapes come from.
 */

export interface PerunHealth {
  ok: boolean;
  version: string;
  uptime: number;
  projects: number;
  active_runs: string[];
  home: string;
  control?: string;
}

export interface PerunProject {
  id: number;
  slug: string;
  name: string;
  path: string;
  paused?: number | boolean;
  work_paused?: number | boolean;
  model?: string;
  agent?: string;
  /** Present on `/api/projects/{slug}` only. */
  shared?: boolean;
}

export interface PerunRun {
  run_uid: string;
  project_slug?: string;
  project?: string;
  prompt?: string;
  status?: string;
  state?: string;
  phase?: string;
  agent?: string;
  model?: string;
  standalone?: number | boolean;
  opencode_session_id?: string;
  /** "tui" (a terminal Perun opened) or "app" (a session in the OpenCode app). */
  surface?: string;
  /** Set while Perun waits for the app to show an app run's session tab. */
  app_open_at?: string;
  started_at?: string | number;
  finished_at?: string | number | null;
  created_at?: string | number;
}

export interface PerunAttentionItem {
  id: number;
  kind?: string;
  title?: string;
  body?: string;
  target_kind?: string;
  target_id?: string;
  project_slug?: string;
  created_at?: string | number;
  status?: string;
  /** The buttons the card offers (`{label, id?}`), when it offers any. */
  options?: Array<{ label?: string; id?: string; value?: string }>;
}

export interface PerunCheck {
  name: string;
  description?: string;
  command?: string[] | string;
  last_status?: string;
  last_exit_code?: number | null;
  last_run_at?: string | number | null;
}

export interface PerunUsage {
  window_hours: number;
  /** `registry.usage_totals()` shape — token classes and `cost_usd`, not `tokens`/`cost`. */
  totals: {
    sessions?: number;
    tokens_in?: number;
    tokens_out?: number;
    cache_read?: number;
    cost_usd?: number;
    incomplete?: number;
  };
  by_project: Array<{ slug?: string; tokens?: number; cost?: number }>;
  by_provider: Array<{ provider?: string; tokens?: number; cost?: number }>;
}

/** A normalized projection of everything the panel needs. */
export interface PerunState {
  seq: number;
  reachable: boolean;
  health: PerunHealth | null;
  projects: PerunProject[];
  activeRuns: PerunRun[];
  attention: PerunAttentionItem[];
  usage: PerunUsage | null;
  staleHeartbeat: boolean;
  lastEventAt: number;
}

/** One parsed frame from Perun's `/api/stream` SSE endpoint. */
export interface PerunEvent {
  type: string;
  [key: string]: unknown;
}
