// What the trend card shows: a metric over a period, the period before it and one inspected day,
// moved by pointer, touch or the arrow keys. The day stays where it was put, so nobody loses their
// place; only its light on the figure fades (1.5 s after the mouse rests, 2.4 s after a touch or key).
import { request } from './api.js';
import { civilFull } from './dates.js';
import { setAttr, setText } from './dom.js';
import { readingLabel, readingOf } from './figure-regions.js';
import { t } from './i18n/index.js';
import { metrics } from './metric-history.js';
import { onPageStatus, pageStatus } from './page-status.js';
import { MOUSE_MS, SELECT_MS } from './region-highlight.js';
import { state } from './state.js';
import { drawTrend } from './trend-chart.js';
import { OtherSelection, createTrendData } from './trend-data.js';
import { PERIODS, button, placeTip, text } from './trend-markup.js';

/** @typedef {import('./trend-markup.js').Metric} Metric */
/** @typedef {import('./trend-markup.js').DayRow} DayRow */
/** @typedef {import('./trend-markup.js').Markup} Markup */

/** The inspected day in words: its date and value, an unfinished day, the compared day. @param {Metric} metric @param {DayRow} day @param {DayRow | undefined} earlier */
function dayText(metric, day, earlier, missing = text.noRecord) {
  const value = readingOf(metric, day), before = earlier ? readingOf(metric, earlier) : null;
  const parts = [value === null ? missing : readingLabel(metric, value)];
  if (day.partial && value !== null) parts.push(text.ongoing);
  if (before !== null) parts.push(text.before(readingLabel(metric, before)));
  return `${civilFull(day.date)}: ${parts.join(', ')}`;
}

/** The light of an inspected step day: it fades, the day itself stays marked. @param {(steps: number | null) => void} onSteps */
function createDayLight(onSteps) {
  /** @type {ReturnType<typeof setTimeout> | undefined} */
  let fade;
  function off() {
    clearTimeout(fade);
    fade = undefined;
    onSteps(null);
  }
  return {
    /** @param {number | null} steps @param {number} delay */
    on(steps, delay) {
      if (steps === null) { off(); return; }
      clearTimeout(fade);
      onSteps(steps);
      fade = setTimeout(off, delay);
    },
    /** Updates an active inspection without restarting its clock. @param {number | null} steps */
    refresh(steps) { if (fade !== undefined) { if (steps === null) off(); else onSteps(steps); } },
    off,
  };
}

/** What an opening still owes: it runs once, when the first days are on screen, whichever read brings them. */
function createArrival() {
  /** @type {(() => void) | null} */
  let waiting = null;
  return {
    /** @param {() => void} run */
    expect(run) { waiting = run; },
    done() {
      const run = waiting;
      waiting = null;
      run?.();
    },
  };
}

/**
 * Pointer, touch and keys on the plot, as one day index at a time.
 * @param {HTMLElement} plot
 * @param {{dayAt: (clientX: number) => number | null, day: () => number, last: () => number,
 *   inspect: (day: number, delay: number) => void, end: () => void}} on
 */
function followPlot(plot, { dayAt, day, last, inspect, end }) {
  /** @param {PointerEvent} event */
  const point = event => {
    const at = dayAt(event.clientX);
    if (at !== null) inspect(at, event.pointerType === 'mouse' ? MOUSE_MS : SELECT_MS);
  };
  plot.addEventListener('pointerdown', point);
  plot.addEventListener('pointermove', point);
  plot.addEventListener('pointerleave', event => { if (event.pointerType !== 'touch') end(); });
  plot.addEventListener('pointercancel', end);
  plot.addEventListener('blur', end);
  plot.addEventListener('keydown', event => {
    const next = /** @type {Record<string, number>} */ ({
      ArrowLeft: day() - 1, ArrowDown: day() - 1, ArrowRight: day() + 1, ArrowUp: day() + 1, Home: 0, End: last(),
    })[event.key];
    if (next === undefined || dayAt(0) === null) return;
    event.preventDefault();
    inspect(Math.max(0, Math.min(last(), next)), SELECT_MS);
  });
}

/** @typedef {{metric: Metric, period: number, compare: boolean, end: string, zone: string}} View */
/** @typedef {{days: DayRow[], previous: DayRow[], incomplete: boolean}} Shown */

/**
 * Draws the shown days and names the inspected one for assistive technology.
 * @param {Markup} parts @param {Metric} metric @param {Shown} shown @param {number} at the inspected day
 */
function paint(parts, metric, { days, previous, incomplete }, at) {
  const missing = incomplete ? text.unread : text.noRecord;
  const { plot, status } = parts;
  setAttr(plot, 'aria-valuemax', String(days.length));
  setAttr(plot, 'aria-valuenow', String(at + 1));
  setAttr(plot, 'aria-valuetext', dayText(metric, days[at], previous[at], missing));
  const values = days.map(row => readingOf(metric, row)), earlier = previous.map(row => readingOf(metric, row));
  const empty = [...values, ...earlier].every(value => value === null);
  setText(status, empty ? (incomplete ? text.unread : text.empty) : '');
  const drawn = drawTrend(plot, {
    metric, dates: days.map(row => row.date), values, previous: earlier, color: metrics[metric].color, cursor: empty ? null : at,
  });
  placeTip(parts, metric, empty ? null : days[at], drawn.point, missing);
  return drawn.dayAt;
}

/** The chosen range and comparison on their buttons. @param {Markup} parts @param {View} view */
function paintChoices({ periods, compare }, view) {
  periods.forEach((node, i) => setAttr(node, 'aria-pressed', String(PERIODS[i] === view.period)));
  setAttr(compare, 'aria-pressed', String(view.compare));
}

/** Where a day stands among the shown ones, or null. @param {Shown | null} shown @param {string | null} date */
function dayIndex(shown, date) {
  const at = shown?.days.findIndex(row => row.date === date) ?? -1;
  return at < 0 ? null : at;
}

/** Removes a drawing, or an error, whose days are gone. @param {Markup} parts */
function blank({ plot, tip, status }) {
  status.replaceChildren();
  plot.querySelector('svg')?.remove();
  tip.hidden = true;
  for (const name of ['aria-valuetext', 'aria-valuenow']) plot.removeAttribute(name);
}

/** @param {Markup} parts @param {unknown} error @param {() => void} retry */
function showFailure({ status, plot }, error, retry) {
  // The login page opens, or the button is already there.
  if (/** @type {{kind?: string}} */ (error)?.kind === 'unauthorized' || status.firstElementChild) return;
  const again = button('button outline', t.common.retry, t.common.retry);
  again.addEventListener('click', () => { status.replaceChildren(); retry(); plot.focus({ preventScroll: true }); });
  status.replaceChildren(text.failed, ' ', again);
}

/**
 * What follows a read that brought nothing to draw. Days chosen under another source order than the
 * cards' ask the page for its own refresh, whose answer reaches the trend through follow(). One is
 * asked for per mismatch, so orders that keep differing end in an error, not in a loop.
 * @param {Markup} parts
 * @param {{drawn: () => boolean, onStale: (stale: boolean) => void, again: () => void}} view
 */
function createRecovery(parts, { drawn, onStale, again }) {
  let asked = false, waiting = false;
  const reset = () => { asked = waiting = false; };
  /** A drawn chart still agrees with the cards and stays; the page's next refresh reads again. @param {unknown} [error] */
  function giveUp(error) {
    if (drawn()) onStale(true);
    else showFailure(parts, error, () => { reset(); again(); });
  }
  // While a refresh is queued behind the running one, that one's answer or failure is not the last word.
  onPageStatus(() => { if (waiting && !state.pendingRefresh && pageStatus('overview').loadFailed) { waiting = false; giveUp(); } });
  return {
    /** @param {unknown} error */
    failed(error) {
      if (!(error instanceof OtherSelection) || (asked && !waiting)) { giveUp(error); return; }
      if (!drawn()) setText(parts.status, text.loading);
      if (asked) return;
      asked = waiting = true;
      document.dispatchEvent(new Event('healthos:retry')); // The page's own refresh (main.js).
    },
    /** The page has its answer: what still differs now is not waited for again, unless a refresh is queued. */
    answered() { waiting &&= state.pendingRefresh; },
    /** The orders agree, or the card opens again: the next mismatch may ask. */
    reset,
  };
}

/**
 * @param {Markup} parts
 * @param {{onSteps: (steps: number | null) => void, onStatus: (status: {stale: boolean, incomplete?: boolean}) => void}} on
 *   The inspected day's step count and whether the displayed data is old or incomplete.
 */
export function createTrendView(parts, { onSteps, onStatus }) {
  const { plot, status } = parts, data = createTrendData({ request });
  /** @type {View} */
  const view = { metric: 'steps', period: 14, compare: true, end: '', zone: '' };
  /** @type {Shown | null} */
  let shown = null;
  /** @type {((clientX: number) => number) | null} */
  let dayAt = null;
  let ticket = 0;
  /** The day the reader chose; null marks the newest. @type {string | null} */
  let chosen = null;
  const light = createDayLight(onSteps), last = () => view.period - 1, arrival = createArrival();
  const marked = () => dayIndex(shown, chosen) ?? last();
  function draw() {
    if (shown && plot.clientWidth && plot.clientHeight) dayAt = paint(parts, view.metric, shown, marked());
  }
  /** @param {number} day @param {number} delay */
  function inspect(day, delay) {
    if (!shown) return;
    const moved = day !== marked();
    chosen = shown.days[day].date;
    if (view.metric === 'steps') light.on(readingOf('steps', shown.days[day]), delay);
    if (moved) draw();
  }
  const recovery = createRecovery(parts, { drawn: () => shown !== null, onStale: stale => onStatus({ stale }), again: () => load() });
  /** Reads and draws the view. */
  async function load() {
    const current = ++ticket;
    paintChoices(parts, view);
    // Only an empty plot says that it is loading; an error keeps its button while a poll tries again.
    const slow = setTimeout(() => { if (current === ticket && !shown && !status.firstElementChild) setText(status, text.loading); }, 150);
    try {
      const next = await data.load(view, view.period, view.compare);
      if (current !== ticket) return;
      shown = next;
      light.refresh(readingOf('steps', shown.days[marked()]));
      recovery.reset();
      onStatus({ stale: false, incomplete: shown.incomplete });
      draw();
      arrival.done();
    } catch (error) {
      if (current === ticket) recovery.failed(error);
    } finally { clearTimeout(slow); }
  }
  /** @param {Partial<View>} change */
  function change(change) {
    light.off();
    // Until the new days arrive nothing old may answer for them.
    shown = dayAt = null;
    blank(parts);
    onStatus({ stale: false, incomplete: false });
    Object.assign(view, change);
    return load();
  }
  followPlot(plot, { dayAt: x => dayAt?.(x) ?? null, day: marked, last, inspect, end: light.off });
  return {
    view, draw, end: light.off,
    /** The card closed: no read still on its way may draw or light anything. */
    stop() { ticket++; light.off(); },
    /** Shows a metric with its newest day marked. @param {Metric} metric */
    show(metric) { chosen = null; recovery.reset(); arrival.expect(() => inspect(last(), SELECT_MS)); return change({ metric }); },
    /** @param {number} period */
    setPeriod: period => change({ period }),
    toggleCompare: () => change({ compare: !view.compare }),
    /**
     * The page's newest answer; a new day or time zone starts over, anything else keeps the reader's
     * day. Under another source order the drawn days no longer agree with the cards: they go at once.
     * @param {import('./state.js').DashboardData} next @param {boolean} open
     */
    follow(next, open) {
      recovery.answered();
      const other = data.follow(next), moved = next.end_date !== view.end || next.timezone !== view.zone;
      if (moved) { chosen = null; Object.assign(view, { end: next.end_date, zone: next.timezone }); }
      if (open) return moved || other ? change({}) : load();
    },
  };
}
