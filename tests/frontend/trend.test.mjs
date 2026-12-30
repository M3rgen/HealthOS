import assert from 'node:assert/strict';
import { test } from 'node:test';
import { axisTicks, curve, runs } from '../../frontend/src/trend-chart.js';
import { OtherSelection, createTrendData, periodDays, windowEnds } from '../../frontend/src/trend-data.js';
import { en, tr } from '../../frontend/src/i18n/trend-card.js';

const SHOWN = { end: '2026-10-16', zone: 'UTC' };
/** A server that answers every day with its day number as steps. */
function server({ fail = () => false } = {}) {
  const urls = [];
  const request = async url => {
    urls.push(url);
    if (fail()) throw new Error('synthetic failure');
    const query = new URL(url, 'https://test.invalid').searchParams;
    return { days: periodDays(query.get('end_date'), Number(query.get('days'))).reverse().map(date => ({ date, steps: Number(date.slice(-2)) })) };
  };
  return { urls, request };
}

test('one read answers 7 and 14 days with their previous period; thirty compared days need a second', async () => {
  assert.deepEqual(windowEnds('2026-10-16', 14, true), ['2026-10-16']);
  assert.deepEqual(windowEnds('2026-10-16', 30, false), ['2026-10-16']);
  assert.deepEqual(windowEnds('2026-10-16', 30, true), ['2026-10-16', '2026-09-16']);
  const { urls, request } = server();
  const data = createTrendData({ request });
  const week = await data.load(SHOWN, 7, true);
  assert.deepEqual([week.days[0].date, week.days[6].date, week.previous[0].date, week.previous[6].date], ['2026-10-10', '2026-10-16', '2026-10-03', '2026-10-09']);
  await data.load(SHOWN, 14, true);
  await data.load(SHOWN, 30, false);
  assert.equal(urls.length, 1);
  const month = await data.load(SHOWN, 30, true);
  assert.equal(urls.length, 2);
  assert.deepEqual([month.days.length, month.previous.length, month.previous[0].date, month.previous[29].date], [30, 30, '2026-08-18', '2026-09-16']);
  assert.ok(month.previous.every(row => typeof row.steps === 'number'));
});

test('until the page refreshes nothing is read again; after it a sync of day 20 shows', async () => {
  const urls = [], changed = {};
  const request = async url => { urls.push(url); const answer = await server().request(url); return { ...answer, days: answer.days.map(row => ({ ...row, ...changed[row.date] })) }; };
  const data = createTrendData({ request });
  data.follow({ days: [{ date: '2026-10-16', steps: 9000 }], timezone: 'UTC' });
  const before = await data.load(SHOWN, 30, false);
  assert.equal(before.days[29].steps, 9000, "the page's own newest day");
  assert.equal(before.days[9].date, '2026-09-26');
  changed['2026-09-26'] = { steps: 12345 };
  assert.equal((await data.load(SHOWN, 30, false)).days[9].steps, 26);
  assert.equal(urls.length, 1);
  data.follow({ days: [{ date: '2026-10-16', steps: 9100 }], timezone: 'UTC' });
  const after = await data.load(SHOWN, 30, false);
  assert.deepEqual([after.days[9].steps, after.days[29].steps, urls.length], [12345, 9100, 2]);
});

test("days chosen under another source order are refused; another time zone's are not mixed with the page's", async () => {
  const request = async url => ({ ...await server().request(url), selection_key: 'new' });
  const data = createTrendData({ request });
  const newest = async live => { data.follow({ days: [{ date: '2026-10-16', steps: 1 }], ...live }); return (await data.load(SHOWN, 7, false)).days[6].steps; };
  await assert.rejects(newest({ timezone: 'UTC', selection_key: 'old' }), OtherSelection);
  assert.equal(await newest({ timezone: 'Asia/Tokyo', selection_key: 'new' }), 16);
  assert.equal(await newest({ timezone: 'UTC', selection_key: 'new' }), 1);
});

test('the compared window must have the page\'s source order too, and the refresh reads both again', async () => {
  const previousEnd = '2026-09-16';
  const orders = new Map([[SHOWN.end, 'a'], [previousEnd, 'b']]);
  const { request: read } = server(), reads = [];
  const request = async url => {
    const end = new URLSearchParams(url.split('?')[1]).get('end_date');
    const selection_key = orders.get(end);
    reads.push([end, selection_key]);
    return { ...await read(url), selection_key };
  };
  const data = createTrendData({ request }), live = selection_key => ({ days: [{ date: '2026-10-16', steps: 1 }], timezone: 'UTC', selection_key });
  data.follow(live('a'));
  await assert.rejects(data.load(SHOWN, 30, true), OtherSelection, 'this period from a, the previous one from b');
  assert.deepEqual(reads.splice(0).sort(), [[previousEnd, 'b'], [SHOWN.end, 'a']]);
  orders.set(SHOWN.end, 'b');
  assert.equal(data.follow(live('b')), true);
  const shown = await data.load(SHOWN, 30, true);
  assert.deepEqual(reads.sort(), [[previousEnd, 'b'], [SHOWN.end, 'b']]);
  assert.deepEqual([shown.days[29].steps, shown.previous[29].steps], [1, 16]);
  assert.equal(data.follow(live('b')), false);
});

/** A server whose answers wait until they are released, each with the source order of its request. */
function slowServer() {
  const sent = [], request = url => new Promise(resolve => {
    sent.push(async selection_key => resolve({ ...await server().request(url), selection_key }));
  });
  return { sent, request };
}

test('a read still on its way at a refresh is waited for, not sent twice; the next refresh reads again', async () => {
  const { sent, request } = slowServer();
  const data = createTrendData({ request }), live = { days: [{ date: '2026-10-16', steps: 1 }], timezone: 'UTC', selection_key: 'a' };
  const first = data.load(SHOWN, 7, false);
  data.follow(live);
  const second = data.load(SHOWN, 7, false);
  assert.equal(sent.length, 1);
  sent[0]('a');
  assert.deepEqual([(await first).days[6].steps, (await second).days[6].steps, sent.length], [1, 1, 1]);
  data.follow(live);
  const third = data.load(SHOWN, 7, false);
  assert.equal(sent.length, 2);
  sent[1]('a');
  await third;
});

test('a read sent before a refresh with another source order does not answer for the new one', async () => {
  const { sent, request } = slowServer();
  const data = createTrendData({ request });
  const loads = [data.load(SHOWN, 7, false)];
  data.follow({ days: [{ date: '2026-10-16', steps: 1 }], timezone: 'UTC', selection_key: 'new' });
  loads.push(data.load(SHOWN, 7, false));
  sent[0]('old');
  await new Promise(resolve => { setImmediate(resolve); });
  assert.equal(sent.length, 2, 'both loads share the repeated read');
  sent[1]('new');
  for (const shown of await Promise.all(loads)) assert.equal(shown.days[6].steps, 1);
});

test('a failed read is asked again', async () => {
  let broken = true;
  const { urls, request } = server({ fail: () => broken });
  const data = createTrendData({ request });
  await assert.rejects(data.load(SHOWN, 7, false));
  broken = false;
  await data.load(SHOWN, 7, false);
  assert.equal(urls.length, 2);
});

test('axis values are round, cover the data and start at zero for steps', () => {
  assert.deepEqual(axisTicks('steps', [5847, 11200], 4), [0, 3000, 6000, 9000, 12000]);
  assert.deepEqual(axisTicks('steps', [0, 0], 2), [0, 1, 2]);
  for (const [metric, values] of [['heart', [55]], ['heart', [48, 71]], ['sleep', [22000, 30100]], ['steps', [140000]], ['heart', []]])
    for (const count of [1, 2, 4]) {
      const ticks = axisTicks(metric, values, count);
      assert.equal(ticks.length, count + 1);
      assert.ok(ticks[count] > ticks[0], `${metric} ${values}: ${ticks}`);
      if (values.length) assert.ok(ticks[0] <= Math.min(...values) && ticks[count] >= Math.max(...values), `${metric} ${values}: ${ticks}`);
    }
});

test('a missing day leaves a gap; a lone day is a dot; the line never passes a value', () => {
  assert.deepEqual(runs([1, null, 3, 4], (i, v) => [i, v]), [[[0, 1]], [[2, 3], [3, 4]]]);
  assert.equal(curve([[5, 6]]), 'M5 6h0');
  const heights = [...curve([[0, 0], [10, 100], [20, 0]]).matchAll(/[ C](-?[\d.]+) (-?[\d.]+)/g)].map(match => Number(match[2]));
  assert.ok(Math.max(...heights) <= 100 && Math.min(...heights) >= 0, String(heights));
});

test('the trend texts exist in both languages', () => {
  const shape = value => (typeof value === 'function' ? `function/${value.length}` : value && typeof value === 'object'
    ? Object.fromEntries(Object.entries(value).map(([key, item]) => [key, shape(item)])) : typeof value);
  assert.deepEqual(shape(en), shape(tr));
});
