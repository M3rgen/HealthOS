import assert from 'node:assert/strict';
import { createRequire, registerHooks } from 'node:module';
import { test } from 'node:test';
import { tables } from '../../frontend/src/i18n/sleep-sessions.js';

const hooks = registerHooks({
  load(url, context, next) {
    if (url.endsWith('/frontend/src/styles/sleep-sessions.css')) return { format: 'module', source: '', shortCircuit: true };
    return next(url, context);
  },
});
const { sessionLines } = await import('../../frontend/src/sleep-sessions.js');
hooks.deregister();

const require = createRequire(import.meta.url);
const { TODAY, history, sleepSessions, sleepChoice } = require('../../frontend/preview/fixtures.cjs');

const main = { key: 'main', start: '2026-09-28T22:30:00Z', end: '2026-09-29T06:30:00Z', asleep_seconds: 28800,
  role: 'main', overlaps_main: false, choosable: true, unchoosable_reason: null };
const nap = { key: 'nap', start: '2026-09-29T12:00:00Z', end: '2026-09-29T13:30:00Z', asleep_seconds: null,
  role: 'additional', overlaps_main: false, choosable: true, unchoosable_reason: null };
const day = { date: '2026-09-29', main_by: 'rule', sessions: [main, nap] };
const query = new URLSearchParams({ end_date: TODAY, days: '30', timezone: 'UTC' });

test('sleep sessions have the same Turkish and English keys, including every reason', () => {
  assert.deepEqual(Object.keys(tables.en).sort(), Object.keys(tables.tr).sort());
  for (const language of Object.values(tables)) {
    assert.deepEqual(Object.keys(language.reasons).sort(), ['duplicate_key', 'invalid_interval', 'source_too_long']);
    for (const [code, label] of Object.entries(language.reasons)) assert.ok(label && label !== code);
  }
});

test('a sleep crossing midnight shows the start date and both clock times', () => {
  const [line] = sessionLines(day, 'UTC', tables.tr);
  assert.equal(line.time, '28 Eyl 22:30–06:30');
});

test('a DST spring-forward sleep uses local clock times and the measured duration', () => {
  const [line] = sessionLines({
    ...day, date: '2026-03-29', sessions: [{ ...main, start: '2026-03-28T22:00:00Z',
      end: '2026-03-29T05:00:00Z', asleep_seconds: 25200 }],
  }, 'Europe/Brussels', tables.tr);
  assert.equal(line.time, '28 Mar 23:00–07:00');
  assert.equal(line.duration, '7 sa 0 dk');
});

test('two sleeps on one local day keep distinct intervals and actions, including a daytime main', () => {
  const [primary, extra] = sessionLines({
    ...day, sessions: [{ ...main, start: '2026-09-29T13:30:00Z', end: '2026-09-29T21:30:00Z' }, nap],
  }, 'UTC', tables.tr);
  assert.deepEqual([primary.role, extra.role], ['Ana uyku', 'Ek uyku']);
  assert.deepEqual([primary.time, extra.time], ['13:30–21:30', '12:00–13:30']);
  assert.deepEqual([primary.action, extra.action], [null, 'main']);
  assert.deepEqual([primary.chosen, extra.chosen], [false, false]);
  assert.equal(extra.duration, '—');
});

test('only a choosable user-selected main session gets a reset action', () => {
  const sessions = [main, { ...nap, overlaps_main: true, choosable: false, unchoosable_reason: 'duplicate_key' }];
  const [primary, extra] = sessionLines({ ...day, main_by: 'user', sessions }, 'UTC', tables.en);
  assert.equal(primary.chosen, true);
  assert.equal(primary.action, 'auto');
  assert.equal(extra.action, null);
  assert.equal(extra.reason, 'duplicate_key');
  assert.equal(extra.overlaps, true);
});

test('preview sessions match the history totals and model both stale days and refused choices', () => {
  const choices = {};
  const view = sleepSessions(query, choices);
  const daily = history(new URLSearchParams({ metric: 'sleep' })).days.reverse();
  assert.deepEqual(view.days.map(row => [row.date, row.total_seconds]), daily.map(row => [row.date, row.value]));
  const [resettable, marked] = view.days.filter(row => row.choice_stale);
  assert.equal(resettable.sessions[0].role, 'main');
  assert.equal(resettable.sessions[0].choosable, false);
  assert.equal(resettable.sessions.filter(row => row.choosable).length, 2);
  assert.ok(marked.sessions.every(row => !row.choosable));
  const reasons = view.days.flatMap(row => row.sessions.filter(session => !session.choosable).map(session => session.unchoosable_reason));
  assert.deepEqual([...new Set(reasons)].sort(), ['duplicate_key', 'invalid_interval', 'source_too_long']);
  const post = (day, session) => sleepChoice({ date: day.date, timezone: view.timezone, key: session.key, choice: 'auto' }, choices);
  assert.equal(post(marked, marked.sessions[0]).status, 409);
  assert.equal(post(view.days[2], view.days[2].sessions[0]).status, 422);
  const reset = post(resettable, resettable.sessions.find(row => row.choosable));
  assert.equal(reset.status, 201);
  assert.equal(reset.body.day.choice_stale, false);
  assert.equal(sleepSessions(query, choices).days.find(row => row.date === marked.date).choice_stale, true);
});
