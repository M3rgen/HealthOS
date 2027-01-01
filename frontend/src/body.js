// The body viewer: the Atlas 18 athlete in the profile panel. It owns the WebGL renderer, loads the
// one figure the profile's sex asks for, and lets it breathe with the upward stripe transition about
// every 15.6 s (atlas-rhythm.js). The motion preference off or reduced motion means a still figure.
// A lost GL context shows the page's silhouette until the browser restores it.
import { WebGLRenderer } from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { MeshoptDecoder } from 'three/addons/libs/meshopt_decoder.module.js';
import { prepareFigure } from './atlas-figure.js';
import { headingInset, publishFrame, projection } from './atlas-frame.js';
import { THEME_EVENT, readInks } from './atlas-inks.js';
import { cleanLight, sameLight } from './atlas-light.js';
import { createLoop } from './atlas-loop.js';
import { cleanFigure, fetchManifest } from './atlas-models.js';
import { createRhythm } from './atlas-rhythm.js';
import { shapeOf } from './atlas-shape.js';
import { createStage } from './atlas-stage.js';
import './body.css';

/** @typedef {import('./atlas-models.js').Figure} Figure */
/** @typedef {import('./atlas-models.js').FigureFiles} FigureFiles */
/** @typedef {import('./atlas-shape.js').ShapeInput} ShapeInput */
/**
 * The viewer the loader (body-loader.js) drives. `setLight` lights the head, chest or feet (null:
 * none); `setViewing` holds the transitions while a review is shown, as a lit region also does;
 * `follow` lends the figure's clock to the review and says whether there is one.
 * @typedef {{setMotion: (value: boolean) => void, setBodyMetrics: (input: ShapeInput) => void,
 *   setFigure: (figure: Figure) => void, setViewing: (value: boolean) => void,
 *   setLight: (light: import('./atlas-light.js').Light | null) => void,
 *   follow: (tick: import('./atlas-loop.js').Guest | null) => boolean, dispose: () => void}} BodyViewer
 */
/** @typedef {ReturnType<typeof createStage>} Stage */
/** @typedef {import('./atlas-loop.js').LoopFlags} Flags */

// Data the owner reads (the prototype's tiles, log, date and dialog): pointer, keys or scrolling
// there keep the next transition away for 8 s.
const READING = '.metric-cards, .trend-card, #history-panel, #header-date, #date-calendar, dialog';
const READING_EVENTS = ['pointermove', 'pointerdown', 'keydown', 'focusin', 'wheel', 'scroll'];

/**
 * Without WebGL or a model, the page's own silhouette (index.html) stays as a still picture.
 * @param {HTMLElement} container @param {boolean} [failed] @returns {BodyViewer}
 */
function staticFallback(container, failed = false) {
  if (failed) container.dataset.modelFailed = 'true';
  container.querySelector('.model-loading')?.classList.remove('model-loading'); // the canvas is gone or never came
  return { setMotion() {}, setBodyMetrics() {}, setFigure() {}, setViewing() {}, setLight() {}, follow: () => false, dispose() {} };
}

/**
 * Releases a model's buffers, textures and decoded images. three frees only the attributes a geometry holds when it is
 * disposed, so the skin-weight pair not attached at that moment (atlas-bind.js) is attached under
 * spare names first; skeletons free their bone textures.
 * @param {any} root a three.js object
 */
function disposeTree(root) {
  const materials = new Set(), textures = new Set(), bitmaps = new Set();
  root.traverse((/** @type {any} */ node) => {
    if (!node.isMesh) return;
    const variants = node.geometry.userData.skinVariants ?? [];
    variants.forEach((/** @type {any} */ attribute, /** @type {number} */ i) => node.geometry.setAttribute(`skinVariant${i}`, attribute));
    node.geometry.dispose();
    node.skeleton?.dispose();
    for (const material of [node.material].flat()) materials.add(material);
  });
  for (const material of materials) {
    for (const value of Object.values(material)) if (value?.isTexture) textures.add(value);
    material.dispose();
  }
  for (const texture of textures) {
    texture.dispose();
    if (typeof ImageBitmap !== 'undefined' && texture.image instanceof ImageBitmap) bitmaps.add(texture.image);
  }
  for (const bitmap of bitmaps) bitmap.close();
}

// The product's cap: never more than 1.75 device pixels per CSS pixel, and 1 where the screen has 1.
const pixelRatio = () => Math.min(window.devicePixelRatio || 1, 1.75);

/**
 * The page's silhouette as a still picture (an absent figure) or as the loading state that fades
 * once a model is drawn. An absent figure is also named by the line under it (#figure-note), which
 * the page's CSS shows then. @param {HTMLElement} container @param {boolean} still
 */
function silhouette(container, still) {
  container.querySelector('.model-fallback')?.classList.toggle('model-loading', !still);
  if (still) {
    container.dataset.figureMissing = 'true';
    container.setAttribute('aria-labelledby', 'figure-note');
  } else {
    delete container.dataset.figureMissing;
    container.removeAttribute('aria-labelledby');
  }
}

/**
 * Which figure is shown, and swapping it: the shown model is dropped and the silhouette covers the
 * canvas until the next one has loaded. A figure the manifest does not list (atlas-models.js) keeps
 * the still silhouette; the other athlete never stands in. A model that arrives after another was
 * asked for, or after the viewer was disposed, is released unused. An unreadable manifest or a
 * missing or invalid model calls onFailed.
 * @param {{container: HTMLElement, stage: Stage, flags: Flags, files: Promise<FigureFiles>, onLoaded: () => void, onFailed: () => void}} parts
 */
function createFigureSwitch({ container, stage, flags, files, onLoaded, onFailed }) {
  /** @type {Figure} */
  let shown = 'male';
  let request = 0;
  /** @type {any} */
  let model = null;
  const uniforms = { ...stage.motion, modelLight: stage.uniforms.modelLight, modelShadow: stage.uniforms.modelShadow };
  function release() {
    if (model) { disposeTree(model); model = null; }
    flags.loaded = false;
    delete container.dataset.modelLoaded;
    delete container.dataset.model;
    delete container.dataset.figureRig;
  }
  /** @param {any} root @param {Figure} figure */
  function arrive(root, figure) {
    const { rig } = prepareFigure(root, { female: figure === 'female', uniforms });
    stage.show({ root, rig }, figure);
    container.dataset.model = figure;
    container.dataset.figureRig = rig ? 'atlas' : 'none';
    flags.loaded = true;
    onLoaded();
  }
  /** @param {string} url @param {Figure} figure @param {() => boolean} current */
  function fetchModel(url, figure, current) {
    // The meshopt decoder is bundled from three (WebAssembly, so the CSP needs 'wasm-unsafe-eval').
    new GLTFLoader().setMeshoptDecoder(MeshoptDecoder).load(url, (/** @type {{scene: any}} */ { scene }) => {
      if (!current()) { disposeTree(scene); return; }
      model = scene;
      try { arrive(scene, figure); } catch { onFailed(); }
    }, undefined, () => { if (current()) onFailed(); });
  }
  return {
    get shown() { return shown; },
    /** @param {Figure} figure */
    show(figure) {
      if (model) { stage.show(null, shown); release(); }
      shown = figure;
      const ticket = ++request;
      const current = () => ticket === request && !flags.disposed;
      files.then(urls => {
        if (!current()) return;
        const url = urls[figure];
        silhouette(container, !url);
        if (url) fetchModel(url, figure, current);
      }, () => { if (current()) onFailed(); });
    },
    dispose: release,
  };
}

/**
 * The canvas goes blank while the GPU context is gone; the HTML silhouette underneath stands in
 * until the figure is drawn again.
 * @param {any} renderer @param {HTMLElement} container @param {Flags} flags
 * @param {{stage: Stage, loop: ReturnType<typeof createLoop>}} parts
 */
function watchContext(renderer, container, flags, { stage, loop }) {
  /** @param {Event} event */
  function onLost(event) {
    event.preventDefault(); // Without this the browser never restores the context.
    flags.contextLost = true;
    container.dataset.contextLost = 'true'; // A still silhouette: nothing is loading.
    delete container.dataset.modelLoaded;
    loop.dismiss();
    loop.sync();
  }
  function onRestored() {
    flags.contextLost = false;
    delete container.dataset.contextLost;
    stage.invalidate();
    loop.invalidate();
  }
  renderer.domElement.addEventListener('webglcontextlost', onLost);
  renderer.domElement.addEventListener('webglcontextrestored', onRestored);
  return () => {
    renderer.domElement.removeEventListener('webglcontextlost', onLost);
    renderer.domElement.removeEventListener('webglcontextrestored', onRestored);
    delete container.dataset.contextLost;
  };
}

/**
 * Page events the figure follows: its size, a card that covers it, the theme, focus, visibility,
 * reduced motion and data reading. Returns the function that removes them all.
 * @param {{container: HTMLElement, canvas: HTMLElement, stage: Stage, loop: ReturnType<typeof createLoop>,
 *   flags: Flags, rhythm: ReturnType<typeof createRhythm>, reduced: MediaQueryList, onTheme: () => void}} parts
 */
function watchPage({ container, canvas, stage, loop, flags, rhythm, reduced, onTheme }) {
  const place = () => { if (stage.ready) publishFrame(container, projection(stage.view), stage.inset); };
  // The panel heading lies over the top of the stage; the figure is framed below it.
  const heading = container.parentElement?.querySelector(':scope > h2');
  const resize = new ResizeObserver(() => {
    stage.resize(container.clientWidth, container.clientHeight, pixelRatio(), headingInset(container, heading));
    place();
    loop.invalidate(); // Also stops or wakes the loop when a tab or a card hides or reveals the figure.
  });
  resize.observe(container);
  resize.observe(canvas); // It loses its box under a card that covers the figure (trend-card.css).
  // Every layer that can cover the figure (atlas-loop.js) sets one of these as it opens, closes or is
  // moved (the history's handle, Umay with the keyboard). It only asks again whether to draw.
  const layers = new MutationObserver(loop.sync);
  layers.observe(document.body, { subtree: true, attributeFilter: ['open', 'inert', 'style'] });
  const focus = () => { flags.focused = document.hasFocus(); loop.sync(); };
  const motionChange = () => { if (!loop.plain()) rhythm.restart(); loop.invalidate(); };
  /** @param {Event} event */
  const read = event => { if (event.target instanceof Element && event.target.closest(READING)) rhythm.note(); };
  const listeners = /** @type {[EventTarget, string, EventListener][]} */ ([
    [document, THEME_EVENT, onTheme], [window, 'focus', focus], [window, 'blur', focus], [window, 'resize', loop.sync],
    [document, 'visibilitychange', loop.sync], [reduced, 'change', motionChange],
    ...READING_EVENTS.map(type => [document, type, read]),
  ]);
  for (const [target, type, listener] of listeners) target.addEventListener(type, listener, { capture: true, passive: true });
  return {
    place,
    stop() {
      resize.disconnect();
      layers.disconnect();
      for (const [target, type, listener] of listeners) target.removeEventListener(type, listener, { capture: true });
    },
  };
}

/**
 * A transparent, low-power canvas in the stage, or null without WebGL. No preserved drawing buffer:
 * the figure is redrawn whenever it changes.
 * @param {HTMLElement} container @returns {any} three.js WebGLRenderer
 */
function createRenderer(container) {
  let renderer;
  try { renderer = new WebGLRenderer({ antialias: true, alpha: true, powerPreference: 'low-power' }); }
  catch { return null; }
  renderer.setClearColor(0x000000, 0);
  container.append(renderer.domElement);
  return renderer;
}

/**
 * The lit region and the review share the rhythm's hold: the stripes wait while either is shown.
 * An inspected trend day is a passing light and holds nothing. The stage's dataset names the light.
 * @param {{container: HTMLElement, stage: Stage, rhythm: ReturnType<typeof createRhythm>, loop: ReturnType<typeof createLoop>}} parts
 */
function createLights({ container, stage, rhythm, loop }) {
  let review = false, held = false;
  /** @type {import('./atlas-light.js').Light | null} */
  let shown = null;
  const hold = () => rhythm.setViewing(review || held);
  return {
    /** @param {boolean} value */
    setViewing(value) { review = value; hold(); },
    /** @param {import('./atlas-light.js').Light | null} value */
    setLight(value) {
      const light = cleanLight(value);
      // Every poll and every blur sends the light again; only a changed one is drawn.
      if (sameLight(light, shown)) return;
      stage.light = shown = light;
      held = Boolean(light && !light.day);
      hold();
      if (light) Object.assign(container.dataset, { figureLight: light.day ? 'day' : light.region, figureReading: String(light.value) });
      else { delete container.dataset.figureLight; delete container.dataset.figureReading; }
      loop.invalidate();
    },
  };
}

/**
 * @param {HTMLElement} container @param {boolean} motionEnabled
 * @param {Figure} [initialFigure] 'male' (default) or 'female'
 * @returns {BodyViewer}
 */
export function createBody(container, motionEnabled, initialFigure = 'male') {
  delete container.dataset.modelFailed;
  const renderer = createRenderer(container);
  if (!renderer) return staticFallback(container);

  /** @type {Flags} */
  const flags = { disposed: false, loaded: false, contextLost: false, motion: motionEnabled, focused: document.hasFocus() };
  const stage = createStage(renderer), rhythm = createRhythm();
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  stage.paint(readInks());
  const loop = createLoop({
    renderer, container, rhythm, flags, reduced,
    draw: (t, plain) => stage.render({ t, plain, clock: plain ? 0 : rhythm.live }),
    held: () => document.querySelector('dialog[open]') !== null,
    breathes: () => stage.breathes,
  });
  const page = watchPage({
    container, canvas: renderer.domElement, stage, loop, flags, rhythm, reduced,
    onTheme() { stage.paint(readInks()); loop.invalidate(); },
  });
  /** The figure's own size may have changed: publish its frame and draw it. */
  const stand = () => { page.place(); loop.invalidate(); };
  const figures = createFigureSwitch({
    container, stage, flags, files: fetchManifest(),
    onLoaded: stand,
    onFailed() { dispose(); staticFallback(container, true); },
  });
  const lights = createLights({ container, stage, rhythm, loop });
  const stopWatchingContext = watchContext(renderer, container, flags, { stage, loop });
  figures.show(cleanFigure(initialFigure));

  function dispose() {
    if (flags.disposed) return;
    flags.disposed = true;
    loop.stop();
    page.stop();
    stopWatchingContext();
    figures.dispose();
    stage.dispose();
    // dispose() alone leaves the WebGL context to the garbage collector, and a browser allows only
    // about 16 at once: back/forward restores build a new one each time.
    renderer.forceContextLoss();
    renderer.dispose();
    renderer.domElement.remove();
    window.removeEventListener('pagehide', dispose);
  }
  window.addEventListener('pagehide', dispose);

  return {
    /**
     * The motion preference (false under reduced motion). A hidden page or a panel without a box
     * only holds the clock; it never reaches here, so the preference is always kept.
     * @param {boolean} value
     */
    setMotion(value) {
      const wasStill = loop.plain();
      flags.motion = value;
      if (wasStill && !loop.plain()) rhythm.restart();
      loop.invalidate();
    },
    /**
     * Shapes the athlete by a day's profile values, relative to a reference record (atlas-shape.js),
     * or by a ready shape between two days.
     * A still figure is drawn once when the shape changed and not at all when it did not, so a
     * refresh with the same values costs nothing.
     * @param {ShapeInput} input
     */
    setBodyMetrics(input) { if (!flags.disposed && stage.setShape(input.shape ?? shapeOf(input))) stand(); },
    /** Shows the 'male' or 'female' athlete; anything else means 'male'. @param {Figure} value */
    setFigure(value) {
      const next = cleanFigure(value);
      if (next === figures.shown || flags.disposed) return;
      figures.show(next);
      loop.invalidate();
    },
    ...lights,
    follow: tick => { if (!flags.disposed) loop.follow(tick); return !flags.disposed; },
    dispose,
  };
}
