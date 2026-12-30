// The figure's loop and the browser's intersection reports (atlas-loop.js). A figure that only
// touches the edge of its scrolling panel counts as intersecting with a ratio of 0. The browser
// reports again only when the ratio passes a threshold, so the loop has to ask for one right above 0.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createLoop } from '../../frontend/src/atlas-loop.js';
import { createRhythm } from '../../frontend/src/atlas-rhythm.js';

/** An observer that reports as the specification says: when the threshold index or isIntersecting changes. */
function observerClass() {
  let observer;
  class Observer {
    constructor(callback, { threshold = 0 } = {}) {
      this.callback = callback;
      this.thresholds = [threshold].flat().sort((a, b) => a - b);
      this.last = null;
      observer = this;
    }
    observe(target) { this.target = target; }
    disconnect() { this.target = null; }
    /** @param {number | null} ratio null: apart */
    move(ratio) {
      const isIntersecting = ratio !== null, above = this.thresholds.findIndex(threshold => threshold > (ratio ?? 0));
      const index = !isIntersecting ? 0 : above === -1 ? this.thresholds.length : above;
      const now = `${index} ${isIntersecting}`;
      if (!this.target || now === this.last) return;
      this.last = now;
      this.callback([{ target: this.target, isIntersecting, intersectionRatio: ratio ?? 0 }]);
    }
  }
  return { Observer, scroll: ratio => observer.move(ratio) };
}

function setup(t) {
  const { Observer, scroll } = observerClass();
  const values = { IntersectionObserver: Observer, document: { hidden: false, querySelectorAll: () => [] } };
  for (const [key, value] of Object.entries(values)) {
    const before = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
    t.after(() => { if (before) Object.defineProperty(globalThis, key, before); else delete globalThis[key]; });
  }
  const renderer = { frame: null, setAnimationLoop(frame) { this.frame = frame; } };
  let draws = 0;
  const loop = createLoop({
    renderer, container: { dataset: {}, checkVisibility: () => true }, rhythm: createRhythm(),
    flags: { disposed: false, loaded: true, contextLost: false, motion: false, focused: true },
    reduced: { matches: false }, draw: () => { draws++; }, held: () => false, breathes: () => true,
  });
  t.after(() => loop.stop());
  return { loop, scroll, renderer, frame: () => renderer.frame?.(1000), get draws() { return draws; } };
}

test('a figure that comes into view from the touching edge is drawn', t => {
  const env = setup(t);
  env.scroll(0);
  assert.equal(env.renderer.frame, null, 'nothing of it is in view');
  env.scroll(.5);
  env.frame();
  assert.equal(env.draws, 1);
});

test('a figure scrolled back to the touching edge holds its next change until it is in view again', t => {
  const env = setup(t);
  env.scroll(null);
  env.scroll(1);
  env.frame();
  env.scroll(0);
  env.loop.invalidate();
  assert.equal(env.renderer.frame, null, 'nothing is drawn out of view');
  env.scroll(.01);
  env.frame();
  assert.equal(env.draws, 2);
});
