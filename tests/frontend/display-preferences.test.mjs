import test from 'node:test';
import assert from 'node:assert/strict';
import { cleanPreferences, createDisplayPreferences, figureAnimation } from '../../frontend/src/display-preferences.js';
import { stored } from '../../frontend/src/local-store.js';

const validZone = zone => ['Europe/Istanbul', 'UTC', 'America/Argentina/Buenos_Aires'].includes(zone);

// A fake server and storage; `online` false makes every request fail like a dropped tunnel.
function environment(t, { remote = null, online = true, local = {} } = {}) {
  const saved = ['localStorage', 'fetch'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
  t.after(() => saved.forEach(([key, descriptor]) => {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else delete globalThis[key];
  }));
  const items = new Map(Object.entries(local));
  const state = { remote, online, puts: [] };
  const storage = {
    getItem: key => (items.has(key) ? items.get(key) : null),
    setItem: (key, value) => items.set(key, String(value)),
    removeItem: key => items.delete(key),
  };
  const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
  const fetch = async (url, options = {}) => {
    assert.equal(url, '/api/settings/display');
    if (!state.online) throw new TypeError('Failed to fetch');
    if (options.method === 'PUT') {
      assert.equal(options.headers['X-HealthOS-Request'], '1');
      const body = JSON.parse(options.body);
      state.puts.push(body);
      state.remote = { ...body, updated_at: '2026-11-02T10:00:00Z' };
      return json(200, state.remote);
    }
    return json(200, state.remote ?? { schema_version: 1, preferences: {}, updated_at: null });
  };
  Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'fetch', { value: fetch, configurable: true, writable: true });
  return { items, state };
}

test('cleanPreferences keeps only known, well-formed values', () => {
  assert.deepEqual(cleanPreferences({ timezone: 'Europe/Istanbul', motion: false, theme: 'dark' }, validZone),
    { timezone: 'Europe/Istanbul', motion: false });
  assert.deepEqual(cleanPreferences({ timezone: 'auto', motion: true }, validZone), { timezone: 'auto', motion: true });
  for (const timezone of ['Mars/Olympus', '../x', 'a;b', 'Europe/Istanbul'.padEnd(70, 'x'), 3, null])
    assert.deepEqual(cleanPreferences({ timezone }, validZone), {});
  assert.deepEqual(cleanPreferences({ motion: 'true' }, validZone), {});
  assert.deepEqual(cleanPreferences(null, validZone), {});
});

test('reads the keys the dashboard used before, so existing choices survive', t => {
  environment(t, { local: { 'healthos.timezone.v2': 'UTC', 'healthos.motion': 'false' } });
  assert.deepEqual(createDisplayPreferences({ validZone }).read(), { timezone: 'UTC', motion: false });
});

test('keys kept under the old product name are read, copied to the new keys and kept', t => {
  const { items } = environment(t, { local: { 'healtos.timezone.v2': 'UTC', 'healtos.motion': 'false', 'healtos.display.pending': '1' } });
  assert.deepEqual(createDisplayPreferences({ validZone }).read(), { timezone: 'UTC', motion: false });
  assert.equal(items.get('healthos.timezone.v2'), 'UTC');
  assert.equal(items.get('healthos.motion'), 'false');
  assert.equal(items.get('healthos.display.pending'), '1');
  for (const key of ['healtos.timezone.v2', 'healtos.motion', 'healtos.display.pending']) assert.ok(items.has(key));
});

test('a preference cleared after the carry-over does not return from the old key', async t => {
  const { items } = environment(t, {
    remote: { schema_version: 1, preferences: { timezone: 'Europe/Istanbul' }, updated_at: '2026-11-01T08:00:00Z' },
    local: { 'healtos.motion': 'false' },
  });
  assert.deepEqual(await createDisplayPreferences({ validZone }).sync(), { timezone: 'Europe/Istanbul' });
  assert.equal(items.has('healthos.motion'), false);
  assert.deepEqual(createDisplayPreferences({ validZone }).read(), { timezone: 'Europe/Istanbul' });
  assert.equal(items.get('healtos.motion'), 'false');
});

test('a server copy wins and replaces this browser copy', async t => {
  const { items } = environment(t, {
    remote: { schema_version: 1, preferences: { timezone: 'Europe/Istanbul' }, updated_at: '2026-11-01T08:00:00Z' },
    local: { 'healthos.timezone.v2': 'UTC', 'healthos.motion': 'false' },
  });
  const display = createDisplayPreferences({ validZone });
  assert.deepEqual(await display.sync(), { timezone: 'Europe/Istanbul' });
  assert.equal(items.get('healthos.timezone.v2'), 'Europe/Istanbul');
  assert.equal(items.has('healthos.motion'), false);
});

test('a server with nothing stored receives this browser copy', async t => {
  const { state } = environment(t, { local: { 'healthos.motion': 'false' } });
  assert.equal(await createDisplayPreferences({ validZone }).sync(), null);
  assert.deepEqual(state.puts, [{ schema_version: 1, preferences: { motion: false } }]);
});

test('offline: the change applies here, stays pending, and is sent once the server answers', async t => {
  const { items, state } = environment(t, {
    online: false,
    remote: { schema_version: 1, preferences: { timezone: 'UTC' }, updated_at: '2026-11-01T08:00:00Z' },
  });
  const statuses = [];
  const display = createDisplayPreferences({ validZone, onStatus: status => statuses.push(status) });
  await display.write({ timezone: 'Europe/Istanbul', motion: false });
  assert.deepEqual(display.read(), { timezone: 'Europe/Istanbul', motion: false });
  assert.equal(items.get('healthos.display.pending'), 'timezone,motion', 'never the older client\'s "1"');
  assert.equal(await display.sync(), null);
  assert.deepEqual(statuses, ['saving', 'offline']);

  state.online = true; // Next load: the unsent change beats the older server copy.
  assert.deepEqual(await createDisplayPreferences({ validZone }).sync(), { timezone: 'Europe/Istanbul', motion: false });
  await new Promise(resolve => { setImmediate(resolve); }); // The send does not hold up the answer.
  assert.deepEqual(state.puts, [{ schema_version: 1, preferences: { timezone: 'Europe/Istanbul', motion: false } }]);
  assert.equal(items.has('healthos.display.pending'), false);
});

test('a server copy in a newer schema version is not applied', async t => {
  environment(t, {
    remote: { schema_version: 2, preferences: { timezone: { name: 'UTC' } }, updated_at: '2026-11-01T08:00:00Z' },
    local: { 'healthos.timezone.v2': 'UTC' },
  });
  const display = createDisplayPreferences({ validZone });
  assert.equal(await display.sync(), null);
  assert.deepEqual(display.read(), { timezone: 'UTC' });
});

test('figure animation is on until it is turned off; an explicit off stays off', () => {
  assert.equal(figureAnimation(undefined), true, 'never set (no stored copy, the server sends null): the figure animates');
  assert.equal(figureAnimation(false), false);
  assert.equal(figureAnimation(true), true);
  const keys = cleanPreferences({ motion: null }, validZone);
  assert.equal(figureAnimation(keys.motion), true, 'a null from the server is "not set"');
});

const settle = () => new Promise(resolve => { setImmediate(resolve); });
const record = preferences => ({ schema_version: 1, preferences, updated_at: '2026-11-01T08:00:00Z' });

/** Holds back the answers of one method: the server acts at once, the page hears of it on release. */
function hold(method) {
  const answered = globalThis.fetch, waiting = [];
  globalThis.fetch = async (url, options = {}) => {
    const response = await answered(url, options);
    if ((options.method ?? 'GET') === method) await new Promise(resolve => { waiting.push(resolve); });
    return response;
  };
  return { waiting, async release() { waiting.shift()(); await settle(); } };
}

test('an answer older than a choice made here does not undo it', async t => {
  const { items, state } = environment(t, { remote: record({ motion: true }), local: { 'healthos.motion': 'true' } });
  const display = createDisplayPreferences({ validZone });
  await display.sync();
  const gets = hold('GET');
  const sync = display.sync();
  const write = display.write({ motion: false });
  await settle();
  assert.deepEqual(state.puts, []);
  await gets.release();
  assert.deepEqual(await sync, { motion: false });
  assert.deepEqual(await write, { motion: false });
  assert.deepEqual(display.read(), { motion: false });
  assert.deepEqual(state.puts.map(put => put.preferences), [{ motion: false }]);
  assert.equal(items.has('healthos.display.pending'), false);
});

test('every send takes the other field from the record the server holds then', async t => {
  const { state } = environment(t, { remote: record({ timezone: 'auto', motion: true }) });
  const display = createDisplayPreferences({ validZone });
  await display.sync();
  state.remote = record({ timezone: 'auto', motion: false }); // Another device, long after this page's load.
  assert.deepEqual(await display.write({ timezone: 'UTC' }), { timezone: 'UTC', motion: false });
  await settle();
  assert.deepEqual(state.puts.map(put => put.preferences), [{ timezone: 'UTC', motion: false }]);
});

test('a choice made while another is being sent stays unsent until its own send', async t => {
  const { items, state } = environment(t, { remote: record({ timezone: 'auto', motion: true }) });
  const statuses = [];
  const display = createDisplayPreferences({ validZone, onStatus: status => statuses.push(status) });
  const puts = hold('PUT');
  await display.write({ timezone: 'UTC' });
  await settle();
  void display.write({ timezone: 'Europe/Istanbul' });
  await settle();
  assert.equal(state.puts.length, 1, 'one request at a time');
  await puts.release();
  assert.equal(items.get('healthos.display.pending'), 'timezone');
  assert.ok(!statuses.includes('saved'));
  await puts.release();
  assert.deepEqual(state.puts.map(put => put.preferences.timezone), ['UTC', 'Europe/Istanbul']);
  assert.equal(items.has('healthos.display.pending'), false);
  assert.equal(statuses.at(-1), 'saved');
});

test('the older client\'s mark "1" does not send a default nobody chose', async t => {
  const { items, state } = environment(t, {
    remote: record({ timezone: 'Europe/Istanbul', motion: false }),
    local: { 'healthos.timezone.v2': 'UTC', 'healthos.motion': 'true', 'healthos.display.pending': '1' },
  });
  assert.deepEqual(await createDisplayPreferences({ validZone }).sync(), { timezone: 'UTC', motion: false });
  await settle();
  assert.deepEqual(state.puts.map(put => put.preferences), [{ timezone: 'UTC', motion: false }]);
  assert.equal(items.has('healthos.display.pending'), false);
});

test('the older mark is settled once: with only defaults nothing is sent, now or after an answer', async t => {
  const { items, state } = environment(t, {
    remote: record({ timezone: 'UTC', motion: false }),
    local: { 'healthos.timezone.v2': 'auto', 'healthos.motion': 'true', 'healthos.display.pending': '1' },
  });
  const display = createDisplayPreferences({ validZone });
  for (let i = 0; i < 2; i++) assert.deepEqual(await display.sync(), { timezone: 'UTC', motion: false });
  assert.deepEqual(state.puts, []);
  assert.equal(items.has('healthos.display.pending'), false);
});

test('both fields chosen by this client are both sent, defaults too', async t => {
  const { state } = environment(t, { online: false, remote: record({ timezone: 'UTC', motion: false }) });
  await createDisplayPreferences({ validZone }).write({ timezone: 'auto', motion: true });
  state.online = true;
  await createDisplayPreferences({ validZone }).sync();
  assert.deepEqual(state.puts.map(put => put.preferences), [{ timezone: 'auto', motion: true }]);
});

// Two tabs share the storage; each has its own page (createDisplayPreferences).
test('an answer that arrives late in one tab does not undo what another tab has marked unsent', async t => {
  const { items, state } = environment(t, { remote: record({ timezone: 'auto', motion: true }) });
  const [a, b] = [createDisplayPreferences({ validZone }), createDisplayPreferences({ validZone })];
  await a.sync();
  const gets = hold('GET');
  const late = a.sync();
  await settle();
  state.online = false;
  await b.write({ motion: false });
  assert.equal(items.get('healthos.display.pending'), 'motion');
  state.online = true;
  await gets.release();
  assert.deepEqual(await late, { timezone: 'auto', motion: false });
  assert.deepEqual(b.read(), { timezone: 'auto', motion: false });
  assert.deepEqual(state.puts.map(put => put.preferences), [{ timezone: 'auto', motion: false }]);
});

test('an answer older than a choice another tab has already saved is asked for again', async t => {
  const { state } = environment(t, { remote: record({ timezone: 'auto', motion: true }) });
  const [a, b] = [createDisplayPreferences({ validZone }), createDisplayPreferences({ validZone })];
  await a.sync();
  const direct = globalThis.fetch;
  const gets = hold('GET'), held = globalThis.fetch;
  const late = a.write({ timezone: 'UTC' });
  await settle();
  globalThis.fetch = direct;
  await b.write({ motion: false });
  await settle(); // Saved and no longer marked, before the first tab hears of the older record.
  globalThis.fetch = held;
  await gets.release();
  await gets.release();
  assert.deepEqual(await late, { timezone: 'UTC', motion: false });
  assert.deepEqual(state.remote.preferences, { timezone: 'UTC', motion: false });
});

test('a send that lands after another tab saved the other field is followed by one that restores it', async t => {
  const { items, state } = environment(t, { remote: record({ timezone: 'auto', motion: true }) });
  const statuses = [];
  const a = createDisplayPreferences({ validZone, onStatus: status => statuses.push(status) });
  const b = createDisplayPreferences({ validZone });
  await a.sync();
  const direct = globalThis.fetch;
  let land;
  globalThis.fetch = async (url, options = {}) => { // The first PUT is slow on its way to the server.
    if (options.method === 'PUT' && !land) await new Promise(resolve => { land = resolve; });
    return direct(url, options);
  };
  await a.write({ timezone: 'UTC' });
  await b.write({ motion: false });
  await settle();
  assert.deepEqual(state.remote.preferences, { timezone: 'UTC', motion: false });
  land();
  await settle();
  await settle();
  assert.deepEqual(state.puts.map(put => put.preferences), [
    { timezone: 'UTC', motion: false }, { timezone: 'UTC', motion: true }, { timezone: 'UTC', motion: false },
  ]);
  assert.equal(items.has('healthos.display.pending'), false);
  assert.equal(statuses.at(-1), 'saved');
});

test('storage that can be read but not written: the choice made here wins over the stored one', async t => {
  const { items, state } = environment(t, {
    remote: record({ timezone: 'UTC', motion: true }),
    local: { 'healthos.timezone.v2': 'UTC', 'healthos.motion': 'true' },
  });
  const { setItem, removeItem } = localStorage;
  // The value held for the page is dropped by the next write that succeeds; later tests start clean.
  t.after(() => { for (const key of ['timezone.v2', 'motion', 'display.pending']) stored(`healthos.${key}`, null); });
  localStorage.setItem = localStorage.removeItem = () => { throw new DOMException('full', 'QuotaExceededError'); };
  const display = createDisplayPreferences({ validZone });
  await display.write({ motion: false });
  await settle();
  assert.deepEqual(display.read(), { timezone: 'UTC', motion: false });
  assert.deepEqual(state.puts.map(put => put.preferences), [{ timezone: 'UTC', motion: false }]);
  assert.equal(items.get('healthos.motion'), 'true', 'the stale copy is still there');
  assert.deepEqual(await display.sync(), { timezone: 'UTC', motion: false });
  assert.equal(state.puts.length, 1, 'the mark was cleared in memory too');
  Object.assign(localStorage, { setItem, removeItem });
});
