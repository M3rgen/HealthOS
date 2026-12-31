import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { assertThemeTabTrigger, sourceId } from './budget-theme-tab.mjs';

test('budget module IDs are relative to the frontend source root on each platform', () => {
  for (const [root, separator] of [['/work/src/Health OS/frontend/src', '/'], ['C:\\work\\src\\Health OS\\frontend\\src', '\\']]) {
    assert.equal(sourceId(root, `${root}${separator}plugins${separator}themes.js`), 'plugins/themes.js');
    assert.equal(sourceId(root, `${root}/plugins/themes.css`), 'plugins/themes.css', 'Vite IDs may use slashes on Windows');
    assert.equal(sourceId(root, `${root}/../public/themes.js`), '../public/themes.js');
  }
});

test('a dynamic chunk fetched at module initialization fails the Themes timing check', () => {
  const source = readFileSync(new URL('../../frontend/src/plugins/registry.js', import.meta.url), 'utf8');
  const load = /\bimport\s*\(\s*['"]\.\/themes\.js['"]\s*\)/;
  const call = source.match(load)?.[0];
  assert.ok(call);
  assertThemeTabTrigger(source);
  assert.throws(() => assertThemeTabTrigger(`const early = ${call};\n${source.replace(load, 'early')}`), /only import of Themes/);
  assert.throws(() => assertThemeTabTrigger(`${source}\nvoid import('../plugins/themes');`), /only import of Themes/);
});
