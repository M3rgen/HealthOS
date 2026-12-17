import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { entryLine, newId, statementBody, wallCandidates, windowFor } from '../../frontend/src/context-journal-format.js';
import { en, tr } from '../../frontend/src/i18n/context-journal.js';

const zone = 'Europe/Brussels';
const at = new Date('2026-10-25T05:30:00Z');
const uuid4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

function translationShape(dictionary) {
  return Object.fromEntries(Object.entries(dictionary).map(([key, value]) => [
    key, typeof value === 'function' ? value.length : typeof value === 'object' ? translationShape(value) : typeof value,
  ]));
}

test('context journal translations have the same keys and function arities', () => {
  assert.deepEqual(translationShape(tr), translationShape(en));
});

test('wallCandidates identifies the Brussels gap and both overlap instants', () => {
  assert.deepEqual(wallCandidates('2026-03-29T02:30', zone), []);
  assert.deepEqual(wallCandidates('2026-10-25T02:30', zone).map(date => date.toISOString()),
    ['2026-10-25T00:30:00.000Z', '2026-10-25T01:30:00.000Z']);
  assert.deepEqual(wallCandidates('2026-10-25T03:30', zone).map(date => date.toISOString()), ['2026-10-25T02:30:00.000Z']);
  assert.deepEqual(wallCandidates('not-a-time', zone), []);
});

test('newId works without randomUUID and produces version-four UUIDs', t => {
  t.mock.method(crypto, 'randomUUID', () => assert.fail('randomUUID requires a secure browser context'));
  const ids = Array.from({ length: 16 }, newId);
  for (const id of ids) assert.match(id, uuid4);
  assert.equal(new Set(ids).size, ids.length);
});

function fields(kind, answer, values) {
  const { id, ...body } = JSON.parse(JSON.stringify(statementBody({ kind, answer, zone, ...values })));
  assert.match(id, uuid4);
  assert.equal(body.kind, kind);
  assert.equal(body.answer, answer);
  assert.equal(body.timezone, zone);
  delete body.kind;
  delete body.answer;
  delete body.timezone;
  return body;
}

test('statementBody sends the local API shape for each kind and answer', () => {
  const precision = 'exact';
  const moment = { event_at: at.toISOString(), precision };
  const window = windowFor(at, 12);
  const windowBody = { window_start: '2026-10-24T17:30:00.000Z', window_end: at.toISOString() };
  const labelId = '00000000-0000-4000-8000-000000000001';
  for (const kind of ['caffeine', 'meal', 'alcohol']) assert.deepEqual(fields(kind, 'value', { at, precision }), moment);
  assert.deepEqual(fields('medication', 'value', { at, precision, labelId }), { ...moment, label_id: labelId });
  assert.deepEqual(fields('medication', 'value', { at, precision }), moment);
  assert.deepEqual(fields('restedness', 'value', { at, precision, score: 3 }), { ...moment, score: 3 });
  assert.deepEqual(fields('feeling_ill', 'value', { start: at, precision }), { window_start: at.toISOString(), precision });
  assert.deepEqual(fields('feeling_ill', 'value', { ...window, precision }), { ...windowBody, precision });
  const originalStart = '2026-10-24T17:30:00.123456Z';
  assert.deepEqual(fields('feeling_ill', 'value', { start: originalStart, end: at, precision }),
    { ...windowBody, window_start: originalStart, precision });
  for (const answer of ['absent', 'unknown']) {
    assert.deepEqual(fields('medication', answer, { ...window, at, precision, labelId }), windowBody);
  }
  for (const hours of [6, 12, 24]) {
    const { start, end } = windowFor(at, hours);
    assert.equal(end - start, hours * 3600000);
  }
});

test('entryLine renders an entry in its original zone with its label and distinct answers', () => {
  const entry = {
    kind: 'medication', answer: 'value', timezone: zone,
    event_at: at.toISOString(), label: 'fixture-label-qz7',
  };
  assert.match(entryLine(entry, en, 'UTC'), /06:30.*fixture-label-qz7.*Europe\/Brussels/);
  assert.doesNotMatch(entryLine(entry, en, zone), /Europe\/Brussels/);
  const window = { kind: 'caffeine', timezone: zone, window_start: '2026-10-24T17:30:00Z', window_end: at.toISOString() };
  assert.match(entryLine({ ...window, answer: 'absent' }, en, zone), /Did not happen/);
  assert.match(entryLine({ ...window, answer: 'unknown' }, en, zone), /Unknown/);
  assert.match(entryLine({ kind: 'feeling_ill', answer: 'value', timezone: zone, window_start: at.toISOString() }, en, zone), /Since/);
});

test('journal modules never use browser storage', () => {
  for (const module of ['context-journal.js', 'context-journal-format.js', 'context-journal-form.js', 'i18n/context-journal.js']) {
    const source = readFileSync(new URL(`../../frontend/src/${module}`, import.meta.url), 'utf8');
    assert.doesNotMatch(source, /localStorage|sessionStorage|indexedDB/);
  }
});
