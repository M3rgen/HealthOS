// The 3D body viewer: owns the WebGL renderer and its loop, loads the model and animates morphs,
// camera fit and rotation. A lost GL context shows the silhouette until the browser restores it.
import { NeutralToneMapping, SRGBColorSpace, VSMShadowMap, WebGLRenderer } from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { MeshoptDecoder } from 'three/addons/libs/meshopt_decoder.module.js';
import { createSkinDetail } from './body-detail.js';
import { metricsToMorphs, DEFAULT_NORMAL_RELIEF, figureOf } from './body-metrics.js';
import { MORPHS, prepareModel } from './body-model.js';
import { createMorphAnimator } from './body-morphs.js';
import { createClock, TWEEN_MS } from './body-pose.js';
import { createStage } from './body-scene.js';
import { createShape } from './body-shape.js';
import { cleanPose } from './pose-choice.js';
import { createSkinUniforms } from './body-skin.js';
import './body.css';

// Preserve the public viewer API while keeping profile calculations independent of three.js.
export { metricsToMorphs, DEFAULT_NORMAL_RELIEF, normalReliefScale } from './body-metrics.js';

// Locally bundled body models, one per figure (see public/models/PROVENANCE.md). glTF Y-up, feet at
// y=0, facing +Z, 1.75 m at basis, carrying the morph targets below on every deforming mesh, a
// 31-joint skin and the five named poses as one-key animations (body-pose.js).
// Meshopt-compressed (EXT_meshopt_compression + KHR_mesh_quantization, WebP textures); the file
// names carry a content hash so /models can be cached as immutable. Rename one when its model changes.
// Only the shown figure is fetched.
/** @type {Readonly<Record<import('./body-metrics.js').Figure, string>>} */
const MODEL_URLS = Object.freeze({
  male: '/models/body-male.c32cbaac.glb',
  female: '/models/body-female.ad0140c7.glb',
});
const START_TURN = .35; // front three-quarter view (radians)
// The side profile stands still, turned a little toward the camera (the pose itself faces +X).
const SIDE_TURN = -.35;

/** @typedef {import('./body-metrics.js').BodyMetrics} BodyMetrics */
/** @typedef {import('./body-metrics.js').Figure} Figure */
/** @typedef {import('./pose-choice.js').Pose} Pose */
/**
 * @typedef {{setMotion: (value: boolean) => void, setBodyMetrics: (metrics: BodyMetrics) => void,
 *   setFigure: (figure: Figure) => void, setPose: (pose: Pose) => void, dispose: () => void}} BodyViewer
 */
/** @typedef {{disposed: boolean, loaded: boolean, contextLost: boolean, dirty: boolean}} ViewerFlags */
/** @typedef {ReturnType<typeof createStage>} Stage */
/** @typedef {ReturnType<typeof createMorphAnimator>} MorphAnimator */

/**
 * Without WebGL or a model, the page's own silhouette (index.html) stays as a still picture.
 * @param {HTMLElement} container @returns {BodyViewer}
 */
function staticFallback(container) {
  container.querySelector('.model-loading')?.classList.remove('model-loading'); // the canvas is gone or never came
  return { setMotion() {}, setBodyMetrics() {}, setFigure() {}, setPose() {}, dispose() {} };
}

/** @param {import('./body-types').Object3D} root a three.js object */
function disposeTree(root) {
  root.traverse((/** @type {import('./body-types').ModelNode} */ node) => {
    if (!node.isMesh) return;
    node.geometry.dispose();
    for (const material of [node.material].flat()) {
      for (const value of Object.values(material))
        if ((/** @type {Partial<import('./body-types').Texture> | null} */ (value))?.isTexture) /** @type {import('./body-types').Texture} */ (value).dispose();
      material.dispose();
    }
  });
}

const pixelRatio = () => Math.min(window.devicePixelRatio || 1, 1.75);

/** @param {import('./body-types').Renderer} renderer three.js WebGLRenderer */
function configureRenderer(renderer) {
  renderer.setPixelRatio(pixelRatio());
  renderer.setClearColor(0x000000, 0);
  renderer.outputColorSpace = SRGBColorSpace;
  // Khronos PBR Neutral keeps the painted skin hue (ACES pushed it orange); exposure keeps forehead and
  // shoulder highlights below clipping while the shadow side stays lifted off the #181814 page.
  renderer.toneMapping = NeutralToneMapping;
  renderer.toneMappingExposure = .88;
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = VSMShadowMap; // smooth penumbrae; jittered PCF combed grazing skin
}

/**
 * Fetches one figure. A missing or invalid model calls onFailed instead (the silhouette stays).
 * `current()` is false once another figure was asked for or the viewer was disposed; a model that
 * arrives then is released unused.
 * @param {object} parts
 * @param {Figure} parts.figure
 * @param {HTMLElement} parts.container
 * @param {Stage} parts.stage
 * @param {import('./body-types').SkinUniforms} parts.skinUniforms
 * @param {import('./body-model.js').Figure} parts.parts
 * @param {ViewerFlags} parts.flags
 * @param {MorphAnimator} parts.morphs
 * @param {() => boolean} parts.current
 * @param {(model: import('./body-types').Object3D) => void} parts.onLoaded
 * @param {() => void} parts.onFailed
 */
function loadFigure({ figure, container, stage, skinUniforms, parts, flags, morphs, current, onLoaded, onFailed }) {
  const { normalizer } = stage;
  // The meshopt decoder is bundled from three (WebAssembly, so the CSP needs 'wasm-unsafe-eval').
  new GLTFLoader().setMeshoptDecoder(MeshoptDecoder).load(MODEL_URLS[figure], (/** @type {{scene: any, animations?: any[]}} */ { scene: model, animations = [] }) => {
    if (!current()) { disposeTree(model); return; }
    const { relief, found } = prepareModel(model, { normalizer, skinUniforms, figure: parts });
    morphs.attach(model, animations);
    morphs.setRelief(relief);
    container.dataset.model = figure;
    container.dataset.morphTargets = [...found].join(',');
    if (found.size !== MORPHS.length) {
      console.warn('Missing morph targets', MODEL_URLS[figure], MORPHS.filter(name => !found.has(name)));
    }
    normalizer.add(model);
    onLoaded(model);
    flags.loaded = true;
    morphs.refresh();
    container.dataset.modelLoaded = 'true';
  }, undefined, () => {
    if (current()) onFailed();
  });
}

/**
 * The canvas goes blank while the GPU context is gone; the HTML silhouette underneath stands in.
 * @param {import('./body-types').Renderer} renderer three.js WebGLRenderer @param {HTMLElement} container @param {Stage} stage @param {ViewerFlags} flags
 */
function watchContext(renderer, container, stage, flags) {
  /** @param {Event} event */
  function onLost(event) {
    event.preventDefault(); // Without this the browser never restores the context.
    flags.contextLost = true;
    flags.dirty = true;
    delete container.dataset.modelLoaded;
  }
  function onRestored() {
    flags.contextLost = false;
    stage.renewEnvironment();
    if (flags.loaded) container.dataset.modelLoaded = 'true';
    flags.dirty = true;
  }
  renderer.domElement.addEventListener('webglcontextlost', onLost);
  renderer.domElement.addEventListener('webglcontextrestored', onRestored);
  return () => {
    renderer.domElement.removeEventListener('webglcontextlost', onLost);
    renderer.domElement.removeEventListener('webglcontextrestored', onRestored);
  };
}

/** Thirty seconds per half turn from a front three-quarter view, easing before returning. @param {number} elapsed */
const turnAngle = elapsed => START_TURN + Math.PI * (1 - Math.cos(elapsed / 60000 * Math.PI * 2)) / 2;

/**
 * Eases the turntable to a resting angle the short way round: into the side profile, and out of it
 * back to where the turn starts.
 * @param {import('./body-types').Object3D} turntable @param {HTMLElement} container
 */
function createAim(turntable, container) {
  let from = 0, target = 0;
  const clock = createClock();
  const show = () => { container.dataset.rotationDegrees = ((turntable.rotation.y - START_TURN) * 180 / Math.PI).toFixed(1); };
  return {
    show,
    /** @param {number} angle @param {boolean} animate */
    to(angle, animate) {
      from = turntable.rotation.y;
      target = angle + Math.PI * 2 * Math.round((from - angle) / (Math.PI * 2));
      clock.start(animate);
      if (!animate) { turntable.rotation.y = angle; show(); }
    },
    /** True while it turns (from the frame it starts on). @param {number} timestamp */
    step(timestamp) {
      if (clock.step(timestamp)) { turntable.rotation.y = from + (target - from) * clock.k; show(); return true; }
      return clock.running;
    },
  };
}

/**
 * Keeps the canvas at its container's size and the skin detail fitted to it.
 * @param {HTMLElement} container @param {import('./body-types').Renderer} renderer three.js WebGLRenderer
 * @param {MorphAnimator} morphs @param {ReturnType<typeof createSkinDetail>} skinDetail @param {ViewerFlags} flags
 */
function watchSize(container, renderer, morphs, skinDetail, flags) {
  skinDetail.fit(container.clientHeight * pixelRatio());
  const resize = new ResizeObserver(() => {
    const w = container.clientWidth, h = container.clientHeight;
    if (w && h) { renderer.setSize(w, h, false); morphs.fitView(); }
    skinDetail.fit(h * pixelRatio());
    flags.dirty = true; // Also stop/wake the loop when a tab hides/reveals the container.
  });
  resize.observe(container);
  return resize;
}

/**
 * The render loop and the figure's rotation. Auto-rotation runs only when the System-page toggle
 * is on, the OS does not ask for reduced motion and the pose is not the side profile (it would be
 * a front view half the time); otherwise the figure rests in the front three-quarter view, or the
 * side profile's own angle.
 * @param {object} parts
 * @param {import('./body-types').Renderer} parts.renderer three.js WebGLRenderer
 * @param {Stage} parts.stage
 * @param {HTMLElement} parts.container
 * @param {ViewerFlags} parts.flags
 * @param {MorphAnimator} parts.morphs
 * @param {MediaQueryList} parts.reducedMotion
 * @param {boolean} parts.motionEnabled
 */
function startTurning({ renderer, stage, container, flags, morphs, reducedMotion, motionEnabled }) {
  const { scene, camera, turntable } = stage;
  let enabled = motionEnabled, elapsed = 0, last = 0, running = false, tweenUntil = 0, dirty = flags.dirty;
  const aim = createAim(turntable, container);
  const still = () => morphs.pose === 'side';
  const rotates = () => flags.loaded && enabled && !reducedMotion.matches && !still();
  const visible = () => !flags.disposed && !flags.contextLost && !document.hidden && !!container.getClientRects().length;
  function syncLoop() {
    const next = visible() && (rotates() || dirty || tweenUntil !== 0);
    if (next === running) return;
    running = next; last = 0;
    renderer.setAnimationLoop(next ? frame : null);
  }
  /** @param {number} timestamp */
  function frame(timestamp) {
    if (!visible()) { syncLoop(); return; }
    const delta = last ? Math.min(timestamp - last, 100) : 0; last = timestamp;
    // A requested morph or pose (and the turn into or out of the side profile) starts on its first
    // frame and lasts 600 ms (body-morphs.js, body-pose.js).
    // Keep its clock alive through the final frame, then release the animation loop entirely.
    if (tweenUntil === -1) tweenUntil = timestamp + TWEEN_MS;
    morphs.step(timestamp);
    const aiming = aim.step(timestamp);
    const turning = !aiming && rotates();
    if (turning) {
      elapsed += delta;
      turntable.rotation.y = turnAngle(elapsed);
      aim.show();
    }
    if (turning || aiming || dirty) { renderer.render(scene, camera); flags.dirty = false; }
    if (timestamp >= tweenUntil) tweenUntil = 0;
    syncLoop();
  }
  /** Where the figure rests: the side profile's angle, or where the turn starts over. @param {boolean} animate */
  function rest(animate) { elapsed = 0; aim.to(still() ? SIDE_TURN : START_TURN, animate); flags.dirty = true; }
  const onReducedMotion = () => { if (reducedMotion.matches) rest(false); flags.dirty = true; };
  // Async model/texture loads, camera fits and metric changes already mark this shared flag.
  // Turning it into an invalidation signal avoids an idle rAF polling that flag forever.
  Object.defineProperty(flags, 'dirty', { get: () => dirty, set(value) { dirty = value; if (value) syncLoop(); } });
  reducedMotion.addEventListener('change', onReducedMotion);
  document.addEventListener('visibilitychange', syncLoop);
  rest(false);
  syncLoop();
  return {
    /** @param {boolean} value */
    setEnabled(value) { enabled = value; flags.dirty = true; },
    animate() { tweenUntil = -1; syncLoop(); },
    rest,
    dispose() {
      renderer.setAnimationLoop(null);
      reducedMotion.removeEventListener('change', onReducedMotion);
      document.removeEventListener('visibilitychange', syncLoop);
    },
  };
}

/**
 * Which figure is shown, and swapping it: the shown model and its bookkeeping are dropped, and the
 * silhouette covers the canvas until the next figure has loaded. Materials and textures belong to
 * the model and go with it. A model that arrives after another figure was asked for is released.
 * @param {Omit<Parameters<typeof loadFigure>[0], 'figure' | 'current' | 'onLoaded'>} parts
 */
function createFigureSwitch({ container, stage, skinUniforms, parts, flags, morphs, onFailed }) {
  /** @type {Figure} */
  let shown = 'male';
  let request = 0;
  /** @type {import('./body-types').Object3D | null} */
  let model = null;
  function unload() {
    if (model) { stage.normalizer.remove(model); disposeTree(model); model = null; }
    parts.skinMaterials.length = 0; parts.reliefMaterials.length = 0; parts.bindings.length = 0;
    parts.shape = createShape();
    morphs.detach();
    stage.contacts.forEach(decal => { decal.visible = false; });
    flags.loaded = false;
    delete container.dataset.modelLoaded;
    flags.dirty = true;
  }
  return {
    get shown() { return shown; },
    /** @param {Figure} figure */
    show(figure) {
      if (request) unload();
      shown = figure;
      const ticket = ++request;
      loadFigure({
        figure, container, stage, skinUniforms, parts, flags, morphs, onFailed,
        current: () => ticket === request && !flags.disposed,
        onLoaded(loaded) { model = loaded; },
      });
    },
  };
}

/**
 * Changing the pose: eased unless the model is still loading or the OS asks for reduced motion;
 * the side profile also stops the turn, and leaving it starts the turn over.
 * @param {{morphs: MorphAnimator, turning: ReturnType<typeof startTurning>, flags: ViewerFlags, reducedMotion: MediaQueryList}} parts
 */
function poseControl({ morphs, turning, flags, reducedMotion }) {
  /** @param {Pose} value */
  return value => {
    const next = cleanPose(value), side = morphs.pose === 'side';
    const animate = flags.loaded && !reducedMotion.matches;
    morphs.setPose(next, animate);
    if (side !== (next === 'side')) turning.rest(animate);
    if (animate) turning.animate();
  };
}

/**
 * @param {HTMLElement} container @param {boolean} motionEnabled
 * @param {Figure} [initialFigure] 'male' (default) or 'female'
 * @param {Pose} [initialPose] 'relaxed' (default), 'flex', 'side', 'run' or 'walk'
 * @returns {BodyViewer}
 */
export function createBody(container, motionEnabled, initialFigure = 'male', initialPose = 'relaxed') {
  /** @type {import('./body-types').Renderer} three.js WebGLRenderer */
  let renderer;
  try { renderer = new WebGLRenderer({ antialias: true, alpha: true, powerPreference: 'low-power' }); }
  catch { return staticFallback(container); }
  configureRenderer(renderer);
  container.append(renderer.domElement);

  const flags = { disposed: false, loaded: false, contextLost: false, dirty: true };
  const stage = createStage(renderer, { onPedestalLoaded: () => { flags.dirty = true; } });
  const { ground, turntable } = stage;

  // Shared skin shader uniforms (see makeSkinMaterial); detail maps arrive asynchronously.
  const skinUniforms = createSkinUniforms();
  /** @type {import('./body-model.js').Figure} */
  const parts = { skinMaterials: [], reliefMaterials: [], bindings: [], shape: createShape() }; // filled by prepareModel
  const skinDetail = createSkinDetail({ renderer, container, skinUniforms, parts, flags });
  const morphs = createMorphAnimator({ container, stage, parts, flags, defaultRelief: DEFAULT_NORMAL_RELIEF });
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  /** @type {BodyMetrics} */
  let metrics = {};

  const figures = createFigureSwitch({ container, stage, skinUniforms, parts, flags, morphs, onFailed() { dispose(); staticFallback(container); } });
  figures.show(figureOf(initialFigure));
  const stopWatchingContext = watchContext(renderer, container, stage, flags);
  const resize = watchSize(container, renderer, morphs, skinDetail, flags);
  const turning = startTurning({ renderer, stage, container, flags, morphs, reducedMotion, motionEnabled });
  const setPose = poseControl({ morphs, turning, flags, reducedMotion });
  setPose(initialPose);

  function dispose() {
    if (flags.disposed) return;
    flags.disposed = true;
    renderer.setAnimationLoop(null);
    resize.disconnect();
    turning.dispose();
    stopWatchingContext();
    disposeTree(turntable);
    disposeTree(ground);
    stage.disposeEnvironment();
    skinDetail.textures.forEach(texture => texture.dispose());
    // dispose() alone leaves the WebGL context to the garbage collector, and a browser allows only
    // about 16 at once: back/forward restores build a new one each time.
    renderer.forceContextLoss();
    renderer.dispose();
    renderer.domElement.remove();
    window.removeEventListener('pagehide', dispose);
  }
  window.addEventListener('pagehide', dispose);

  return {
    /** @param {boolean} value */
    setMotion(value) { turning.setEnabled(value); flags.dirty = true; },
    /** Accepts {heightCm, weightKg, bodyFatPct, musclePct}; missing values keep the basis. @param {BodyMetrics} value */
    setBodyMetrics(value) {
      metrics = value;
      const animate = flags.loaded && !reducedMotion.matches;
      morphs.moveTo(metricsToMorphs(metrics, figures.shown), animate);
      if (animate) turning.animate();
    },
    /** Shows the 'male' or 'female' figure; anything else means 'male'. @param {Figure} value */
    setFigure(value) {
      const next = figureOf(value);
      if (next === figures.shown || flags.disposed) return;
      // The same profile reads differently against the other figure's basis; the new shape is set
      // before its model arrives, so it appears in its final shape without a tween.
      figures.show(next);
      morphs.moveTo(metricsToMorphs(metrics, next), false);
    },
    /** Eases the figure into one of the five poses (at once under reduced motion); anything else means 'relaxed'. */
    setPose,
    dispose,
  };
}
