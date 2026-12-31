/* Orchestrator chat — thread model + DOM renderer.
 *
 * A classic script (no modules, no build step) so the dashboard can load it
 * with a plain <script> tag, and the pure model half can be tested headlessly
 * with `node --test web/js/orchestrator_chat.test.js`.
 *
 * The model is keyed, not append-only, because the same text can arrive more
 * than once. Perun has two producers and they shape an event differently:
 *   * the CLI runner sends a *complete part* with a stable part id, so a
 *     replayed stream renders the same card again and never a second copy;
 *   * the session runner (the default) sends *deltas* carrying only the
 *     assistant message id, and the bus re-sends a run's whole history to a
 *     reconnecting subscriber. Those carry a per-message counter (`n`) and are
 *     applied exactly once. Should a delta ever arrive without one, the `open`
 *     frame that starts every connection marks the replay, and the first such
 *     delta of a message *replaces* that card instead of appending to it.
 * That property is the whole point of this file.
 */
(function (root, factory) {
    'use strict';
    var api = factory();
    if (typeof module === 'object' && module.exports) { module.exports = api; }
    if (root) { root.PerunOrchestratorChat = api; }
})(typeof window !== 'undefined' ? window : null, function () {
    'use strict';

    // ---------------------------------------------------------------- model

    function emptyThread() {
        return { order: [], turns: {}, activeRun: null };
    }

    function ensureTurn(thread, run) {
        if (!run) { return null; }
        var turn = thread.turns[run];
        if (!turn) {
            turn = {
                run: run,
                prompt: '',
                parts: [],
                partIds: {},
                notes: [],
                status: '',
                done: false,
                output: '',
                error: '',
                sessionPk: null,
                ocSid: '',
                at: '',
                nextLocal: 0,
                // Message keys whose first delta has been seen on the current
                // stream connection (reset by every `open` frame).
                replaySeen: {},
            };
            thread.turns[run] = turn;
            thread.order.push(run);
        }
        return turn;
    }

    function upsertPart(turn, id, patch) {
        var key = id || ('local:' + (turn.nextLocal++));
        var index = turn.partIds[key];
        if (index === undefined) {
            turn.partIds[key] = turn.parts.length;
            var card = { id: key, kind: patch.kind || 'text' };
            applyPatch(card, patch);
            turn.parts.push(card);
            return card;
        }
        var existing = turn.parts[index];
        applyPatch(existing, patch);
        return existing;
    }

    function applyPatch(card, patch) {
        for (var key in patch) {
            if (!Object.prototype.hasOwnProperty.call(patch, key)) { continue; }
            var value = patch[key];
            // Never blank a field with a later, poorer event: a tool's output
            // arrives once, and a status update must not erase it.
            if (value === undefined || value === null) { continue; }
            if (key === 'output' && !value) { continue; }
            if (key === 'input' && !value) { continue; }
            if (key === 'text' && !value && card.text) { continue; }
            card[key] = value;
        }
        return card;
    }

    function addUser(thread, run, text, meta) {
        var turn = ensureTurn(thread, run);
        if (!turn) { return null; }
        turn.prompt = text || '';
        if (meta) {
            if (meta.sessionPk !== undefined) { turn.sessionPk = meta.sessionPk; }
            if (meta.ocSid !== undefined) { turn.ocSid = meta.ocSid; }
            if (meta.at) { turn.at = meta.at; }
        }
        return turn;
    }

    /** Move a locally-created turn (a prompt sent before the run existed). */
    function retarget(thread, fromKey, toKey) {
        if (!fromKey || !toKey || fromKey === toKey) { return thread; }
        var turn = thread.turns[fromKey];
        if (!turn) { return thread; }
        delete thread.turns[fromKey];
        turn.run = toKey;
        thread.turns[toKey] = turn;
        for (var i = 0; i < thread.order.length; i++) {
            if (thread.order[i] === fromKey) { thread.order[i] = toKey; }
        }
        return thread;
    }

    /**
     * The card a text/reasoning event belongs to.
     *
     * Two producers feed this UI and they shape an event differently:
     *   * the CLI runner sends a *complete part* with a part id — the card is
     *     replaced, which makes a replayed stream a no-op;
     *   * the session runner (the default) sends *deltas* that carry only the
     *     assistant message id — those rebuild one card per message (see
     *     `applyText`).
     * Keying a delta by ``ev.id`` would mint a new card per token; keying a
     * complete part by message would merge two replies into one.
     */
    function streamKey(ev) {
        if (ev.id) { return ev.id; }
        if (ev.message) { return 'msg:' + ev.message; }
        return 'run:' + (ev.run || ev.run_uid);
    }

    function applyText(turn, ev, kind) {
        if (!ev.text) { return; }
        if (ev.id) {
            var done = upsertPart(turn, ev.id, { kind: kind, text: ev.text });
            // A complete part states how many deltas it supersedes, so the
            // replayed prefix cannot be appended after it.
            if (ev.n) { done.seq = Math.max(done.seq || 0, Number(ev.n) || 0); }
            return;
        }
        var key = streamKey(ev);
        var card = upsertPart(turn, key, { kind: kind });
        var n = Number(ev.n) || 0;
        if (n) {
            // Counted delta: apply each one exactly once. A reconnect replays
            // the run's history, and a pruned history merely starts at a higher
            // `n` — either way what is already on the card is never repeated.
            if (card.seq && n <= card.seq) { return; }
            card.seq = n;
            card.text = (card.text || '') + ev.text;
            return;
        }
        // No counter (a producer that does not send one): fall back to the
        // connection boundary. Every SSE connection starts with `open`, so the
        // first uncounted delta of a message after it rebuilds the card.
        if (!turn.replaySeen) { turn.replaySeen = {}; }
        if (!turn.replaySeen[key]) {
            turn.replaySeen[key] = true;
            card.text = ev.text;
            return;
        }
        card.text = (card.text || '') + ev.text;
    }

    /**
     * Apply one stream event. Idempotent per part id, and per connection for
     * id-less deltas, so it is safe to feed a replayed stream
     * (`/api/runs/{uid}/stream` re-sends history on reconnect).
     */
    function applyEvent(thread, ev) {
        if (!ev || !ev.type) { return thread; }
        var run = ev.run || ev.run_uid;
        if (!run) { return thread; }
        // Frames with no renderable state must not conjure a turn: a run that is
        // not in the thread on screen would appear as an empty bubble (the
        // stream keeps running while the operator reads another conversation).
        if ((ev.type === 'open' || ev.type === 'ping') && !thread.turns[run]) {
            return thread;
        }
        var turn = ensureTurn(thread, run);
        switch (ev.type) {
        case 'open':
            // Every SSE connection starts here, so this is the replay marker:
            // the events that follow are the run's history from the beginning.
            turn.replaySeen = {};
            break;
        case 'queued':
        case 'start':
            turn.status = ev.type === 'queued' ? 'queued' : 'running';
            turn.done = false;
            thread.activeRun = run;
            break;
        case 'session':
            // The session runner publishes `session`; the CLI parser
            // normalizes to `session_id`. Accept both.
            if (ev.session_id || ev.session) {
                turn.ocSid = ev.session_id || ev.session;
            }
            break;
        case 'text':
            applyText(turn, ev, 'text');
            break;
        case 'reasoning':
            applyText(turn, ev, 'reasoning');
            break;
        case 'tool':
            upsertPart(turn, ev.id, {
                kind: 'tool',
                tool: ev.tool,
                status: ev.status,
                title: ev.title,
                input: ev.input || ev.text,
                output: ev.output,
            });
            break;
        case 'error':
            if (ev.text) { turn.notes.push(ev.text); }
            break;
        case 'end':
            turn.status = ev.status || 'done';
            turn.done = true;
            if (ev.error) { turn.error = ev.error; }
            if (ev.turn_stopped === false) { turn.turnStopped = false; }
            if (ev.reply && !hasText(turn)) {
                upsertPart(turn, 'reply:' + run, { kind: 'text', text: ev.reply });
            }
            if (thread.activeRun === run) { thread.activeRun = null; }
            break;
        default:
            break;
        }
        return thread;
    }

    function hasText(turn) {
        for (var i = 0; i < turn.parts.length; i++) {
            if (turn.parts[i].kind === 'text' && turn.parts[i].text) { return true; }
        }
        return false;
    }

    /**
     * What a run row says about *how* it ended, in the terms the UI needs.
     *
     * `runs.error` is the only durable evidence: "cancelled by user" is already
     * the status label, so repeating it reads "stopped by you — cancelled by
     * user". The parenthesized variant is the one that matters — it says the
     * interrupt failed, so the turn may still be running.
     */
    function rowNote(run) {
        var err = run && run.error ? String(run.error) : '';
        return {
            error: err && !err.startsWith('cancelled by user') ? err : '',
            turnStopped: !err.startsWith('cancelled by user ('),
        };
    }

    /**
     * The `end` event a run row implies.
     *
     * The `end` frame cannot arrive over a stream that is already closed, so the
     * dashboard finalizes from the row instead — and must derive the same
     * honesty flags there, or a failed interrupt would read as a clean stop.
     */
    function endFromRow(run) {
        var note = rowNote(run);
        return {
            type: 'end',
            run: run.run_uid || ('run-' + run.id),
            status: run.status || 'done',
            error: note.error,
            turn_stopped: note.turnStopped,
        };
    }

    /** Build a thread from `/api/runs` rows (newest session, oldest first). */
    function fromRuns(runs) {
        var thread = emptyThread();
        var ordered = (runs || []).slice().sort(function (a, b) {
            return (a.id || 0) - (b.id || 0);
        });
        ordered.forEach(function (run) {
            var uid = run.run_uid || ('run-' + run.id);
            addUser(thread, uid, run.prompt || '', {
                sessionPk: run.session_pk === undefined ? null : run.session_pk,
                ocSid: run.opencode_session_id || '',
                at: run.created_at || '',
            });
            var turn = thread.turns[uid];
            turn.status = run.status || 'done';
            turn.done = statusView(turn.status, turn).terminal;
            // A run that is still going has no stored reply yet; attaching its
            // stream after this row was read is the only way a duplicate could
            // appear, so only a *terminal* run's output becomes a card.
            if (turn.done && run.output) {
                upsertPart(turn, 'output:' + uid, { kind: 'text', text: run.output });
            }
            var note = rowNote(run);
            if (note.error) { turn.error = note.error; }
            if (!note.turnStopped) { turn.turnStopped = false; }
        });
        return thread;
    }

    /**
     * How much of a first prompt a history entry shows.
     *
     * A native `<select>` clips at its own width with no ellipsis, so a longer
     * label is not "shortened", it is sliced mid-word: the chat's History field
     * read "You are Perun an AI agent chatting in a PerunCh" with no hint that
     * anything was missing. The label is therefore trimmed here — on a word
     * boundary, with an ellipsis — so the closed control and the open list show
     * the same, complete string.
     *
     * The budget is in *pixels* when the caller can measure (`maxWidth` + the
     * browser's own `measure`): a character count is a guess, and 44 wide glyphs are
     * not 44 narrow ones. Without a measurer — node, or a context-less browser — it
     * falls back to `HISTORY_LABEL_CHARS`, which still reads cleanly at the width
     * the control asks for.
     */
    var HISTORY_LABEL_CHARS = 44;

    function collapseSpace(prompt) {
        return String(prompt === null || prompt === undefined ? '' : prompt)
            .replace(/\s+/g, ' ').trim();
    }

    /** The longest prefix of *text* whose ellipsized form fits *maxWidth* pixels. */
    function fitToWidth(text, maxWidth, measure) {
        if (!(maxWidth > 0) || typeof measure !== 'function') { return null; }
        if (measure(text) <= maxWidth) { return text; }
        var ellipsis = '\u2026';
        var lo = 0;
        var hi = text.length;
        while (lo < hi) {
            var mid = Math.ceil((lo + hi) / 2);
            if (measure(text.slice(0, mid) + ellipsis) <= maxWidth) { lo = mid; }
            else { hi = mid - 1; }
        }
        if (lo <= 0) { return ellipsis; }
        var cut = text.slice(0, lo);
        var space = cut.lastIndexOf(' ');
        // Break on a word only when that keeps most of what already fits: a prompt
        // that is one long token (a URL, a stack trace) has no space to use.
        if (space >= lo / 2) { cut = cut.slice(0, space); }
        return cut.replace(/[\s,;:.\-\u2013\u2014]+$/, '') + ellipsis;
    }

    function historyLabel(prompt, opts) {
        var text = collapseSpace(prompt);
        var options = opts || {};
        var fitted = fitToWidth(text, options.maxWidth, options.measure);
        if (fitted !== null) { return fitted; }
        if (text.length <= HISTORY_LABEL_CHARS) { return text; }
        var cut = text.slice(0, HISTORY_LABEL_CHARS);
        var space = cut.lastIndexOf(' ');
        if (space >= HISTORY_LABEL_CHARS / 2) { cut = cut.slice(0, space); }
        return cut.replace(/[\s,;:.\-\u2013\u2014]+$/, '') + '\u2026';
    }

    /**
     * The text of one `<option>`: the session's title and how many runs it holds.
     *
     * The count is part of the string the browser paints, so it is part of what has
     * to fit — budgeting for the title alone clipped the " · 12" instead.
     */
    function historyOptionText(group, opts) {
        var options = opts || {};
        var count = Number(group && group.count) || 1;
        var suffix = ' \u00b7 ' + count;
        var title = (group && (group.title || group.label)) || '';
        if (options.maxWidth > 0 && typeof options.measure === 'function') {
            return historyLabel(title, {
                maxWidth: options.maxWidth - options.measure(suffix),
                measure: options.measure,
            }) + suffix;
        }
        return historyLabel(title) + suffix;
    }

    /** Group run rows into selectable sessions, newest first. */
    function groupSessions(runs) {
        var groups = {};
        var order = [];
        (runs || []).forEach(function (run) {
            var key = run.session_pk === null || run.session_pk === undefined
                ? 'run:' + (run.run_uid || run.id)
                : 'sess:' + run.session_pk;
            if (!groups[key]) {
                groups[key] = {
                    key: key,
                    sessionPk: run.session_pk === undefined ? null : run.session_pk,
                    ocSid: run.opencode_session_id || '',
                    label: '',
                    title: '',
                    count: 0,
                    updatedAt: 0,
                    newestId: 0,
                    runs: [],
                };
                order.push(key);
            }
            var group = groups[key];
            group.runs.push(run);
            group.count += 1;
            var id = Number(run.id) || 0;
            if (id > group.newestId) {
                group.newestId = id;
                group.updatedAt = run.created_at || group.updatedAt;
            }
            if (!group.label && run.prompt) {
                // `title` is the whole first prompt: the picker re-fits it to the
                // control's measured width, and a label cut to a fixed character
                // count here could not be widened back.
                group.title = collapseSpace(run.prompt);
                group.label = historyLabel(run.prompt);
            }
            if (!group.ocSid && run.opencode_session_id) {
                group.ocSid = run.opencode_session_id;
            }
        });
        return order.map(function (key) { return groups[key]; })
            .sort(function (a, b) { return b.newestId - a.newestId; });
    }

    /**
     * The honest five-state view. Never returns "done" for a run that was
     * cancelled or interrupted: a stopped run that may have done work must say
     * so (see run statuses `cancelled`, `interrupted`, `timeout`).
     */
    function statusView(status, turn) {
        var stoppedTurn = turn && turn.turnStopped === false;
        switch (status) {
        case 'done':
        case 'completed':
            return { label: 'done', tone: 'ok', terminal: true };
        case 'cancelled':
        case 'stopped':
            return stoppedTurn
                ? { label: 'stop requested — the turn may still be running', tone: 'warn', terminal: true }
                : { label: 'stopped by you', tone: 'warn', terminal: true };
        case 'interrupted':
            return { label: 'outcome unknown', tone: 'warn', terminal: true };
        case 'timeout':
            return { label: 'stopped (timeout)', tone: 'warn', terminal: true };
        case 'failed':
            return { label: 'failed', tone: 'err', terminal: true };
        case 'provider_error':
            return { label: 'provider error', tone: 'err', terminal: true };
        case 'queued':
            return { label: 'queued', tone: 'live', terminal: false };
        case '':
        case null:
        case undefined:
            return { label: 'running', tone: 'live', terminal: false };
        default:
            return { label: String(status), tone: 'live', terminal: false };
        }
    }

    // ------------------------------------------------------------------ DOM

    /**
     * What to say in the dictation button, or `''` when there is nothing installed.
     *
     * Hex types into whichever field has focus, so Perun does not need to know
     * that it was Hex - only that the shortcut exists on this machine, which
     * `/api/health` reports. A machine without it gets no control at all rather
     * than advice it cannot follow.
     */
    function dictationNote(info) {
        var hex = info && info.hex;
        if (!hex || !hex.installed) { return ''; }
        var suffix = hex.version ? ' ' + hex.version : '';
        return 'Voice: Hex' + suffix + ' is installed. Click Dictate, or hold your Hex shortcut - the transcript lands in this box.';
    }

    function dictateLabel(recording) {
        return recording ? '\u{1F3A4} Stop dictation' : '\u{1F3A4} Dictate';
    }

    /**
     * The Dictate button's whole state after one answer, as plain data.
     *
     * The click handler is then only a renderer, which is what makes the paths that
     * are hard to click through testable: Hex refusing because it is closed, Hex
     * dying *while recording* (the recording is over either way, so the next click
     * must start one rather than try to stop a dead one), and the launch that
     * follows either of them.
     */
    function dictationNext(state, action, res, info) {
        var recording = !!(state && state.recording);
        var needsLaunch = !!(state && state.needsLaunch);
        if (!res || res.ok === false) {
            needsLaunch = !!(res && res.code === 'not-running');
            // A dictation that ended in a refusal is not still recording, even when
            // the verb was `stop`: leaving the flag set made the next click send
            // `stop` again after Hex had been reopened.
            if (needsLaunch) { recording = false; }
            return {
                recording: recording,
                needsLaunch: needsLaunch,
                label: needsLaunch ? '\u25B6 Open Hex' : dictateLabel(recording),
                note: (res && res.message) || 'Hex did not answer.',
            };
        }
        if (action === 'launch') {
            return {
                recording: false,
                needsLaunch: false,
                label: dictateLabel(false),
                note: dictationNote(info) + ' Hex is open - click Dictate.',
            };
        }
        // A recovered composer says the useful thing again instead of keeping the
        // error that has just been fixed.
        recording = action === 'toggle' ? !recording : (action === 'start');
        return {
            recording: recording,
            needsLaunch: false,
            label: dictateLabel(recording),
            note: dictationNote(info),
        };
    }

    /**
     * A tool call's arguments, as a question an operator can read - or `null`.
     *
     * The shape is the contract, not the tool's name: OpenCode's `question`, its
     * `ask_user`, Perun's `perun_ask_operator` and whatever prefix the service puts
     * on them all carry a header, the question, and options with the sentence
     * explaining each. `null` means "not a question I understand": the caller then
     * keeps the raw arguments it would have shown anyway.
     */
    function questionView(input) {
        var data = input;
        if (typeof data === 'string') {
            try { data = JSON.parse(data); } catch (e) { return null; }
        }
        if (!data || typeof data !== 'object') { return null; }
        var list = data.questions;
        if (!Array.isArray(list) && Array.isArray(data.options)) { list = [data]; }
        if (!Array.isArray(list) || !list.length) { return null; }
        var out = [];
        list.slice(0, 4).forEach(function (q) {
            if (!q || typeof q !== 'object') { return; }
            var options = Array.isArray(q.options) ? q.options : [];
            out.push({
                header: String(q.header || ''),
                question: String(q.question || q.text || ''),
                options: options.slice(0, 8).map(function (o) {
                    if (o && typeof o === 'object') {
                        return { label: String(o.label || ''),
                                 description: String(o.description || '') };
                    }
                    return { label: String(o == null ? '' : o), description: '' };
                }),
            });
        });
        return out.length ? out : null;
    }

    function questionNode(item) {
        var wrap = el('div', { class: 'orch-question' });
        if (item.header) {
            wrap.appendChild(el('div', { class: 'orch-question-header' }, item.header));
        }
        if (item.question) {
            wrap.appendChild(el('div', { class: 'orch-question-text' }, item.question));
        }
        if (item.options.length) {
            var list = el('ul', { class: 'orch-question-options' });
            item.options.forEach(function (o) {
                var li = el('li', {});
                if (o.label) { li.appendChild(el('span', { class: 'orch-question-label' }, o.label)); }
                if (o.description) { li.appendChild(el('span', { class: 'orch-question-desc' }, o.description)); }
                list.appendChild(li);
            });
            wrap.appendChild(list);
        }
        return wrap;
    }

    function el(tag, attrs, text) {
        var node = document.createElement(tag);
        if (attrs) {
            Object.keys(attrs).forEach(function (key) {
                if (key === 'class') { node.className = attrs[key]; }
                else if (key === 'dataset') {
                    Object.keys(attrs.dataset).forEach(function (k) {
                        node.dataset[k] = attrs.dataset[k];
                    });
                } else { node.setAttribute(key, attrs[key]); }
            });
        }
        if (text !== undefined && text !== null) { node.textContent = String(text); }
        return node;
    }

    /**
     * Mount the chat. `opts` supplies the host application's helpers:
     *   renderMarkdown(text) -> html string
     *   onSend(text), onStop(), onNewSession(), onSelectSession(key)
     */
    function mount(host, opts) {
        var options = opts || {};
        var md = options.renderMarkdown || function (t) { return String(t); };

        var log = el('div', { class: 'chat-log' });
        var jump = el('button', { class: 'orch-jump', type: 'button' }, '↓ Jump to latest');
        jump.hidden = true;
        var empty = el('div', { class: 'empty orch-empty' },
            'Ask me anything about your projects — or tell me to create, launch, or remove one.');
        log.appendChild(empty);

        var input = el('textarea', {
            id: 'orch-input', rows: '1',
            placeholder: 'Ask Perun to do something…  (Enter to send · Shift+Enter for a newline)',
        });
        var send = el('button', { class: 'btn primary', id: 'orch-send', type: 'button' }, '➤ Send');
        var stop = el('button', { class: 'btn danger ghost', id: 'orch-stop', type: 'button' }, '■ Stop');
        stop.hidden = true;

        // Dictation, the way the OpenCode app offers it: a Voice button when Hex is
        // installed, an install tip when it is not, and no audio code of our own.
        // Hex pastes wherever the cursor is, so every path below ends in input.focus.
        var hex = (options.dictation && options.dictation.hex) || null;
        var hexInstalled = !!(hex && hex.installed);
        var recording = false;
        var needsLaunch = false;
        var dictate = null;

        var composer = el('div', { class: 'chat-composer' });
        composer.appendChild(input);
        if (hexInstalled) {
            dictate = el('button', {
                class: 'btn ghost', id: 'orch-dictate', type: 'button',
                title: 'Start or stop a Hex dictation - the transcript lands in this box',
            }, dictateLabel(false));
            composer.appendChild(dictate);
        }
        composer.appendChild(stop);
        composer.appendChild(send);

        // A file handed over as a *path*: an image pasted into a terminal travels as a
        // bitmap through the OS clipboard, and a busy session times that read out. A
        // path is text, pastes everywhere, and the agent opens the file itself.
        if (options.onPickFile) {
            var attach = el('button', {
                class: 'btn ghost', id: 'orch-attach', type: 'button',
                title: 'Copy the path of a file - a path pastes where an image cannot',
                'aria-label': 'Copy the path of a file',
            }, '\u{1F4CE}');
            attach.addEventListener('click', function () {
                attach.disabled = true;
                // A dialog can take a moment to appear (and Windows may open it behind
                // the browser), so say something at once rather than leaving a dead
                // button for the length of a timeout.
                setNote('Opening the file dialog…');
                Promise.resolve(options.onPickFile()).then(function (res) {
                    attach.disabled = false;
                    var base = dictationNote(options.dictation);
                    var message = (res && res.message) || 'No file chosen.';
                    // A success is a footnote to the dictation hint; a refusal replaces it.
                    setNote(res && res.ok && base ? base + ' ' + message : message);
                    input.focus();
                }, function (err) {
                    attach.disabled = false;
                    setNote((err && err.message) || String(err));
                    input.focus();
                });
            });
            composer.appendChild(attach);
        }
        var chat = el('div', { class: 'chat card' });
        chat.appendChild(log);
        chat.appendChild(jump);
        // The hint sits *above* the composer, not below it: the card's height is a
        // `calc()` that is a few pixels taller than the window, so anything appended
        // after the composer falls into the part `overflow: hidden` clips away.
        var dictation = el('div', { class: 'orch-dictation', role: 'note' },
            dictationNote(options.dictation));
        dictation.hidden = !dictation.textContent;
        chat.appendChild(dictation);

        function setNote(text) {
            dictation.textContent = text || '';
            dictation.hidden = !dictation.textContent;
        }

        if (!hexInstalled && options.tip) {
            var tip = el('div', { class: 'orch-tip' });
            tip.appendChild(el('span', null,
                'Hex types what you say into this box - free, offline, and it works in every app. '));
            tip.appendChild(el('a', {
                href: 'https://anoma.ly/hex/?utm_source=perun&utm_campaign=tip-hex',
                target: '_blank', rel: 'noreferrer noopener',
            }, 'Install Hex'));
            var dismiss = el('button', {
                class: 'orch-tip-x', type: 'button', title: 'Dismiss this tip', 'aria-label': 'Dismiss',
            }, '\u00d7');
            dismiss.addEventListener('click', function () {
                tip.remove();
                if (options.onDismissTip) { options.onDismissTip(); }
            });
            tip.appendChild(dismiss);
            chat.appendChild(tip);
        }
        chat.appendChild(composer);
        host.appendChild(chat);

        var thread = emptyThread();
        var nodes = {};          // turn key -> {user, assistant, parts:{}, status}
        var running = false;
        var frame = 0;

        /**
         * Coalesce renders to one per animation frame.
         *
         * A delta stream can deliver hundreds of events a second; rendering each
         * one re-parses the markdown of the growing card and forces layout
         * (`scrollHeight`) every time. Drawing at most once per frame keeps that
         * bounded without changing what is shown.
         */
        function scheduleRender() {
            if (frame) { return; }
            frame = requestAnimationFrame(function () {
                frame = 0;
                render();
            });
        }

        function renderNow() {
            if (frame) { cancelAnimationFrame(frame); frame = 0; }
            render();
        }

        function isPinned() {
            return log.scrollHeight - log.scrollTop - log.clientHeight < 32;
        }

        function scrollToEnd() {
            log.scrollTop = log.scrollHeight;
            jump.hidden = true;
        }

        function setRunning(on) {
            running = !!on;
            send.disabled = running;
            input.disabled = running;
            if (dictate) { dictate.disabled = running; }
            stop.hidden = !running;
            if (!running) { input.focus(); }
        }

        function ensureNodes(key) {
            if (nodes[key]) { return nodes[key]; }
            empty.hidden = true;
            var user = el('div', { class: 'chat-msg user' });
            user.appendChild(el('div', { class: 'chat-role' }, 'You'));
            user.appendChild(el('div', { class: 'chat-body md-body' }));
            var assistant = el('div', { class: 'chat-msg assistant' });
            var head = el('div', { class: 'chat-role' }, 'Perun');
            var chip = el('span', { class: 'orch-chip', dataset: { tone: 'live' } }, 'running');
            head.appendChild(chip);
            assistant.appendChild(head);
            var body = el('div', { class: 'chat-body orch-body' });
            assistant.appendChild(body);
            log.appendChild(user);
            log.appendChild(assistant);
            nodes[key] = { user: user, assistant: assistant, chip: chip, body: body,
                           parts: {}, rendered: {} };
            return nodes[key];
        }

        function renderPart(ref, card) {
            var node = ref.parts[card.id];
            if (!node) {
                node = el('div', { class: 'orch-part', dataset: { kind: card.kind } });
                ref.parts[card.id] = node;
                ref.body.appendChild(node);
            }
            // The "already rendered" marker lives in JS, not in a data attribute:
            // a text part can be 100 KB, and mirroring it into the DOM would
            // double the memory for nothing.
            if (card.kind === 'text') {
                if (ref.rendered[card.id] === card.text) { return; }
                ref.rendered[card.id] = card.text;
                node.className = 'orch-part orch-text md-body';
                node.innerHTML = md(card.text || '');
                return;
            }
            if (card.kind === 'reasoning') {
                if (ref.rendered[card.id] === card.text) { return; }
                ref.rendered[card.id] = card.text;
                var wasOpen = !!(node.firstChild && node.firstChild.open);
                node.innerHTML = '';
                var rd = el('details', { class: 'orch-reasoning' });
                rd.open = wasOpen;
                rd.appendChild(el('summary', {}, 'Reasoning'));
                var rbody = el('div', { class: 'md-body' });
                rbody.innerHTML = md(card.text || '');
                rd.appendChild(rbody);
                node.appendChild(rd);
                return;
            }
            if (card.kind === 'tool') {
                var sig = [card.tool, card.status, card.title, card.input,
                           (card.output || '').length].join('\u0000');
                if (ref.rendered[card.id] === sig) { return; }
                ref.rendered[card.id] = sig;
                // A phase change must not collapse a card the operator opened.
                var first = !node.firstChild;
                var expanded = !!(node.firstChild && node.firstChild.open);
                node.innerHTML = '';
                // The *shape* decides, not the tool's name: `question`, OpenCode's
                // `ask_user`, Perun's own `perun_ask_operator` and whatever the
                // service prefixes them with all carry the same arguments, and a
                // name that does not match exactly would silently render raw JSON.
                var asked = questionView(card.input);
                var det = el('details', { class: 'orch-tool', dataset: { status: card.status || 'running' } });
                // A question is the point of the turn, so its card opens itself once;
                // after that the operator's own expand/collapse wins.
                det.open = expanded || (first && !!asked);
                var sum = el('summary', {});
                sum.appendChild(el('span', { class: 'orch-tool-name' }, card.tool || 'tool'));
                if (card.title) { sum.appendChild(el('span', { class: 'orch-tool-title' }, card.title)); }
                sum.appendChild(el('span', { class: 'orch-tool-status' }, card.status || 'running'));
                det.appendChild(sum);
                if (asked) {
                    asked.forEach(function (item) { det.appendChild(questionNode(item)); });
                } else if (card.input) {
                    det.appendChild(el('pre', { class: 'orch-tool-input' }, card.input));
                }
                if (card.output) {
                    det.appendChild(el('pre', { class: 'orch-tool-output' }, card.output));
                }
                node.appendChild(det);
            }
        }

        function render() {
            var pinned = isPinned();
            thread.order.forEach(function (key) {
                var turn = thread.turns[key];
                var ref = ensureNodes(key);
                if (ref.user.dataset.text !== turn.prompt) {
                    ref.user.dataset.text = turn.prompt;
                    ref.user.querySelector('.chat-body').innerHTML = md(turn.prompt || '');
                }
                var view = statusView(turn.status, turn);
                var text = view.label;
                if (turn.error && view.terminal && turn.error !== 'cancelled by user') {
                    // A provider traceback is up to 4000 characters; the chip is
                    // a one-line label, so clamp it and keep the whole reason in
                    // the tooltip.
                    var reason = String(turn.error).replace(/\s+/g, ' ').trim();
                    text += ' — ' + (reason.length > 160
                        ? reason.slice(0, 157) + '…' : reason);
                    ref.chip.title = String(turn.error);
                } else if (ref.chip.title) {
                    ref.chip.removeAttribute('title');
                }
                if (ref.chip.textContent !== text) { ref.chip.textContent = text; }
                if (ref.chip.dataset.tone !== view.tone) { ref.chip.dataset.tone = view.tone; }
                turn.parts.forEach(function (card) { renderPart(ref, card); });
                if (turn.notes.length) {
                    var note = 'notes:' + key;
                    var noteCard = { id: note, kind: 'text', text: turn.notes.map(function (n) {
                        return '> ⚠ ' + n;
                    }).join('\n\n') };
                    renderPart(ref, noteCard);
                }
            });
            if (pinned) { scrollToEnd(); }
            else { jump.hidden = !thread.order.length; }
        }

        var controller = {
            get thread() { return thread; },
            setThread: function (next) {
                thread = next || emptyThread();
                Object.keys(nodes).forEach(function (key) {
                    nodes[key].user.remove();
                    nodes[key].assistant.remove();
                });
                nodes = {};
                empty.hidden = thread.order.length > 0;
                renderNow();
                scrollToEnd();
            },
            addUser: function (key, text, meta) {
                addUser(thread, key, text, meta);
                renderNow();
            },
            retarget: function (from, to) {
                retarget(thread, from, to);
                if (nodes[from]) { nodes[to] = nodes[from]; delete nodes[from]; }
                renderNow();
            },
            applyEvent: function (ev) {
                applyEvent(thread, ev);
                if (ev && ev.type === 'end') { setRunning(false); }
                scheduleRender();
            },
            setRunning: setRunning,
            isRunning: function () { return running; },
            clear: function () {
                controller.setThread(emptyThread());
            },
            destroy: function () {
                if (frame) { cancelAnimationFrame(frame); frame = 0; }
                chat.remove();
            },
        };

        jump.addEventListener('click', scrollToEnd);
        log.addEventListener('scroll', function () {
            if (isPinned()) { jump.hidden = true; }
            else if (thread.order.length) { jump.hidden = false; }
        });
        send.addEventListener('click', function () {
            if (options.onSend && !running) { options.onSend(input.value); }
        });
        stop.addEventListener('click', function () {
            if (options.onStop) { options.onStop(); }
        });
        input.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                if (options.onSend && !running) { options.onSend(input.value); }
            }
        });
        if (dictate) {
            dictate.addEventListener('click', function () {
                if (running || dictate.disabled) { return; }
                var action = needsLaunch ? 'launch' : (recording ? 'stop' : 'start');
                var state = function () { return { recording: recording, needsLaunch: needsLaunch }; };
                function apply(next) {
                    recording = next.recording;
                    needsLaunch = next.needsLaunch;
                    dictate.textContent = next.label;
                    if (recording) { dictate.classList.add('recording'); }
                    else { dictate.classList.remove('recording'); }
                    setNote(next.note);
                    dictate.disabled = running;
                    // Hex pastes the transcript wherever the cursor is: the click
                    // that started or stopped it must not be where it lands.
                    input.focus();
                }
                dictate.disabled = true;
                if (action === 'start') { input.focus(); }
                var pending = options.onDictate ? options.onDictate(action) : null;
                Promise.resolve(pending).then(function (res) {
                    apply(dictationNext(state(), action, res, options.dictation));
                }, function (err) {
                    apply(dictationNext(state(), action,
                        { ok: false, message: (err && err.message) || String(err) },
                        options.dictation));
                });
            });
        }
        // The host reads and clears the textarea so a rejected send keeps the text.
        controller.readInput = function () { return input.value; };
        controller.clearInput = function () { input.value = ''; };
        controller.focus = function () { input.focus(); };
        input.focus();
        return controller;
    }

    return {
        emptyThread: emptyThread,
        addUser: addUser,
        retarget: retarget,
        applyEvent: applyEvent,
        applyText: applyText,
        streamKey: streamKey,
        fromRuns: fromRuns,
        rowNote: rowNote,
        endFromRow: endFromRow,
        groupSessions: groupSessions,
        historyLabel: historyLabel,
        historyOptionText: historyOptionText,
        fitToWidth: fitToWidth,
        statusView: statusView,
        dictationNote: dictationNote,
        dictateLabel: dictateLabel,
        dictationNext: dictationNext,
        questionView: questionView,
        mount: mount,
    };
});
