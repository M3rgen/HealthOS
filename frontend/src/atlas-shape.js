// The athlete's build, from profile values (ported from the Atlas 18 prototype). The figure is a
// representation, not a measurement or a prediction: a day's values are compared with a reference
// record (the newest one), and each difference changes the build a little, inside fixed limits. The
// values of the reference itself give the neutral athlete, whoever the profile belongs to.
//
// Pure and stateless: any day can be shown by passing its values, and a view that moves between two
// days mixes their shapes; every result stays inside the same limits. No three.js here.

/**
 * Profile values in the API's units; null or undefined is a value nobody recorded.
 * @typedef {{heightCm?: number | null, weightKg?: number | null, bodyFatPct?: number | null, musclePct?: number | null}} ProfileValues
 */
/**
 * The shown day's values and the record they are compared with, or a shape already made of them: a
 * view that moves between two days mixes their shapes, because a value only one of them has cannot
 * be mixed (body-review-player.js).
 * @typedef {{values: ProfileValues, reference: ProfileValues, shape?: undefined} | {shape: Shape}} ShapeInput
 */
/** Waist, pelvis with thighs, shoulders with calves (width and depth), standing height. @typedef {[number, number, number, number]} Shape */

/** The largest change of each part, as a fraction, in either direction. @type {Readonly<Shape>} */
export const LIMITS = Object.freeze(/** @type {Shape} */ ([.21, .14, .09, .032]));

/**
 * Inside ±limit; a sum that is not a finite number is neutral, so the shader never receives one.
 * @param {number} value @param {number} limit
 */
const bound = (value, limit) => (Number.isFinite(value) ? Math.min(limit, Math.max(-limit, value)) : 0);

/**
 * The difference from the reference, as a fraction of it; 0 (neutral) while either is missing.
 * @param {number | null | undefined} value @param {number | null | undefined} base
 * @param {number | null | undefined} [unit] what the difference is a fraction of
 */
function change(value, base, unit = base) {
  return value != null && base != null && unit && Number.isFinite(value - base) ? (value - base) / unit : 0;
}

/**
 * The shader's shape (atlas/motion.glsl, `shapeData`). Weight widens the whole build, fat the waist
 * and pelvis, muscle the shoulders and calves.
 * @param {{values: ProfileValues, reference: ProfileValues}} input @returns {Shape}
 */
export function shapeOf({ values, reference }) {
  const weight = change(values.weightKg, reference.weightKg);
  const fat = change(values.bodyFatPct, reference.bodyFatPct, 100); // percentage points
  const muscle = change(values.musclePct, reference.musclePct);
  const height = change(values.heightCm, reference.heightCm);
  return [
    bound(weight * .69 + fat * 1.12, LIMITS[0]),
    bound(weight * .52 + fat * .49, LIMITS[1]),
    bound(muscle * .53 + weight * .12, LIMITS[2]),
    bound(height, LIMITS[3]),
  ];
}
