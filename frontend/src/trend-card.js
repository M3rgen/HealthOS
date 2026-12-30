// The trend card on the overview: one metric over 7, 14 or 30 days with the previous period, opened
// from the figure (figure-regions.js) and fetched with its first use. It lies over one panel of
// the page and takes exactly that panel's place, so nothing else moves. Its close button or Escape
// brings the panel and the focus back.
import { canFocus, replaceWithFocus, returnFocus } from './accessibility.js';
import { queries } from './breakpoints.js';
import { $, setAttr, setText } from './dom.js';
import { t } from './i18n/index.js';
import { metrics } from './metric-history.js';
import { garminPull, sourceEnabled } from './sources.js';
import { state } from './state.js';
import { PERIODS, createMarkup, placeCard, text } from './trend-markup.js';
import { createTrendView } from './trend-view.js';
import './styles/trend-card.css';

/** @typedef {import('./atlas-light.js').Region} Metric */

/** The figure's own tab, where the cards are tabs. */
function showFigure() {
  const tab = document.getElementById('overview-tab-profile');
  if (tab?.getAttribute('aria-selected') === 'false') tab.click();
}

/**
 * What the covered connection panel would have said: the service's own state and a failed Garmin
 * pull. Sync and dashboard failures are already in the page's notice.
 */
function connectionProblem() {
  const service = $('service-status'), { health } = state;
  const parts = service.matches('.bad, .warning') ? [service.textContent] : [];
  if (health && sourceEnabled(health, 'garmin') && garminPull(health).problem) parts.push(`${t.systemStatus.details.garmin}: ${garminPull(health).state}`);
  return parts.join(' · ');
}

/**
 * The line beside the title: the chart may be old, and a problem of the panel under the card.
 * @param {import('./trend-markup.js').Markup} parts
 */
function createNote({ card, note }) {
  let stale = false, incomplete = false;
  function paint() {
    const covers = card.nextElementSibling?.matches('.connection');
    const warnings = [stale ? text.stale : '', incomplete ? text.incomplete : '', covers ? connectionProblem() : ''];
    setText(note, warnings.filter(Boolean).join(' · '));
  }
  // Every /health answer rewrites these two (connection-panel.js), before anything else is awaited.
  const health = new MutationObserver(paint);
  for (const id of /** @type {const} */ (['service-status', 'webhook-info'])) health.observe($(id), { childList: true });
  return {
    paint,
    /** @param {{stale: boolean, incomplete?: boolean}} status */
    update(status) {
      stale = status.stale;
      incomplete = status.incomplete ?? incomplete;
      paint();
    },
  };
}

/**
 * @param {{lights: import('./figure-regions.js').RegionLights, hasReading: (metric: Metric) => boolean,
 *   onToggle: (metric: Metric | null) => void}} parts `onToggle` names the open card's metric, null once it closed
 */
export function setupTrendCard({ lights, hasReading, onToggle }) {
  const parts = createMarkup(), { card, title, plot, pin } = parts;
  const note = createNote(parts), trend = createTrendView(parts, { onSteps: lights.inspect, onStatus: note.update });
  const { view } = trend;
  /** @type {Element | null} */
  let opener = null;
  const isOpen = () => card.isConnected;

  const paintPin = () => replaceWithFocus(pin, () => {
    const pinned = lights.pinned === view.metric;
    setAttr(pin, 'aria-pressed', String(pinned));
    pin.disabled = !pinned && !hasReading(view.metric);
    // No model, no light: the button would promise something that cannot be seen.
    pin.hidden = !$('body-model').dataset.modelLoaded;
  }, () => parts.close);
  function close() {
    if (!isOpen()) return;
    const focused = card.contains(document.activeElement);
    trend.stop();
    lights.settle();
    card.remove();
    onToggle(null);
    if (focused) returnFocus(opener);
  }
  function togglePin() {
    lights.pin(lights.pinned === view.metric ? null : view.metric);
    if (!lights.pinned) return;
    showFigure();
    // On the smallest screens the card covers the figure too; its light can be seen only without it.
    if (getComputedStyle($('body-model')).visibility === 'hidden') close();
  }
  function settle() {
    if (!isOpen()) return;
    // An opened history sheet is not for the card to cover: the card gives way.
    if (matchMedia(queries.overviewTabs).matches && $('history-panel').matches('.expanded')) { close(); return; }
    placeCard(card);
    note.paint();
    trend.draw();
  }
  new ResizeObserver(settle).observe(plot);
  matchMedia(queries.overviewTabs).addEventListener('change', settle);
  document.addEventListener('healthos:theme', settle); // Another theme may have wider letters.
  parts.close.addEventListener('click', close);
  parts.compare.addEventListener('click', trend.toggleCompare);
  parts.periods.forEach((node, i) => node.addEventListener('click', () => trend.setPeriod(PERIODS[i])));
  pin.addEventListener('click', togglePin);
  return {
    isOpen, close, paintPin,
    endDay: trend.end,
    /** @param {Metric} metric @param {{from: Element, keyboard: boolean}} choice */
    open(metric, { from, keyboard }) {
      opener = from;
      card.style.setProperty('--trend-color', metrics[metric].color);
      setText(title, text.titles[metric]);
      placeCard(card);
      note.paint();
      onToggle(metric);
      trend.show(metric);
      paintPin();
      if (keyboard || !canFocus(from)) plot.focus({ preventScroll: true });
    },
    /** @param {import('./state.js').DashboardData} data */
    update(data) { trend.follow(data, isOpen()); paintPin(); },
  };
}
