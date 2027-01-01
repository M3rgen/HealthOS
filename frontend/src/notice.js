import { t } from './i18n/index.js';

// How long a non-error notice stays before it leaves on its own.
export const NOTICE_TIMEOUT_MS = 5000;

/** @typedef {{plugin_id: string, reason: 'unavailable' | 'capacity' | 'timeout'}} UnavailableReader */
/** @param {UnavailableReader[] | undefined} readers */
export function readerNotice(readers) {
  if (!readers?.length) return '';
  return t.notice.readers(readers.map(({ plugin_id, reason }) => `${plugin_id} (${reason})`).join(', '));
}

/** @typedef {{label: string, run: () => unknown}} NoticeAction */

/** @param {HTMLElement} close @param {HTMLButtonElement | null} action */
function bindAction(close, action) {
  /** @type {(() => unknown) | null} */
  let run = null;
  if (action) {
    close.before(action);
    action.addEventListener('click', () => run?.());
  }
  /** @param {NoticeAction | null} next */
  return next => {
    run = next?.run ?? null;
    if (!action) return;
    action.hidden = !next;
    action.textContent = next?.label ?? '';
  };
}

/**
 * The page's single status box. An error, or a notice with an action, stays until it is closed or the
 * same source succeeds (`clear(source)`); every other one also leaves on its own after NOTICE_TIMEOUT_MS.
 * `detail` (raw error codes) goes into the tooltip for debugging; the text stays readable.
 * `action` ({label, run}) shows a button beside the text; a notice without one hides it.
 *
 * @param {{box: HTMLElement, text: HTMLElement, close: HTMLElement, action?: HTMLButtonElement | null,
 *   onClosed?: () => void, timers?: Pick<typeof globalThis, 'setTimeout'|'clearTimeout'>}} parts
 */
export function createNotice({ box, text, close, action = null, onClosed = () => {}, timers = globalThis }) {
  /** @type {ReturnType<typeof setTimeout> | null} */
  let timer = null;
  const paintAction = bindAction(close, action);
  /** @type {(() => void) | null} */
  let skippedTheme = null;
  let awaitingData = false;
  close.setAttribute('aria-label', t.notice.close);
  close.title = t.notice.close;

  function hide() {
    if (timer !== null) timers.clearTimeout(timer);
    timer = null;
    const focused = box.contains(document.activeElement);
    box.hidden = true;
    box.classList.remove('error');
    delete box.dataset.source;
    text.textContent = '';
    text.title = '';
    paintAction(null);
    if (focused) onClosed();
    offerTheme();
  }

  // Closing a dashboard error exposes the page's retry. A theme button would hide it again.
  function offerTheme() {
    if (awaitingData || !box.hidden) return;
    skippedTheme?.();
    skippedTheme = null;
  }

  /** @param {string} source @param {NoticeAction | null} next */
  function waitForRetry(source, next) {
    if (source === 'dashboard' && next) awaitingData = true;
    return source === 'theme' && awaitingData;
  }

  /** @param {string} message @param {{error?: boolean, source?: string, detail?: string, action?: NoticeAction | null}} [options] */
  function show(message, { error = false, source = 'general', detail = '', action: next = null } = {}) {
    if (waitForRetry(source, next)) {
      skippedTheme = () => show(message, { source, action: next, detail, error });
      return;
    }
    if (timer !== null) timers.clearTimeout(timer);
    timer = null;
    box.hidden = false;
    box.classList.toggle('error', error);
    box.dataset.source = source;
    text.textContent = message;
    text.title = detail;
    paintAction(next);
    if (!error && !next) timer = timers.setTimeout(() => {
      if (box.dataset.source === source && text.textContent === message) hide();
    }, NOTICE_TIMEOUT_MS);
  }

  /** Hides the notice when one of `sources` showed it; a notice from another source stays. @param {...string} sources */
  function clear(...sources) {
    if (sources.includes('theme')) skippedTheme = null;
    if (sources.includes('dashboard')) awaitingData = false;
    if (box.hidden) offerTheme();
    else if (sources.includes(/** @type {string} */ (box.dataset.source))) hide();
  }

  close.addEventListener('click', hide);
  return { show, clear, hide, get source() { return box.hidden ? null : box.dataset.source; } };
}
