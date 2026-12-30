// The overview's profile figures and three metric cards, drawn from one /api/dashboard response.
import { $ } from './dom.js';
import { civilShort, todayKey } from './dates.js';
import { duration, num } from './format.js';
import { t } from './i18n/index.js';
import { bars, line } from './sparklines.js';
import { state } from './state.js';

const { cards } = t.overview;
const { bpm } = t.common;

/** @typedef {{date: string, partial?: boolean, steps?: number|null, sleep_seconds?: number|null, resting_bpm?: number|null}} DayRow */

/** @type {typeof import('./metric-flow.js').roll | undefined} */
let roll;
let requested = false;

function getTransition() {
  if (typeof matchMedia !== 'function' || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  if (!requested) {
    requested = true;
    import('./metric-flow.js').then(module => { roll = module.roll; }).catch(() => {});
  }
  return roll;
}

// Paint the text immediately. Loading the optional chunk never blocks the board or replays
// old digits. A poll reuses the explanation control so focus and unchanged numbers stay put.
/** @param {HTMLElement} element @param {string} label */
function paintValue(element, label) {
  const previous = element.textContent;
  if (previous === label) return;
  const target = element.querySelector?.('button') ?? element;
  target.textContent = label;
  const transition = getTransition();
  if (!transition || !target.offsetWidth || !previous || previous === '—' || label === '—') return;
  try {
    transition(/** @type {Text} */ (target.firstChild), previous, label);
  } catch {
    target.textContent = label;
  }
}

/** The three metric cards for the newest day; a missing value says so in its note. @param {DayRow} first */
function paintDayValues(first) {
  const shownDate = civilShort(first.date);
  $('steps-label').textContent = first.partial ? cards.stepsToday : cards.stepsThatDay;
  $('sleep-label').textContent = first.partial ? cards.sleepLastNight : cards.sleepThatNight;
  paintValue($('steps-value'), num(first.steps));
  paintValue($('sleep-value'), duration(first.sleep_seconds));
  paintValue($('heart-value'), first.resting_bpm == null ? '—' : bpm(num(first.resting_bpm)));
  $('steps-note').textContent = first.steps == null ? cards.noSteps : first.partial ? cards.dayOngoing : shownDate;
  $('steps-note').classList.toggle('ongoing-badge', Boolean(first.partial && first.steps != null));
  $('sleep-note').textContent = first.sleep_seconds == null ? cards.noSleep : shownDate;
  $('heart-note').textContent = first.resting_bpm == null ? cards.noDailySummary : shownDate;
}

/** The newest record that counts, which the figure compares every shown day with. @type {import('./atlas-shape.js').ProfileValues | undefined} */
let newest;

/**
 * The figure of the shown day next to the newest record. Today is the reference itself, so its
 * figure is neutral. An earlier day asks for the newest record again each time (figure-reference.js):
 * a measurement may have been saved or flagged since. Without an answer the day is its own reference.
 * @param {import('./state.js').DashboardData} data @param {ReturnType<typeof import('./body-loader.js').setupBodyLoader>} body
 */
async function paintFigure({ profile, end_date, timezone }, body) {
  const values = {
    heightCm: profile.height?.value,
    weightKg: profile.weight?.value,
    bodyFatPct: profile.body_fat?.value,
    musclePct: profile.muscle?.value,
  };
  const show = () => body.setBodyMetrics({ values, reference: newest ?? values });
  const today = end_date === todayKey(timezone);
  const question = state.newestRecord = today ? undefined :
    import('./figure-reference.js').then(module => module.refreshReference(timezone)).catch(() => undefined);
  if (today) newest = values;
  show();
  if (!question) return;
  const answer = await question;
  if (question !== state.newestRecord) return;
  newest = answer;
  show();
}

/**
 * @param {import('./state.js').DashboardData} data
 * @param {{profileValues: ReturnType<typeof import('./profile-values.js').setupProfileValues>, body: ReturnType<typeof import('./body-loader.js').setupBodyLoader>}} parts
 */
export function paintCards(data, { profileValues, body }) {
  const first = data.days[0];
  profileValues.update(data.profile, data.end_date);
  paintFigure(data, body);
  paintDayValues(first);
  const stepLabels = data.charts.steps.map((v, i) => `${i}:00 ${num(v)}`),
    sleepDays = [...data.days].reverse(),
    sleepLabels = sleepDays.map(row => `${civilShort(row.date)}: ${duration(row.sleep_seconds)}`);
  $('steps-chart').innerHTML = bars(data.charts.steps, 'var(--step-chart)', undefined, stepLabels);
  $('sleep-chart').innerHTML = bars(sleepDays.map(row => row.sleep_seconds), 'var(--sleep-light)', 'var(--sleep-dark)', sleepLabels);
  $('sleep-axis').textContent = cards.days(num(data.days.length));
  $('heart-chart').innerHTML = line(data.charts.heart_rate);
  $('steps-chart').setAttribute('aria-label', cards.stepsChart(stepLabels.join(', ')));
  $('heart-chart').setAttribute('aria-label', cards.heartChart(data.charts.heart_rate.map((v, i) => `${i}:00 ${num(v, 1)}`).join(', ')));
  $('sleep-chart').setAttribute('aria-label', cards.sleepChart(sleepLabels.join(', ')));
}

/** No response has ever arrived: the cards stop saying they are loading. */
export function paintCardsFailed() {
  for (const id of ['steps-note', 'sleep-note', 'heart-note']) $(id).textContent = cards.notLoaded;
}
