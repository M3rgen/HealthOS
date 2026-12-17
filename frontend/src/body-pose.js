// The figure's named poses. Each is a one-key glTF animation (`pose_<name>`) of joint rotations and
// the hips' position, with a companion `pose_<name>__fat_high` that opens the arms a little so they
// do not sink into a heavy body; the shown pose blends the two by the fat_high morph weight. A new
// pose is eased in joint by joint (slerp) from whatever is shown, so it can interrupt a transition.
// No AnimationMixer: the clips are only read for their values.
import { Quaternion } from 'three';
import { POSES } from './pose-choice.js';

export const TWEEN_MS = 600;
const NOT_RUNNING = -1, WAITING_FOR_FRAME = -2;

/** @param {number} t */
const ease = t => (t < .5 ? 4 * t * t * t : 1 - (-2 * t + 2) ** 3 / 2);

/**
 * The eased 0 → 1 clock of one 600 ms change (shape, pose, the turn into the side profile). A
 * started change waits for the next animation frame's timestamp; `k` is 1 at rest.
 */
export function createClock() {
  let start = NOT_RUNNING, k = 1;
  return {
    get k() { return k; },
    get running() { return start !== NOT_RUNNING; },
    /** @param {boolean} animate */
    start(animate) { k = animate ? 0 : 1; start = animate ? WAITING_FOR_FRAME : NOT_RUNNING; },
    /** Advances by one frame; true when `k` moved. @param {number} timestamp */
    step(timestamp) {
      if (start === WAITING_FOR_FRAME) start = timestamp;
      else if (start < 0) return false;
      k = ease(Math.min(1, (timestamp - start) / TWEEN_MS));
      if (k >= 1) start = NOT_RUNNING;
      return true;
    },
  };
}

/**
 * @typedef {{target: {toArray(out: Float32Array): void, fromArray(values: Float32Array): void}, from: Float32Array,
 *   poses: Map<string, [Float32Array, Float32Array]>}} Channel one joint property: its value per pose, plain and heavy
 */

/** a → b by t into `out`: slerp for a rotation, lerp for a position. @param {Float32Array} out @param {Float32Array} a @param {Float32Array} b @param {number} t */
function mix(out, a, b, t) {
  if (out.length === 4) Quaternion.slerpFlat(out, 0, a, 0, b, 0, t);
  else for (let i = 0; i < out.length; i++) out[i] = a[i] + (b[i] - a[i]) * t;
}

/**
 * Joint channels of `model`, one per track of `pose_relaxed` (a joint's rotation, the hips' position;
 * one key, so 4 or 3 values), with each pose's plain and heavy value. The figures' clips list their
 * tracks in one order; a missing track keeps the relaxed value. A model without the clips (an
 * unrigged figure) has none.
 * @param {import('./body-types').Object3D & {getObjectByName(name: string): any}} model
 * @param {{name: string, tracks: {name: string, values: Float32Array}[]}[]} clips
 * @returns {Channel[]}
 */
function readChannels(model, clips) {
  /** @param {string} name */
  const tracks = name => clips.find(clip => clip.name === name)?.tracks ?? [];
  return tracks('pose_relaxed').map((track, t) => {
    const [name, property] = track.name.split('.');
    /** @param {string} clip @param {Float32Array} fallback */
    const value = (clip, fallback) => tracks(clip)[t]?.values ?? fallback;
    /** @type {Channel['poses']} */
    const poses = new Map(POSES.map(pose => {
      const plain = value(`pose_${pose}`, track.values);
      return [pose, [plain, value(`pose_${pose}__fat_high`, plain)]];
    }));
    return { target: model.getObjectByName(name)?.[property], from: new Float32Array(track.values.length), poses };
  }).filter(channel => channel.target);
}

export function createPoser() {
  /** @type {Channel[]} */
  let channels = [];
  /** @type {import('./pose-choice.js').Pose} */
  let pose = POSES[0];
  const value = new Float32Array(4), clock = createClock();
  return {
    get pose() { return pose; },
    /** A transition is running. */
    get moving() { return clock.running; },
    /** @param {Parameters<typeof readChannels>[0]} model @param {Parameters<typeof readChannels>[1]} clips */
    attach(model, clips) { channels = readChannels(model, clips); clock.start(false); },
    detach() { channels = []; },
    /** @param {import('./pose-choice.js').Pose} next @param {boolean} animate */
    set(next, animate) {
      if (next === pose && !clock.running) return;
      pose = next;
      for (const channel of channels) channel.target.toArray(channel.from);
      clock.start(animate && channels.length > 0);
    },
    /** Advances a running transition; true when the joints must be placed again. */
    step: clock.step,
    /** Sets the joints for the transition's progress and the fat_high weight. @param {number} fat */
    place(fat) {
      const k = clock.k;
      if (!channels.length) return;
      for (const channel of channels) {
        const out = value.subarray(0, channel.from.length);
        const [plain, heavy] = /** @type {[Float32Array, Float32Array]} */ (channel.poses.get(pose));
        mix(out, plain, heavy, fat);
        if (k < 1) mix(out, channel.from, out, k);
        channel.target.fromArray(out);
      }
    },
  };
}
