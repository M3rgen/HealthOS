// Each figure is a 1.75 m model with its own basis and four morph targets. The weight each shape
// stands for is its enclosed volume, measured on the mesh at 1.75 m, at about 1 kg per litre; the
// fat percentages are still the nominal values of the prompts the shapes were generated from, not
// measurements. The mapping is approximate by design.
//   male:   basis 69.8 L at ~20 % fat; fat_high 104.2 L / 35 %, fat_low 55.7 L / 8 %,
//           muscle_high 86.8 L / 15 %, muscle_low 59.8 L / 20 %.
//   female: basis 57.9 L at ~22 % fat; fat_high 91.4 L / 40 %, fat_low 48.6 L / 14 %,
//           muscle_high 74.9 L / 20 %, muscle_low 48.1 L / 26 %.
// The skeletal-muscle percentages of the bases are assumptions: the prompts name none.
// Two corners of the shape space are not believable bodies and are bounded (see limitMorphs):
// lean and low-muscle together, and the woman's full muscle_high.
const HEIGHT_CM = 175;
const M2 = (HEIGHT_CM / 100) ** 2;
/**
 * Fat-mass and fat-free-mass index of a body at 175 cm, in the same operation order as
 * metricsToMorphs so that a profile equal to a basis maps exactly to 0.
 * @param {number} kg @param {number} fatPct
 */
function indices(kg, fatPct) {
  const bmi = kg / M2, fmi = bmi * fatPct / 100;
  return { fmi, ffmi: bmi - fmi };
}

/** @typedef {{heightCm?: number, weightKg?: number, bodyFatPct?: number, musclePct?: number}} BodyMetrics */

/** @param {number} v @param {number} lo @param {number} hi */
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
/** @param {unknown} value @param {number} lo @param {number} hi */
function plausible(value, lo, hi) {
  const n = value == null || value === '' ? NaN : Number(value);
  return Number.isFinite(n) && n >= lo && n <= hi ? n : null;
}
// Piecewise-linear signed axis: 0 at basis, ±1 at the chosen "full morph" points.
/** @param {number} value @param {number} basis @param {number} upSpan @param {number} downSpan */
const axis = (value, basis, upSpan, downSpan) => clamp((value - basis) / (value >= basis ? upSpan : downSpan), -1, 1);

/**
 * @typedef {{fatPct: number, musclePct: number, musclePctSpan: number, muscleHighMax: number, leanLowMuscleLimit: number,
 *   fmi: number, ffmi: number,
 *   fmiUp: number, fmiDown: number, ffmiFatUp: number, ffmiFatDown: number, leanUp: number, leanDown: number,
 *   fatPctUp: number, fatPctDown: number}} FigureBasis
 */
/**
 * The fat targets are heavier or lighter bodies, so they carry their own lean mass: at fat axis f the
 * expected FFMI moves from the basis toward the fat target's. Only lean mass beyond that expectation
 * drives the muscle axis, so a heavy body is not also read as a muscular one.
 * @param {FigureBasis} basis @param {number} fat the fat axis, −1 … 1
 */
const expectedFfmi = (basis, fat) => basis.ffmi + (fat >= 0 ? fat * basis.ffmiFatUp : -fat * basis.ffmiFatDown);
/** @param {FigureBasis} basis @param {number} fmi */
const fatAxis = (basis, fmi) => axis(fmi, basis.fmi, basis.fmiUp, basis.fmiDown);

/**
 * @param {{weightKg: number, fatPct: number, musclePct: number, musclePctSpan: number, muscleHighMax: number, leanLowMuscleLimit: number,
 *   fatHigh: [number, number], fatLow: [number, number], muscleHigh: [number, number], muscleLow: [number, number]}} spec
 *   extremes as [kg, fat %] @returns {FigureBasis}
 */
function figureBasis({ weightKg, fatPct, musclePct, musclePctSpan, muscleHighMax, leanLowMuscleLimit, fatHigh, fatLow, muscleHigh, muscleLow }) {
  const at = indices(weightKg, fatPct), high = indices(...fatHigh), low = indices(...fatLow);
  const basis = {
    fatPct, musclePct, musclePctSpan, muscleHighMax, leanLowMuscleLimit, ...at, fmiUp: high.fmi - at.fmi, fmiDown: at.fmi - low.fmi,
    ffmiFatUp: high.ffmi - at.ffmi, ffmiFatDown: low.ffmi - at.ffmi, leanUp: 1, leanDown: 1,
    fatPctUp: fatHigh[1] - fatPct, fatPctDown: fatPct - fatLow[1],
  };
  /** @param {{fmi: number, ffmi: number}} body */
  const lean = body => body.ffmi - expectedFfmi(basis, fatAxis(basis, body.fmi));
  basis.leanUp = lean(indices(...muscleHigh));
  basis.leanDown = -lean(indices(...muscleLow));
  return basis;
}

/** @typedef {'male' | 'female'} Figure */
/** @type {Readonly<Record<Figure, FigureBasis>>} */
export const FIGURE_BASES = Object.freeze({
  // Corner limits, measured volume at an even split: male 1.25 → 54.9 L (fat_low 55.7 L),
  // female 1.05 → about 48 L (between 48.4 L at 1.0 and 47.5 L at 1.1; muscle_low 48.1 L).
  male: figureBasis({ weightKg: 69.8, fatPct: 20, musclePct: 40, musclePctSpan: 8, muscleHighMax: 1, leanLowMuscleLimit: 1.25,
    fatHigh: [104.2, 35], fatLow: [55.7, 8], muscleHigh: [86.8, 15], muscleLow: [59.8, 20] }),
  // At full strength the woman's muscle_high is bodybuilder-like; about 0.6 of it reads as a
  // strong athlete, so that is as far as it goes.
  female: figureBasis({ weightKg: 57.9, fatPct: 22, musclePct: 31, musclePctSpan: 7, muscleHighMax: .6, leanLowMuscleLimit: 1.05,
    fatHigh: [91.4, 40], fatLow: [48.6, 14], muscleHigh: [74.9, 20], muscleLow: [48.1, 26] }),
});
/** Any other value means the default figure. @param {unknown} value @returns {Figure} */
export const figureOf = value => (value === 'female' ? 'female' : 'male');

/**
 * Map profile metrics to two signed morph axes plus a height scale, for one figure's basis B.
 * Missing or implausible values fall back to the basis, so `{}` yields the untouched model.
 *
 * fat axis (−1 … +1 → fat_low … fat_high):
 *   with weight: fat mass index FMI = BMI × fat% (fat% defaults to B's when unknown);
 *     axis = (FMI − B.fmi) / B.fmiUp above basis, / B.fmiDown below: ±1 at the FMI of the
 *     fat_high / fat_low prompt (male 12.0 / 1.5 kg/m², female 12.0 / 2.3 kg/m²).
 *   fat% only: (fat% − B.fatPct) / B.fatPctUp above, / B.fatPctDown below
 *     (male 35 % → +1, 8 % → −1; female 40 % → +1, 14 % → −1).
 * muscle axis (−1 … +1 → muscle_low … muscle_high):
 *   muscle% term: (muscle% × (1 − B.fatPct) / (1 − fat%) − B.musclePct) / B.musclePctSpan
 *     (male 40 ± 8 %, female 31 ± 7 %; fat% defaults to B's).
 *   lean-mass term (needs weight): fat-free mass index FFMI = BMI × (1 − fat%), minus the FFMI
 *     expected at the current fat axis (see expectedFfmi); ±1 at the muscle_high / muscle_low
 *     prompt (male FFMI 24.4 / 15.7 kg/m², female 18.3 / 12.6 kg/m²).
 *   both known → 0.6 × muscle% term + 0.4 × lean-mass term; otherwise whichever exists.
 * scale: height / 175 cm clamped to 0.82 … 1.2; applied as (√s, s, √s) because at a
 *   constant BMI body volume ∝ h², so girth grows with √h while the morphs carry BMI.
 * Height (default 175 cm) is used for BMI so height and weight are always read together.
 */
/**
 * Skeletal muscle is a roughly fixed share of lean mass, so a scale's muscle % falls as fat % rises;
 * it is read at the basis fat % before it is compared with the basis.
 * @param {FigureBasis} basis @param {number | null} musclePct @param {number | null} fatPct
 */
function muscleTerm(basis, musclePct, fatPct) {
  if (musclePct == null) return null;
  const leanShare = (1 - basis.fatPct / 100) / (1 - (fatPct ?? basis.fatPct) / 100);
  return axis(musclePct * leanShare, basis.musclePct, basis.musclePctSpan, basis.musclePctSpan);
}

/**
 * Bounds the two unbelievable corners. Lean and low-muscle both thin the whole body and their
 * deltas add up: together at full strength the figure is far too thin (male 47.3 L, female 39.5 L,
 * where the female mesh also folds). Their summed strength is held to the figure's
 * leanLowMuscleLimit, both scaled down in proportion, which keeps the corner at about the volume of
 * the thinnest single target (see FIGURE_BASES). muscle_high stops at the figure's muscleHighMax.
 * @param {FigureBasis} basis @param {number} fat @param {number} muscle
 */
function limitMorphs(basis, fat, muscle) {
  const thin = -fat - muscle, limit = basis.leanLowMuscleLimit;
  const shrink = fat < 0 && muscle < 0 && thin > limit ? limit / thin : 1;
  return { fat: fat * shrink, muscle: Math.min(muscle * shrink, basis.muscleHighMax) };
}

/** @param {BodyMetrics} [metrics] @param {Figure} [figure] */
export function metricsToMorphs({ heightCm, weightKg, bodyFatPct, musclePct } = {}, figure = 'male') {
  const basis = FIGURE_BASES[figureOf(figure)];
  const height = plausible(heightCm, 100, 250);
  const weight = plausible(weightKg, 25, 350);
  const fatPct = plausible(bodyFatPct, 2, 70);
  const muscleAxis = muscleTerm(basis, plausible(musclePct, 10, 75), fatPct);
  const meters = (height ?? HEIGHT_CM) / 100;
  let fat = 0, muscle = muscleAxis ?? 0;
  if (weight != null) {
    const bmi = weight / (meters * meters);
    const fmi = bmi * (fatPct ?? basis.fatPct) / 100;
    fat = fatAxis(basis, fmi);
    const lean = axis(bmi - fmi - expectedFfmi(basis, fat), 0, basis.leanUp, basis.leanDown);
    muscle = muscleAxis == null ? lean : .6 * muscleAxis + .4 * lean;
  } else if (fatPct != null) fat = axis(fatPct, basis.fatPct, basis.fatPctUp, basis.fatPctDown);
  const scale = height == null ? 1 : clamp(height / HEIGHT_CM, .82, 1.2);
  return { ...limitMorphs(basis, clamp(fat, -1, 1), clamp(muscle, -1, 1)), scale };
}

/**
 * Normal-map strength for the current fat influences. Written for a model whose normal map holds
 * only muscle relief, which must fade under adipose tissue:
 *   normalScale = min(max, max(min, (1 − fat_high)^exponent) · (1 + fatLowGain · fat_low))
 *   defaults: max 1.25, min 0.05, exponent 1.8, fatLowGain 0.25
 *   → 1.0 at fat_high 0, 0.53 @ 0.3, 0.29 @ 0.5, 0.095 @ 0.73, 0.05 @ 1; 1.25 at fat_low 1.
 * Parameters are read from the model's `extras.healthos.suggestedNormalScale` when present, either as
 * numeric fields {max, min, exponent, fatLowGain} or parsed from its `formula` string of exactly
 * this shape; the defaults below apply otherwise. The formula string is never evaluated.
 * Both current figures declare a constant 1 there: their normal maps carry face, hand and fabric
 * detail rather than muscle relief (public/models/PROVENANCE.md).
 */
export const DEFAULT_NORMAL_RELIEF = { max: 1.25, min: .05, exponent: 1.8, fatLowGain: .25 };
/** @param {number} fatHigh @param {number} fatLow @param {typeof DEFAULT_NORMAL_RELIEF} [params] */
export function normalReliefScale(fatHigh, fatLow, params = DEFAULT_NORMAL_RELIEF) {
  const { max, min, exponent, fatLowGain } = params;
  return Math.min(max, Math.max(min, Math.pow(Math.max(0, 1 - fatHigh), exponent)) * (1 + fatLowGain * fatLow));
}
const RELIEF_FORMULA = /min\(\s*([\d.]+)\s*,\s*max\(\s*([\d.]+)\s*,\s*pow\(\s*1\s*-\s*fat_high\s*,\s*([\d.]+)\s*\)\s*\)\s*\*\s*\(\s*1\s*\+\s*([\d.]+)\s*\*\s*fat_low\s*\)\s*\)/;
/** @param {unknown} extras the model's unvalidated glTF extras, an object or JSON text @returns {import('./body-types').HealthosExtras | null} */
export function parseHealthos(extras) {
  if (typeof extras !== 'string') return extras && typeof extras === 'object' ? /** @type {import('./body-types').HealthosExtras} */ (extras) : null;
  try { return JSON.parse(extras); } catch { return null; }
}
/** @param {unknown} extras */
export function reliefParams(extras) {
  const healthos = parseHealthos(extras);
  const suggested = healthos?.suggestedNormalScale;
  if (!suggested || typeof suggested !== 'object') return DEFAULT_NORMAL_RELIEF;
  const parsed = typeof suggested.formula === 'string' ? RELIEF_FORMULA.exec(suggested.formula) : null;
  const fromFormula = parsed ? { max: parsed[1], min: parsed[2], exponent: parsed[3], fatLowGain: parsed[4] } : {};
  /** @param {keyof typeof DEFAULT_NORMAL_RELIEF} key */
  const pick = (key) => {
    for (const value of [suggested[key], fromFormula[key]]) {
      const n = value == null || value === '' ? NaN : Number(value);
      if (Number.isFinite(n)) return n;
    }
    return DEFAULT_NORMAL_RELIEF[key];
  };
  return { max: pick('max'), min: pick('min'), exponent: pick('exponent'), fatLowGain: pick('fatLowGain') };
}
