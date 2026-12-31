import assert from 'node:assert/strict';
import { test } from 'node:test';
import { profileSource } from '../../frontend/src/profile-source.js';

const item = (measured_at, source) => ({ value: 70, measured_at, source });

test('a value measured on the shown civil day is today', () => {
  assert.deepEqual(profileSource(item('2026-12-12T08:00:00Z', 'Manuel'), '2026-12-12', 'Europe/Brussels'),
    { kind: 'today', origin: 'manual' });
});

test('a value from the day before is carried', () => {
  assert.deepEqual(profileSource(item('2026-12-11T20:00:00Z', 'Google'), '2026-12-12', 'Europe/Brussels'),
    { kind: 'carried', origin: 'device' });
});

test('the civil day, not the UTC date, decides', () => {
  // 23:30 UTC on 11 Dec is already 12 Dec in Brussels, but still 11 Dec in New York.
  const late = item('2026-12-11T23:30:00Z', 'Manuel');
  assert.equal(profileSource(late, '2026-12-12', 'Europe/Brussels').kind, 'today');
  assert.equal(profileSource(late, '2026-12-12', 'America/New_York').kind, 'carried');
  assert.equal(profileSource(late, '2026-12-11', 'America/New_York').kind, 'today');
  // 00:30 UTC on 12 Dec is still 11 Dec in New York.
  assert.equal(profileSource(item('2026-12-12T00:30:00Z', 'Manuel'), '2026-12-11', 'America/New_York').kind, 'today');
});

test('each origin is read from the backend source name', () => {
  const origin = source => profileSource(item('2026-12-12T08:00:00Z', source), '2026-12-12', 'UTC').origin;
  assert.equal(origin('Manuel'), 'manual');
  assert.equal(origin('Örnek veri'), 'sample');
  assert.equal(origin('Google'), 'device');
  assert.equal(origin('Apple Sağlık'), 'device');
  assert.equal(origin('Garmin'), 'device');
  assert.equal(origin(''), null);
  assert.equal(origin(undefined), null);
});

test('a missing item, including muscle, has no kind and no origin', () => {
  assert.deepEqual(profileSource(undefined, '2026-12-12', 'UTC'), { kind: 'none', origin: null });
});

test('a muscle value is always manual', () => {
  assert.deepEqual(profileSource(item('2026-11-03T10:00:00Z', 'Manuel'), '2026-12-12', 'UTC'),
    { kind: 'carried', origin: 'manual' });
});

test('the API\'s own origin comes before the source\'s name; an unknown one does not count', () => {
  const origin = (source, said) => profileSource({ ...item('2026-12-12T08:00:00Z', source), origin: said }, '2026-12-12', 'UTC').origin;
  assert.equal(origin('Google', 'manual'), 'manual');
  assert.equal(origin('Manuel', 'device'), 'device');
  assert.equal(origin(undefined, 'sample'), 'sample');
  assert.equal(origin('Manuel', undefined), 'manual');
  assert.equal(origin('Manuel', 'elsewhere'), 'manual');
});
