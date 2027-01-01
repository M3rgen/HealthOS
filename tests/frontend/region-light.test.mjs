import assert from 'node:assert/strict';
import { test } from 'node:test';
import { REGIONS, cleanLight, lightLevels } from '../../frontend/src/atlas-light.js';
import { FOCUS_MS, MOUSE_MS, SELECT_MS, createHighlight } from '../../frontend/src/region-highlight.js';
import { en, tr } from '../../frontend/src/i18n/figure-regions.js';
import { SHEET_THEMES, rootTokens, sheetText } from './theme-fixture.mjs';

/** The two inks of a region's light, as the theme's sheet writes them. @param {string} theme @param {string} region */
const lightInks = (theme, region) => ['ink', 'core'].map(part => rootTokens(sheetText(theme)).get(`--figure-${region}-${part}`)?.trim() ?? '');

test('a missing or invalid value lights nothing; zero is a value', () => {
  for (const light of [null, undefined, {}, { region: 'steps', value: null }, { region: 'steps', value: NaN }, { region: 'knees', value: 3 }])
    assert.equal(cleanLight(light), null, JSON.stringify(light));
  assert.deepEqual(cleanLight({ region: 'steps', value: 0 }), { region: 'steps', value: 0, day: false });
  assert.equal(cleanLight({ region: 'sleep', value: 25200, day: true })?.day, false, 'only steps have a day light');
});

test('the light levels are bounded and grow with the value', () => {
  assert.deepEqual(lightLevels({ region: 'steps', value: 50000 }), { kind: 0, signal: 1, trend: 0 });
  assert.equal(lightLevels({ region: 'sleep', value: 16200 }).signal, .5);
  assert.equal(lightLevels({ region: 'heart', value: 60 }).signal, 1);
  const [low, high, over] = [3950, 10348, 99999].map(value => lightLevels({ region: 'steps', value, day: true }));
  assert.ok(low.trend > .34 && high.trend > low.trend && over.trend <= .81 + 1e-9);
  assert.equal(low.signal, 0, 'the moving wave stays for direct input');
});

test('every theme but the default has its own ink and core for every region', () => {
  // The sheet itself is asked: readInks() would answer for a missing ink with Nil's (atlas-inks.test.mjs).
  for (const theme of SHEET_THEMES) for (const region of REGIONS)
    for (const ink of lightInks(theme, region)) assert.match(ink, /^#[0-9a-f]{6}$/, `${theme} ${region}`);
});

test('Fosfor lights every region in one red of Wada 282, and names them in it; Baskı lights the head in the indigo of 339', () => {
  const channels = (/** @type {string} */ hex) => [1, 3, 5].map(at => parseInt(hex.slice(at, at + 2), 16));
  const hue = (/** @type {string} */ hex) => {
    const [r, g, b] = channels(hex), max = Math.max(r, g, b), span = max - Math.min(r, g, b);
    return (60 * (max === r ? (g - b) / span : max === g ? 2 + (b - r) / span : 4 + (r - g) / span) + 360) % 360;
  };
  const red = lightInks('fosfor', 'heart');
  for (const [inks, wada] of /** @type {const} */ ([[red, '#da525d'], [lightInks('baski', 'sleep'), '#40456a']]))
    for (const ink of inks) assert.ok(Math.abs((hue(ink) - hue(wada) + 540) % 360 - 180) < 3, ink);
  for (const region of REGIONS) assert.deepEqual(lightInks('fosfor', region), red, region);
  // Every rule of the sheet that colours the value beside a light, whatever it sets: a token would bring another colour back.
  const tags = (/** @type {string} */ theme) => [...sheetText(theme)
    .replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]*)\{[^{}]*--tag:\s*([^;}]+)/g)].map(match => [match[1].trim(), match[2].trim()]);
  assert.deepEqual(tags('fosfor'), [['.region-tag', red[0]]], 'one colour for the value beside any light');
  assert.deepEqual(tags('baski'), [['.region-tag[data-region="sleep"]', '#40456a']], "the head's value in the indigo of its light");
});

/** @param {import('node:test').TestContext} t */
function highlight(t, values = { steps: 5847, sleep: 26760, heart: 55 }) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const env = { values, state: null };
  env.lights = createHighlight({ reading: region => values[region], onChange: state => { env.state = state; } });
  env.region = () => (env.state?.light ? (env.state.light.day ? `day ${env.state.light.value}` : env.state.light.region) : null);
  return env;
}

test('a step light under a resting mouse ends after 1.5 s; sleep and heart stay', t => {
  const env = highlight(t);
  env.lights.look('steps', true);
  t.mock.timers.tick(900);
  env.lights.look('steps', true);
  t.mock.timers.tick(MOUSE_MS - 1);
  assert.equal(env.region(), 'steps', 'movement starts the time again');
  t.mock.timers.tick(1);
  assert.equal(env.region(), null);
  env.lights.look('sleep', true);
  t.mock.timers.tick(60000);
  assert.equal(env.region(), 'sleep');
});

test('a pinned region comes back after another one was looked at', t => {
  const env = highlight(t);
  env.lights.pin('heart');
  env.lights.look('sleep', true);
  assert.equal(env.region(), 'sleep');
  env.lights.leave(130, () => null);
  t.mock.timers.tick(130);
  assert.equal(env.region(), 'heart');
  env.lights.inspect(4000);
  assert.equal(env.region(), 'heart', 'an inspected day does not outshine a pin');
  env.lights.pin(null);
  assert.equal(env.region(), 'day 4000');
});

test('a chosen region answers for 2.4 s and ends an older pin', t => {
  const env = highlight(t);
  env.lights.pin('heart');
  env.lights.choose('steps');
  env.lights.inspect(5847);
  env.lights.leave(0, () => null);
  t.mock.timers.tick(SELECT_MS - 1);
  assert.equal(env.region(), 'steps');
  t.mock.timers.tick(1);
  assert.equal(env.region(), 'day 5847');
  env.lights.inspect(null);
  assert.equal(env.region(), null);
});

test('focus lights a region where it rests, not where it passes', t => {
  const env = highlight(t);
  for (const region of ['sleep', 'heart', 'steps']) {
    env.lights.look(region);
    t.mock.timers.tick(FOCUS_MS - 1);
    assert.equal(env.region(), null, region);
    env.lights.leave(0, () => null);
  }
  t.mock.timers.tick(1000);
  assert.equal(env.region(), null);
});

test('while another view has the figure nothing lights; a pin waits for its return', t => {
  const env = highlight(t);
  env.lights.pin('heart');
  env.lights.hold(true);
  assert.deepEqual([env.region(), env.state.lit], [null, null]);
  env.lights.look('sleep', true);
  env.lights.inspect(4000);
  env.lights.settle();
  env.lights.refresh();
  t.mock.timers.tick(5000);
  assert.equal(env.region(), null);
  env.lights.hold(false);
  assert.equal(env.region(), 'heart');
});

test('no value, no light; losing the window ends pointer lights but not a pin', t => {
  const env = highlight(t, { steps: null, sleep: 26760, heart: 55 });
  env.lights.look('steps', true);
  assert.equal(env.region(), null);
  env.lights.look('sleep');
  t.mock.timers.tick(FOCUS_MS);
  assert.equal(env.region(), 'sleep');
  env.lights.settle();
  assert.equal(env.region(), null);
  env.lights.pin('heart');
  env.lights.settle();
  assert.equal(env.region(), 'heart');
});

test('the region texts exist in both languages', () => {
  const shape = value => (typeof value === 'function' ? `function/${value.length}` : value && typeof value === 'object'
    ? Object.fromEntries(Object.entries(value).map(([key, item]) => [key, shape(item)])) : typeof value);
  assert.deepEqual(shape(en), shape(tr));
});
