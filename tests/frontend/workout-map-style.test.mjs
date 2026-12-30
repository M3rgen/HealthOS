import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mapLayers } from '../../frontend/src/workout-map-style.js';

// The browser's own colour parser is played by a table; tests/browser/workout-detail.cjs has the real one.
const KNOWN = { '#808080': [128, 128, 128], 'rgb(11 49 131)': [11, 49, 131], 'hsl(221 85% 28%)': [11, 49, 131], 'oklch(0.34 0.15 264)': [11, 49, 131], white: [255, 255, 255] };

/** The map's route and land colours on a page whose --amber and --surface are `value`. */
function colours(t, value) {
  const saved = ['document', 'getComputedStyle'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
  t.after(() => saved.forEach(([key, was]) => (was ? Object.defineProperty(globalThis, key, was) : Reflect.deleteProperty(globalThis, key))));
  let style = '', painted = [];
  const context = { get fillStyle() { return style; }, set fillStyle(next) { if (Object.hasOwn(KNOWN, next)) style = next; },
    clearRect() {}, fillRect() { painted = KNOWN[style]; }, getImageData: () => ({ data: Uint8ClampedArray.from([...painted, 255]) }) };
  const values = { document: { documentElement: {}, createElement: () => ({ getContext: () => context }) },
    getComputedStyle: () => ({ getPropertyValue: name => (['--amber', '--surface'].includes(name) ? value : '#101918') }) };
  for (const [key, own] of Object.entries(values)) Object.defineProperty(globalThis, key, { value: own, configurable: true });
  const paint = Object.fromEntries(mapLayers().map(layer => [layer.id, layer.paint]));
  return [paint.route['line-color'], paint.earth['fill-color']];
}

test('the map takes a theme colour in every form a sheet may write it, and grey only for what is no colour', t => {
  const blue = 'rgb(11,49,131)';
  for (const [value, expected] of [
    ['#0b3183', blue], ['#0B3183', blue], ['  #0b3183\n', blue], ['#fff', 'rgb(255,255,255)'], ['#FFF', 'rgb(255,255,255)'], [' #a0c ', 'rgb(170,0,204)'],
    ['rgb(11 49 131)', blue], ['hsl(221 85% 28%)', blue], [' oklch(0.34 0.15 264) ', blue], ['white', 'rgb(255,255,255)'],
    ['none', 'rgb(128,128,128)'], ['', 'rgb(128,128,128)'], ['#ff', 'rgb(128,128,128)'],
  ]) assert.deepEqual(colours(t, value), [expected, expected], JSON.stringify(value));
});
