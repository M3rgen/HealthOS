// Theme ids and the one place that puts the chosen theme on the page.
//
// The default is Nil and lives in styles/base.css: its colours are the initial stylesheet's own
// tokens, so a page without <html data-theme> is Nil and nothing has to load. Every other theme is one
// stylesheet that the server has installed and serves at an address made from the id. The page knows
// no list: a stored id whose sheet is not there leaves Nil on the page, and stays stored. The
// first-paint script repeats the pattern, the address and /?theme=nil (public/assets/theme-boot.js, a
// classic script that cannot import; tests/frontend/theme-ids.test.mjs compares the two). Any word of
// the pattern can be an id, `constructor` too: never look one up in a plain object.

/** @typedef {string} ThemeId */
export const DEFAULT_THEME_ID = 'nil';

// The pattern of the preset ids too; sharing one constant would add about 200 B to the first load.
const THEME_ID = /^[a-z0-9][a-z0-9-]{0,47}$/;
/** Whether a value has the form of a theme id, as the server checks it. @param {unknown} value @returns {value is ThemeId} */
export const isThemeId = value => typeof value === 'string' && THEME_ID.test(value);

/**
 * /?theme=nil is the way back from a theme that makes the page unusable: as long as the address says so
 * the page is Nil, whatever is stored.
 */
export const themeSkipped = () => /[?&]theme=nil(&|$)/.test(location.search);

const SHEET = 'theme-sheet'; // The id of the <link> in use; theme-boot.js writes the same one.
let request = 0; // Counts the calls: a sheet that arrives after a later choice is dropped.
/** The look to return to while others are tried: its sheet stays in the page, switched off. @type {{theme: ThemeId | null, sheet: HTMLLinkElement | null} | null} */
let held = null;

/**
 * A new stylesheet address of a theme at every call, or null for the default, which has none. The server
 * reads no query: the number keeps the browser from answering with a copy of a sheet that the server has
 * withdrawn since. Which theme a link belongs to is in its data-theme-sheet.
 * @param {ThemeId | null} id
 */
const address = id => (id && id !== DEFAULT_THEME_ID ? `/api/themes/${id}.css?${Math.random()}` : null);

/** Takes a sheet out of use; the held one stays in the page. @param {HTMLLinkElement} sheet */
function retire(sheet) {
  if (sheet === held?.sheet) sheet.id = ''; else sheet.remove();
}

let plain = false; // Whether a step now shows the default look (plain-look.js).

/**
 * In force is the sheet of the link with the id, and none during a step in the default look. The switch is the
 * media list of the sheet itself: every engine obeys it at once and keeps the sheet, while WebKit fetches it
 * again when the `media` of its link changes. Only a sheet that is not there yet is told by its link: WebKit runs
 * the page before the one of the first-paint script has come. @param {HTMLLinkElement} link
 */
function turn(link) {
  if (link.sheet) link.sheet.media.mediaText = link.id && !plain ? 'all' : 'not all';
  else if (link.id) {
    if (plain) link.media = 'not all';
    link.addEventListener('load', arrived, { once: true });
  }
}
/** The sheet of the first-paint script is there: what was read without it is read again. */
function arrived() { settleTheme(); announce(); }

/**
 * Brings the page in line with the sheets in it. `<html data-notices>` tells the standing warnings
 * (styles/accessibility.css) what is in force: `default` without a sheet, else `light` or `dark` by the sheet's
 * color-scheme, which the server holds to the package's `light`. A theme is a stylesheet and cannot set an attribute.
 */
export function settleTheme() {
  const root = document.documentElement, style = getComputedStyle(root);
  /** @type {NodeListOf<HTMLLinkElement>} */ (document.querySelectorAll('link[data-theme-sheet]')).forEach(turn);
  root.dataset.notices = plain || !document.getElementById(SHEET) ? 'default' : style.colorScheme;
  // The browser's own bars take the page colour.
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', style.getPropertyValue('--page').trim());
}

/** Tells everything that takes colours from the theme to read them again. */
const announce = () => document.dispatchEvent(new CustomEvent('healthos:theme', { detail: { theme: plain ? DEFAULT_THEME_ID : document.documentElement.dataset.theme ?? null } }));

/** The default look while `on`, whatever theme is chosen or comes in meanwhile; only plain-look.js decides when. @param {boolean} on */
export function plainTheme(on) {
  if (plain === on) return;
  plain = on;
  settleTheme();
  if (document.getElementById(SHEET)) announce();
}

/** Makes `next` the page's theme, with its loaded `sheet` or none. @param {ThemeId | null} next @param {HTMLLinkElement | null} sheet */
function show(next, sheet) {
  const root = document.documentElement, old = document.getElementById(SHEET);
  if (old && sheet !== old) retire(/** @type {HTMLLinkElement} */ (old));
  if (sheet) sheet.id = SHEET;
  // The same theme with another sheet counts too: its first one may have failed or be another version.
  const changed = (root.dataset.theme ?? null) !== next || old !== sheet;
  if (next) root.dataset.theme = next; else delete root.dataset.theme;
  settleTheme();
  if (changed) announce();
}

/** The sheet in use, unless its file could not be fetched: it has no rules then, or without any answer the browser refuses to show them. */
function loadedSheet() {
  const link = /** @type {HTMLLinkElement | null} */ (document.getElementById(SHEET));
  try { return link?.sheet?.cssRules.length ? link : null; } catch { return null; }
}

/** Keeps the look now on the page within reach: endHold(true) needs no network to bring it back. */
export function holdTheme() {
  const theme = /** @type {ThemeId | null} */ (document.documentElement.dataset.theme ?? null), sheet = loadedSheet();
  held ??= { theme: sheet || !address(theme) ? theme : null, sheet };
}

/** Ends the hold. With `back` the held look returns at once; without it the look on the page stays. @param {boolean} back */
export function endHold(back) {
  if (!held) return;
  const { theme, sheet } = held;
  if (back) { request += 1; show(theme, sheet); } else if (sheet?.id === '') sheet.remove();
  held = null;
}

/** @type {ThemeId | undefined} */
let stale;
/** A store update waits for the end of a trial, even if the trial returns to a sheet already held.
 * @param {ThemeId | undefined} id @param {boolean} [updated] */
export function applySavedTheme(id, updated) {
  // A trial can also start while a replacement sheet is already on its way.
  if (updated) stale = id;
  if (!held) return applyTheme(id, stale === id, true);
}

/**
 * Puts a theme on the page, or the default look for anything that is no theme id. The sheet of the new theme
 * loads first, switched off by its link, which stays so; then the old sheet, the new one, `<html data-theme>` and one
 * `healthos:theme` event on `document` change together, so no mixed look is ever painted. A theme
 * without a sheet changes at once, and so does the held one (holdTheme). When a sheet cannot be loaded, the page keeps the theme it shows.
 * @param {unknown} id @param {boolean} [anew] fetches the sheet also when it is on the page: the server has another version
 * @param {boolean} [saved] an unrelated cached theme cannot stand in for a missing saved one
 * @returns {Promise<ThemeId | null>} the theme on the page once this call is done
 */
export function applyTheme(id, anew, saved) {
  const next = isThemeId(id) ? id : null;
  const root = document.documentElement, href = address(next);
  const now = () => /** @type {ThemeId | null} */ (root.dataset.theme ?? null);
  const current = held && next === held.theme ? held.sheet : loadedSheet();
  const ticket = ++request;
  if (!href || !anew && current?.dataset.themeSheet === next) {
    show(next, href ? current : null);
    return Promise.resolve(next);
  }
  return new Promise(resolve => {
    const sheet = document.createElement('link');
    sheet.rel = 'stylesheet';
    sheet.media = 'not all';
    sheet.dataset.themeSheet = /** @type {ThemeId} */ (next);
    const finish = () => {
      if (saved && ticket === request) stale = undefined;
      sheet.removeEventListener('load', loaded);
      sheet.removeEventListener('error', failed);
      resolve(now());
    };
    function loaded() {
      if (ticket === request) show(next, sheet); else sheet.remove();
      finish();
    }
    function failed() {
      sheet.remove();
      // A trial or a failed update can keep a working sheet. A different saved theme falls back to Nil.
      if (ticket === request && address(now()) && (!current || saved && now() !== next)) show(null, null);
      finish();
    }
    sheet.addEventListener('load', loaded);
    sheet.addEventListener('error', failed);
    sheet.href = href;
    document.head.append(sheet);
  });
}

/** The theme on the page when the server has it no longer: its sheet goes with it, so nothing can switch it on again. */
export function dropTheme() {
  request += 1;
  show(null, null);
}
