// "Reset all" while the gallery's chunk is missing (theme-choice.js): the dialog still opens for the
// other choices, and the theme goes back with them. What this page remembers does not decide whether
// that is written: another device may have chosen a theme since.
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import { setupThemeChoice } from '../../frontend/src/theme-choice.js';

/** The page with its choice, and a server that holds `remote` and may be out of reach. */
function setup(t, { stored, remote }) {
  // The chunk with the gallery cannot be fetched.
  const hooks = registerHooks({
    resolve(specifier, context, next) {
      if (specifier === './theme-store.js') throw new Error('synthetic missing chunk');
      return next(specifier, context);
    },
  });
  const link = () => Object.assign(new EventTarget(), { dataset: {}, remove() {} });
  const document = Object.assign(new EventTarget(), {
    documentElement: { dataset: stored ? { theme: stored } : {} },
    getElementById: () => null, querySelectorAll: () => [], createElement: link,
    head: { append: sheet => queueMicrotask(() => sheet.dispatchEvent(new Event('load'))) },
  });
  const before = ['document', 'location'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
  for (const [key, value] of Object.entries({ document, location: new URL('https://example.invalid/') }))
    Object.defineProperty(globalThis, key, { value, configurable: true });
  t.after(() => {
    hooks.deregister();
    for (const [key, descriptor] of before) if (descriptor) Object.defineProperty(globalThis, key, descriptor); else delete globalThis[key];
  });
  const server = { theme: remote, down: false, written: [] }, opened = [];
  const state = { saved: stored ? { theme: stored } : {} };
  const choice = setupThemeChoice({
    dialog: { querySelector: () => 'the checked tile' }, modal: { open: options => opened.push(options) }, state,
    store: { async saveTheme(mine, theme) {
      server.written.push(theme);
      if (server.down) throw new TypeError('offline');
      server.theme = theme;
      return { ...mine(), theme };
    } },
    synced: async () => {}, adopt(selection) { state.saved = selection; choice.show(); }, notice() {}, clearNotice() {},
  });
  return { choice, server, state, opened, page: document.documentElement.dataset };
}

for (const [name, stored] of [['no theme', undefined], ['Nil', 'nil'], ['a theme', 'baski']])
  test(`without the gallery reset writes Nil also when the page remembers ${name} and the server has another`, async t => {
    const { choice, server, state, opened, page } = setup(t, { stored, remote: 'pist' });
    await choice.open({ currentTarget: 'the button' });
    assert.deepEqual(opened, [{ trigger: 'the button', initial: 'the checked tile' }], 'the dialog opens without the gallery');
    await choice.reset();
    assert.deepEqual(server.written, ['nil']);
    assert.equal(server.theme, 'nil');
    assert.equal(state.saved.theme, 'nil');
    assert.equal(page.theme, 'nil');
  });

test('without the gallery a reset the server did not get leaves the theme, and the next one is sent again', async t => {
  const { choice, server, state, page } = setup(t, { stored: 'baski', remote: 'baski' });
  server.down = true;
  await choice.reset();
  assert.equal(server.theme, 'baski');
  assert.equal(state.saved.theme, 'baski');
  assert.equal(page.theme, 'baski');
  server.down = false;
  await choice.reset();
  assert.deepEqual(server.written, ['nil', 'nil']);
  assert.equal(server.theme, 'nil');
});
