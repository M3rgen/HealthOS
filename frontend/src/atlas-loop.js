// When the Atlas figure draws. Nothing draws while nothing changes: a still figure (the motion
// preference off, or the OS asking for reduced motion) is drawn once per change (load, resize,
// theme, a restored GPU context) and the animation loop is released. While it animates, the
// stripes draw at most STRIPE_FPS and the breath, which moves a few pixels per second, at most
// BREATH_FPS. A figure that cannot breathe (a model without the Atlas joints) is drawn once as its
// breath begins and not again until the next transition: identical frames are never drawn. A hidden
// page, a panel that is not shown (no layout box, clipped, visibility: hidden, or under a layer), a
// window without focus or a lost GPU context holds the clock where it is; the figure continues from
// there when it is seen again.
//
// The 60-day review borrows this clock while it plays or moves between two days (follow). Play is
// the reader's own action and at most 60 days long, so it also runs with the motion preference off;
// everything else that holds the figure's clock holds the review's too.
import { breathing } from './atlas-rhythm.js';

const BREATH_FPS = 30;
const STRIPE_FPS = 60;
const BREATH_MS = 1000 / BREATH_FPS, STRIPE_MS = 1000 / STRIPE_FPS;

/**
 * Whether a capped frame is due, and the time it counts as drawn at. The schedule advances by whole
 * intervals, so a 120 or 144 Hz display still averages the cap; 1 ms of slack absorbs rAF jitter.
 * @param {number} timestamp @param {number} drawn @param {number} interval
 */
function capped(timestamp, drawn, interval) {
  if (timestamp - drawn < interval - 1) return null;
  return timestamp - drawn < 2 * interval ? drawn + interval : timestamp;
}

/**
 * @typedef {{disposed: boolean, loaded: boolean, contextLost: boolean, motion: boolean, focused: boolean}} LoopFlags
 * `motion`: the System-page preference (and the loader's own checks); `focused`: the window has focus.
 */

/** Called with the clock's time, or once with null when the clock goes away. @typedef {(timestamp: number | null) => void} Guest */

// The page's opaque layers: a dialog, Umay where it is modal and the opened history.
const LAYERS = 'dialog[open], #assistant-dialog[aria-modal], .history.expanded';

/** Whether a layer hides the whole figure; beside a smaller one it stays in view. @param {HTMLElement} container */
function covered(container) {
  return [...document.querySelectorAll(LAYERS)].some(layer => {
    const over = layer.getBoundingClientRect(), under = container.getBoundingClientRect();
    return over.left <= under.left && over.top <= under.top && over.right >= under.right && over.bottom >= under.bottom;
  });
}

/**
 * Whether the page shows the figure. An older browser without checkVisibility can only be asked for
 * the layout box. @param {HTMLElement} container
 */
const isShown = container =>
  (container.checkVisibility?.({ visibilityProperty: true }) ?? container.getClientRects().length > 0) && !covered(container);

/** @param {HTMLElement} container @param {(visible: boolean) => void} update */
function watchIntersection(container, update) {
  if (typeof IntersectionObserver !== 'function') { update(true); return () => {}; }
  // Crossing from a touching edge to any positive area must also produce an entry.
  const observer = new IntersectionObserver(entries => {
    const entry = entries.at(-1);
    if (entry) update(entry.isIntersecting && entry.intersectionRatio > 0);
  }, { threshold: [0, Number.EPSILON] });
  observer.observe(container);
  return () => observer.disconnect();
}

/** The one guest of the clock (`follow` below), called at most STRIPE_FPS times a second. */
function createGuest() {
  /** @type {Guest | null} */
  let guest = null;
  let called = -Infinity;
  return {
    get present() { return guest !== null; },
    /** @param {Guest | null} next */
    set(next) { guest = next; called = -Infinity; },
    /** @param {number} timestamp */
    call(timestamp) {
      const next = guest && capped(timestamp, called, STRIPE_MS);
      if (next === null) return;
      called = next;
      guest?.(timestamp);
    },
    leave() {
      const left = guest;
      guest = null;
      left?.(null);
    },
  };
}

/**
 * @param {object} parts
 * @param {any} parts.renderer three.js WebGLRenderer
 * @param {HTMLElement} parts.container the stage; its dataset reports the phase for checks
 * @param {ReturnType<typeof import('./atlas-rhythm.js').createRhythm>} parts.rhythm
 * @param {LoopFlags} parts.flags
 * @param {MediaQueryList} parts.reduced
 * @param {(t: number, plain: boolean) => void} parts.draw
 * @param {() => boolean} parts.held true while no transition may start (an open dialog)
 * @param {() => boolean} parts.breathes true when the shown figure moves while it breathes
 */
export function createLoop({ renderer, container, rhythm, flags, reduced, draw, held, breathes }) {
  let running = false, inView = false, dirty = true, last = 0, drawn = -Infinity, wasBreathing = false;
  /** @type {Record<string, string>} */
  const published = {};
  const guest = createGuest();
  const visible = () => inView && !flags.disposed && !flags.contextLost && !document.hidden && isShown(container);
  const plain = () => !flags.motion || reduced.matches;

  /** Writes a dataset entry only when it changed (a few times per transition at most). @param {string} key @param {string} value */
  function report(key, value) {
    if (published[key] === value) return;
    published[key] = value;
    container.dataset[key] = value;
  }
  /** @param {number} t @param {boolean} still */
  function publish(t, still) {
    // A frame is drawn by now, so the figure takes the silhouette's place (a new model and a
    // restored context both ask for one). body.js removes this with the model or the context.
    container.dataset.modelLoaded ??= 'true';
    report('figurePhase', still ? 'still' : breathing(t) ? 'breath' : 'sweep');
    report('figureSweeps', String(rhythm.sweeps));
    report('figureBreaths', String(rhythm.breaths));
  }
  function sync() {
    const next = visible() && ((guest.present && flags.focused) || (flags.loaded && (dirty || (flags.focused && !plain()))));
    if (next === running) return;
    running = next;
    last = 0;
    renderer.setAnimationLoop(next ? frame : null);
  }
  /**
   * Advances the rhythm and returns when its next moving frame counts as drawn, or null if none
   * is due. A figure that cannot breathe draws its breath window once.
   * @param {number} timestamp @param {boolean} still
   */
  function advance(timestamp, still) {
    if (still || !flags.focused) {
      wasBreathing = false;
      last = 0;
      return null;
    }
    rhythm.advance(last ? Math.min(.075, (timestamp - last) / 1000) : 0, held);
    last = timestamp;
    const breath = breathing(rhythm.t), first = !wasBreathing;
    wasBreathing = breath;
    if (breath && !breathes()) return first ? timestamp : null;
    return capped(timestamp, drawn, breath ? BREATH_MS : STRIPE_MS);
  }
  /** @param {number} timestamp */
  function frame(timestamp) {
    if (flags.focused && visible()) guest.call(timestamp);
    if (!visible() || !flags.loaded) { sync(); return; }
    const still = plain(), next = advance(timestamp, still);
    const t = still ? 0 : rhythm.t;
    if (dirty || next !== null) {
      dirty = false;
      drawn = next ?? timestamp;
      draw(t, still);
    }
    publish(t, still);
    sync();
  }
  const stopWatching = watchIntersection(container, value => { inView = value; sync(); });
  return {
    sync,
    /** Something visible changed: draw once (the loop releases itself again when still). */
    invalidate() { dirty = true; sync(); },
    plain,
    /**
     * Calls `next` with this clock's time until null is passed (the 60-day review steps its days
     * with it). It draws nothing by itself and waits, like the figure, while that cannot draw or be seen.
     * @param {Guest | null} next
     */
    follow(next) { guest.set(next); sync(); },
    /** The figure is gone (a lost GPU context, a failed model): the guest hears it instead of waiting. */
    dismiss: guest.leave,
    stop() { stopWatching(); running = false; renderer.setAnimationLoop(null); guest.leave(); },
  };
}
