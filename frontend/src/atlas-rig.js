// The breath (ported from the Atlas 18 prototype). One quiet inhale, then a slower release, between
// 1.85 s and 4.25 s of the cycle: the ribs rise about 9 mm and widen, the collar and shoulders
// follow, and the elbows and wrists trail them a little. The weight moves 5–6 mm onto one leg with
// the feet planted, and the cloth lags the breath. The head is carried, never turned. Joints are
// posed from their rest pose on every frame, so the figure always returns to the same stance.
import { Euler, Matrix4, Vector2, Vector3 } from 'three';
import { OPEN_END, OPEN_START } from './atlas-rhythm.js';
import { smooth } from './atlas-bind.js';

/** Joints the breath drives; a model without all of them (the previous figures) stays still. */
export const ACTIVE = Object.freeze(['hips', 'thigh_L', 'thigh_R', 'foot_L', 'foot_R', 'spine', 'chest', 'neck',
  'clavicle_L', 'upper_L', 'lower_L', 'hand_L', 'clavicle_R', 'upper_R', 'lower_R', 'hand_R']);
const SIDES = /** @type {const} */ ([['L', 1], ['R', -1]]);

/** @typedef {{b: any, rest: any, local: any}} Joint three.js Bone with its rest world and local matrices */
/** @typedef {{pose: (t: number) => void, joints: Readonly<Record<string, Joint>>}} Rig */

/** @param {any} root three.js Object3D @returns {Record<string, Joint>} */
function collectJoints(root) {
  root.updateMatrixWorld(true);
  /** @type {Record<string, Joint>} */
  const joints = {};
  root.traverse((/** @type {any} */ node) => {
    if (node.isBone) joints[node.name] = { b: node, rest: node.matrixWorld.clone(), local: node.matrix.clone() };
  });
  return joints;
}

/**
 * Places joints relative to their rest pose in world space; each is solved against its parent's
 * current matrix, so expanding the chest never scales the skull or lengthens a forearm.
 * @param {Record<string, Joint>} joints
 */
function createMover(joints) {
  const delta = new Matrix4(), local = new Matrix4(), rot = new Matrix4(), angles = new Euler();
  /**
   * @param {string} name @param {number[]} offset world offset in metres
   * @param {number[]} [turn] rotation (x, y, z, radians, YXZ) @param {number[]} [scale] width and depth
   */
  function move(name, [x, y, z], [rx, ry, rz] = [0, 0, 0], [width, depth] = [1, 1]) {
    const { b, rest } = joints[name], m = rest.elements;
    delta.makeTranslation(m[12] + x, m[13] + y, m[14] + z);
    rot.makeRotationFromEuler(angles.set(rx, ry, rz, 'YXZ'));
    delta.multiply(rot).multiply(local.makeScale(width, 1, depth));
    delta.multiply(local.makeTranslation(-m[12], -m[13], -m[14]));
    b.matrix.copy(b.parent.matrixWorld).invert().multiply(delta).multiply(rest);
    b.updateMatrixWorld(true);
  }
  /**
   * Keeps the elbow or wrist where its parent carried it and only damps its world orientation, so
   * no limb stretches or slides. @param {string} name @param {number} pitch @param {number} roll
   */
  function follow(name, pitch, roll) {
    const p = joints[name].b.matrixWorld.elements, r = joints[name].rest.elements;
    move(name, [p[12] - r[12], p[13] - r[13], p[14] - r[14]], [pitch, 0, roll]);
  }
  return { move, follow };
}

/**
 * Each leg turns about its planted ankle; the pelvis follows the midpoint of the two hip sockets.
 * The feet keep their orientation.
 * @param {Record<string, Joint>} joints @param {ReturnType<typeof createMover>['move']} move
 */
function createTransfer(joints, move) {
  const legs = ['L', 'R'].map(id => {
    const hip = `thigh_${id}`, foot = `foot_${id}`;
    const h = new Vector3().setFromMatrixPosition(joints[hip].rest);
    const a = new Vector3().setFromMatrixPosition(joints[foot].rest);
    return { hip, foot, dx: h.x - a.x, dy: h.y - a.y, lift: 0 };
  });
  /** @param {number} amount sideways shift of the pelvis in metres */
  return amount => {
    let y = 0;
    for (const leg of legs) {
      leg.lift = Math.sqrt(leg.dy * leg.dy - 2 * leg.dx * amount - amount * amount) - leg.dy;
      y += leg.lift * .5;
    }
    move('hips', [amount, y, 0]);
    for (const { hip, foot, dx, dy, lift } of legs) {
      move(hip, [amount, lift, 0], [0, 0, Math.atan2(dx, dy) - Math.atan2(dx + amount, dy + lift)]);
      move(foot, [0, 0, 0]);
    }
  };
}

/**
 * The breath's joint motion at cycle time t, inside the breath window.
 * @param {{move: ReturnType<typeof createMover>['move'], follow: (name: string, pitch: number, roll: number) => void,
 *   transfer: (amount: number) => void, fabric: any, female: boolean}} parts @param {number} t
 */
function breathe({ move, follow, transfer, fabric, female }, t) {
  /** @param {number} lag */
  const breath = lag => .75 * smooth(OPEN_START + lag, 2.80 + lag, t) * (1 - smooth(2.80 + lag, 4.12 + .65 * lag, t));
  const abdomen = breath(0), rib = breath(.056), collar = breath(.106), arm = breath(.14), forearm = breath(.17), wrist = breath(.19);
  const rise = .012 * rib, spread = .006 * collar;
  const shift = (female ? -.0058 : .0048) * smooth(1.92, 3.10, t) * (1 - smooth(3.10, 4.23, t));
  transfer(shift);
  const lag = wrist - abdomen;
  fabric.set((female ? .006 : .004) * lag, (female ? .010 : .002) * lag);
  move('spine', [shift * .72, .002 * abdomen, .006 * abdomen], [-.006 * abdomen, 0, 0], [1 + .012 * abdomen, 1 + .043 * abdomen]);
  move('chest', [shift * .31, rise, .008 * rib], [-.024 * rib, 0, 0], [1 + .032 * rib, 1 + .068 * rib]);
  move('neck', [shift * .11, .007 * collar, -.002 * collar]);
  for (const [suffix, side] of SIDES) {
    move(`clavicle_${suffix}`, [shift * .31 + side * .002 * collar, rise, .004 * rib], [0, side * .058 * collar, side * .041 * collar]);
    move(`upper_${suffix}`, [shift * .31 + side * spread, rise + .006 * collar, -.006 * collar], [-.016 * arm, 0, side * .018 * arm]);
    follow(`lower_${suffix}`, -.032 * forearm, -side * .019 * forearm);
    follow(`hand_${suffix}`, -.012 * wrist, -side * .010 * wrist);
  }
}

/**
 * The rig of a loaded Atlas athlete, or null when the model lacks the joints (it then stands still).
 * `sleeves` switch the repaired skin weights on while the figure moves (atlas-bind.js); `fabric` is
 * the cloth-lag uniform's Vector2.
 * @param {any} root three.js Object3D @param {{female: boolean, sleeves: ((moving: boolean) => void)[], fabric?: any}} parts
 * @returns {Rig | null}
 */
export function createRig(root, { female, sleeves, fabric = new Vector2() }) {
  const joints = collectJoints(root);
  if (ACTIVE.some(name => !joints[name]?.b.parent)) return null;
  for (const name of ACTIVE) joints[name].b.matrixAutoUpdate = false;
  const { move, follow } = createMover(joints);
  const parts = { move, follow, transfer: createTransfer(joints, move), fabric, female };
  let bound = false;
  /** @param {number} t cycle time, 0 … 6 */
  function pose(t) {
    const moving = t > OPEN_START + 1e-5 && t < OPEN_END - 1e-5;
    if (bound !== moving) { for (const apply of sleeves) apply(moving); bound = moving; }
    fabric.set(0, 0);
    if (moving) { breathe(parts, t); return; }
    for (const name of ACTIVE) {
      const { b, local } = joints[name];
      b.matrix.copy(local);
      b.matrixWorldNeedsUpdate = true;
    }
    root.updateMatrixWorld(true);
  }
  return { pose, joints };
}
