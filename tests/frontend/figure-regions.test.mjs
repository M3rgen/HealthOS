import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import test from 'node:test';
import { SELECT_MS, createHighlight } from '../../frontend/src/region-highlight.js';

const hooks = registerHooks({
  load(url, context, next) {
    if (url.endsWith('/styles/figure-regions.css')) return { format: 'module', source: '', shortCircuit: true };
    return next(url, context);
  },
});
const { setupFigureRegions, readingLabel } = await import('../../frontend/src/figure-regions.js');
const { createTrendView } = await import('../../frontend/src/trend-view.js');
hooks.deregister();

function node(tag) {
  const attributes = new Map(), props = new Map();
  return Object.assign(new EventTarget(), {
    tag, props, hidden: false, dataset: {}, children: [], offsetTop: 16, firstElementChild: null,
    style: { setProperty: (key, value) => props.set(key, value), getPropertyValue: key => props.get(key) ?? '' },
    getAttribute: name => attributes.get(name) ?? null,
    setAttribute: (name, value) => attributes.set(name, value),
    toggleAttribute(name, on) { if (on) attributes.set(name, ''); else attributes.delete(name); },
    removeAttribute(name) {
      if (name === 'style') { props.clear(); this.style.top = this.style.height = ''; }
      attributes.delete(name);
    },
    getBoundingClientRect: () => ({ top: 100, left: 20 }),
    append(...children) { this.children.push(...children); },
    prepend(...children) { this.children.unshift(...children); },
    replaceChildren(...children) { this.children = children; },
    querySelector(selector) {
      const child = this.children.find(element => element.tag === selector);
      if (child) child.remove = () => { this.children = this.children.filter(element => element !== child); };
      return child ?? null;
    },
  });
}

function install(t, entries) {
  for (const [key, value] of Object.entries(entries)) {
    const before = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    t.after(() => before ? Object.defineProperty(globalThis, key, before) : delete globalThis[key]);
  }
}

function regions(t) {
  const stage = node('div'), cards = node('div'), svg = node('svg');
  let layer, mutated, rect;
  const observers = new Map();
  stage.after = element => { layer = element; };
  stage.querySelector = selector => selector === '.model-fallback svg' ? svg : null;
  svg.viewBox = { baseVal: { width: 120, height: 280 } };
  svg.getBoundingClientRect = () => rect;
  Object.assign(stage, { clientHeight: 540, clientWidth: 180 });
  rect = { width: 140, height: 500, top: 126 };
  install(t, {
    document: Object.assign(new EventTarget(), { getElementById: () => stage, createElement: node, querySelector: () => cards }),
    window: new EventTarget(),
    ResizeObserver: class {
      constructor(callback) { this.callback = callback; }
      observe(target) { observers.set(target, this.callback); }
    },
    MutationObserver: class {
      constructor(callback) { mutated = name => callback([{ attributeName: name }]); }
      observe() {}
    },
  });
  setupFigureRegions({ setLight() {} });
  return { stage, svg, layer, observers, mutated, box: value => { rect = value; } };
}

test('fallback region geometry follows the centered SVG image at six stage sizes', t => {
  const env = regions(t);
  for (const [width, height, imageHeight] of [
    [140, 500, 140 * 280 / 120], [140, 420, 140 * 280 / 120], [140, 310, 310],
    [140, 214, 214], [116, 190, 190], [85, 250, 85 * 280 / 120],
  ]) {
    env.box({ width, height, top: 126 });
    env.stage.clientHeight = height + 40;
    env.observers.get(env.stage)();
    const center = parseFloat(env.layer.props.get('--figure-y')), size = parseFloat(env.layer.props.get('--figure-h'));
    assert.ok(Math.abs(center - (26 + height / 2)) < .001);
    assert.ok(Math.abs(size - imageHeight) < .001, `the drawn height in a ${width} × ${height} box`);
    const top = 26 + (height - imageHeight) / 2, boundary = center - size / 2 + size * .191;
    assert.ok(top + imageHeight * .09 < boundary && boundary < top + imageHeight * .27, 'head and chest open different regions');
    assert.ok(top + imageHeight * .95 >= center + size / 2 + 4 - Math.max(size * .187, 44), 'feet reach the steps region');
    assert.equal(env.layer.style.height, `${env.stage.clientHeight}px`, 'zones stay in the stage');
  }
});

test('a change in silhouette size alone replaces the last 3D frame and a hidden stage clears it', t => {
  const env = regions(t);
  env.stage.dataset.modelLoaded = 'true';
  env.stage.style.setProperty('--figure-y', '245px');
  env.stage.style.setProperty('--figure-h', '430px');
  env.mutated('data-model-loaded');
  assert.equal(env.layer.props.get('--figure-h'), '430px');
  delete env.stage.dataset.modelLoaded;
  env.mutated('data-model-loaded');
  env.box({ width: 140, height: 174, top: 150 });
  env.observers.get(env.svg)?.();
  assert.equal(env.layer.props.get('--figure-y'), '137px');
  assert.equal(env.layer.props.get('--figure-h'), '174px');
  env.stage.clientHeight = 0;
  env.observers.get(env.stage)();
  assert.equal(env.layer.props.size, 0);
});

const END = '2030-01-30', HISTORICAL = '2030-01-21';
const choices = { timezone: 'UTC', selection_key: 'synthetic' };
const dashboard = { ...choices, end_date: END, days: [{ date: END, steps: 3200 }] };
const windowOf = steps => ({ ...choices, days: [{ date: HISTORICAL, steps }] });

function trend(t) {
  const plot = Object.assign(node('div'), { clientWidth: 400, clientHeight: 200 });
  const tip = Object.assign(node('div'), { offsetHeight: 20, offsetWidth: 100 });
  const parts = { plot, tip, status: node('div'), periods: Array.from({ length: 3 }, () => node('button')), compare: node('button') };
  let reply = windowOf(1200), light = null;
  install(t, {
    document: { createElement: node, createElementNS: (_, tag) => node(tag) },
    getComputedStyle: () => ({ fontSize: '12px' }),
    fetch: async url => {
      assert.match(url, /^\/api\/dashboard\?days=30&/u);
      return { ok: true, json: async () => reply };
    },
  });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const lights = createHighlight({ reading: () => 3200, onChange: state => { light = state.light; } });
  const view = createTrendView(parts, { onSteps: lights.inspect, onStatus() {} });
  view.follow(dashboard, false);
  return {
    view, plot, get light() { return light; },
    refresh(steps) { reply = windowOf(steps); return view.follow(dashboard, true); },
    inspect() {
      for (let i = 0; i < 9; i++) {
        const key = new Event('keydown');
        Object.defineProperty(key, 'key', { value: 'ArrowLeft' });
        plot.dispatchEvent(key);
      }
    },
  };
}

for (const steps of [11800, null]) test(`an active inspected step reading agrees with the first refreshed chart (${steps})`, async t => {
  const env = trend(t);
  await env.view.show('steps');
  t.mock.timers.tick(SELECT_MS);
  env.inspect();
  assert.equal(env.light?.value, 1200);
  const mark = env.plot.getAttribute('aria-valuenow');
  t.mock.timers.tick(900);
  const paints = [];
  const paint = env.plot.prepend.bind(env.plot);
  t.mock.method(env.plot, 'prepend', (...children) => {
    paints.push(env.light?.value ?? null);
    paint(...children);
  });
  await env.refresh(steps);
  assert.equal(env.plot.getAttribute('aria-valuenow'), mark, 'the selected day stays marked');
  const reading = steps === null ? 'Kayıt yok' : readingLabel('steps', steps);
  assert.ok(env.plot.getAttribute('aria-valuetext').includes(reading));
  assert.deepEqual(paints, [steps], 'the first refreshed chart is drawn with the matching light');
  assert.equal(env.light?.value ?? null, steps);
  t.mock.timers.tick(SELECT_MS - 900);
  assert.equal(env.light, null, 'the original time limit still holds');
  await env.refresh(15900);
  assert.equal(env.light, null, 'refresh does not relight an expired inspection');
});
