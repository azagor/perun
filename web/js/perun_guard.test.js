/* The one guarded entry point in `perun.js`, tested without a DOM.
 *
 * `agentSlotsBadge()` exists so a roster panel degrades to "N installed" when
 * `agents_view.js` is missing or is an older cached copy: the Agents page *is*
 * that module, but the project Config tab and the Settings pointer must not blank
 * because of it.
 *
 * The function lives in `perun.js`, which needs a browser to load, so the test
 * slices it by name and evaluates it with `AgentsView` as a free variable - so the
 * guard sees exactly what the browser would see: absent, null, or a module that
 * predates the method. A rename that breaks the slice fails loudly here.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const PERUN_JS = path.join(__dirname, 'perun.js');

function loadAccessor() {
    const src = fs.readFileSync(PERUN_JS, 'utf8');
    const start = src.indexOf('function agentSlotsBadge(');
    assert.notEqual(start, -1, 'agentSlotsBadge() must exist in perun.js');
    let depth = 0;
    let end = -1;
    for (let i = src.indexOf('{', start); i < src.length; i += 1) {
        if (src[i] === '{') depth += 1;
        else if (src[i] === '}') {
            depth -= 1;
            if (depth === 0) { end = i + 1; break; }
        }
    }
    assert.notEqual(end, -1, 'agentSlotsBadge() must be a closed function');
    // eslint-disable-next-line no-new-func
    return new Function(`return (${src.slice(start, end)});`)();
}

const MEASURED = { registered: 112, installed: 112, limit: 300 };
const UNMEASURED = { registered: null, installed: 112, limit: 300 };

test('a missing module still renders a count', (t) => {
    t.after(() => { delete globalThis.AgentsView; });
    delete globalThis.AgentsView;
    const badge = loadAccessor();
    assert.deepEqual(badge(UNMEASURED), { text: '112 installed', cls: 'badge' });
    // Absent slots must not throw either: the panel renders before it has data.
    assert.deepEqual(badge(undefined), { text: '0 installed', cls: 'badge' });
});

test('a stale module that predates the method degrades too', (t) => {
    t.after(() => { delete globalThis.AgentsView; });
    // A cached agents_view.js from before slotsBadge() existed: the global is
    // there, the method is not. Calling through would blank the panel.
    for (const stale of [{}, { slotsBadge: 'not a function' }, null]) {
        globalThis.AgentsView = stale;
        const badge = loadAccessor();
        assert.deepEqual(badge(UNMEASURED), { text: '112 installed', cls: 'badge' },
            `stale module ${JSON.stringify(stale)} must degrade`);
    }
});

test('a loaded module delegates to the node-tested rule', (t) => {
    t.after(() => { delete globalThis.AgentsView; });
    globalThis.AgentsView = require('./agents_view.js');
    const badge = loadAccessor();
    // Delegation, not the fallback: a measured runtime reports the ceiling, which
    // the fallback never says.
    assert.deepEqual(badge(MEASURED), { text: '112 of 300 registered', cls: 'badge' });
    // And the warning colours survive the hop; the fallback is always plain 'badge'.
    assert.equal(badge({ registered: 300, installed: 300, limit: 300 }).cls, 'badge red');
    assert.equal(badge({ registered: 271, installed: 271, limit: 300 }).cls, 'badge amber');
    // An unmeasured runtime still reads as files, through the module this time.
    assert.deepEqual(badge(UNMEASURED), { text: '112 installed', cls: 'badge' });
});
