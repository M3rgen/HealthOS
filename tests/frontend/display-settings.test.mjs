// The settings panel's wiring of the display preferences: when a stored figure-animation choice
// governs the viewer, and which answers may not touch a choice made here. Synthetic data only.
import test from 'node:test';
import assert from 'node:assert/strict';
import { setupDisplaySettings } from '../../frontend/src/display-settings.js';
import { state } from '../../frontend/src/state.js';

const answer = preferences => ({ schema_version: 1, preferences, updated_at: '2026-11-01T08:00:00Z' });
const settle = () => new Promise(resolve => { setImmediate(resolve); });

/** The panel over a fake page and server. Every GET waits in `gets` until the test answers it. */
function environment(t, local = {}) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const items = new Map(Object.entries(local));
  const control = extra => ({
    listeners: {}, addEventListener(type, callback) { this.listeners[type] = callback; }, ...extra,
  });
  const zone = control({ value: 'auto', options: ['auto', 'Europe/Istanbul', 'UTC'].map(value => ({ value })), querySelector: () => ({}) });
  const notes = ['note'];
  const note = { get textContent() { return notes.at(-1); }, set textContent(text) { notes.push(text); } };
  const elements = { timezone: zone, 'model-motion': control({ checked: false }), 'display-preferences-note': note };
  const gets = [], puts = [], moves = [], zones = [], page = {}, held = [];
  const json = body => new Response(JSON.stringify(body), { headers: { 'content-type': 'application/json' } });
  const values = {
    document: { getElementById: id => elements[id] },
    addEventListener: (type, callback) => { page[type] = callback; },
    localStorage: {
      getItem: key => items.get(key) ?? null, setItem: (key, value) => items.set(key, value), removeItem: key => items.delete(key),
    },
    fetch: (url, options = {}) => {
      if (options.method !== 'PUT') return new Promise((resolve, reject) => { gets.push({ answer: body => resolve(json(body)), fail: () => reject(new TypeError('offline')) }); });
      puts.push(JSON.parse(options.body).preferences);
      const reply = json(answer(puts.at(-1)));
      return env.slow ? new Promise(resolve => { held.push(() => resolve(reply)); }) : Promise.resolve(reply);
    },
  };
  for (const [key, value] of Object.entries(values)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true });
    t.after(() => (previous ? Object.defineProperty(globalThis, key, previous) : delete globalThis[key]));
  }
  const settings = setupDisplaySettings({
    onZoneChanged: () => zones.push(state.zoneChoice),
    onMotionChanged: () => moves.push(settings.animates()),
  });
  const env = {
    page, notes,
    /** While true a PUT reaches the server but its answer waits for finishPut(). */
    slow: false,
    async finishPut() { held.shift()(); await settle(); },
    /** The first load is over: the server has answered once and the first dashboard is shown. */
    async confirm(preferences) {
      settings.sync();
      gets.shift().answer(answer(preferences));
      await settle();
      await settings.applyZone();
      zones.length = moves.length = 0;
    },
    settings, items, gets, puts, moves, zones,
    choose(motion) { elements['model-motion'].checked = motion; elements['model-motion'].listeners.change(); },
    chooseZone(value) { zone.value = value; return zone.listeners.change(); },
    get checked() { return elements['model-motion'].checked; },
  };
  return env;
}

test('the stored animation choice governs the viewer while the first dashboard is still loading', async t => {
  const env = environment(t);
  env.settings.sync(); // main.js calls applyZone() only after the first dashboard answer.
  env.gets[0].answer(answer({ motion: false, timezone: 'UTC' }));
  await settle();
  assert.equal(env.settings.animates(), false);
  assert.equal(env.checked, false);
  assert.ok(!env.moves.includes(true), 'the figure never moved');
  assert.deepEqual(env.zones, [], 'the zone still waits: it would fetch the data again');
  await env.settings.applyZone();
  assert.deepEqual(env.zones, ['UTC']);
});

test('an answer asked for before a local choice does not turn the animation back on', async t => {
  const env = environment(t, { 'healthos.motion': 'true' });
  await env.confirm({ motion: true });
  env.settings.sync();
  env.choose(false);
  await settle();
  assert.deepEqual(env.puts, [], 'the choice waits for the record it is merged into');
  env.gets[0].answer(answer({ motion: true, timezone: 'UTC' }));
  await settle();
  assert.deepEqual(env.puts, [{ timezone: 'UTC', motion: false }]);
  assert.equal(env.items.has('healthos.display.pending'), false);
  assert.equal(env.settings.animates(), false);
  assert.equal(env.checked, false);
  assert.equal(env.items.get('healthos.motion'), 'false', 'the offline copy keeps the choice too');
  assert.deepEqual(env.zones, ['UTC'], 'the zone that came with it is shown');
});

test('an answer asked for while a choice was still being sent does not undo it', async t => {
  const env = environment(t, { 'healthos.motion': 'true' });
  await env.confirm({ motion: true });
  env.slow = true;
  env.choose(false);
  env.gets.shift().answer(answer({ motion: true }));
  await settle();
  env.settings.sync();
  await settle();
  assert.deepEqual([env.puts.length, env.gets.length], [1, 0], 'the question waits for the send');
  await env.finishPut();
  assert.equal(env.items.has('healthos.display.pending'), false);
  assert.equal(env.notes.at(-1), 'note', 'saved, whatever the poll will answer');
  env.gets[0].answer(answer({ motion: false }));
  await settle();
  assert.equal(env.settings.animates(), false);
  assert.equal(env.items.get('healthos.motion'), 'false');
  assert.deepEqual([env.puts.length, env.notes.length, env.notes.at(-1)], [1, 3, 'note'], 'the note is written once per change of text');
});

test('the animation switched off, on and off during one slow send ends with the saved note', async t => {
  for (const reply of [get => get.answer(answer({ motion: false })), get => get.fail()]) {
    await t.test('reply', async sub => {
      const env = environment(sub, { 'healthos.motion': 'true' });
      await env.confirm({ motion: true });
      env.slow = true;
      env.choose(false);
      env.gets.shift().answer(answer({ motion: true }));
      await settle();
      env.choose(true);
      env.choose(false);
      await env.finishPut();
      reply(env.gets.shift());
      await settle();
      assert.deepEqual(env.puts, [{ motion: false }]);
      assert.equal(env.settings.animates(), false);
      assert.equal(env.notes.at(-1), 'note');
    });
  }
});

test("an offline change another tab has sent takes this tab's offline note away", async t => {
  const env = environment(t, { 'healthos.motion': 'true' });
  await env.confirm({ motion: true });
  env.choose(false);
  env.gets.shift().fail();
  await settle();
  const offline = env.notes.at(-1);
  assert.notEqual(offline, 'note');
  env.items.delete('healthos.display.pending'); // The other tab's send went through.
  env.settings.sync();
  env.gets.shift().answer(answer({ motion: false }));
  await settle();
  assert.deepEqual(env.puts, []);
  assert.equal(env.notes.at(-1), 'note');
  const written = env.notes.length;
  env.settings.sync();
  env.gets.shift().answer(answer({ motion: false }));
  await settle();
  assert.equal(env.notes.length, written, 'a poll that changes nothing leaves the live region alone');
});

test('a choice made between the answer and the first dashboard stands; the other preference is kept', async t => {
  const env = environment(t);
  env.settings.sync();
  env.gets[0].answer(answer({ motion: true, timezone: 'UTC' }));
  await settle();
  env.choose(false);
  env.gets[1].answer(answer({ motion: true, timezone: 'UTC' }));
  await settle();
  assert.deepEqual(env.puts, [{ timezone: 'UTC', motion: false }], 'the arrived zone is not replaced by this browser\'s');
  await env.settings.applyZone();
  assert.equal(env.settings.animates(), false);
  assert.deepEqual(env.zones, ['UTC']);

  env.settings.sync();
  env.gets[2].answer(answer({ motion: false, timezone: 'Europe/Istanbul' }));
  await settle();
  await env.chooseZone('auto');
  await env.settings.applyZone();
  assert.deepEqual(env.zones, ['UTC', 'auto'], 'a zone chosen here is not replaced by the older answer');
});

for (const motion of [true, false]) test(`this browser's copy (${motion}) applies at once, without an answer`, t => {
  const env = environment(t, { 'healthos.motion': String(motion) });
  env.settings.sync();
  assert.equal(env.settings.animates(), motion);
  t.mock.timers.tick(60_000);
  assert.equal(env.settings.animates(), motion);
  assert.deepEqual(env.moves, [], 'nothing was waiting');
});

test('with nothing known the figure is still until the wait ends; a late answer still applies', async t => {
  const env = environment(t);
  env.settings.sync();
  assert.equal(env.settings.animates(), false);
  assert.equal(env.checked, true, 'the switch shows the default');
  t.mock.timers.tick(2999);
  assert.equal(env.settings.animates(), false);
  t.mock.timers.tick(1);
  assert.equal(env.settings.animates(), true);
  env.gets[0].answer(answer({ motion: false }));
  await settle();
  assert.equal(env.settings.animates(), false);
  assert.deepEqual(env.moves, [true, false]);
});

test('with nothing known a failed request or an unset server ends the wait with the default', async t => {
  for (const reply of [get => get.fail(), get => get.answer({ schema_version: 1, preferences: {}, updated_at: null })]) {
    await t.test('reply', async sub => {
      const env = environment(sub);
      env.settings.sync();
      reply(env.gets[0]);
      await settle();
      assert.equal(env.settings.animates(), true);
      assert.deepEqual(env.puts, [], 'the default is not stored as a choice');
    });
  }
});

test('a choice made here ends the wait at once', async t => {
  const env = environment(t);
  env.settings.sync();
  env.choose(false);
  assert.equal(env.settings.animates(), false);
  t.mock.timers.tick(3000);
  assert.equal(env.settings.animates(), false);
  env.choose(true);
  assert.equal(env.settings.animates(), true);
});

// Before the first answer. The server replaces the whole record, so a choice waits for that answer
// and goes back with it; a field nobody changed is never sent as a default.
test('a time zone chosen before the first answer keeps the stored "off"', async t => {
  const env = environment(t);
  env.settings.sync();
  env.chooseZone('UTC');
  assert.deepEqual(env.zones, ['UTC'], 'it applies here at once');
  await settle();
  assert.deepEqual(env.puts, [], 'nothing is sent yet');
  env.gets[0].answer(answer({ motion: false, timezone: 'Europe/Istanbul' }));
  await settle();
  await env.settings.applyZone();
  assert.deepEqual(env.puts, [{ timezone: 'UTC', motion: false }]);
  assert.equal(env.settings.animates(), false);
  assert.ok(!env.moves.includes(true), 'the figure never moved');
  assert.equal(env.items.get('healthos.motion'), 'false');
  assert.deepEqual(env.zones, ['UTC'], 'the older zone is not shown again');
  assert.equal(env.items.has('healthos.display.pending'), false);
});

test('an animation switched before the first answer keeps the stored time zone', async t => {
  const env = environment(t);
  env.settings.sync();
  env.choose(false);
  assert.equal(env.settings.animates(), false);
  env.gets[0].answer(answer({ motion: true, timezone: 'UTC' }));
  await settle();
  await env.settings.applyZone();
  assert.deepEqual(env.puts, [{ timezone: 'UTC', motion: false }]);
  assert.equal(env.settings.animates(), false);
  assert.deepEqual(env.zones, ['UTC']);
});

test('a copy kept here but not changed gives way to the first answer', async t => {
  const env = environment(t, { 'healthos.motion': 'true', 'healthos.timezone.v2': 'UTC' });
  env.settings.sync();
  env.chooseZone('Europe/Istanbul');
  env.gets[0].answer(answer({ motion: false, timezone: 'UTC' }));
  await settle();
  assert.deepEqual(env.puts, [{ timezone: 'Europe/Istanbul', motion: false }]);
  assert.equal(env.settings.animates(), false);
});

test('two quick choices before the first answer are sent once, together', async t => {
  const env = environment(t);
  env.settings.sync();
  env.chooseZone('UTC');
  env.chooseZone('Europe/Istanbul');
  env.choose(false);
  assert.equal(env.gets.length, 1, 'they share the request already made');
  env.gets[0].answer(answer({ motion: true, timezone: 'auto' }));
  await settle();
  await env.settings.applyZone();
  assert.deepEqual(env.puts, [{ timezone: 'Europe/Istanbul', motion: false }]);
  assert.equal(env.settings.animates(), false);
  assert.deepEqual(env.zones, ['UTC', 'Europe/Istanbul']);
});

test('while the first request fails a choice applies here and waits; the next answer completes it', async t => {
  const env = environment(t);
  env.settings.sync();
  env.chooseZone('UTC');
  env.gets[0].fail();
  await settle();
  assert.deepEqual(env.puts, [], 'an unknown animation preference is not sent, as a default or as unset');
  assert.equal(env.items.get('healthos.display.pending'), 'timezone');
  assert.equal(env.items.has('healthos.motion'), false, 'the default is not kept as a choice');
  assert.equal(env.settings.animates(), true, 'the default applies on screen');

  // The next load knows which field was changed; so would the next poll of this one.
  env.settings.sync();
  env.gets[1].answer(answer({ motion: false, timezone: 'Europe/Istanbul' }));
  await settle();
  assert.deepEqual(env.puts, [{ timezone: 'UTC', motion: false }]);
  assert.equal(env.settings.animates(), false);
  assert.equal(env.items.has('healthos.display.pending'), false);
});

// After the first answer: every send is merged into the record the server holds by then.
test('a time zone changed offline and an animation switched off elsewhere both survive the reconnect', async t => {
  const env = environment(t);
  await env.confirm({ motion: true, timezone: 'auto' });
  env.chooseZone('UTC');
  env.gets.shift().fail();
  await settle();
  assert.deepEqual(env.puts, []);
  env.page.online();
  env.gets.shift().answer(answer({ motion: false, timezone: 'auto' }));
  await settle();
  assert.deepEqual(env.puts, [{ timezone: 'UTC', motion: false }]);
  assert.equal(env.settings.animates(), false);
  assert.deepEqual(env.zones, ['UTC'], 'the older zone is not shown again');
  assert.equal(env.items.has('healthos.display.pending'), false);
});

test("another tab's change is shown here, and an animation choice made here does not carry the old zone", async t => {
  const env = environment(t);
  await env.confirm({ motion: true, timezone: 'auto' });
  env.items.set('healthos.timezone.v2', 'UTC');
  env.items.set('healthos.motion', 'false');
  env.page.storage();
  assert.deepEqual(env.zones, ['UTC']);
  assert.equal(env.checked, false);
  assert.deepEqual([env.gets.length, env.puts.length], [0, 0], 'the other tab sends it');
  env.choose(true);
  env.gets.shift().answer(answer({ motion: false, timezone: 'UTC' }));
  await settle();
  assert.deepEqual(env.puts, [{ timezone: 'UTC', motion: true }]);
});

test('a storage event without a stored choice does not end the wait for the animation preference', t => {
  const env = environment(t);
  env.settings.sync();
  env.page.storage();
  assert.equal(env.settings.animates(), false);
  assert.deepEqual([env.moves, env.zones], [[], []]);
});
