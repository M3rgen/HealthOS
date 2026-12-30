// Display preferences (time zone choice, figure animation), shared by every device
// through /api/settings/display. localStorage keeps the offline copy under the keys the
// dashboard used before, so the first paint never waits for the server. The server replaces the
// whole record, so every send is a merge: a change is marked unsent, the server's record is read,
// and it goes back with only the unsent fields replaced. Without an answer the marks wait for the
// next sync: main.js asks at page load and every minute while the page is visible, and a change or
// the connection's return (display-settings.js) asks at once. The copy and the marks are read from
// storage each time they are used, so what another tab chose counts here too.
import { request } from './api.js';
import { migrateLegacyKeys } from './legacy-names.js';
import { stored } from './local-store.js';

const SCHEMA_VERSION = 1;
const REMOTE_URL = '/api/settings/display';
const KEYS = { timezone: 'healthos.timezone.v2', motion: 'healthos.motion' };
const DEFAULTS = { timezone: 'auto', motion: true };
const FIELDS = /** @type {(keyof DisplayChoice)[]} */ (['timezone', 'motion']);
// Same rule as TimeZoneChoice in app/api/settings.py; Intl then decides if the zone exists.
const ZONE = /^(auto|[A-Za-z][A-Za-z0-9_+-]*(\/[A-Za-z0-9_+-]+){0,2})$/;

/** @typedef {{timezone?: string, motion?: boolean}} DisplayChoice */

/**
 * The figure animation preference: on until the owner turns it off. The server keeps `motion` null
 * until it is set and this browser keeps no copy then, so the default is decided here, in the
 * browser. The OS's reduced-motion setting still gives a still figure (body-loader.js).
 * @param {boolean | undefined} value
 */
export const figureAnimation = value => value ?? DEFAULTS.motion;
/** @typedef {'saving' | 'saved' | 'offline'} SaveStatus */

/**
 * Keeps only preferences this version understands: {timezone?, motion?}.
 * @param {{timezone?: unknown, motion?: unknown} | null | undefined} value unvalidated: stored in the browser or sent by the server
 * @param {(zone: string) => boolean} validZone
 * @returns {DisplayChoice}
 */
export function cleanPreferences(value, validZone) {
  /** @type {DisplayChoice} */
  const out = {};
  const zone = value?.timezone;
  if (typeof zone === 'string' && zone.length <= 64 && ZONE.test(zone) && (zone === 'auto' || validZone(zone)))
    out.timezone = zone;
  if (typeof value?.motion === 'boolean') out.motion = value.motion;
  return out;
}

/**
 * This browser's copy of the preferences and which of its fields the server has not received.
 * @param {(zone: string) => boolean} validZone @param {string} pendingKey
 */
function createLocalCopy(validZone, pendingKey) {
  /** @returns {DisplayChoice} */
  function read() {
    const motion = stored(KEYS.motion);
    return cleanPreferences(
      { timezone: stored(KEYS.timezone), motion: motion === null ? undefined : motion === 'true' },
      validZone,
    );
  }
  /** The stored mark names the unsent fields. @param {string[]} fields */
  const mark = fields => stored(pendingKey, fields.join() || null);
  /**
   * An older client marked every failed write '1', whichever field was chosen: a value other than
   * the default was chosen by someone, a default may not have been and is not sent.
   * @returns {(keyof DisplayChoice)[]}
   */
  function unsent() {
    const value = stored(pendingKey), copy = read();
    const fields = FIELDS.filter(field => field in copy &&
      (value === '1' ? copy[field] !== DEFAULTS[field] : value?.split(',').includes(field)));
    if (value !== null && value !== fields.join()) mark(fields); // Settled now: the values may change later.
    return fields;
  }
  /** @param {DisplayChoice} values @param {(keyof DisplayChoice)[]} fields */
  const keep = (values, fields) => fields.forEach(field => stored(KEYS[field], values[field]?.toString() ?? null));
  return {
    read,
    keep,
    unsent,
    /** Stores a change and adds its fields to the unsent ones. @param {DisplayChoice} change */
    choose(change) {
      const fields = FIELDS.filter(field => field in change);
      mark([...new Set([...unsent(), ...fields])]);
      keep(change, fields);
    },
    /**
     * The server holds these values. A field whose copy differs by now is unsent, marked or not:
     * another tab may have saved it before this send replaced the record.
     * @param {DisplayChoice} sent
     */
    markSent(sent) {
      const copy = read();
      mark(FIELDS.filter(field => field in copy && copy[field] !== sent[field]));
    },
  };
}

/** The server's record, or null when it is unreachable or in a schema this version does not know. @param {string} url */
async function fetchRecord(url) {
  try {
    /** @type {import('./api-types').StoredPreferences} */
    const answer = await request(url);
    return answer?.schema_version === SCHEMA_VERSION ? answer : null;
  } catch {
    return null;
  }
}

/**
 * read() → this browser's copy, at once. write(change) stores the changed fields here at once and
 * then does what sync() does: asks for the server's record, takes its values for every field that
 * is not unsent here and, when one is, sends the result. One request runs at a time.
 * Both → the preferences to show, or null when there is nothing to take: the server is
 * unreachable, or had nothing stored and receives this browser's copy.
 * onStatus('saving' | 'saved' | 'offline') reports each send, and 'saved' whenever an answer finds
 * nothing left to send (another tab may have sent it).
 */
/** @param {{validZone: (zone: string) => boolean, url?: string, pendingKey?: string, onStatus?: (status: SaveStatus) => void}} options */
export function createDisplayPreferences({
  validZone,
  url = REMOTE_URL,
  pendingKey = 'healthos.display.pending',
  onStatus = () => {},
}) {
  migrateLegacyKeys(); // Before the first read: keys kept under the old product name.
  const local = createLocalCopy(validZone, pendingKey);
  let reached = false;
  /** @type {Promise<DisplayChoice | null> | null} */
  let asking = null;
  /** @type {Promise<void> | null} */
  let sending = null;

  /** @param {DisplayChoice} preferences */
  async function send(preferences) {
    onStatus('saving');
    try {
      await request(url, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', 'X-HealthOS-Request': '1' },
        body: JSON.stringify({ schema_version: SCHEMA_VERSION, preferences }),
      });
      local.markSent(preferences);
      sending = null;
      if (local.unsent().length) void sync(); // Changed since: send that too.
      else onStatus('saved');
    } catch {
      sending = null;
      onStatus('offline'); // Offline or rejected: stays unsent; the local copy still applies.
    }
  }
  /** @returns {Promise<DisplayChoice | null>} */
  async function ask() {
    if (sending) await sending;
    const before = local.read(), waiting = local.unsent();
    const answer = await fetchRecord(url);
    reached = answer !== null;
    if (!answer) return null;
    const copy = local.read(); // Read after the request: a change made meanwhile, in any tab, wins.
    if (!answer.updated_at) local.choose(copy);
    const unsent = local.unsent();
    const taken = FIELDS.filter(field => !unsent.includes(field));
    // Another tab saved a choice or took an answer meanwhile: this answer may be the older one.
    if (taken.some(field => waiting.includes(field) || copy[field] !== before[field])) return ask();
    local.keep(cleanPreferences(answer.preferences, validZone), taken);
    const merged = local.read();
    if (unsent.length) sending = send(merged); // Not awaited: the server's other values apply now.
    else onStatus('saved');
    return answer.updated_at ? merged : null;
  }
  const sync = () => (asking ??= ask().finally(() => { asking = null; }));
  return {
    read: local.read,
    /** @param {DisplayChoice} change only the fields chosen now @returns {Promise<DisplayChoice | null>} as sync() */
    async write(change) {
      local.choose(cleanPreferences(change, validZone));
      onStatus('saving');
      const preferences = await sync();
      if (!reached) onStatus(local.unsent().length ? 'offline' : 'saved');
      return preferences;
    },
    sync,
  };
}
