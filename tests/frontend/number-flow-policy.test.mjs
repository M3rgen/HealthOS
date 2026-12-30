// The page's policy names number-flow's embedded stylesheet by its hash (app/core/security_headers.py).
// Another version of the package may embed another text: the browser would then block it, and the
// numbers on the metric cards would change without their transition.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { buildStyles } from '../../frontend/node_modules/number-flow/dist/csp.mjs';

const read = path => readFileSync(new URL(`../../${path}`, import.meta.url), 'utf8');

test('the policy allows exactly the stylesheet the installed number-flow embeds', () => {
  const { version } = JSON.parse(read('frontend/node_modules/number-flow/package.json'));
  const allowed = /"style-src-elem ([^"]*)"/.exec(read('app/core/security_headers.py'))?.[1];
  // The first two texts are for server-rendered markup, which the dashboard does not use.
  const hash = createHash('sha256').update(buildStyles('')[2]).digest('base64');
  assert.ok(allowed === `'self' 'sha256-${hash}'`,
    `number-flow ${version} embeds a stylesheet the policy does not name: style-src-elem in app/core/security_headers.py must be 'self' 'sha256-${hash}', it is ${allowed}`);
});
