import assert from 'node:assert/strict';
import { test } from 'node:test';
import { cardMark, cardText, detailLines, meterGeometry, pick } from '../../frontend/src/baseline-format.js';
import { en, tr } from '../../frontend/src/i18n/baseline.js';

const row = {
  metric: 'steps', state: 'available', value: 5200, eligible: true, percentile: 64, robust_z: 0.4,
  support_days: 42, statistics: { p10: 3100, median: 4500, p90: 6600, minimum: 1000, maximum: 9000 }, reason_codes: [],
};
const answer = { state: 'ready', lookback_days: 56, required_days: 28, method: 'median-mad-linear-quantile-midrank/2' };
const fmt = { value: (_metric, value) => String(value), number: String };

test('baseline dictionaries have matching keys and parameter counts', () => {
  for (const [turkish, english] of [[tr, en], [tr.metrics, en.metrics], [tr.reasons, en.reasons]]) {
    assert.deepEqual(Object.keys(turkish).sort(), Object.keys(english).sort());
    for (const key of Object.keys(turkish)) {
      assert.equal(typeof english[key], typeof turkish[key], key);
      if (typeof turkish[key] === 'function') assert.equal(english[key].length, turkish[key].length, key);
    }
  }
});

test('pick selects an exact value, a sole mismatch, or reports ambiguity or absence', () => {
  const other = { ...row, value: 5000 };
  assert.deepEqual(pick([other, row], 'steps', 5200), { kind: 'row', row, match: true, count: 2 });
  assert.deepEqual(pick([row], 'steps', 100), { kind: 'row', row, match: false, count: 1 });
  assert.deepEqual(pick([row, other], 'steps', 100), { kind: 'several', match: false, count: 2 });
  assert.deepEqual(pick([row], 'sleep_seconds', 5200), { kind: 'none', match: false, count: 0 });
  assert.equal(pick([{ ...row, value: null }], 'steps', null).match, false);
  assert.equal(pick([{ ...row, value: 0 }], 'steps', 0).match, true);
});

test('insufficient and unavailable rows never render a range', () => {
  for (const state of ['insufficient', 'unavailable']) {
    const choice = pick([{ ...row, state, support_days: 20, eligible: false }], 'steps', row.value);
    const line = cardText(answer, choice, fmt, tr);
    assert.doesNotMatch(line, /–/);
    assert.match(line, state === 'insufficient' ? /20\/28 gün/ : /hesaplanamadı/);
    const detail = detailLines(answer, choice, { value: row.value, label: 'Fitbit' }, fmt, en);
    assert.doesNotMatch(detail.join(' '), /Usual range/);
    if (state === 'insufficient') assert.match(detail[0], /20 comparable days in the 56-day window, at least 28 needed/);
  }
});

test('the card shows a percentile only for an eligible matching value', () => {
  for (const [value, eligible, pattern] of [
    [5200, true, /^Olağan 3100–6600 · yüzdelik 64$/],
    [5000, true, /^Olağan 3100–6600$/],
    [5200, false, /^Olağan 3100–6600$/],
  ]) {
    const choice = pick([{ ...row, eligible }], 'steps', value);
    assert.match(cardText(answer, choice, fmt, tr), pattern);
  }
});

test('mismatch details name the sources, the evaluated value and its deviation, and the method', () => {
  const choice = pick([row], 'steps', 5000);
  const detail = detailLines(answer, choice, { value: 5000, label: 'Garmin' }, fmt, en).join('\n');
  assert.match(detail, /dashboard shows 5000 \(Garmin\).*baseline used 5200 for this day/);
  assert.match(detail, /5200: percentile 64/);
  assert.match(detail, /Robust z: \+0\.4\./);
  assert.match(detail, /42 comparable days of the previous 56.*median-mad-linear-quantile-midrank\/2/);
});

test('a partial day keeps its band and explains the missing deviation', () => {
  const choice = pick([{ ...row, eligible: false, reason_codes: ['missing_comparable_days', 'partial_day'] }], 'steps', row.value);
  const detail = detailLines(answer, choice, { value: row.value, label: 'Fitbit' }, fmt, tr).join('\n');
  assert.match(detail, /Olağan aralık/);
  assert.match(detail, /gün henüz bitmedi/);
  assert.doesNotMatch(detail, /kişisel dağılımda yüzdelik/);
});

test('cardMark draws a band only for available rows with a real spread', () => {
  const insufficient = { ...row, state: 'insufficient', support_days: 20, eligible: false, percentile: null };
  assert.deepEqual(cardMark(answer, pick([insufficient], 'steps', row.value)), { kind: 'count', have: 20, need: 28 });
  assert.deepEqual(cardMark(answer, pick([{ ...row, state: 'unavailable' }], 'steps', row.value)), { kind: 'none' });
  assert.deepEqual(cardMark({ ...answer, state: 'refused' }, pick([row], 'steps', row.value)), { kind: 'none' });
  assert.deepEqual(cardMark(answer, pick([], 'steps', row.value)), { kind: 'none' });
  assert.deepEqual(cardMark(answer, pick([row, { ...row, value: 1 }], 'steps', 2)), { kind: 'none' });
  for (const statistics of [
    { ...row.statistics, p90: 3100 },
    { ...row.statistics, p10: null },
    { ...row.statistics, minimum: null },
    { ...row.statistics, maximum: null },
  ]) assert.deepEqual(cardMark(answer, pick([{ ...row, statistics }], 'steps', row.value)), { kind: 'none' });
});

test('the marker appears only for an eligible matching value', () => {
  const marked = cardMark(answer, pick([row], 'steps', row.value));
  assert.deepEqual(marked, { kind: 'meter', lo: 26.3, hi: 70, at: 52.5 });
  for (const other of [
    { ...row, eligible: false, reason_codes: ['partial_day'] },
    { ...row, percentile: null },
  ]) assert.deepEqual(cardMark(answer, pick([other], 'steps', row.value)), { kind: 'meter', lo: 26.3, hi: 70, at: null });
  assert.deepEqual(cardMark(answer, pick([row], 'steps', 5000)), { kind: 'meter', lo: 26.3, hi: 70, at: null });
});

test('meter geometry stays inside 0–100 and widens only for a marked value', () => {
  const low = { ...row, value: 0 };
  const marked = meterGeometry(low, true);
  assert.equal(marked?.at, 0);
  assert.ok(marked && marked.lo > 26.3 && marked.hi <= 100);
  assert.deepEqual(meterGeometry(low, false), { lo: 26.3, hi: 70, at: null });
  assert.equal(meterGeometry({ ...row, value: 20000 }, true)?.at, 100);
  assert.equal(meterGeometry({ ...row, statistics: { ...row.statistics, minimum: 9000 } }, false), null);
});


test('the verified index selects the exact field among equal measurements', () => {
  const daily = { ...row, metric: 'hrv_ms', value: 50, percentile: 0 };
  const deepSleep = { ...daily, percentile: 100 };
  assert.equal(pick([daily, deepSleep], 'hrv_ms', 50, 1).row, deepSleep);
  assert.equal(pick([daily, deepSleep], 'hrv_ms', 50, null).kind, 'none');
  assert.equal(pick([daily, deepSleep], 'hrv_ms', 51, 1).kind, 'none');
  assert.equal(pick([daily, deepSleep], 'resting_bpm', 50, 1).kind, 'none');
});
