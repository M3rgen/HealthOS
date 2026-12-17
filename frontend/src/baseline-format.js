/** @typedef {import('./api-types').BaselineRow} BaselineRow */
/** @typedef {import('./api-types').DashboardBaseline} DashboardBaseline */
/** @typedef {typeof import('./i18n/baseline.js').tr} Strings */
/** @typedef {keyof Strings['metrics']} Metric */
/** @typedef {{value: (metric: Metric, v: number | null) => string, number: (v: number, digits?: number) => string}} Format */
/** @typedef {{kind: 'row', row: BaselineRow, match: boolean, count: number} | {kind: 'none' | 'several', match: false, count: number}} Choice */
/** @typedef {{value: number | null, label: string}} Card */

/** @satisfies {Record<string, Metric>} */
export const CARD_METRICS = { steps: 'steps', sleep: 'sleep_seconds', heart: 'resting_bpm' };
/** @satisfies {Record<keyof typeof CARD_METRICS, Metric[]>} */
export const DIALOG_METRICS = {
  steps: ['steps'],
  sleep: ['sleep_seconds'],
  heart: ['resting_bpm', 'hrv_ms', 'spo2'],
};

/** @param {BaselineRow[]} rows @param {Metric} metric @param {number | null} cardValue @param {number | null} [index] @returns {Choice} */
export function pick(rows, metric, cardValue, index) {
  if (index !== undefined) {
    const row = index === null ? undefined : rows[index];
    return row && row.metric === metric && row.value === cardValue
      ? { kind: 'row', row, match: true, count: 1 }
      : { kind: 'none', match: false, count: 0 };
  }
  const candidates = rows.filter(row => row.metric === metric);
  const count = candidates.length;
  const matching = cardValue == null ? undefined : candidates.find(row => row.value === cardValue);
  if (matching) return { kind: 'row', row: matching, match: true, count };
  if (count === 1) return { kind: 'row', row: candidates[0], match: false, count };
  return { kind: count ? 'several' : 'none', match: false, count };
}

/** @param {DashboardBaseline} answer @param {Choice} choice @param {Format} fmt @param {Strings} text */
export function cardText(answer, choice, fmt, text) {
  if (answer.state === 'refused') return text.cardUnavailable;
  if (choice.kind !== 'row') return choice.kind === 'none' ? text.cardNoRecord : text.cardSeveral;
  const { row, match } = choice;
  if (row.state === 'insufficient') return text.cardInsufficient(row.support_days, answer.required_days);
  if (row.state === 'unavailable') return text.cardUnavailable;
  const { p10, p90 } = row.statistics;
  const band = text.cardBand(fmt.value(row.metric, p10), fmt.value(row.metric, p90));
  return match && row.eligible && row.percentile != null
    ? `${band} · ${text.cardPercentile(fmt.number(row.percentile))}`
    : band;
}

/** @typedef {{kind: 'meter', lo: number, hi: number, at: number | null} | {kind: 'count', have: number, need: number} | {kind: 'none'}} Mark */

/** @type {Mark} */
const NO_MARK = { kind: 'none' };

/**
 * Where the p10–p90 band (and the marked value) sit on a ruler from the comparison days' minimum
 * to their maximum, in percent from the bottom. Null when there is no real spread to draw.
 * @param {BaselineRow} row @param {boolean} withMarker
 * @returns {{lo: number, hi: number, at: number | null} | null}
 */
export function meterGeometry(row, withMarker) {
  const { p10, p90, minimum, maximum } = row.statistics;
  if (p10 == null || p90 == null || minimum == null || maximum == null || p90 === p10) return null;
  const value = withMarker ? row.value : null;
  const [low, high] = value == null ? [minimum, maximum] : [Math.min(minimum, value), Math.max(maximum, value)];
  if (high <= low) return null;
  const pct = (/** @type {number} */ v) => Math.min(100, Math.max(0, Math.round((v - low) / (high - low) * 1000) / 10));
  return { lo: pct(p10), hi: pct(p90), at: value == null ? null : pct(value) };
}

/**
 * The small mark beside a card's number. It only places numbers the answer already holds; the
 * value is marked under the same rule as the card text's percentile (an eligible, matching value).
 * Today (partial day) and a value from another provider get the band without a marker, and rows
 * that are not a single available band get no mark at all (the description and dialog explain).
 * @param {DashboardBaseline} answer @param {Choice} choice @returns {Mark}
 */
export function cardMark(answer, choice) {
  if (answer.state === 'refused' || choice.kind !== 'row') return NO_MARK;
  const { row, match } = choice;
  if (row.state === 'insufficient') return { kind: 'count', have: row.support_days, need: answer.required_days };
  if (row.state !== 'available') return NO_MARK;
  const meter = meterGeometry(row, match && row.eligible && row.percentile != null);
  return meter ? { kind: 'meter', ...meter } : NO_MARK;
}

/** @param {BaselineRow} row @param {DashboardBaseline} answer @param {Format} fmt @param {Strings} text */
function detailBand(row, answer, fmt, text) {
  if (row.state === 'insufficient') return text.insufficient(row.support_days, answer.required_days, answer.lookback_days);
  if (row.state === 'unavailable') return text.unavailable;
  const { p10, p90, median } = row.statistics;
  return text.band(fmt.value(row.metric, p10), fmt.value(row.metric, p90), fmt.value(row.metric, median));
}

/** @param {BaselineRow} row @param {Format} fmt @param {Strings} text */
function detailDeviation(row, fmt, text) {
  if (row.state === 'available' && row.eligible && row.percentile != null) {
    const lines = [text.deviation(fmt.value(row.metric, row.value), fmt.number(row.percentile))];
    if (row.robust_z != null) {
      const z = fmt.number(row.robust_z, 1);
      lines.push(text.robustZ(row.robust_z > 0 ? `+${z}` : z));
    }
    return lines;
  }
  const reasons = row.reason_codes
    .filter(code => Object.hasOwn(text.reasons, code))
    .map(code => text.reasons[/** @type {keyof Strings['reasons']} */ (code)]);
  return [text.notEligible(reasons.join(', ') || text.reasons.other)];
}

/** @param {DashboardBaseline} answer @param {Choice} choice @param {Card} card @param {Format} fmt @param {Strings} text */
export function detailLines(answer, choice, card, fmt, text) {
  if (answer.state === 'refused') return [text.refused(answer.refusal ?? '')];
  if (choice.kind !== 'row') return [choice.kind === 'none' ? text.noRecord : text.several(choice.count)];
  const { row, match } = choice;
  const lines = [detailBand(row, answer, fmt, text)];
  if (!match && card.value != null) {
    lines.push(text.otherSource(fmt.value(row.metric, card.value), card.label, fmt.value(row.metric, row.value)));
  }
  lines.push(...detailDeviation(row, fmt, text), text.method(answer.lookback_days, row.support_days, answer.method));
  if (card.label) lines.push(text.cardSource(card.label));
  return lines;
}
