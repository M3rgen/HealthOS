import { fullDateTime, zonedInputValue } from './dates.js';

/** @typedef {typeof import('./i18n/context-journal.js').tr} JournalText */
/** @typedef {keyof JournalText['kinds']} Kind */
/** @typedef {'value' | 'absent' | 'unknown'} Answer */
/** @typedef {'exact' | 'approximate'} Precision */
/** @typedef {{id: string, kind: 'medication', name: string}} JournalLabel */
/**
 * @typedef {{
 *   kind: Kind, answer: Answer, zone: string, at?: Date | string, start?: Date | string, end?: Date | string,
 *   score?: number, labelId?: string, precision?: Precision
 * }} Statement
 */
/**
 * @typedef {{
 *   id: string, kind: Kind, answer: Answer, timezone: string,
 *   event_at: string | null, window_start: string | null, window_end: string | null,
 *   score: number | null, precision: Precision | null, label_id: string | null,
 *   label?: string
 * }} JournalEntry
 */

const HOUR_MS = 60 * 60 * 1000;

export function newId() {
  // getRandomValues is available on the private LAN even without a secure browser context.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
}

/** @param {Statement} statement */
export function statementBody({ kind, answer, at, start, end, score, labelId, precision, zone }) {
  const identity = { id: newId(), kind, answer, timezone: zone };
  if (answer !== 'value') return { ...identity, ...windowBody(start, end) };
  if (kind === 'feeling_ill') return { ...identity, ...windowBody(start, end), precision };
  return {
    ...identity,
    event_at: timestamp(at),
    precision,
    ...(kind === 'restedness' ? { score } : {}),
    ...(kind === 'medication' && labelId ? { label_id: labelId } : {}),
  };
}

/** @param {Date | string} [at] */
function timestamp(at) {
  // An API timestamp can retain fractional seconds finer than a JavaScript Date.
  return at instanceof Date ? at.toISOString() : at;
}

/** @param {Date | string} [start] @param {Date | string} [end] */
function windowBody(start, end) {
  return { window_start: timestamp(start), window_end: timestamp(end) };
}

/** @param {string} value @param {string} zone */
export function wallCandidates(value, zone) {
  const wall = Date.parse(`${value}Z`);
  if (!Number.isFinite(wall)) return [];
  const offsets = [-1, 0, 1].map(day => {
    const sample = wall + day * 24 * HOUR_MS;
    return Date.parse(`${zonedInputValue(sample, zone)}Z`) - sample;
  });
  return [...new Set(offsets)].map(offset => wall - offset)
    .filter(candidate => zonedInputValue(candidate, zone) === value)
    .sort((a, b) => a - b).map(candidate => new Date(candidate));
}

/** @param {Date} now @param {number} hours */
export function windowFor(now, hours) {
  return { start: new Date(now.getTime() - hours * HOUR_MS), end: now };
}

/** @param {JournalEntry} entry @param {JournalText} text @param {string} zone */
export function entryLine(entry, text, zone) {
  const local = (/** @type {string} */ at) => fullDateTime(at, entry.timezone);
  const moment = entry.event_at && local(entry.event_at);
  const start = entry.window_start && local(entry.window_start);
  const end = entry.window_end && local(entry.window_end);
  const when = moment || (end ? `${start} – ${end}` : text.answers.open(start ?? ''));
  const detail = text.answers[entry.answer](when);
  return [
    text.kinds[entry.kind], detail, entry.score == null ? '' : `${entry.score}/5`, entry.label,
    entry.timezone === zone ? '' : entry.timezone,
  ].filter(Boolean).join(' · ');
}
