// The monthly board is read when history is expanded.
import { civilParts } from './dates.js';
import { $, setText } from './dom.js';
import { t } from './i18n/index.js';

/** @param {string} selected yyyy-mm */
const monthTitle = selected => civilParts(`${selected}-01`, {month:'long',year:'numeric'});

/** One month of the history table, ending today at the latest, as request parameters. @param {string} selected yyyy-mm @param {string} today */
function monthQuery(selected, today) {
  const [year, number] = selected.split('-').map(Number);
  const last = `${selected}-${String(new Date(Date.UTC(year, number, 0)).getUTCDate()).padStart(2,'0')}`;
  const end = last > today ? today : last;
  return {days: String(Number(end.slice(-2))), end_date: end};
}

/**
 * The title and data for the validated month.
 * @param {string} selected yyyy-mm @param {string} today @param {string} timezone
 * @param {(url: string) => Promise<import('./state.js').DashboardData>} read
 */
export async function loadMonth(selected, today, timezone, read) {
  if (!/^\d{4}-\d{2}$/.test(selected) || selected > today.slice(0, 7)) throw new Error(t.history.monthly.invalidMonth);
  const title = monthTitle(selected);
  setText($('history-title'), title);
  const result = await read(`/api/dashboard?${new URLSearchParams({...monthQuery(selected, today), timezone})}`);
  return { title, result };
}
