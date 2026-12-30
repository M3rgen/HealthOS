// The trend card's fixed parts and where the card lies on the page (trend-card.js).
import { queries } from './breakpoints.js';
import { civilShort } from './dates.js';
import { $, setAttr } from './dom.js';
import { readingLabel, readingOf } from './figure-regions.js';
import { iconMarkup } from './icons.js';
import { language } from './i18n/index.js';
import { en, tr } from './i18n/trend-card.js';

/** @typedef {import('./atlas-light.js').Region} Metric */
/** @typedef {import('./state.js').DayRow} DayRow */
/** @typedef {ReturnType<typeof createMarkup>} Markup */

export const text = language === 'en' ? en : tr;
export const PERIODS = [7, 14, 30];

/**
 * @template {keyof HTMLElementTagNameMap} Tag
 * @param {Tag} tag @param {string} className @param {Record<string, string>} attributes @param {(Node | string)[]} children
 */
function element(tag, className, attributes, ...children) {
  const node = document.createElement(tag);
  node.className = className;
  for (const [name, value] of Object.entries(attributes)) setAttr(node, name, value);
  node.append(...children);
  return node;
}

/** A button named by its label; `face` is what it shows. @param {string} className @param {string} label @param {(Node | string)[]} face */
export const button = (className, label, ...face) => element('button', className, { type: 'button', title: label, 'aria-label': label }, ...face);

/** The plot is one slider over the days, named by the card's title. */
export function createMarkup() {
  const title = element('h2', 'trend-title', { id: 'trend-title' }), note = element('p', 'trend-note', { role: 'status' });
  const close = button('trend-button trend-close', text.close), tip = element('p', 'trend-tip', { hidden: '' });
  close.innerHTML = iconMarkup('close');
  const status = element('p', 'trend-status', { role: 'status' });
  const plot = element('div', 'trend-plot', { role: 'slider', tabindex: '0', 'aria-labelledby': 'trend-title', 'aria-valuemin': '1' }, tip);
  const periods = PERIODS.map(days => button('trend-button', text.days(days), text.daysShort(days)));
  const compare = button('trend-button trend-compare', text.compare, element('span', '', {}, text.compare));
  const pin = button('trend-button trend-pin', text.pin, element('span', '', {}, text.pin));
  const range = element('div', 'trend-periods', { role: 'group', 'aria-label': text.period }, ...periods);
  const card = element('section', 'panel trend-card', { id: 'trend-card', 'aria-labelledby': 'trend-title' },
    element('div', 'trend-head', {}, title, note), close, plot, status, element('div', 'trend-tools', {}, range, compare, pin));
  return { card, title, note, close, plot, tip, status, periods, compare, pin };
}

/**
 * Puts the card before the panel it lies over (styles/trend-card.css): the connection panel where
 * every card is shown, the history where the cards are tabs. Focus inside survives the move.
 * @param {HTMLElement} card
 */
export function placeCard(card) {
  const covered = matchMedia(queries.overviewTabs).matches ? $('history-panel') : document.querySelector('.connection');
  if (!covered || card.nextElementSibling === covered) return;
  const focused = card.contains(document.activeElement) ? /** @type {HTMLElement} */ (document.activeElement) : null;
  covered.before(card);
  focused?.focus({ preventScroll: true });
}

/** The label at the inspected point, inside the plot. @param {Markup} parts @param {Metric} metric @param {DayRow | null} day @param {{x: number, y: number}} point */
export function placeTip({ plot, tip }, metric, day, point, missing = text.noRecord) {
  tip.hidden = !day;
  if (!day) return;
  const value = readingOf(metric, day);
  tip.replaceChildren(`${civilShort(day.date)} `, element('b', '', {}, value === null ? missing : readingLabel(metric, value)));
  const above = point.y - tip.offsetHeight - 10;
  tip.style.left = `${Math.max(0, Math.min(plot.clientWidth - tip.offsetWidth, point.x - tip.offsetWidth / 2))}px`;
  // Under a point near the top, so the label never hides the point it names.
  tip.style.top = `${above >= 0 ? above : point.y + 12}px`;
}
