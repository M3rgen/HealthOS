import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { minifiedThemes } from '../../frontend/scripts/minify-themes.mjs';

const FIXTURES = new URL('../fixtures/themes/', import.meta.url);

test("the theme checker's minified sheets are those of themes/ as they are now", async () => {
  const kept = readdirSync(FIXTURES).sort().map(name => [name.replace('.css', ''), readFileSync(new URL(name, FIXTURES), 'utf8')]);
  assert.deepEqual([...await minifiedThemes()].sort(([a], [b]) => (a < b ? -1 : 1)), kept, 'node frontend/scripts/minify-themes.mjs renews them');
});
