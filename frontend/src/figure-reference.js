// The record the figure is compared with while an earlier day is shown: the newest one that counts
// today, asked for again with every refresh of that day. A value saved, flagged as a test or
// unflagged since therefore moves the figure whichever day is on the page. When today is shown its
// own profile is the reference and nothing is asked (overview-cards.js).
import { request } from './api.js';
import { BODY_METRICS, REVIEW_DAYS, newestValues } from './body-days.js';
import { todayKey } from './dates.js';

/** @typedef {import('./atlas-shape.js').ProfileValues} ProfileValues */

/** @param {Record<import('./body-days.js').BodyMetric, number | null>} values @returns {ProfileValues} */
export const profileValues = ({ height, weight, body_fat, muscle }) =>
  ({ heightCm: height, weightKg: weight, bodyFatPct: body_fat, musclePct: muscle });

let running = new AbortController();

/**
 * Asks for the newest record; undefined when it cannot be had, so no outdated one stays in use.
 * Only the last question counts: a new one gives up the one still running, so a slow server never
 * has two of them.
 * @param {string} zone
 */
export async function refreshReference(zone) {
  running.abort();
  const { signal } = running = new AbortController();
  const params = new URLSearchParams({ days: '1', end_date: todayKey(zone), timezone: zone });
  const read = () => /** @type {Promise<import('./api-types').BodyMeasurements>} */ (request(`/api/dashboard/body?${params}`, { signal }))
    .then(data => ({ metrics: data.metrics, newest: newestValues(data) })).catch(() => undefined);
  const day = await read();
  if (!day || signal.aborted) return undefined;
  const { newest } = day;
  // A conflicting point just before today can hide an older usable reference. Ask for
  // the review's window only then, without losing the day's other values if it fails.
  if (BODY_METRICS.some(metric => newest[metric] === null && day.metrics[metric].before?.value === null)) {
    params.set('days', String(REVIEW_DAYS + 1));
    const review = await read();
    if (signal.aborted) return undefined;
    if (review) return profileValues(review.newest);
  }
  return profileValues(newest);
}
