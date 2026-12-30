import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { addressScripts } from '../../frontend/public-script-address.js';

test('a script of /public has a new address when its content changes, and only then', t => {
  const folder = mkdtempSync(path.join(tmpdir(), 'script-address-'));
  t.after(() => rmSync(folder, { recursive: true, force: true }));
  mkdirSync(path.join(folder, 'assets'));
  const page = '<script src="/assets/a-boot.js"></script><script type="module" src="/src/main.js"></script>';
  const address = content => { writeFileSync(path.join(folder, 'assets/a-boot.js'), content); return addressScripts(page, folder); };
  const first = address('1;');
  assert.match(first, /^<script src="\/assets\/a-boot\.js\?v=[0-9a-f]{12}"><\/script><script type="module" src="\/src\/main\.js"><\/script>$/);
  assert.equal(address('1;'), first);
  assert.notEqual(address('2;'), first);
  assert.throws(() => addressScripts('<script src="/assets/gone.js"></script>', folder), /asks for \/assets\/gone\.js, which is not in \/public/);
});

test('both scripts of index.html get one', () => {
  const html = addressScripts(readFileSync(new URL('../../frontend/index.html', import.meta.url), 'utf8'), path.resolve(import.meta.dirname, '../../frontend/public'));
  assert.deepEqual([...html.matchAll(/<script src="([^"?]+)\?v=[0-9a-f]{12}">/g)].map(match => match[1]), ['/assets/theme-boot.js', '/assets/boot-guard.js']);
  assert.doesNotMatch(html, /<script src="[^"?]+">/);
});
