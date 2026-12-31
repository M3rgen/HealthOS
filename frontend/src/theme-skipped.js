// The page on /?theme=nil while another theme is stored: it says so and offers the gallery. Loaded only
// then, or with the gallery. Whether the address leaves the theme out is themeSkipped() in theme-ids.js.
import './api.js'; // Loaded long before. With it every on-demand file that needs theme-ids.js needs api.js too, so the two share one chunk: about 190 B less at the first load.
import { words } from './i18n/theme-skipped.js';
import { DEFAULT_THEME_ID, themeSkipped } from './theme-ids.js';

const SOURCE = 'theme';
let told = false;

/**
 * Says once that the stored theme is left out; the notice stays until it is closed. With Nil stored there is nothing to say.
 * @param {string | undefined} saved @param {import('./dashboard-data.js').Notify} notice
 * @param {(event: {currentTarget: EventTarget | null}) => unknown} choose opens the gallery
 */
export function tellSkipped(saved, notice, choose) {
  if (told || !themeSkipped() || (saved ?? DEFAULT_THEME_ID) === DEFAULT_THEME_ID) return; // A theme may have been saved while this file was on its way.
  told = true;
  notice(words.text, false, SOURCE, '', { label: words.choose, run: () => choose({ currentTarget: document.activeElement }) });
}

/** A theme was saved: the address no longer leaves it out, so a reload shows it. @param {import('./dashboard-data.js').ClearNotice} clearNotice */
export function endSkip(clearNotice) {
  if (!themeSkipped()) return false;
  const url = new URL(location.href);
  url.searchParams.delete('theme');
  history.replaceState(history.state, '', url);
  clearNotice(SOURCE);
  return true;
}
