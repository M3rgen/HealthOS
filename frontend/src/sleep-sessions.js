import { focusVisible } from './accessibility.js';
import { ApiError, request } from './api.js';
import { sourceLabel } from './data-types.js';
import { civilFull, clockTime, dateKey, shortDate } from './dates.js';
import { $ } from './dom.js';
import { duration } from './format.js';
import { setSleepLanguage, text } from './i18n/sleep-sessions.js';
import './styles/sleep-sessions.css';

/** @typedef {'main' | 'auto'} Choice */
/** @typedef {keyof typeof text.reasons} Reason */
/** @typedef {{key: string, start: string, end: string, asleep_seconds: number | null,
 *   role: 'main' | 'additional', overlaps_main: boolean, choosable: boolean, unchoosable_reason: Reason | null}} SleepRow */
/** @typedef {{source: string, label: string}} Source */
/** @typedef {{date: string, total_seconds: number | null, source: Source | null,
 *   sessions_state: 'listed' | 'none' | 'daily_total_only' | 'over_limit', main_by: 'rule' | 'user' | null,
 *   choice_stale: boolean, sessions: SleepRow[], other_sources: (Source & {value: number, sessions: number | null})[]}} SleepDay */
/** @typedef {{end: string, days: number}} Range */
/** @typedef {{key: string, choice: Choice}} Selection */

/** @param {SleepDay} day @param {string} zone @param {typeof text} strings */
export function sessionLines(day, zone, strings) {
  return day.sessions.map(row => {
    const startDate = dateKey(row.start, zone) === day.date ? '' : `${shortDate(row.start, zone)} `;
    const chosen = row.role === 'main' && day.main_by === 'user';
    /** @type {Choice | null} */
    const action = row.choosable ? (chosen ? 'auto' : row.role === 'additional' ? 'main' : null) : null;
    return {
      key: row.key,
      role: strings[row.role],
      time: `${startDate}${clockTime(row.start, zone)}–${clockTime(row.end, zone)}`,
      duration: duration(row.asleep_seconds),
      overlaps: row.overlaps_main,
      chosen,
      action,
      reason: row.unchoosable_reason,
    };
  });
}

/** @template {keyof HTMLElementTagNameMap} Tag @param {Tag} tag @param {string} value @param {string} [className] */
function element(tag, value, className = '') {
  const node = document.createElement(tag);
  node.textContent = value;
  if (className) node.className = className;
  return node;
}

/** @param {Selection} selection @param {string} label @param {(selection: Selection) => void} save */
function actionButton(selection, label, save) {
  const button = element('button', selection.choice === 'main' ? text.makeMain : text.auto, 'row-action');
  button.type = 'button';
  button.setAttribute('aria-label', label);
  button.addEventListener('click', () => save(selection));
  return button;
}

/** @param {ReturnType<typeof sessionLines>[number]} line @param {string} date @param {(selection: Selection) => void} save */
function paintSession(line, date, save) {
  const row = element('li', '', 'sleep-session');
  row.append(element('strong', line.role), element('span', line.time), element('span', line.duration));
  if (line.overlaps) row.append(element('small', text.overlaps));
  if (line.chosen) row.append(element('span', text.chosen, 'dot warning'));
  if (line.reason) row.append(element('small', text.reasons[line.reason]));
  if (line.action) {
    const action = line.action === 'main' ? text.makeMain : text.auto;
    row.append(actionButton({key: line.key, choice: line.action}, text.actionLabel(action, line.time, date), save));
  }
  return row;
}

/** @param {SleepDay} day @param {string} date @param {(selection: Selection) => void} save */
function staleLine(day, date, save) {
  const note = element('p', '', 'sleep-other');
  note.append(text.stale);
  const target = day.sessions.find(row => row.choosable);
  if (target) note.append(' ', actionButton({key: target.key, choice: 'auto'}, `${text.auto} (${date})`, save));
  return note;
}

/** @param {Selection & {date: string, timezone: string}} choice @param {AbortSignal} signal */
function saveChoice(choice, signal) {
  return /** @type {Promise<{day: SleepDay}>} */ (request('/api/dashboard/sleep/main', {
    signal, method: 'POST', body: JSON.stringify(choice),
    headers: {'Content-Type': 'application/json', 'X-HealthOS-Request': '1'},
  }));
}

/** @param {unknown} error @param {HTMLElement} notice */
function showSaveFailure(error, notice) {
  const status = error instanceof ApiError ? error.status : undefined;
  if (status === 409 || status === 422) notice.textContent = status === 409 ? text.conflict : text.rejected;
  else if (status !== 401) $('sleep-sessions-status').textContent = text.saveFailed;
}

/** @param {SleepDay} day @param {string} zone @param {AbortSignal} signal */
function paintDay(day, zone, signal) {
  const date = civilFull(day.date);
  const item = element('li', '', 'sleep-day');
  const heading = element('h4', date);
  heading.tabIndex = -1;
  const notice = element('p', '', 'sleep-other');
  notice.setAttribute('role', 'status');
  let saving = false;

  /** @param {Selection} selection */
  async function save(selection) {
    if (saving || signal.aborted) return;
    saving = true;
    const buttons = item.querySelectorAll('button');
    buttons.forEach(button => button.setAttribute('aria-disabled', 'true'));
    notice.textContent = '';
    $('sleep-sessions-status').textContent = '';
    try {
      const result = await saveChoice({date: day.date, timezone: zone, ...selection}, signal);
      if (signal.aborted) return;
      const replacement = paintDay(result.day, zone, signal);
      const hadFocus = item.contains(document.activeElement);
      item.replaceWith(replacement);
      if (hadFocus) focusVisible(replacement.querySelector('h4'));
      $('sleep-sessions-status').textContent = text.saved;
    } catch (error) {
      if (!signal.aborted) showSaveFailure(error, notice);
    } finally {
      saving = false;
      buttons.forEach(button => button.removeAttribute('aria-disabled'));
    }
  }

  item.append(heading, element('p', text.dayTotal(duration(day.total_seconds))));
  if (day.source) item.append(element('p', text.source(sourceLabel(day.source.source, day.source.label))));
  if (day.choice_stale) item.append(staleLine(day, date, save));
  if (day.sessions_state === 'daily_total_only') item.append(element('p', text.dailyOnly));
  if (day.sessions_state === 'over_limit') item.append(element('p', text.overLimit));
  if (day.sessions.length) {
    if (!day.main_by) item.append(element('p', text.noMain));
    const sessions = element('ol', '');
    sessions.append(...sessionLines(day, zone, text).map(line => paintSession(line, date, save)));
    item.append(sessions);
  }
  for (const other of day.other_sources) {
    item.append(element('p', text.other(sourceLabel(other.source, other.label), other.sessions, duration(other.value)), 'sleep-other'));
  }
  item.append(notice);
  return item;
}

/** @param {() => string} getTimezone */
export function setupSleepSessions(getTimezone) {
  const section = $('sleep-sessions'), status = $('sleep-sessions-status'), list = $('sleep-sessions-days');
  setSleepLanguage(document.documentElement.lang);
  return {
    /** @param {Range | null} range @param {AbortSignal} signal */
    async show(range, signal) {
      if (signal.aborted) return;
      section.hidden = true;
      if (!range) return;
      // Give the already-rendered history a frame before starting the traced read.
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      if (signal.aborted) return;
      signal.addEventListener('abort', () => { section.hidden = true; }, {once: true});
      section.hidden = false;
      status.textContent = text.loading;
      list.replaceChildren();
      try {
        const timezone = getTimezone();
        const query = new URLSearchParams({end_date: range.end, days: String(range.days), timezone});
        /** @type {{days: SleepDay[]}} */
        const result = await request(`/api/dashboard/sleep?${query}`, {signal});
        if (signal.aborted) return;
        const days = result.days.filter(day => day.sessions_state !== 'none' || day.other_sources.length);
        list.replaceChildren(...days.map(day => paintDay(day, timezone, signal)));
        status.textContent = days.some(day => day.sessions.length) ? '' : text.empty;
      } catch {
        if (!signal.aborted) section.hidden = true;
      }
    },
  };
}
