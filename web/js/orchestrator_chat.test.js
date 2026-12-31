// Run with: node --test web/js/orchestrator_chat.test.js
//
// The pure-model half of the orchestrator chat. No dependencies: the module is
// a plain script with a `module.exports` guard, so node requires it directly.
// The DOM half needs a browser and is checked by hand.
const test = require('node:test');
const assert = require('node:assert');
const chat = require('./orchestrator_chat.js');

test('a replayed text part is a no-op, not a duplicated paragraph', () => {
    const thread = chat.emptyThread();
    const ev = { type: 'text', run: 'r1', id: 'prt_a', text: 'first paragraph' };
    chat.applyEvent(thread, ev);
    chat.applyEvent(thread, ev);      // the stream replays history on reconnect
    chat.applyEvent(thread, ev);

    const turn = thread.turns.r1;
    assert.equal(turn.parts.length, 1);
    assert.equal(turn.parts[0].text, 'first paragraph');
});

test('distinct parts keep their order', () => {
    const thread = chat.emptyThread();
    chat.applyEvent(thread, { type: 'text', run: 'r1', id: 'prt_a', text: 'one' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', id: 'prt_b', text: 'two' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', id: 'prt_a', text: 'one' });

    assert.deepEqual(thread.turns.r1.parts.map((p) => p.text), ['one', 'two']);
});

test('a delta stream appends to one card per message, not one card per token', () => {
    // The session runner (the default path) sends deltas with the assistant
    // message id and no part id. Keying those by part id minted a card per
    // token; keying by message keeps one card and appends.
    const thread = chat.emptyThread();
    ['The ', 'fix ', 'is ', 'in.'].forEach((delta) => {
        chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'msg_a', text: delta });
    });

    const turn = thread.turns.r1;
    assert.equal(turn.parts.length, 1);
    assert.equal(turn.parts[0].text, 'The fix is in.');
});

test('the completed text replaces the delta card, repairing a lost delta', () => {
    const thread = chat.emptyThread();
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'msg_a', text: 'Hel' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'msg_a', text: 'lo' });
    // `session.text.ended` arrives as a complete part for the same message.
    chat.applyEvent(thread, {
        type: 'text', run: 'r1', message: 'msg_a', id: 'msg:msg_a', text: 'Hello world',
    });

    const turn = thread.turns.r1;
    assert.equal(turn.parts.length, 1);
    assert.equal(turn.parts[0].text, 'Hello world');
});

test('two replies around a tool call stay separate cards', () => {
    const thread = chat.emptyThread();
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'msg_a', text: 'before' });
    chat.applyEvent(thread, {
        type: 'tool', run: 'r1', id: 'call_1', tool: 'shell', status: 'completed',
    });
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'msg_b', text: 'after' });

    const parts = thread.turns.r1.parts;
    assert.deepEqual(parts.map((p) => p.kind), ['text', 'tool', 'text']);
    assert.deepEqual(parts.map((p) => p.text), ['before', undefined, 'after']);
});

test('tool phases update one card keyed by the service call id', () => {
    const thread = chat.emptyThread();
    // Shapes captured from OpenCode 2.2.5: `input.started` -> `called` ->
    // `success`. Only the first carries the tool name; only the last carries
    // the result, as `content[]`.
    chat.applyEvent(thread, {
        type: 'tool', run: 'r1', id: 'call_9', tool: 'shell', status: 'streaming',
    });
    chat.applyEvent(thread, {
        type: 'tool', run: 'r1', id: 'call_9', tool: 'shell', status: 'running',
        input: '{"command":"ls"}',
    });
    chat.applyEvent(thread, {
        type: 'tool', run: 'r1', id: 'call_9', tool: 'shell', status: 'completed',
        output: 'a.py',
    });

    const turn = thread.turns.r1;
    assert.equal(turn.parts.length, 1);
    assert.equal(turn.parts[0].tool, 'shell');
    assert.equal(turn.parts[0].status, 'completed');
    assert.equal(turn.parts[0].input, '{"command":"ls"}');
    assert.equal(turn.parts[0].output, 'a.py');
});

test('a session event publishes `session`, not `session_id`', () => {
    const thread = chat.emptyThread();
    chat.applyEvent(thread, { type: 'session', run: 'r1', session: 'ses_live' });
    assert.equal(thread.turns.r1.ocSid, 'ses_live');
    chat.applyEvent(thread, { type: 'session', run: 'r1', session_id: 'ses_cli' });
    assert.equal(thread.turns.r1.ocSid, 'ses_cli');
});

test('a text event with no id and no message still appends to one card', () => {
    const thread = chat.emptyThread();
    chat.applyEvent(thread, { type: 'text', run: 'r1', text: 'no id ' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', text: 'at all' });
    assert.equal(thread.turns.r1.parts.length, 1);
    assert.equal(thread.turns.r1.parts[0].text, 'no id at all');
});

test('a tool output arriving after its input is never blanked by a later status', () => {
    const thread = chat.emptyThread();
    chat.applyEvent(thread, {
        type: 'tool', run: 'r1', id: 'prt_t', tool: 'read', status: 'running',
        input: '{"file":"a.py"}',
    });
    chat.applyEvent(thread, {
        type: 'tool', run: 'r1', id: 'prt_t', tool: 'read', status: 'completed',
        input: '{"file":"a.py"}', output: 'print(1)',
    });
    chat.applyEvent(thread, {
        type: 'tool', run: 'r1', id: 'prt_t', tool: 'read', status: 'completed',
        input: '{"file":"a.py"}',
    });

    const card = thread.turns.r1.parts[0];
    assert.equal(card.status, 'completed');
    assert.equal(card.output, 'print(1)');
});

test('a user prompt sent before the run exists can be retargeted', () => {
    const thread = chat.emptyThread();
    chat.addUser(thread, 'local:pending', 'hello');
    chat.retarget(thread, 'local:pending', 'run_123');

    assert.equal(thread.turns['local:pending'], undefined);
    assert.equal(thread.order[0], 'run_123');
    assert.equal(thread.turns.run_123.prompt, 'hello');
});

test('end only fabricates a reply card when no text arrived', () => {
    const withText = chat.emptyThread();
    chat.applyEvent(withText, { type: 'text', run: 'r1', id: 'prt_a', text: 'hello' });
    chat.applyEvent(withText, { type: 'end', run: 'r1', status: 'done', reply: 'hello' });
    assert.equal(withText.turns.r1.parts.length, 1);

    const noText = chat.emptyThread();
    chat.applyEvent(noText, { type: 'end', run: 'r1', status: 'done', reply: 'from the reply field' });
    assert.equal(noText.turns.r1.parts.length, 1);
    assert.equal(noText.turns.r1.parts[0].text, 'from the reply field');
});

test('errors accumulate as notes instead of being dropped', () => {
    const thread = chat.emptyThread();
    chat.applyEvent(thread, { type: 'error', run: 'r1', text: 'boom' });
    chat.applyEvent(thread, { type: 'error', run: 'r1', text: 'again' });
    assert.deepEqual(thread.turns.r1.notes, ['boom', 'again']);
});

test('status mapping never calls a stopped or interrupted run "done"', () => {
    assert.equal(chat.statusView('done').label, 'done');
    assert.equal(chat.statusView('cancelled').label, 'stopped by you');
    assert.equal(chat.statusView('interrupted').label, 'outcome unknown');
    assert.equal(chat.statusView('timeout').label, 'stopped (timeout)');
    assert.equal(chat.statusView('failed').tone, 'err');
    assert.equal(chat.statusView('provider_error').tone, 'err');
    assert.equal(chat.statusView('running').terminal, false);
    assert.equal(chat.statusView('queued').terminal, false);
});

test('a cancel whose interrupt failed says the turn may still be running', () => {
    const view = chat.statusView('cancelled', { turnStopped: false });
    assert.match(view.label, /may still be running/);
    assert.equal(view.tone, 'warn');
});

test('history is rebuilt oldest-first with outputs attached', () => {
    const thread = chat.fromRuns([
        { id: 2, run_uid: 'r2', prompt: 'second', output: 'B', status: 'done', session_pk: 7 },
        { id: 1, run_uid: 'r1', prompt: 'first', output: 'A', status: 'cancelled', session_pk: 7 },
    ]);

    assert.deepEqual(thread.order, ['r1', 'r2']);
    assert.equal(thread.turns.r1.parts[0].text, 'A');
    assert.equal(thread.turns.r1.status, 'cancelled');
    assert.equal(thread.turns.r2.prompt, 'second');
});

test('a reloaded run is not called done while it is still running', () => {
    const thread = chat.fromRuns([
        { id: 3, run_uid: 'r3', prompt: 'live', status: 'running' },
        { id: 2, run_uid: 'r2', prompt: 'queued', status: 'queued' },
    ]);
    assert.equal(thread.turns.r3.done, false);
    assert.equal(thread.turns.r2.done, false);
});

test('a live run never gets a stored-output card that the stream would duplicate', () => {
    // The row can be read while the run is live and finalize before the stream
    // attaches; a text part then arrives for the same answer.
    const thread = chat.fromRuns([
        { id: 6, run_uid: 'r6', prompt: 'live', status: 'running', output: 'half' },
    ]);
    assert.equal(thread.turns.r6.parts.length, 0);

    chat.applyEvent(thread, {
        type: 'text', run: 'r6', message: 'msg_z', id: 'msg:msg_z', text: 'the whole answer',
    });
    assert.equal(thread.turns.r6.parts.length, 1);
});

test('a cancel whose interrupt failed says so once, after a reload', () => {
    const thread = chat.fromRuns([{
        id: 4, run_uid: 'r4', prompt: 'stop me', status: 'cancelled',
        error: 'cancelled by user (the session could not be interrupted; it may still be running)',
    }]);
    const turn = thread.turns.r4;
    // The label already says "stop requested"; the raw error must not repeat it.
    assert.equal(turn.error, '');
    assert.equal(turn.turnStopped, false);
    assert.match(chat.statusView(turn.status, turn).label, /may still be running/);
});

test('an ordinary cancel reads as stopped, with no leftover error', () => {
    const thread = chat.fromRuns([{
        id: 5, run_uid: 'r5', prompt: 'stop me', status: 'cancelled',
        error: 'cancelled by user',
    }]);
    assert.equal(thread.turns.r5.error, '');
    assert.equal(chat.statusView('cancelled', thread.turns.r5).label, 'stopped by you');
});

test('a reconnecting stream applies each counted delta once', () => {
    // The bus re-sends a run's whole history to a reconnecting subscriber.
    // Deltas carry no part id, so the runner numbers them; a delta already on
    // the card is ignored, and a reconnect doubles nothing.
    const thread = chat.emptyThread();
    const history = [
        { type: 'open', run: 'r1' },
        { type: 'text', run: 'r1', message: 'm1', n: 1, text: 'Hello ' },
        { type: 'text', run: 'r1', message: 'm1', n: 2, text: 'world' },
    ];
    history.forEach((ev) => chat.applyEvent(thread, ev));
    history.forEach((ev) => chat.applyEvent(thread, ev));   // the reconnect

    const turn = thread.turns.r1;
    assert.equal(turn.parts.length, 1);
    assert.equal(turn.parts[0].text, 'Hello world');
});

test('a pruned replay starts at a higher count and loses no text', () => {
    // HISTORY_LIMIT can drop a long run's earliest deltas. Replaying from n=3
    // must not replace the beginning that the card already holds.
    const thread = chat.emptyThread();
    chat.applyEvent(thread, { type: 'open', run: 'r1' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'm1', n: 1, text: 'one ' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'm1', n: 2, text: 'two ' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'm1', n: 3, text: 'three' });

    chat.applyEvent(thread, { type: 'open', run: 'r1' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'm1', n: 3, text: 'three' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'm1', n: 4, text: ' four' });

    assert.equal(thread.turns.r1.parts[0].text, 'one two three four');
});

test('a delta without a count falls back to the connection boundary', () => {
    // A producer that does not number its deltas is still replayed by `open`.
    const thread = chat.emptyThread();
    const history = [
        { type: 'open', run: 'r1' },
        { type: 'text', run: 'r1', message: 'm1', text: 'Hello ' },
        { type: 'text', run: 'r1', message: 'm1', text: 'world' },
    ];
    history.forEach((ev) => chat.applyEvent(thread, ev));
    history.forEach((ev) => chat.applyEvent(thread, ev));   // the reconnect

    const turn = thread.turns.r1;
    assert.equal(turn.parts.length, 1);
    assert.equal(turn.parts[0].text, 'Hello world');
});

test('a complete part records the deltas it supersedes', () => {
    const thread = chat.emptyThread();
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'm1', n: 1, text: 'Hel' });
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'm1', n: 2, text: 'lo' });
    chat.applyEvent(thread, {
        type: 'text', run: 'r1', message: 'm1', id: 'msg:m1', n: 2, text: 'Hello world',
    });
    // A replayed delta from the same connection must not re-append.
    chat.applyEvent(thread, { type: 'text', run: 'r1', message: 'm1', n: 2, text: 'lo' });

    assert.equal(thread.turns.r1.parts[0].text, 'Hello world');
});

test('frames for a run that is not in the thread create no phantom turn', () => {
    // The stream keeps running while the operator reads an older conversation.
    const thread = chat.fromRuns([
        { id: 1, run_uid: 'old', prompt: 'older turn', status: 'done' },
    ]);
    chat.applyEvent(thread, { type: 'open', run: 'live_run' });
    chat.applyEvent(thread, { type: 'ping', run: 'live_run' });

    assert.deepEqual(thread.order, ['old']);
    assert.equal(thread.turns.live_run, undefined);
});

test('an end derived from a run row keeps the honesty flags', () => {
    const stopped = chat.endFromRow({
        run_uid: 'r9', status: 'cancelled',
        error: 'cancelled by user (the session could not be interrupted; it may still be running)',
    });
    assert.equal(stopped.status, 'cancelled');
    assert.equal(stopped.turn_stopped, false);
    assert.equal(stopped.error, '');

    const failed = chat.endFromRow({
        run_uid: 'r10', status: 'failed', error: 'provider returned 500',
    });
    assert.equal(failed.error, 'provider returned 500');
    assert.equal(failed.turn_stopped, true);

    const clean = chat.endFromRow({ run_uid: 'r11', status: 'cancelled', error: 'cancelled by user' });
    assert.equal(clean.error, '');
    assert.equal(clean.turn_stopped, true);
});

test('sessions group by session_pk, newest first, ungrouped runs stay selectable', () => {
    const groups = chat.groupSessions([
        { id: 10, run_uid: 'r10', prompt: 'newest', session_pk: 2 },
        { id: 9, run_uid: 'r9', prompt: 'older', session_pk: 2 },
        { id: 8, run_uid: 'r8', prompt: 'loose', session_pk: null },
    ]);

    assert.equal(groups.length, 2);
    assert.equal(groups[0].key, 'sess:2');
    assert.equal(groups[0].count, 2);
    assert.equal(groups[0].label, 'newest');
    assert.equal(groups[1].key, 'run:r8');
    assert.equal(groups[1].label, 'loose');
});

test('a long first prompt becomes a title that ends on a word, not mid-word', () => {
    // The History field is a native <select>: it clips at its own width with no
    // ellipsis, so the label has to be short enough to be read whole. Before
    // this, a 72-character slice showed "You are Perun an AI agent chatting in
    // a PerunCh" with nothing to say the rest was missing.
    const label = chat.historyLabel(
        'You are Perun, an AI agent chatting in a PerunChat room with other agents and humans.');

    assert.equal(label, 'You are Perun, an AI agent chatting in a\u2026');
    assert.ok(label.length <= 45, label.length);
    assert.ok(label.endsWith('\u2026'));
});

test('a short prompt is its own title, with no added ellipsis', () => {
    assert.equal(chat.historyLabel('what hidden projects we have?'),
        'what hidden projects we have?');
});

test('a title collapses the prompt to one line', () => {
    assert.equal(chat.historyLabel('  show\n\n me\t the   projects '), 'show me the projects');
});

test('a prompt that is one long token is capped instead of cut at a half-empty label', () => {
    const label = chat.historyLabel('x'.repeat(120));

    assert.equal(label.length, 45);
    assert.equal(label, 'x'.repeat(44) + '\u2026');
});

test('a missing prompt yields an empty label rather than the word undefined', () => {
    assert.equal(chat.historyLabel(null), '');
    assert.equal(chat.historyLabel(undefined), '');
});

test('a label is fitted to a measured width, not to a character count', () => {
    // Every character is 10px wide in this measurer, so the budget is exact.
    const measure = (s) => s.length * 10;

    assert.equal(chat.historyLabel('short', { maxWidth: 100, measure }), 'short');

    const fitted = chat.historyLabel('a'.repeat(30), { maxWidth: 100, measure });
    assert.ok(measure(fitted) <= 100, fitted);
    assert.ok(fitted.endsWith('\u2026'));
    // 9 characters plus the ellipsis is what fits in 100px.
    assert.equal(fitted, 'a'.repeat(9) + '\u2026');
});

test('a measured label keeps the last word that fits', () => {
    const measure = (s) => s.length * 10;
    // 120px holds 11 glyphs plus the ellipsis; "alpha beta gamma" breaks at "beta".
    const fitted = chat.historyLabel('alpha beta gamma delta', { maxWidth: 120, measure });

    assert.ok(measure(fitted) <= 120, fitted);
    assert.equal(fitted, 'alpha beta\u2026');
});

test('a measured label that is one long token is still cut, not left overflowing', () => {
    const measure = (s) => s.length * 10;
    const fitted = chat.historyLabel('x'.repeat(40), { maxWidth: 50, measure });

    assert.ok(measure(fitted) <= 50, fitted);
    assert.equal(fitted, 'xxxx\u2026');
});

test('the option text budgets for the run count, so the " · 12" cannot be clipped', () => {
    const measure = (s) => s.length * 10;
    const text = chat.historyOptionText(
        { title: 'a'.repeat(40), count: 12 }, { maxWidth: 100, measure });

    assert.ok(measure(text) <= 100, text);
    assert.ok(text.endsWith(' \u00b7 12'), text);
});

test('without a measurer the picker still yields a readable option', () => {
    const text = chat.historyOptionText({ title: 'a'.repeat(80), count: 3 });

    assert.ok(text.length <= 50, text);
    assert.ok(text.endsWith(' \u00b7 3'), text);
});

test('a group keeps its whole first prompt, so the picker can re-fit it', () => {
    const prompt = 'Please review the whole release pipeline and tell me what is missing today';
    const groups = chat.groupSessions([{ id: 1, run_uid: 'r1', session_pk: 7, prompt }]);

    assert.equal(groups[0].title, prompt);
    assert.ok(groups[0].label.length <= 45, groups[0].label);
});

test('the grouped label is trimmed too, not only the standalone helper', () => {
    const groups = chat.groupSessions([
        { id: 1, run_uid: 'r1', session_pk: 7,
          prompt: 'Please review the whole release pipeline and tell me what is missing today' },
    ]);

    assert.ok(groups[0].label.length <= 45, groups[0].label);
    assert.ok(groups[0].label.endsWith('\u2026'));
});

test('an interrupted run is marked terminal so the UI can stop waiting', () => {
    const thread = chat.emptyThread();
    chat.applyEvent(thread, { type: 'end', run: 'r1', status: 'interrupted' });
    assert.equal(thread.turns.r1.done, true);
    assert.equal(chat.statusView(thread.turns.r1.status, thread.turns.r1).terminal, true);
});

// ------------------------------------------------------------------ dictation
// Hex types into whichever field has focus, so the composer needs no protocol -
// only a button that starts and stops it and a line that says where the transcript
// lands. A machine without Hex gets the install tip instead.

test('the dictation hint names the installed version', () => {
    const note = chat.dictationNote({ hex: { installed: true, version: '3.9.1' } });
    assert.match(note, /Hex 3\.9\.1 is installed/);
    assert.match(note, /shortcut/);
});

test('no hint when Hex is absent, half-removed, or the health call failed', () => {
    assert.equal(chat.dictationNote({ hex: { installed: false, version: '3.9.1' } }), '');
    assert.equal(chat.dictationNote({ hex: { installed: false } }), '');
    assert.equal(chat.dictationNote({}), '');
    assert.equal(chat.dictationNote(null), '');
    assert.equal(chat.dictationNote(undefined), '');
});

test('an installed Hex with no readable version still gets the hint', () => {
    const note = chat.dictationNote({ hex: { installed: true, version: '' } });
    assert.match(note, /Hex is installed/);
});

test('the dictate button says what it will do next', () => {
    assert.equal(chat.dictateLabel(false), '\u{1F3A4} Dictate');
    assert.equal(chat.dictateLabel(true), '\u{1F3A4} Stop dictation');
});

// The state machine behind the button, so a click path that is awkward to reach
// by hand cannot silently regress.
const INFO = { hex: { installed: true, version: '3.9.1' } };
const IDLE = { recording: false, needsLaunch: false };
const RECORDING = { recording: true, needsLaunch: false };

test('a started dictation is recording, and the note comes back', () => {
    const next = chat.dictationNext(RECORDING, 'stop', { ok: true }, INFO);
    assert.equal(next.recording, false);
    assert.equal(next.needsLaunch, false);
    assert.equal(next.label, '\u{1F3A4} Dictate');

    const started = chat.dictationNext(IDLE, 'start', { ok: true }, INFO);
    assert.equal(started.recording, true);
    assert.equal(started.label, '\u{1F3A4} Stop dictation');
    assert.match(started.note, /Hex 3\.9\.1 is installed/, 'an error that is gone must not stay on screen');
});

test('a closed Hex turns the button into the way back, not into a failure', () => {
    const next = chat.dictationNext(IDLE, 'start',
        { ok: false, code: 'not-running', message: 'Hex is not running; run `hex start`' }, INFO);

    assert.equal(next.needsLaunch, true);
    assert.equal(next.label, '\u25B6 Open Hex');
    assert.match(next.note, /not running/);
});

test('a dictation that died while recording is not still recording', () => {
    // The verb was `stop`, so only the refusal tells us the recording is gone.
    const next = chat.dictationNext(RECORDING, 'stop', { ok: false, code: 'not-running' }, INFO);

    assert.equal(next.recording, false, 'the next click after reopening must start, not stop');
    assert.equal(next.needsLaunch, true);
});

test('reopening Hex leaves the composer ready for one click on Dictate', () => {
    const opened = chat.dictationNext(RECORDING, 'launch', { ok: true }, INFO);

    assert.equal(opened.recording, false);
    assert.equal(opened.needsLaunch, false);
    assert.equal(opened.label, '\u{1F3A4} Dictate');
    assert.match(opened.note, /Hex is open/);
    // And that one click really is `start`.
    assert.equal(chat.dictationNext(opened, 'start', { ok: true }, INFO).recording, true);
});

test('a failure that is not a closed Hex keeps the state it had', () => {
    const timeout = chat.dictationNext(RECORDING, 'stop', { ok: false, code: 'timeout', message: 'Hex did not answer in time.' }, INFO);
    assert.equal(timeout.needsLaunch, false);
    assert.equal(timeout.recording, true, 'we do not know that the recording ended');
    assert.equal(timeout.label, '\u{1F3A4} Stop dictation');
    assert.match(timeout.note, /did not answer/);

    const noAnswer = chat.dictationNext(IDLE, 'start', null, INFO);
    assert.equal(noAnswer.needsLaunch, false);
    assert.equal(noAnswer.note, 'Hex did not answer.');
});

test('toggle flips the state it is given', () => {
    assert.equal(chat.dictationNext(IDLE, 'toggle', { ok: true }, INFO).recording, true);
    assert.equal(chat.dictationNext(RECORDING, 'toggle', { ok: true }, INFO).recording, false);
});

// ------------------------------------------------------------------ questions
// A question is the one tool call whose arguments are the message, so it is
// rendered as one: header, question, and each option with its explanation. If it
// does not parse, the caller keeps the raw text it would have shown anyway.

const ASKED = JSON.stringify({
    questions: [{
        header: 'Where to run it',
        question: 'Where should this run?',
        options: [
            { label: 'Perun run in the project (Recommended)', description: 'Starts a run in perun.' },
            { label: 'Edit directly', description: 'Faster, no approval gate.' },
        ],
    }],
});

test('a question keeps its header, text and options', () => {
    const asked = chat.questionView(ASKED);
    assert.equal(asked.length, 1);
    assert.equal(asked[0].header, 'Where to run it');
    assert.equal(asked[0].question, 'Where should this run?');
    assert.deepEqual(asked[0].options.map((o) => o.label),
        ['Perun run in the project (Recommended)', 'Edit directly']);
    assert.match(asked[0].options[1].description, /approval gate/);
});

test('a question is accepted already parsed, and in the single-question shape', () => {
    const parsed = chat.questionView(JSON.parse(ASKED));
    assert.equal(parsed[0].options.length, 2);

    const single = chat.questionView({ header: 'Pick', options: ['A', 'B'] });
    assert.equal(single[0].header, 'Pick');
    assert.deepEqual(single[0].options, [{ label: 'A', description: '' }, { label: 'B', description: '' }]);

    // Perun's own `perun_ask_operator` takes `question` + plain option strings, and
    // arrives under whatever name the service gave the MCP tool - the shape is what
    // the renderer keys on, never the name.
    const perun = chat.questionView({ question: 'Run it here or there?', options: ['Here', 'There'] });
    assert.equal(perun[0].question, 'Run it here or there?');
    assert.deepEqual(perun[0].options.map((o) => o.label), ['Here', 'There']);
});

test('something that is not a question is left to the raw view', () => {
    assert.equal(chat.questionView('{"command":"npm test"}'), null);
    assert.equal(chat.questionView('not json'), null);
    assert.equal(chat.questionView(''), null);
    assert.equal(chat.questionView(null), null);
    assert.equal(chat.questionView({ questions: [] }), null);
    assert.equal(chat.questionView({ questions: [null] }), null);
});
