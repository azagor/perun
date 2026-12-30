// Run with: node --test web/js/card_controls.test.js
//
// The regression these guard against: a dashboard-launched TUI run stays
// `standalone=1` across a restart, and the card used to suppress Stop for it
// while Run stayed hardcoded - so an active card offered a second launch.
const test = require('node:test');
const assert = require('node:assert');
const controls = require('./card_controls.js');

const headless = { run_uid: 'abc123', project_slug: 'perun', standalone: 0 };
const tui = { run_uid: 'def456', project_slug: 'perun', standalone: 1 };

test('an idle card offers Run', () => {
    const spec = controls.runControlSpec(null);
    assert.equal(spec.kind, 'run');
    assert.equal(spec.attr, 'data-tui');
    assert.equal(spec.uid, '');
});

test('a headless run can be stopped', () => {
    const spec = controls.runControlSpec(headless);
    assert.equal(spec.kind, 'stop');
    assert.equal(spec.attr, 'data-stop');
    assert.equal(spec.uid, 'abc123');
});

test('a standalone TUI run can be stopped too (closes its terminal)', () => {
    const spec = controls.runControlSpec(tui);
    assert.equal(spec.kind, 'stop');
    assert.equal(spec.attr, 'data-stop');
    assert.equal(spec.uid, 'def456');
    assert.match(spec.title, /close this TUI terminal/i);
});

test('no active run ever yields the Run control', () => {
    for (const run of [headless, tui, { standalone: true }, { standalone: false }]) {
        assert.notEqual(controls.runControlSpec(run).attr, 'data-tui');
        assert.notEqual(controls.runControlAttr(run), 'data-tui');
    }
});

test('standalone is truthy as a number or a boolean', () => {
    for (const run of [tui, { run_uid: 'x', standalone: true }]) {
        assert.match(controls.runControlSpec(run).title, /TUI terminal/);
    }
    for (const run of [headless, { run_uid: 'x', standalone: false }]) {
        assert.equal(controls.runControlSpec(run).title, 'Cancel this run');
    }
});

test('a headless run offers no Focus button', () => {
    assert.equal(controls.focusControlSpec(headless), null);
});

test('a TUI run without a pid offers no Focus button', () => {
    assert.equal(controls.focusControlSpec({ run_uid: 'x', standalone: 1 }), null);
});

test('a TUI run with a pid offers Focus', () => {
    const spec = controls.focusControlSpec({ run_uid: 'def456', standalone: 1, pid: 4242 });
    assert.equal(spec.kind, 'focus');
    assert.equal(spec.attr, 'data-focus');
    assert.equal(spec.uid, 'def456');
    assert.match(spec.title, /terminal/i);
});

test('Focus is hidden where the platform cannot raise a window', () => {
    const run = { run_uid: 'def456', standalone: 1, pid: 4242 };
    assert.equal(controls.focusControlSpec(run, { focusSupported: false }), null);
    assert.ok(controls.focusControlSpec(run, { focusSupported: true }));
});

test('standalone truthiness matches the Stop rule for Focus', () => {
    assert.ok(controls.focusControlSpec({ run_uid: 'x', standalone: true, pid: 1 }));
    assert.equal(controls.focusControlSpec({ run_uid: 'x', standalone: false, pid: 1 }), null);
});

test('only runs whose project is listed are visible', () => {
    const projects = [{ slug: 'a' }];
    const runs = [
        { run_uid: '1', project_slug: 'a' },
        { run_uid: '2', project_slug: 'perun' },  // hidden control plane
        { run_uid: '3' },                          // no project
        null,
    ];
    assert.deepEqual(
        controls.visibleRuns(runs, projects).map((r) => r.run_uid), ['1']);
});

test('visibleRuns tolerates empty inputs', () => {
    assert.deepEqual(controls.visibleRuns(null, null), []);
    assert.deepEqual(controls.visibleRuns([{ run_uid: 'x', project_slug: 'a' }], []), []);
    assert.deepEqual(controls.visibleRuns([null, undefined], [{ slug: 'a' }]), []);
});

test('an app chat that is merely open is awake, not working', () => {
    // A TUI run owns a window Perun launched, so the row is the truth. An app run
    // outlives its turn - Stop or the 24 h stale bound ends it - so the server says
    // per run whether the session is running right now. The row keeps its Stop; it
    // just stops claiming the agent is working.
    const runs = [
        { run_uid: '1', project_slug: 'a', surface: 'tui' },
        { run_uid: '2', project_slug: 'b', surface: 'app', working_now: false },
        { run_uid: '3', project_slug: 'c', surface: 'app', working_now: true },
        { run_uid: '4', project_slug: 'd', surface: 'app' }, // an older server: no opinion
    ];
    assert.deepEqual(controls.workingRuns(runs).map((r) => r.run_uid), ['1', '3', '4']);
    assert.deepEqual(controls.workingRuns(null), []);
    assert.deepEqual(controls.workingRuns([null, undefined]), []);
    // The idle app run is still a run: its Stop must remain exactly as it was.
    assert.equal(controls.runControlSpec(runs[1]).kind, 'stop');
});

test('an idle card offers the new/choose caret next to Run', () => {
    const spec = controls.runMenuSpec(null);
    assert.equal(spec.kind, 'run-menu');
    assert.equal(spec.attr, 'data-tui-menu');
    assert.equal(spec.uid, '');
    assert.match(spec.title, /new session/i);
});

test('an active card offers neither Run nor its caret', () => {
    assert.equal(controls.runMenuSpec(headless), null);
    assert.equal(controls.runMenuSpec(tui), null);
});

test('gridPlan keeps one card width and the maximum columns', () => {
    assert.deepEqual(controls.gridPlan(0, 16, 6), { columns: 0, card: 0 });
    assert.deepEqual(controls.gridPlan(NaN, NaN, 0), { columns: 0, card: 0 });
    assert.deepEqual(controls.gridPlan(1920, 16, 6), { columns: 5, card: 371 });
    assert.deepEqual(controls.gridPlan(1920, 16, 4), { columns: 4, card: 468 });
    assert.deepEqual(controls.gridPlan(1180, 16, 6), { columns: 3, card: 382 });
    assert.deepEqual(controls.gridPlan(700, 16, 3), { columns: 2, card: 342 });
    assert.deepEqual(controls.gridPlan(300, 16, 1), { columns: 1, card: 300 });
    // A single/few cards are capped at 520 rather than filling a huge row.
    assert.deepEqual(controls.gridPlan(1920, 16, 1), { columns: 1, card: 520 });
    assert.deepEqual(controls.gridPlan(1920, 16, 2), { columns: 2, card: 520 });
    // A bad or negative gap falls back to the CSS gap.
    assert.deepEqual(controls.gridPlan(700, 'nope', 3), { columns: 2, card: 342 });
    assert.deepEqual(controls.gridPlan(700, -5, 3), { columns: 2, card: 342 });
});

// ---------------------------------------------------------------- surfaces --
const appRun = { run_uid: 'app789', project_slug: 'perun', standalone: 1, surface: 'app' };

test('an app run is stopped without claiming a terminal', () => {
    const spec = controls.runControlSpec(appRun);
    assert.equal(spec.kind, 'stop');
    assert.equal(spec.attr, 'data-stop');
    assert.match(spec.title, /app/i);
    assert.doesNotMatch(spec.title, /close this TUI terminal/i);
});

test('an app run offers Focus without a pid', () => {
    const spec = controls.focusControlSpec(appRun, { focusSupported: true });
    assert.equal(spec.kind, 'focus-app');
    assert.equal(spec.attr, 'data-focus');
    assert.equal(spec.uid, 'app789');
    assert.match(spec.title, /OpenCode app/i);
});

test('a chat started inside the app offers Focus with no run at all', () => {
    const spec = controls.focusControlSpec(null, { appSession: true, focusSupported: true });
    assert.equal(spec.kind, 'focus-app');
    assert.equal(spec.attr, 'data-focus-app');
    assert.equal(spec.uid, '');
});

test('an app window is not raised where the platform cannot', () => {
    assert.equal(controls.focusControlSpec(null, { appSession: true, focusSupported: false }), null);
});

test('surfaceOf defaults to a terminal for rows written before the column', () => {
    assert.equal(controls.surfaceOf({}), 'tui');
    assert.equal(controls.surfaceOf(null), 'tui');
    assert.equal(controls.surfaceOf({ surface: 'app' }), 'app');
    assert.equal(controls.surfaceOf({ surface: 'vscode' }), 'vscode');
});

test('resolveSurface follows the same ladder as the service', () => {
    // The project's own choice wins.
    assert.equal(controls.resolveSurface({ chat_surface: 'app' }, {}).surface, 'app');
    // Legacy VS Code link, when the project never chose.
    assert.equal(controls.resolveSurface(
        { chat_surface: '', ide: { vscode_linked: true, launch_mode: 'vscode-terminal' } }, {}).surface,
    'vscode');
    // Settings, when neither applies.
    assert.equal(controls.resolveSurface({}, { default: 'app' }).surface, 'app');
    assert.equal(controls.resolveSurface({}, {}).surface, 'tui');
});

test('resolveSurface degrades a surface that cannot work', () => {
    const noLink = controls.resolveSurface({ chat_surface: 'vscode' }, {});
    assert.equal(noLink.surface, 'tui');
    assert.match(noLink.reason, /not linked/i);
    const noApp = controls.resolveSurface({ chat_surface: 'app' }, { appAvailable: false });
    assert.equal(noApp.surface, 'tui');
    assert.match(noApp.reason, /not installed/i);
});

test('appSessionsBySlug only maps listed projects, one row per slug', () => {
    const projects = [{ slug: 'a' }, { slug: 'b' }];
    const bySlug = controls.appSessionsBySlug([
        { slug: 'a', session_id: 'first' },
        { slug: 'a', session_id: 'second' },
        { slug: 'hidden', session_id: 'x' },
        null,
    ], projects);
    assert.deepEqual([...bySlug.keys()], ['a']);
    assert.equal(bySlug.get('a').session_id, 'first');
    assert.equal(controls.appSessionsBySlug(null, null).size, 0);
});

test('stopOutcome reads an idle app chat only when the server says idle', () => {
    // A turn that was interrupted: say so, and never imply the app was closed.
    const stopped = controls.stopOutcome({ via: 'app', interrupted: true, idle: false });
    assert.equal(stopped.tone, 'ok');
    assert.match(stopped.text, /Stopped the app session/);

    // Nothing was running: the server's `idle` is the only source of that claim.
    const idle = controls.stopOutcome({ via: 'app', interrupted: false, idle: true,
        reason: 'that session was not running' });
    assert.equal(idle.tone, 'ok');
    assert.match(idle.text, /idle/);

    // A refused interrupt leaves work behind: a failure, carrying Perun's reason.
    const refused = controls.stopOutcome({ via: 'app', interrupted: false, idle: false,
        reason: 'could not interrupt the session: boom' });
    assert.equal(refused.tone, 'err');
    assert.match(refused.text, /could not interrupt/);
    assert.match(refused.text, /boom/);

    // An older server that never sends `idle` is not treated as an idle chat.
    assert.equal(controls.stopOutcome({ via: 'app', interrupted: false }).tone, 'err');

    // Anything that is not an app run keeps the plain wording.
    assert.deepEqual(controls.stopOutcome({ cancelled: true }), { text: 'Stop requested', tone: 'ok' });
});
