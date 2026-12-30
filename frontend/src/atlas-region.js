// The region light's pass: the compositing shader with atlas/region.glsl compiled in. The plain
// pass stays untouched; the stage swaps this material in only while something is lit.
//
// region.glsl maps the panel back to fractions of the figure's own height, so neither the panel's
// size nor a stature change moves the masks. Feet (regionKind 0): the front shoe stands lower than
// the back one, and the light ends below the shin; an inspected trend day sets the strength
// (trendStrength) without the moving wave. Head (1): hair and sides, the face stays readable. Chest
// (2): a small pool with a wave at the shown heart rate. Edges take the bright ink, and a faint glow
// stays outside the silhouette.
import { Color, LinearSRGBColorSpace, ShaderMaterial, Vector4 } from 'three';
import { halfSpan } from './atlas-frame.js';
import { lightLevels } from './atlas-light.js';
import regionChunk from './atlas/region.glsl?raw';

const DECLARE = 'uniform vec4 bodyFrame;uniform vec3 regionInk,regionCore;uniform float signalLevel,regionKind,clockT,trendStrength;';

/** @typedef {import('./atlas-light.js').Light} Light */

/** @param {any} plain the plain compositing ShaderMaterial, whose uniforms are shared */
export function createRegionPass(plain) {
  const own = {
    bodyFrame: { value: new Vector4() }, regionInk: { value: new Color() }, regionCore: { value: new Color() },
    signalLevel: { value: 0 }, regionKind: { value: 0 }, clockT: { value: 0 }, trendStrength: { value: 0 },
  };
  const material = new ShaderMaterial({
    uniforms: { ...plain.uniforms, ...own }, defines: { REGION: 1 },
    depthTest: false, depthWrite: false, transparent: true, premultipliedAlpha: true,
    vertexShader: plain.vertexShader, fragmentShader: DECLARE + plain.fragmentShader.replace('/*REGION*/', regionChunk),
  });
  return {
    material,
    /**
     * @param {Light} light @param {import('./atlas-inks.js').Inks} inks
     * @param {{w: number, h: number, mid: number, stature: number, grow: number, clock: number}} frame `clock` in seconds; 0 keeps the light still
     */
    set(light, inks, { w, h, mid, stature, grow, clock }) {
      const { kind, signal, trend } = lightLevels(light);
      own.regionKind.value = kind;
      own.signalLevel.value = signal;
      own.trendStrength.value = trend;
      own.clockT.value = clock;
      own.regionInk.value.setHex(inks[`${light.region}Ink`], LinearSRGBColorSpace);
      own.regionCore.value.setHex(inks[`${light.region}Core`], LinearSRGBColorSpace);
      const span = 2 * halfSpan(mid, w, h), tall = stature * (1 + grow);
      own.bodyFrame.value.set(span / stature, span / tall, mid / tall, span / (stature * h));
    },
  };
}
