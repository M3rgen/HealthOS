import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import { state } from '../../frontend/src/state.js';
import { setPageStatus } from '../../frontend/src/page-status.js';
import { tr as reviewText } from '../../frontend/src/i18n/body-review.js';
import { tr as trendText } from '../../frontend/src/i18n/trend-card.js';

const hooks = registerHooks({
  load(url, context, next) {
    if (url.endsWith('.css')) return { format: 'module', source: '', shortCircuit: true };
    return next(url, context);
  },
});
const { openReview, syncReview } = await import('../../frontend/src/body-review.js');
const { setupFigureRegions } = await import('../../frontend/src/figure-regions.js');
const { createTrendView } = await import('../../frontend/src/trend-view.js');
hooks.deregister();

// Only the controller boundary is simulated. The actual views, request handling and
// date logic run here. The browser suite owns layout, focus, CSS and pointer geometry.
function screen(t) {
  const elements = [], nodes = new Map();
  function element() {
    const node = {
      dataset: {}, attributes: {}, handlers: {}, hidden: false, style: { setProperty() {} },
      setAttribute(name, value) { this.attributes[name] = value; },
      removeAttribute(name) { delete this.attributes[name]; },
      getAttribute(name) { return this.attributes[name] ?? null; },
      addEventListener(name, fn) { this.handlers[name] = fn; },
      toggleAttribute() {}, append() {}, prepend() {}, after() {}, remove() {}, contains: () => false,
      querySelector: find, replaceChildren(...items) { this.children = items; this.textContent = items.join(''); },
    };
    elements.push(node);
    return node;
  }
  function find(id) {
    if (id === 'dialog[open]') return null;
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  }
  class Observer { observe() {} disconnect() {} }
  const globals = {
    document: { createElement: element, createElementNS: element, querySelector: find, getElementById: find, addEventListener() {} },
    window: { addEventListener() {} }, MutationObserver: Observer, ResizeObserver: Observer,
    matchMedia: () => ({ matches: true }), getComputedStyle: () => ({ fontSize: '14px' }),
  };
  for (const [key, value] of Object.entries(globals)) {
    const old = Object.getOwnPropertyDescriptor(globalThis, key);
    t.after(() => { if (old) Object.defineProperty(globalThis, key, old); else delete globalThis[key]; });
    globalThis[key] = value;
  }
  return { elements, find, element };
}

test('failed dashboard read hides the old heart value, including hover, until recovery', t => {
  const { elements } = screen(t), lights = [];
  const regions = setupFigureRegions({ setLight: light => lights.push(light) });
  const tag = elements.find(node => node.className === 'region-tag');
  const hover = () => elements.find(node => node.className === 'region-zone' && node.dataset.region === 'heart')
    .handlers.pointermove({ pointerType: 'mouse' });
  regions.update({ days: [{ resting_bpm: 50 }] });
  hover();
  assert.equal(tag.hidden, false);
  assert.equal(lights.at(-1).value, 50);
  setPageStatus('overview', { loadFailed: true });
  assert.equal(tag.hidden, true);
  hover();
  assert.equal(lights.at(-1), null);
  setPageStatus('overview', { loadFailed: false });
  regions.update({ days: [{ resting_bpm: 60 }] });
  assert.equal(tag.hidden, false);
  assert.equal(lights.at(-1).value, 60);
});

test('a failed read of the same day keeps its value; another day, time zone or midnight takes it away', t => {
  const { elements } = screen(t), lights = [], before = { zone: state.zone, selectedDate: state.selectedDate };
  t.after(() => { Object.assign(state, before); setPageStatus('overview', { loadFailed: false }); });
  t.mock.timers.enable({ apis: ['Date'], now: new Date('2031-05-06T12:00:00Z') });
  Object.assign(state, { zone: 'UTC', selectedDate: null });
  const regions = setupFigureRegions({ setLight: light => lights.push(light) });
  const tag = elements.find(node => node.className === 'region-tag');
  regions.update({ end_date: '2031-05-06', timezone: 'UTC', days: [{ date: '2031-05-06', resting_bpm: 60 }] });
  elements.find(node => node.className === 'region-zone' && node.dataset.region === 'heart').handlers.pointermove({ pointerType: 'mouse' });
  /** One failed refresh under a changed page. → whether the value is still beside the figure */
  const shownAfter = change => {
    Object.assign(state, { zone: 'UTC', selectedDate: null }, change);
    setPageStatus('overview', { loadFailed: true });
    assert.equal(tag.hidden, lights.at(-1) === null, 'the light and its value go together');
    return !tag.hidden;
  };
  assert.equal(shownAfter({}), true, 'an ordinary outage');
  assert.equal(shownAfter({ selectedDate: '2031-05-04' }), false, 'another day was chosen');
  assert.equal(shownAfter({}), true, 'back on the day that is shown');
  assert.equal(shownAfter({ zone: 'Asia/Tokyo' }), false, 'the same date in another time zone is another day');
  t.mock.timers.setTime(new Date('2031-05-07T00:01:00Z').getTime());
  assert.equal(shownAfter({}), false, 'today has become yesterday');
  assert.equal(shownAfter({ selectedDate: '2031-05-06' }), true, 'yesterday, chosen in the calendar');
});

test('after midnight a failed review renewal never calls the retained last day today', async t => {
  const { find } = screen(t);
  t.mock.timers.enable({ apis: ['Date'], now: new Date('2024-01-01T23:59:00Z') });
  const series = { points: [], before: null, unreadable: [], truncated: false };
  let fail = false;
  const request = async () => {
    if (fail) throw new Error('offline');
    return { metrics: { height: series, muscle: series, body_fat: series,
      weight: { ...series, points: [{ measured_at: '2024-01-01T01:00:00Z', value: 50 }] } } };
  };
  state.zone = 'UTC';
  openReview({ body: { setReview() {} }, request });
  await new Promise(resolve => setImmediate(resolve));
  const last = find('[data-act="last"]');
  assert.equal(last.textContent, reviewText.today);
  const oldDate = find('.review-day strong').textContent;
  fail = true;
  t.mock.timers.tick(120000);
  await syncReview();
  assert.equal(last.textContent, reviewText.last);
  assert.equal(find('.review-day strong').textContent, oldDate);
  fail = false;
  await syncReview();
  assert.equal(last.textContent, reviewText.today);
});

test('a reader outage is distinct from an empty period in the trend and slider', async t => {
  const { element } = screen(t);
  const parts = { plot: element(), tip: element(), status: element(), compare: element(), periods: [] };
  Object.assign(parts.plot, { clientWidth: 450, clientHeight: 240 });
  const unavailable = [{ plugin_id: 'sample', reason: 'timeout' }];
  const day = { date: '2024-01-01' };
  let readers = unavailable, incomplete;
  t.mock.method(globalThis, 'fetch', async () => Response.json({ days: [day], timezone: 'UTC', unavailable_readers: readers }));
  const trend = createTrendView(parts, { onSteps() {}, onStatus: value => { incomplete = value.incomplete; } });
  const refresh = () => trend.follow({ end_date: day.date, timezone: 'UTC', days: [] }, false);
  refresh();
  await trend.show('heart');
  assert.notEqual(parts.status.textContent, trendText.empty);
  assert.equal(parts.status.textContent, trendText.unread);
  assert.ok(parts.plot.getAttribute('aria-valuetext').includes(trendText.unread));
  assert.equal(incomplete, true);
  readers = [];
  refresh();
  await trend.show('heart');
  assert.equal(parts.status.textContent, trendText.empty);
  assert.ok(parts.plot.getAttribute('aria-valuetext').includes(trendText.noRecord));
  assert.equal(incomplete, false);
  trend.stop();
});

test('an outage in the previous window preserves readings and warns only when compared', async () => {
  const { createTrendData } = await import('../../frontend/src/trend-data.js');
  const end = '2024-06-30', zone = 'UTC';
  const data = createTrendData({ request: async url => {
    const date = new URLSearchParams(url.split('?')[1]).get('end_date');
    return { timezone: zone, days: [{ date, steps: 100 }],
      unavailable_readers: date === end ? [] : [{ plugin_id: 'sample', reason: 'unavailable' }] };
  } });
  const monthly = await data.load({ end, zone }, 30, true);
  assert.equal(monthly.incomplete, true);
  assert.equal(monthly.days.at(-1).steps, 100);
  assert.equal(monthly.previous.at(-1).steps, 100);
  assert.equal((await data.load({ end, zone }, 30, false)).incomplete, false);
});
