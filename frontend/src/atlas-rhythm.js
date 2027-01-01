// The Atlas figure's clock (ported from the Atlas 18 prototype; no three.js, no DOM). One cycle is
// six seconds: the figure stands fully shown from 1.85 s to 4.25 s and breathes once, then the
// stripes carry it upward and bring the same athlete back from below. After the first transition,
// a finished breath starts over in place instead of closing, so transitions begin about 15.6 s
// apart; reading data, a viewed region or an open dialog keeps the breath going a while longer.

export const CYCLE = 6;
export const OPEN_START = 1.85;
export const OPEN_END = 4.25;
export const BREATH = OPEN_END - OPEN_START;
/** Seconds between the starts of two idle transitions: one cycle plus four breaths. */
export const IDLE_SPACING = CYCLE + 4 * BREATH;
/** Seconds without a transition after the last data interaction. */
export const QUIET = 8;

/** @param {number} x */
export const clamp = x => Math.min(1, Math.max(0, x));
/** @param {number} sec */
const phaseOf = sec => sec - CYCLE * Math.floor(sec / CYCLE);
/** Completed cycle boundaries at the end of a breath up to `sec`. @param {number} sec */
const boundary = sec => Math.floor((sec - OPEN_END + 1e-8) / CYCLE);

/**
 * The stripe timing at cycle time t (0 … 6). `open` rises from below the feet to above the head
 * while the figure is revealed (1.02 → 1.85 s); `close` covers it again from the feet up
 * (4.25 → 4.87 s). `transition` is the stripes' own clock, 0 at the moment one athlete hands over
 * to the next: negative while the figure leaves, positive while it arrives.
 * @param {number} t
 */
export function timing(t) {
  const open = -.14 + 1.28 * clamp((t - 1.02) / .83);
  const close = -.14 + 1.28 * clamp((t - 4.25) / .62);
  return { close, open, transition: t < 3 ? t : t - CYCLE };
}

/**
 * True while the figure is fully shown and only breathes (no stripes). A microsecond of slack:
 * the clock steps back by a whole breath, and floating point can land a hair before 1.85 s.
 * @param {number} t
 */
export const breathing = t => t >= OPEN_START - 1e-6 && t <= OPEN_END + 1e-6;

/** True when every stripe is gone and the figure is uncovered. @param {{open: number, close: number}} beat */
export const exposed = beat => beat.open >= 1.13 && beat.close <= -.13;

/**
 * The running clock. `advance` moves it by `dt` seconds; a caller that stops calling it holds the
 * figure where it is (a hidden page, a paused animation).
 */
export function createRhythm() {
  let sec = OPEN_START, live = 0, nextSweep = 0, quietUntil = 0, sweeps = 0, breaths = 0, viewing = false;
  return {
    /** Cycle time to draw: while a region or review is viewed, it stays inside the breath. */
    get t() {
      const raw = phaseOf(sec);
      return viewing && !breathing(raw) ? OPEN_START : raw;
    },
    get sweeps() { return sweeps; },
    get breaths() { return breaths; },
    get live() { return live; },
    /** True until the next transition may start (recent reading, a viewed region). */
    get quiet() { return viewing || live < quietUntil; },
    /**
     * @param {number} dt seconds since the last frame
     * @param {() => boolean} [held] asked only when a breath ends: true when something else wants
     *   no transition now (an open dialog)
     */
    advance(dt, held = () => false) {
      live += dt;
      const before = boundary(sec);
      sec += dt;
      if (boundary(sec) <= before) return;
      breaths++;
      if (this.quiet || live + .001 < nextSweep || held()) sec -= BREATH;
      else { nextSweep = live + IDLE_SPACING - .05; sweeps++; }
    },
    /** Data was just read: no transition for the next eight seconds. */
    note() { quietUntil = live + QUIET; },
    /** A region or review is shown (later units): stripes wait and the breath goes on. @param {boolean} value */
    setViewing(value) {
      if (value && !viewing && !breathing(phaseOf(sec))) sec = OPEN_START;
      if (!value && viewing) quietUntil = live + QUIET;
      viewing = value;
    },
    /** Starts over as on page load: one breath, then the first transition. */
    restart() { sec = OPEN_START; nextSweep = live; quietUntil = 0; },
  };
}
