/* Pure presentation rules for the Agents page - the installed roster.
 *
 * Kept out of perun.js so `node --test` can cover it (no DOM). The browser gets
 * it as `window.AgentsView`; Node gets `module.exports`.
 *
 * Why the page exists: a machine with two divisions installed carries a
 * hundred-odd agents, and the dashboard used to show them in a 260 px scroll box
 * inside Settings, where nothing could be found by name. The rules for *finding*
 * one are the part worth testing, so they live here rather than in a click
 * handler. The invariant that matters: a search may only report a match the row
 * itself would show, so matching runs over exactly the fields the row draws -
 * slug, division, mode and where the agent is assigned.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    if (root) root.AgentsView = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    'use strict';

    /** A division slug as a heading: `game-development` -> `Game development`. */
    function divisionLabel(name) {
        const slug = String(name || '').trim();
        if (!slug) return 'Other';
        const first = slug.charAt(0).toUpperCase();
        return first + slug.slice(1).replace(/[-_]+/g, ' ');
    }

    /**
     * Whether an installed roster agent matches what the operator typed.
     *
     * A division filter is not enough once a few hundred agents are installed:
     * the id is what an operator knows, and usually only a fragment of it.
     * Matching is case-insensitive over the fields the row actually shows, so a
     * search can never find something the list would not display. Several words
     * must all match, in any field order.
     */
    function rosterMatches(row, query) {
        const terms = String(query || '').toLowerCase().split(/\s+/).filter(Boolean);
        if (!terms.length) return true;
        const agent = row || {};
        const haystack = [
            agent.slug,
            agent.division,
            agent.mode,
            ...(Array.isArray(agent.assignments) ? agent.assignments : []),
        ].filter(Boolean).join(' ').toLowerCase();
        return terms.every((term) => haystack.includes(term));
    }

    /** `primary` (or `all`) means OpenCode may use it as the session agent. */
    function isPrimary(row) {
        const mode = String((row && row.mode) || '');
        return mode === 'all' || mode === 'primary';
    }

    /** Where one installed copy is available: global, project copies, or nowhere. */
    function assignmentText(row) {
        const list = Array.isArray(row && row.assignments) ? row.assignments : [];
        if (list.includes('global')) return 'global';
        if (list.some((a) => String(a).startsWith('project:'))) return 'project only';
        return 'unassigned';
    }

    /** An edited file: the bytes changed since Perun installed it. */
    function isEdited(row) {
        return String((row && row.state) || '') === 'modified';
    }

    /** The custody pill: an edited file, or one Perun found but never installed. */
    function stateBadge(row) {
        const state = String((row && row.state) || '');
        if (isEdited(row)) {
            return {
                label: 'edited',
                cls: 'amber',
                title: 'Changed since it was installed: Perun will never overwrite it',
            };
        }
        if (state === 'candidate') {
            return {
                label: 'not tracked',
                cls: 'blue',
                title: 'Installed outside Perun: adopt it to promote, assign or remove it',
            };
        }
        return { label: '', cls: '', title: '' };
    }

    /**
     * The budget badge: what the runtime registered, against the agent ceiling.
     *
     * `slots.registered` is `null` when `opencode debug agents` never ran - OpenCode
     * missing, or the probe failing. `Number(null)` is 0, so the naive reading is a
     * confident "0 of 300 registered" on a machine carrying a hundred agents. An
     * unmeasured count is an absence, not a zero: fall back to what is known, the
     * number of files on disk. One definition, because three hand-rolled copies of
     * this rule is how the unmeasured zero shipped twice.
     */
    function slotsBadge(slots) {
        const slot = slots || {};
        const known = (value) => (value === null || value === undefined ? null : Number(value));
        const registered = known(slot.registered);
        const limit = known(slot.limit) || 0;
        if (!Number.isFinite(registered)) {
            return { text: `${slot.installed || 0} installed`, cls: 'badge' };
        }
        // 90% is the warning line: past that, one more division silently drops agents.
        const pressure = limit && registered >= limit ? ' red'
            : limit && registered > limit * 0.9 ? ' amber' : '';
        return {
            text: `${registered} of ${limit || slot.limit || '?'} registered`,
            cls: `badge${pressure}`,
        };
    }

    /**
     * The rows the list should draw.
     *
     * Filters combine (a search inside a division inside "primary only") because
     * they answer different questions; applying them in one place keeps the
     * count line honest, which a per-filter early return does not.
     */
    function filterRoster(rows, options) {
        const list = Array.isArray(rows) ? rows : [];
        const opts = options || {};
        const division = String(opts.division || '');
        const primaryOnly = !!opts.primaryOnly;
        return list.filter((row) => {
            if (!row) return false;
            if (division && String(row.division || '') !== division) return false;
            if (primaryOnly && !isPrimary(row)) return false;
            return rosterMatches(row, opts.query);
        });
    }

    /**
     * Groups the visible rows by division, alphabetically, unknown divisions last.
     *
     * Counts come from the rows passed in, so a heading always agrees with the
     * list under it - the `by_division` map from the service counts *everything*
     * installed and would overstate a filtered view.
     */
    function groupRoster(rows, labels) {
        const names = labels || {};
        const groups = new Map();
        for (const row of Array.isArray(rows) ? rows : []) {
            if (!row) continue;
            const key = String(row.division || '');
            if (!groups.has(key)) groups.set(key, []);
            groups.get(key).push(row);
        }
        return [...groups.keys()]
            .map((key) => ({
                division: key,
                label: names[key] || divisionLabel(key),
                items: groups.get(key),
            }))
            .sort((a, b) => {
                if (!a.division !== !b.division) return a.division ? -1 : 1;
                return a.label.localeCompare(b.label);
            });
    }

    /** What an empty list means: a search, a filter, or a machine with nothing on it. */
    function emptyText(query, total) {
        const typed = String(query || '').trim();
        if (typed) return `No agent matches "${typed}".`;
        if (!total) {
            return 'Nothing installed yet. Install a division below, or adopt the agents you already have.';
        }
        return 'No agent matches these filters.';
    }

    return {
        divisionLabel,
        rosterMatches,
        isPrimary,
        isEdited,
        assignmentText,
        stateBadge,
        slotsBadge,
        filterRoster,
        groupRoster,
        emptyText,
    };
});
