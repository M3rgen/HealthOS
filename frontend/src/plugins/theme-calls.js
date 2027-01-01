// The theme routes (docs/reference/api.md): the only place that calls them.
import { send } from '../api.js';

/** @typedef {import('./management').ThemeProblem} ThemeProblem */
/** @typedef {import('./management').ListedTheme} ListedTheme */

/** The server's list is read from the registry during the call, so it may take a while. */
const TIMEOUT_MS = 90_000;

/** An answered refusal. A call without an answer fails with api.js's ApiError instead. */
export class ThemeRefusal extends Error {
  /** @param {number} status @param {unknown} detail a code, or for a broken rule the whole problem */
  constructor(status, detail) {
    const known = typeof detail === 'object' && detail && 'code' in detail;
    /** @type {ThemeProblem} */
    const problem = known ? /** @type {ThemeProblem} */ (detail)
      : { code: typeof detail === 'string' ? detail : '', rule: null, message: null, line: null, field: null, about: null, allowed: null, refusals: [] };
    super(problem.code);
    // Too many requests, and what the server finds wrong with where a request comes from, are told in words, not in a code.
    const said = status === 429 ? 'theme_list_busy' : status === 403 && !problem.code.startsWith('plugin_') ? 'plugin_same_origin_required' : '';
    this.problem = said ? { ...problem, code: said } : problem;
  }
}

/** Reading ends with the tab. A change does not: the server makes it all the same, and the page has to hear of it. @param {AbortSignal} signal */
export function themeCalls(signal) {
  /** @param {string} path @param {string} [method] @param {unknown} [body] */
  async function call(path, method = 'GET', body) {
    /** @type {Record<string, string>} */
    const headers = { Accept: 'application/json' };
    if (method !== 'GET') headers['X-HealthOS-Request'] = '1';
    if (body) headers['Content-Type'] = 'application/json';
    const ends = method === 'PUT' || method === 'DELETE' ? undefined : signal;
    const response = await send('/api/themes' + path, { method, headers, body: body ? JSON.stringify(body) : undefined, signal: ends }, TIMEOUT_MS);
    const answer = await response.json().catch(() => null);
    if (response.ok && answer) return answer;
    throw new ThemeRefusal(response.status, answer?.detail);
  }
  return {
    /** @returns {Promise<{themes: import('./management').ThemeInfo[]}>} */
    installed: () => call(''),
    /** @returns {Promise<{themes: ListedTheme[]}>} */
    offered: () => call('/store', 'POST'),
    /** The digest ties the click to the entry that was shown; `downgrade` lets it replace a newer version.
     * @param {ListedTheme} theme @param {boolean} downgrade @returns {Promise<import('./management').ThemeInfo>} */
    install: ({ id, sha256 }, downgrade) => call('/' + encodeURIComponent(id), 'PUT', downgrade ? { sha256, downgrade } : { sha256 }),
    /** @param {string} id */
    remove: id => call('/' + encodeURIComponent(id), 'DELETE'),
  };
}

