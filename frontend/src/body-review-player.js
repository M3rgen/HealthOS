// Moves the 60-day review between days: play steps them, and the figure passes from one day's
// build to the next. Pure: the clock, the figure and the page are given. Both movements are finite
// and share one clock, asked for only while something moves; a still review asks for nothing. The
// clock may pause (a hidden page, a window without focus): the days go on from where they were.
//
// Shapes are mixed, never values: a value only one of two days has cannot be mixed, while a build
// always exists (a missing value is neutral, atlas-shape.js).

/** One day of play. */
export const DAY_MS = 105;
/** The figure's way to a chosen day. */
export const TWEEN_MS = 220;
// A slow or resumed page moves on by at most this much per frame.
const MAX_STEP_MS = 75;

/** @typedef {import('./atlas-shape.js').Shape} Shape */
/** `tick` gets null when the clock goes away while it runs. @typedef {{start: (tick: (timestamp: number | null) => void) => void, stop: () => void}} Clock */

/** @param {Shape} a @param {Shape} b @param {number} t 0 … 1 @returns {Shape} */
export const mixShapes = (a, b, t) => /** @type {Shape} */ (a.map((part, i) => part + (b[i] - part) * t));

/**
 * @param {object} parts
 * @param {Shape[]} parts.shapes the figure's build on each day (`reshape` replaces them)
 * @param {Clock} parts.clock
 * @param {() => boolean} parts.still days change without a passage (reduced motion, animation off)
 * @param {(day: number) => void} parts.onDay
 * @param {(shape: Shape) => void} parts.onShape
 * @param {(playing: boolean) => void} parts.onPlaying
 */
export function createPlayer({ shapes, clock, still, onDay, onShape, onPlaying }) {
  const end = shapes.length - 1;
  // `position` runs through the days in play; `from` fades out over `elapsed` since the last start.
  let day = end, position = end, playing = false, running = false, last = 0, elapsed = 0;
  let from = shapes[end], drawn = from;

  const draw = (/** @type {Shape} */ shape) => onShape(drawn = shape);
  const show = (/** @type {number} */ next) => { if (next !== day) onDay(day = next); };
  /** @param {boolean} value */
  function setPlaying(value) { if (value !== playing) { playing = value; onPlaying(value); } }
  function rest() { if (running) clock.stop(); running = false; }
  function move() {
    from = drawn; elapsed = 0;
    if (running) return;
    running = true; last = 0;
    clock.start(tick);
  }
  /** @param {number} step */
  function advance(step) {
    position = Math.min(end, position + step / DAY_MS); show(Math.floor(position));
    if (position >= end) setPlaying(false);
  }
  function paint() {
    if (still()) { draw(shapes[day]); return; }
    const target = playing ? mixShapes(shapes[day], shapes[day + 1], position - day) : shapes[day];
    draw(elapsed < TWEEN_MS ? mixShapes(from, target, elapsed / TWEEN_MS) : target);
  }
  /** Stops where it is, at once. */
  function halt() {
    if (!running) return;
    setPlaying(false); rest();
    draw(shapes[day]);
  }
  /** @param {number | null} timestamp */
  function tick(timestamp) {
    if (timestamp === null) { halt(); return; }
    if (!running) return;
    const step = last ? Math.min(MAX_STEP_MS, Math.max(0, timestamp - last)) : 0;
    last = timestamp; elapsed += step;
    if (playing) advance(step);
    paint();
    if (!playing && (still() || elapsed >= TWEEN_MS)) rest();
  }

  return {
    get day() { return day; },
    get playing() { return playing; },
    /** Shows a day and stops play. @param {number} next */
    go(next) {
      setPlaying(false);
      show(Math.min(end, Math.max(0, next)));
      if (still() || drawn.every((part, i) => part === shapes[day][i])) { rest(); draw(shapes[day]); } else move();
    },
    /** From the shown day to the last one, or from the first when the last is shown. */
    play() {
      if (playing || !end) return;
      if (day === end) show(0);
      position = day;
      setPlaying(true);
      move();
    },
    /**
     * New builds, because the records changed; play goes on. `to` is where the shown day is now: the
     * days move by one at midnight. The page repaints the day itself.
     * @param {Shape[]} next @param {number} to
     */
    reshape(next, to) {
      shapes = next;
      position += to - day; day = to;
      if (!running) draw(shapes[day]);
    },
    /** The page goes away or the review closes. */
    halt,
  };
}
