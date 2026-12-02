import test from 'node:test';
import assert from 'node:assert/strict';
import { cleanSex, createProfileSex, figureFor } from '../../frontend/src/profile-sex-store.js';
import { showFigure } from '../../frontend/src/profile-sex.js';

// A fake server and storage; `online` false makes every request fail like a dropped tunnel.
function environment(t, { remote = { sex: null, updated_at: null }, online = true, local = {} } = {}) {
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
    assert.equal(url, '/api/profile');
    if (!state.online) throw new TypeError('Failed to fetch');
    if (options.method === 'PUT') {
      assert.equal(options.headers['X-HealthOS-Request'], '1');
      const body = JSON.parse(options.body);
      state.puts.push(body);
      state.remote = { ...body, updated_at: '2026-11-20T10:00:00Z' };
      return json(200, state.remote);
    }
    return json(200, state.remote);
  };
  Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'fetch', { value: fetch, configurable: true, writable: true });
  return { items, state };
}

test('only male and female are answers; the figure is male unless the answer is female', () => {
  assert.equal(cleanSex('male'), 'male');
  assert.equal(cleanSex('female'), 'female');
  for (const value of [null, undefined, '', 'Female', 'other', 1, {}]) assert.equal(cleanSex(value), null);
  assert.equal(figureFor('female'), 'female');
  assert.equal(figureFor('male'), 'male');
  assert.equal(figureFor(null), 'male');
});

test('the hand-off calls setFigure when the viewer has it and is a no-op until then', () => {
  const calls = [];
  showFigure({ setBodyMetrics() {}, updateMotion() {}, setFigure: figure => calls.push(figure) }, 'female');
  showFigure({ setBodyMetrics() {}, updateMotion() {}, setFigure: figure => calls.push(figure) }, null);
  assert.deepEqual(calls, ['female', 'male']);
  assert.doesNotThrow(() => showFigure({ setBodyMetrics() {}, updateMotion() {} }, 'female'));
});

test('a fresh browser and a fresh server both say not set, and nothing is sent', async t => {
  const { state, items } = environment(t);
  const store = createProfileSex();
  assert.equal(store.read(), null);
  assert.equal(await store.sync(), null);
  assert.deepEqual(state.puts, []);
  assert.equal(items.size, 0);
});

test("the server's answer wins and becomes this browser's copy", async t => {
  const { items } = environment(t, { remote: { sex: 'female', updated_at: '2026-11-20T09:00:00Z' }, local: { 'healthos.profile.sex': 'male' } });
  const store = createProfileSex();
  assert.equal(store.read(), 'male'); // First paint, before the server answers.
  assert.equal(await store.sync(), 'female');
  assert.equal(items.get('healthos.profile.sex'), 'female');
});

test('a copy kept here is never pushed to a server that has no answer', async t => {
  const { state, items } = environment(t, { local: { 'healthos.profile.sex': 'female' } });
  const store = createProfileSex();
  assert.equal(await store.sync(), null);
  assert.deepEqual(state.puts, []);
  assert.equal(items.has('healthos.profile.sex'), false);
});

test('write stores the choice here and sends it; null clears it', async t => {
  const { state, items } = environment(t);
  const statuses = [];
  const store = createProfileSex({ onStatus: (status, announced) => statuses.push([status, announced]) });
  await store.write('female');
  assert.equal(items.get('healthos.profile.sex'), 'female');
  await store.write(null);
  assert.equal(items.has('healthos.profile.sex'), false);
  assert.deepEqual(state.puts, [{ sex: 'female' }, { sex: null }]);
  assert.equal(items.has('healthos.profile.pending'), false);
  assert.deepEqual(statuses, [['saving', true], ['saved', true], ['saving', true], ['saved', true]]);
});

test('a choice made offline stays here, wins over the server and is sent by the next sync', async t => {
  const { state, items } = environment(t, { remote: { sex: 'male', updated_at: '2026-11-20T09:00:00Z' }, online: false });
  const statuses = [];
  const store = createProfileSex({ onStatus: (status, announced) => statuses.push([status, announced]) });
  await store.write('female');
  assert.equal(items.get('healthos.profile.pending'), '1');
  assert.equal(await store.sync(), undefined); // Unreachable: nothing changes.
  assert.equal(store.read(), 'female');
  state.online = true;
  assert.equal(await store.sync(), undefined); // Sent instead of taking the server's 'male'.
  assert.deepEqual(state.puts, [{ sex: 'female' }]);
  assert.equal(state.remote.sex, 'female');
  assert.equal(items.has('healthos.profile.pending'), false);
  assert.equal(await store.sync(), 'female');
  // Only the change made here is announced; the resend by the sync is quiet.
  assert.deepEqual(statuses, [['saving', true], ['offline', true], ['saving', false], ['saved', false]]);
});

test('quick changes are sent in order and a superseded one is skipped', async t => {
  const { state } = environment(t);
  const store = createProfileSex();
  store.write('female');
  store.write('male');
  await store.write(null);
  assert.deepEqual(state.puts.at(-1), { sex: null });
  assert.ok(state.puts.length <= 3);
});
