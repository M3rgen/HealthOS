// The themes the gallery offers: Nil, which is part of the page, and whatever the server has installed,
// with the names, one-line styles and swatches of the server's list. Loaded with the gallery.
import { request } from './api.js';
import { language } from './i18n/index.js';
import { nilText } from './i18n/themes.js';
import { DEFAULT_THEME_ID, isThemeId } from './theme-ids.js';

/** A theme as the gallery shows it, in the interface's language. @typedef {{id: string, name: string, style: string, swatches: string[]}} Theme */

/** Nil starts from number 330 of the Sanzo Wada combinations. Swatches: ground, accent, second accent. @type {Theme} */
export const NIL = { id: DEFAULT_THEME_ID, name: nilText.name[language], style: nilText.style[language], swatches: ['#285654', '#9bdada', '#c1c494'] };

/**
 * One entry of the server's list. The gallery is also the way out of a theme, so nothing in the list may
 * stop it: an entry without an id is left out, and one without a name goes by its id.
 * @param {unknown} entry @returns {Theme[]}
 */
function readTheme(entry) {
  const { id, name, style, swatches } = /** @type {Record<string, any>} */ (entry ?? {});
  if (!isThemeId(id) || id === DEFAULT_THEME_ID) return [];
  /** @param {any} words @param {string} otherwise */
  const text = (words, otherwise) => { const own = words?.[language]; return typeof own === 'string' && own.trim() ? own : otherwise; };
  return [{ id, name: text(name, id), style: text(style, ''), swatches: Array.isArray(swatches) ? swatches.filter(colour => typeof colour === 'string') : [] }];
}

/** The gallery's themes, Nil alone until the server has answered. `state`: that of the server's list, read last. */
export function createThemeList() {
  const list = {
    themes: [NIL],
    /** @type {'loading' | 'ready' | 'failed'} */
    state: 'loading',
    /** @param {string} id */
    find: id => list.themes.find(theme => theme.id === id),
    /** A theme that is not installed has only its id. @param {string} id */
    name: id => list.find(id)?.name ?? id,
    /** Asks the server; without a list in the answer the themes it named before stay. */
    async refresh() {
      try {
        const { themes } = /** @type {{themes: unknown[]}} */ (await request('/api/themes'));
        const read = new Map([NIL, ...themes.flatMap(readTheme)].map(theme => [theme.id, theme])); // Each id once.
        list.themes = [...read.values()];
        list.state = 'ready';
      } catch { list.state = 'failed'; }
    },
  };
  return list;
}
