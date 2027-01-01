import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

test('a misspelled installed-theme case fails before entering the browser suite', () => {
  const unknown = 'synthetic-unknown-theme-case';
  const script = fileURLToPath(new URL('../browser/theme-installed.cjs', import.meta.url));
  const result = spawnSync(process.execPath, [script], {
    encoding: 'utf8',
    env: { ...process.env, HEALTHOS_TEST_CASE: unknown },
    timeout: 5000,
  });
  assert.ifError(result.error);
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /HEALTHOS_TEST_CASE="synthetic-unknown-theme-case" matches no theme-installed case/);
  assert.equal(result.stdout, '');
});
