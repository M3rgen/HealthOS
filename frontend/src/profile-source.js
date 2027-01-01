// Where a profile value comes from and how fresh it is, read from the API's own fields. The API
// says `origin` itself; an answer without it (an older server) is read from the source's name:
// "Manuel" (typed in), "Örnek veri" (sample data) and the device or provider names ("Google",
// "Apple Sağlık", ...) from LABELS in app/services/identities/source_precedence.py.
import { dateKey } from './dates.js';

// The sample label is matched as data, with an escape, so no Turkish interface text sits here.
const MANUAL = 'Manuel';
const SAMPLE = '\u00d6rnek veri';

/** @typedef {'manual' | 'device' | 'sample'} Origin */
/** @type {ReadonlyArray<string | undefined>} */
const ORIGINS = ['manual', 'device', 'sample'];

/**
 * Without a known `origin`, everything the profile can name besides the two above is a device or provider (Google, Apple
 * Saglik, ...), so it counts as a device.
 * @param {{source?: string, origin?: string}} item
 * @returns {Origin | null} null when the API names no source at all
 */
export function originOf({ source, origin }) {
  if (ORIGINS.includes(origin)) return /** @type {Origin} */ (origin);
  if (!source) return null;
  if (source === MANUAL) return 'manual';
  return source === SAMPLE ? 'sample' : 'device';
}

/**
 * @param {{measured_at: string, source?: string, origin?: string} | undefined} item one profile value
 * @param {string} shown the shown civil day (yyyy-mm-dd, the API's end_date)
 * @param {string} zone IANA time zone the civil day is read in
 * @returns {{kind: 'none' | 'today' | 'carried', origin: Origin | null}}
 */
export function profileSource(item, shown, zone) {
  if (!item) return { kind: 'none', origin: null };
  const kind = dateKey(item.measured_at, zone) === shown ? 'today' : 'carried';
  return { kind, origin: originOf(item) };
}
