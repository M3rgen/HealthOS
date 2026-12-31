import assert from 'node:assert/strict';
import { test } from 'node:test';
import { transform } from '../../frontend/node_modules/lightningcss/node/index.mjs';
import { NIL_INKS, floorScale, readInks } from '../../frontend/src/atlas-inks.js';
import { FIGURE_INKS, FIGURE_TOKENS, OPTIONAL_FIGURE_TOKENS, SHEET_THEMES, rootTokens, sheetText, styleOf } from './theme-fixture.mjs';

/** readInks() on a page whose <html> has these custom properties. @param {import('node:test').TestContext} t */
function page(t) {
  const saved = ['document', 'getComputedStyle'].map(key => /** @type {const} */ ([key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  t.after(() => saved.forEach(([key, was]) => (was ? Object.defineProperty(globalThis, key, was) : Reflect.deleteProperty(globalThis, key))));
  const root = {};
  let tokens = new Map();
  const values = { document: { documentElement: root }, getComputedStyle: (/** @type {unknown} */ element) => { assert.equal(element, root); return styleOf(tokens); } };
  for (const [key, value] of Object.entries(values)) Object.defineProperty(globalThis, key, { value, configurable: true });
  return (/** @type {Map<string, string>} */ next) => { tokens = next; return readInks(); };
}
/** --figure-streak-a → streakA. @param {string} token */
const keyOf = token => token.slice('--figure-'.length).replace(/-(.)/g, (_, letter) => letter.toUpperCase());

test('every sheet gives the figure exactly the values its table held, and Nil needs none', t => {
  const read = page(t);
  assert.deepEqual(Object.keys(FIGURE_INKS).filter(id => id !== 'nil').sort(), SHEET_THEMES);
  for (const [theme, inks] of Object.entries(FIGURE_INKS)) assert.deepEqual(read(rootTokens(sheetText(theme))), inks, theme);
});

test('every sheet names each of its colours itself, and nothing the figure does not read', () => {
  for (const theme of SHEET_THEMES) {
    const own = [...rootTokens(sheetText(theme)).keys()].filter(name => name.startsWith('--figure-'));
    assert.deepEqual(FIGURE_TOKENS.filter(name => !own.includes(name)), [], `${theme} leaves a colour to Nil`);
    assert.deepEqual(own.filter(name => ![...FIGURE_TOKENS, ...OPTIONAL_FIGURE_TOKENS].includes(name)), [], `${theme} sets an unknown property`);
  }
  assert.deepEqual(FIGURE_TOKENS.map(keyOf), Object.keys(NIL_INKS));
});

test('a sheet writes each value out as one colour or keyword, on :root alone', () => {
  // The browser resolves var() before the figure reads a property, so only the sheet's text can show one.
  for (const theme of SHEET_THEMES) {
    const own = [...rootTokens(sheetText(theme))].filter(([name]) => name.startsWith('--figure-'));
    for (const [name, value] of own) assert.match(value.trim(), name === '--figure-floor-width' ? /^(narrow|full)$/ : /^#[0-9a-f]{6}$/, `${theme} ${name}`);
    assert.equal([...sheetText(theme).replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/--figure-[\w-]+\s*:/g)].length, own.length, `${theme} sets one elsewhere or twice`);
  }
});

test('a figure colour is read in three or six digits, in either case and with space around it; other forms are Nil\'s', t => {
  const read = page(t), light = (/** @type {string} */ value) => read(new Map([['--figure-model-light', value]])).modelLight;
  for (const [value, ink] of /** @type {const} */ ([['#a0c', 0xaa00cc], ['#A0C', 0xaa00cc], ['#aa00cc', 0xaa00cc], ['#AA00CC', 0xaa00cc], ['  #aa00cc\n', 0xaa00cc], ['\t#a0c ', 0xaa00cc]]))
    assert.equal(light(value), ink, JSON.stringify(value));
  // The theme checker refuses these for a figure token.
  for (const value of ['rgb(170 0 204)', 'hsl(290 100% 40%)', 'oklch(0.5 0.25 320)', '#aa00ccff', '#a0cf', 'white']) assert.equal(light(value), NIL_INKS.modelLight, value);
});

test("a CSS minifier changes no value", t => {
  const read = page(t);
  let short = 0;
  for (const [theme, inks] of Object.entries(FIGURE_INKS)) {
    const block = `:root{${[...rootTokens(sheetText(theme))].map(([name, value]) => `${name}:${value}`).join(';')}}`;
    const tokens = rootTokens(transform({ filename: `${theme}.css`, code: Buffer.from(block), minify: true }).code.toString());
    short += [...tokens].filter(([name, value]) => name.startsWith('--figure-') && value.length === 4).length;
    assert.deepEqual(read(tokens), inks, theme);
  }
  assert.ok(short > 0, 'it does shorten some of them (#ffffff to #fff)');
});

test("a missing or malformed value takes Nil's for that one property, and the others stay the theme's", t => {
  const read = page(t);
  const whole = rootTokens(sheetText('kobalt'));
  const bad = [undefined, '', ' ', 'red', '#', '#12', '#1234', '#12345', '#1234567', '#11223344', '#gg0000', '#12 456', '0x112233', '112233', 'rgb(1 2 3)', 'var(--nothing)', '"#112233"', '#112233 #112233'];
  for (const token of FIGURE_TOKENS) for (const value of bad) {
    const tokens = new Map(whole), key = /** @type {keyof typeof NIL_INKS} */ (keyOf(token));
    if (value === undefined) tokens.delete(token); else tokens.set(token, value);
    const expected = { ...FIGURE_INKS.kobalt, [key]: NIL_INKS[key] };
    if (key === 'modelLight') expected.streakCore = NIL_INKS.modelLight; // Without its own ink the midline follows the light.
    assert.deepEqual(read(tokens), expected, `${token}: ${value}`);
  }
  assert.equal(read(new Map([['--figure-floor', ' #AbCdEf ']])).floor, 0xabcdef, 'spaces and capitals are no mistake');
});

test("a malformed optional value is as if it were not there", t => {
  const read = page(t);
  const light = NIL_INKS.modelLight;
  assert.equal(read(new Map([['--figure-streak-core', 'ink']])).streakCore, light);
  assert.equal(read(new Map([['--figure-model-light', '#abc'], ['--figure-streak-core', '#12']])).streakCore, 0xaabbcc);
  for (const [ink, peak] of [['#112233', ''], ['', '#112233'], ['#112233', 'white'], ['green', '#112233']])
    assert.equal(read(new Map([['--figure-screen-ink', ink], ['--figure-screen-peak', peak]])).screen, null, `${ink} ${peak}: one colour needs both`);
  assert.deepEqual(read(new Map([['--figure-screen-ink', '#000'], ['--figure-screen-peak', '#112233']])).screen, [0, 0x112233], 'black is a colour');
  for (const value of ['', 'full', '1', 'Narrow', 'narrow narrow', '#112233']) assert.equal(read(new Map([['--figure-floor-width', value]])).narrowFloor, false, value);
  assert.equal(read(new Map([['--figure-floor-width', 'narrow']])).narrowFloor, true);
});

test('the floor ring narrows to the panel only where the theme asks for it', () => {
  for (const [theme, inks] of Object.entries(FIGURE_INKS)) {
    const narrows = ['kobalt', 'fosfor', 'pist'].includes(theme);
    assert.equal(floorScale(inks, .265), narrows ? .5 : 1, theme);
    assert.equal(floorScale(inks, 2), 1, theme);
  }
});
