import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { fileURLToPath } from 'node:url';
import * as THREE from '../../frontend/node_modules/three/build/three.module.js';
import { GLTFLoader } from '../../frontend/node_modules/three/examples/jsm/loaders/GLTFLoader.js';

import { applyTheme } from '../../frontend/src/theme-ids.js';
import { projection } from '../../frontend/src/atlas-frame.js';
import { athlete, plainFigure } from './atlas-fixture.mjs';
import { FIGURE_INKS, rootTokens, sheetText, styleOf } from './theme-fixture.mjs';

// Run the real viewer, stage, rig and loop with synthetic I/O, without a WebGL context. Only the
// renderer boundary, the CSS import and Vite's `?raw` shader imports need module hooks; production
// JS is never rewritten.
const bodyURL = new URL('../../frontend/src/body.js', import.meta.url).href;
const threeURL = new URL('../../frontend/node_modules/three/build/three.module.js', import.meta.url).href;
const rendererKey = Symbol.for('healthos.test.bodyRenderer');
const rendererModule = 'data:text/javascript,' + encodeURIComponent(`
  export * from ${JSON.stringify(threeURL)};
  export class WebGLRenderer {
    constructor(options) { return globalThis[Symbol.for('healthos.test.bodyRenderer')](options); }
  }
`);
const hooks = registerHooks({
  resolve(specifier, context, next) {
    if (specifier === 'three' && context.parentURL === bodyURL) return { url: rendererModule, shortCircuit: true };
    return next(specifier, context);
  },
  load(url, context, next) {
    if (url.endsWith('/body.css')) return { format: 'module', source: '', shortCircuit: true };
    if (url.endsWith('.glsl?raw')) {
      const text = readFileSync(fileURLToPath(url.slice(0, -'?raw'.length)), 'utf8');
      return { format: 'module', source: `export default ${JSON.stringify(text)};`, shortCircuit: true };
    }
    return next(url, context);
  },
});
const body = await import(bodyURL);
hooks.deregister();

const events = () => ({
  listeners: new Map(),
  addEventListener(type, callback) { this.listeners.set(type, callback); },
  removeEventListener(type) { this.listeners.delete(type); },
  emit(type, event = {}) { this.listeners.get(type)?.(event); },
});

const MANIFEST = { male: 'atlas-male.glb', female: 'atlas-female.glb' };
const URLS = { male: '/models/atlas-male.glb', female: '/models/atlas-female.glb' };
const tick = () => new Promise(resolve => setImmediate(resolve));
class SyntheticBitmap { close() {} }

async function environment(t, { unavailable = false, figure = undefined, motion = false, theme = undefined, manifest = MANIFEST, heading = null } = {}) {
  const win = { ...events(), devicePixelRatio: 2 }, reduced = { ...events(), matches: false };
  const doc = {
    ...events(), hidden: false, focus: true, open: null,
    hasFocus() { return this.focus; },
    dispatchEvent(event) { this.emit(event.type, event); },
    documentElement: { dataset: theme ? { theme } : {} },
    querySelector(selector) { return selector === 'dialog[open]' ? this.open : null; },
    body: {}, layers: [],
    querySelectorAll() { return this.layers; },
    getElementById() { return null; },
    // A theme's sheet arrives at once.
    createElement: () => ({ ...events(), dataset: {}, remove() {} }), head: { append: link => link.emit('load') },
  };
  const cached = new Map();
  const renderer = {
    domElement: { ...events(), remove: t.mock.fn() }, autoClear: true,
    setPixelRatio: t.mock.fn(), setClearColor() {}, setSize: t.mock.fn(), setViewport: t.mock.fn(), setRenderTarget: t.mock.fn(),
    dispose: t.mock.fn(), forceContextLoss: t.mock.fn(),
    renderLists: { dispose: t.mock.fn(() => cached.clear()) },
    render: t.mock.fn(scene => {
      const meshes = [];
      scene.traverse(node => { if (node.isMesh) meshes.push(node); });
      cached.set(scene, meshes);
    }),
    setAnimationLoop(callback) { this.frame = callback; },
  };
  let resize, layersChanged, intersection, observed;
  const requests = [];
  const observer = { observe() {}, disconnect: t.mock.fn() };
  class Element { closest(selector) { return this.inside && selector.includes('.metric-cards') ? this : null; } }
  const manifestRequests = [];
  const fetchManifest = async url => {
    manifestRequests.push(url);
    return manifest ? { ok: true, json: async () => manifest } : { ok: false, status: 404 };
  };
  const values = {
    // The sheet of the theme on <html>, there at once unless a test sets its own tokens.
    getComputedStyle: () => styleOf(doc.tokens ?? rootTokens(sheetText(doc.documentElement.dataset.theme in FIGURE_INKS ? doc.documentElement.dataset.theme : 'nil'))),
    window: win, document: doc, matchMedia: () => reduced, Element, fetch: fetchManifest, ImageBitmap: SyntheticBitmap,
    ResizeObserver: class { constructor(callback) { resize = callback; return observer; } },
    IntersectionObserver: class {
      constructor(callback) { intersection = callback; }
      observe(target) { observed = target; }
      disconnect() { observed = null; }
    },
    MutationObserver: class {
      constructor(callback) { layersChanged = callback; }
      observe() {}
      disconnect() { layersChanged = null; }
    },
    [rendererKey]: options => { if (unavailable) throw new Error('synthetic WebGL unavailable'); renderer.options = options; return renderer; },
  };
  const restore = [];
  for (const key of Reflect.ownKeys(values)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value: values[key] });
    restore.push(() => previous ? Object.defineProperty(globalThis, key, previous) : delete globalThis[key]);
  }
  t.mock.method(GLTFLoader.prototype, 'load', (url, complete, progress, fail) => { requests.push({ url, complete, fail }); });
  // The page's silhouette (index.html) under the canvas; without WebGL or a model it stays, still.
  const classes = new Set(['model-fallback', 'model-loading']);
  const silhouette = { classList: {
    remove: name => classes.delete(name),
    toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
  } };
  const style = new Map(), attributes = new Map();
  const container = {
    attributes, setAttribute: (name, value) => attributes.set(name, value), removeAttribute: name => attributes.delete(name),
    dataset: {}, clientWidth: 300, clientHeight: 500, append: t.mock.fn(), boxed: true, covered: false,
    checkVisibility({ visibilityProperty = false } = {}) { return this.boxed && !(visibilityProperty && this.covered); },
    style: { setProperty: (key, value) => style.set(key, value) },
    getBoundingClientRect: () => ({ top: 100, bottom: 600, left: 20, right: 320 }),
    parentElement: { querySelector: selector => (selector === ':scope > h2' && heading ? { getBoundingClientRect: () => heading } : null) },
    querySelector: selector => (selector === '.model-fallback' || classes.has(selector.slice(1)) ? silhouette : null),
  };
  const controller = body.createBody(container, motion, figure);
  t.after(() => { controller.dispose(); restore.forEach(undo => undo()); });
  const env = {
    controller, container, renderer, reduced, win, doc, observer, requests, classes, style, Element, manifestRequests, cached,
    get request() { return requests.at(-1); },
    resize() { resize?.(); },
    intersect(ratio) { intersection?.([{ target: observed, intersectionRatio: ratio, isIntersecting: true }]); },
    get observed() { return observed; },
    /** Opens layers with these boxes, or closes them all. */
    layers(...boxes) { doc.layers = boxes.map(box => ({ getBoundingClientRect: () => box })); layersChanged?.(); },
    /** Runs animation frames for `seconds`; returns how many frames drew (one target pass each). */
    run(seconds, hz = 60) {
      const before = env.draws;
      for (let i = 0; i < Math.round(seconds * hz) && renderer.frame; i++) renderer.frame((env.clock += 1000 / hz));
      return env.draws - before;
    },
    clock: 1000,
    get draws() { return renderer.setRenderTarget.mock.calls.filter(call => call.arguments[0]?.samples === 4).length; },
  };
  env.resize();
  env.intersect(1);
  await tick();
  return env;
}

/** Loads a figure: the Atlas stand-in by default. */
function load(env, model = athlete(THREE)) {
  env.request.complete({ scene: model.scene });
  return model;
}

/** The figure material's shader as three would compile it, with the shared uniforms. */
function compiled(material) {
  const shader = { uniforms: {}, vertexShader: 'void main(){\n#include <skinning_vertex>\n}', fragmentShader: 'void main(){\n#include <opaque_fragment>\n}' };
  material.onBeforeCompile(shader);
  return shader;
}
const hex = color => color.getHex(THREE.LinearSRGBColorSpace);

test('body.js exports only the viewer; the viewer keeps its methods and seams', async t => {
  assert.deepEqual(Object.keys(body), ['createBody']);
  const { controller } = await environment(t);
  assert.deepEqual(Object.keys(controller).sort(), ['dispose', 'follow', 'setBodyMetrics', 'setFigure', 'setLight', 'setMotion', 'setViewing'], 'no pose control: the Atlas athlete has one stance');
});

test('a low-power transparent canvas, capped at 1.75 device pixels, and no preserved drawing buffer', async t => {
  const env = await environment(t);
  assert.deepEqual(env.renderer.options, { antialias: true, alpha: true, powerPreference: 'low-power' });
  assert.deepEqual(env.renderer.setPixelRatio.mock.calls.at(-1).arguments, [1.75]);
  assert.deepEqual(env.renderer.setSize.mock.calls.at(-1).arguments, [300, 500, false]);
});

test('only the shown figure is fetched; the Atlas athlete becomes an unlit porcelain figure with Nil inks', async t => {
  const env = await environment(t, { figure: 'female' });
  assert.deepEqual(env.requests.map(request => request.url), [URLS.female]);
  const model = load(env);
  assert.equal(env.container.dataset.modelLoaded, undefined, 'the silhouette stays until the figure is drawn');
  assert.equal(env.run(.1), 1);
  assert.equal(env.container.dataset.modelLoaded, 'true');
  assert.equal(env.container.dataset.model, 'female');
  assert.equal(env.container.dataset.figureRig, 'atlas');
  const [core, pearl] = model.meshes;
  assert.equal(pearl.visible, false, 'the Pearl shell is hidden');
  assert.ok(core.material.isMeshBasicMaterial);
  assert.ok(core.material.map?.isTexture, 'the photo texture is kept');
  assert.equal(core.material.alphaTest, .14);
  assert.equal(core.material.side, THREE.DoubleSide);
  const shader = compiled(core.material);
  assert.match(shader.vertexShader, /uniform vec4 shapeData;[\s\S]*#include <skinning_vertex>\n\/\/ Deform/);
  assert.match(shader.fragmentShader, /uniform vec3 modelLight, modelShadow;[\s\S]*sRGBTransferOETF/);
  assert.doesNotMatch(shader.fragmentShader, /#[0-9a-f]{6}|0x[0-9a-f]{6}/i, 'no colour is written into the shader');
  assert.equal(hex(shader.uniforms.modelLight.value), FIGURE_INKS.nil.modelLight);
  assert.equal(hex(shader.uniforms.modelShadow.value), FIGURE_INKS.nil.modelShadow);
  assert.deepEqual(shader.uniforms.shapeData.value.toArray(), [0, 0, 0, 0], 'neutral until profile values arrive');
  assert.equal(shader.uniforms.stature.value, 1.72);
});

test('the stripes at the midline take the light ink of the figure unless the theme names its own', async () => {
  const { createStage } = await import('../../frontend/src/atlas-stage.js');
  const stage = createStage({}), core = () => hex(stage.uniforms.streakCore.value);
  for (const [theme, inks] of Object.entries(FIGURE_INKS)) {
    stage.paint(inks);
    assert.equal(core(), theme === 'baski' ? 0x40456a : inks.modelLight, theme);
  }
  stage.dispose();
});

test("the theme's sheet is read at start and again when applyTheme changes the theme; an unknown theme gets Nil", async t => {
  const env = await environment(t, { theme: 'alacakaranlik' });
  const shader = compiled(load(env).meshes[0].material);
  assert.equal(hex(shader.uniforms.modelLight.value), FIGURE_INKS.alacakaranlik.modelLight);
  applyTheme('nil');
  assert.equal(hex(shader.uniforms.modelLight.value), FIGURE_INKS.nil.modelLight);
  for (const id of ['alacakaranlik', 'kobalt']) {
    applyTheme(id);
    assert.equal(hex(shader.uniforms.modelShadow.value), FIGURE_INKS[id].modelShadow);
  }
  env.doc.documentElement.dataset.theme = 'unknown';
  env.doc.emit('healthos:theme', { detail: { theme: 'unknown' } });
  assert.equal(hex(shader.uniforms.modelShadow.value), FIGURE_INKS.nil.modelShadow);
  applyTheme('alacakaranlik');
  applyTheme(null);
  assert.equal(hex(shader.uniforms.modelShadow.value), FIGURE_INKS.nil.modelShadow, 'no chosen theme is the default');
  assert.ok(env.run(.1) > 0, 'a theme change redraws the still figure');
});

/** What the last frame handed to the renderer: its floor scene with the camera, and the pass that composites the figure. */
function lastFrame(env) {
  const scenes = env.renderer.render.mock.calls.map(call => call.arguments);
  const [ground, camera] = scenes.findLast(([scene]) => scene.children.some(item => 'floorInk' in (item.material?.uniforms ?? {})));
  const [screen] = scenes.findLast(([scene]) => scene.children.some(item => 'form' in (item.material?.uniforms ?? {}) && item.renderOrder === 0));
  return { floor: ground.children[0], camera, pass: screen.children.find(item => item.renderOrder === 0).material };
}

test('in every theme a lit region is drawn in its own ink and core, and only Fosfor in one colour', async t => {
  const env = await environment(t);
  load(env);
  for (const [theme, inks] of Object.entries(FIGURE_INKS)) {
    applyTheme(theme);
    for (const [region, value] of [['steps', 4000], ['sleep', 25200], ['heart', 58]]) {
      env.controller.setLight({ region, value });
      assert.ok(env.run(.1) > 0);
      const { uniforms } = lastFrame(env).pass, drawn = name => hex(uniforms[name].value);
      assert.deepEqual([drawn('regionInk'), drawn('regionCore')], [inks[`${region}Ink`], inks[`${region}Core`]], `${theme} ${region}`);
      assert.equal(uniforms.screenOn.value, theme === 'fosfor' ? 1 : 0, theme);
      if (theme === 'fosfor') assert.deepEqual([drawn('screenInk'), drawn('screenPeak')], inks.screen);
    }
    env.controller.setLight(null);
    env.run(.1);
    const { uniforms } = lastFrame(env).pass;
    assert.equal('regionInk' in uniforms, false, 'the plain pass without a light');
    assert.equal(uniforms.screenOn.value, theme === 'fosfor' ? 1 : 0, `${theme} at rest`);
  }
});

test('in a panel narrower than the floor ring only the themes that frame the figure narrow the ring', async t => {
  const env = await environment(t);
  load(env);
  env.container.clientWidth = 200; // 200 × 500: the view is .39 model units wide to each side, the ring .53.
  env.resize();
  for (const [theme, narrow] of Object.entries({ nil: false, alacakaranlik: false, kobalt: true, fosfor: true, baski: false, pist: true, kehribar: false })) {
    applyTheme(theme);
    env.run(.1);
    const { floor, camera } = lastFrame(env);
    assert.ok(Math.abs(camera.right - .39) < .01, `${camera.right}`);
    assert.equal(floor.scale.x, narrow ? camera.right / .53 : 1, theme);
  }
});

test("a sheet that is switched off and on under its theme's name takes the figure to Nil and back", async t => {
  const env = await environment(t, { theme: 'fosfor' });
  const shader = compiled(load(env).meshes[0].material), light = () => hex(shader.uniforms.modelLight.value);
  env.run(1);
  for (const [tokens, inks] of [[new Map(), FIGURE_INKS.nil], [rootTokens(sheetText('fosfor')), FIGURE_INKS.fosfor]]) {
    env.doc.tokens = tokens;
    env.doc.emit('healthos:theme', { detail: { theme: 'fosfor' } });
    assert.equal(light(), inks.modelLight);
    assert.ok(env.run(.1) > 0, 'the still figure is drawn again');
  }
});

test('a sheet that arrives after the figure was drawn colours it then; until it is there the figure is Nil', async t => {
  const env = await environment(t, { theme: 'kobalt' });
  const links = [], { doc } = env;
  doc.tokens = new Map(); // The first sheet of the stored theme failed.
  const link = () => ({ ...events(), dataset: {}, getAttribute() { return this.href; }, remove() { links.splice(links.indexOf(this), 1); } });
  Object.assign(doc, {
    querySelector: () => null,
    createElement: link, head: { append: element => links.push(element) },
    getElementById: id => links.find(element => element.id === id) ?? null,
  });
  const shader = compiled(load(env).meshes[0].material), light = () => hex(shader.uniforms.modelLight.value);
  doc.emit('healthos:theme');
  env.run(.1);
  assert.equal(light(), FIGURE_INKS.nil.modelLight);
  const done = applyTheme('kobalt');
  assert.equal(env.run(.1), 0, 'nothing to draw while the sheet is on its way');
  doc.tokens = rootTokens(sheetText('kobalt'));
  links[0].emit('load');
  assert.equal(await done, 'kobalt');
  assert.equal(light(), FIGURE_INKS.kobalt.modelLight);
  assert.ok(env.run(.1) > 0, 'the still figure is drawn again in them');
});

test('the stage publishes the figure frame for theme guides', async t => {
  const env = await environment(t, { figure: 'female' });
  load(env);
  const view = projection({ w: 300, h: 500, mid: .864, stature: 1.72 });
  const center = view.base - view.sy / 2;
  assert.equal(env.style.get('--figure-y'), `${center}px`);
  assert.equal(env.style.get('--figure-h'), `${view.sy}px`);
  assert.equal(env.style.get('--guide-h'), `${Math.min(view.sy * 1.065, 2 * Math.min(center, 500 - center) - 2)}px`);
  assert.ok(view.sy > 400 && view.sy < 500 && view.base > 450 && view.base < 500, JSON.stringify(view));
});

test('a still figure draws once per change, without stripes, then releases the animation loop', async t => {
  const env = await environment(t);
  load(env);
  assert.equal(env.run(1), 1);
  assert.equal(env.renderer.frame, null, 'nothing runs while nothing changes');
  assert.equal(env.container.dataset.figurePhase, 'still');
  env.resize();
  assert.equal(env.run(1), 1, 'a resize repaints once');
  assert.equal(env.renderer.frame, null);
});

test('profile values shape the athlete: one draw per change, none without a change, kept across a figure swap', async t => {
  const env = await environment(t);
  const reference = { heightCm: 175, weightKg: 70, bodyFatPct: 20, musclePct: null };
  const day = { heightCm: 178.5, weightKg: 77, bodyFatPct: 25, musclePct: 40 };
  env.controller.setBodyMetrics({ values: day, reference }); // may arrive before the model
  const { shapeData } = compiled(load(env).meshes[0].material).uniforms;
  const shaped = shapeData.value.toArray();
  assert.ok(shaped.every(part => part > 0), String(shaped));
  assert.equal(env.run(1), 1);
  const view = projection({ w: 300, h: 500, mid: .905, stature: 1.81, grow: shaped[3] });
  assert.equal(env.style.get('--figure-h'), `${view.sy}px`, 'theme guides follow the height');
  assert.equal(env.style.get('--figure-y'), `${view.base - view.sy / 2}px`);

  env.controller.setBodyMetrics({ values: { ...day }, reference: { ...reference } });
  assert.equal(env.renderer.frame, null, 'the same values do not wake the loop');
  env.controller.setBodyMetrics({ values: reference, reference });
  assert.deepEqual(shapeData.value.toArray(), [0, 0, 0, 0]);
  assert.equal(env.run(1), 1, 'one draw, no animation');
  assert.equal(env.renderer.frame, null);

  env.controller.setBodyMetrics({ values: day, reference });
  env.run(1);
  env.controller.setFigure('female');
  await tick();
  const other = compiled(load(env).meshes[0].material).uniforms;
  assert.deepEqual(other.shapeData.value.toArray(), shaped, 'the next figure takes the same shape');
  assert.equal(env.style.get('--figure-h'), `${projection({ w: 300, h: 500, mid: .864, stature: 1.72, grow: shaped[3] }).sy}px`);
});

test('a shape change while it moves refreshes the silhouette the stripes are cut from', async t => {
  const env = await environment(t, { motion: true });
  load(env);
  const cached = () => env.renderer.setRenderTarget.mock.calls.filter(call => call.arguments[0] && call.arguments[0].samples !== 4).length;
  env.run(.5);
  assert.equal(cached(), 1);
  env.controller.setBodyMetrics({ values: { weightKg: 77 }, reference: { weightKg: 70 } });
  env.run(.5);
  assert.equal(cached(), 2);
});

test('motion: one breath, then the stripes at the display rate; the breath at no more than 30 frames a second', async t => {
  const env = await environment(t, { motion: true });
  load(env);
  const breath = env.run(2.3);
  assert.ok(breath >= 65 && breath <= 71, `breath draws in 2.3 s: ${breath}`);
  assert.equal(env.container.dataset.figurePhase, 'breath');
  env.run(.2);
  assert.equal(env.container.dataset.figurePhase, 'sweep');
  assert.equal(env.container.dataset.figureSweeps, '1');
  assert.equal(env.run(1), 60, 'every frame of the transition draws');
  assert.ok(env.renderer.frame, 'the loop keeps running while it moves');
});

test('reduced motion and the motion preference both mean the still figure; turning motion on starts over', async t => {
  const env = await environment(t, { motion: true });
  load(env);
  env.run(3);
  env.reduced.matches = true;
  env.reduced.emit('change');
  env.run(.5);
  assert.equal(env.container.dataset.figurePhase, 'still');
  assert.equal(env.renderer.frame, null);
  env.reduced.matches = false;
  env.reduced.emit('change');
  env.controller.setMotion(false);
  env.run(.5);
  assert.equal(env.container.dataset.figurePhase, 'still');
  env.controller.setMotion(true);
  env.run(.5);
  assert.equal(env.container.dataset.figurePhase, 'breath', 'it starts over on the uncovered figure');
});

test('a hidden page or an unfocused window holds the clock; the figure continues where it stopped', async t => {
  const env = await environment(t, { motion: true });
  load(env);
  env.run(2);
  env.doc.hidden = true;
  env.doc.emit('visibilitychange');
  assert.equal(env.run(1), 0);
  assert.equal(env.renderer.frame, null);
  env.doc.hidden = false;
  env.doc.emit('visibilitychange');
  env.run(.5);
  assert.equal(env.container.dataset.figureSweeps, '1', 'held, not restarted: the transition came 2.4 s after load');
  env.doc.focus = false;
  env.win.emit('blur');
  assert.equal(env.run(1), 0);
  env.doc.focus = true;
  env.win.emit('focus');
  assert.ok(env.run(.1) > 0);
});

test('reading data and an open dialog keep the next transition away', async t => {
  const env = await environment(t, { motion: true });
  load(env);
  const card = new env.Element();
  card.inside = true;
  for (let i = 0; i < 10; i++) { env.doc.emit('pointermove', { target: card }); env.run(1); }
  assert.equal(env.container.dataset.figureSweeps, '0');
  env.doc.open = {};
  env.run(10);
  assert.equal(env.container.dataset.figureSweeps, '0', 'held while a dialog is open');
  env.doc.open = null;
  env.run(2.5);
  assert.equal(env.container.dataset.figureSweeps, '1');
});

test('a model without the Atlas joints (the previous figures) draws its breath window once, then rests', async t => {
  const env = await environment(t, { motion: true });
  load(env, plainFigure(THREE));
  assert.equal(env.container.dataset.figureRig, 'none');
  assert.equal(env.run(2.3), 1, 'nothing moves between transitions: one frame, no repeats');
  assert.ok(env.run(1) > 30, 'the transition still runs');
  assert.equal(env.container.dataset.figureSweeps, '1');
  env.run(5.5);
  const before = env.draws;
  env.run(6);
  assert.ok(env.draws - before <= 1, `no identical frames in the next breaths (${env.draws - before})`);
});

test('the stripes draw at most 60 frames a second on a faster display', async t => {
  const env = await environment(t, { motion: true });
  load(env);
  env.run(2.5);
  assert.equal(env.container.dataset.figurePhase, 'sweep');
  const drawn = env.run(1, 144);
  assert.ok(drawn >= 55 && drawn <= 61, `stripe frames in 1 s at 144 Hz: ${drawn}`);
});

test('a lost GPU context shows the silhouette; a restored one repaints the model', async t => {
  const env = await environment(t);
  load(env);
  env.run(.1);
  let prevented = false;
  env.renderer.domElement.emit('webglcontextlost', { preventDefault() { prevented = true; } });
  assert.ok(prevented);
  assert.equal(env.container.dataset.modelLoaded, undefined);
  assert.equal(env.container.dataset.contextLost, 'true', 'the silhouette is a still picture, not the loading pulse');
  env.renderer.domElement.emit('webglcontextrestored');
  assert.equal('contextLost' in env.container.dataset, false);
  assert.equal(env.container.dataset.modelLoaded, undefined, 'the silhouette stays until the figure is drawn');
  assert.equal(env.run(.1), 1);
  assert.equal(env.container.dataset.modelLoaded, 'true');
  env.renderer.domElement.emit('webglcontextlost', { preventDefault() {} });
  env.controller.dispose();
  assert.equal('contextLost' in env.container.dataset, false, 'a page restored later loads with the pulse again');
});

test('a model that arrives while the GPU context is lost leaves the silhouette until it is drawn', async t => {
  const env = await environment(t);
  const lose = () => env.renderer.domElement.emit('webglcontextlost', { preventDefault() {} });
  const comesBack = figure => {
    env.run(1);
    assert.equal(env.container.dataset.modelLoaded, undefined, 'nothing can be drawn yet');
    assert.equal(env.renderer.frame ?? null, null, 'and nothing runs');
    env.renderer.domElement.emit('webglcontextrestored');
    assert.equal(env.container.dataset.modelLoaded, undefined);
    assert.equal(env.run(.1), 1);
    assert.deepEqual([env.container.dataset.modelLoaded, env.container.dataset.model], ['true', figure]);
  };
  lose();
  load(env);
  comesBack('male');
  // The profile's sex changes while the context is lost, in a deployment with two models.
  lose();
  env.controller.setFigure('female');
  await tick();
  load(env);
  comesBack('female');
});

test('a figure covered with visibility: hidden stops its loop and goes on when it is uncovered', async t => {
  const env = await environment(t, { motion: true });
  load(env);
  assert.ok(env.run(1) > 0);
  env.container.covered = true;
  assert.equal(env.run(1), 0);
  assert.equal(env.renderer.frame, null, 'no loop runs behind a card');
  env.controller.setBodyMetrics({ shape: [.1, 0, 0, 0] });
  assert.equal(env.renderer.frame, null, 'a change waits too');
  env.container.covered = false;
  env.resize();
  assert.ok(env.run(1) > 0);
});

test('a figure clipped by its scrolling panel holds drawing and the guest clock until it is visible', async t => {
  const env = await environment(t, { motion: true });
  load(env);
  let calls = 0;
  env.controller.follow(() => { calls++; });
  assert.ok(env.run(.5) > 0);
  assert.ok(calls > 0);
  env.intersect(0);
  assert.equal(env.container.checkVisibility(), true, 'the stage still has a visible CSS box');
  assert.equal(env.renderer.frame, null, 'even an edge touching the scrollport draws nothing');
  const before = calls;
  env.controller.setMotion(false);
  env.controller.setBodyMetrics({ shape: [.1, 0, 0, 0] });
  assert.deepEqual([env.run(2), calls], [0, before]);
  env.intersect(.01);
  assert.equal(env.run(.5), 1, 'a visible part wakes one pending still frame');
  assert.ok(calls > before);
  env.controller.dispose();
  assert.equal(env.observed, null);
});

test('a layer over the whole figure holds it until it closes; one that leaves a part in view does not', async t => {
  const env = await environment(t, { motion: true });
  load(env);
  env.run(1);
  const sheet = { left: 10, top: 90, right: 380, bottom: 820 };
  env.layers({ ...sheet, left: 100 });
  assert.ok(env.run(1) > 0, 'a part of the figure is in view');
  env.layers({ ...sheet, left: 100 }, sheet);
  assert.equal(env.renderer.frame, null, 'released as the layer opens');
  env.controller.setBodyMetrics({ shape: [.1, 0, 0, 0] });
  assert.equal(env.run(1), 0);
  env.layers();
  assert.ok(env.run(1) > 0, 'the closing layer wakes it');
  env.layers(sheet);
  env.doc.layers = [];
  env.win.emit('resize');
  assert.ok(env.run(1) > 0, 'a window that moved the layer away wakes it too');
  env.controller.dispose();
  env.layers();
  assert.equal(env.renderer.frame, null);
});

test('a browser without checkVisibility goes by the layout box: the figure moves, and rests without one', async t => {
  const env = await environment(t, { motion: true });
  let boxed = true;
  Object.assign(env.container, { checkVisibility: undefined, getClientRects: () => (boxed ? [{}] : []) });
  load(env);
  assert.ok(env.run(1) > 0);
  assert.equal(env.container.dataset.modelLoaded, 'true');
  boxed = false;
  assert.equal(env.run(1), 0);
  assert.equal(env.renderer.frame, null);
});

test('setFigure releases the shown model, fetches only the other one and ignores a stale arrival', async t => {
  const env = await environment(t);
  const first = load(env);
  const dispose = t.mock.method(first.meshes[0].geometry, 'dispose');
  env.controller.setFigure('female');
  env.controller.setFigure('female');
  await tick();
  assert.deepEqual(env.requests.map(request => request.url), [URLS.male, URLS.female]);
  assert.equal(dispose.mock.callCount(), 1);
  assert.equal(env.container.dataset.modelLoaded, undefined);
  env.controller.setFigure('other');
  await tick();
  const stale = athlete(THREE), staleDispose = t.mock.method(stale.meshes[0].geometry, 'dispose');
  env.requests[1].complete({ scene: stale.scene });
  assert.equal(staleDispose.mock.callCount(), 1, 'the female model arriving after the switch back is released');
  load(env);
  assert.equal(env.container.dataset.model, 'male');
});

test('model failure and missing WebGL keep the silhouette and every method callable', async t => {
  const failed = await environment(t);
  failed.request.fail(new Error('synthetic 404'));
  assert.ok(!failed.classes.has('model-loading'));
  assert.equal(failed.renderer.domElement.remove.mock.callCount(), 1);
  const none = await environment(t, { unavailable: true });
  assert.ok(!none.classes.has('model-loading'));
  for (const method of ['setMotion', 'setBodyMetrics', 'setFigure', 'setViewing', 'setLight', 'dispose']) none.controller[method]();
  assert.deepEqual([failed.controller.follow(() => {}), none.controller.follow(() => {})], [false, false], 'no clock to lend');
});

test('a decoded scene with a missing photo texture keeps the silhouette and is released', async t => {
  const env = await environment(t, { motion: true });
  const model = athlete(THREE);
  model.meshes[2].material.map = null; // GLTFLoader can return a scene after one image fails to decode.
  const releases = model.meshes.map(mesh => t.mock.method(mesh.geometry, 'dispose'));
  load(env, model);
  assert.equal(env.run(1), 0);
  assert.equal(env.container.dataset.modelLoaded, undefined);
  assert.equal(env.container.dataset.modelFailed, 'true');
  assert.ok(!env.classes.has('model-loading'));
  assert.equal(env.renderer.domElement.remove.mock.callCount(), 1);
  assert.ok(releases.every(release => release.mock.callCount() === 1));
});

test('pagehide disposes the viewer and releases a model that arrives afterwards', async t => {
  const env = await environment(t);
  env.win.emit('pagehide');
  assert.equal(env.renderer.forceContextLoss.mock.callCount(), 1);
  assert.equal(env.observer.disconnect.mock.callCount(), 1);
  const late = athlete(THREE), dispose = t.mock.method(late.meshes[0].geometry, 'dispose');
  env.request.complete({ scene: late.scene });
  assert.equal(dispose.mock.callCount(), 1);
  assert.equal(env.container.dataset.modelLoaded, undefined);
});

test('a figure the manifest does not list keeps the still silhouette and never shows the other athlete', async t => {
  const env = await environment(t, { figure: 'female', manifest: { male: 'atlas-male.glb' } });
  assert.deepEqual(env.manifestRequests, ['/models/figures.json']);
  assert.deepEqual(env.requests, [], 'no model is fetched for an absent figure');
  assert.equal(env.container.dataset.figureMissing, 'true');
  assert.equal(env.container.attributes.get('aria-labelledby'), 'figure-note', 'the stage is named by the line that says so');
  assert.ok(env.classes.has('model-fallback') && !env.classes.has('model-loading'), 'the silhouette stands still, without the loading pulse');
  assert.equal(env.container.dataset.modelLoaded, undefined);
  assert.equal(env.run(1), 0, 'nothing is drawn');
  env.controller.setFigure('male');
  await tick();
  assert.deepEqual(env.requests.map(request => request.url), [URLS.male]);
  assert.equal(env.container.dataset.figureMissing, undefined);
  assert.equal(env.container.attributes.has('aria-labelledby'), false, 'the stage has its own name again');
  assert.ok(env.classes.has('model-loading'), 'the silhouette is the loading state again until the model is drawn');
  load(env);
  assert.equal(env.container.dataset.model, 'male');
  env.controller.setFigure('female');
  await tick();
  assert.equal(env.container.dataset.modelLoaded, undefined, 'the male athlete is not kept for the female profile');
  assert.equal(env.container.dataset.figureMissing, 'true');
  assert.equal(env.requests.length, 1);
});

test('switching a drawn model to an absent figure clears the render list without an empty draw', async t => {
  const env = await environment(t, { manifest: { male: 'atlas-male.glb' } });
  const model = athlete(THREE);
  const bitmap = new SyntheticBitmap(), close = t.mock.method(bitmap, 'close');
  const map = model.meshes[0].material.map;
  map.image = model.meshes[3].material.map.image = bitmap;
  model.meshes[2].material.map = map;
  const disposeMap = t.mock.method(map, 'dispose');
  load(env, model);
  const release = t.mock.method(model.meshes[0].geometry, 'dispose');
  assert.equal(env.run(.5), 1);
  assert.ok([...env.cached.values()].flat().includes(model.meshes[0]));
  const passes = env.renderer.render.mock.callCount();
  env.controller.setFigure('female');
  await tick();
  assert.equal(env.container.dataset.figureMissing, 'true');
  assert.equal(env.renderer.renderLists.dispose.mock.callCount(), 1);
  assert.equal(env.cached.size, 0);
  assert.equal(release.mock.callCount(), 1);
  assert.equal(disposeMap.mock.callCount(), 1, 'a shared texture is disposed once');
  assert.equal(close.mock.callCount(), 1, 'distinct textures can share the same bitmap');
  assert.equal(env.run(1), 0);
  assert.equal(env.renderer.render.mock.callCount(), passes);
  assert.deepEqual(env.requests.map(request => request.url), [URLS.male]);
});

test('an unreadable manifest keeps the silhouette like a failed model', async t => {
  const env = await environment(t, { manifest: null });
  assert.deepEqual(env.requests, []);
  assert.ok(!env.classes.has('model-loading'));
  assert.equal(env.renderer.domElement.remove.mock.callCount(), 1);
});

// The motion preference is kept apart from "hidden or no layout box": on phones the overview's
// cards are tabs, and the System page's switch is used while the profile tab is not shown.
for (const hide of ['the page is hidden', 'the panel has no box']) {
  test(`motion switched off while ${hide} leaves a still figure when it is shown again`, async t => {
    const env = await environment(t, { motion: true });
    load(env);
    env.run(1);
    const away = value => {
      if (hide === 'the page is hidden') { env.doc.hidden = value; env.doc.emit('visibilitychange'); }
      else { env.container.boxed = !value; env.resize(); }
    };
    away(true);
    env.controller.setMotion(false);
    away(false);
    env.run(5);
    assert.equal(env.container.dataset.figurePhase, 'still');
    assert.equal(env.renderer.frame, null, 'no loop runs for a still figure');
  });
  test(`motion switched on while ${hide} animates when it is shown again`, async t => {
    const env = await environment(t, { motion: false });
    load(env);
    env.run(1);
    const away = value => {
      if (hide === 'the page is hidden') { env.doc.hidden = value; env.doc.emit('visibilitychange'); }
      else { env.container.boxed = !value; env.resize(); }
    };
    away(true);
    env.controller.setMotion(true);
    assert.equal(env.run(1), 0, 'nothing draws while it cannot be seen');
    away(false);
    env.run(3);
    assert.equal(env.container.dataset.figureSweeps, '1', 'it starts over: one breath, then the transition');
  });
}

test('changing the figure releases both skin-weight variants and every bone texture', async t => {
  const env = await environment(t, { motion: true });
  const first = athlete(THREE);
  const sleeves = first.meshes.filter(mesh => ['core', 'leg_L'].includes(mesh.name));
  const skin = ({ geometry }) => [geometry.attributes.skinWeight, geometry.attributes.skinIndex];
  const original = sleeves.map(skin), released = new Map();
  load(env, first);
  for (const mesh of sleeves) mesh.geometry.addEventListener('dispose', ({ target }) => {
    released.set(mesh, new Set(Object.values(target.attributes)));
  });
  const textures = first.meshes.filter(mesh => mesh.visible).map(({ skeleton }) => {
    skeleton.computeBoneTexture(); // The renderer double does not allocate textures on its own.
    return t.mock.method(skeleton.boneTexture, 'dispose');
  });
  env.run(.5);
  const repaired = sleeves.map(skin);
  env.controller.setFigure('female');
  await tick();
  sleeves.forEach((mesh, i) => {
    const pair = [...original[i], ...repaired[i]];
    assert.equal(new Set(pair).size, 4, mesh.name);
    assert.ok(pair.every(attribute => released.get(mesh)?.has(attribute)), `${mesh.name} releases both original and repaired skin attributes`);
  });
  assert.ok(textures.every(texture => texture.mock.callCount() === 1), 'each allocated bone texture is disposed once');
});

test('the figure and the stripes are drawn below the panel heading laid over the stage', async t => {
  // The heading ends 30 px into the 500 px stage: 6 px more are left free.
  const env = await environment(t, { figure: 'male', heading: { top: 100, bottom: 130 } });
  load(env);
  assert.deepEqual(env.renderer.setSize.mock.calls.at(-1).arguments, [300, 500, false], 'the canvas keeps the panel size');
  assert.deepEqual(env.renderer.setViewport.mock.calls.at(-1).arguments, [0, 0, 300, 464], 'drawing stops 36 px below the top');
  const view = projection({ w: 300, h: 464, mid: .905, stature: 1.81 });
  const centre = parseFloat(env.style.get('--figure-y')), height = parseFloat(env.style.get('--figure-h'));
  assert.equal(centre, 36 + view.base - view.sy / 2);
  assert.ok(centre - height / 2 > 36, `the head (${centre - height / 2} px) starts below the heading band`);
  const none = await environment(t, { figure: 'male', heading: { top: 0, bottom: 90 } });
  assert.deepEqual(none.renderer.setViewport.mock.calls.at(-1).arguments, [0, 0, 300, 500], 'a heading above the stage costs nothing');
  const tall = await environment(t, { figure: 'male', heading: { top: 100, bottom: 400 } });
  assert.deepEqual(tall.renderer.setViewport.mock.calls.at(-1).arguments, [0, 0, 300, 400], 'at most a fifth of the stage is given up');
});

test('a region light is drawn once on a still figure, named on the stage, and gone with a missing value', async t => {
  const env = await environment(t);
  assert.equal(typeof env.request?.complete, 'function');
  env.request.complete({ scene: athlete(THREE).scene });
  env.run(.1);
  assert.equal(env.run(.5), 0, 'the still figure rests');
  env.controller.setLight({ region: 'heart', value: 58 });
  assert.deepEqual([env.container.dataset.figureLight, env.container.dataset.figureReading], ['heart', '58']);
  assert.equal(env.run(.5), 1, 'one frame for the light, then rest');
  env.controller.setLight({ region: 'heart', value: 58 });
  assert.equal(env.run(.5), 0, 'the same light again is not drawn');
  env.controller.setLight({ region: 'steps', value: 4000, day: true });
  assert.equal(env.container.dataset.figureLight, 'day');
  env.run(.1);
  env.controller.setLight({ region: 'steps', value: null });
  assert.equal('figureLight' in env.container.dataset, false);
  assert.equal(env.run(.5), 1);
});

test('the clock is lent at 60 calls a second at most, draws only what changes and is held out of sight', async t => {
  const env = await environment(t);
  load(env);
  env.run(1);
  let calls = 0;
  assert.equal(env.controller.follow(() => { calls++; }), true);
  assert.equal(env.run(1, 144), 0, 'a guest alone draws nothing');
  assert.ok(calls >= 55 && calls <= 61, `calls in 1 s at 144 Hz: ${calls}`);
  env.controller.setBodyMetrics({ shape: [.1, 0, 0, 0] });
  assert.equal(env.run(.5), 1);
  env.doc.hidden = true;
  env.doc.emit('visibilitychange');
  calls = 0;
  env.run(1);
  assert.deepEqual([calls, env.renderer.frame], [0, null]);
  env.doc.hidden = false;
  env.doc.emit('visibilitychange');
  env.run(.2);
  assert.ok(calls > 0);
  for (const [away, back] of [
    [() => { env.doc.focus = false; env.win.emit('blur'); }, () => { env.doc.focus = true; env.win.emit('focus'); }],
    [() => { env.container.covered = true; }, () => { env.container.covered = false; env.resize(); }],
  ]) {
    away();
    calls = 0;
    env.run(1);
    assert.deepEqual([calls, env.renderer.frame], [0, null], 'an unfocused window or a covered figure holds it too');
    back();
    env.run(.2);
    assert.ok(calls > 0, 'and it goes on');
  }
  env.controller.follow(null);
  assert.equal(env.run(1), 0);
  assert.equal(env.renderer.frame, null, 'given back: the still figure rests');
});

test('a lost GPU context and a failed model tell the guest of the clock, once', async t => {
  const env = await environment(t);
  load(env);
  const heard = [];
  env.controller.follow(time => heard.push(time));
  env.run(.2);
  env.renderer.domElement.emit('webglcontextlost', { preventDefault() {} });
  env.run(.2);
  assert.equal(heard.filter(time => time === null).length, 1);
  assert.equal(heard.at(-1), null);
  assert.equal(env.controller.follow(time => heard.push(time)), true, 'and it can come back');
  assert.equal(env.renderer.frame, null, 'but no frame clock runs without a context');
  env.renderer.domElement.emit('webglcontextrestored');
  env.run(.2);
  assert.notEqual(heard.at(-1), null);
  const failed = await environment(t), last = [];
  failed.controller.follow(time => last.push(time));
  failed.request.fail(new Error('synthetic 404'));
  assert.deepEqual([last, failed.controller.follow(() => {})], [[null], false]);
});

test('the clock is lent without a figure too', async t => {
  const env = await environment(t, { figure: 'female', manifest: { male: 'atlas-male.glb' } });
  let calls = 0;
  env.controller.follow(() => { calls++; });
  assert.equal(env.run(.5), 0);
  assert.ok(calls > 20);
  env.controller.follow(null);
  assert.equal(env.renderer.frame, null);
});
