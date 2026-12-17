import assert from 'node:assert/strict';
import { test } from 'node:test';
import { en, tr } from '../../frontend/src/i18n/identity-rules.js';

test('identity rule dictionaries match in keys and function arity', () => {
  assert.deepEqual(Object.keys(en).sort(), Object.keys(tr).sort());
  for (const [key, value] of Object.entries(tr)) {
    assert.equal(typeof en[key], typeof value, key);
    if (typeof value === 'function') assert.equal(en[key].length, value.length, key);
    if (typeof value === 'object') {
      assert.deepEqual(Object.keys(en[key]).sort(), Object.keys(value).sort(), key);
      for (const label of Object.keys(value)) assert.ok(en[key][label] && value[label], label);
    }
  }
  assert.equal(Object.keys(tr.rules).length, 35);
});
