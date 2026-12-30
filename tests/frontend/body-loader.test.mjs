import test from 'node:test';
import assert from 'node:assert/strict';
import { setupBodyLoader } from '../../frontend/src/body-loader.js';

function environment(t, { observer = true, narrow = false, load } = {}) {
  const globals = ['document', 'window', 'matchMedia', 'IntersectionObserver', 'MutationObserver', 'requestAnimationFrame', 'cancelAnimationFrame', 'setTimeout', 'clearTimeout'];
  const saved = globals.map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
  t.after(() => saved.forEach(([key, descriptor]) => {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else delete globalThis[key];
  }));
  const events = () => ({
    listeners: new Map(),
    addEventListener(type, callback) { this.listeners.set(type, callback); },
    removeEventListener(type) { this.listeners.delete(type); },
    emit(type) { this.listeners.get(type)?.(); },
  });
  const doc = { ...events(), hidden: false };
  const win = events(), reduced = { ...events(), matches: false };
  const frames = new Map(), timers = new Map();
  let serial = 0, notify, connected = false, calls = 0, enabled = true, visible = true, covered = false;
  const overview = {};
  const container = {
    dataset: {}, closest: selector => selector === '#overview' ? overview : null,
    checkVisibility: ({ visibilityProperty = false } = {}) => visible && !(visibilityProperty && covered),
  };
  let contentsChanged = null;
  const applied = { metrics: [], motion: [], figures: [], viewing: [], disposed: 0 };
  const created = [];
  const createBody = (...args) => {
    const [element, motion, figure] = args;
    created.push(...args);
    assert.equal(element, container);
    calls++;
    applied.motion.push(motion);
    applied.figures.push(`create:${figure}`);
    return {
      setBodyMetrics: value => applied.metrics.push(value),
      setViewing: value => applied.viewing.push(value),
      follow: () => true,
      setMotion: value => applied.motion.push(value),
      setFigure: value => applied.figures.push(value),
      dispose: () => applied.disposed++,
    };
  };
  let imports = 0;
  const values = {
    document: doc, window: win, matchMedia: query => query.includes('max-width') ? { matches: narrow } : reduced,
    requestAnimationFrame(callback) { frames.set(++serial, callback); return serial; },
    cancelAnimationFrame(id) { frames.delete(id); },
    setTimeout(callback, ms) { timers.set(++serial, { callback, ms }); return serial; },
    clearTimeout(id) { timers.delete(id); },
    IntersectionObserver: observer ? class {
      constructor(callback) { notify = callback; }
      observe(element) { assert.equal(element, container); connected = true; }
      disconnect() { connected = false; }
    } : undefined,
    MutationObserver: class {
      constructor(callback) { this.callback = callback; }
      observe(element) { assert.equal(element, overview); contentsChanged = this.callback; }
      disconnect() { contentsChanged = null; }
    },
  };
  Object.entries(values).forEach(([key, value]) => Object.defineProperty(globalThis, key, { value, configurable: true, writable: true }));
  const controller = setupBodyLoader(container, {
    getMotion: () => enabled,
    load: () => { imports++; return load ? load(createBody) : Promise.resolve({ createBody }); },
  });
  const tick = () => {
    const pending = [...frames.values()]; frames.clear(); pending.forEach(callback => callback());
  };
  return {
    controller, container, doc, win, reduced, applied, created, frames, timers, tick,
    painted() { tick(); tick(); },
    intersect(value = true) { notify?.([{ isIntersecting: value }]); },
    fallback() { const pending = [...timers.values()]; timers.clear(); pending.forEach(({ callback }) => callback()); },
    setMotion(value) { enabled = value; controller.updateMotion(); },
    setVisible(value) { visible = value; controller.updateMotion(); },
    setCovered(value) { covered = value; },
    get contentsChanged() { return contentsChanged; },
    get notify() { return notify; },
    get imports() { return imports; }, get calls() { return calls; }, get connected() { return connected; },
  };
}
const flush = () => Promise.resolve();

for (const observer of [true, false]) test(`narrow hidden figure waits, then loads once (observer: ${observer})`, async t => {
  const env = environment(t, { narrow: true, observer });
  env.setVisible(false); env.painted(); env.intersect(); env.fallback();
  assert.equal(env.imports, 0, 'neither a stale intersection nor the timer loads a hidden card');
  env.setVisible(true);
  assert.equal(env.imports, 0);
  env.intersect(); env.fallback(); await flush();
  assert.equal(env.calls, 1);
  env.intersect(); env.fallback();
  assert.equal(env.imports, 1);
});

test('a phone figure under a card that hides it is not fetched until the card is gone', async t => {
  const env = environment(t, { narrow: true });
  env.setCovered(true); env.painted(); env.intersect(); env.fallback();
  assert.equal(env.imports, 0);
  env.setCovered(false); env.fallback(); await flush();
  assert.equal(env.calls, 1);
});

test('a browser without checkVisibility goes by the layout box and still loads the figure', async t => {
  const env = environment(t, { narrow: true });
  let boxed = false;
  Object.assign(env.container, { checkVisibility: undefined, getClientRects: () => (boxed ? [{}] : []) });
  env.painted(); env.intersect(); env.fallback();
  assert.equal(env.imports, 0);
  boxed = true;
  env.intersect(); await flush();
  assert.equal(env.calls, 1);
});

test('narrow background tab waits through the fallback and loads when seen', async t => {
  const env = environment(t, { narrow: true });
  env.doc.hidden = true; env.painted(); env.intersect(); env.fallback();
  assert.equal(env.imports, 0);
  assert.equal(env.timers.size, 0, 'the observer has reported: the tab\'s return ends the wait, not a timer');
  env.doc.hidden = false; env.doc.emit('visibilitychange'); await flush();
  assert.equal(env.calls, 1);
  assert.equal(env.timers.size, 0);
});

test('a phone panel that is never shown leaves no recurring timer once the observer reports', async t => {
  const env = environment(t, { narrow: true });
  env.setVisible(false); env.painted(); env.intersect(false);
  assert.deepEqual([...env.timers.values()].map(timer => timer.ms), [5000], 'the one safety timer');
  env.fallback();
  assert.equal(env.timers.size, 0, 'the observer owns the wait');
  assert.equal(env.connected, true);
  env.setVisible(true); env.intersect(); await flush();
  assert.equal(env.calls, 1, 'the observer alone loads the panel when it is shown');
});

test('without a working observer the safety timer keeps checking until the panel is shown', async t => {
  const env = environment(t, { narrow: true, observer: false });
  env.setVisible(false); env.painted(); env.fallback(); env.fallback();
  assert.equal(env.timers.size, 1);
  env.setVisible(true); env.fallback(); await flush();
  assert.equal(env.calls, 1);
  assert.equal(env.timers.size, 0);
});

test('a page restored with the panel hidden waits for the observer again, without a recurring timer', async t => {
  const env = environment(t, { narrow: true });
  env.setVisible(false); env.painted(); env.intersect(false); env.fallback();
  env.win.emit('pagehide');
  env.win.listeners.get('pageshow')({ persisted: true });
  env.fallback();
  assert.equal(env.timers.size, 1, 'the new observer has not reported yet');
  env.painted(); env.intersect(false); env.fallback();
  assert.equal(env.timers.size, 0);
  env.setVisible(true); env.intersect(); await flush();
  assert.equal(env.calls, 1);
});

test('a restored phone panel loads once when its covering trend closes without an intersection change', async t => {
  const env = environment(t, { narrow: true });
  env.painted(); env.intersect(); await flush();
  assert.equal(env.calls, 1);
  env.setCovered(true);
  env.win.emit('pagehide');
  env.win.listeners.get('pageshow')({ persisted: true });
  env.painted(); env.intersect();
  env.doc.hidden = true;
  env.fallback();
  assert.equal(env.timers.size, 0);
  env.doc.hidden = false; env.doc.emit('visibilitychange');
  assert.equal(env.imports, 1, 'a visible tab can still have a covered figure');
  const changed = env.contentsChanged;
  env.setCovered(false);
  changed?.();
  await flush();
  assert.equal(env.calls, 2, 'closing the card alone wakes the restored figure');
  changed?.(); env.intersect(); env.fallback(); await flush();
  assert.deepEqual([env.imports, env.calls, env.applied.disposed], [2, 2, 1]);
  assert.equal(env.contentsChanged, null, 'the waiting observer is released');
});

test('a queued intersection from before pagehide does not start a restored load', async t => {
  const env = environment(t, { narrow: true });
  env.painted();
  const oldIntersection = env.notify;
  env.win.emit('pagehide');
  env.win.listeners.get('pageshow')({ persisted: true });
  env.painted();
  oldIntersection([{ isIntersecting: true }]);
  assert.equal(env.imports, 0);
  env.intersect(); await flush();
  assert.equal(env.calls, 1);
});

for (const reject of [false, true]) test(`an import from before pagehide cannot affect the restored panel (rejected: ${reject})`, async t => {
  const pending = [];
  const env = environment(t, { narrow: true, load: createBody => new Promise((resolve, fail) => {
    pending.push({ resolve: () => resolve({ createBody }), reject: () => fail(new Error('old import')) });
  }) });
  env.painted(); env.intersect();
  env.win.emit('pagehide');
  env.win.listeners.get('pageshow')({ persisted: true });
  env.painted();
  env.intersect();
  pending[0][reject ? 'reject' : 'resolve']();
  await flush();
  assert.equal(env.calls, 0, 'only the restored wait may create a viewer');
  assert.equal(env.container.dataset.modelFailed, undefined);
  pending[1].resolve();
  await flush();
  assert.equal(env.calls, 1);
});

test('narrow figure outside the viewport is not loaded by the safety timer', async t => {
  const env = environment(t, { narrow: true });
  env.painted(); env.intersect(false); env.fallback();
  assert.equal(env.imports, 0);
  env.intersect(); await flush();
  assert.equal(env.calls, 1);
});

test('only imports once after a paint and intersection, cleaning every waiting resource', async t => {
  const env = environment(t);
  assert.equal(env.imports, 0);
  env.intersect(); env.tick();
  assert.equal(env.connected, false);
  assert.equal(env.imports, 0);
  env.tick();
  assert.equal(env.connected, true);
  env.intersect(false);
  assert.equal(env.imports, 0);
  env.intersect(); env.intersect(); env.fallback();
  await flush();
  assert.equal(env.imports, 1); assert.equal(env.calls, 1);
  assert.equal(env.connected, false);
  assert.equal(env.frames.size + env.timers.size, 0);
});

// The viewer is told the preference (and reduced motion) only. A hidden page or a panel without a
// layout box is the viewer's own concern: it holds the clock and keeps the preference.
test('latest measurements, toggle and reduced motion are read after the pending import; hiding never masks the preference', async t => {
  let complete;
  const env = environment(t, { load: createBody => new Promise(resolve => { complete = () => resolve({ createBody }); }) });
  env.controller.setBodyMetrics({ weightKg: 70 });
  env.painted(); env.intersect();
  env.controller.setBodyMetrics({ weightKg: 82, heightCm: 180 });
  env.setMotion(false);
  env.doc.hidden = true;
  complete(); await flush();
  assert.deepEqual(env.applied.metrics, [{ weightKg: 82, heightCm: 180 }]);
  assert.deepEqual(env.applied.motion, [false, false]);
  env.setMotion(true);
  assert.equal(env.applied.motion.at(-1), true, 'switched on while the page is hidden');
  env.doc.hidden = false; env.doc.emit('visibilitychange');
  assert.equal(env.applied.motion.at(-1), true);
  env.reduced.matches = true; env.reduced.emit('change');
  assert.equal(env.applied.motion.at(-1), false);
  env.reduced.matches = false; env.reduced.emit('change');
  env.setVisible(false);
  assert.equal(env.applied.motion.at(-1), true, 'a panel without a box keeps the preference');
  env.setMotion(false);
  assert.equal(env.applied.motion.at(-1), false, 'switched off while the panel has no box');
  env.setVisible(true);
  assert.equal(env.applied.motion.at(-1), false);
  env.controller.setBodyMetrics({ weightKg: 83 });
  assert.deepEqual(env.applied.metrics.at(-1), { weightKg: 83 });
});

test('no visibility observer still loads after painting', async t => {
  const env = environment(t, { observer: false });
  assert.equal(env.imports, 0);
  env.painted(); await flush();
  assert.equal(env.calls, 1);
});

test('hidden tab with suspended animation frames has a bounded fallback', async t => {
  const env = environment(t);
  env.doc.hidden = true;
  assert.deepEqual([...env.timers.values()].map(timer => timer.ms), [5000]);
  env.fallback(); await flush();
  assert.equal(env.imports, 1); assert.equal(env.calls, 1);
  assert.equal(env.applied.motion.at(-1), true, 'the preference, not the hidden tab');
  assert.equal(env.frames.size, 0);
  env.doc.hidden = false; env.doc.emit('visibilitychange');
  assert.equal(env.applied.motion.at(-1), true);
});

test('a model on another page is not fetched by the fallback; it loads once shown', async t => {
  const env = environment(t);
  env.setVisible(false); env.painted();
  env.fallback();
  assert.equal(env.imports, 0, 'the fallback alone does not download a hidden model');
  assert.deepEqual([...env.timers.values()].map(timer => timer.ms), [5000], 'the wait is re-armed');
  env.fallback(); await flush();
  assert.equal(env.imports, 0);
  env.setVisible(true); env.intersect(); await flush();
  assert.equal(env.calls, 1);
});

test('hidden model or silent observer cannot prevent loading indefinitely', async t => {
  const env = environment(t);
  env.setVisible(false); env.painted(); env.intersect(false);
  assert.equal(env.imports, 0);
  env.fallback(); env.intersect(); await flush();
  assert.equal(env.calls, 1);
  assert.equal(env.applied.motion.at(-1), true, 'the preference, not the missing box');
});

test('an intersection delivered in the background loads when the tab becomes visible', async t => {
  const env = environment(t);
  env.doc.hidden = true; env.painted(); env.intersect();
  assert.equal(env.imports, 0);
  env.doc.hidden = false; env.doc.emit('visibilitychange'); await flush();
  assert.equal(env.calls, 1);
  assert.equal(env.timers.size, 0);
});

test('import failure is contained and never retried by visibility or fallback', async t => {
  const env = environment(t, { load: () => Promise.reject(new Error('offline')) });
  env.painted(); env.intersect(); await flush();
  assert.equal(env.container.dataset.modelFailed, 'true');
  assert.equal(env.calls, 0);
  env.controller.setBodyMetrics({ weightKg: 88 }); env.setMotion(false);
  env.intersect(); env.fallback();
  assert.equal(env.imports, 1);
});

test('pagehide cancels delayed import and removes state listeners', t => {
  const env = environment(t);
  env.painted(); env.win.emit('pagehide'); env.intersect(); env.fallback();
  assert.equal(env.imports, 0);
  assert.equal(env.connected, false);
  assert.equal(env.timers.size + env.frames.size, 0);
  assert.equal(env.doc.listeners.size + env.reduced.listeners.size, 0);
});

test('a page restored from the back/forward cache shows the silhouette, then a fresh model', async t => {
  const env = environment(t);
  env.controller.setBodyMetrics({ weightKg: 74 });
  env.painted(); env.intersect(); await flush();
  assert.equal(env.calls, 1);
  env.container.dataset.modelLoaded = 'true';
  env.win.emit('pagehide');
  assert.equal(env.applied.disposed, 1);
  assert.equal('modelLoaded' in env.container.dataset, false, 'the silhouette is uncovered');
  env.win.listeners.get('pageshow')({ persisted: false });
  env.painted(); env.intersect(); env.fallback(); await flush();
  assert.equal(env.calls, 1, 'a fresh page load is not a restore');
  env.win.listeners.get('pageshow')({ persisted: true });
  assert.equal(env.doc.listeners.has('visibilitychange'), true);
  assert.deepEqual([...env.timers.values()].map(timer => timer.ms), [5000]);
  env.painted(); env.intersect(); await flush();
  assert.equal(env.calls, 2);
  assert.deepEqual(env.applied.metrics.at(-1), { weightKg: 74 }, 'the latest measurements reach the new model');
  env.win.listeners.get('pageshow')({ persisted: true });
  assert.equal(env.calls, 2, 'a second pageshow without a pagehide changes nothing');
});

test('a restore after a failed import keeps the silhouette and does not retry', async t => {
  const env = environment(t, { load: () => Promise.reject(new Error('offline')) });
  env.painted(); env.intersect(); await flush();
  env.win.emit('pagehide');
  env.win.listeners.get('pageshow')({ persisted: true });
  env.painted(); env.intersect(); env.fallback(); await flush();
  assert.equal(env.imports, 1);
  assert.equal(env.container.dataset.modelFailed, 'true');
});

test('the figure chosen before loading decides the one model created; later choices are forwarded', async t => {
  const env = environment(t);
  assert.deepEqual(Object.keys(env.controller).sort(), ['follow', 'setBodyMetrics', 'setFigure', 'setLight', 'setReview', 'updateMotion']);
  env.controller.setFigure('female');
  env.painted(); env.intersect(); await flush();
  assert.deepEqual(env.applied.figures, ['create:female']);
  env.controller.setFigure('male');
  env.controller.setFigure(/** @type {any} */ ('unknown'));
  assert.deepEqual(env.applied.figures, ['create:female', 'male', 'male']);
});

test('without a figure the male model is created', async t => {
  const env = environment(t);
  env.painted(); env.intersect(); await flush();
  assert.deepEqual(env.applied.figures, ['create:male']);
});

test('the viewer is created with the motion preference and the figure only: the Atlas athlete has no poses', async t => {
  const env = environment(t);
  env.painted(); env.intersect(); await flush();
  assert.equal(env.created.length, 3, `createBody(container, motion, figure), got ${env.created.length} arguments`);
});

test('an open review owns the figure: a refresh waits for it and is applied when it closes', async t => {
  const env = environment(t);
  assert.equal(env.controller.follow(() => {}), false, 'no viewer, no clock');
  const today = { weightKg: 80 }, refreshed = { weightKg: 81 }, first = { shape: [0, 0, 0, 0] }, second = { shape: [.1, 0, 0, 0] };
  env.controller.setBodyMetrics(today);
  env.controller.setReview(first);
  env.painted(); env.intersect(); await flush();
  assert.deepEqual([env.applied.metrics, env.applied.viewing], [[first], [true]], 'a viewer that arrives later joins the review');
  assert.equal(env.controller.follow(() => {}), true);
  env.controller.setBodyMetrics(refreshed);
  env.controller.setReview(second);
  assert.deepEqual(env.applied.metrics, [first, second]);
  env.controller.setReview(null);
  assert.deepEqual([env.applied.metrics.at(-1), env.applied.viewing], [refreshed, [true, false]]);
});

test('a review closed before the first dashboard answer leaves the neutral figure, never an estimate', async t => {
  const env = environment(t);
  env.painted(); env.intersect(); await flush();
  const neutral = { shape: [0, 0, 0, 0] }, estimated = { shape: [.05, .02, 0, 0] }, today = { weightKg: 80 };
  env.controller.setReview(neutral);
  env.controller.setReview(estimated);
  env.controller.setReview(null);
  assert.deepEqual([env.applied.metrics.at(-1), env.applied.viewing.at(-1)], [neutral, false]);
  env.controller.setBodyMetrics(today);
  assert.deepEqual(env.applied.metrics.at(-1), today, 'the answer applies as usual when it comes');
});
