#!/usr/bin/env node
// Writes tests/fixtures/themes/<id>.css: every sheet of themes/ as Vite's minifier leaves it. The theme checker
// has to accept that spelling of a sheet too, and its tests read these files (tests/support/theme_packages.py).
// Run it after a sheet has changed: node frontend/scripts/minify-themes.mjs. tests/frontend/theme-minified.test.mjs
// fails until then.
import { existsSync, readdirSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';

const THEMES = new URL('../../themes/', import.meta.url), FIXTURES = new URL('../../tests/fixtures/themes/', import.meta.url);

/** @returns {Promise<Map<string, string>>} id → minified sheet, of every theme in themes/ */
export async function minifiedThemes() {
  const ids = readdirSync(THEMES).filter(id => existsSync(new URL(`${id}/theme.css`, THEMES))).sort();
  const input = Object.fromEntries(ids.map(id => [id, fileURLToPath(new URL(`${id}/theme.css`, THEMES))]));
  const { output } = /** @type {import('vite').Rollup.RollupOutput} */ (await build({
    configFile: false, publicDir: false, logLevel: 'silent', build: { write: false, rollupOptions: { input, output: { assetFileNames: '[name][extname]' } } },
  }));
  return new Map(output.flatMap(file => (file.type === 'asset' && file.fileName.endsWith('.css') ? [[file.fileName.slice(0, -4), String(file.source)]] : [])));
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  for (const [id, css] of await minifiedThemes()) writeFileSync(new URL(`${id}.css`, FIXTURES), css);
}
