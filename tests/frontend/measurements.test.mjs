import assert from 'node:assert/strict';
import { test } from 'node:test';
import { setupMeasurements } from '../../frontend/src/measurements.js';
import { state } from '../../frontend/src/state.js';

test('a measurement uses the displayed zone through a retry, then the next dialog adopts the new zone', async t => {
  const elements = new Map(), posts = [];
  const previous = globalThis.document, initialZone = state.zone;
  t.after(() => { globalThis.document = previous; state.zone = initialZone; });
  const $ = id => {
    if (!elements.has(id)) elements.set(id, {
      handlers: {}, addEventListener(name, fn) { this.handlers[name] = fn; },
      emit(name) { return this.handlers[name]({ preventDefault() {} }); },
      showModal() { this.open = true; }, close() { this.open = false; },
      reset() {}, querySelectorAll: () => [], setAttribute() {}, removeAttribute() {},
    });
    return elements.get(id);
  };
  globalThis.document = { getElementById: $, querySelector: () => null };
  state.zone = 'UTC';
  setupMeasurements({
    getProfile: () => ({}), notice() {}, onSaved: async () => {},
    request: async (url, options) => {
      posts.push(JSON.parse(options.body));
      if (posts.length === 1) throw new Error('Try again');
    },
  });
  const enter = () => {
    $('add-measurement').emit('click');
    $('measurement-date').value = '2024-01-01T01:00';
    $('measurement-value').value = '100';
  };
  enter();
  state.zone = 'Asia/Tokyo';
  assert.match($('input-timezone').textContent, /UTC/);
  await $('measurement-form').emit('submit');
  assert.equal($('measurement-dialog').open, true);
  await $('measurement-form').emit('submit');
  assert.equal($('measurement-dialog').open, false);
  assert.deepEqual(posts.map(p => p.measured_at), ['2024-01-01T01:00:00.000Z', '2024-01-01T01:00:00.000Z']);
  enter();
  assert.match($('input-timezone').textContent, /Asia\/Tokyo/);
  await $('measurement-form').emit('submit');
  assert.equal(posts[2].measured_at, '2023-12-31T16:00:00.000Z');
});
