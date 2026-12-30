// The 60-day review on the page: its markup and what one day writes into it. Every value says what
// it is in words (recorded that day, the last record with its date, an estimate), once for the eye
// and once as a sentence for screen readers. body-review.js decides what is shown and when.
import { MAX_GAP_DAYS, BODY_METRICS, changeSince, dayKind } from './body-days.js';
import { civilFull, civilShort } from './dates.js';
import { setAttr, setText } from './dom.js';
import { escape, num } from './format.js';
import { language } from './i18n/index.js';
import { en, tr } from './i18n/body-review.js';
import { iconMarkup } from './icons.js';
import { METRICS, measurementText } from './measurement-metrics.js';

/** @typedef {import('./body-days.js').BodyMetric} BodyMetric */
/** @typedef {import('./body-days.js').DayValue} DayValue */
/** @typedef {import('./body-days.js').Review} Review */

const text = language === 'en' ? en : tr;
/** Days between two date labels under the track. */
const TICK_DAYS = 15;

/** The words under a value: what it is, and where a record came from. @param {DayValue} value */
function sourceText({ state, date, origin, problem }) {
  if (state === 'none') return problem ? text.problems[problem] : text.none;
  const said = state === 'estimated' ? text.estimated
    : state === 'carried' ? text.carried(civilShort(/** @type {string} */ (date)))
      : origin ? text.origins[origin] : text.recorded;
  return problem ? `${said} · ${text.problems[problem]}` : said;
}

/** "−1,4 kg", "+2,1 puan": a change is never written as a percentage of a percentage. @param {BodyMetric} metric @param {number} change */
function changeText(metric, change) {
  const { unit } = METRICS[metric];
  return `${change > 0 ? '+' : ''}${num(change || 0, 1)} ${unit === '%' ? text.points : unit}`;
}

/** @param {BodyMetric} metric @param {DayValue} value */
const shownValue = (metric, { value }) => (value === null ? '—' : measurementText(metric, value));

/** Why there is no change, from what is known of the first day. @param {DayValue} first */
const noChange = ({ problem }) => (problem ? text.firstProblems[problem] : text.noChange);

/**
 * The change since the first day, or why there is none: for the eye and as a sentence.
 * @param {BodyMetric} metric @param {DayValue} value @param {DayValue} first
 */
function changeTexts(metric, value, first) {
  const change = changeSince(value, first), { spoken } = text;
  if (!change) {
    const missing = value.value === null ? '' : noChange(first);
    return { change: missing, said: missing && ` ${missing}.` };
  }
  const changed = changeText(metric, change.value);
  return {
    change: change.estimated ? text.approx(changed) : changed,
    said: ` ${spoken.change(change.estimated ? spoken.approx(changed) : changed)}`,
  };
}

/** Everything one metric shows on one day. @param {BodyMetric} metric @param {DayValue} value @param {DayValue} first */
function valueTexts(metric, value, first) {
  const estimated = value.state === 'estimated', shown = shownValue(metric, value);
  const source = sourceText(value), { spoken } = text, { change, said } = changeTexts(metric, value, first);
  return {
    value: estimated ? text.approx(shown) : shown,
    change,
    source,
    spoken: spoken.value(METRICS[metric].label, estimated ? spoken.approx(shown) : shown, estimated ? spoken.estimated : source) + said,
  };
}

/** A mark placed on the track. @param {string} tag @param {number} day @param {number} end @param {string} [label] */
function mark(tag, day, end, label = '') {
  const element = document.createElement(tag);
  element.style.setProperty('--at', String(day / end));
  element.dataset.day = String(day);
  element.textContent = label;
  return element;
}

/** One metric's box: a sentence for screen readers and its parts for the eye. @param {BodyMetric} metric */
function valueBox(metric) {
  const box = document.createElement('div');
  box.dataset.reviewMetric = metric;
  box.className = 'review-value';
  box.setAttribute('role', 'group');
  box.setAttribute('aria-labelledby', `review-${metric}`);
  box.innerHTML = `<span class="sr-only" id="review-${escape(metric)}"></span><div class="review-figures" aria-hidden="true">
    <span class="review-label"><span class="button-icon">${iconMarkup(metric)}</span>${escape(METRICS[metric].label)}</span>
    <b></b><span class="review-change"></span><span class="review-source"></span></div>`;
  return box;
}

function createSection() {
  const section = document.createElement('section');
  section.id = 'body-review';
  section.setAttribute('aria-labelledby', 'review-title');
  section.innerHTML = `<h2 id="review-title" tabindex="-1">${escape(text.title)}</h2>
    <button type="button" class="button outline" data-act="close" aria-label="${escape(text.close)}">
      <span class="button-icon">${iconMarkup('close')}</span><span>${escape(text.close)}</span></button>
    <div class="review-message"><p role="status"></p><button type="button" class="button outline" data-act="retry" hidden>${escape(text.retry)}</button></div>
    <div class="review-values" role="group" aria-label="${escape(text.values)}"></div>
    <div class="review-timeline">
      <div class="review-controls">
        <button type="button" class="button primary review-play" data-act="play"><svg viewBox="0 0 24 24" aria-hidden="true">
          <path class="review-play-icon" d="M8 5v14l11-7Z"/><path class="review-pause-icon" d="M7 5h3.5v14H7zM13.5 5H17v14h-3.5z"/></svg></button>
        <p class="review-day"><strong></strong><span class="review-kind"></span></p>
        <button type="button" class="button outline" data-act="first">${escape(text.first)}</button>
        <button type="button" class="button outline" data-act="last"></button>
      </div>
      <div class="review-track"><div class="review-dots" aria-hidden="true"></div>
        <input type="range" min="0" step="1" aria-label="${escape(text.slider)}" aria-describedby="review-note"></div>
      <div class="review-ticks" aria-hidden="true"></div>
      <p id="review-note">${escape(text.note(MAX_GAP_DAYS))}</p>
    </div>`;
  /** @type {HTMLElement} */ (section.querySelector('.review-values')).append(...BODY_METRICS.map(valueBox));
  return section;
}

export function createReviewView() {
  const section = createSection();
  /** @template {HTMLElement} [T=HTMLElement] @param {string} selector @returns {T} */
  const find = selector => /** @type {T} */ (section.querySelector(selector));
  const slider = /** @type {HTMLInputElement} */ (find('input')), play = find('[data-act="play"]');
  /** @type {Review | null} */
  let review = null;

  /** @param {BodyMetric} metric @param {number} day @returns {string} the sentence for screen readers */
  function paintValue(metric, day) {
    const { days } = /** @type {Review} */ (review), value = days[day][metric], texts = valueTexts(metric, value, days[0][metric]);
    const box = find(`[data-review-metric="${metric}"]`);
    box.dataset.state = value.state;
    setText(/** @type {Element} */ (box.querySelector('b')), texts.value);
    for (const part of /** @type {const} */ (['change', 'source'])) setText(/** @type {Element} */ (box.querySelector(`.review-${part}`)), texts[part]);
    setText(find(`#review-${metric}`), texts.spoken);
    return texts.spoken;
  }
  const labelEnd = (/** @type {boolean} */ today) => setText(find('[data-act="last"]'), today ? text.today : text.last);
  return {
    section, slider, labelEnd,
    /** @param {'loading' | 'ready' | 'empty' | 'failed'} state @param {string} [message] */
    show(state, message = '') {
      section.dataset.state = state;
      section.setAttribute('aria-busy', String(state === 'loading'));
      setText(find('.review-message p'), state === 'loading' ? text.loading : state === 'empty' ? text.empty : message);
      find('[data-act="retry"]').hidden = state !== 'failed';
    },
    /** A new answer: the track's length, its record days and date labels. @param {Review} next @param {boolean} today the last day is today */
    load(next, today) {
      review = next;
      const end = next.dates.length - 1;
      slider.max = String(end);
      labelEnd(today);
      const records = next.days.flatMap((day, i) => (BODY_METRICS.some(metric => day[metric].state === 'recorded') ? [i] : []));
      find('.review-dots').replaceChildren(...records.map(day => mark('i', day, end)));
      const ticks = Array.from({ length: Math.floor(end / TICK_DAYS) + 1 }, (_, i) => i * TICK_DAYS);
      find('.review-ticks').replaceChildren(...ticks.map(day => mark('span', day, end, civilShort(next.dates[day]))));
    },
    /** @param {number} day */
    day(day) {
      if (!review) return;
      const date = civilFull(review.dates[day]), kind = dayKind(review.days[day]);
      slider.value = String(day);
      find('.review-track').style.setProperty('--at', String(day / (review.dates.length - 1)));
      setText(find('.review-day strong'), date);
      const tag = find('.review-kind');
      tag.dataset.kind = kind;
      setText(tag, text.kinds[kind]);
      const spoken = BODY_METRICS.map(metric => paintValue(metric, day));
      setAttr(slider, 'aria-valuetext', [`${date}.`, `${text.kinds[kind]}.`, ...spoken].join(' '));
    },
    /** Whether play can run now; the note says why not, also to screen readers on the button. @param {boolean} value */
    playable(value) {
      setAttr(play, 'aria-disabled', String(!value));
      if (value) play.removeAttribute('aria-describedby'); else setAttr(play, 'aria-describedby', 'review-note');
      setText(find('#review-note'), value ? text.note(MAX_GAP_DAYS) : text.noFigure);
    },
    /** @param {boolean} value */
    playing(value) {
      play.toggleAttribute('data-playing', value);
      const label = value ? text.pause : text.play;
      play.setAttribute('aria-label', label);
      play.title = label;
    },
  };
}
