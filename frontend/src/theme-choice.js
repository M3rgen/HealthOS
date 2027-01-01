// The theme part of the appearance choices that every page load carries: it puts the saved theme on
// the page, unless the address leaves it out (/?theme=nil), and saves a new one. The gallery and the
// try bar (theme-store.js) load when the Appearance dialog is first opened, from the header or from the
// System page.
import { REQUEST_TIMEOUT_MS } from './api.js';
import { DEFAULT_THEME_ID, applySavedTheme, themeSkipped } from './theme-ids.js';

/** @typedef {import('./theme-ids.js').ThemeId} ThemeId */
/** @typedef {ReturnType<typeof import('./theme-store.js').setupThemeStore>} ThemeStore */

/** What came of a save: `late` when the server does not have the theme but the write may still arrive. @typedef {'saved' | 'failed' | 'late' | 'unknown'} SaveOutcome */

/**
 * @param {object} options
 * @param {HTMLDialogElement} options.dialog
 * @param {ReturnType<typeof import('./accessibility.js').setupDialog>} options.modal
 * @param {{saved: Record<string, string>}} options.state
 * @param {ReturnType<typeof import('./appearance-store.js').createSyncedAppearanceStore>} options.store
 * @param {() => Promise<unknown>} options.synced the first exchange with the server, awaited before a save
 * @param {(selection: Record<string, string>) => void} options.adopt puts the server's selection on the page
 * @param {import('./dashboard-data.js').Notify} options.notice
 * @param {import('./dashboard-data.js').ClearNotice} options.clearNotice
 */
export function setupThemeChoice({ dialog, modal, state, store, synced, adopt, notice, clearNotice }) {
  /** @type {ThemeStore | undefined} */
  let gallery;
  /** @type {Promise<void> | undefined} */
  let loading;
  let unsettled = false; // A write may have reached the server since it was last read.
  const saved = () => state.saved.theme;
  const wanted = () => (themeSkipped() ? DEFAULT_THEME_ID : saved());
  /** Takes over what the server holds, if it answers. */
  async function read() {
    const selection = await store.sync();
    if (selection) { unsettled = false; adopt(selection); }
  }
  // The plugin store has installed, replaced or removed this theme. Removing the chosen one ends the choice on the server.
  document.addEventListener('healthos:themes', async event => {
    const { detail } = /** @type {CustomEvent<ThemeId>} */ (event);
    await read();
    if (detail === wanted()) applySavedTheme(detail, true);
  });

  /**
   * Saves the theme; whatever comes of it, the page shows what the server then holds. What it waits
   * for (the first exchange, earlier writes, its own) shares one request's time. When that is over, or
   * `cancel` says so, a theme not sent yet has failed; one already sent cannot be recalled: `onStop` is
   * called, and the outcome follows once the server has been asked.
   * @param {ThemeId} theme @param {AbortSignal} [cancel] @param {() => void} [onStop] @returns {Promise<SaveOutcome>}
   */
  function save(theme, cancel, onStop) {
    const limit = AbortSignal.timeout(REQUEST_TIMEOUT_MS), signal = cancel ? AbortSignal.any([cancel, limit]) : limit;
    let open = false;
    /** @returns {Promise<SaveOutcome>} */
    const write = async () => {
      await synced();
      try {
        const selection = await store.saveTheme(() => state.saved, theme, signal, value => { open = value; });
        adopt(selection);
        if (selection.theme === theme) return 'saved';
        unsettled ||= open;
        return open ? 'late' : 'failed';
      } catch {
        unsettled ||= open;
        return open ? 'unknown' : 'failed';
      }
    };
    return new Promise(resolve => {
      signal.addEventListener('abort', () => { if (open) onStop?.(); else resolve('failed'); }, { once: true });
      write().then(resolve);
    });
  }

  /** @param {Pick<Event, 'currentTarget'>} event */
  async function open({ currentTarget }) {
    const trigger = /** @type {HTMLElement} */ (currentTarget);
    loading ??= import('./theme-store.js').then(module => {
      gallery = module.setupThemeStore({ dialog, modal, saved, wanted, save, clearNotice });
    }).catch(() => { loading = undefined; }); // main.js reports the missing chunk; the other choices still open.
    await loading;
    if (unsettled) read();
    if (gallery) gallery.open(trigger); else modal.open({ trigger, initial: dialog.querySelector('input:checked') });
  }

  return {
    open,
    /** The saved theme on the page; a theme being tried stays until its bar closes. */
    show() {
      if (!gallery?.trying()) applySavedTheme(wanted());
      gallery?.update();
      // Said once the server has answered: its copy decides whether a theme is left out at all.
      if (themeSkipped()) synced().then(() => import('./theme-skipped.js')).then(view => view.tellSkipped(saved(), notice, open));
    },
    /** Without the gallery (its chunk is missing) the theme still goes back with the rest. */
    async reset() {
      if (gallery) await gallery.reset();
      else await save(DEFAULT_THEME_ID);
    },
  };
}
