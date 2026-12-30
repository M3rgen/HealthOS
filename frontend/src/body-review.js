// The 60-day change view: the profile panel fills the overview, the athlete is shown larger and a
// slider walks from the first day to the shown one. main.js loads this module, its text and its
// styles with the first click on "Değişim".
//
// One answer of GET /api/dashboard/body serves all its days; every day is computed from it here
// (body-days.js). While the review is open it owns the figure's shape (body-loader.js setReview),
// and `state.reviewing` with `#overview[data-review]` says so to the rest of the page. It closes
// with its button, Escape or by leaving the page. Every refresh of the page asks for the records
// again, so a flagged one goes and a new one comes; another end date starts over.
import { focusVisible, returnFocus } from './accessibility.js';
import { errorText } from './api.js';
import { shapeOf } from './atlas-shape.js';
import { BODY_METRICS, REVIEW_DAYS, reviewDays } from './body-days.js';
import { createPlayer } from './body-review-player.js';
import { createReviewView } from './body-review-view.js';
import { todayKey } from './dates.js';
import { $ } from './dom.js';
import { profileValues, refreshReference } from './figure-reference.js';
import { state } from './state.js';
import './styles/body-review.css';

/** @typedef {import('./body-days.js').Review} Review */
/** @typedef {ReturnType<typeof import('./body-loader.js').setupBodyLoader>} Body */
/** @typedef {ReturnType<typeof createReviewView>} View */
/** @typedef {{request: typeof import('./api.js').request, body: Body}} Parts */

/** @type {{sync: () => Promise<void>} | null} */
let open = null;

/** The build of every day next to the reference record, or to the review's own newest one. @param {Review} review @param {import('./atlas-shape.js').ProfileValues} [reference] */
const reviewShapes = ({ days, newest }, reference = profileValues(newest)) => days.map(({ height, weight, body_fat, muscle }) => shapeOf({
  values: profileValues({ height: height.value, weight: weight.value, body_fat: body_fat.value, muscle: muscle.value }), reference,
}));

/**
 * The newest record that counts, for a review of an earlier window: the answer to the question the
 * page asked with the refresh of its earlier day. `known` is the last one that came, undefined
 * without one and for a review up to today, which has that record itself. A slow answer therefore
 * holds no value back; `changed` runs when it is here.
 * @param {() => void} changed
 */
function followNewest(changed) {
  /** @type {import('./atlas-shape.js').ProfileValues | undefined} */
  let known;
  return {
    get known() { return known; },
    /** @param {Shown} shown @param {AbortSignal} signal */
    async ask({ end, zone, today }, signal) {
      if (end === today) { known = undefined; return; }
      const question = state.newestRecord ?? refreshReference(zone), answer = await question;
      // A later refresh of the page has given this question up and asks its own.
      if (signal.aborted || (state.newestRecord ?? question) !== question || answer === known) return;
      known = answer;
      changed();
    },
  };
}

/**
 * The figure's own clock, or this page's frames while there is no figure to lend one; those wait
 * like the figure's for a page that is seen and a window with focus.
 * @param {Body} body @param {AbortSignal} signal @returns {import('./body-review-player.js').Clock}
 */
function reviewClock(body, signal) {
  let frame = 0;
  /** @type {Parameters<Body['follow']>[0]} */
  let tick = null;
  function sync() {
    cancelAnimationFrame(frame);
    if (tick && !body.follow(tick) && !document.hidden && document.hasFocus()) frame = requestAnimationFrame(next);
  }
  /** @param {number} timestamp */
  function next(timestamp) { tick?.(timestamp); sync(); }
  for (const type of ['focus', 'blur']) window.addEventListener(type, sync, { signal });
  document.addEventListener('visibilitychange', sync, { signal });
  return {
    start(guest) { tick = guest; sync(); },
    stop() { tick = null; body.follow(null); sync(); },
  };
}

/** @param {unknown} data @returns {data is import('./api-types').BodyMeasurements} */
const isBodyAnswer = data => BODY_METRICS.every(metric => {
  const series = /** @type {Partial<import('./api-types').BodyMeasurements> | null} */ (data)?.metrics?.[metric];
  return Array.isArray(series?.points) && Array.isArray(series.unreadable);
});

/** The window the page asks for now. @typedef {{end: string, zone: string, today: string, chosen: string | null}} Shown */
/** @returns {Shown} `chosen` is the calendar's day, null while the page follows today */
function shownWindow() {
  const today = todayKey(state.zone);
  return { end: state.selectedDate ?? today, zone: state.zone, today, chosen: state.selectedDate };
}

/**
 * Asks for one window and works out its days. Null when `signal` gave it up meanwhile.
 * @param {Parts['request']} request @param {Shown} shown @param {AbortSignal} signal
 */
async function askReview(request, shown, signal) {
  const { end, zone } = shown;
  const params = new URLSearchParams({ days: String(REVIEW_DAYS + 1), end_date: end, timezone: zone });
  const data = await request(`/api/dashboard/body?${params}`, { signal });
  if (!isBodyAnswer(data)) throw new TypeError('unexpected answer');
  return signal.aborted ? null : reviewDays({ ...data, end_date: end, timezone: zone });
}

/**
 * A player resting on the last day, with the figure in its build.
 * @param {import('./atlas-shape.js').Shape[]} shapes @param {View} view @param {Body} body @param {import('./body-review-player.js').Clock} clock
 */
function startPlayer(shapes, view, body, clock) {
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  body.setReview({ shape: shapes[REVIEW_DAYS] });
  return createPlayer({
    shapes, clock, still: () => !state.motion || reduced.matches,
    onDay: view.day, onPlaying: view.playing, onShape: shape => body.setReview({ shape }),
  });
}

/** The parts holding focus may go away with a new state; the title keeps it until the slider is back. @param {View} view @param {string} next */
function holdFocus({ section }, next) {
  if (section.dataset.state !== next && section.contains(document.activeElement)) focusVisible($('review-title'));
}

/** @param {View} view */
function showReady(view) {
  // Focus on the title, or on the "try again" that goes away now, moves to the days.
  const waiting = document.activeElement?.matches('#review-title, #body-review [data-act="retry"]');
  view.show('ready');
  if (waiting) focusVisible(view.slider);
}

/**
 * The shown window's answer and its player. Every refresh of the page renews the answer; a newer
 * request, or `stop`, gives up the running one.
 * @param {View} view @param {Parts} parts @param {import('./body-review-player.js').Clock} clock
 */
function createSession(view, { request, body }, clock) {
  /** @type {ReturnType<typeof createPlayer> | null} */
  let player = null;
  /** @type {Review | null} */
  let review = null;
  /** @type {Shown | null} */
  let window = null;
  const newest = followNewest(() => { if (player && review) player.reshape(reviewShapes(review, newest.known), player.day); });
  let controller = new AbortController(), loading = false;

  function drop() { controller.abort(); player?.halt(); player = null; }

  /** Shows an answer: a new window at its last day, a renewed one at the day it was on. @param {Review} next @param {Shown} shown */
  function take(next, shown) {
    const day = player && review ? next.dates.indexOf(review.dates[player.day]) : -1;
    review = next; loading = false;
    if (next.empty) { without('empty'); return; }
    const shapes = reviewShapes(next, newest.known);
    view.load(next, shown.end === todayKey(shown.zone));
    if (player && day >= 0) player.reshape(shapes, day);
    else {
      player?.halt();
      view.playing(false);
      player = startPlayer(shapes, view, body, clock);
    }
    view.day(player.day);
    showReady(view);
  }
  /** Shows a message and gives the figure back. @param {'empty' | 'failed'} result @param {string} [message] */
  function without(result, message) {
    holdFocus(view, result);
    drop(); loading = false;
    body.setReview(null);
    view.show(result, message);
  }
  /** @param {Shown} shown */
  async function ask(shown) {
    controller.abort();
    const { signal } = controller = new AbortController();
    window = shown;
    // A refresh may stall or fail at midnight. The last button still goes to the retained day.
    if (player && review) view.labelEnd(review.dates.at(-1) === shown.today);
    newest.ask(shown, signal);
    try {
      const answer = await askReview(request, shown, signal);
      if (answer) take(answer, shown);
    } catch (error) {
      // Records already on screen stay when a renewal fails; the next refresh asks again.
      if (!signal.aborted && !player) without('failed', errorText(error));
    }
  }
  function load() {
    drop();
    holdFocus(view, 'loading');
    loading = true;
    view.show('loading');
    return ask(shownWindow());
  }
  return {
    load,
    get player() { return player; },
    /**
     * After a refresh of the page: the same window is asked for again and swapped in where it is,
     * also when it moved on with today at midnight. Another one, or one still loading, starts over.
     */
    sync() {
      const shown = shownWindow();
      const same = window?.zone === shown.zone && window.chosen === shown.chosen;
      return same && !loading ? ask(shown) : load();
    },
    stop() { drop(); body.setReview(null); },
  };
}

/** A lost GPU context, which body.js marks on the stage: nothing can be drawn until it is back. */
const canPlay = () => !('contextLost' in $('body-model').dataset);

/** The review's own controls. @param {HTMLElement} section @param {ReturnType<typeof createSession>} session @param {() => void} close */
function bindControls(section, session, close) {
  /** @type {Record<string, () => void>} */
  const actions = {
    close, retry: () => session.load(),
    play() { const { player } = session; if (player?.playing) player.go(player.day); else if (canPlay()) player?.play(); },
    first: () => session.player?.go(0),
    last: () => session.player?.go(REVIEW_DAYS),
  };
  section.addEventListener('click', event => {
    const button = /** @type {Element} */ (event.target).closest('[data-act]');
    if (button instanceof HTMLElement) actions[button.dataset.act ?? '']?.();
  });
  section.addEventListener('input', event => session.player?.go(/** @type {HTMLInputElement} */ (event.target).valueAsNumber));
}

/** Opens the review of the shown end date in the profile panel. @param {Parts} parts */
export function openReview(parts) {
  if (open || state.activePage !== 'overview') return;
  const page = $('overview'), panel = /** @type {HTMLElement} */ (page.querySelector('.profile-panel'));
  // The reader can switch tabs before the first dynamic import finishes.
  if (page.hidden || panel.hidden) return;
  const listening = new AbortController(), { signal } = listening;
  const view = createReviewView(), session = createSession(view, parts, reviewClock(parts.body, signal));
  // Leaving the page closes the review. A window that becomes narrow turns the cards into tabs;
  // the profile's tab is then the one to show.
  const watch = new MutationObserver(() => {
    if (page.hidden) close();
    else if (panel.hidden) $('overview-tab-profile')?.click();
  });
  const showPlayable = () => view.playable(canPlay());
  const context = new MutationObserver(showPlayable);

  function close() {
    const focused = panel.contains(document.activeElement);
    open = null;
    state.reviewing = false;
    listening.abort();
    watch.disconnect();
    context.disconnect();
    session.stop();
    delete $('body-model').dataset.figureHeld;
    delete page.dataset.review;
    view.section.remove();
    delete panel.dataset.scrollFocus;
    if (focused && !page.hidden) returnFocus($('body-review-open'));
  }
  open = session;
  state.reviewing = true;
  page.dataset.review = '';
  $('body-model').dataset.figureHeld = ''; // nothing else lights or uses the figure meanwhile
  panel.dataset.scrollFocus = ''; // the panel scrolls at the small sizes: a Tab stop there (scroll-focus.js)
  panel.append(view.section);
  panel.scrollTop = 0;
  bindControls(view.section, session, close);
  showPlayable();
  context.observe($('body-model'), { attributeFilter: ['data-context-lost'] });
  for (const target of [page, panel]) watch.observe(target, { attributeFilter: ['hidden'] });
  window.addEventListener('pagehide', () => session.player?.halt(), { signal });
  document.addEventListener('keydown', event => {
    const { activeElement } = document;
    if (event.key !== 'Escape' || event.defaultPrevented || document.querySelector(':popover-open, dialog[open]')) return;
    if (activeElement === document.body || panel.contains(activeElement)) close();
  }, { signal });
  focusVisible($('review-title'));
  session.load();
}

/** After a refresh of the dashboard. */
export const syncReview = () => open?.sync();
