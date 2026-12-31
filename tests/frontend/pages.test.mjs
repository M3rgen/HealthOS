import { registerHooks } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';
import { PAGES, pageFromHash, setupPages } from '../../frontend/src/pages.js';

test('every page has a route and only #/<page> names one', () => {
  assert.deepEqual(PAGES, ['overview', 'measurements', 'system', 'sports', 'plan']);
  for (const page of PAGES) assert.equal(pageFromHash(`#/${page}`), page);
  // A bare #sports would match <section id="sports"> and scroll the document to it.
  for (const hash of ['', '#', '#/', '#sports', '#/sport', '#/sports/', '#/SPORTS', '#//sports']) assert.equal(pageFromHash(hash), null, hash);
});

test('returning to Themes after a manager tab replacement opens the right panel exactly once', async () => {
  const hooks = registerHooks({
    load(url, context, next) {
      if (url.endsWith('.css')) return { format: 'module', source: '', shortCircuit: true };
      if (url.endsWith('/plugins/registry.js')) return { format: 'module', shortCircuit: true,
        source: 'export const mountPluginManager = (_, options) => ({...options, dispose() {}})' };
      if (url.endsWith('/plain-look.js')) return { format: 'module', shortCircuit: true,
        source: 'export const plainLook = () => () => {}' };
      return next(url, context);
    },
  });
  const { createShell } = await import('../../frontend/src/plugins/shell.js');
  hooks.deregister();
  globalThis.document = {
    getElementById: () => ({ hidePopover() {}, replaceChildren() {} }),
    querySelectorAll: () => [], activeElement: { closest: () => null },
  };
  globalThis.window = new EventTarget();
  globalThis.location = { hash: '#/system/plugins/themes' };
  globalThis.history = { replaceState: (_, title, hash) => { location.hash = hash; } };
  const shell = createShell();
  shell.guard = {}; // No plugin discovery.
  let visits = 0;
  setupPages({ onChange() {}, loaders: { system: () => { visits++; shell.show(); } } });
  const first = shell.manager;
  first.onView({ kind: 'marketplace' });
  assert.equal(location.hash, '#/system/plugins');
  location.hash = '#/system/plugins/themes';
  window.dispatchEvent(new Event('popstate'));
  window.dispatchEvent(new Event('hashchange'));
  assert.equal(visits, 2);
  assert.notEqual(shell.manager, first);
  assert.ok(shell.manager.themes);
});
