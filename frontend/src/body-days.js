// What each day of the 60-day review shows, computed in the browser from one answer of
// GET /api/dashboard/body (docs/reference/api.md). Pure: no DOM, no clock.
//
// The rule of that document decides a day's record: the newest entry of `before`, `points` and
// `unreadable` at the end of the day is that day's profile, the point itself or the unreadable
// entry's `profile`. So the last day equals the profile panel. A day after the record's own day
// is one of two things, and says which:
//   estimated  a straight line between two records of the metric, drawn only when both exist, at
//              most MAX_GAP_DAYS apart, with nothing unreadable between them;
//   carried    the record itself, with its date: after the last one, and in every other gap.
// A point without a value shows nothing and says why: the server sends one when the records of an
// instant contradict each other (`conflicting_values`) or when their value is invalid, for example
// a negative body fat.
// Estimates exist only here. The server never makes one, and nothing passes one on.
import { dateKey, shiftDay } from './dates.js';
import { originOf } from './profile-source.js';

/** Two records further apart than this many days have nothing estimated between them. */
export const MAX_GAP_DAYS = 30;
/** The day the review starts from is this many days before the shown one: 61 dates. */
export const REVIEW_DAYS = 60;

/** @typedef {import('./api-types').BodyMetric} BodyMetric */
/** @typedef {import('./api-types').BodyPoint} BodyPoint */
/** @typedef {import('./api-types').BodySeries} BodySeries */
/** @typedef {import('./profile-source.js').Origin} Origin */
export const BODY_METRICS = /** @type {const} */ (['height', 'weight', 'body_fat', 'muscle']);

/**
 * One metric on one day.
 * `date`: the record's civil day (null for an estimate and for no value).
 * `problem`: what stands in the way. `unreadable`: a newer record has no readable value, so an older
 * record of another source, or nothing, is shown. `conflict`: records of one instant contradict
 * each other. `invalid`: the record's value is not a possible one. `unread`: older records may
 * exist that the answer left out.
 * @typedef {'unreadable' | 'conflict' | 'invalid' | 'unread' | null} Problem
 * @typedef {{state: 'recorded' | 'carried' | 'estimated' | 'none', value: number | null, date: string | null,
 *   origin: Origin | null, problem: Problem}} DayValue
 */
/** @typedef {{measured_at: string, item: BodyPoint | null, unreadable: boolean}} Entry */
/** The entries of one civil day, oldest first. @typedef {{date: string, last: Entry, clean: boolean}} EntryDay */

/** @param {BodyPoint} point @returns {Entry} */
const pointEntry = point => ({ measured_at: point.measured_at, item: point, unreadable: false });
/** @param {Entry} entry */
const readable = ({ item, unreadable }) => !unreadable && Number.isFinite(item?.value);

// The server orders instants to the microsecond and a Date keeps milliseconds, so an instant is
// compared as its whole second and then the digits written after it (none when they are zero).
const FRACTION = /\.\d+/;
/** @param {string} at */
const second = at => Date.parse(at.replace(FRACTION, ''));
/** @param {string} at */
const fraction = at => Number(at.match(FRACTION)?.[0] ?? 0);
/**
 * Of two entries at one instant the later wins, in the server's order of sources
 * (tests/test_body_rank_contract.py compares the two); one without a value comes first.
 * @param {Entry} entry
 */
const rank = ({ item, unreadable }) => (unreadable || !item ? 0 : { device: 1, sample: 2, manual: 3 }[originOf(item) ?? 'device']);
/** @param {Entry} a @param {Entry} b */
const byTime = (a, b) => second(a.measured_at) - second(b.measured_at) || fraction(a.measured_at) - fraction(b.measured_at) || rank(a) - rank(b);

/** Every entry of a series grouped by civil day, oldest first. @param {BodySeries} series @param {string} zone @returns {EntryDay[]} */
function entryDays({ points, before, unreadable }, zone) {
  const entries = [
    ...[before, ...points].filter(point => point !== null).map(pointEntry),
    ...unreadable.map(({ measured_at, profile }) => ({ measured_at, item: profile, unreadable: true })),
  ].sort(byTime);
  /** @type {EntryDay[]} */
  const days = [];
  for (const entry of entries) {
    const date = dateKey(entry.measured_at, zone), day = days.at(-1);
    if (day?.date === date) { day.last = entry; day.clean &&= readable(entry); }
    else days.push({ date, last: entry, clean: readable(entry) });
  }
  return days;
}

/** Whole civil days between two day keys. @param {string} from @param {string} to */
const daysBetween = (from, to) => Math.round((Date.parse(to) - Date.parse(from)) / 864e5);

/**
 * The estimate on `date` between the records of two days, or null when the rules above forbid one.
 * @param {EntryDay} from @param {EntryDay | undefined} to the next day with an entry @param {string} date
 */
function estimate(from, to, date) {
  if (!readable(from.last) || !to?.clean) return null;
  const gap = daysBetween(from.date, to.date);
  if (gap > MAX_GAP_DAYS) return null;
  const a = Number(from.last.item?.value), b = Number(to.last.item?.value);
  return a + (b - a) * daysBetween(from.date, date) / gap;
}

/** Why a day's entry has no value. @param {BodyPoint | null} item @returns {Problem} */
const noValue = item => (!item ? 'unreadable' : item.uncertainties?.includes('conflicting_values') ? 'conflict' : 'invalid');

/**
 * @param {EntryDay | undefined} current the newest day with an entry, up to `date`
 * @param {EntryDay | undefined} next the first one after it
 * @param {{date: string, zone: string, truncated: boolean}} day @returns {DayValue}
 */
function dayValue(current, next, { date, zone, truncated }) {
  /** @type {DayValue} */
  const none = { state: 'none', value: null, date: null, origin: null, problem: null };
  if (!current) return { ...none, problem: truncated ? 'unread' : null };
  const { item, unreadable } = current.last;
  if (!item || !Number.isFinite(item.value)) return { ...none, problem: noValue(item) };
  const recorded = dateKey(item.measured_at, zone);
  const between = recorded === date ? null : estimate(current, next, date);
  if (between !== null) return { ...none, state: 'estimated', value: between };
  return { ...none, state: recorded === date ? 'recorded' : 'carried', value: item.value, date: recorded, origin: originOf(item), problem: unreadable ? 'unreadable' : null };
}

/** One metric's value on every date. @param {BodySeries} series @param {string[]} dates @param {string} zone @returns {DayValue[]} */
export function seriesDays(series, dates, zone) {
  const days = entryDays(series, zone);
  let next = 0;
  return dates.map(date => {
    while (next < days.length && days[next].date <= date) next++;
    return dayValue(days[next - 1], days[next], { date, zone, truncated: series.truncated });
  });
}

/**
 * The newest readable value of a series: what the figure is compared with, also while a newer record
 * without one hides it from the profile.
 * @param {DayValue[]} days @param {BodySeries} series
 */
const newestValue = (days, { points, before }) =>
  days.at(-1)?.value ?? [before, ...points].findLast(point => Number.isFinite(point?.value))?.value ?? null;

/** The newest readable value of every metric in an answer. @param {import('./api-types').BodyMeasurements} data */
export const newestValues = ({ metrics, end_date, timezone }) =>
  perMetric(metric => newestValue(seriesDays(metrics[metric], [end_date], timezone), metrics[metric]));

/** @typedef {Record<BodyMetric, DayValue>} ReviewDay */
/** @typedef {{dates: string[], days: ReviewDay[], newest: Record<BodyMetric, number | null>, empty: boolean}} Review */

/** @template T @param {(metric: BodyMetric) => T} read @returns {Record<BodyMetric, T>} */
const perMetric = read => /** @type {Record<BodyMetric, T>} */ (Object.fromEntries(BODY_METRICS.map(metric => [metric, read(metric)])));

/** Every day of the review. @param {import('./api-types').BodyMeasurements} data @returns {Review} */
export function reviewDays({ metrics, end_date, timezone }) {
  const dates = Array.from({ length: REVIEW_DAYS + 1 }, (_, i) => shiftDay(end_date, i - REVIEW_DAYS));
  const series = perMetric(metric => seriesDays(metrics[metric], dates, timezone));
  return {
    dates,
    days: dates.map((_, i) => perMetric(metric => series[metric][i])),
    newest: perMetric(metric => newestValue(series[metric], metrics[metric])),
    empty: BODY_METRICS.every(metric => series[metric].every(({ state, problem }) => state === 'none' && (!problem || problem === 'unread'))),
  };
}

const tenth = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1, useGrouping: false });
/** A value as the interface writes it, to one decimal, by the formatter's own rounding. @param {number} value */
const written = value => Number(tenth.format(value));

/**
 * The change since the first day; an estimate on either side makes it an estimate. It is taken
 * between the two values as they are written, so it never disagrees with what can be read
 * (80,0 and 75,2 are 4,8 apart, although 80,04 and 75,16 are nearer to 4,9).
 * Null while one of the two days has no value.
 * @param {DayValue} value @param {DayValue} first @returns {{value: number, estimated: boolean} | null}
 */
export function changeSince(value, first) {
  if (value.value === null || first.value === null) return null;
  return { value: written(written(value.value) - written(first.value)), estimated: value.state === 'estimated' || first.state === 'estimated' };
}

/** What a day is, over the metrics that have a value. @param {ReviewDay} day @returns {'record' | 'partial' | 'estimate' | 'carried' | 'none'} */
export function dayKind(day) {
  const states = BODY_METRICS.map(metric => day[metric].state).filter(state => state !== 'none');
  if (!states.length) return 'none';
  if (states.includes('recorded')) return states.every(state => state === 'recorded') ? 'record' : 'partial';
  return states.includes('estimated') ? 'estimate' : 'carried';
}
