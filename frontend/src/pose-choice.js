// The body figure's pose: one of five, relaxed by default, remembered in this browser only (like
// the language choice). Shared by the picker on the page and the 3D viewer that loads later.
import { stored } from './local-store.js';

/** @typedef {'relaxed' | 'flex' | 'side' | 'run' | 'walk'} Pose */
/** @type {readonly Pose[]} */
export const POSES = ['relaxed', 'flex', 'side', 'run', 'walk'];
const KEY = 'healthos.body.pose';

/** Anything else (unset, garbage, a pose this version does not know) is the relaxed stance. @param {unknown} value @returns {Pose} */
export const cleanPose = value => POSES.find(pose => pose === value) ?? 'relaxed';

/** Reads the stored pose without a value, stores one with it. @param {Pose} [value] @returns {Pose} */
export const storedPose = value => (value ? (stored(KEY, value), value) : cleanPose(stored(KEY)));
