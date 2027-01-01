// The 60-day review and midnight (body-review.js): the button to the last day says "today" only while
// that day is today, also when the day changes between the question and its answer.
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import { tr as text } from '../../frontend/src/i18n/body-review.js';
import { state } from '../../frontend/src/state.js';

const hooks = registerHooks({
  load(url, context, next) {
    if (url.endsWith('.css')) return { format: 'module', source: '', shortCircuit: true };
    return next(url, context);
  },
});
const { openReview, syncReview } = await import('../../frontend/src/body-review.js');
hooks.deregister();

/** A page that answers for every element the review asks for. */
function page(t) {
  const nodes = new Map();
  const element = () => ({
    dataset: {}, handlers: {}, hidden: false, style: { setProperty() {} },
    setAttribute() {}, removeAttribute() {}, getAttribute: () => null, toggleAttribute() {},
    addEventListener() {}, append() {}, prepend() {}, after() {}, remove() {}, focus() {}, contains: () => false,
    querySelector: find, replaceChildren(...items) { this.textContent = items.join(''); },
  });
  function find(id) {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  }
  const values = {
    document: { createElement: element, querySelector: find, getElementById: find, addEventListener() {}, hasFocus: () => true },
    window: { addEventListener() {} }, MutationObserver: class { observe() {} disconnect() {} }, matchMedia: () => ({ matches: true }), cancelAnimationFrame() {},
  };
  for (const [key, value] of Object.entries(values)) {
    const before = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
    t.after(() => { if (before) Object.defineProperty(globalThis, key, before); else delete globalThis[key]; });
  }
  return find;
}
const later = () => new Promise(resolve => setImmediate(resolve));

test('an answer that arrives after midnight never calls the last day of its question today', async t => {
  const find = page(t), zone = state.zone;
  t.after(() => { state.zone = zone; });
  t.mock.timers.enable({ apis: ['Date'], now: new Date('2031-05-10T23:59:00Z') });
  state.zone = 'UTC';
  const series = { points: [], before: null, unreadable: [], truncated: false };
  const answer = { metrics: { height: series, muscle: series, body_fat: series,
    weight: { ...series, points: [{ measured_at: '2031-05-09T08:00:00Z', value: 60 }] } } };
  const waiting = [];
  openReview({ body: { setReview() {}, follow: () => true }, request: url => new Promise(resolve => { waiting.push({ url, answer: () => resolve(answer) }); }) });
  assert.equal(waiting.length, 1);
  assert.match(waiting[0].url, /end_date=2031-05-10/);
  t.mock.timers.tick(120000);
  waiting[0].answer();
  await later();
  const last = find('[data-act="last"]');
  assert.equal(last.textContent, text.last);
  // The next refresh of the page asks for the new day: its last one is today again.
  const synced = syncReview();
  assert.match(waiting[1].url, /end_date=2031-05-11/);
  waiting[1].answer();
  await synced;
  assert.equal(last.textContent, text.today);
});
