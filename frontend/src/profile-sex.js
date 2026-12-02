// Genel bakış › Profil: the profile's sex under the body figure. A small button shows the answer
// ("Belirtilmedi" until there is one) and opens a popover with the three choices; picking one
// stores it on the server for every device (profile-sex-store.js) and hands the figure to the
// body viewer (showFigure). Nothing here guesses an answer.
import { $, $$, setAttr, setText } from './dom.js';
import { t } from './i18n/index.js';
import { cleanSex, createProfileSex, figureFor } from './profile-sex-store.js';

/** @typedef {import('./profile-sex-store.js').Sex} Sex */
/** @typedef {{setFigure?: (figure: Sex) => void}} FigureViewer */

/**
 * The hand-off to the body viewer: setFigure('male' | 'female') on the object setupBodyLoader
 * returns, 'male' while the sex is not set. A viewer without setFigure (before that method
 * exists) is left as it is.
 * @param {ReturnType<typeof import('./body-loader.js').setupBodyLoader> & FigureViewer} body
 * @param {Sex | null} sex
 */
export function showFigure(body, sex) {
  body.setFigure?.(figureFor(sex));
}

/** Above the trigger when there is room, else below; kept inside the window. @param {HTMLElement} popover @param {HTMLElement} trigger */
function place(popover, trigger) {
  const rect = trigger.getBoundingClientRect();
  const gap = 8, edge = 12;
  const left = rect.left + rect.width / 2 - popover.offsetWidth / 2;
  popover.style.left = `${Math.max(edge, Math.min(left, window.innerWidth - popover.offsetWidth - edge))}px`;
  const above = rect.top - gap - popover.offsetHeight;
  popover.style.top = `${above >= edge ? above : Math.min(rect.bottom + gap, window.innerHeight - popover.offsetHeight - edge)}px`;
}

/**
 * Opening puts focus on the current answer (Tab moves between the three choices); closing (Escape,
 * a click outside, a choice) gives focus back to the trigger.
 * @param {HTMLElement} popover @param {HTMLElement} trigger @param {HTMLElement[]} options
 */
function wirePopover(popover, trigger, options) {
  popover.addEventListener('beforetoggle', event => {
    if (/** @type {ToggleEvent} */ (event).newState === 'closed' && popover.contains(document.activeElement)) trigger.focus();
  });
  popover.addEventListener('toggle', event => {
    const open = /** @type {ToggleEvent} */ (event).newState === 'open';
    setAttr(trigger, 'aria-expanded', String(open));
    if (!open) return;
    place(popover, trigger);
    (options.find(option => option.getAttribute('aria-pressed') === 'true') ?? options[0]).focus();
  });
  window.addEventListener('resize', () => { if (popover.matches(':popover-open')) place(popover, trigger); });
}

/**
 * @param {{
 *   onChange: (sex: Sex | null) => void,
 *   notice: (message: string, error?: boolean, source?: string) => void,
 *   clearNotice: (...sources: string[]) => void,
 * }} parts onChange runs with this browser's copy at once, then whenever the answer changes.
 */
export function setupProfileSex({ onChange, notice, clearNotice }) {
  const text = t.overview.profile.sex;
  const trigger = $('profile-sex');
  const value = $('profile-sex-value');
  const popover = $('profile-sex-menu');
  const options = $$('[data-sex]', popover);
  const store = createProfileSex({
    onStatus(status, announced) {
      if (status === 'saved') clearNotice('profile-sex');
      // Only a change just made here is worth a notice; a quiet resend must not cover others.
      else if (status === 'offline' && announced) notice(text.offline, false, 'profile-sex');
    },
  });
  /** @type {Sex | null} */
  let current = store.read();

  function paint() {
    const label = current ? text[current] : text.notSet;
    setText(value, label);
    setAttr(trigger, 'aria-label', text.trigger(label));
    trigger.toggleAttribute('data-not-set', !current);
    for (const option of options) setAttr(option, 'aria-pressed', String(cleanSex(option.dataset.sex) === current));
  }
  /** @param {Sex | null} sex */
  function apply(sex) {
    if (sex === current) return;
    current = sex;
    paint();
    onChange(sex);
  }

  wirePopover(popover, trigger, options);
  for (const option of options) {
    option.addEventListener('click', () => {
      const sex = cleanSex(option.dataset.sex);
      store.write(sex);
      apply(sex);
      popover.hidePopover();
    });
  }

  paint();
  onChange(current);
  return {
    /** Takes the server's answer when it is reachable; a pending change of this browser is sent instead. */
    async sync() {
      const remote = await store.sync();
      if (remote !== undefined) apply(remote);
    },
  };
}
