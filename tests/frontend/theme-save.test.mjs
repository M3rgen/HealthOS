// Saving a theme (theme-choice.js) differs from the other appearance choices: it counts only when
// the server took it, and a choice made meanwhile is never lost. Whatever comes of the write, the page
// takes what the server then holds, and it never writes anything back.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createLocalAppearanceStore, createSyncedAppearanceStore } from '../../frontend/src/appearance-store.js';
import { storeTexts } from '../../frontend/src/i18n/theme-store.js';

const START = Date.parse('2031-03-04T08:00:00Z'), DAY = 86400000;

/** What a promise comes to; one that waits for a write nobody expected fails instead of hanging. */
async function outcome(promise) {
  let ended = false;
  promise.then(() => { ended = true; }, () => { ended = true; });
  for (let i = 0; !ended; i++) {
    assert.ok(i < 2000, 'still waiting, for a write that was not expected');
    await new Promise(resolve => setImmediate(resolve));
  }
  return promise;
}

/**
 * A synced store over the real local copy, and a server that answers reads at once and writes when the
 * test says so. Time stands still unless the test moves it. `blocked`: localStorage throws;
 * 'full': it can be read but takes nothing new.
 */
function setup(t, { saved = {}, server: selection = saved, blocked = false } = {}) {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: START });
  t.after(() => t.mock.timers.reset());
  const storage = new Map(), waiting = [];
  if (Object.keys(saved).length) storage.set('healthos.appearance', JSON.stringify(saved));
  let writes = 0;
  const server = { selection, updated_at: '2031-03-01T00:00:00.000Z', down: false,
    /** Another device's choice, or a write that arrives. */
    store(value) { server.selection = value; server.updated_at = new Date(Date.now() + ++writes).toISOString(); } };
  const json = (value, status = 200) => new Response(JSON.stringify(value), { status });
  const record = () => json({ selection: server.selection, updated_at: server.updated_at });
  const guard = (action, writes = false) => (...args) => { if (blocked === true || (blocked && writes)) throw new DOMException('blocked', 'SecurityError'); return action(...args); };
  for (const [key, value] of Object.entries({
    localStorage: { getItem: guard(name => storage.get(name) ?? null), setItem: guard((name, item) => storage.set(name, item), true), removeItem: guard(name => storage.delete(name)) },
    fetch: (url, options) => new Promise((resolve, reject) => {
      if (server.down) { reject(new TypeError('offline')); return; }
      if (options.signal.aborted) { reject(options.signal.reason); return; }
      if (options.method !== 'PUT') {
        const reply = record();
        if (server.hold) { server.hold(() => resolve(reply)); server.hold = null; }
        else resolve(reply);
        return;
      }
      options.signal.addEventListener('abort', () => reject(options.signal.reason));
      const body = JSON.parse(options.body);
      waiting.push({
        body,
        arrive: () => server.store(body),
        accept: () => { server.store(body); resolve(record()); },
        answer: status => resolve(json({ detail: 'x' }, status)),
        drop: () => reject(new TypeError('offline')),
      });
    }),
  })) {
    const before = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true });
    t.after(() => { if (before) Object.defineProperty(globalThis, key, before); else delete globalThis[key]; });
  }
  const next = async () => {
    for (let i = 0; !waiting.length; i++) {
      assert.ok(i < 2000, 'a write was expected');
      await new Promise(resolve => setImmediate(resolve));
    }
    return waiting.shift();
  };
  /** The offline copy as the next load would find it. */
  const local = { get value() { return JSON.parse(storage.get('healthos.appearance') ?? '{}'); } };
  const store = createSyncedAppearanceStore({ local: createLocalAppearanceStore() });
  const kit = {
    store, local, next, server, storage,
    // Wait until fetch has the original snapshot, but do not deliver it until after the edit.
    async reading() {
      const started = new Promise(resolve => { server.hold = resolve; });
      const synced = store.sync();
      return { synced, release: await outcome(started) };
    },
    open: false, // Whether the last write may still arrive unseen.
    /** Saves a theme over the page's selection. → the selection to show */
    save(theme, before = saved, signal = new AbortController().signal) { return store.saveTheme(() => before, theme, signal, open => { kit.open = open; }); },
    /** Nothing is written any more, now or a day later. */
    async quiet() {
      for (let i = 0; i < 100; i++) {
        await new Promise(resolve => setImmediate(resolve));
        if (i === 50) t.mock.timers.tick(DAY);
      }
      assert.deepEqual(waiting.map(put => put.body), [], 'no further write');
    },
    pending: () => storage.get('healthos.appearance.pending') ?? null,
    reload: () => createSyncedAppearanceStore({ local: createLocalAppearanceStore() }),
  };
  return kit;
}

test('a theme reaches the local copy only once the server has it', async t => {
  const { local, next, pending, save, storage } = setup(t, { saved: { logo: 'dial' } });
  const done = save('kobalt');
  const put = await next();
  assert.deepEqual([put.body, local.value], [{ logo: 'dial', theme: 'kobalt' }, { logo: 'dial' }]);
  put.accept();
  assert.deepEqual(await outcome(done), { logo: 'dial', theme: 'kobalt' });
  assert.deepEqual([local.value, pending(), [...storage.keys()].filter(key => key.includes('theme'))], [{ logo: 'dial', theme: 'kobalt' }, null, []]);
});

test('a refused theme, or a server out of reach before it, is a plain no with nothing left behind', async t => {
  const kit = setup(t, { saved: { theme: 'baski' } });
  const refused = kit.save('kobalt');
  (await kit.next()).answer(422);
  assert.deepEqual([await outcome(refused), kit.open], [{ theme: 'baski' }, false]);
  kit.server.down = true;
  await assert.rejects(outcome(kit.save('kobalt')));
  await kit.quiet();
  assert.deepEqual([kit.local.value, kit.pending(), kit.open], [{ theme: 'baski' }, null, false]);
});

test('a theme waits for the write before it and also delivers what that one could not', async t => {
  for (const blocked of [false, true]) await t.test(blocked ? 'storage blocked' : 'storage', async t => {
    const { store, next, save, server } = setup(t, { server: {}, blocked });
    const first = store.setSelection({ logo: 'dial' });
    const done = save('kobalt', { logo: 'dial' });
    (await next()).drop();
    await outcome(first);
    (await next()).accept();
    assert.deepEqual(await outcome(done), { logo: 'dial', theme: 'kobalt' });
    assert.deepEqual(server.selection, { logo: 'dial', theme: 'kobalt' });
  });
});

test('a choice made while a theme is saved is sent with what the server then has, whatever came of the theme', async t => {
  for (const [end, theme] of [['accept', 'kobalt'], ['drop', 'fosfor']]) await t.test(end, async t => {
    const kit = setup(t, { saved: { theme: 'baski' } });
    const page = { theme: 'baski' };
    const done = kit.save('kobalt', page);
    const put = await kit.next();
    page.logo = 'dial';
    const later = kit.store.setSelection({ ...page });
    if (end === 'drop') kit.server.store({ theme: 'fosfor' }); // Chosen on another device.
    put[end]();
    assert.deepEqual(await outcome(done), { theme, logo: 'dial' });
    assert.deepEqual([kit.local.value, kit.pending()], [{ theme, logo: 'dial' }, '1']);
    const own = await kit.next();
    assert.deepEqual(own.body, { theme, logo: 'dial' });
    own.accept();
    await outcome(later);
    await kit.quiet();
    assert.equal(kit.pending(), null);
  });
});

test('the gallery and the try bar have the same words in both languages', () => {
  const shape = texts => Object.entries(texts).map(([key, value]) => `${key}:${typeof value}`).sort();
  assert.deepEqual(shape(storeTexts.en), shape(storeTexts.tr));
  for (const texts of Object.values(storeTexts))
    for (const value of Object.values(texts)) assert.match(typeof value === 'function' ? value('Nil') : value, /\S/);
});

/** Starts a save, lets the write arrive or not, and stops waiting for it. → the late write, and the selection to show */
async function giveUp(kit, theme, { arrives = false, before } = {}) {
  const cancel = new AbortController(), done = kit.save(theme, before, cancel.signal);
  const put = await kit.next();
  if (arrives) put.arrive();
  cancel.abort();
  return { put, selection: await outcome(done) };
}
/** Page, offline copy and server agree, and nothing was or will be written. */
async function agree(kit, selection, expected) {
  await kit.quiet();
  assert.deepEqual([selection, kit.local.value, kit.server.selection], [expected, expected, expected]);
}

test('after a cancel the page takes the whole selection the server holds and writes nothing', async t => {
  for (const [name, arrives, expected] of [
    ['the write had arrived', true, { theme: 'baski', logo: 'dial' }],
    ['it had not', false, { theme: 'fosfor', logo: 'dial' }], // Another device's choices, made after this page loaded.
  ]) await t.test(name, async t => {
    const kit = setup(t, { saved: { theme: 'kobalt' }, server: { theme: 'fosfor', logo: 'dial' } });
    const { put, selection } = await giveUp(kit, 'baski', { arrives });
    assert.deepEqual(put.body, { theme: 'baski', logo: 'dial' }, 'the write itself keeps the logo');
    await agree(kit, selection, expected);
    assert.deepEqual([kit.open, kit.pending(), [...kit.storage.keys()].filter(key => key.includes('theme'))], [true, null, []]);
  });
});

test('the same theme saved on another device after a cancel stays', async t => {
  const kit = setup(t, { saved: { theme: 'kobalt' } });
  const { selection } = await giveUp(kit, 'baski');
  await agree(kit, selection, { theme: 'kobalt' });
  kit.server.store({ theme: 'baski', umay: 'alt' });
  await agree(kit, await outcome(kit.store.sync()), { theme: 'baski', umay: 'alt' });
});

test('a first write that lands after a second Apply is shown at the next read, in this page or the next', async t => {
  for (const reload of [false, true]) await t.test(`reload=${reload}`, async t => {
    const kit = setup(t, { saved: { theme: 'kobalt' } });
    const { put } = await giveUp(kit, 'baski');
    const second = kit.save('fosfor');
    (await kit.next()).accept();
    await agree(kit, await outcome(second), { theme: 'fosfor' });
    put.arrive();
    await agree(kit, await outcome((reload ? kit.reload() : kit.store).sync()), { theme: 'baski' });
  });
});

test('a write that lands after its page was closed is what the next load shows', async t => {
  const kit = setup(t, { saved: { theme: 'kobalt' }, server: { theme: 'kobalt', logo: 'dial' } });
  kit.save('baski');
  (await kit.next()).arrive();
  await agree(kit, await outcome(kit.reload().sync()), { theme: 'baski', logo: 'dial' });
});

test('with storage blocked a cancelled theme is settled the same way', async t => {
  const kit = setup(t, { saved: { theme: 'kobalt', logo: 'dial' }, blocked: true });
  const { put, selection } = await giveUp(kit, 'baski');
  assert.deepEqual(selection, { theme: 'kobalt', logo: 'dial' });
  put.arrive();
  assert.deepEqual(await outcome(kit.store.sync()), { theme: 'baski', logo: 'dial' });
  await kit.quiet();
});

test('a theme given up while it waits for its turn is never sent', async t => {
  const { store, next, save, quiet, server } = setup(t);
  const slow = store.setSelection({ logo: 'dial' }), early = new AbortController();
  const never = save('fosfor', { logo: 'dial' }, early.signal);
  early.abort();
  (await next()).accept();
  await outcome(slow);
  await assert.rejects(outcome(never));
  await quiet();
  assert.deepEqual(server.selection, { logo: 'dial' });
});

test("a logo is saved beside the server's theme, not beside the one this page still knows", async t => {
  const known = { theme: 'kobalt', logo: 'yurt' };
  for (const [now, held] of [['removed since', {}], ['chosen elsewhere', { theme: 'pist' }], ['stored but not installed', { theme: 'kobalt' }]]) await t.test(now, async t => {
    const { store, next, quiet, server } = setup(t, { saved: known, server: { ...held, logo: 'yurt' } });
    const done = store.setSelection({ ...known, logo: 'dial' }), put = await next();
    assert.deepEqual(put.body, { ...held, logo: 'dial' });
    put.accept();
    await outcome(done);
    await quiet();
    assert.deepEqual(server.selection, { ...held, logo: 'dial' });
  });
  await t.test('a server without any record takes everything this browser has', async t => {
    const { store, next, server } = setup(t, { saved: known });
    server.updated_at = null;
    const done = store.setSelection({ ...known, logo: 'dial' }), put = await next();
    assert.deepEqual(put.body, { ...known, logo: 'dial' });
    put.accept();
    await outcome(done);
  });
});

test('a lost answer is looked up: stored, not stored, or not known', async t => {
  for (const lose of [put => put.drop(), put => put.answer(504)]) for (const [arrives, down] of [
    [true, false], [false, false], [true, true],
  ]) await t.test(`${lose} arrives=${arrives} down=${down}`, async t => {
    const kit = setup(t, { saved: { theme: 'kobalt' } });
    const done = kit.save('baski'), put = await kit.next();
    if (arrives) put.arrive();
    kit.server.down = down;
    lose(put);
    if (down) {
      await assert.rejects(outcome(done));
      assert.deepEqual([kit.local.value, kit.open], [{ theme: 'kobalt' }, true], 'the stored theme stays until the server can be read');
      kit.server.down = false;
    } else assert.deepEqual(await outcome(done), { theme: arrives ? 'baski' : 'kobalt' });
    await agree(kit, await outcome(kit.store.sync()), { theme: arrives ? 'baski' : 'kobalt' });
  });
});

test('a choice the server never got survives a cancelled theme and goes with the next read', async t => {
  const kit = setup(t, { saved: { theme: 'kobalt' } });
  const mine = { theme: 'kobalt', logo: 'dial' }, first = kit.store.setSelection(mine);
  (await kit.next()).drop();
  await outcome(first);
  kit.server.store({ theme: 'fosfor' });
  const { selection } = await giveUp(kit, 'baski', { before: mine });
  await kit.quiet();
  assert.deepEqual([selection, kit.local.value, kit.pending()], [{ theme: 'fosfor', logo: 'dial' }, { theme: 'fosfor', logo: 'dial' }, '1']);
  const synced = kit.reload().sync();
  const put = await kit.next();
  assert.deepEqual(put.body, { theme: 'fosfor', logo: 'dial' });
  put.accept();
  assert.deepEqual(await outcome(synced), { theme: 'fosfor', logo: 'dial' });
  await kit.quiet();
  assert.equal(kit.pending(), null);
});

test('a choice made while the server is being read is neither lost nor overwritten by the older one', async t => {
  const kit = setup(t, { saved: { logo: 'yurt' } });
  const { synced, release } = await kit.reading();
  const chosen = kit.store.setSelection({ logo: 'dial' });
  release();
  (await kit.next()).accept();
  assert.deepEqual(await outcome(synced), { logo: 'dial' });
  await outcome(chosen);
  await kit.quiet();
  assert.deepEqual([kit.server.selection, kit.local.value, kit.pending()], [{ logo: 'dial' }, { logo: 'dial' }, null]);
});

test('an unsent choice goes with the theme the server has, never with an older one of this page', async t => {
  for (const reload of [false, true]) await t.test(`lost Apply, reload=${reload}`, async t => {
    const kit = setup(t, { saved: { theme: 'kobalt' } });
    const lost = kit.save('baski'), put = await kit.next();
    put.arrive();
    kit.server.down = true;
    put.drop();
    await assert.rejects(outcome(lost));
    await outcome(kit.store.setSelection({ theme: 'kobalt', logo: 'dial' }));
    assert.equal(kit.pending(), '1');
    kit.server.down = false;
    const synced = (reload ? kit.reload() : kit.store).sync(), own = await kit.next();
    assert.deepEqual([await outcome(synced), own.body], [{ theme: 'baski', logo: 'dial' }, { theme: 'baski', logo: 'dial' }]);
    own.accept();
    await kit.quiet();
    assert.deepEqual([kit.server.selection, kit.local.value, kit.pending()], [{ theme: 'baski', logo: 'dial' }, { theme: 'baski', logo: 'dial' }, null]);
  });
  await t.test('a choice during the first read', async t => {
    const kit = setup(t, { saved: { theme: 'kobalt' }, server: { theme: 'fosfor' } });
    const { synced, release } = await kit.reading();
    const chosen = kit.store.setSelection({ theme: 'kobalt', logo: 'dial' });
    release();
    const own = await kit.next();
    assert.deepEqual([await outcome(synced), own.body], [{ theme: 'fosfor', logo: 'dial' }, { theme: 'fosfor', logo: 'dial' }]);
    own.accept();
    await outcome(chosen);
    await agree(kit, await outcome(synced), { theme: 'fosfor', logo: 'dial' });
  });
});

test('a server without a record takes nothing away when a theme is refused or lost', async t => {
  const saved = { theme: 'kobalt', logo: 'dial' };
  for (const lose of [put => put.answer(422), put => put.drop()]) await t.test(`${lose}`, async t => {
    const kit = setup(t, { saved, server: {} });
    kit.server.updated_at = null;
    const done = kit.save('baski');
    lose(await kit.next());
    assert.deepEqual(await outcome(done), saved);
    await kit.quiet();
    assert.deepEqual(kit.local.value, saved);
  });
});

test('with full storage an unsent choice still goes with the next theme or the next read', async t => {
  for (const next of ['theme', 'read']) await t.test(next, async t => {
    const kit = setup(t, { saved: { theme: 'kobalt', logo: 'yurt' }, blocked: 'full' });
    const mine = { theme: 'kobalt', logo: 'dial' }, first = kit.store.setSelection(mine);
    (await kit.next()).drop();
    await outcome(first);
    const expected = { theme: next === 'theme' ? 'baski' : 'kobalt', logo: 'dial' };
    const done = next === 'theme' ? kit.save('baski', mine) : kit.store.sync();
    const put = await kit.next();
    assert.deepEqual(put.body, expected);
    put.accept();
    assert.deepEqual(await outcome(done), expected);
    await kit.quiet();
    // Taken: from now on the server's selection counts again.
    kit.server.store({ theme: 'fosfor' });
    assert.deepEqual(await outcome(kit.store.sync()), { theme: 'fosfor' });
    await kit.quiet();
  });
});

test('a theme save in a stale tab includes a pending logo from another tab', async t => {
  const kit = setup(t, { saved: { logo: 'yurt' } });
  const other = kit.reload();
  kit.server.down = true;
  await other.setSelection({ logo: 'dial' });
  kit.server.down = false;
  const done = kit.save('kobalt');
  const put = await kit.next();
  const expected = { theme: 'kobalt', logo: 'dial' };
  assert.deepEqual(put.body, expected);
  put.accept();
  await agree(kit, await outcome(done), expected);
  assert.equal(kit.pending(), null);
});

test('a theme already on the wire cannot acknowledge a later offline edit in another tab', async t => {
  const kit = setup(t, { saved: { logo: 'yurt' } });
  const other = kit.reload();
  const done = kit.save('kobalt');
  const put = await kit.next();
  kit.server.down = true;
  await other.setSelection({ logo: 'dial' });
  kit.server.down = false;
  put.accept();
  const expected = { theme: 'kobalt', logo: 'dial' };
  assert.deepEqual([await outcome(done), kit.local.value, kit.pending()], [expected, expected, '1']);
  const synced = kit.reload().sync();
  const retry = await kit.next();
  assert.deepEqual(retry.body, expected);
  retry.accept();
  await agree(kit, await outcome(synced), expected);
  assert.equal(kit.pending(), null);
});

test('an earlier preset PUT cannot acknowledge a later offline logo from another tab before a theme save', async t => {
  const kit = setup(t, { saved: { logo: 'yurt' } });
  const other = kit.reload(), previous = { logo: 'yurt', background: 'warm-grain' };
  const writing = kit.store.setSelection(previous), put = await kit.next();
  assert.deepEqual(put.body, previous);
  kit.server.down = true;
  const edited = { ...previous, logo: 'dial' };
  await other.setSelection(edited);
  kit.server.down = false;
  put.accept();
  await outcome(writing);
  assert.deepEqual([kit.local.value, kit.pending()], [edited, '1']);
  const done = kit.save('kobalt', previous), theme = await kit.next();
  const expected = { ...edited, theme: 'kobalt' };
  assert.deepEqual(theme.body, expected);
  theme.accept();
  await agree(kit, await outcome(done), expected);
  assert.equal(kit.pending(), null);
});

test('a choice in a stale tab keeps what another tab chose, sent or not', async t => {
  for (const down of [true, false]) await t.test(down ? 'chosen offline' : 'chosen online', async t => {
    const kit = setup(t, { saved: { logo: 'yurt', theme: 'baski' } }), other = kit.reload();
    kit.server.down = down;
    const first = other.setSelection({ logo: 'dial' });
    if (!down) (await kit.next()).accept();
    await outcome(first);
    const second = kit.store.setSelection({ umay: 'alt' }); // This page still shows the old logo.
    const expected = { logo: 'dial', umay: 'alt', theme: 'baski' };
    assert.deepEqual(kit.local.value, expected, 'the offline copy has both at once');
    if (down) {
      await outcome(second);
      assert.equal(kit.pending(), '1');
      kit.server.down = false;
    }
    const synced = down ? kit.reload().sync() : second, put = await kit.next();
    assert.deepEqual(put.body, expected);
    put.accept();
    await outcome(synced);
    await kit.quiet();
    assert.deepEqual([kit.server.selection, kit.local.value, kit.pending()], [expected, expected, null]);
  });
});

test('with full storage the choices of one page still go together', async t => {
  const kit = setup(t, { saved: { logo: 'yurt' }, blocked: 'full' });
  kit.server.down = true;
  await outcome(kit.store.setSelection({ logo: 'dial' }));
  kit.server.down = false;
  const done = kit.store.setSelection({ umay: 'alt' }), put = await kit.next();
  assert.deepEqual(put.body, { logo: 'dial', umay: 'alt' });
  put.accept();
  await outcome(done);
});
