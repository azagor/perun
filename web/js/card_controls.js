/* Pure decision for a project card's run control.
 *
 * Kept out of perun.js so `node --test` can cover it (no DOM). The browser gets
 * it as `window.CardControls`; Node gets `module.exports`.
 *
 * The regression this guards against: `projectCard()` used to render **Run**
 * unconditionally and only *add* a Stop button when the active run was not
 * standalone. A dashboard-launched TUI run is always `standalone=1`, so after a
 * Perun restart the card kept its "working" pip and banner (the run row survives
 * and its pid is alive) but its button reverted to Run — the intended flow is
 * Run -> Stop, where Stop closes the terminal Perun opened.
 *
 * So a working card always yields the run's own control:
 *   - idle         -> Run   (open OpenCode in the project directory)
 *   - active run   -> Stop  (cancels a headless run / closes a TUI terminal;
 *                            POST /api/runs/{uid}/cancel, which only ever kills a
 *                            process carrying that run's PERUN_RUN_UID marker)
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    if (root) root.CardControls = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    'use strict';

    /**
     * Describe the single control a card offers.
     *
     * @param {object|null|undefined} run the project's active run, or nothing
     * @returns {{kind: string, uid: string, cls: string, attr: string,
     *            label: string, title: string}}
     */
    function runControlSpec(run) {
        if (!run) {
            return {
                kind: 'run', uid: '', cls: 'btn sm primary', attr: 'data-tui',
                label: '\u25b6 Run',
                title: "Resume the latest TUI chat (use the caret for a new or other session)",
            };
        }
        return {
            kind: 'stop', uid: run.run_uid || '', cls: 'btn sm danger', attr: 'data-stop',
            label: '\u25a0 Stop',
            // A standalone TUI run is one Perun launched in a terminal: Stop is
            // what closes that terminal. An app run has no process of ours, so
            // Stop interrupts the turn and leaves the app open. Never claim it
            // for a run without a window.
            title: surfaceOf(run) === 'app'
                ? 'Stop this app session - interrupts the turn, leaves the app open'
                : (run.standalone ? 'Stop and close this TUI terminal' : 'Cancel this run'),
        };
    }

    /**
     * The attribute a card's run control carries, so a renderer can find and
     * sync it. Never returns the Run attribute for an active run.
     */
    function runControlAttr(run) {
        return runControlSpec(run).attr;
    }

    /**
     * Describe the caret next to an idle card's Run control.
     *
     * The main Run is the fast path (resume the latest session); the caret opens
     * the new/choose menu. An active card has neither.
     *
     * @param {object|null|undefined} run the project's active run
     * @returns {null|{kind: string, uid: string, cls: string, attr: string,
     *                label: string, title: string}}
     */
    function runMenuSpec(run) {
        if (run) return null;
        return {
            kind: 'run-menu', uid: '', cls: 'btn sm ghost', attr: 'data-tui-menu',
            label: '\u25be',
            title: 'Start a new session or choose an existing one',
        };
    }

    /**
     * Describe the optional Focus control for a card's active run.
     *
     * Three surfaces can be raised, and they are not the same thing:
     *   - a tracked TUI run (standalone + a pid) has a terminal window to bring
     *     forward;
     *   - an app run lives in the OpenCode window, which Perun never spawned, so
     *     there is no pid and the process name is the evidence;
     *   - a chat started *inside* the app is not a run at all, but it is still
     *     work in that window and the card offers the same Focus.
     *
     * A headless run has no window, and the server reports whether window
     * activation is supported at all (Windows-only today), so other platforms
     * never show a dead button.
     *
     * @param {object|null|undefined} run the project's active run
     * @param {{focusSupported?: boolean, appSession?: boolean}} [opts]
     * @returns {null|{kind: string, uid: string, cls: string, attr: string,
     *                label: string, title: string}}
     */
    function focusControlSpec(run, opts) {
        const options = opts || {};
        if (options.focusSupported === false) return null;
        if (options.appSession) {
            return {
                kind: 'focus-app', uid: '', cls: 'btn sm ghost', attr: 'data-focus-app',
                label: '\u2922 Focus',
                title: 'Bring the OpenCode app to the front',
            };
        }
        if (run && surfaceOf(run) === 'app') {
            return {
                kind: 'focus-app', uid: run.run_uid || '', cls: 'btn sm ghost',
                attr: 'data-focus',
                label: '\u2922 Focus',
                title: 'Bring the OpenCode app to the front',
            };
        }
        if (!run || !run.standalone || !run.pid) return null;
        return {
            kind: 'focus', uid: run.run_uid || '', cls: 'btn sm ghost', attr: 'data-focus',
            label: '\u2922 Focus',
            title: 'Bring this TUI terminal to the front',
        };
    }

    /**
     * A surface name from anything a caller may hold: a project value, an
     * `ide.launch_mode`, a menu id. ``""`` when it names none.
     *
     * @param {*} value
     * @returns {string} "tui" | "vscode" | "app" | ""
     */
    function normalizeSurface(value) {
        const text = String(value || '').trim().toLowerCase();
        if (text === 'app' || text === 'desktop' || text === 'desktop-app'
            || text === 'opencode' || text === 'opencode-app') return 'app';
        if (text === 'vscode' || text === 'vscode-terminal') return 'vscode';
        if (text === 'tui' || text === 'terminal' || text === 'external-terminal') return 'tui';
        return '';
    }

    /**
     * The surface a run or a project uses. Rows carry `surface`; older servers
     * only knew a TUI, so a missing value is a terminal.
     *
     * @param {object|null|undefined} row
     * @returns {string} "tui" | "vscode" | "app"
     */
    function surfaceOf(row) {
        return normalizeSurface(row && row.surface) || 'tui';
    }

    /**
     * The surface a project's Run opens, with the same ladder the service uses
     * (`perun/chat_surface.py`): project choice, the legacy VS Code link, the
     * settings default, then a terminal. A surface that cannot work degrades
     * to a terminal here too, so the card never launches something impossible.
     *
     * @param {object|null|undefined} project
     * @param {{default?: string, appAvailable?: boolean}} [opts]
     * @returns {{surface: string, source: string, reason: string}}
     */
    function resolveSurface(project, opts) {
        const options = opts || {};
        const p = project || {};
        const ide = (p.ide && typeof p.ide === 'object') ? p.ide : {};
        const linked = !!ide.vscode_linked;
        const normalize = normalizeSurface;
        const legacy = (linked && normalize(ide.launch_mode) === 'vscode') ? 'vscode' : '';
        const rungs = [
            [p.chat_surface, 'project'],
            [legacy, 'legacy'],
            [options.default, 'default'],
        ];
        for (const [raw, source] of rungs) {
            const surface = normalize(raw);
            if (!surface) continue;
            if (surface === 'vscode' && !linked) {
                return { surface: 'tui', source, reason: 'VS Code is not linked for this project' };
            }
            if (surface === 'app' && options.appAvailable === false) {
                return { surface: 'tui', source, reason: 'the OpenCode app is not installed' };
            }
            return { surface, source, reason: '' };
        }
        return { surface: 'tui', source: 'fallback', reason: '' };
    }

    /**
     * Chats the operator is running inside the app, keyed by project slug.
     *
     * These are not runs: Perun did not start them and cannot stop them, but the
     * card must not call the project idle while its agent works.
     *
     * @param {Array<object>|null|undefined} sessions
     * @param {Array<object>|null|undefined} projects
     * @returns {Map<string, object>}
     */
    function appSessionsBySlug(sessions, projects) {
        const listed = new Set((projects || [])
            .map((p) => p && p.slug)
            .filter(Boolean));
        const bySlug = new Map();
        for (const session of (sessions || [])) {
            const slug = session && session.slug;
            if (!slug || !listed.has(slug) || bySlug.has(slug)) continue;
            bySlug.set(slug, session);
        }
        return bySlug;
    }

    /**
     * Plan the project grid: one card width and the column count.
     *
     * Uses the largest column count that honors the minimum card width, capped
     * at the number of cards and one card's maximum width. Pure so the edge
     * cases (zero-width/hidden grid, one card, few cards, the cap) are tested
     * without a DOM.
     *
     * @param {number} width available grid width in px
     * @param {number} gap flex gap in px
     * @param {number} count number of project cards
     * @param {{min?: number, max?: number}} [opts]
     * @returns {{columns: number, card: number}}
     */
    function gridPlan(width, gap, count, opts) {
        width = Number(width) || 0;
        const rawGap = Number(gap);
        gap = Number.isFinite(rawGap) && rawGap >= 0 ? rawGap : 16;
        count = Number(count) || 0;
        const options = opts || {};
        const min = Number(options.min) || 310;
        const max = Number(options.max) || 520;
        if (width <= 0 || count <= 0) return { columns: 0, card: 0 };
        const maxCols = Math.max(1, Math.floor((width + gap) / (min + gap)));
        const columns = Math.min(maxCols, count);
        const available = width - (columns - 1) * gap;
        const card = Math.min(width, max, Math.floor(available / columns));
        return { columns, card };
    }

    /**
     * Runs whose project the dashboard may list.
     *
     * Hidden projects (the control plane) are absent from the project list on
     * an installed copy, so their runs must not light a card or appear in
     * "Working now" either. The server keeps returning those runs: the restart
     * guard reads them, and the Orchestrator page shows its own chat.
     *
     * @param {Array<object>|null|undefined} runs
     * @param {Array<object>|null|undefined} projects
     * @returns {Array<object>}
     */
    function visibleRuns(runs, projects) {
        const listed = new Set((projects || [])
            .map((p) => p && p.slug)
            .filter(Boolean));
        return (runs || []).filter(
            (r) => r && r.project_slug && listed.has(r.project_slug));
    }

    /**
     * Runs that are working *now*.
     *
     * A TUI run owns a window Perun launched, so its row is the truth: the window
     * is open, the run is live. An app run is a chat opened inside a window Perun
     * never spawned - the row outlives the turn and only Stop or the 24 h stale
     * bound ends it - so the server marks it `working_now: false` while its session
     * is idle. Such a run keeps its Stop (the record is still there to end); it just
     * stops claiming the agent is working.
     *
     * @param {Array<object>|null|undefined} runs
     * @returns {Array<object>}
     */
    function workingRuns(runs) {
        return (runs || []).filter((run) => run && run.working_now !== false);
    }

    /**
     * What to say after Stop, from the server's answer.
     *
     * `/api/runs/{uid}/cancel` answers `{via, cancelled, interrupted, idle, reason}`.
     * `interrupted: false` alone never means "nothing was running": the service may
     * have refused the interrupt, and the turn is then still working in the app. Only
     * `idle` reads that way, and it is the server's word, not a guess from the flag;
     * everything else is reported as a failure carrying Perun's own reason.
     *
     * @param {object|null|undefined} res the cancel response
     * @returns {{text: string, tone: string}} `tone` is "ok" or "err"
     */
    function stopOutcome(res) {
        const body = res || {};
        if (body.via !== 'app') return { text: 'Stop requested', tone: 'ok' };
        if (body.interrupted) {
            return { text: 'Stopped the app session - every tab stays open', tone: 'ok' };
        }
        if (body.idle) {
            return { text: 'That app chat was idle - Perun stopped tracking it', tone: 'ok' };
        }
        const why = String(body.reason || '').trim();
        return {
            text: why
                ? `Perun stopped tracking the run, but could not interrupt the session (${why})`
                : 'Perun stopped tracking the run, but could not interrupt the session',
            tone: 'err',
        };
    }

    return {
        runControlSpec, runControlAttr, runMenuSpec, focusControlSpec,
        surfaceOf, normalizeSurface, resolveSurface, appSessionsBySlug,
        gridPlan, visibleRuns, workingRuns, stopOutcome,
    };
});
