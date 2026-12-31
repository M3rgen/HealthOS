import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const fx = require('../../frontend/preview/fixtures.cjs');

const dashboard = fx.dashboard(new URLSearchParams()).days;
const trNumber = value => String(value).replace(/\B(?=(\d{3})+(?!\d))/g, '.');

test('the body series contains exactly the unflagged manual measurements in its window', () => {
  const { metrics } = fx.body(new URLSearchParams({ days: '366' }));
  for (const [metric, series] of Object.entries(metrics)) {
    const listed = fx.measurements.filter(row => row.metric === metric && !row.flags.length)
      .map(row => [row.measured_at, Number(row.value), row.source]).sort();
    const plotted = series.points.filter(point => point.origin === 'manual')
      .map(point => [point.measured_at, point.value, point.source]);
    assert.deepEqual(plotted, listed, metric);
  }
});

test('the body window splits points and before at the local day boundary', () => {
  const times = ['2026-09-29T09:59:59Z', '2026-09-29T10:00:00Z', '2026-09-30T09:59:59Z', '2026-09-30T10:00:00Z'];
  const records = { weight: times.map((instant, i) => [instant, 70 + i]).reverse() };
  const read = (end_date, timezone) => fx.body(new URLSearchParams({ days: '1', end_date, timezone }), records).metrics.weight;
  const hawaii = read('2026-09-29', 'Pacific/Honolulu');
  assert.deepEqual(hawaii.points.map(point => point.measured_at), times.slice(1, 3));
  assert.equal(hawaii.before.measured_at, times[0]);
  assert.deepEqual(read('2026-09-30', 'Asia/Tokyo').points.map(point => point.measured_at), times.slice(2));
  assert.deepEqual(read('2026-09-29', 'UTC').points.map(point => point.measured_at), times.slice(0, 2));
});

test('body, dashboard and history agree on the local day across UTC midnight', () => {
  const query = new URLSearchParams({ days: '2', timezone: 'Pacific/Kiritimati' });
  const view = fx.body(query), board = fx.dashboard(query), history = fx.history(query);
  assert.equal(view.start_date, '2026-10-16');
  assert.equal(view.end_date, '2026-10-17');
  assert.equal(board.start_date, view.start_date);
  assert.equal(board.end_date, view.end_date);
  assert.deepEqual(board.days.map(row => [row.date, row.partial]), [[view.end_date, true], [view.start_date, false]]);
  assert.ok(fx.baseline(query, board).rows.every(row => !row.eligible && row.reason_codes.includes('partial_day')));
  assert.equal(history.latest_date, view.end_date);
  assert.deepEqual(history.days.slice(-2).reverse(), board.days.map(({ date, partial, steps }) => ({ date, partial, value: steps })));
  // The preview clock reads 04:30 on October 17 in Kiritimati.
  for (const series of [board.charts.steps, board.charts.heart_rate]) {
    assert.notEqual(series[4], null);
    assert.ok(series.slice(5).every(value => value === null));
  }
  query.set('end_date', view.start_date);
  const past = fx.dashboard(query);
  assert.equal(past.end_date, view.start_date);
  assert.equal(past.days[0].partial, false);
  assert.ok(fx.baseline(query, past).rows.every(row => !row.reason_codes.includes('partial_day')));
  assert.notEqual(past.charts.steps[23], null);
});

test('a short daylight-saving day uses the offsets at its two midnights', () => {
  const times = ['2026-03-08T07:59:59Z', '2026-03-08T08:00:00Z', '2026-03-09T06:59:59Z', '2026-03-09T07:00:00Z'];
  const query = new URLSearchParams({ days: '1', end_date: '2026-03-08', timezone: 'America/Los_Angeles' });
  const { weight } = fx.body(query, { weight: times.map((instant, i) => [instant, 70 + i]) }).metrics;
  assert.equal(weight.before.measured_at, times[0]);
  assert.deepEqual(weight.points.map(point => point.measured_at), times.slice(1, 3));
});

test('the default body archive includes the Hawaii evening measurement on its local date', () => {
  const query = new URLSearchParams({ days: '1', end_date: '2026-09-29', timezone: 'Pacific/Honolulu' });
  const { metrics } = fx.body(query);
  assert.deepEqual(metrics.weight.points.map(point => point.measured_at), ['2026-09-30T07:30:00Z']);
  assert.equal(metrics.weight.before.measured_at, '2026-09-24T07:40:00Z');
  assert.equal(fx.dashboard(query).profile.weight.measured_at, metrics.weight.points[0].measured_at);
});

test('every metric history page shows the dashboard value for the same day', () => {
  for (const metric of ['steps', 'sleep', 'resting_bpm']) {
    const key = { steps: 'steps', sleep: 'sleep_seconds', resting_bpm: 'resting_bpm' }[metric];
    const history = fx.history(new URLSearchParams({ metric })).days;
    for (const row of dashboard) assert.equal(history.find(day => day.date === row.date).value, row[key], `${metric} ${row.date}`);
  }
  const today = fx.history(new URLSearchParams({ metric: 'steps' })).days.at(-1);
  assert.deepEqual([today.date, today.partial], [fx.TODAY, true]);
  // A past window of the dashboard agrees with the history page that holds those days.
  const past = fx.dashboard(new URLSearchParams({ end_date: '2026-09-20' })).days;
  const second = fx.history(new URLSearchParams({ metric: 'steps', page: '2' })).days;
  for (const row of past) assert.equal(second.find(day => day.date === row.date)?.value ?? row.steps, row.steps, row.date);
});

test('the history keeps empty days, none of them inside the dashboard week', () => {
  const empty = fx.history(new URLSearchParams()).days.filter(day => day.value === null).map(day => day.date);
  assert.ok(empty.length >= 2);
  assert.ok(empty.every(date => !dashboard.some(row => row.date === date)));
});

test("Umay's preview answer is written from the dashboard's last 7 days", () => {
  const done = dashboard.filter(row => !row.partial);
  const mean = key => Math.round(done.reduce((sum, row) => sum + row[key], 0) / done.length);
  const steps = done.map(row => row.steps);
  for (const value of [mean('steps'), Math.max(...steps), Math.min(...steps), dashboard.find(row => row.partial).steps])
    assert.ok(fx.chatAnswer.includes(trNumber(value)), `${trNumber(value)} in the answer`);
  const numbers = fx.chatAnswer.match(/\d{1,3}(\.\d{3})+/g);
  assert.deepEqual(numbers.filter(n => ![mean('steps'), ...steps, dashboard[0].steps].map(trNumber).includes(n)), []);
  const receipt = fx.chatTransfer('completed');
  assert.equal(receipt.counts.daily_summaries, dashboard.length);
  assert.deepEqual(receipt.calls[0].data_dates, { first: dashboard.at(-1).date, last: dashboard[0].date });
});
