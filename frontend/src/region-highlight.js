// Which part of the figure is lit, and for how long (ported from the Atlas 18 prototype). A card or
// a body region under the pointer or keyboard focus lights its region; a pinned region stays lit
// until it is unpinned and comes back after another one was looked at. The step light also follows
// the day inspected in the step trend, only while no region is lit. Nothing here touches the page.

/** @typedef {import('./atlas-light.js').Region} Region */
/** @typedef {import('./atlas-light.js').Light} Light */
/** @typedef {{lit: Region | null, pinned: Region | null, light: Light | null}} Highlight */

/** A resting mouse lets a step light go after 1.5 s; a touch or key choice keeps it for 2.4 s. */
export const MOUSE_MS = 1500;
export const SELECT_MS = 2400;
/** Focus lights a region once it rests there: Tab passing through draws nothing. */
export const FOCUS_MS = 120;

/**
 * @param {{reading: (region: Region) => number | null, onChange: (state: Highlight) => void}} parts
 *   `reading` is the shown day's value of a region, null without one.
 */
export function createHighlight({ reading, onChange }) {
  /** @type {Region | null} */
  let lit = null;
  /** @type {Region | null} */
  let pinned = null;
  /** @type {number | null} */
  let day = null;
  let held = false;
  /** @type {Record<'leave' | 'idle' | 'chosen' | 'focus', ReturnType<typeof setTimeout> | undefined>} */
  const timers = { leave: undefined, idle: undefined, chosen: undefined, focus: undefined };
  /** @param {keyof typeof timers} name */
  const stop = name => { clearTimeout(timers[name]); timers[name] = undefined; };
  /** @param {keyof typeof timers} name @param {() => void} run @param {number} delay */
  const after = (name, run, delay) => { stop(name); timers[name] = setTimeout(() => { timers[name] = undefined; run(); }, delay); };

  /** @returns {Light | null} */
  function light() {
    if (lit) {
      const value = reading(lit);
      return value === null ? null : { region: lit, value };
    }
    return day === null ? null : { region: 'steps', value: day, day: true };
  }
  const emit = () => onChange({ lit, pinned, light: light() });
  /** Lights a region, or falls back to the pinned one. @param {Region | null} region */
  function show(region) {
    if (held) return;
    stop('leave'); stop('idle'); stop('chosen'); stop('focus');
    lit = region ?? pinned;
    emit();
  }
  function rest() {
    if (lit === 'steps' && pinned !== 'steps' && !timers.chosen) after('idle', () => show(null), MOUSE_MS);
  }
  return {
    show,
    /** The pointer is over a card or region (`mouse`), or focus is on it. @param {Region} region @param {boolean} [mouse] */
    look(region, mouse = false) {
      stop('leave');
      const light = () => { if (region !== lit) show(region); };
      if (mouse) { light(); rest(); } else after('focus', light, FOCUS_MS);
    },
    /** The pointer or focus left; `next` is what is lit then. @param {number} delay @param {() => Region | null} next */
    leave(delay, next) {
      stop('focus');
      if (!timers.chosen) after('leave', () => show(next()), delay);
    },
    /** A region was chosen: its light answers for a moment, and an older pin ends. @param {Region} region */
    choose(region) {
      pinned = null;
      show(region);
      after('chosen', () => show(null), SELECT_MS);
    },
    /** @param {Region | null} region */
    pin(region) { pinned = region; show(region); },
    /** The step trend's inspected day (its steps), or null when the inspection ends. @param {number | null} steps */
    inspect(steps) {
      if (steps !== null && lit && !pinned && !timers.chosen) show(null);
      if (held || steps === day) return;
      day = steps;
      emit();
    },
    /** The window lost focus: lights that only follow the pointer end. */
    settle() { day = null; show(null); },
    /** Another view has the figure (true): no light until it gives it back; a pin waits. @param {boolean} value */
    hold(value) {
      held = false; day = null; show(null);
      held = value;
      if (held) { lit = null; emit(); }
    },
    /** The shown day's values changed. */
    refresh: emit,
    get pinned() { return pinned; },
    get lit() { return lit; },
  };
}
