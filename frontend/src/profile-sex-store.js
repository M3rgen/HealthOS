// The profile's sex, shared by every device through /api/profile: 'male', 'female' or null (not
// set). localStorage keeps this browser's copy so the first paint, and the body figure, never
// wait for the server. The server's answer wins whenever it is reachable, except over a change
// made here that has not reached it yet (marked pending, sent again by the next sync). Nothing is
// ever sent that the person did not choose: a server with no answer keeps having none.
import { request } from './api.js';
import { stored } from './local-store.js';

const REMOTE_URL = '/api/profile';
const KEY = 'healthos.profile.sex';
const PENDING_KEY = 'healthos.profile.pending';

/** @typedef {'male' | 'female'} Sex */
/** @typedef {'saving' | 'saved' | 'offline'} SaveStatus */

/** Only the two answers; anything else (unset, garbage, an older shape) is not set. @param {unknown} value @returns {Sex | null} */
export const cleanSex = value => (value === 'male' || value === 'female' ? value : null);

/** The figure the body viewer shows for a profile: female only when answered so, else male. @param {Sex | null} sex @returns {Sex} */
export const figureFor = sex => (sex === 'female' ? 'female' : 'male');

/**
 * read() → this browser's copy, at once. write(sex) keeps it here and sends it.
 * sync() → the server's answer (null is "not set"), or undefined when the server is unreachable
 * or a pending change of this browser was sent instead.
 * onStatus reports each send; `announced` is true only for a change just made here.
 * @param {{url?: string, onStatus?: (status: SaveStatus, announced: boolean) => void}} [options]
 */
export function createProfileSex({ url = REMOTE_URL, onStatus = () => {} } = {}) {
  const read = () => cleanSex(stored(KEY));
  /** @param {Sex | null} sex */
  const keep = sex => stored(KEY, sex);
  /** Reads the mark without a value, writes it with one. @param {boolean} [value] */
  const pending = value => (value === undefined ? stored(PENDING_KEY) === '1' : stored(PENDING_KEY, value ? '1' : null));

  /** @type {object | null} */
  let latest = null;
  /** @type {Promise<void>} */
  let queue = Promise.resolve();
  /** One request at a time, newest last; a write superseded while it waited is skipped. @param {Sex | null} sex @param {boolean} announced */
  function send(sex, announced) {
    const token = {};
    latest = token;
    pending(true);
    queue = queue.then(async () => {
      if (latest !== token) return;
      onStatus('saving', announced);
      try {
        await request(url, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json', 'X-HealthOS-Request': '1' },
          body: JSON.stringify({ sex }),
        });
        if (latest === token) {
          pending(false);
          onStatus('saved', announced);
        }
      } catch {
        onStatus('offline', announced); // Stays pending; this browser's copy still applies.
      }
    });
    return queue;
  }

  return {
    read,
    /** @param {Sex | null} sex */
    write(sex) {
      const clean = cleanSex(sex);
      keep(clean);
      return send(clean, true);
    },
    /** @returns {Promise<Sex | null | undefined>} */
    async sync() {
      /** @type {import('./api-types').StoredProfile} */
      let remote;
      try {
        remote = await request(url);
      } catch {
        return undefined;
      }
      if (pending()) { // Read after the request: a change made meanwhile wins.
        await send(read(), false);
        return undefined;
      }
      const sex = cleanSex(remote?.sex);
      keep(sex);
      return sex;
    },
  };
}
