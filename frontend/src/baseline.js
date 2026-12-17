// The dashboard loads this module, its text and its styles after painting the cards.
// Put a small range mark beside each card's number and the details below the list in metric history.
// Refresh on date or zone changes or after 30 minutes. Hide stale keys and retry failures silently.
import { send } from './api.js';
import { $, closest } from './dom.js';
import { civilShort } from './dates.js';
import { duration, num, percent } from './format.js';
import { language, t } from './i18n/index.js';
import { en, tr } from './i18n/baseline.js';
import { scopeLines } from './provider-scope.js';
import { CARD_METRICS, DIALOG_METRICS, cardMark, cardText, detailLines, pick } from './baseline-format.js';
import { coverMark, markButton, refreshTip } from './baseline-tip.js';
import './styles/baseline.css';

/** @typedef {import('./api-types').DashboardBaseline} DashboardBaseline */
/** @typedef {import('./state.js').DayRow} DayRow */
/** @typedef {import('./baseline-format.js').Metric} Metric */
/** @typedef {keyof typeof DIALOG_METRICS} Tab */
/** @typedef {Partial<Record<Metric, number>>} RowIndices */
/** @typedef {{key: string, day: DayRow, answer: DashboardBaseline | null, rowIndices: RowIndices, receivedAt: number, loading: boolean}} BaselineView */

const text = language === 'en' ? en : tr;
const MAX_AGE = 30 * 60 * 1000;
let listening = false;
/** @type {BaselineView | undefined} */
let current;

const valueFormats = {
  steps: num,
  sleep_seconds: duration,
  resting_bpm: (/** @type {number | null} */ v) => v == null ? num(v) : t.common.bpm(num(v)),
  hrv_ms: (/** @type {number | null} */ v) => v == null ? num(v) : `${num(v)} ms`,
  spo2: percent,
};
const fmt = {
  value: (/** @type {Metric} */ metric, /** @type {number | null} */ v) => valueFormats[metric](v),
  number: num,
};

// Where the number already fills its box (long values on narrow, tall desktops) the mark would
// push it sideways out of the card; it steps aside there and the description still says it all.
// Checked after each paint and whenever a number's box changes size (window, font, tab).
/** @param {HTMLElement} value */
function fitMark(value) {
  value.removeAttribute('data-baseline-cramped');
  if (value.hasAttribute('data-baseline') && value.scrollWidth > value.clientWidth) value.setAttribute('data-baseline-cramped', '');
  const button = value.nextElementSibling;
  if (button instanceof HTMLButtonElement && button.classList.contains('baseline-mark')) coverMark(value, button);
}

/** @type {ResizeObserver | undefined} */
let sizes;
function watchSizes() {
  if (sizes) return;
  // The number's box, and its card: a card that only grows or shrinks in height (the history
  // panel's drag) can move the number without resizing it. One observer for the six boxes.
  sizes = new ResizeObserver(entries => entries.forEach(({ target }) =>
    fitMark(/** @type {HTMLElement} */ (target.querySelector('strong[id$="-value"]') ?? target))));
  const values = Object.keys(CARD_METRICS).map(card => $(`${card}-value`));
  values.forEach(value => {
    sizes?.observe(value);
    const card = value.closest('.metric-card');
    if (card) sizes?.observe(card);
  });
  document.fonts.ready.then(() => values.forEach(fitMark), () => {});
}

/** @param {string} card @param {import('./baseline-format.js').Mark} mark */
function paintMark(card, mark) {
  const value = $(`${card}-value`);
  for (const name of ['data-baseline', 'data-baseline-mark', 'data-baseline-count', 'data-baseline-cramped']) value.removeAttribute(name);
  for (const name of ['--baseline-lo', '--baseline-hi', '--baseline-at']) value.style.removeProperty(name);
  if (mark.kind === 'meter') {
    value.setAttribute('data-baseline', 'meter');
    value.style.setProperty('--baseline-lo', `${mark.lo}%`);
    value.style.setProperty('--baseline-hi', `${mark.hi}%`);
    if (mark.at != null) {
      value.setAttribute('data-baseline-mark', '');
      value.style.setProperty('--baseline-at', `${mark.at}%`);
    }
  } else if (mark.kind === 'count') {
    value.setAttribute('data-baseline', 'count');
    value.setAttribute('data-baseline-count', `${num(mark.have)}/${num(mark.need)}`);
  }
  if (mark.kind !== 'none') {
    markButton(value, card);
    watchSizes();
    fitMark(value);
  }
}

/** @param {DashboardBaseline | null} answer @param {Metric} metric */
function notComparable(answer, metric) {
  const reason = answer?.not_comparable?.[metric];
  if (reason === 'plugin_reader_not_cached') return text.pluginNotCached;
  return reason ? text.notComparable : '';
}

// The card shows only the mark beside the number; the full sentence stays in the (always hidden)
// line that the card's history button names as its description.
/** @param {DashboardBaseline | null} answer @param {DayRow} day @param {RowIndices} indices */
function paintCards(answer, day, indices) {
  for (const [card, metric] of Object.entries(CARD_METRICS)) {
    const line = $(`${card}-baseline`);
    const choice = answer ? pick(answer.rows, metric, day[metric] ?? null, indices[metric] ?? null) : null;
    line.hidden = true;
    const message = notComparable(answer, metric);
    if (message) {
      line.textContent = message;
      paintMark(card, { kind: 'none' });
      continue;
    }
    line.textContent = answer && choice ? cardText(answer, choice, fmt, text) : '';
    paintMark(card, answer && choice ? cardMark(answer, choice) : { kind: 'none' });
  }
  refreshTip();
}

/** @param {HTMLElement} body @param {'h4' | 'p'} tag @param {string} value @param {string} [className] */
function appendLine(body, tag, value, className = '') {
  const line = document.createElement(tag);
  if (className) line.className = className;
  line.textContent = value;
  body.append(line);
}

/** @param {DashboardBaseline} answer @param {DayRow} day @param {Metric} metric @param {RowIndices} indices */
function metricDetails(answer, day, metric, indices) {
  const message = notComparable(answer, metric);
  if (message) return [message];
  const source = day.sources?.[metric];
  const card = { value: day[metric] ?? null, label: source?.label ?? source?.source ?? '' };
  const choice = pick(answer.rows, metric, card.value, indices[metric] ?? null);
  return detailLines(answer, choice, card, fmt, text);
}

/** @param {HTMLElement} body @param {DashboardBaseline} answer @param {DayRow} day @param {Tab} tab @param {RowIndices} indices */
function paintMetrics(body, answer, day, tab, indices) {
  for (const metric of DIALOG_METRICS[tab]) {
    if (tab === 'heart') appendLine(body, 'h4', text.metrics[metric]);
    for (const line of metricDetails(answer, day, metric, indices)) appendLine(body, 'p', line);
  }
}

/** @param {HTMLElement} body @param {DashboardBaseline['provider_scope']} scope */
function paintScope(body, scope) {
  if (!scope) return;
  const parts = scope.parts.map(part => ({
    ...part, excluded: part.excluded.filter(({ provider }) => provider !== 'plugin'),
  }));
  for (const line of scopeLines({ ...scope, parts }, t.providerScope)) appendLine(body, 'p', line, 'metric-baseline-scope');
  if (scope.parts.some(part => part.excluded.some(({ provider }) => provider === 'plugin'))) {
    appendLine(body, 'p', text.pluginScope, 'metric-baseline-scope');
  }
}

/** @param {string | undefined} tab */
function paintDialog(tab) {
  const section = $('metric-baseline');
  const body = $('metric-baseline-body');
  body.replaceChildren();
  const answer = current?.answer;
  section.hidden = true;
  if (!current || !answer || (tab !== 'steps' && tab !== 'sleep' && tab !== 'heart')) return;
  $('metric-baseline-title').textContent = text.title(civilShort(answer.date));
  if (answer.state === 'refused') appendLine(body, 'p', text.refused(answer.refusal ?? ''));
  else paintMetrics(body, answer, current.day, tab, current.rowIndices);
  paintScope(body, answer.provider_scope);
  section.hidden = false;
}

/** @param {Event} event */
function onHistoryClick(event) {
  const trigger = closest(event, '[data-history-metric], [data-history-tab]');
  if (trigger) paintDialog(trigger.dataset.historyMetric ?? trigger.dataset.historyTab);
}

function paintOpenDialog() {
  const dialog = $('metric-history-dialog');
  if (dialog.open) paintDialog(dialog.querySelector('[data-history-tab][aria-pressed="true"]')?.getAttribute('data-history-tab') ?? undefined);
}

/** @param {BaselineView} view @param {URLSearchParams} params */
async function fetchBaseline(view, params) {
  const end_date = view.day.date;
  /** @type {DashboardBaseline | null} */
  let answer = null;
  view.loading = true;
  try {
    const response = await send('/api/dashboard/baseline?' + params, {}, 75000);
    if (response.ok) {
      /** @type {DashboardBaseline} */
      const result = await response.json();
      if (result.date === end_date && result.refusal !== 'inputs_changed_retry') {
        view.rowIndices = JSON.parse(response.headers.get('X-HealthOS-Baseline-Rows') ?? '{}') ?? {};
        answer = result;
      }
    }
  } catch {
    // Let the next dashboard poll retry silently.
  }
  view.loading = false;
  if (current !== view) return;
  if (answer) {
    view.answer = answer;
    view.receivedAt = Date.now();
  } else current = undefined;
  paintCards(answer, view.day, view.rowIndices);
  paintOpenDialog();
}

/** @param {import('./state.js').DashboardData} data */
export function showBaseline(data) {
  if (!listening) {
    document.addEventListener('click', onHistoryClick);
    listening = true;
  }
  const day = data.days[0];
  const { timezone, selection_key } = data;
  const params = new URLSearchParams({ end_date: day.date, timezone });
  if (selection_key) {
    const displayed = Object.values(DIALOG_METRICS).flat().flatMap(metric => {
      const selected = day.sources?.[metric]?.selected;
      return day[metric] != null && selected ? [[metric, selected]] : [];
    });
    params.set('selection_key', selection_key);
    params.set('displayed_sources', JSON.stringify(Object.fromEntries(displayed)));
  }
  const key = params.toString();
  if (current?.key !== key) {
    current = { key, day, answer: null, rowIndices: {}, receivedAt: 0, loading: false };
    paintCards(null, day, current.rowIndices);
    paintOpenDialog();
  }
  const view = current;
  if (!selection_key) return;
  view.day = day;
  if (view.answer) {
    paintCards(view.answer, day, view.rowIndices);
    paintOpenDialog();
  }
  if (view.loading || (view.answer && Date.now() - view.receivedAt <= MAX_AGE)) return;
  return fetchBaseline(view, params);
}
