const test = require('node:test');
const assert = require('node:assert');
const view = require('./agents_view.js');

const auditor = { slug: 'security-auditor', division: 'engineering', mode: 'all',
                  assignments: ['global'] };
const designer = { slug: 'brand-designer', division: 'design', mode: 'subagent',
                   assignments: ['library'] };
const copy = { slug: 'copy-editor', division: 'design', mode: 'primary',
               assignments: ['project:perun'] };

// ---------------------------------------------------------------------------
// Finding an agent by a fragment of what the row shows
// ---------------------------------------------------------------------------
test('an empty search keeps the whole roster', () => {
    assert.equal(view.rosterMatches(auditor, ''), true);
    assert.equal(view.rosterMatches(auditor, '   '), true);
    assert.equal(view.rosterMatches(auditor, null), true);
});

test('a fragment of the id or the division is enough', () => {
    assert.equal(view.rosterMatches(auditor, 'audit'), true);
    assert.equal(view.rosterMatches(auditor, 'SECURITY'), true);
    assert.equal(view.rosterMatches(auditor, 'engineer'), true);
    assert.equal(view.rosterMatches(auditor, 'global'), true);
    assert.equal(view.rosterMatches(auditor, 'sales'), false);
});

test('the mode and the assignment are searchable too', () => {
    assert.equal(view.rosterMatches(designer, 'subagent'), true);
    assert.equal(view.rosterMatches(copy, 'project:perun'), true);
    // "global" is in the auditor's assignment, not in the designer's.
    assert.equal(view.rosterMatches(designer, 'global'), false);
});

test('several words must all match, in any order', () => {
    assert.equal(view.rosterMatches(auditor, 'security engineering'), true);
    assert.equal(view.rosterMatches(auditor, 'engineering security'), true);
    assert.equal(view.rosterMatches(auditor, 'security sales'), false);
});

test('a row with no fields is not a match for a real search', () => {
    assert.equal(view.rosterMatches({}, 'x'), false);
    assert.equal(view.rosterMatches(null, 'x'), false);
});

// ---------------------------------------------------------------------------
// The filters combine, and the count line follows them
// ---------------------------------------------------------------------------
test('the division filter narrows without touching the query', () => {
    const rows = [auditor, designer, copy];
    assert.deepEqual(view.filterRoster(rows, { division: 'design' }).map((r) => r.slug),
        ['brand-designer', 'copy-editor']);
    assert.deepEqual(view.filterRoster(rows, {}).map((r) => r.slug),
        ['security-auditor', 'brand-designer', 'copy-editor']);
});

test('primary only means the modes OpenCode may use as the session agent', () => {
    const rows = [auditor, designer, copy];
    assert.deepEqual(view.filterRoster(rows, { primaryOnly: true }).map((r) => r.slug),
        ['security-auditor', 'copy-editor']);
    assert.equal(view.isPrimary({ mode: 'all' }), true);
    assert.equal(view.isPrimary({ mode: 'primary' }), true);
    assert.equal(view.isPrimary({ mode: 'subagent' }), false);
    assert.equal(view.isPrimary({}), false);
});

test('a search inside a division applies both', () => {
    const rows = [auditor, designer, copy];
    assert.deepEqual(
        view.filterRoster(rows, { division: 'design', query: 'copy' }).map((r) => r.slug),
        ['copy-editor']);
    assert.deepEqual(
        view.filterRoster(rows, { division: 'design', query: 'auditor' }), []);
});

test('a filter never mutates the rows it was given', () => {
    const rows = [auditor, designer];
    const before = JSON.parse(JSON.stringify(rows));
    view.filterRoster(rows, { query: 'a', primaryOnly: true });
    assert.deepEqual(rows, before);
});

test('a missing list is empty, not an exception', () => {
    assert.deepEqual(view.filterRoster(null, { query: 'x' }), []);
    assert.deepEqual(view.filterRoster(undefined, {}), []);
});

// ---------------------------------------------------------------------------
// Grouping: the heading counts what is under it
// ---------------------------------------------------------------------------
test('rows group by division, alphabetically, with the visible count', () => {
    const groups = view.groupRoster([auditor, designer, copy]);
    assert.deepEqual(groups.map((g) => g.label), ['Design', 'Engineering']);
    assert.deepEqual(groups.map((g) => g.items.length), [2, 1]);
});

test('an unknown division sorts last and keeps a readable label', () => {
    const stray = { slug: 'stray', division: '' };
    const groups = view.groupRoster([stray, auditor]);
    assert.deepEqual(groups.map((g) => g.label), ['Engineering', 'Other']);
    assert.equal(groups[1].division, '');
});

test('a label from the pinned index wins over the slug', () => {
    const groups = view.groupRoster([{ slug: 'g', division: 'gis' }], { gis: 'GIS' });
    assert.equal(groups[0].label, 'GIS');
});

test('a division slug reads as a heading', () => {
    assert.equal(view.divisionLabel('game-development'), 'Game development');
    assert.equal(view.divisionLabel('engineering'), 'Engineering');
    assert.equal(view.divisionLabel(''), 'Other');
    assert.equal(view.divisionLabel(null), 'Other');
});

// ---------------------------------------------------------------------------
// What one row says about itself
// ---------------------------------------------------------------------------
test('an assignment reads as global, project only or unassigned', () => {
    assert.equal(view.assignmentText(auditor), 'global');
    assert.equal(view.assignmentText(copy), 'project only');
    assert.equal(view.assignmentText(designer), 'unassigned');
    assert.equal(view.assignmentText({}), 'unassigned');
});

test('only an edited or untracked file carries a custody pill', () => {
    assert.equal(view.stateBadge({ state: 'adopted' }).label, '');
    assert.equal(view.stateBadge({ state: 'modified' }).label, 'edited');
    assert.equal(view.stateBadge({ state: 'modified' }).cls, 'amber');
    assert.equal(view.stateBadge({ state: 'candidate' }).label, 'not tracked');
    assert.equal(view.stateBadge({}).label, '');
});

test('the empty list says why it is empty', () => {
    assert.equal(view.emptyText('audit', 307), 'No agent matches "audit".');
    assert.equal(view.emptyText('', 0),
        'Nothing installed yet. Install a division below, or adopt the agents you already have.');
    assert.match(view.emptyText('', 307), /filters/);
    // A search that happens to be blank is not a search.
    assert.match(view.emptyText('   ', 0), /Nothing installed yet/);
});

// ---------------------------------------------------------------------------
// The budget badge: an unmeasured runtime is not a measured zero
// ---------------------------------------------------------------------------
test('a measured runtime reports itself against the ceiling', () => {
    const badge = view.slotsBadge({ registered: 112, limit: 300, installed: 112 });
    assert.equal(badge.text, '112 of 300 registered');
    assert.equal(badge.cls, 'badge');
});

test('an unmeasured runtime reports files, never "0 registered"', () => {
    // The regression: `Number(null)` is 0, which read as a confident "0 of 300
    // registered" on a machine carrying 112 agents.
    const badge = view.slotsBadge({ registered: null, limit: 300, installed: 112 });
    assert.equal(badge.text, '112 installed');
    assert.equal(badge.cls, 'badge');
    // An absent slots block is the same absence, not a zero.
    assert.equal(view.slotsBadge(undefined).text, '0 installed');
});

test('the badge warns before the ceiling drops agents', () => {
    assert.equal(view.slotsBadge({ registered: 300, limit: 300 }).cls, 'badge red');
    assert.equal(view.slotsBadge({ registered: 301, limit: 300 }).cls, 'badge red');
    assert.equal(view.slotsBadge({ registered: 271, limit: 300 }).cls, 'badge amber');
    assert.equal(view.slotsBadge({ registered: 270, limit: 300 }).cls, 'badge');
    // No ceiling known: nothing to warn about, and no "null" in the text either.
    const unbounded = view.slotsBadge({ registered: 12, limit: null });
    assert.equal(unbounded.cls, 'badge');
    assert.equal(unbounded.text, '12 of ? registered');
});

test('string counts are still counts', () => {
    assert.equal(view.slotsBadge({ registered: '112', limit: '300' }).text, '112 of 300 registered');
});

test('edited means the bytes changed since install', () => {
    assert.equal(view.isEdited({ state: 'modified' }), true);
    assert.equal(view.isEdited({ state: 'adopted' }), false);
    assert.equal(view.isEdited({}), false);
    assert.equal(view.isEdited(null), false);
});
