import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { BODY_METRICS, MAX_GAP_DAYS, REVIEW_DAYS, changeSince, dayKind, newestValues, reviewDays, seriesDays } from '../../frontend/src/body-days.js';
import { DAY_MS, TWEEN_MS, createPlayer, mixShapes } from '../../frontend/src/body-review-player.js';
import { shiftDay } from '../../frontend/src/dates.js';
import { en, tr } from '../../frontend/src/i18n/body-review.js';
import { profileSource } from '../../frontend/src/profile-source.js';

const fx = createRequire(import.meta.url)('../../frontend/preview/fixtures.cjs');

// Invented records. A day is written as its date; every record is at 07:30 UTC unless said.
const END = '2026-10-16';
const back = days => shiftDay(END, -days);
const range = (from, to = 0) => Array.from({ length: from - to + 1 }, (_, i) => back(from - i));
const at = (days, value, origin = 'manual', time = '07:30:00') => ({ measured_at: `${back(days)}T${time}Z`, value, origin, source: 'x', uncertainties: [] });
const series = parts => ({ points: [], before: null, unreadable: [], truncated: false, ...parts });
const brief = ({ state, value, date }) => [state, value === null ? null : +value.toFixed(6), date];

test('records on consecutive days are each recorded that day; the newest of a day counts', () => {
  const days = seriesDays(series({ points: [at(2, 80), at(1, 79, 'device', '06:00:00'), at(1, 78.5, 'device', '21:00:00'), at(0, 78)] }), range(2), 'UTC');
  assert.deepEqual(days.map(brief), [['recorded', 80, back(2)], ['recorded', 78.5, back(1)], ['recorded', 78, back(0)]]);
  assert.deepEqual(days.map(day => day.origin), ['manual', 'device', 'manual']);
});

test('between two records at most 30 days apart the days are estimated on a straight line', () => {
  const days = seriesDays(series({ points: [at(30, 80), at(0, 74)] }), range(30), 'UTC');
  assert.deepEqual(brief(days[0]), ['recorded', 80, back(30)]);
  assert.deepEqual(brief(days.at(-1)), ['recorded', 74, back(0)]);
  days.slice(1, -1).forEach((day, i) => {
    assert.deepEqual([day.state, day.date, day.origin], ['estimated', null, null]);
    assert.ok(Math.abs(day.value - (80 - (i + 1) * .2)) < 1e-9, `${i}: ${day.value}`);
  });
});

test('over 30 days apart nothing is estimated: the earlier record is carried with its date', () => {
  assert.equal(MAX_GAP_DAYS, 30);
  const days = seriesDays(series({ points: [at(31, 80), at(0, 74)] }), range(31), 'UTC');
  assert.ok(days.slice(0, -1).slice(1).every(day => day.state === 'carried' && day.value === 80 && day.date === back(31)));
});

test('one record is nothing before it and carried after it, never estimated on either side', () => {
  const days = seriesDays(series({ points: [at(2, 80, 'device')] }), range(4), 'UTC');
  assert.deepEqual(days.map(day => day.state), ['none', 'none', 'recorded', 'carried', 'carried']);
  assert.deepEqual([days[4].value, days[4].date, days[4].origin], [80, back(2), 'device']);
});

test('a metric without a record has no value on any day', () => {
  const days = seriesDays(series(), range(3), 'UTC');
  assert.ok(days.every(day => day.state === 'none' && day.value === null && day.problem === null));
});

test('a record before the window only is carried through it; with one in the window it is a real end of a line', () => {
  const before = at(10, 80);
  assert.ok(seriesDays(series({ before }), range(3), 'UTC').every(day => day.state === 'carried' && day.date === back(10)));
  const days = seriesDays(series({ before, points: [at(0, 70)] }), range(5), 'UTC');
  assert.deepEqual(days.map(brief), [75, 76, 77, 78, 79].map((_, i) => ['estimated', 75 - i, null]).concat([['recorded', 70, back(0)]]));
});

test('an unreadable record hides its source\'s older values and stops every estimate over it', () => {
  const hidden = profile => ({ measured_at: `${back(3)}T07:30:00Z`, source: 'Google', origin: 'device', profile });
  const points = [at(5, 80, 'device'), at(0, 75)];
  const nothing = seriesDays(series({ points, unreadable: [hidden(null)] }), range(5), 'UTC');
  assert.deepEqual(nothing.map(day => day.state), ['recorded', 'carried', 'none', 'none', 'none', 'recorded']);
  assert.ok(nothing.slice(2, 5).every(day => day.problem === 'unreadable'));
  const other = seriesDays(series({ points, unreadable: [hidden(at(9, 82))] }), range(5), 'UTC');
  assert.deepEqual(other.slice(2, 5).map(brief), Array(3).fill(['carried', 82, back(9)]), 'the profile\'s older record of another source');
  assert.ok(other.slice(2, 5).every(day => day.problem === 'unreadable' && day.origin === 'manual'));
  // A readable record later on the same day is that day's value, but the gap before it is not bridged.
  const later = seriesDays(series({ points: [points[0], at(3, 77, 'manual', '20:00:00')], unreadable: [hidden(null)] }), range(5, 3), 'UTC');
  assert.deepEqual(later.map(day => day.state), ['recorded', 'carried', 'recorded']);
});

test('records of one instant that contradict each other show nothing and say so', () => {
  const days = seriesDays(series({ points: [at(3, 80), { ...at(2, null), uncertainties: ['conflicting_values'] }, at(0, 78)] }), range(3), 'UTC');
  assert.deepEqual(days.map(day => day.state), ['recorded', 'none', 'none', 'recorded']);
  assert.deepEqual(days.map(day => day.problem), [null, 'conflict', 'conflict', null]);
});

test('a single record with an impossible value is not a contradiction', () => {
  const [day, after] = seriesDays(series({ points: [at(1, null, 'device')] }), range(1), 'UTC');
  assert.deepEqual([day.state, day.problem, after.problem], ['none', 'invalid', 'invalid']);
  const review = reviewDays(answer({ body_fat: series({ points: [at(1, null, 'device')] }) }));
  assert.equal(review.empty, false, 'the view says so instead of "no measurement"');
  for (const { problems, firstProblems } of [tr, en]) {
    assert.equal(new Set(Object.values(problems)).size, 4);
    assert.deepEqual(Object.keys(firstProblems), Object.keys(problems));
  }
});

test('a truncated series says that older records were not loaded instead of "no record"', () => {
  const days = seriesDays(series({ points: [at(1, 80)], truncated: true }), range(3), 'UTC');
  assert.deepEqual(days.map(day => [day.state, day.problem]), [['none', 'unread'], ['none', 'unread'], ['recorded', null], ['carried', null]]);
});

test('a manual record wins over a device record of the same instant, in either order', () => {
  for (const points of [[at(1, 80, 'device'), at(1, 81)], [at(1, 81), at(1, 80, 'device')]]) {
    const [day] = seriesDays(series({ points }), [back(1)], 'UTC');
    assert.deepEqual([day.value, day.origin], [81, 'manual']);
  }
});

test('records within one millisecond keep the server\'s order, by the microsecond', () => {
  const early = at(1, 81, 'manual', '12:00:00'), late = at(1, 80, 'device', '12:00:00.000500'), next = at(0, 70);
  for (const points of [[early, late], [late, early]]) {
    const days = seriesDays(series({ points }), range(1), 'UTC');
    assert.deepEqual(days.map(day => [day.value, day.origin]), [[80, 'device'], [80, 'device']]);
  }
  // The end of an estimate's line is the same record.
  const from = [at(2, 81, 'manual', '12:00:00.123400'), at(2, 80, 'device', '12:00:00.123900')];
  for (const points of [from, from.toReversed()]) assert.equal(seriesDays(series({ points: [...points, next] }), range(2), 'UTC')[1].value, 75);
  // Fractions are compared as numbers, and an offset as the instant it names.
  for (const [older, newer] of [['12:00:00.5Z', '12:00:00.500001Z'], ['12:00:00.000999Z', '12:00:00.001Z'], ['12:00:00.000500Z', '14:00:00.000600+02:00'], ['12:00:00.999999Z', '12:00:01Z']]) {
    const [a, b] = [[older, 81, 'manual'], [newer, 80, 'device']].map(([time, value, origin]) => ({ ...at(1, value, origin), measured_at: `${back(1)}T${time}` }));
    for (const points of [[a, b], [b, a]]) assert.equal(seriesDays(series({ points }), [back(1)], 'UTC')[0].value, 80, `${older} < ${newer}`);
  }
});

test('an unreadable record half a millisecond after a readable one hides it, and one before it does not', () => {
  const unreadable = time => [{ measured_at: `${back(1)}T${time}Z`, source: 'Google', origin: 'device', profile: null }];
  const points = [at(1, 80, 'device', '12:00:00.000500')], shown = time => seriesDays(series({ points, unreadable: unreadable(time) }), [back(1)], 'UTC')[0];
  assert.deepEqual([shown('12:00:00.000900').value, shown('12:00:00.000900').problem], [null, 'unreadable']);
  assert.deepEqual([shown('12:00:00').value, shown('12:00:00').problem], [80, null]);
});

test('at one instant the sources rank as on the server: device, sample, manual', () => {
  const records = ['device', 'sample', 'manual'].map((origin, i) => at(1, 80 + i, origin, '12:00:00.000500'));
  for (const [low, high] of [[0, 1], [0, 2], [1, 2]]) {
    for (const points of [[records[low], records[high]], [records[high], records[low]]]) {
      assert.equal(seriesDays(series({ points }), [back(1)], 'UTC')[0].value, 80 + high);
    }
  }
});

test('days are civil days of the asked time zone, also across a clock change', () => {
  // 23:30 UTC on 24 October is the 25th in Brussels, the day its clocks go back.
  const late = { ...at(0, 80), measured_at: '2026-10-24T23:30:00Z' }, next = { ...at(0, 78), measured_at: '2026-10-27T08:00:00Z' };
  const dates = ['2026-10-24', '2026-10-25', '2026-10-26', '2026-10-27'];
  assert.deepEqual(seriesDays(series({ points: [late, next] }), dates, 'Europe/Brussels').map(brief),
    [['none', null, null], ['recorded', 80, '2026-10-25'], ['estimated', 79, null], ['recorded', 78, '2026-10-27']]);
});

const answer = (metrics, end = END) => ({ timezone: 'UTC', start_date: shiftDay(end, -REVIEW_DAYS), end_date: end,
  metrics: { ...Object.fromEntries(BODY_METRICS.map(metric => [metric, series()])), ...metrics } });

test('a review has 61 dates; its last day is the profile panel of that day, for every end date', () => {
  const records = [at(75, 81), at(40, 80, 'device'), at(12, 78), at(12, 77, 'device', '20:00:00'), at(3, 76)];
  for (let days = 80; days >= 0; days--) {
    const end = back(days), stop = `${end}T23:59:59Z`, known = records.filter(point => point.measured_at <= stop);
    const start = shiftDay(end, -REVIEW_DAYS), inside = point => point.measured_at.slice(0, 10) >= start;
    const review = reviewDays(answer({ weight: series({ points: known.filter(inside), before: known.findLast(point => !inside(point)) ?? null }) }, end));
    assert.equal(review.dates.length, 61);
    assert.deepEqual([review.dates[0], review.dates.at(-1)], [start, end]);
    const shown = known.at(-1), last = review.days.at(-1).weight, panel = profileSource(shown, end, 'UTC');
    assert.equal(last.value, shown?.value ?? null);
    assert.equal(last.origin, panel.origin);
    assert.equal(last.state, { today: 'recorded', carried: 'carried', none: 'none' }[panel.kind]);
    assert.equal(review.empty, !shown);
  }
});

test('the fixture\'s last day equals the fixture\'s profile', () => {
  const query = new URLSearchParams({ days: '61' });
  const last = reviewDays(fx.body(query)).days.at(-1), { profile } = fx.dashboard(new URLSearchParams());
  for (const metric of BODY_METRICS) assert.equal(last[metric].value, profile[metric]?.value ?? null, metric);
});

test('the preview archive still exercises the measured, estimated, carried and empty review states', () => {
  const query = new URLSearchParams({ days: '61' });
  const { days, empty } = reviewDays(fx.body(query));
  assert.equal(empty, false);
  assert.deepEqual([44, 37, 50].map(index => days[index].weight.state), ['recorded', 'estimated', 'carried']);
  assert.equal(reviewDays(fx.body(query, { height: [], weight: [], body_fat: [] })).empty, true);
});

test('the newest value is the last readable record, also when a newer one cannot be read', () => {
  assert.equal(newestValues(answer({ weight: series({ points: [at(5, 80), at(1, 78)] }) })).weight, 78);
  assert.equal(newestValues(answer({ weight: series({ before: at(90, 82) }) })).weight, 82);
  assert.equal(newestValues(answer({})).weight, null);
  const unreadable = [{ measured_at: `${back(1)}T07:30:00Z`, origin: 'device', profile: null }];
  assert.equal(newestValues(answer({ weight: series({ points: [at(5, 80, 'device')], unreadable }) })).weight, 80);
});

test('a change is an estimate when either side is one, and missing when either side is', () => {
  const day = (state, value) => ({ state, value });
  assert.deepEqual(changeSince(day('recorded', 78), day('recorded', 80)), { value: -2, estimated: false });
  assert.equal(changeSince(day('estimated', 78), day('recorded', 80)).estimated, true);
  assert.equal(changeSince(day('recorded', 78), day('estimated', 80)).estimated, true);
  assert.equal(changeSince(day('carried', 80), day('carried', 80)).estimated, false);
  assert.equal(changeSince(day('none', null), day('recorded', 80)), null);
  assert.equal(changeSince(day('recorded', 80), day('none', null)), null);
});

test('a change is the difference of the two values as they are written', () => {
  const change = (value, first) => changeSince({ state: 'recorded', value }, { state: 'recorded', value: first }).value;
  assert.equal(change(75.16, 80.04), -4.8, '75,2 next to 80,0');
  assert.equal(change(80.25, 80.05), .2);
  const text = value => value.toLocaleString('tr-TR', { maximumFractionDigits: 1 });
  for (let i = 0; i < 2000; i++) {
    const [a, b] = [60 + i * .0137, 80 - i * .0091];
    assert.equal(text(change(a, b)), text(Number((Number(text(a).replace(',', '.')) - Number(text(b).replace(',', '.'))).toFixed(1))), `${a} ${b}`);
  }
});

test('the day\'s tag covers the metrics that have a value', () => {
  const kind = (...states) => dayKind(Object.fromEntries(BODY_METRICS.map((metric, i) => [metric, { state: states[i] }])));
  assert.equal(kind('recorded', 'recorded', 'recorded', 'none'), 'record');
  assert.equal(kind('carried', 'recorded', 'estimated', 'none'), 'partial');
  assert.equal(kind('carried', 'estimated', 'carried', 'none'), 'estimate');
  assert.equal(kind('carried', 'carried', 'none', 'none'), 'carried');
  assert.equal(kind('none', 'none', 'none', 'none'), 'none');
});

/** Four days whose builds are easy to tell apart, a hand-driven clock and everything the player says. */
function player({ still = false } = {}) {
  const env = { days: [], shapes: [], playing: [], tick: null, starts: 0, still, now: 1000 };
  env.player = createPlayer({
    shapes: [0, .1, .2, 0].map(waist => [waist, 0, 0, 0]),
    clock: { start(tick) { env.tick = tick; env.starts++; }, stop() { env.tick = null; } },
    still: () => env.still, onDay: day => env.days.push(day), onShape: shape => env.shapes.push(shape[0]), onPlaying: on => env.playing.push(on),
  });
  env.run = (ms, step = 1000 / 60) => { for (let t = 0; t < ms && env.tick; t += step) env.tick(env.now += step); };
  return env;
}

test('play from the last day starts at the first, steps every day once, ends and lets the clock go', () => {
  const env = player();
  assert.equal(env.tick, null, 'a still review asks for no clock');
  env.player.play();
  assert.deepEqual([env.player.day, env.player.playing], [0, true]);
  env.run(3 * DAY_MS + TWEEN_MS + 100);
  assert.deepEqual(env.days, [0, 1, 2, 3]);
  assert.deepEqual(env.playing, [true, false]);
  assert.equal(env.tick, null);
  assert.equal(env.shapes.at(-1), 0);
  assert.equal(env.starts, 1);
});

test('a chosen day is reached by mixing builds from what is drawn, also in the middle of a passage', () => {
  const env = player();
  env.player.go(2);
  env.run(TWEEN_MS / 2);
  const half = env.shapes.at(-1);
  assert.ok(half > .05 && half < .15, String(half));
  env.player.go(1);
  env.run(20);
  assert.ok(Math.abs(env.shapes.at(-1) - half) < .02, 'no jump');
  env.run(TWEEN_MS + 50);
  assert.equal(env.shapes.at(-1), .1);
  assert.equal(env.tick, null);
  env.player.go(1);
  assert.equal(env.tick, null, 'the shown day again costs nothing');
});

test('without animation days change at once: no passage, and play still steps and ends', () => {
  const env = player({ still: true });
  env.player.go(2);
  assert.equal(env.tick, null);
  assert.equal(env.shapes.at(-1), .2);
  env.player.play();
  env.run(2 * DAY_MS);
  assert.deepEqual(env.days, [2, 3]);
  assert.ok(env.shapes.every(waist => [0, .1, .2].includes(waist)));
  assert.equal(env.tick, null);
});

test('leaving the page or closing the review stops play where it is; a slow page never skips over days', () => {
  const env = player();
  env.player.play();
  env.run(DAY_MS * 1.5);
  env.player.halt();
  assert.deepEqual([env.player.day, env.player.playing, env.tick], [1, false, null]);
  assert.equal(env.shapes.at(-1), .1);
  env.player.play();
  env.tick(env.now += 5000); env.tick(env.now += 60000);
  assert.equal(env.player.day, 1, 'one frame moves by 75 ms at most');
  env.player.go(env.player.day);
  env.run(1000);
  assert.deepEqual([env.player.playing, env.tick], [false, null]);
});

test('a clock that goes away stops play cleanly, and play can be started again on another', () => {
  const env = player();
  env.player.play();
  env.run(DAY_MS * 1.5);
  env.tick(null);
  assert.deepEqual([env.player.day, env.player.playing, env.playing.at(-1), env.tick], [1, false, false, null]);
  assert.equal(env.shapes.at(-1), .1);
  env.player.play();
  assert.ok(env.tick, 'a clock is asked for again');
  env.run(DAY_MS * 3 + TWEEN_MS);
  assert.equal(env.player.day, 3);
});

test('renewed records give the same day a new build and play goes on, also when the days moved by one', () => {
  const moving = player();
  moving.player.play();
  moving.run(DAY_MS * 2.2);
  assert.equal(moving.player.day, 2);
  moving.player.reshape([.4, .5, .6, .7].map(waist => [waist, 0, 0, 0]), 1);
  assert.deepEqual([moving.player.day, moving.player.playing], [1, true]);
  moving.run(DAY_MS * 2 + TWEEN_MS);
  assert.deepEqual([moving.player.day, moving.player.playing, moving.tick, moving.shapes.at(-1)], [3, false, null, .7]);
  const env = player();
  env.player.reshape([.3, .3, .3, .05].map(waist => [waist, 0, 0, 0]), 3);
  assert.equal(env.shapes.at(-1), .05);
  assert.equal(env.tick, null);
  assert.deepEqual(mixShapes([0, 0, 0, 0], [1, 2, 3, 4], .5), [.5, 1, 1.5, 2]);
});

test('both languages have every text of the review, with the same arguments', () => {
  const walk = (a, b, path = '') => {
    assert.deepEqual(Object.keys(a).sort(), Object.keys(b).sort(), path);
    for (const [key, value] of Object.entries(a)) {
      assert.equal(typeof b[key], typeof value, `${path}${key}`);
      if (typeof value === 'object') walk(value, b[key], `${path}${key}.`);
      else if (typeof value === 'function') assert.equal(value.length, b[key].length, `${path}${key}`);
      else assert.ok(value.trim() && b[key].trim());
    }
  };
  walk(tr, en);
  for (const text of [tr, en]) assert.match(text.note(MAX_GAP_DAYS), /30[^.]*\./, 'the interface states the limit');
});
