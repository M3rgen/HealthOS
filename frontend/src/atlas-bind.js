// Skin-weight repairs the Atlas meshes need before they may move (ported from the Atlas 18
// prototype). The athletes were cut into overlapping shells (neck, sleeves, torso, legs); where two
// shells overlap, both surfaces must follow the same joints with the same blend, or the breath
// opens doubled edges at the underarm, the thumbs and the jacket hem. Distances are in the source
// image's rows and columns, which is how the seams were measured.
//
// Packaged models store skin weights in 8 bits; rewriting them in place would round each blend to
// 1/255 and move neck vertices by millimetres. The rewritten weights are float attributes.
import { Float32BufferAttribute } from 'three';
import { clamp } from './atlas-rhythm.js';

/** A quintic smoothstep: 0 below a, 1 above b. @param {number} a @param {number} b @param {number} x */
export const smooth = (a, b, x) => { const u = clamp((x - a) / (b - a)); return u * u * u * (10 + u * (6 * u - 15)); };

/**
 * A float copy of a skin-weight attribute, whatever its stored type (8-bit normalised weights read
 * back as 0 … 1). @param {any} attribute three.js BufferAttribute @returns {any}
 */
export function floatWeights(attribute) {
  const out = new Float32BufferAttribute(new Float32Array(attribute.count * 4), 4);
  for (let i = 0; i < attribute.count; i++) for (let j = 0; j < 4; j++) out.setComponent(i, j, attribute.getComponent(i, j));
  return out;
}

/** Model metres per source pixel. @param {boolean} female */
const unitOf = female => (female ? 1.72 / 1471 : 1.81 / 1510);
/** The source image row of a height in metres (row 1522 is the floor). @param {number} y @param {boolean} female */
const rowOf = (y, female) => 1522 - y / unitOf(female);

/**
 * The short neck shell blends into the skull and the chest at its two overlapping edges, matching
 * its neighbours. The whole skull, hair included, stays rigid.
 * @param {any} mesh three.js SkinnedMesh @param {boolean} female
 */
export function bindNeck(mesh, female) {
  const { position, skinIndex } = mesh.geometry.attributes;
  const skinWeight = floatWeights(mesh.geometry.attributes.skinWeight);
  mesh.geometry.setAttribute('skinWeight', skinWeight);
  const bones = ['head', 'neck', 'chest'].map(name => mesh.skeleton.bones.findIndex((/** @type {any} */ bone) => bone.name === name));
  if (bones.includes(-1)) throw new Error('Atlas figure: the neck joints are missing');
  const [skullFrom, skullTo, chestFrom, chestTo] = female ? [254, 300, 280, 315] : [222, 252, 242, 282];
  for (let i = 0; i < position.count; i++) {
    const row = rowOf(position.getY(i), female);
    const skull = 1 - smooth(skullFrom, skullTo, row);
    const chest = smooth(chestFrom, chestTo, row);
    skinIndex.setXYZW(i, bones[0], bones[1], bones[2], 0);
    skinWeight.setXYZW(i, skull, (1 - skull) * (1 - chest), (1 - skull) * chest, 0);
  }
  skinWeight.needsUpdate = skinIndex.needsUpdate = true;
}

/**
 * How much of a vertex follows the arm chain (`fraction`) and how much is pulled onto the spine
 * (`torso`) where the sleeve, torso and thigh shells overlap. The loose jacket hem stays close to
 * the waist; the palm edge narrows from the waist toward the thumb along the forearm.
 * @param {number} row @param {number} x source column from the body's centre @param {boolean} female
 */
function sleeveShare(row, x, female) {
  const lateral = Math.abs(x), side = x > 0 ? 'L' : 'R';
  const cuff = smooth(535, 756, row);
  const waist = female ? (side === 'L' ? 125 : 133) : 118;
  const thumb = female ? (side === 'L' ? 136 : 148) : 143;
  const edge = waist + (thumb - waist) * cuff;
  const armZone = smooth(62, 95, lateral);
  const palmZone = smooth(edge - 20, edge + 14, lateral);
  const mask = armZone + (palmZone - armZone) * smooth(482, 645, row);
  // At the jacket hem the arm texture also holds a sliver of the waist: both sides of the cut use
  // the same waist-to-wrist ramp.
  const blend = smooth(305, 395, row) * (1 - smooth(945, 1010, row));
  const inner = smooth(42, 72, lateral) * smooth(432, 514, row);
  return { side, fraction: mask * blend, torso: (1 - mask) * inner * blend };
}

/**
 * The new joint weights of one vertex, in insertion order: its own weights scaled down, then the
 * spine and hips for the torso share, then clavicle → upper arm → forearm → hand for the arm share.
 * @param {{index: any, weight: any, names: string[]}} skin @param {number} i
 * @param {number} row @param {ReturnType<typeof sleeveShare>} share
 */
function sleeveWeights({ index, weight, names }, i, row, { side, fraction, torso }) {
  /** @type {Map<number, number>} */
  const w = new Map();
  /** @param {number} joint @param {number} value */
  const add = (joint, value) => w.set(joint, (w.get(joint) || 0) + value);
  for (let j = 0; j < 4; j++) add(index.getComponent(i, j), (1 - fraction - torso) * weight.getComponent(i, j));
  if (torso > 0) {
    const anchor = smooth(515, 675, row);
    add(names.indexOf('spine'), torso * (1 - anchor));
    add(names.indexOf('hips'), torso * anchor);
  }
  const upper = smooth(365, 474, row), elbow = smooth(513, 620, row), hand = smooth(740, 812, row);
  for (const [name, value] of /** @type {[string, number][]} */ ([['clavicle_', 1 - upper], ['upper_', upper - elbow], ['lower_', elbow - hand], ['hand_', hand]])) {
    if (value) add(names.indexOf(name + side), value * fraction);
  }
  return w;
}

/** Keeps the four strongest joints, normalised. @param {Map<number, number>} w @param {number} i @param {any} indices @param {any} weights */
function writeStrongest(w, i, indices, weights) {
  const sorted = [...w].sort((a, b) => b[1] - a[1]).slice(0, 4);
  const sum = sorted.reduce((total, entry) => total + entry[1], 0);
  for (let j = 0; j < 4; j++) {
    indices.setComponent(i, j, sorted[j]?.[0] ?? 0);
    weights.setComponent(i, j, (sorted[j]?.[1] ?? 0) / sum);
  }
}

/**
 * The front of a sleeve overlaps the torso at the underarm: both surfaces get the same shoulder
 * chain there. Returns a switch between the repaired weights (while the figure moves) and the
 * original ones (the neutral silhouette the stripes are cut from).
 * @param {any} mesh three.js SkinnedMesh @param {boolean} female
 * @returns {(moving: boolean) => void}
 */
export function bindSleeves(mesh, female) {
  const { geometry } = mesh, { position, skinWeight, skinIndex } = geometry.attributes;
  const names = mesh.skeleton.bones.map((/** @type {any} */ bone) => bone.name);
  const weights = floatWeights(skinWeight), indices = skinIndex.clone(), unit = unitOf(female);
  const skin = { index: skinIndex, weight: skinWeight, names };
  for (let i = 0; i < position.count; i++) {
    const row = rowOf(position.getY(i), female);
    const share = sleeveShare(row, position.getX(i) / unit, female);
    if (share.fraction + share.torso <= 0) continue;
    writeStrongest(sleeveWeights(skin, i, row, share), i, indices, weights);
  }
  // Both pairs reach the GPU (the silhouette uses the originals); disposal must free both.
  geometry.userData.skinVariants = [weights, indices, skinWeight, skinIndex];
  return moving => {
    geometry.setAttribute('skinWeight', moving ? weights : skinWeight);
    geometry.setAttribute('skinIndex', moving ? indices : skinIndex);
  };
}
