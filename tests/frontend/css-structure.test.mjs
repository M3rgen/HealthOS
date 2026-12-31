import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { posix } from 'node:path';
import { test } from 'node:test';
import { SHEET_THEMES, sheetText } from './theme-fixture.mjs';

// The stylesheets stay readable and their precedence comes from cascade layers declared in
// style.css (base → components → theme → overrides), never from the order modules happen to import CSS.
const SRC = new URL('../../frontend/src/', import.meta.url);
const read = path => readFileSync(new URL(path, SRC), 'utf8');
const sheets = [
  ...readdirSync(new URL('styles/', SRC)).filter(name => name.endsWith('.css')).map(name => `styles/${name}`),
  ...readdirSync(SRC).filter(name => name.endsWith('.css')),
  'plugins/themes.css',
];
const LAYERS = ['base', 'components', 'theme', 'overrides'];
const DEFERRED = {
  'body.js': 'body.css',
  'body-review.js': 'styles/body-review.css',
  'metric-flow.js': 'styles/metric-flow.css',
  'plan.js': 'plan.css',
  'workout-detail.js': 'workout-detail.css',
  'apple-import.js': 'styles/apple-import.css',
  'identity-rules.js': 'styles/identity-rules.css',
  'sleep-sessions.js': 'styles/sleep-sessions.css',
  'devices.js': 'styles/device-rows.css',
  'baseline.js': 'styles/baseline.css',
  'figure-regions.js': 'styles/figure-regions.css',
  'trend-card.js': 'styles/trend-card.css',
  'explanation-entry.js': 'styles/dashboard-explanation.css',
  'context-journal.js': 'styles/context-journal.css',
  'system-page.js': 'styles/about.css',
  'theme-store.js': 'styles/theme-store.css',
  'plugins/themes.js': 'plugins/themes.css',
};

test('style.css declares the layer order before any rule and imports every sheet into a layer', () => {
  const css = read('style.css').replace(/\/\*[\s\S]*?\*\//g, '');
  const statements = css.split(';').map(part => part.trim()).filter(Boolean);
  assert.equal(statements[0], '@charset "UTF-8"');
  assert.equal(statements[1], `@layer ${LAYERS.join(', ')}`);
  const imports = [...css.matchAll(/@import\s+"([^"]+)"(?:\s+layer\(([\w-]+)\))?/g)];
  const layered = imports.filter(([, path]) => path.startsWith('./'));
  // Only the font's @font-face rules come in unlayered (they cannot conflict with any rule).
  assert.deepEqual(imports.filter(([, path]) => !path.startsWith('./')).map(([, path]) => path), ['@fontsource-variable/inter/opsz.css']);
  for (const [, path, layer] of layered) assert.ok(LAYERS.includes(layer), `${path} is imported without a known layer`);
  const imported = new Set(layered.map(([, path]) => path.slice(2)));
  for (const sheet of sheets.filter(name => !['style.css', ...Object.values(DEFERRED)].includes(name)))
    assert.ok(imported.has(sheet), `${sheet} is not imported (with a layer) by style.css`);
  // Layers follow the declared order in the import list too, so reading top-down matches the cascade.
  const order = layered.map(([, , layer]) => LAYERS.indexOf(layer));
  assert.deepEqual(order, [...order].sort((a, b) => a - b));
});

test('deferred stylesheets put all rules in the components layer', () => {
  for (const sheet of Object.values(DEFERRED)) {
    const css = read(sheet).replace(/\/\*[\s\S]*?\*\//g, '').trim();
    assert.match(css, /^@layer components \{[\s\S]*\}$/, sheet);
  }
});

test('theme stylesheets put all rules in the theme layer and repeat the layer order', () => {
  assert.ok(SHEET_THEMES.length > 0);
  for (const sheet of SHEET_THEMES) {
    const css = sheetText(sheet).replace(/\/\*[\s\S]*?\*\//g, '').trim();
    // The sheet of a stored theme arrives before style.css, so it must declare the same order.
    assert.match(css, new RegExp(`^@layer ${LAYERS.join(', ')};\\s*@layer theme \\{[\\s\\S]*\\}$`), sheet);
    assert.ok(!/@layer theme \{[\s\S]*@layer/.test(css), `${sheet} opens one block`);
    assert.ok(!/@import|animation|transition/.test(css), `${sheet} loads and moves nothing`);
  }
});

/**
 * What in a stylesheet could tell one theme from another: `data-theme` on <html>, the theme's link or
 * its address, or a theme's id. Read as a browser does, without comments, escapes and capitals.
 * @param {string} css
 */
const themed = css => css.replace(/\/\*[\s\S]*?\*\//g, '')
  .replace(/\\(?:([\da-f]{1,6})\s?|([^\n]))/gi, (_, code, sign) => (code ? String.fromCodePoint(parseInt(code, 16)) : sign))
  .toLowerCase().match(new RegExp(`\\[\\s*(?:[\\w-]*\\*?\\|)?\\s*data-theme(?![\\w-])|theme-sheet|/api/themes|\\b(?:${SHEET_THEMES.join('|')})\\b`))?.[0];

test("the page's own stylesheets have no rule for a single theme", () => {
  const every = readdirSync(SRC, { recursive: true }).filter(name => name.endsWith('.css'))
    .map(name => name.replaceAll('\\', '/'));
  for (const sheet of [...sheets, 'plugins/styles.css']) assert.ok(every.includes(sheet), `${sheet} is read`);
  for (const sheet of every) assert.equal(themed(read(sheet)), undefined, `${sheet}: a theme's look belongs in its own sheet`);
  for (const selector of ['[data-theme="deniz"]', '[ data-theme=deniz]', '[DATA-THEME="deniz"]', '[data-\\74heme="deniz"]', '[data-\\000074 heme]', '[data-\\theme]',
    '[/**/data-theme^="d"]', '[*|data-theme]', ':has(#theme-sheet[href*="deniz"])', ':has([data-theme-sheet="deniz"])', ':has(link[href*="/api/themes/deniz"])', ':has(link[href*="baski"])'])
    assert.ok(themed(`:root${selector} .panel { color: red }`), `${selector} is noticed`);
  assert.equal(themed('.theme-card[data-theme-id][aria-current] { color: red }'), undefined, 'the gallery marks its cards for every theme alike');
});

test('JavaScript modules do not import stylesheets themselves (import order is not a cascade tool)', () => {
  const allowed = { 'main.js': ['./style.css'], ...Object.fromEntries(Object.entries(DEFERRED)
    .map(([script, sheet]) => [script, [`./${posix.relative(posix.dirname(script), sheet)}`]])) };
  const modules = new Set([...readdirSync(SRC).filter(name => name.endsWith('.js')), ...Object.keys(DEFERRED)]);
  for (const file of modules) {
    const css = [...read(file).matchAll(/^import\s+'([^']+\.css)';/gm)].map(match => match[1]);
    assert.deepEqual(css, allowed[file] ?? [], `${file} imports CSS`);
  }
});

test('stylesheets are formatted one declaration per line and are not hand-minified', () => {
  const texts = [...sheets.map(sheet => [sheet, read(sheet)]), ...SHEET_THEMES.map(id => [`themes/${id}/theme.css`, sheetText(id)])];
  for (const [sheet, text] of texts) {
    const lines = text.replace(/\/\*[\s\S]*?\*\//g, match => match.replace(/[^\n]/g, '')).split('\n');
    lines.forEach((line, index) => {
      const where = `${sheet}:${index + 1}`;
      if (/url\("data:/.test(line)) return; // inline SVG data URIs stay on one line
      assert.ok(line.length <= 100, `${where} is ${line.length} characters long`);
      assert.ok(!/;\s*\S/.test(line.replace(/url\([^)]*\)/g, '')), `${where} holds more than one declaration`);
      assert.ok(!/\{\s*\S/.test(line), `${where} opens a rule and declares on the same line`);
    });
  }
});
