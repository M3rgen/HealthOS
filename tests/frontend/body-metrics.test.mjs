import test from 'node:test';
import assert from 'node:assert/strict';
import { metricsToMorphs, DEFAULT_NORMAL_RELIEF, FIGURE_BASES, figureOf, normalReliefScale, parseHealthos, reliefParams } from '../../frontend/src/body-metrics.js';

const close = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-12, `${actual} ≠ ${expected}`);
// Recorded from the per-figure calibration of 21 Nov 2026 (measured volumes); synthetic profiles.
const profiles = [
  [{}, 'male', { fat: 0, muscle: 0, scale: 1 }],
  [{ heightCm: 175, weightKg: 69.8, bodyFatPct: 20, musclePct: 40 }, 'male', { fat: 0, muscle: 0, scale: 1 }],
  [{ heightCm: 175, weightKg: 57.9, bodyFatPct: 22, musclePct: 31 }, 'female', { fat: 0, muscle: 0, scale: 1 }],
  [{ heightCm: 180, weightKg: 90, bodyFatPct: 30, musclePct: 45 }, 'male',
    { fat: .5135865541240928, muscle: .46361486895510995, scale: 1.0285714285714285 }],
  [{ heightCm: 180, weightKg: 90, bodyFatPct: 30, musclePct: 45 }, 'female',
    { fat: .5365978227408835, muscle: .6, scale: 1.0285714285714285 }],
  [{ weightKg: 90 }, 'male', { fat: .17947578853842744, muscle: .7625093891909432, scale: 1 }],
  [{ weightKg: 50 }, 'male', { fat: -.3676470588235294, muscle: -.8823529411764707, scale: 1 }],
  [{ weightKg: 50 }, 'female', { fat: -.2928884395011796, muscle: -.5485288129781623, scale: 1 }],
  [{ heightCm: 160, weightKg: 55, bodyFatPct: 12, musclePct: 38 }, 'male',
    { fat: -.6380989254524412, muscle: -.300513364860206, scale: .9142857142857143 }],
  [{ heightCm: 160, weightKg: 55, bodyFatPct: 26, musclePct: 30 }, 'female',
    { fat: .1833991098039626, muscle: .10389233227793343, scale: .9142857142857143 }],
  [{ bodyFatPct: 35, musclePct: 48 }, 'male', { fat: 1, muscle: 1, scale: 1 }],
  [{ bodyFatPct: 8, musclePct: 32 }, 'male', { fat: -.625, muscle: -.625, scale: 1 }],
  [{ bodyFatPct: 40, musclePct: 20 }, 'female', { fat: 1, muscle: -.7142857142857143, scale: 1 }],
  [{ heightCm: 100, weightKg: 350, bodyFatPct: 70, musclePct: 75 }, 'male', { fat: 1, muscle: 1, scale: .82 }],
  [{ heightCm: 250, weightKg: 25, bodyFatPct: 2, musclePct: 10 }, 'female', { fat: -.525, muscle: -.525, scale: 1.2 }],
];

for (const [profile, figure, expected] of profiles) {
  test(`${figure} morph results stay as recorded for ${JSON.stringify(profile)}`, () => {
    const input = Object.freeze(profile);
    const actual = metricsToMorphs(input, figure);
    assert.deepEqual(Object.keys(actual), ['fat', 'muscle', 'scale']);
    for (const key of Object.keys(expected)) close(actual[key], expected[key]);
    const strings = Object.fromEntries(Object.entries(input).map(([key, value]) => [key, String(value)]));
    assert.deepEqual(metricsToMorphs(strings, figure), actual);
  });
}

// Each morph target's measured volume at 1.75 m (litres taken as kg) and nominal prompt fat %: a
// profile equal to one reaches exactly that target and leaves the other axis at the basis, except
// where a limit applies (the woman's muscle_high stops at 0.6).
const targets = {
  male: { fat_high: [104.2, 35], fat_low: [55.7, 8], muscle_high: [86.8, 15], muscle_low: [59.8, 20] },
  female: { fat_high: [91.4, 40], fat_low: [48.6, 14], muscle_high: [74.9, 20], muscle_low: [48.1, 26] },
};
const reach = { male: { muscle_high: 1 }, female: { muscle_high: .6 } };
for (const [figure, shapes] of Object.entries(targets)) {
  test(`${figure} measured shapes reach their own morph target`, () => {
    for (const [target, [weightKg, bodyFatPct]] of Object.entries(shapes)) {
      const { fat, muscle } = metricsToMorphs({ heightCm: 175, weightKg, bodyFatPct }, figure);
      const [axisName, sign] = target === 'fat_high' ? ['fat', 1] : target === 'fat_low' ? ['fat', -1] : target === 'muscle_high' ? ['muscle', 1] : ['muscle', -1];
      close(axisName === 'fat' ? fat : muscle, sign * (reach[figure][target] ?? 1));
      if (axisName === 'fat') close(muscle, 0); // the fat targets carry their own lean mass
    }
  });
}

test('lean and low-muscle together stay within the figure\'s corner limit, in proportion', () => {
  assert.equal(FIGURE_BASES.male.leanLowMuscleLimit, 1.25);
  assert.equal(FIGURE_BASES.female.leanLowMuscleLimit, 1.05);
  for (const figure of /** @type {const} */ (['male', 'female'])) {
    for (const profile of [{ heightCm: 175, weightKg: 42, bodyFatPct: 8 }, { heightCm: 175, weightKg: 40, bodyFatPct: 12 },
      { bodyFatPct: 4, musclePct: 15 }, { heightCm: 190, weightKg: 45, bodyFatPct: 6, musclePct: 20 }]) {
      const { fat, muscle } = metricsToMorphs(profile, figure);
      assert.ok(fat < 0 && muscle < 0, `${figure} ${JSON.stringify(profile)} is in the corner`);
      close(fat + muscle, -FIGURE_BASES[figure].leanLowMuscleLimit);
    }
  }
  // Only the corner is bounded: one thinning axis alone, or thin with more muscle, is kept.
  assert.deepEqual(metricsToMorphs({ bodyFatPct: 8 }), { fat: -1, muscle: 0, scale: 1 });
  const { fat, muscle } = metricsToMorphs({ bodyFatPct: 8, musclePct: 48 });
  assert.equal(fat, -1); assert.ok(muscle > 0);
});

test('the woman\'s muscle_high stops at 0.6, the man\'s at 1', () => {
  const strong = { heightCm: 175, weightKg: 95, bodyFatPct: 15 };
  assert.equal(metricsToMorphs(strong, 'female').muscle, .6);
  assert.equal(metricsToMorphs(strong, 'male').muscle, 1);
  assert.equal(FIGURE_BASES.female.muscleHighMax, .6);
});

test('figure bases differ, unknown figures mean male and the default is male', () => {
  assert.notDeepEqual(FIGURE_BASES.male, FIGURE_BASES.female);
  for (const value of [undefined, null, '', 'other', 'MALE', 'Female']) assert.equal(figureOf(value), 'male');
  assert.equal(figureOf('female'), 'female');
  const profile = { heightCm: 175, weightKg: 57.9, bodyFatPct: 22 };
  assert.deepEqual(metricsToMorphs(profile), metricsToMorphs(profile, 'male'));
  assert.deepEqual(metricsToMorphs(profile, /** @type {any} */ ('other')), metricsToMorphs(profile, 'male'));
  assert.deepEqual(metricsToMorphs(profile, 'female'), { fat: 0, muscle: 0, scale: 1 });
});

test('missing, nonfinite and implausible values independently fall back to the basis', () => {
  const basis = { fat: 0, muscle: 0, scale: 1 };
  assert.deepEqual(metricsToMorphs(), basis);
  assert.throws(() => metricsToMorphs(null), TypeError);
  const bounds = { heightCm: [100, 250], weightKg: [25, 350], bodyFatPct: [2, 70], musclePct: [10, 75] };
  for (const [key, [lo, hi]] of Object.entries(bounds)) {
    for (const value of [undefined, null, '', 'invalid', NaN, Infinity, -Infinity, lo - .01, hi + .01]) {
      assert.deepEqual(metricsToMorphs({ [key]: value }), basis, `${key}: ${value}`);
    }
  }
  assert.deepEqual(metricsToMorphs({ heightCm: 'invalid', weightKg: 90 }), metricsToMorphs({ weightKg: 90 }));
  assert.deepEqual(metricsToMorphs({ weightKg: 0, bodyFatPct: 35, musclePct: 24 }), { fat: 1, muscle: -1, scale: 1 });
});

test('normal relief keeps its original curve, floor, low-fat gain and cap', () => {
  assert.deepEqual(DEFAULT_NORMAL_RELIEF, { max: 1.25, min: .05, exponent: 1.8, fatLowGain: .25 });
  for (const [high, low, expected] of [
    [0, 0, 1], [.3, 0, .5262310526550318], [.5, 0, .2871745887492587],
    [.73, 0, .0947228541342634], [1, 0, .05], [0, 1, 1.25], [.5, .5, .32307141234291603], [2, 0, .05],
  ]) close(normalReliefScale(high, low), expected);
  const custom = Object.freeze({ max: 1.6, min: .1, exponent: 2, fatLowGain: .4 });
  close(normalReliefScale(.5, .5, custom), .3);
  close(normalReliefScale(1, 1, custom), .14);
  close(normalReliefScale(0, 2, custom), 1.6);
});

test('model metadata accepts object/JSON and defaults without evaluating formula strings', () => {
  for (const value of [undefined, null, false, 42, '', '{broken']) {
    assert.equal(parseHealthos(value), null);
    assert.equal(reliefParams(value), DEFAULT_NORMAL_RELIEF);
  }
  const metadata = { skinToneHex: '#c49175', suggestedNormalScale: { max: '1.6', exponent: 2 } };
  assert.equal(parseHealthos(metadata), metadata);
  assert.deepEqual(parseHealthos(JSON.stringify(metadata)), metadata);
  const expected = { max: 1.6, min: .05, exponent: 2, fatLowGain: .25 };
  assert.deepEqual(reliefParams(metadata), expected);
  assert.deepEqual(reliefParams(JSON.stringify(metadata)), expected);
  assert.equal(reliefParams({ suggestedNormalScale: 'invalid' }), DEFAULT_NORMAL_RELIEF);
  assert.deepEqual(reliefParams({ suggestedNormalScale: { formula: 'throw new Error("must not execute")' } }), DEFAULT_NORMAL_RELIEF);
});

test('numeric metadata overrides formula fields, invalid fields use formula then defaults', () => {
  const formula = 'min( 1.6, max( 0.1, pow(1 - fat_high, 2) ) * (1 + 0.4 * fat_low))';
  assert.deepEqual(reliefParams({ suggestedNormalScale: { formula } }), { max: 1.6, min: .1, exponent: 2, fatLowGain: .4 });
  assert.deepEqual(reliefParams({ suggestedNormalScale: { formula, max: '1.8', min: '', exponent: Infinity, fatLowGain: 'bad' } }),
    { max: 1.8, min: .1, exponent: 2, fatLowGain: .4 });
  assert.deepEqual(reliefParams({ suggestedNormalScale: { max: '', min: null, exponent: NaN, fatLowGain: 'bad' } }), DEFAULT_NORMAL_RELIEF);
});
