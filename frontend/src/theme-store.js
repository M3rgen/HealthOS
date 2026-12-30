// The theme gallery (a section of the Appearance dialog) and the bar that tries a theme on the page.
// Trying only changes what this page shows: Apply saves the theme through the shared appearance
// selection; back, Escape, Back/Forward and leaving the page return to the saved one, and a reload
// starts from it. The bar takes the place of the top bar's content, so the page keeps its layout.
// The themes on offer are Nil and the installed ones (theme-catalog.js), asked for at every opening.
import './styles/theme-store.css';
import { focusVisible, returnFocus } from './accessibility.js';
import { iconMarkup } from './icons.js';
import { words } from './i18n/theme-store.js';
import { isManagerRoute, themesHash } from './plugins/routes.js';
import { createThemeList } from './theme-catalog.js';
import { endSkip } from './theme-skipped.js';
import { DEFAULT_THEME_ID, applySavedTheme, applyTheme, dropTheme, endHold, holdTheme, isThemeId, themeSkipped } from './theme-ids.js';

/** @typedef {import('./theme-ids.js').ThemeId} ThemeId */
/** @typedef {import('./theme-catalog.js').Theme} Theme */
/** @typedef {ReturnType<typeof createThemeList>} ThemeList */
/** @typedef {import('./theme-choice.js').SaveOutcome} SaveOutcome */
/** `loading` until the tried theme is on the page, then `trying`, and `saving` once applied. @typedef {'loading' | 'trying' | 'saving'} TrialState */
/** The theme on the page. @returns {ThemeId} */
const shown = () => { const id = document.documentElement.dataset.theme; return isThemeId(id) ? id : DEFAULT_THEME_ID; };
/** How long the first opening waits for the list, so that it usually opens with every card in place. */
const LIST_WAIT_MS = 250;

/** @param {string} tag @param {string} className @param {string} [text] */
function element(tag, className, text = '') {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

/** @param {string} icon */
function iconSlot(icon) {
  const slot = element('span', 'button-icon');
  slot.innerHTML = iconMarkup(icon);
  return slot;
}

/** @param {string} className @param {string} label @param {() => void} onClick @param {string} [icon] an icon button with this icon */
function button(className, label, onClick, icon) {
  const node = /** @type {HTMLButtonElement} */ (element('button', className, icon ? '' : label));
  node.type = 'button';
  if (icon) {
    node.append(iconSlot(icon));
    node.setAttribute('aria-label', label);
    node.title = label;
  }
  node.addEventListener('click', onClick);
  return node;
}

/** One theme, drawn in its own colours. @param {Theme} theme @param {(id: ThemeId) => void} onTry */
function card({ id, name, style, swatches }, onTry) {
  const node = button('theme-card', '', () => onTry(id));
  node.dataset.themeId = id;
  const sample = element('span', 'theme-sample');
  swatches.forEach((ink, i) => sample.style.setProperty(`--ink-${i}`, ink));
  node.append(sample, element('strong', '', name), element('small', '', style));
  return node;
}

/** Above the cards: what became of the list, and always the way to more themes. @param {() => void} onLeave */
function createNote(onLeave) {
  const note = element('p', 'appearance-hint fine-print');
  note.setAttribute('role', 'status');
  const said = element('span', '');
  const store = /** @type {HTMLAnchorElement} */ (element('a', 'text-link', words.store));
  store.href = themesHash;
  store.addEventListener('click', onLeave); // Another page closes the dialog (pages.js), but the tab may be open under it.
  note.append(said, ' ', store);
  // The same words again are not said again.
  return { note, say: (/** @type {string} */ text) => { if (said.textContent !== text) said.textContent = text; } };
}

/** @param {ThemeList} list @param {(id: ThemeId) => void} onTry @param {() => void} onLeave the dialog is in the way */
function createGallery(list, onTry, onLeave) {
  const group = element('fieldset', 'appearance-group theme-group');
  const hint = element('p', 'appearance-hint fine-print');
  const grid = element('div', 'theme-grid');
  const error = element('p', 'appearance-error form-error');
  const { note, say } = createNote(onLeave);
  hint.id = 'theme-hint';
  group.setAttribute('aria-describedby', hint.id);
  error.setAttribute('role', 'alert');
  error.hidden = true;
  group.append(element('legend', '', words.legend), hint, note, grid, error);
  let drawn = ''; // The list the cards show.
  const cards = () => /** @type {HTMLElement[]} */ ([...grid.children]);
  /** What the hint says of the theme on the page and the saved one. @param {ThemeId} id @param {ThemeId} saved */
  function situation(id, saved) {
    const name = list.name(id);
    if (id === saved) return words.current(name);
    if (themeSkipped()) return words.skipped(name, list.name(saved));
    return list.state === 'ready' && !list.find(saved) ? words.absent(name, saved) : words.missing(name, list.name(saved));
  }
  const gallery = {
    group,
    /** Draws the cards anew when the list has changed. → whether it has */
    fill() {
      grid.setAttribute('aria-busy', String(list.state === 'loading'));
      const next = JSON.stringify(list.themes), changed = next !== drawn;
      if (changed) grid.replaceChildren(...list.themes.map(theme => card(theme, onTry)));
      drawn = next;
      return changed;
    },
    /** Marks the theme on the page; when it is not the saved one the hint says why. @param {ThemeId} saved */
    mark(saved) {
      const id = shown();
      hint.textContent = situation(id, saved);
      for (const node of cards()) {
        if (node.dataset.themeId === id) node.setAttribute('aria-current', 'true'); else node.removeAttribute('aria-current');
      }
      if (list.state === 'loading') say(words.listing);
      else if (list.state === 'failed' && list.themes.length < 2) say(words.listFailed);
      else say(list.state === 'ready' && !list.find(saved) ? words.install : words.more);
    },
    /** @param {ThemeId | undefined} id */
    find: id => cards().find(node => node.dataset.themeId === id) ?? cards()[0],
    /** @param {string} [message] */
    fail(message = '') { error.textContent = message; error.hidden = !message; },
  };
  gallery.fill();
  return gallery;
}

/** @param {{back: () => void, step: (by: number) => void, apply: () => void}} actions */
function createBar({ back, step, apply }) {
  const bar = element('div', 'theme-bar');
  const label = element('div', 'theme-bar-name');
  const name = element('strong', ''), status = element('small', '');
  const keep = button('button theme-apply', '', apply);
  keep.append(element('span', '', words.apply), iconSlot('sync')); // The icon turns while the bar is busy.
  const middle = element('div', 'theme-bar-steps');
  label.append(name, status);
  const steps = [button('icon-button theme-previous', words.previous, () => step(-1), 'chevron-up'),
    button('icon-button theme-next', words.next, () => step(1), 'chevron-up')];
  middle.append(steps[0], label, steps[1]);
  const leave = button('button outline theme-back', '', back, 'brush');
  const leaveLabel = element('span', 'theme-back-label');
  leave.append(leaveLabel);
  bar.append(leave, middle, keep);
  document.querySelector('.topbar')?.append(bar);
  const live = element('p', 'sr-only'); // Outside the bar, so it can also say how the try ended.
  live.setAttribute('role', 'status');
  document.body.append(live);
  /** @param {string} text */
  const say = text => { live.textContent = text; };
  bar.setAttribute('role', 'group');
  bar.hidden = true;
  status.id = 'theme-bar-state';
  keep.setAttribute('aria-describedby', status.id); // Says why Apply is off: loading or saving.
  bar.addEventListener('keydown', event => {
    if (event.repeat && event.key === 'Enter') event.preventDefault(); // Held since the card: not a decision.
    const by = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!by || event.altKey || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    step(by);
  });
  return {
    bar, keep, say,
    /** @param {string} text the theme's name @param {TrialState} state */
    show(text, state) {
      name.textContent = name.title = text; // The bar shows one line of it.
      status.textContent = words[state];
      bar.setAttribute('aria-label', words.bar(text));
      bar.setAttribute('aria-busy', String(state !== 'trying'));
      // Off without `disabled`, which would drop the focus; an enabled Apply is the filled button.
      keep.setAttribute('aria-disabled', String(state !== 'trying'));
      keep.classList.toggle('primary', state === 'trying');
      keep.classList.toggle('outline', state !== 'trying');
      // A save that was sent cannot be called back; what ends is the waiting.
      leaveLabel.textContent = leave.title = state === 'saving' ? words.stopWaiting : words.back;
      leave.setAttribute('aria-label', leave.title);
      for (const node of steps) node.setAttribute('aria-disabled', String(state === 'saving'));
      bar.hidden = false;
      if (state !== 'loading') say(state === 'trying' ? words.tried(text) : words.saving);
    },
  };
}

/**
 * Escape ends the try and nothing else, wherever the focus is: the try lies over the whole page, so
 * what is open under it (a trend, a pinned region, the 60-day view) stays. The capturing listener
 * answers before theirs. An open dialog or menu is above the try and keeps its own Escape. Back/Forward
 * and leaving the page end the try too.
 * @param {HTMLElement} bar @param {() => void} back @param {() => void} leave
 */
function watchExits(bar, back, leave) {
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || bar.hidden) return;
    if (document.querySelector('dialog:modal, :popover-open:not([popover="manual"])')) return;
    event.preventDefault(); // The same key press must not close the gallery that opens now.
    event.stopPropagation();
    back();
  }, { capture: true });
  for (const type of ['popstate', 'hashchange', 'pagehide']) window.addEventListener(type, leave);
}

/** Counts the actions: each call starts one and returns whether it is still the latest, to ask once its answer is there. */
function createTurns() {
  let latest = 0;
  return () => {
    const mine = ++latest;
    return () => mine === latest;
  };
}

/** The theme `by` places away in the gallery, round the end. @param {readonly Theme[]} themes @param {ThemeId} id @param {number} by */
function neighbour(themes, id, by) {
  const at = themes.findIndex(theme => theme.id === id);
  return themes[(at + by + themes.length) % themes.length].id;
}

/** What the user is told of a save. @param {SaveOutcome} outcome @param {string} name @param {boolean} waited whether the bar was still waiting for it */
function saveNews(outcome, name, waited) {
  if (outcome === 'saved') return waited ? words.applied(name) : words.savedAfter(name);
  if (outcome === 'failed') return waited ? words.saveFailed : ''; // Never sent: nothing to add to the user's own cancel.
  return outcome === 'late' ? words.saveLate : words.saveUnknown;
}

/**
 * The try itself: one theme on the page without being saved, its bar, and the ways out.
 * @param {object} options
 * @param {ThemeList} options.list
 * @param {() => string | undefined} options.wanted the theme to go back to
 * @param {(id: ThemeId, cancel: AbortSignal, onStop: () => void) => Promise<SaveOutcome>} options.save
 * @param {(tried: ThemeId, problem?: string) => void} options.onBack the try ended without a choice
 * @param {(text: string) => void} options.tell says in the gallery what comes of a save nobody waits for any more
 * @param {() => HTMLElement | null} options.opener where the focus goes when the bar closes for good
 */
function createTrial({ list, wanted, save, onBack, tell, opener }) {
  /** @type {ThemeId | null} */
  let trying = null;
  /** @type {TrialState} */
  let state = 'loading';
  let pending = new AbortController(); // The save under way; leaving the try stops waiting for it.
  const begin = createTurns();
  const bar = createBar({ back: () => back(), step: by => { if (trying && state !== 'saving') start(neighbour(list.themes, trying, by)); }, apply: keep });
  watchExits(bar.bar, back, leave);

  /** @param {TrialState} next */
  function paint(next) {
    state = next;
    if (trying) bar.show(list.name(trying), next);
  }
  /** @param {ThemeId} id */
  async function start(id) {
    const current = begin(), first = !trying;
    trying = id;
    // The plugin manager shows the default look (plain-look.js): nothing of the theme could be seen there.
    if (first && isManagerRoute(location.hash)) /** @type {HTMLElement} */ (document.querySelector('[data-page="system"]')).click();
    if (first) holdTheme();
    paint('loading');
    if (first) focusVisible(bar.keep);
    const loaded = await applyTheme(id) === id;
    if (!current()) return; // A later step or the end of the try; applyTheme() drops the sheet too.
    if (loaded) paint('trying'); else back(words.loadFailed(list.name(id)));
  }
  /** The bar goes and the look from before the try returns, without asking the network for it. */
  function stop() {
    trying = null;
    pending.abort();
    bar.say('');
    begin();
    bar.bar.hidden = true;
    endHold(true);
    applySavedTheme(wanted()); // A theme may have been saved or updated meanwhile.
  }
  /** @param {string} [problem] */
  function back(problem) {
    if (!trying) return;
    const tried = trying, waiting = state === 'saving' && !problem;
    stop();
    onBack(tried, problem);
    if (waiting) tell(words.checking);
  }
  /** Ends the try without the gallery: applied, or the page is being left. */
  function leave() {
    if (!trying) return;
    const focused = bar.bar.contains(document.activeElement);
    stop();
    if (focused) returnFocus(opener());
  }
  /** Saves the tried theme and keeps it on the page. Only a theme that is on the page can be applied. */
  async function keep() {
    if (!trying) return;
    if (state !== 'trying') { bar.say(words[state]); return; }
    const name = list.name(trying);
    const current = begin();
    pending = new AbortController();
    paint('saving');
    const outcome = await save(trying, pending.signal, () => { if (current()) back(); });
    const waited = current(), news = saveNews(outcome, name, waited);
    if (!waited) tell(news);
    else if (outcome === 'saved') { endHold(false); leave(); } else back(news);
    if (!trying) bar.say(news);
  }
  return { start, leave, begin, trying: () => trying !== null };
}

/** The dialog's line for what came of a save or a reset. @param {HTMLDialogElement} dialog */
function createStatus(dialog) {
  const status = element('p', 'appearance-status fine-print');
  status.setAttribute('role', 'status');
  dialog.querySelector('.dialog-actions')?.prepend(status);
  return status;
}

/**
 * @param {object} options
 * @param {HTMLDialogElement} options.dialog the Appearance dialog
 * @param {ReturnType<typeof import('./accessibility.js').setupDialog>} options.modal
 * @param {() => string | undefined} options.saved the saved theme's id
 * @param {() => string | undefined} options.wanted the one the page should show: the saved one, unless its address leaves it out
 * @param {(id: ThemeId, cancel?: AbortSignal, onStop?: () => void) => Promise<SaveOutcome>} options.save
 * @param {import('./dashboard-data.js').ClearNotice} options.clearNotice
 */
export function setupThemeStore({ dialog, modal, saved, wanted, save, clearNotice }) {
  /** @type {HTMLElement | null} */
  let opener = null;
  let unread = ''; // What came of a save while the dialog was closed; said when it opens.
  const beginReset = createTurns();
  import('./theme-save.js').catch(() => {}); // Here before the first Apply, which then waits for no file.
  const current = () => { const id = saved(); return isThemeId(id) ? id : DEFAULT_THEME_ID; };
  const list = createThemeList(), status = createStatus(dialog);
  const gallery = createGallery(list, id => { dialog.close(); trial.start(id); }, () => dialog.close());
  const trial = createTrial({ list, wanted, save: apply, tell, opener: () => opener, onBack });

  /** @param {ThemeId} tried @param {string} [problem] */
  function onBack(tried, problem) {
    show(gallery.find(tried), problem);
    list.refresh().then(() => listed()); // A theme that would not load, or the one gone back to, may be gone by now.
  }
  /** @param {string} text */
  function tell(text) { if (dialog.open) status.textContent = text; else unread = text; }
  /** @param {ThemeId} id @param {AbortSignal} [cancel] @param {() => void} [onStop] */
  async function apply(id, cancel, onStop) {
    const outcome = await save(id, cancel, onStop);
    if (outcome !== 'saved') return outcome;
    unread = '';
    // After Stop, adoption ran while the recovery URL still forced Nil.
    if (endSkip(clearNotice) && !trial.trying()) await applySavedTheme(wanted());
    return outcome;
  }
  /** @param {HTMLElement} initial the card that gets the focus @param {string} [problem] */
  function show(initial, problem) {
    gallery.mark(current());
    modal.open({ trigger: opener, initial });
    status.textContent = unread;
    unread = '';
    gallery.fail(problem);
  }
  /**
   * The server's answer on the page. A theme it no longer has leaves the page too, unless one is being tried:
   * then the way back asks again. A card keeps the focus; the one that stood in for the theme on the page
   * passes it on. @param {HTMLElement} [initial]
   */
  function listed(initial) {
    if (list.state === 'ready' && !trial.trying() && !list.find(shown())) dropTheme();
    const focused = document.activeElement, id = /** @type {HTMLElement | null} */ (focused)?.dataset.themeId;
    const next = focused === initial ? shown() : id;
    if (gallery.fill() && id) focusVisible(gallery.find(next));
    gallery.mark(current());
  }
  /** @param {HTMLElement} trigger */
  async function open(trigger) {
    trial.leave();
    opener = trigger;
    const answer = list.refresh();
    if (list.state === 'loading') await Promise.race([answer, new Promise(resolve => { setTimeout(resolve, LIST_WAIT_MS); })]);
    gallery.fill();
    const initial = gallery.find(shown());
    show(initial);
    await answer;
    listed(initial);
  }
  /** The theme's part of "reset all", with the dialog open; the status line speaks for all of it. */
  async function reset() {
    const latest = trial.begin(), newest = beginReset();
    gallery.fail();
    status.textContent = words.resetting;
    const outcome = await apply(DEFAULT_THEME_ID);
    // A theme tried meanwhile stays on the page until its bar closes. That the reset worked is old news then; that it did not is said.
    if (outcome === 'saved') { if (latest()) status.textContent = words.resetDone; }
    else if (newest()) tell({ failed: words.resetPartly, late: words.resetLate, unknown: words.resetUnknown }[outcome]);
    gallery.mark(current());
  }

  gallery.mark(current());
  dialog.querySelector('.appearance-body')?.prepend(gallery.group);
  document.addEventListener('healthos:theme', () => { if (!trial.trying()) gallery.mark(current()); });
  return { open, reset, trying: trial.trying, update: () => gallery.mark(current()) };
}
