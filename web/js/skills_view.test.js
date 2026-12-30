const test = require('node:test');
const assert = require('node:assert');
const view = require('./skills_view.js');

const available = { id: 'file-tracker', display_name: 'file-tracker', source: 'global', advertised: true, autoinvoke: true };
const archived = { id: 'code-audit', source: 'archived', advertised: false, archived: true };
const hidden = { id: 'quiet', source: 'global', advertised: false, autoinvoke: false };
const denied = { id: 'blocked', source: 'global', advertised: false, permission: 'deny' };
const bare = { id: 'no-desc', source: 'global', advertised: false, autoinvoke: true };
const catalog = { id: '', source: 'catalog', advertised: null };

test('an archived skill is never reported as available', () => {
    /* The regression: skills.py asserted three archived skills as "builtin", so
       the picker offered /code-audit and the TUI resolved nothing. */
    assert.equal(view.availability(archived).label, 'archived');
    assert.equal(view.selectable(archived), false);
});

test('availability names the reason a skill is hidden', () => {
    assert.equal(view.availability(available).label, 'available');
    assert.equal(view.availability(hidden).label, 'hidden');
    assert.equal(view.availability(denied).label, 'blocked');
    assert.equal(view.availability(bare).label, 'no description');
    assert.equal(view.availability(catalog).label, 'not listed');
});

test('the source pill is dropped when the state pill says the same word', () => {
    /* An archived row showed "archived" twice - once as its source, once as its
       state - and the two pills, plus the group heading above them, squeezed the
       skill id into a column three words wide. The state pill is the one that
       explains what the word means for the model, so it is the one that stays. */
    assert.equal(view.showSourceBadge(archived), false);
    /* Everywhere else the two badges say different things. */
    assert.equal(view.showSourceBadge(available), true);
    assert.equal(view.showSourceBadge(denied), true);
    assert.equal(view.showSourceBadge(bare), true);
    assert.equal(view.showSourceBadge({ id: 'legacy', source: 'global' }), true);
});

test('a row from an older service is counted as unverified, not available', () => {
    /* Before 0.22.5 the API had no advertised/source fields. Labelling every
       such row "not listed" would be a fresh lie while the service is stale; so
       would counting it as available, which the header used to do. */
    const legacy = { name: 'audit', description: 'x', project_local: false };
    assert.equal(view.availability(legacy).label, '');
    assert.equal(view.selectable(legacy), true);
    const c = view.summarise([legacy]);
    assert.equal(c.available, 0);
    assert.equal(c.unverified, 1);
    assert.equal(c.total, 1);
    assert.equal(view.summaryLine([legacy]), '0 available · 1 unverified');
});

test('summarise ignores a catalog row when counting skills', () => {
    assert.deepEqual(view.summarise([catalog]),
        { available: 0, hidden: 0, archived: 0, unverified: 0, total: 0 });
});

test('a denied skill is not selectable even without the advertised flag', () => {
    assert.equal(view.selectable({ id: 'x', permission: 'deny' }), false);
    assert.equal(view.selectable({ id: 'x', permission: 'deny', advertised: true }), false);
});

test('only advertised skills are selectable for a task', () => {
    assert.equal(view.selectable(available), true);
    for (const row of [archived, hidden, denied, bare, catalog, null]) {
        assert.equal(view.selectable(row), false);
    }
});

test('summarise counts available, hidden and archived separately', () => {
    const c = view.summarise([available, archived, hidden, denied, catalog]);
    assert.deepEqual(c, { available: 1, hidden: 2, archived: 1, unverified: 0, total: 4 });
    assert.equal(view.summaryLine([available, archived]), '1 available · 1 archived');
});

test('tools group and sort by name, because they have no id', () => {
    const groups = view.groupBySource([
        { name: 'read', source: 'builtin' },
        { name: 'glob', source: 'builtin' },
    ]);
    assert.deepEqual(groups[0].items.map((r) => r.name), ['glob', 'read']);
});

test('groups follow the fixed source order and sort by id', () => {
    const rows = [
        { id: 'z', source: 'global', advertised: true },
        { id: 'a', source: 'global', advertised: true },
        { id: 'p', source: 'project', advertised: true },
        { id: 'x', source: 'archived', advertised: false, archived: true },
    ];
    const groups = view.groupBySource(rows);
    assert.deepEqual(groups.map((g) => g.source), ['project', 'global', 'archived']);
    assert.deepEqual(groups[1].items.map((r) => r.id), ['a', 'z']);
});

test('source badges label the bundled pair as built-in', () => {
    assert.equal(view.sourceBadge({ source: 'bundled' }).label, 'built-in');
    assert.equal(view.sourceBadge({ source: 'project' }).cls, 'green');
    assert.equal(view.sourceBadge({}).label, 'unknown');
});

test('a task option shows the id first because the id is what is emitted', () => {
    assert.equal(view.optionLabel({ id: 'git-release', display_name: 'Git Release' }), 'git-release — Git Release');
    assert.equal(view.optionLabel({ id: 'same', display_name: 'same' }), 'same');
    assert.equal(view.optionLabel({ name: 'legacy-row' }), 'legacy-row');
});

test('a row without a path explains itself instead of showing an empty cell', () => {
    assert.equal(view.locationText({ path: 'C:/x/SKILL.md' }), 'C:/x/SKILL.md');
    assert.equal(view.locationText({ source: 'bundled' }), 'shipped with OpenCode');
    assert.equal(view.locationText({ source: 'catalog', display_name: 'https://x/skills' }), 'https://x/skills');
    assert.equal(view.locationText({ source: 'global' }), '');
});

const scopes = (global, project) => ({
    global: { effect: global, file: global ? 'C:/g/opencode.json' : '' },
    project: { effect: project, file: project ? 'C:/p/.opencode/opencode.json' : '' },
});

test('a block names the config that decided it', () => {
    /* "blocked" alone leaves the operator hunting through two config files. */
    const globalOnly = {
        id: 'x', source: 'global', advertised: false, permission: 'deny',
        permission_scopes: scopes('deny', ''),
    };
    const here = {
        id: 'x', source: 'global', advertised: false, permission: 'deny',
        permission_scopes: scopes('deny', 'deny'),
    };
    assert.equal(view.availability(globalOnly).label, 'blocked globally');
    assert.match(view.availability(globalOnly).title, /C:\/g\/opencode\.json/);
    assert.equal(view.availability(here).label, 'blocked here');
});

test('a project override is stated instead of looking like a normal skill', () => {
    const row = {
        id: 'x', source: 'global', advertised: true, permission: 'allow',
        permission_scopes: scopes('deny', 'allow'),
    };
    assert.equal(view.availability(row).label, 'available');
    const badge = view.overrideBadge(row);
    assert.equal(badge.label, 'override');
    assert.match(badge.title, /allows it/);
});

test('no override badge without scope info or without a real override', () => {
    /* A service older than the scope fields must not sprout a badge. */
    assert.equal(view.overrideBadge(available), null);
    assert.equal(view.overrideBadge({ id: 'x', permission: 'deny', permission_scopes: scopes('deny', 'deny') }), null);
    assert.equal(view.overrideBadge({ id: 'x', permission: 'allow', permission_scopes: scopes('', 'allow') }), null);
});

test('the row action follows the scope being changed, not the resolved answer', () => {
    /* Blocked globally, allowed here: the global action removes that rule, and
       the project action is "Block here" because this scope has no rule yet. */
    const override = {
        id: 'x', source: 'global', advertised: true, permission: 'allow',
        permission_scopes: scopes('deny', 'allow'),
    };
    const global = view.blockAction(override, 'global');
    assert.equal(global.effect, 'allow');
    assert.equal(global.label, 'Allow globally');
    assert.match(global.confirmText, /Remove the skill deny rule/);
    assert.equal(view.blockAction(override, 'project').label, 'Block here');
});

test('a row blocked in one scope offers allow there and block in the other', () => {
    const row = {
        id: 'x', source: 'global', advertised: false, permission: 'deny',
        permission_scopes: scopes('deny', ''),
    };
    assert.equal(view.blockAction(row, 'global').label, 'Allow globally');
    assert.equal(view.blockAction(row, 'project').label, 'Block here');
});

test('a row with nothing to target gets no action', () => {
    assert.equal(view.blockAction(catalog, 'global'), null);
    assert.equal(view.blockAction({ id: '' }, 'project'), null);
    assert.equal(view.blockAction(null, 'global'), null);
});

test('an archivable row offers Archive, and a bundled one does not', () => {
    const onDisk = { id: 'x', source: 'global', path: 'C:/s/x/SKILL.md' };
    const bundled = { id: 'opencode', source: 'bundled', path: '' };
    assert.equal(view.archiveAction(onDisk).label, 'Archive');
    assert.match(view.archiveAction(onDisk).confirmText, /Restore puts it back/);
    assert.equal(view.archiveAction(bundled), null);
    assert.equal(view.archiveAction(catalog), null);
});

test('an archived row offers Restore, even without a recorded origin', () => {
    const known = { id: 'x', source: 'archived', archived: true, origin: 'C:/s/x' };
    assert.equal(view.archiveAction(known).label, 'Restore');
    assert.match(view.archiveAction(known).title, /C:\/s\/x/);
    /* No origin: the refusal explains more than a missing button would. */
    const unknown = { id: 'x', source: 'archived', archived: true, origin: '' };
    assert.equal(view.archiveAction(unknown).label, 'Restore');
    assert.match(view.archiveAction(unknown).title, /will refuse/);
});

test('a built-in tool offers Block, and a blocked one offers Allow', () => {
    const tool = { name: 'shell', action: 'shell', blockable: true, permission: '', shared_with: [] };
    assert.equal(view.toolAction(tool, 'global').label, 'Block globally');
    assert.equal(view.toolAction({ ...tool, permission: 'deny' }, 'project').label, 'Allow here');
    assert.equal(view.toolState({ ...tool, permission: 'deny' }).label, 'blocked');
    assert.equal(view.toolState(tool).label, '');
});

test('one edit rule names the tools it also blocks, and perun-critical ones warn', () => {
    const edit = { name: 'write', action: 'edit', blockable: true, permission: '', shared_with: ['edit', 'patch'] };
    assert.match(view.toolAction(edit, 'project').title, /also blocks edit, patch/);
    const read = { name: 'read', action: 'read', blockable: true, permission: '', shared_with: [] };
    assert.match(view.toolAction(read, 'project').confirmText, /proposal executor/);
});

test('a tool with no verifiable action gets no switch', () => {
    assert.equal(view.toolAction({ name: 'perun_grep', action: '', blockable: false }, 'global'), null);
    assert.equal(view.toolState({ name: 'perun_grep', blockable: false, note: 'server id' }).label, 'no switch');
});

test('a write into a git-ignored config says so, once', () => {
    const written = { changed: true, ignored: true, warning: 'C:/p/.opencode/opencode.json is ignored by git' };
    assert.match(view.permissionNotice(written), /ignored by git/);
    /* Nothing was written, so repeating the warning on every click is noise. */
    assert.equal(view.permissionNotice({ ...written, changed: false }), '');
    assert.equal(view.permissionNotice({ changed: true, warning: '' }), '');
    assert.equal(view.permissionNotice(null), '');
});

test('a new skill id is a directory name and an @mention, so the rule is strict', () => {
    assert.equal(view.skillIdProblem('release-notes'), '');
    assert.equal(view.skillIdProblem('a'), '');
    for (const bad of ['', '  ', '../evil', 'Has Space', 'UPPER', 'a/b', 'a\\b', '-dash', '.dot']) {
        assert.notEqual(view.skillIdProblem(bad), '', `expected ${JSON.stringify(bad)} to be refused`);
    }
    assert.match(view.skillIdProblem('UPPER'), /lowercase/);
    assert.match(view.skillIdProblem('a/b'), /path separator/);
    assert.match(view.skillIdProblem(''), /required/);
    assert.notEqual(view.skillIdProblem('x'.repeat(65)), '');
});

test('a description is required, because OpenCode will not advertise one without it', () => {
    assert.equal(view.descriptionProblem('Writes release notes'), '');
    assert.match(view.descriptionProblem('   '), /required/);
    assert.equal(view.descriptionProblem('d'.repeat(1024)), '');
    assert.match(view.descriptionProblem('d'.repeat(1025)), /1024/);
});

test('the create request collapses a multi-line description, like the service does', () => {
    assert.deepEqual(
        view.newSkillRequest({ id: '  notes  ', description: '  first line\nsecond  ', body: 'steps\n' }),
        { id: 'notes', description: 'first line second', body: 'steps\n', scope: 'project' },
    );
    assert.equal(view.newSkillRequest({ id: 'g', scope: 'global' }).scope, 'global');
    /* An unrecognised scope falls back to the one that is safe on any machine. */
    assert.equal(view.newSkillRequest({ id: 'x', scope: 'machine' }).scope, 'project');
    assert.deepEqual(view.newSkillRequest(null).id, '');
});

test('a created skill in a git-ignored folder says so, once', () => {
    const created = { created: true, ignored: true, warning: 'C:/p/.opencode/skills/x/SKILL.md is ignored by git' };
    assert.match(view.createNotice(created), /ignored by git/);
    assert.equal(view.createNotice({ created: false, warning: 'x' }), '');
    assert.equal(view.createNotice({ created: true, warning: '' }), '');
    assert.equal(view.createNotice(null), '');
});

test('archive is not offered when the service says the skill cannot be moved', () => {
    /* A bundled skill, a config-declared shared directory, a link and a grouped
       skill all used to show a button that could only return a refusal. */
    assert.equal(view.archiveAction({ id: 'opencode', source: 'bundled', path: '' }), null);
    assert.equal(view.archiveAction({
        id: 'team', source: 'config', path: '/x/team/SKILL.md', archivable: false,
        archive_note: 'a config document declares this directory, and it may be shared',
    }), null);
    const movable = {
        id: 'mine', source: 'project', project_local: true, archivable: true,
        path: '/p/.opencode/skills/mine/SKILL.md',
    };
    assert.equal(view.archiveAction(movable).label, 'Archive');
    /* A row from an older service carries no flag: fall back to "has a path". */
    assert.equal(view.archiveAction({ id: 'old', path: '/x/SKILL.md' }).label, 'Archive');
    assert.equal(view.archiveAction({ id: 'old', path: '' }), null);
});

test('an archive confirmation says when the skill leaves every project', () => {
    const global = {
        id: 'noisy', source: 'global', project_local: false, archivable: true,
        path: '/g/skills/noisy/SKILL.md',
    };
    assert.match(view.archiveAction(global).confirmText, /machine-wide/);
    const local = {
        id: 'noisy', source: 'project', project_local: true, archivable: true,
        path: '/p/.opencode/skills/noisy/SKILL.md',
    };
    assert.doesNotMatch(view.archiveAction(local).confirmText, /machine-wide/);
});

test('a tool blocked globally and allowed here is labelled as an override', () => {
    const tool = {
        name: 'shell', action: 'shell', blockable: true, permission: 'allow',
        permission_scopes: {
            global: { effect: 'deny', file: '/g/opencode.json' },
            project: { effect: 'allow', file: '/p/.opencode/opencode.json' },
        },
    };
    assert.equal(view.toolOverrideBadge(tool).label, 'override');
    assert.equal(view.toolOverrideBadge({ ...tool, permission: 'deny' }), null);
    assert.equal(view.toolOverrideBadge({ name: 'shell', action: 'shell' }), null);
});
