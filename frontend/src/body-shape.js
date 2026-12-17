// The silhouette of the current morph and pose state: per height band, the widest reach from the
// turn axis, the lowest point (the figure stands on it) and the feet near the floor. The camera fit
// uses the bands to frame the figure at any turn without cropping; the floor sets the contact
// shadows. Vertices are skinned here as three.js does on the GPU (morph first, then the joints).
import { Matrix4, Vector3 } from 'three';
import { clamp } from './body-metrics.js';

export const BASE_HEIGHT_M = 1.75;
export const SHAPE_BINS = 48;
const SHAPE_SPAN_M = 2.4; // normalised-model height covered by the silhouette bins
const FLOOR_BAND_M = .045; // vertices this close to the floor place a foot's contact shadow
const PLANTED_M = .006; // a foot whose lowest point is this close to the floor stands on it


/**
 * One mesh to measure and the foot side of each vertex (0 right, 1 left), set by the first measure:
 * in the pose the joints load in, the feet stand apart on either side of the turn axis.
 * @typedef {{mesh: import('./body-types').Mesh & {getVertexPosition(i: number, v: any): any}, side?: Int8Array}} ShapeMesh
 */
/** @typedef {{box: number[], low: number} | null} Foot x/z extent of the floor band and the foot's lowest height */

const point = new Vector3(), toFigure = new Matrix4();

/**
 * One soft contact shadow per foot near the floor: full under a planted foot, fading as a raised
 * foot leaves the floor band, none for a foot in the air (the swing leg of a run).
 * @param {import('./body-types').Decal[]} contacts the two foot decals @param {Foot[]} feet
 */
export function placeContacts(contacts, feet) {
  contacts.forEach((decal, side) => {
    const foot = feet[side];
    decal.visible = !!foot;
    if (!foot) return;
    const { box, low } = foot;
    decal.position.set((box[0] + box[1]) / 2, .002, (box[2] + box[3]) / 2);
    decal.scale.set(box[1] - box[0] + .22, box[3] - box[2] + .22, 1);
    decal.material.opacity = low <= PLANTED_M ? 1 : .45 * clamp(1 - (low - PLANTED_M) / (FLOOR_BAND_M - PLANTED_M), 0, 1);
  });
}

/**
 * Per height band, the widest reach from the turn axis and the band's lowest and highest point; per
 * foot, the x/z box of its floor band and its lowest height above the floor.
 * Heights are taken above `floor`.
 * @param {ReturnType<typeof createShape>['bands']} bands @param {ShapeMesh[]} meshes @param {Float32Array[]} posed @param {number} stride @param {number} floor
 */
function scan(bands, meshes, posed, stride, floor) {
  bands.rho.fill(-1); bands.lo.fill(Infinity); bands.hi.fill(-Infinity);
  /** @type {Foot[]} */
  const feet = [null, null];
  posed.forEach((p, n) => {
    for (let i = 0; i < p.length; i += 3 * stride) {
      const y = p[i + 1] - floor, bin = clamp(Math.floor(y / (SHAPE_SPAN_M / SHAPE_BINS)), 0, SHAPE_BINS - 1), rho = Math.hypot(p[i], p[i + 2]);
      if (rho > bands.rho[bin]) bands.rho[bin] = rho;
      if (y < bands.lo[bin]) bands.lo[bin] = y;
      if (y > bands.hi[bin]) bands.hi[bin] = y;
      const side = /** @type {Int8Array} */ (meshes[n].side)[i / 3];
      if (y >= FLOOR_BAND_M) continue;
      const foot = feet[side] ??= { box: [Infinity, -Infinity, Infinity, -Infinity], low: Infinity }, box = foot.box;
      box[0] = Math.min(box[0], p[i]); box[1] = Math.max(box[1], p[i]); box[2] = Math.min(box[2], p[i + 2]); box[3] = Math.max(box[3], p[i + 2]);
      foot.low = Math.min(foot.low, y);
    }
  });
  return feet;
}

export function createShape() {
  const bands = { rho: new Float32Array(SHAPE_BINS), lo: new Float32Array(SHAPE_BINS), hi: new Float32Array(SHAPE_BINS), top: BASE_HEIGHT_M };
  /** @type {ShapeMesh[]} */
  const meshes = [];
  /** @type {Float32Array[]} */
  const posed = [];
  const shape = {
    bands, meshes,
    /** @type {import('./body-types').Object3D | null} the model the meshes belong to */
    root: null,
    /** model → figure space before grounding (unit scale, centring) */
    frame: new Matrix4(),
    /** the lowest height of the last measure, before grounding */
    minY: 0,
    /** @type {Foot[]} */
    feet: [null, null],
    /**
     * Measures the current morph and joint state; `stride` > 1 samples every n-th vertex (during a
     * transition). Returns whether there was a model to measure.
     * @param {number} [stride]
     */
    measure(stride = 1) {
      if (!meshes.length || !shape.root) return false;
      const root = shape.root;
      root.updateMatrixWorld(true);
      // three.js applies the morphs and then the joints (`getVertexPosition`), as the GPU does.
      meshes.forEach((entry, n) => {
        const mesh = entry.mesh;
        toFigure.copy(root.matrixWorld).invert().premultiply(shape.frame).multiply(mesh.matrixWorld);
        const out = posed[n] ??= new Float32Array(mesh.geometry.attributes.position.count * 3);
        for (let i = 0; i < out.length; i += 3 * stride) mesh.getVertexPosition(i / 3, point).applyMatrix4(toFigure).toArray(out, i);
        entry.side ??= Int8Array.from({ length: out.length / 3 }, (_, i) => +(out[i * 3] >= 0));
      });
      bound(stride);
      return true;
    },
  };
  /** Floor, height, bands and feet of the posed vertices, grounded at the lowest point. @param {number} stride */
  function bound(stride) {
    let low = Infinity, high = -Infinity;
    for (const p of posed) for (let i = 1; i < p.length; i += 3 * stride) { low = Math.min(low, p[i]); high = Math.max(high, p[i]); }
    shape.minY = low;
    shape.feet = scan(bands, meshes, posed, stride, low);
    bands.top = high - low;
  }
  return shape;
}
