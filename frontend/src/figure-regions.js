// The figure as a way into the data: the head stands for sleep, the chest for the resting heart
// rate, the feet for steps. A metric card or a region under the pointer or keyboard focus lights
// up on the figure with its value beside it; choosing a region opens its trend (trend-card.js).
// Loaded after the first paint of the cards.
//
// A view that needs the figure for itself (the 60-day review) takes it with
//   document.getElementById('body-model').dataset.figureHeld = '';
// and gives it back with `delete ….dataset.figureHeld`. Meanwhile the trend card is closed, the
// zones and the value are gone and nothing is lit; a pinned region comes back afterwards. The mark
// also counts when it was set before this module loaded.
import { replaceWithFocus } from './accessibility.js';
import { todayKey } from './dates.js';
import { $, closest, setAttr, setText } from './dom.js';
import { duration, num } from './format.js';
import { iconMarkup } from './icons.js';
import { language, t } from './i18n/index.js';
import { en, tr } from './i18n/figure-regions.js';
import { onPageStatus, pageStatus } from './page-status.js';
import { createHighlight } from './region-highlight.js';
import { state as page } from './state.js';
import './styles/figure-regions.css';

/** @typedef {import('./atlas-light.js').Region} Region */
/** @typedef {import('./state.js').DayRow} DayRow */
/** @typedef {ReturnType<typeof createHighlight>} RegionLights */

const text = language === 'en' ? en : tr;
/** Head, chest, feet. @type {readonly Region[]} */
const REGION_ORDER = ['sleep', 'heart', 'steps'];
const FIELDS = /** @type {const} */ ({ steps: 'steps', sleep: 'sleep_seconds', heart: 'resting_bpm' });

/** @param {Region} region @param {DayRow | undefined} row @returns {number | null} */
export const readingOf = (region, row) => row?.[FIELDS[region]] ?? null;
/** @param {Region} region @param {number | null} value */
export function readingLabel(region, value) {
  if (value === null) return '—';
  if (region === 'sleep') return duration(value);
  return region === 'heart' ? t.common.bpm(num(value)) : t.metricHistory.steps(num(value));
}

/**
 * A layer over the stage for what belongs to the figure but not to its picture (#body-model is one
 * image to a screen reader). It takes the stage's box and the figure's place in it: the frame the
 * viewer publishes, or the page's silhouette while no model is shown.
 * @param {() => void} onStage the figure came, went or was taken
 */
function createLayer(onStage) {
  const stage = $('body-model'), layer = document.createElement('div');
  const drawing = /** @type {SVGSVGElement | null} */ (stage.querySelector('.model-fallback svg'));
  layer.className = 'figure-regions';
  stage.after(layer);
  function frame() {
    const { style, dataset } = stage;
    if (dataset.modelLoaded) {
      const y = style.getPropertyValue('--figure-y'), h = style.getPropertyValue('--figure-h');
      return y && h ? [y, h] : null;
    }
    if (!drawing) return null;
    const box = drawing.getBoundingClientRect(), view = drawing.viewBox.baseVal;
    // The SVG's default xMidYMid meet centres the viewBox inside the element, leaving empty bands.
    const height = Math.min(box.height, box.width * view.height / view.width);
    if (!height) return null;
    return [`${box.top + box.height / 2 - stage.getBoundingClientRect().top}px`, `${height}px`];
  }
  function place() {
    const at = stage.clientHeight ? frame() : null;
    if (!at) { layer.removeAttribute('style'); return; }
    layer.style.top = `${stage.offsetTop}px`;
    layer.style.height = `${stage.clientHeight}px`;
    layer.style.setProperty('--figure-y', at[0]);
    layer.style.setProperty('--figure-h', at[1]);
  }
  const size = new ResizeObserver(place);
  size.observe(stage);
  if (drawing) size.observe(drawing);
  new MutationObserver(records => {
    place();
    if (records.some(record => record.attributeName !== 'style')) onStage();
  }).observe(stage, { attributes: true, attributeFilter: ['style', 'data-model-loaded', 'data-figure-missing', 'data-figure-held'] });
  place();
  return layer;
}

/** The lit value beside its region; pinned, it is the button that ends the pin.
 * @param {HTMLElement} layer @param {(region: Region) => void} onUnpin @param {(region: Region) => Element} zoneOf takes the focus when the value goes */
function createTag(layer, onUnpin, zoneOf) {
  const tag = document.createElement('button'), value = document.createElement('span');
  tag.type = 'button';
  tag.className = 'region-tag';
  tag.hidden = true;
  tag.innerHTML = iconMarkup('close');
  tag.prepend(value);
  tag.addEventListener('click', () => onUnpin(/** @type {Region} */ (tag.dataset.region)));
  layer.append(tag);
  /** @param {import('./region-highlight.js').Highlight} state */
  const paint = ({ pinned, light }) => {
    const shown = light && !light.day ? light : null, locked = Boolean(shown && shown.region === pinned);
    tag.hidden = !shown;
    tag.toggleAttribute('data-locked', locked);
    tag.tabIndex = locked ? 0 : -1;
    if (!shown) return;
    const label = readingLabel(shown.region, shown.value);
    tag.dataset.region = shown.region;
    setText(value, label);
    setAttr(tag, 'aria-hidden', String(!locked));
    setAttr(tag, 'aria-label', text.unpin(label));
  };
  /** @param {import('./region-highlight.js').Highlight} state */
  return state => replaceWithFocus(tag, () => paint(state), () => zoneOf(state.pinned ?? /** @type {Region} */ (tag.dataset.region)));
}

/** @param {Region} region */
const cardOf = region => /** @type {HTMLElement} */ (document.querySelector(`.${region}-card`));
/** @param {EventTarget | null} target @returns {Region | null} */
const regionAt = target => /** @type {Region | undefined} */ (
  target instanceof Element ? target.closest('.metric-card')?.querySelector('[data-history-metric]')?.getAttribute('data-history-metric') : null) ?? null;
const focusedCard = () => regionAt(document.querySelector('.metric-card :focus-visible'));
const dialogOpen = () => document.querySelector('dialog[open]') !== null;

/** Hover and keyboard focus on the three metric cards. A touch opens the card instead. @param {RegionLights} lights */
function followCards(lights) {
  const cards = /** @type {HTMLElement} */ (document.querySelector('.metric-cards'));
  /** @param {PointerEvent | FocusEvent} event */
  const stays = event => event.relatedTarget instanceof Node && closest(event, '.metric-card')?.contains(event.relatedTarget);
  cards.addEventListener('pointermove', event => {
    const region = regionAt(event.target);
    if (region && event.pointerType === 'mouse' && !dialogOpen()) lights.look(region, true);
  });
  cards.addEventListener('pointerout', event => {
    if (event.pointerType === 'mouse' && regionAt(event.target) && !stays(event)) lights.leave(130, focusedCard);
  });
  cards.addEventListener('focusin', event => {
    const region = regionAt(event.target);
    if (region && !dialogOpen() && /** @type {Element} */ (event.target).matches(':focus-visible')) lights.look(region);
  });
  cards.addEventListener('focusout', event => { if (regionAt(event.target) && !stays(event)) lights.leave(0, focusedCard); });
}

/** Escape belongs to an open dialog, popover, sheet or Umay first. @param {KeyboardEvent} event */
const escapeIsFree = event => event.key === 'Escape' && !event.defaultPrevented && !$('overview').hidden &&
  !document.querySelector('dialog:modal, :popover-open, #history-panel.expanded') && !closest(event, '#assistant-dialog');

/**
 * The head, chest and feet as buttons over the figure, in reading order.
 * @param {HTMLElement} layer @param {RegionLights} lights
 * @param {(region: Region, choice: {from: Element, keyboard: boolean}) => void} onChoose
 */
function createZones(layer, lights, onChoose) {
  const group = document.createElement('div');
  group.setAttribute('role', 'group');
  group.setAttribute('aria-label', text.group);
  const zones = REGION_ORDER.map(region => {
    const zone = document.createElement('button');
    zone.type = 'button';
    zone.className = 'region-zone';
    zone.dataset.region = region;
    zone.setAttribute('aria-label', text.open[region]);
    zone.setAttribute('aria-expanded', 'false');
    const usable = () => !dialogOpen() && !lights.pinned;
    const leave = () => { if (!lights.pinned) lights.leave(100, () => null); };
    zone.addEventListener('pointermove', event => { if (event.pointerType === 'mouse' && usable()) lights.look(region, true); });
    zone.addEventListener('pointerleave', event => { if (event.pointerType === 'mouse') leave(); });
    zone.addEventListener('focus', () => { if (zone.matches(':focus-visible') && usable()) lights.look(region); });
    zone.addEventListener('blur', leave);
    // A key press clicks with detail 0; focus then goes on to the chart.
    zone.addEventListener('click', event => onChoose(region, { from: zone, keyboard: event.detail === 0 }));
    return zone;
  });
  group.append(...zones);
  layer.prepend(group);
  const zoneOf = (/** @type {Region} */ region) => zones[REGION_ORDER.indexOf(region)];
  return {
    zoneOf,
    /** Which region's trend is open. @param {Region | null} open */
    mark(open) { zones.forEach(zone => setAttr(zone, 'aria-expanded', String(zone.dataset.region === open))); },
  };
}

/** The trend card, fetched with the first choice. @param {Parameters<typeof import('./trend-card.js').setupTrendCard>[0]} parts */
function createTrend(parts) {
  /** @type {Promise<typeof import('./trend-card.js')> | undefined} */
  let loading;
  /** @type {ReturnType<typeof import('./trend-card.js').setupTrendCard> | undefined} */
  let card;
  /** @type {import('./state.js').DashboardData | undefined} */
  let data;
  let choice = 0;
  return {
    /** @param {Region} region @param {{from: Element, keyboard: boolean}} how */
    async open(region, how) {
      const current = ++choice;
      try {
        const { setupTrendCard } = await (loading ??= import('./trend-card.js'));
        if (current !== choice || !data) return;
        if (!card) { card = setupTrendCard(parts); card.update(data); }
        card.open(region, how);
      } catch { loading = undefined; } // The page says that a part could not be loaded (main.js).
    },
    /** @param {import('./state.js').DashboardData} next */
    update(next) { data = next; card?.update(next); },
    repaint() { card?.paintPin(); },
    endDay() { card?.endDay(); },
    /** True when there was a card to close. */
    close() {
      choice++; // A card still being fetched stays closed too.
      if (!card?.isOpen()) return false;
      card.close();
      return true;
    },
  };
}

/** @param {{setLight: (light: import('./atlas-light.js').Light | null) => void}} parts */
export function setupFigureRegions({ setLight }) {
  /** The answer the cards show. @type {import('./state.js').DashboardData | undefined} */
  let shown;
  const layer = createLayer(() => { hold(); trend.repaint(); });
  const paintTag = createTag(layer, region => endPin(region), region => zones.zoneOf(region));
  // A failed refresh can leave the cards on a different day from the calendar: that day's values are not for the figure.
  const current = () => !pageStatus('overview').loadFailed ||
    (shown?.timezone === page.zone && shown.end_date === (page.selectedDate ?? todayKey(page.zone)));
  const reading = (/** @type {Region} */ region) => current() ? readingOf(region, shown?.days[0]) : null;
  const lights = createHighlight({
    reading,
    onChange(state) {
      setLight(state.light);
      paintTag(state);
      const linked = state.light && !state.light.day ? state.light.region : null;
      for (const region of /** @type {Region[]} */ (Object.keys(FIELDS))) cardOf(region).toggleAttribute('data-linked', region === linked);
      trend.repaint();
    },
  });
  const trend = createTrend({ lights, hasReading: region => reading(region) !== null, onToggle: region => zones.mark(region) });
  const zones = createZones(layer, lights, (region, choice) => { lights.choose(region); trend.open(region, choice); });
  onPageStatus(() => { if (pageStatus('overview').loadFailed) lights.refresh(); });
  followCards(lights);
  /** Ends the pin from its value; that button goes, so focus returns to the region. @param {Region} region */
  function endPin(region) {
    zones.zoneOf(region).focus(); // While the pin still holds: afterwards the focus would light the region again.
    lights.pin(null);
  }
  /** Follows the mark of a view that took the figure. */
  function hold() {
    const held = 'figureHeld' in $('body-model').dataset;
    if (held === layer.hidden) return;
    layer.hidden = held;
    if (held) trend.close();
    lights.hold(held);
  }
  hold();
  const settle = () => { if (document.hidden || !document.hasFocus()) { trend.endDay(); lights.settle(); } };
  window.addEventListener('blur', settle);
  document.addEventListener('visibilitychange', settle);
  // Escape first closes the card, then ends a light or a pin.
  document.addEventListener('keydown', event => {
    if (!escapeIsFree(event)) return;
    if (trend.close()) event.preventDefault();
    else if (lights.lit) {
      const tag = closest(event, '.region-tag');
      if (tag) endPin(/** @type {Region} */ (tag.dataset.region)); else lights.pin(null);
    }
  });
  return {
    /** The dashboard the page just painted. @param {import('./state.js').DashboardData} data */
    update(data) { shown = data; lights.refresh(); trend.update(data); },
  };
}
