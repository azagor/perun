/* Pure presentation rules for the Skills & Tools page.
 *
 * Kept out of perun.js so `node --test` can cover it (no DOM). The browser gets
 * it as `window.SkillsView`; Node gets `module.exports`.
 *
 * The distinction that matters: a skill can exist on disk and still never reach
 * the model. OpenCode hides it when the frontmatter sets
 * `metadata.opencode/autoinvoke: false`, when a `skill` permission rule denies
 * the id, or when it has no `description` to advertise — and a skill moved into
 * `skills_archive` is not on any scanned path at all. So "available" is
 * `advertised === true` and nothing else: a task that emits `@archived-skill`
 * looks fine in the picker and does nothing in the TUI.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    if (root) root.SkillsView = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    'use strict';

    /* Display order: what the project adds first, then what is machine-wide,
       then what ships with OpenCode, then what is switched off. */
    const SOURCE_ORDER = ['project', 'config', 'compat', 'global', 'bundled', 'archived', 'catalog'];

    const SOURCE_LABELS = {
        project: 'project',
        config: 'config',
        compat: 'compat',
        global: 'global',
        bundled: 'built-in',
        archived: 'archived',
        catalog: 'catalog',
    };

    const SOURCE_CLASSES = {
        project: 'green',
        config: 'blue',
        compat: 'gold',
        global: 'gold',
        bundled: 'muted',
        archived: 'muted',
        catalog: 'blue',
    };

    /** Badge for where a skill or tool came from. */
    function sourceBadge(row) {
        const source = String((row && row.source) || '');
        return {
            label: SOURCE_LABELS[source] || source || 'unknown',
            cls: SOURCE_CLASSES[source] || 'muted',
        };
    }

    /**
     * Whether the source badge says anything the state badge does not.
     *
     * An archived skill's source is "archived" and its state is "archived", so
     * every archived row showed the same pill twice - with the group heading
     * naming the source for a third time - and the two pills squeezed the id
     * into a column three words wide. The state badge is the one that stays: it
     * carries the explanation of what "archived" means for the model.
     */
    function showSourceBadge(skill) {
        const state = availability(skill);
        return !(state.label && state.label === sourceBadge(skill).label);
    }

    /**
     * The per-scope permission state, or null when the service does not report it.
     *
     * `effect` is '' when that scope has no matching rule. `permission` remains
     * the resolved answer; this explains it, so a block can be attributed to the
     * global config or to this project instead of appearing from nowhere.
     */
    function permissionScopes(skill) {
        const scopes = (skill && skill.permission_scopes) || null;
        if (!scopes) return null;
        const read = (scope) => ({
            effect: String((scope && scope.effect) || ''),
            file: String((scope && scope.file) || ''),
        });
        return { global: read(scopes.global), project: read(scopes.project) };
    }

    /** "in your global config (C:/x/opencode.json)", for a blocker's tooltip. */
    function blockerText(where, scope) {
        return 'A skill permission rule in ' + where
            + (scope.file ? ' (' + scope.file + ')' : '')
            + ' denies this id';
    }

    /**
     * Whether the model is told this skill exists.
     *
     * @returns {{label: string, cls: string, title: string}}
     */
    function availability(skill) {
        const s = skill || {};
        if (s.archived) {
            return {
                label: 'archived', cls: 'muted',
                title: 'Moved to skills_archive: OpenCode does not scan it, so @' + (s.id || '') + ' does nothing.',
            };
        }
        if (s.permission === 'deny') {
            const scopes = permissionScopes(s);
            let label = 'blocked';
            let reason = 'A skill permission rule denies this id';
            if (scopes && scopes.project.effect === 'deny') {
                label = 'blocked here';
                reason = blockerText('this project\'s config', scopes.project);
            } else if (scopes && scopes.global.effect === 'deny') {
                label = 'blocked globally';
                reason = blockerText('your global config', scopes.global);
            }
            return {
                label, cls: 'red',
                title: reason + ': hidden from the model and refused if loaded.',
            };
        }
        if (s.autoinvoke === false) {
            return {
                label: 'hidden', cls: 'amber',
                title: 'Frontmatter sets opencode/autoinvoke: false: still loadable by id, but not advertised.',
            };
        }
        if (s.advertised === undefined) {
            /* A service older than 0.22.5 does not report this. Claiming "not
               listed" for every skill would be a new lie in place of the old. */
            return { label: '', cls: '', title: '' };
        }
        if (s.advertised === null) {
            return {
                label: 'not listed', cls: 'muted',
                title: 'An HTTP catalog: OpenCode fetches it itself, so its contents cannot be listed here.',
            };
        }
        if (!s.advertised) {
            return {
                label: 'no description', cls: 'amber',
                title: 'A skill without a description is never advertised to the model.',
            };
        }
        return {
            label: 'available', cls: 'green',
            title: 'Advertised to the model and loadable as @' + (s.id || '') + '.',
        };
    }

    /**
     * A badge for a skill blocked globally but allowed by this project.
     *
     * The row is legitimately available, so nothing else would say why the
     * global config does not appear to apply. Null when there is no override.
     */
    function overrideBadge(skill) {
        const scopes = permissionScopes(skill);
        if (!scopes) return null;
        if (scopes.global.effect !== 'deny' || scopes.project.effect !== 'allow') return null;
        if ((skill && skill.permission) !== 'allow') return null;
        return {
            label: 'override', cls: 'blue',
            title: blockerText('your global config', scopes.global)
                + ', but this project\'s config'
                + (scopes.project.file ? ' (' + scopes.project.file + ')' : '')
                + ' allows it. That decision wins here.',
        };
    }

    /**
     * The block/unblock action for one row at one scope.
     *
     * Null when there is nothing to target (a catalog row has no id). The label
     * follows the scope's own state, not the resolved one: a skill blocked
     * globally but allowed here still offers "Block here", and offers "Allow
     * globally" because the global rule is what would be removed.
     */
    function blockAction(skill, scope) {
        const s = skill || {};
        if (!s.id || s.source === 'catalog') return null;
        const where = scope === 'global' ? 'globally' : 'here';
        const scopes = permissionScopes(s);
        const here = scopes ? scopes[scope] : null;
        const blockedHere = here ? here.effect === 'deny' : s.permission === 'deny';
        if (blockedHere) {
            return {
                label: 'Allow ' + where,
                effect: 'allow',
                scope,
                confirmText: here && here.file
                    ? 'Remove the skill deny rule for ' + s.id + ' from ' + here.file + '?'
                    : '',
                title: 'Removes this scope\'s deny rule, or adds an allow when the block lives in the other config.',
            };
        }
        return {
            label: 'Block ' + where,
            effect: 'deny',
            scope,
            confirmText: '',
            title: 'Adds a skill deny rule for ' + s.id + '. OpenCode then hides it from the model and refuses to load it.',
        };
    }

    /**
     * The archive/restore action for one row, or null when there is nothing to do.
     *
     * The service decides whether a move is possible (`archivable` plus the reason
     * in `archive_note`): a bundled skill has no file, a config-declared directory
     * may be shared by everyone, a link is the thing Perun refuses to follow, and
     * a grouped skill sits below its scanned root. The page used to offer the
     * button for all four and then show the service's refusal, which reads as a
     * broken button rather than a limit. A row from an older service carries no
     * flag, and falls back to "has a path".
     */
    function archiveAction(skill) {
        const s = skill || {};
        if (!s.id || s.source === 'catalog') return null;
        if (s.archived) {
            return {
                label: 'Restore',
                action: 'restore',
                confirmText: '',
                title: s.origin
                    ? 'Move it back to ' + s.origin + '.'
                    : 'Perun has no record of where this came from, so Restore will refuse.',
            };
        }
        const canArchive = typeof s.archivable === 'boolean' ? s.archivable : !!s.path;
        if (!canArchive) return null;
        const machineWide = s.project_local === false
            ? ' This skill is machine-wide, so every project loses it until it is restored.'
            : '';
        return {
            label: 'Archive',
            action: 'archive',
            confirmText: 'Move ' + s.id + ' to the archive beside its source? OpenCode will no '
                + 'longer see it, and Restore puts it back.' + machineWide,
            title: 'Moves the skill out of every scanned path; it stays on disk.',
        };
    }

    /**
     * The block/unblock action for a tool at one scope, or null when Perun has
     * no rule it could write for it.
     *
     * A deny blocks every call; it does not hide the tool, so the badge says
     * "blocked" and never "off". Several tools share one action (write, edit and
     * patch are all `edit`), and the confirmation names them so one rule is not
     * read as three independent switches.
     */
    function toolAction(tool, scope) {
        const t = tool || {};
        if (!t.blockable || !t.action) return null;
        const where = scope === 'global' ? 'globally' : 'here';
        const shared = (t.shared_with || []).filter(Boolean);
        if (t.permission === 'deny') {
            return {
                label: 'Allow ' + where,
                effect: 'allow',
                scope,
                confirmText: '',
                title: 'Removes the blanket ' + t.action + ' deny rule for this scope.',
            };
        }
        const alsoEdit = t.action === 'edit' && shared.length
            ? ' The same rule also blocks ' + shared.join(', ') + '.'
            : '';
        const perun = ['read', 'edit', 'shell'].indexOf(t.action) >= 0
            ? ' It also stops Perun\'s proposal executor, docs updates and declared checks in this project.'
            : '';
        return {
            label: 'Block ' + where,
            effect: 'deny',
            scope,
            confirmText: perun
                ? 'Blocking ' + t.action + ' blocks every call to it, not only risky ones.' + perun
                : '',
            title: 'Writes a blanket ' + t.action + ' deny rule (resource *).' + alsoEdit + perun,
        };
    }

    /** Badge for a tool: blocked, or an explanation of why it has no switch. */
    function toolState(tool) {
        const t = tool || {};
        if (t.permission === 'deny') {
            return {
                label: 'blocked', cls: 'red',
                title: 'A blanket ' + t.action + ' deny rule blocks every call to this tool.',
            };
        }
        if (!t.blockable && t.note) {
            return { label: 'no switch', cls: 'muted', title: t.note };
        }
        return { label: '', cls: '', title: '' };
    }

    /**
     * The same override badge for a tool: denied globally, allowed here.
     *
     * Without it a project that re-allows `shell` looked identical to one that
     * never had a global rule, which is the explanation the skill rows already had.
     */
    function toolOverrideBadge(tool) {
        const scopes = permissionScopes(tool);
        if (!scopes) return null;
        if (scopes.global.effect !== 'deny' || scopes.project.effect !== 'allow') return null;
        if ((tool && tool.permission) !== 'allow') return null;
        return {
            label: 'override', cls: 'blue',
            title: blockerText('your global config', scopes.global)
                + ', but this project\'s config'
                + (scopes.project.file ? ' (' + scopes.project.file + ')' : '')
                + ' allows it. That decision wins here.',
        };
    }

    /**
     * What to say after a permission write succeeded, or '' when it is quiet.
     *
     * A config git ignores makes the rule local-only: it works on this machine
     * and a fresh clone does not get it. The service reports that as `ignored`
     * plus `warning`, and a page that toasted only "blocked" would hide the one
     * part a teammate needs. Nothing was written when `changed` is false, so the
     * warning would otherwise repeat on every click.
     */
    function permissionNotice(result) {
        const r = result || {};
        if (!r.changed || !r.warning) return '';
        return String(r.warning);
    }

    /** Group skills by source, in display order; empty sources are dropped. */
    function groupBySource(rows) {
        const buckets = new Map();
        for (const row of rows || []) {
            const source = String((row && row.source) || 'unknown');
            if (!buckets.has(source)) buckets.set(source, []);
            buckets.get(source).push(row);
        }
        const order = SOURCE_ORDER.filter((s) => buckets.has(s))
            .concat([...buckets.keys()].filter((s) => !SOURCE_ORDER.includes(s)).sort());
        const label = (row) => String((row && (row.id || row.name)) || '');
        return order.map((source) => ({
            source,
            label: SOURCE_LABELS[source] || source,
            items: buckets.get(source).slice().sort((a, b) => label(a).localeCompare(label(b))),
        }));
    }

    /**
     * Counts for the page header.
     *
     * `advertised === null` is a catalog rather than a skill, and `undefined` is
     * a row from a service that predates the flag: it is counted as
     * *unverified*, not as available, because nothing here knows either way.
     */
    function summarise(rows) {
        const list = rows || [];
        let available = 0;
        let hidden = 0;
        let archived = 0;
        let unverified = 0;
        for (const row of list) {
            if (!row) continue;
            if (row.archived) archived += 1;
            else if (row.advertised === null) continue;
            else if (row.advertised === undefined) unverified += 1;
            else if (row.advertised) available += 1;
            else hidden += 1;
        }
        return {
            available, hidden, archived, unverified,
            total: available + hidden + archived + unverified,
        };
    }

    /** One-line description of the inventory, for the section header. */
    function summaryLine(rows) {
        const c = summarise(rows);
        const parts = [`${c.available} available`];
        if (c.hidden) parts.push(`${c.hidden} hidden`);
        if (c.archived) parts.push(`${c.archived} archived`);
        if (c.unverified) parts.push(`${c.unverified} unverified`);
        return parts.join(' · ');
    }

    /** Only an advertised, permitted skill can be named by a task. */
    function selectable(skill) {
        if (!skill || skill.archived) return false;
        if (skill.permission === 'deny') return false;
        /* A row from a service that predates the advertised flag carries no
           claim either way; keep it selectable rather than emptying the picker. */
        if (skill.advertised === undefined) return true;
        return skill.advertised === true;
    }

    /** Label for a task's skill picker: the id is what gets emitted, so show it. */
    function optionLabel(skill) {
        if (!skill) return '';
        const id = String(skill.id || skill.name || '');
        const display = String(skill.display_name || '');
        return display && display !== id ? `${id} — ${display}` : id;
    }

    /** The path a row points at, or a short explanation when it has none. */
    function locationText(row) {
        const s = row || {};
        if (s.path) return String(s.path);
        if (s.source === 'bundled') return 'shipped with OpenCode';
        if (s.source === 'catalog') return String(s.display_name || '');
        return '';
    }

    /* The same rule as `skill_create.ID_PATTERN`, kept in step with the service:
       an id is a directory name *and* an @mention, so it may not contain a
       separator, a space, or start with a dot or a dash. */
    const SKILL_ID = /^[a-z0-9][a-z0-9._-]{0,63}$/;
    const MAX_DESCRIPTION = 1024;

    /** Why this id cannot be a skill folder, or '' when it can. */
    function skillIdProblem(id) {
        const value = String(id || '').trim();
        if (!value) return 'an id is required — it is also the @mention that names the skill';
        if (/[\\/]/.test(value)) return 'an id cannot contain a path separator';
        if (/\s/.test(value)) return 'an id cannot contain spaces; use a dash instead';
        if (/[A-Z]/.test(value)) return 'use lowercase letters: OpenCode matches the id exactly';
        if (SKILL_ID.test(value)) return '';
        if (value.length > 64) return 'keep the id to 64 characters';
        return 'start with a letter or digit, then letters, digits, dot, dash or underscore';
    }

    /** Why this description will not do, or '' when it will. */
    function descriptionProblem(text) {
        const description = String(text || '').split(/\s+/).filter(Boolean).join(' ');
        if (!description) {
            return 'a description is required — OpenCode does not advertise a skill without one';
        }
        if (description.length > MAX_DESCRIPTION) {
            return `keep the description to ${MAX_DESCRIPTION} characters`;
        }
        return '';
    }

    /**
     * The POST body for a new skill, normalized the way the service will store it.
     *
     * A description collapses to one line here as well as in the service: the
     * form previews it, and showing a two-line value that gets stored as one
     * would make the saved skill look different for no reason.
     */
    function newSkillRequest(form) {
        const f = form || {};
        return {
            id: String(f.id || '').trim(),
            description: String(f.description || '').split(/\s+/).filter(Boolean).join(' '),
            body: String(f.body || ''),
            scope: f.scope === 'global' ? 'global' : 'project',
        };
    }

    /** What to say after a create, or '' when there is nothing to add. */
    function createNotice(result) {
        const r = result || {};
        if (!r.created || !r.warning) return '';
        return String(r.warning);
    }

    return {
        SOURCE_ORDER,
        sourceBadge,
        showSourceBadge,
        availability,
        permissionScopes,
        overrideBadge,
        blockAction,
        archiveAction,
        toolAction,
        toolState,
        toolOverrideBadge,
        permissionNotice,
        groupBySource,
        summarise,
        summaryLine,
        selectable,
        optionLabel,
        locationText,
        skillIdProblem,
        descriptionProblem,
        newSkillRequest,
        createNotice,
    };
});
