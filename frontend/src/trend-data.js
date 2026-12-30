// The daily values behind the trend card. One read of thirty days answers 7 and 14 days with their
// previous period; only thirty days compared with the thirty before needs a second one. A window is
// as old as the page's own last refresh: until the next one, no change of metric or range asks
// again, and after it a shown window is read again, as the history's month is. So a sync, a changed
// main sleep or another source order (`selection_key`) reaches both at the same time. Only a read
// still on its way at a refresh is waited for instead of sent twice; the refresh after it reads again.
// Every day shown was chosen under the page's own source order; a window with another one is
// refused (OtherSelection), because the page's cards are then as old as the order they came with.
import { shiftDay } from './dates.js';

/** @typedef {import('./state.js').DayRow} DayRow */
/** @typedef {{end: string, zone: string}} Shown the overview's day and time zone */
/** @typedef {Pick<import('./state.js').DashboardData, 'days'|'timezone'|'selection_key'|'unavailable_readers'>} Answer */

const WINDOW_DAYS = 30;

/** The civil days of a period that ends on `end`, oldest first. @param {string} end @param {number} length */
export const periodDays = (end, length) => Array.from({ length }, (_, i) => shiftDay(end, i + 1 - length));

/**
 * The end dates of the windows a period needs. @param {string} end @param {number} period @param {boolean} compare
 */
export const windowEnds = (end, period, compare) =>
  (compare && period * 2 > WINDOW_DAYS ? [end, shiftDay(end, -WINDOW_DAYS)] : [end]);

/** A window's days were chosen under another source order than the page's. */
export class OtherSelection extends Error {}

/** @param {{request: (url: string) => Promise<Answer>}} parts */
export function createTrendData({ request }) {
  /** The reads since the page's last refresh. @type {Map<string, Promise<Answer>>} */
  const windows = new Map();
  /** The reads without an answer yet. @type {Set<Promise<Answer>>} */
  const running = new Set();
  /** The reads that were on their way when the page last refreshed. */
  let carried = new Set(running);
  /** @type {Answer} */
  let live = { days: [], timezone: '' };

  /** @param {string} end @param {string} zone */
  function read(end, zone) {
    const key = `${end}|${zone}`, kept = windows.get(key);
    if (kept) return kept;
    const query = new URLSearchParams({ days: String(WINDOW_DAYS), end_date: end, timezone: zone });
    const answer = request(`/api/dashboard?${query}`);
    windows.set(key, answer);
    running.add(answer);
    // A failed read is not kept: the next try asks again.
    answer.then(() => running.delete(answer), () => { running.delete(answer); drop(answer); });
    return answer;
  }
  /** @param {Promise<Answer>} answer */
  function drop(answer) {
    for (const [key, kept] of windows) if (kept === answer) windows.delete(key);
  }
  /** A window; one sent before a refresh that brought another source order is read again. @param {string} end @param {string} zone */
  async function current(end, zone) {
    const sent = read(end, zone), answer = await sent;
    if (!carried.has(sent) || live.timezone !== zone || answer.selection_key === live.selection_key) return answer;
    drop(sent);
    return read(end, zone);
  }
  return {
    /**
     * The page refreshed: its answer, and every answered window is to be read again.
     * @param {Answer} data @returns {boolean} whether the page's source order is another one now
     */
    follow(data) {
      const other = data.selection_key !== live.selection_key;
      live = data;
      carried = new Set(running);
      for (const [key, answer] of windows) if (!running.has(answer)) windows.delete(key);
      return other;
    },
    /**
     * The period's days and, when compared, the days before it; a day without a row is `{date}`.
     * @param {Shown} shown @param {number} period @param {boolean} compare
     * @returns {Promise<{days: DayRow[], previous: DayRow[], incomplete: boolean}>} rejects with OtherSelection
     */
    async load({ end, zone }, period, compare) {
      const parts = await Promise.all(windowEnds(end, period, compare).map(day => current(day, zone)));
      if (parts.some(part => part.selection_key !== live.selection_key)) throw new OtherSelection();
      if (live.timezone === zone) parts.push(live); // The page's own newest days win.
      const rows = new Map(parts.flatMap(part => part.days.map(row => /** @type {const} */ ([row.date, row]))));
      const pick = (/** @type {string} */ last) => periodDays(last, period).map(date => rows.get(date) ?? { date });
      // Reader failures describe a whole response, never a particular metric or date.
      const incomplete = parts.some(part => part.unavailable_readers?.length);
      return { days: pick(end), previous: compare ? pick(shiftDay(end, -period)) : [], incomplete };
    },
  };
}
