// What a region light on the figure means, as numbers (no three.js, no DOM): the head stands for
// sleep, the chest for the resting heart rate, the feet for steps. A missing value gives no light.
// The scales only set a brightness and are never shown; the product has no step or sleep goal.
import { clamp } from './atlas-rhythm.js';

/** @typedef {'steps' | 'sleep' | 'heart'} Region */
/**
 * `value` in the API's units: steps, seconds asleep or beats per minute. `day` marks the quiet light
 * of a day inspected in the step trend: feet only, no moving wave, and the stripes do not wait for it.
 * @typedef {{region: Region, value: number, day?: boolean}} Light
 */

/** The shader's number for each region (atlas/region.glsl). @type {readonly Region[]} */
export const REGIONS = Object.freeze(['steps', 'sleep', 'heart']);

/** @type {Record<Region, (value: number) => number>} */
const LEVEL = { steps: value => clamp(value / 10000), sleep: value => clamp(value / 32400), heart: value => value / 60 };

/** A usable light, or null: an unknown region or a missing value lights nothing. @param {unknown} light @returns {Light | null} */
export function cleanLight(light) {
  const { region, value, day } = /** @type {Partial<Light>} */ (light ?? {});
  if (!region || !REGIONS.includes(region) || typeof value !== 'number' || !Number.isFinite(value)) return null;
  return { region, value, day: day === true && region === 'steps' };
}

/** Whether two lights look the same. @param {Light | null} a @param {Light | null} b */
export const sameLight = (a, b) => a === b || Boolean(a && b && a.region === b.region && a.value === b.value && a.day === b.day);

/** The shader's inputs for a light. @param {Light} light */
export const lightLevels = ({ region, value, day }) => ({
  kind: REGIONS.indexOf(region),
  signal: day ? 0 : LEVEL[region](value),
  trend: day ? .34 + .47 * clamp(value / 12000) : 0,
});
