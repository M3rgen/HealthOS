// The Atlas figure's scene and its three passes (ported from the Atlas 18 prototype):
//   1. the figure into a multisampled offscreen target (and, once per size or model, its neutral
//      silhouette, which the stripes sample so a transition never depends on the breath);
//   2. the floor ring straight onto the canvas;
//   3. the composited figure, cut where the stripes cover it, and the stripes themselves.
// Colours come from the page's theme (atlas-inks.js) through shared uniforms.
import {
  Color, LinearSRGBColorSpace, Mesh, OrthographicCamera, PlaneGeometry, Scene, ShaderMaterial,
  Vector2, Vector4, WebGLRenderTarget,
} from 'three';
import { floorScale } from './atlas-inks.js';
import { FRAMING } from './atlas-models.js';
import { exposed, timing } from './atlas-rhythm.js';
import { smooth } from './atlas-bind.js';
import { halfSpan } from './atlas-frame.js';
import { createRegionPass } from './atlas-region.js';
import { createStrands } from './atlas-strands.js';
import coverChunk from './atlas/cover.glsl?raw';
import postChunk from './atlas/post.glsl?raw';
import floorShader from './atlas/floor.glsl?raw';

const PASS_VERTEX = 'varying vec2 coord;void main(){coord=uv;gl_Position=vec4(position.xy,0.,1.);}';
const FLOOR_VERTEX = 'varying vec2 st;void main(){st=uv;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}';

/** @typedef {import('./atlas-models.js').Figure} Figure */
/** @typedef {import('./atlas-inks.js').Inks} Inks */
/** The inks that are uniforms of every pass; the region lights have their own (atlas-region.js). */
const INK_NAMES = /** @type {const} */ (['modelLight', 'modelShadow', 'floor', 'contact', 'streakA', 'streakB', 'streakC', 'streakD', 'streakCore']);
/** @typedef {Record<typeof INK_NAMES[number], {value: any}>} InkUniforms */
/** @typedef {{root: any, rig: import('./atlas-rig.js').Rig | null}} Person a prepared, loaded athlete */

function createUniforms() {
  const inks = /** @type {InkUniforms} */ (Object.fromEntries(INK_NAMES.map(name => [name, { value: new Color() }])));
  const motion = {
    shapeData: { value: new Vector4(0, 0, 0, 0) }, fabric: { value: new Vector2() },
    stature: { value: FRAMING.male.stature }, hemY: { value: FRAMING.male.hem },
  };
  return { inks, motion };
}

/** A theme's inks. @param {ReturnType<typeof createPasses>['uniforms']} uniforms @param {Inks} values */
function setInks(uniforms, values) {
  for (const name of INK_NAMES) uniforms[name].value.setHex(values[name], LinearSRGBColorSpace);
  uniforms.screenOn.value = Number(Boolean(values.screen));
  if (!values.screen) return;
  uniforms.screenInk.value.setHex(values.screen[0], LinearSRGBColorSpace);
  uniforms.screenPeak.value.setHex(values.screen[1], LinearSRGBColorSpace);
}

/** @param {{value: any}} floorInk @param {{value: any}} contactInk */
function createFloor(floorInk, contactInk) {
  const material = new ShaderMaterial({
    transparent: true, depthWrite: false,
    uniforms: { floorInk, contactInk, contactStrength: { value: 1 } },
    vertexShader: FLOOR_VERTEX, fragmentShader: floorShader,
  });
  const floor = new Mesh(new PlaneGeometry(1.7, 1.3), material);
  floor.rotation.x = -Math.PI * .47;
  floor.position.y = -.003;
  return floor;
}

/** The scenes, targets and shared uniforms of the three passes. */
function createPasses() {
  const scene = new Scene(), camera = new OrthographicCamera(-1, 1, 1, -1, .1, 10);
  camera.position.set(0, .906, 4.7);
  camera.lookAt(0, .906, 0);
  const target = new WebGLRenderTarget(1, 1, { samples: 4 }), silhouette = new WebGLRenderTarget(1, 1);
  const { inks, motion } = createUniforms();
  const uniforms = {
    ...inks, time: { value: 0 }, silhouette: { value: silhouette.texture }, form: { value: target.texture },
    ratio: { value: new Vector2(1, 1) }, closing: { value: 0 }, opening: { value: 0 }, density: { value: 170 },
    screenOn: { value: 0 }, screenInk: { value: new Color() }, screenPeak: { value: new Color() },
  };
  const strands = createStrands(uniforms);
  const compose = new ShaderMaterial({
    uniforms, depthTest: false, depthWrite: false, transparent: true, premultipliedAlpha: true,
    vertexShader: PASS_VERTEX, fragmentShader: `${coverChunk}\n${postChunk}`,
  });
  const region = createRegionPass(compose);
  const surface = new Mesh(new PlaneGeometry(2, 2), compose);
  const screen = new Scene(), flat = new OrthographicCamera(-1, 1, 1, -1, 0, 2);
  screen.add(strands, surface);
  const floor = createFloor(inks.floor, inks.contact), ground = new Scene();
  ground.add(floor);
  const disposables = [target, silhouette, strands.geometry, strands.material, surface.geometry, compose, region.material, floor.geometry, floor.material];
  return { scene, camera, target, silhouette, motion, uniforms, strands, surface, compose, region, screen, flat, floor, ground, disposables };
}

/**
 * Sets the stripe uniforms for cycle time t; `plain` uncovers the whole figure without stripes.
 * @param {ReturnType<typeof createPasses>} passes @param {{t: number, plain: boolean}} beatState
 */
function setBeat({ uniforms, strands, floor }, { t, plain }) {
  const beat = timing(t);
  uniforms.time.value = beat.transition;
  uniforms.closing.value = plain ? -.13 : beat.close;
  uniforms.opening.value = plain ? 1.14 : beat.open;
  strands.visible = !plain && !exposed(beat);
  // The contact shadow fades only while no figure stands on the floor.
  floor.material.uniforms.contactStrength.value = plain ? 1 : smooth(.10, .74, Math.abs(beat.transition));
}

/**
 * The orthographic frame: the athlete's full height with a margin, widened in narrow panels.
 * @param {ReturnType<typeof createPasses>} passes @param {{w: number, h: number, mid: number}} view
 */
function frameCamera({ camera, uniforms }, { w, h, mid }) {
  camera.position.y = mid;
  camera.top = halfSpan(mid, w, h);
  camera.bottom = -camera.top;
  camera.right = camera.top * uniforms.ratio.value.x;
  camera.left = -camera.right;
  camera.updateProjectionMatrix();
}

/**
 * The three passes for one frame. The neutral silhouette is redrawn only when it went stale.
 * @param {any} renderer @param {ReturnType<typeof createPasses>} passes
 * @param {{rig: import('./atlas-rig.js').Rig | null, t: number, silhouette: boolean}} frame
 */
function drawPasses(renderer, passes, { rig, t, silhouette }) {
  const { scene, camera } = passes;
  if (silhouette) {
    rig?.pose(0);
    renderer.setRenderTarget(passes.silhouette);
    renderer.render(scene, camera);
  }
  rig?.pose(t);
  renderer.setRenderTarget(passes.target);
  renderer.render(scene, camera);
  renderer.setRenderTarget(null);
  renderer.render(passes.ground, camera);
  renderer.autoClear = false;
  renderer.render(passes.screen, passes.flat);
  renderer.autoClear = true;
}

/**
 * @param {any} renderer three.js WebGLRenderer
 * @param {ReturnType<typeof createPasses>} passes
 * @param {{w: number, h: number, inset: number}} size
 * @param {number} pixelRatio
 */
function resizePasses(renderer, { target, silhouette, uniforms }, { w, h, inset }, pixelRatio) {
  renderer.setPixelRatio(pixelRatio);
  renderer.setSize(w, h + inset, false);
  renderer.setViewport(0, 0, w, h); // GL viewports start at the bottom: the top band stays clear
  target.setSize(Math.floor(w * pixelRatio), Math.floor(h * pixelRatio));
  silhouette.setSize(target.width, target.height);
  uniforms.ratio.value.set(w / h, 1);
  uniforms.density.value = Math.max(87, Math.min(187, h * .244));
}

/** @param {any} renderer three.js WebGLRenderer */
export function createStage(renderer) {
  const passes = createPasses(), { uniforms, motion } = passes;
  // `h` is the drawn height: the canvas minus the free band at its top (`inset`).
  const size = { w: 0, h: 0, inset: 0 };
  let mid = FRAMING.male.mid, silhouetteStale = true;
  /** @type {Person | null} */
  let person = null;
  /** @type {import('./atlas-light.js').Light | null} */
  let light = null;
  /** The look's inks, from the first paint() on. @type {Inks} */
  let inks;
  return {
    uniforms, motion,
    get ready() { return size.w > 0 && size.h > 0; },
    /** True when the shown figure has a rig, so its breath changes the picture. */
    get breathes() { return Boolean(person?.rig); },
    /** The lit region (atlas-light.js), or null. @param {import('./atlas-light.js').Light | null} value */
    set light(value) { light = value; },
    /** The panel and athlete the projection (atlas-frame.js) needs. */
    get view() { return { w: size.w, h: size.h, mid, stature: motion.stature.value, grow: motion.shapeData.value.w }; },
    /** CSS pixels left free at the top of the canvas. */
    get inset() { return size.inset; },
    /**
     * The canvas is w × full CSS pixels; the figure, floor and stripes are drawn in its lower
     * w × (full − inset), so nothing crosses the heading laid over the top band.
     * @param {number} w @param {number} full @param {number} pixelRatio @param {number} [inset]
     */
    resize(w, full, pixelRatio, inset = 0) {
      Object.assign(size, { w, h: Math.max(0, full - inset), inset });
      if (!size.w || !size.h) return;
      resizePasses(renderer, passes, size, pixelRatio);
      silhouetteStale = true;
    },
    /** @param {Person | null} next @param {Figure} figure */
    show(next, figure) {
      if (person) {
        passes.scene.remove(person.root);
        // A missing replacement never draws another frame to release the last render list.
        renderer.renderLists.dispose();
      }
      person = next;
      if (person) passes.scene.add(person.root);
      ({ mid } = FRAMING[figure]);
      motion.stature.value = FRAMING[figure].stature;
      motion.hemY.value = FRAMING[figure].hem;
      silhouetteStale = true;
    },
    /**
     * The athlete's build; the stripes' silhouette follows it. Returns whether anything changed.
     * @param {import('./atlas-shape.js').Shape} shape
     */
    setShape(shape) {
      const current = motion.shapeData.value;
      if (shape.every((part, i) => part === current.getComponent(i))) return false;
      current.fromArray(shape);
      return (silhouetteStale = true);
    },
    /** @param {Inks} values */
    paint(values) {
      setInks(uniforms, inks = values);
      silhouetteStale = true;
    },
    /** Marks the cached silhouette for redrawing (a restored GPU context). */
    invalidate() { silhouetteStale = true; },
    /**
     * Draws cycle time t; `plain` is the still figure without stripes; `clock` moves a region light.
     * @param {{t: number, plain: boolean, clock?: number}} frame
     */
    render({ t, plain, clock = 0 }) {
      if (!person || !size.w || !size.h) return;
      frameCamera(passes, { ...size, mid });
      passes.floor.scale.x = floorScale(inks, passes.camera.right);
      setBeat(passes, { t, plain });
      passes.surface.material = light ? passes.region.material : passes.compose;
      if (light) passes.region.set(light, inks, { ...size, mid, stature: motion.stature.value, grow: motion.shapeData.value.w, clock });
      drawPasses(renderer, passes, { rig: person.rig, t, silhouette: silhouetteStale && !plain });
      if (!plain) silhouetteStale = false;
    },
    dispose() {
      if (person) passes.scene.remove(person.root);
      person = null;
      for (const item of passes.disposables) item.dispose();
    },
  };
}
