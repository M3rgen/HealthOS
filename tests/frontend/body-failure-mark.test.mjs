// `data-model-failed` ends the silhouette's loading pulse (styles/overview-profile.css). A model that
// failed is not tried again on the same page, but a page restored from the back/forward cache builds a
// new viewer on the same element (body-loader.js): the failure of the old one is not the new one's.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { setupBodyLoader } from '../../frontend/src/body-loader.js';

const hooks = registerHooks({
  load(url, context, next) {
    if (url.endsWith('/body.css')) return { format: 'module', source: '', shortCircuit: true };
    if (url.endsWith('.glsl?raw')) {
      const text = readFileSync(fileURLToPath(url.slice(0, -'?raw'.length)), 'utf8');
      return { format: 'module', source: `export default ${JSON.stringify(text)};`, shortCircuit: true };
    }
    return next(url, context);
  },
});
const { createBody } = await import('../../frontend/src/body.js');
hooks.deregister();

const later = () => new Promise(resolve => setImmediate(resolve));

test('a viewer built after a restore does not carry the failure of the one before it', async t => {
  const events = () => ({
    listeners: new Map(),
    addEventListener(type, callback) { this.listeners.set(type, callback); },
    removeEventListener(type) { this.listeners.delete(type); },
  });
  const container = { dataset: {}, checkVisibility: () => true, querySelector: () => null, closest: () => null };
  const window = events();
  const values = {
    window, IntersectionObserver: undefined, MutationObserver: undefined,
    // Without a canvas there is no WebGL either: the viewer is the still silhouette.
    document: { ...events(), hidden: false, querySelector: () => null },
    matchMedia: () => ({ ...events(), matches: true }),
    requestAnimationFrame: callback => { setImmediate(callback); return 1; }, cancelAnimationFrame() {},
  };
  for (const [key, value] of Object.entries(values)) {
    const before = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true });
    t.after(() => { if (before) Object.defineProperty(globalThis, key, before); else delete globalThis[key]; });
  }
  let viewers = 0;
  setupBodyLoader(container, { getMotion: () => false, load: async () => ({
    createBody(...options) {
      const viewer = createBody(...options);
      // The first viewer's model file cannot be read; body.js leaves this mark then.
      if (++viewers === 1) container.dataset.modelFailed = 'true';
      return viewer;
    },
  }) });
  for (let i = 0; !viewers && i < 20; i++) await later();
  assert.equal(viewers, 1);
  assert.equal(container.dataset.modelFailed, 'true');
  window.listeners.get('pagehide')({});
  window.listeners.get('pageshow')({ persisted: true });
  for (let i = 0; viewers < 2 && i < 20; i++) await later();
  assert.equal(viewers, 2);
  assert.equal('modelFailed' in container.dataset, false);
});
