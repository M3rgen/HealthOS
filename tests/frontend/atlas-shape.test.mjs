import test from 'node:test';
import assert from 'node:assert/strict';
import { LIMITS, shapeOf } from '../../frontend/src/atlas-shape.js';
import { paintCards } from '../../frontend/src/overview-cards.js';
import { state } from '../../frontend/src/state.js';

// Invented profiles. Parts: waist, pelvis, shoulders, height.
const reference = Object.freeze({ heightCm: 175, weightKg: 70, bodyFatPct: 20, musclePct: 40 });
const shape = values => shapeOf({ values: { ...reference, ...values }, reference });
const NEUTRAL = [0, 0, 0, 0];
const near = (actual, expected) => actual.forEach((part, i) => assert.ok(Math.abs(part - expected[i]) < 1e-12, `${actual} ≠ ${expected}`));

test('the reference record itself is the neutral athlete, whoever it belongs to', () => {
  assert.deepEqual(shape({}), NEUTRAL);
  const other = { heightCm: 192, weightKg: 118, bodyFatPct: 34, musclePct: 29 };
  assert.deepEqual(shapeOf({ values: other, reference: other }), NEUTRAL);
});

test('differences use the prototype\'s factors', () => {
  near(shape({ weightKg: 77 }), [.069, .052, .012, 0]);
  near(shape({ bodyFatPct: 25 }), [.056, .0245, 0, 0]);
  near(shape({ musclePct: 42 }), [0, 0, .0265, 0]);
  near(shape({ heightCm: 176.75 }), [0, 0, 0, .01]);
  near(shape({ heightCm: 174.125, weightKg: 66.5, bodyFatPct: 18, musclePct: 41 }), [-.0569, -.0358, .00725, -.005]);
});

test('each value moves its own parts in one direction and leaves the others alone', () => {
  const parts = { heightCm: [3], weightKg: [0, 1, 2], bodyFatPct: [0, 1], musclePct: [2] };
  for (const [key, moved] of Object.entries(parts)) {
    let last = null;
    for (let step = -30; step <= 30; step++) {
      const next = shape({ [key]: reference[key] * (1 + step / 100) });
      next.forEach((part, i) => {
        if (!moved.includes(i)) assert.equal(part, 0, `${key} leaves part ${i} neutral`);
        else {
          assert.equal(Math.sign(part), Math.sign(step), `${key} ${step} %: part ${i} is ${part}`);
          if (last) assert.ok(part > last[i] || Math.abs(part) === LIMITS[i], `${key}: part ${i} grows until its limit`);
        }
      });
      last = next;
    }
  }
});

test('the limits are the prototype\'s and hold for any input', () => {
  assert.deepEqual(LIMITS, [.21, .14, .09, .032]);
  const low = LIMITS.map(limit => -limit);
  assert.deepEqual(shape({ heightCm: 260, weightKg: 500, bodyFatPct: 100, musclePct: 100 }), [...LIMITS]);
  assert.deepEqual(shape({ heightCm: 1e9, weightKg: 1e9, bodyFatPct: 1e9, musclePct: 1e9 }), [...LIMITS]);
  assert.deepEqual(shape({ heightCm: 30, weightKg: 1, bodyFatPct: 0, musclePct: 0 }), low);
  assert.deepEqual(shape({ heightCm: -5, weightKg: -5, bodyFatPct: -500, musclePct: -5 }), low);
});

test('a value missing on either side leaves only that dimension neutral', () => {
  const values = { heightCm: 177, weightKg: 77, bodyFatPct: 25, musclePct: 42 };
  for (const gap of [null, undefined, NaN, Infinity]) {
    assert.deepEqual(shapeOf({ values: { heightCm: gap, weightKg: gap, bodyFatPct: gap, musclePct: gap }, reference }), NEUTRAL);
    for (const key of Object.keys(reference)) {
      const expected = shapeOf({ values: { ...values, [key]: reference[key] }, reference });
      assert.deepEqual(shapeOf({ values: { ...values, [key]: gap }, reference }), expected, `${key} missing on the day`);
      assert.deepEqual(shapeOf({ values, reference: { ...reference, [key]: gap } }), expected, `${key} missing in the reference`);
    }
  }
  assert.deepEqual(shapeOf({ values: {}, reference: {} }), NEUTRAL);
  assert.deepEqual(shapeOf({ values, reference: { heightCm: 0, weightKg: 0, bodyFatPct: null, musclePct: 0 } }), NEUTRAL, 'no division by zero');
});

test('differences that overflow or cancel out to no number never reach the shader', () => {
  const tiny = { heightCm: 1e-10, weightKg: 1e-10, bodyFatPct: 20, musclePct: 1e-10 };
  for (const [weightKg, musclePct] of [[-1e300, 1e300], [1e300, -1e300], [1e300, 1e300]]) {
    const result = shapeOf({ values: { heightCm: 1e300, weightKg, bodyFatPct: 20, musclePct }, reference: tiny });
    assert.deepEqual(result, NEUTRAL, `${weightKg}, ${musclePct}: ${result}`);
  }
});

test('values between two records give shapes between theirs, so a later view can move between days', () => {
  const from = { heightCm: 175, weightKg: 88, bodyFatPct: 29, musclePct: 36 }, to = reference;
  const at = k => shapeOf({ values: Object.fromEntries(Object.keys(from).map(key => [key, from[key] + (to[key] - from[key]) * k])), reference });
  const first = at(0), last = at(1);
  let previous = first;
  for (let k = .05; k < 1; k += .05) {
    const now = at(k);
    now.forEach((part, i) => {
      const [low, high] = [Math.min(first[i], last[i]), Math.max(first[i], last[i])];
      assert.ok(part >= low - 1e-12 && part <= high + 1e-12);
      assert.ok(Math.abs(part - last[i]) <= Math.abs(previous[i] - last[i]) + 1e-12, 'no step back');
    });
    previous = now;
  }
});

/** paintCards with stand-in elements; `inputs` collects what the figure is given. */
function overview(t) {
  const elements = new Map(), previous = globalThis.document;
  t.after(() => { if (previous === undefined) delete globalThis.document; else globalThis.document = previous; });
  globalThis.document = { getElementById: id => {
    if (!elements.has(id)) elements.set(id, { classList: { toggle() {} }, setAttribute() {} });
    return elements.get(id);
  } };
  t.mock.timers.enable({ apis: ['Date'], now: new Date('2026-11-05T22:30:00Z') }); // 6 November in Istanbul
  const inputs = [];
  const show = (end_date, weight, extra = {}) => paintCards(
    { end_date, timezone: 'Europe/Istanbul', days: [{ date: end_date }], charts: { steps: [], heart_rate: [] },
      profile: { height: { value: 175 }, weight: { value: weight }, ...extra } },
    { profileValues: { update() {} }, body: { setBodyMetrics: input => inputs.push(input) } });
  return { inputs, show };
}

test('the overview compares the shown day with today\'s profile, once today has been seen', t => {
  const { inputs, show } = overview(t);
  show('2026-10-01', 80);
  assert.equal(inputs.at(-1).reference, inputs.at(-1).values, 'without today\'s record the shown day is its own reference');
  show('2026-11-06', 70, { body_fat: { value: 20 }, muscle: { value: 40 } });
  const today = { heightCm: 175, weightKg: 70, bodyFatPct: 20, musclePct: 40 };
  assert.deepEqual(inputs.at(-1), { values: today, reference: today });
  show('2026-11-05', 77);
  assert.deepEqual(inputs.at(-1), { values: { heightCm: 175, weightKg: 77, bodyFatPct: undefined, musclePct: undefined }, reference: today });
  show('2026-11-06', 71);
  assert.equal(inputs.at(-1).reference.weightKg, 71, 'a newer record becomes the reference');
});

test('a measurement saved or flagged while an earlier day is shown moves the reference at once', async t => {
  const { inputs, show } = overview(t);
  // The invented archive: 75 kg in October, 80 kg today; then 85 kg is saved, then flagged as a test.
  const point = (date, value) => ({ measured_at: `${date}T08:00:00Z`, value, origin: 'manual', source: 'Manuel', uncertainties: [] });
  const asked = [], old = point('2026-10-01', 75);
  let newest = point('2026-11-05', 80), up = true;
  t.mock.method(globalThis, 'fetch', async url => {
    asked.push(url);
    if (!up) throw new TypeError('offline');
    const none = { points: [], before: null, unreadable: [], truncated: false };
    return new Response(JSON.stringify({ timezone: 'Europe/Istanbul', start_date: '2026-11-06', end_date: '2026-11-06',
      metrics: { height: { ...none, before: point('2026-01-01', 175) }, weight: { ...none, before: newest ?? old }, body_fat: none, muscle: none } }));
  });
  /** The refresh after a change: it asks for the selected day again, never for today. */
  const refresh = async () => {
    const before = inputs.length;
    show('2026-10-01', 75);
    for (let i = 0; i < 100 && inputs.length < before + 2; i++) await new Promise(resolve => setImmediate(resolve));
    return inputs.at(-1);
  };
  show('2026-11-06', 80);
  assert.equal(asked.length, 0, 'today is its own reference');
  assert.equal((await refresh()).reference.weightKg, 80);
  newest = point('2026-11-06', 85);
  const saved = await refresh();
  assert.deepEqual([saved.values.weightKg, saved.reference.weightKg], [75, 85]);
  assert.ok(shapeOf(saved)[0] < shapeOf({ values: saved.values, reference: { ...saved.reference, weightKg: 80 } })[0], 'slimmer next to 85 than next to 80');
  // A review of the earlier window reads the record right after the paint, before any answer.
  newest = point('2026-11-06', 86);
  show('2026-10-01', 75);
  assert.equal((await state.newestRecord).weightKg, 86, 'the record of this refresh, not of the one before');
  newest = point('2026-11-05', 80);
  assert.equal((await refresh()).reference.weightKg, 80, 'a flagged test entry no longer counts');
  assert.match(asked[0], /^\/api\/dashboard\/body\?days=1&end_date=2026-11-06&/);
  up = false;
  const offline = await refresh();
  assert.equal(offline.reference, offline.values, 'without an answer no outdated record stays in use');
  up = true;
  show('2026-10-01', 75);
  show('2026-11-06', 80);
  const last = inputs.length;
  await new Promise(resolve => setTimeout(resolve, 50));
  assert.equal(inputs.length, last, 'an answer for a day that is no longer shown is dropped');
});

test('a conflict just before today uses the same older reference as the full review', async t => {
  const { refreshReference } = await import('../../frontend/src/figure-reference.js');
  const { reviewDays } = await import('../../frontend/src/body-days.js');
  t.mock.timers.enable({ apis: ['Date'], now: new Date('2024-06-01T12:00:00Z') });
  const point = (day, value) => ({ measured_at: day + 'T12:00:00Z', value, origin: 'device' });
  const conflict = { ...point('2024-05-31', null), uncertainties: ['conflicting_values'] };
  const empty = { before: null, points: [], unreadable: [], truncated: false };
  const result = weight => ({ end_date: '2024-06-01', timezone: 'UTC',
    metrics: { height: empty, weight, muscle: empty, body_fat: empty } });
  const short = result({ ...empty, before: conflict });
  const full = result({ ...empty, points: [point('2024-05-01', 50), conflict] });
  const asked = [];
  t.mock.method(globalThis, 'fetch', async url => {
    const days = new URLSearchParams(url.split('?')[1]).get('days');
    asked.push(days);
    return Response.json(days === '1' ? short : full);
  });
  const reference = await refreshReference('UTC');
  assert.equal(reference.weightKg, reviewDays(full).newest.weight);
  assert.equal(reference.weightKg, 50);
  assert.deepEqual(asked, ['1', '61']);
});

test('an unavailable wider window keeps the other valid daily references', async t => {
  const { refreshReference } = await import('../../frontend/src/figure-reference.js');
  const empty = { before: null, points: [], unreadable: [], truncated: false };
  const time = '2024-01-01T10:00:00Z';
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.includes('days=61')) return Response.json({ metrics: {} });
    return Response.json({ end_date: '2024-01-02', timezone: 'UTC', metrics: {
      weight: { ...empty, before: { measured_at: time, value: null, uncertainties: ['conflicting_values'] } },
      height: { ...empty, before: { measured_at: time, value: 150 } },
      body_fat: empty, muscle: empty,
    } });
  });
  const result = await refreshReference('UTC');
  assert.equal(result.weightKg, null);
  assert.equal(result.heightCm, 150);
});
