// The browser storage behind the stored preferences, including storage that refuses writes.
import test from 'node:test';
import assert from 'node:assert/strict';
import { stored } from '../../frontend/src/local-store.js';

function storage(t, items) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  const fake = {
    full: false,
    getItem: key => items.get(key) ?? null,
    setItem(key, value) { if (this.full) throw new Error('full'); items.set(key, value); },
    removeItem(key) { if (this.full) throw new Error('full'); items.delete(key); },
  };
  Object.defineProperty(globalThis, 'localStorage', { value: fake, configurable: true, writable: true });
  t.after(() => (previous ? Object.defineProperty(globalThis, 'localStorage', previous) : delete globalThis.localStorage));
  return fake;
}

test('a value that could not be written goes before the stored one until a write succeeds', t => {
  const items = new Map([['key', 'old']]), fake = storage(t, items);
  fake.full = true;
  stored('key', 'new');
  assert.equal(stored('key'), 'new');
  stored('key', null);
  assert.equal(stored('key'), null, 'a removal that failed too');
  fake.full = false;
  stored('key', 'newest');
  items.set('key', 'other tab');
  assert.equal(stored('key'), 'other tab', 'storage is the source again');
});

test('without any storage a value lasts as long as the page', t => {
  storage(t, new Map());
  globalThis.localStorage = undefined;
  assert.equal(stored('none'), null);
  stored('none', 'value');
  assert.equal(stored('none'), 'value');
});
