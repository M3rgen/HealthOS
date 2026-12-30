// The trend card's chart: a line per period with its axis, drawn at the plot's real pixel size.
// A day without a value leaves a gap. The nodes are built with the DOM, so no text is ever markup.
import { civilShort } from './dates.js';
import { num } from './format.js';
import { t } from './i18n/index.js';

/** @typedef {import('./atlas-light.js').Region} Metric */
/** @typedef {[x: number, y: number]} Point */
/**
 * @typedef {{metric: Metric, dates: string[], values: (number | null)[], previous: (number | null)[],
 *   color: string, cursor: number | null}} Trend
 */

const HOUR = 3600;
const STEPS = {
  steps: [1, 2, 5, 10, 20, 50, 100, 200, 250, 500, 1000, 1500, 2000, 2500, 3000, 4000, 5000, 7500, 10000, 15000, 20000, 25000, 50000, 100000],
  sleep: [HOUR / 2, HOUR, 2 * HOUR, 3 * HOUR, 4 * HOUR, 6 * HOUR, 12 * HOUR],
  heart: [1, 2, 3, 4, 5, 10, 15, 20, 25, 50, 100],
};

/**
 * Round axis values around the data: steps start at zero, the others near their lowest value.
 * @param {Metric} metric @param {number[]} values @param {number} count intervals @returns {number[]}
 */
export function axisTicks(metric, values, count) {
  const high = Math.max(...values, 1), low = metric === 'steps' ? 0 : Math.min(...values, high);
  const at = (/** @type {number} */ step) => Array.from({ length: count + 1 }, (_, i) => Math.floor(low / step) * step + i * step);
  const fit = STEPS[metric].find(step => at(step)[count] >= high && (metric === 'steps' || at(step)[count] > low));
  return at(fit ?? Math.ceil(high / count));
}

/** Runs of neighbouring days that have a value, as chart points. @param {(number | null)[]} values @param {(i: number, v: number) => Point} point */
export function runs(values, point) {
  /** @type {Point[][]} */
  const out = [];
  values.forEach((value, i) => {
    if (value === null) return;
    if (i === 0 || values[i - 1] === null) out.push([]);
    out[out.length - 1].push(point(i, value));
  });
  return out;
}

/** The curve's slope at a point: flat at a turn, so the line never passes a value. @param {Point[]} run @param {number} i */
function slope(run, i) {
  const before = i > 0 ? run[i][1] - run[i - 1][1] : null, after = i < run.length - 1 ? run[i + 1][1] - run[i][1] : null;
  if (before === null || after === null) return before ?? after ?? 0;
  return before * after > 0 ? 2 * before * after / (before + after) : 0;
}

/** A smooth path through evenly spaced points; a single point is a dot. @param {Point[]} run */
export function curve(run) {
  let path = `M${run[0][0]} ${run[0][1]}`;
  if (run.length === 1) return `${path}h0`;
  for (let i = 1; i < run.length; i++) {
    const [x, y] = run[i - 1], [u, v] = run[i], reach = (u - x) * .365;
    path += `C${x + reach} ${y + slope(run, i - 1) * .365} ${u - reach} ${v - slope(run, i) * .365} ${u} ${v}`;
  }
  return path;
}

/** @param {string} name @param {Record<string, string | number>} attributes @param {(Node | string)[]} children */
function svg(name, attributes, ...children) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, String(value));
  node.append(...children);
  return node;
}

/** @param {Metric} metric @param {number} value */
const tickLabel = (metric, value) => (metric === 'sleep' ? t.metricHistory.hoursAxis(num(value / HOUR, 1)) : num(value));

/**
 * Axis values and the drawing area for a plot of `width` × `height` px with a text size of `em` px.
 * @param {Trend} trend @param {{width: number, height: number, em: number}} box
 */
function frame({ metric, dates, values, previous }, { width, height, em }) {
  const all = [...values, ...previous].filter(value => value !== null);
  const ticks = axisTicks(metric, all, height > em * 12 ? 4 : height > em * 7 ? 2 : 1);
  const left = Math.max(...ticks.map(value => tickLabel(metric, value).length)) * em * .6 + em, right = width - em;
  const top = em * .85, bottom = height - em * 2;
  const x = (/** @type {number} */ i) => left + (right - left) * i / (dates.length - 1);
  const y = (/** @type {number} */ v) => bottom - (v - ticks[0]) / (ticks[ticks.length - 1] - ticks[0]) * (bottom - top);
  return { ticks, left, right, top, bottom, x, y };
}

/** Day labels that fit side by side, always with the first and the last. @param {number} total @param {number} width @param {number} em */
function dayTicks(total, width, em) {
  const count = Math.max(2, Math.min(total, 7, Math.floor(width / (em * 5))));
  return Array.from({ length: count }, (_, i) => Math.round(i * (total - 1) / (count - 1)));
}

const LINE = { fill: 'none', 'stroke-linecap': 'round', 'stroke-linejoin': 'round' };

/** The two periods' lines; the shown one with a soft area under it. @param {Trend} trend @param {ReturnType<typeof frame>} area */
function lines({ values, previous, color }, { x, y, bottom }) {
  const at = (/** @type {number} */ i, /** @type {number} */ v) => /** @type {Point} */ ([x(i), y(v)]);
  const before = runs(previous, at).map(run =>
    svg('path', { ...LINE, class: 'trend-previous', d: curve(run), stroke: 'var(--muted)', 'stroke-width': 1.6, 'stroke-dasharray': '5 6' }));
  const shown = runs(values, at).flatMap(run => [
    ...(run.length > 1 ? [svg('path', { d: `${curve(run)}V${bottom}H${run[0][0]}Z`, fill: color, opacity: .14 })] : []),
    svg('path', { ...LINE, class: 'trend-line', d: curve(run), stroke: color, 'stroke-width': run.length > 1 ? 2.6 : 6 }),
  ]);
  return [...before, ...shown];
}

/** The inspected day's upright and, with a value, its point. @param {Trend} trend @param {ReturnType<typeof frame>} area */
function marker({ values, cursor, color }, { x, y, top, bottom }) {
  if (cursor === null) return { point: { x: 0, y: 0 }, nodes: [] };
  const value = values[cursor], point = { x: x(cursor), y: value === null ? top : y(value) };
  const upright = svg('path', { d: `M${point.x} ${point.y}V${bottom}`, stroke: color, opacity: .65, 'stroke-dasharray': '4 4' });
  if (value === null) return { point, nodes: [upright] };
  return { point, nodes: [upright, svg('circle', { cx: point.x, cy: point.y, r: 5, fill: 'var(--surface)', stroke: color, 'stroke-width': 2.5 })] };
}

/** Axis lines with their values, and the day labels. @param {Trend} trend @param {ReturnType<typeof frame>} area @param {{width: number, height: number, em: number}} box */
function axes({ metric, dates }, { ticks, left, right, x, y }, { width, height, em }) {
  const levels = ticks.flatMap(value => [
    svg('path', { d: `M${left} ${y(value)}H${right}`, stroke: 'var(--line)', 'stroke-dasharray': '3 5' }),
    svg('text', { x: left - em / 2, y: y(value) + em * .35, 'text-anchor': 'end' }, tickLabel(metric, value)),
  ]);
  const days = dayTicks(dates.length, right - left, em);
  return [...levels, ...days.map((day, i) => {
    const end = i === days.length - 1;
    return svg('text', { x: end ? width - em * .4 : x(day), y: height - em * .6, 'text-anchor': end ? 'end' : i ? 'middle' : 'start' }, civilShort(dates[day]));
  })];
}

/**
 * Draws the trend into `plot` and returns where its days are. @param {HTMLElement} plot @param {Trend} trend
 * @returns {{dayAt: (clientX: number) => number, point: {x: number, y: number}}} `point`: the cursor's place in the plot
 */
export function drawTrend(plot, trend) {
  const box = { width: plot.clientWidth, height: plot.clientHeight, em: parseFloat(getComputedStyle(plot).fontSize) };
  const area = frame(trend, box), last = trend.dates.length - 1, { point, nodes } = marker(trend, area);
  plot.querySelector('svg')?.remove();
  plot.prepend(svg('svg', { width: box.width, height: box.height, 'aria-hidden': 'true' }, ...axes(trend, area, box), ...lines(trend, area), ...nodes));
  return {
    point,
    dayAt(clientX) {
      const i = Math.round((clientX - plot.getBoundingClientRect().left - area.left) / (area.right - area.left) * last);
      return Math.max(0, Math.min(last, i));
    },
  };
}
