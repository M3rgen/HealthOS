import './styles/dashboard-explanation.css';
import { focusVisible, returnFocus, setupDialog } from './accessibility.js';
import { civilFull } from './dates.js';
import { $, $$, closest, setAttr } from './dom.js';
import { language, t } from './i18n/index.js';
import { en as metricsEn, tr as metricsTr } from './i18n/baseline.js';
import { en, tr } from './i18n/explanation-entry.js';
import { bindCell, createExplanationIntent } from './explanation-session.js';

/** @typedef {import('./explanation-board.js').Surface} Surface */
/** @typedef {import('./explanation-types').Metric} Metric */
/** @typedef {import('./explanation-types').Cell} Cell */
/** @typedef {{slot: string, root: HTMLElement, trigger: HTMLButtonElement, cell: Cell, refresh: () => unknown}} Opener */

const text = language === 'en' ? en : tr;
const metrics = (language === 'en' ? metricsEn : metricsTr).metrics;
const intents = createExplanationIntent(() => import('./dashboard-explanation.js'));

/** @type {WeakMap<HTMLButtonElement, Opener>} */
const bindings = new WeakMap();
/** @type {WeakMap<HTMLElement, Map<string, HTMLButtonElement>>} */
const replacements = new WeakMap();

/** @param {string} title @param {string} content */
function updateStatus(title, content) {
  const view = dialogView();
  view.date.textContent = title;
  view.status.textContent = content;
  view.content.replaceChildren();
  view.body.scrollTop = 0;
  return view;
}

/** @param {Opener} opener */
async function open(opener) {
  const { cell, trigger } = opener;
  const { signal } = intents.begin();
  const view = updateStatus(`${civilFull(cell.day)} · ${cell.timezone}`, text.loading);
  view.opener = opener;
  view.modal.open({ trigger, initial: view.close });
  try {
    const module = await intents.load();
    if (signal.aborted || !view.dialog.open) return;
    await module.showExplanation(view, {
      cell, signal, alternative: trigger.hasAttribute('data-explain-alternative'),
      refresh: () => { dismiss(); opener.refresh(); },
    });
  } catch {
    if (signal.aborted || !view.dialog.open) return;
    view.status.textContent = t.common.pageOutdated;
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'button outline';
    retry.textContent = t.common.retry;
    retry.addEventListener('click', () => { focusVisible(view.close); open(opener); });
    view.status.append(' ', retry);
  }
}

/** @param {Opener} opener */
function restoreOpener({ root, slot, trigger }) {
  const same = replacements.get(root)?.get(slot);
  const primary = replacements.get(root)?.get(slot.slice(0, slot.lastIndexOf('/') + 1));
  if (!focusVisible(same) && !focusVisible(primary)) {
    returnFocus(root.id === 'history-rows' ? $('history-toggle') : trigger.closest('.metric-card')?.querySelector('.metric-open'));
  }
}

function createDialog() {
  const dialog = document.createElement('dialog');
  dialog.id = 'dashboard-explanation';
  const heading = document.createElement('header');
  heading.className = 'dialog-heading';
  const title = document.createElement('h2');
  title.id = 'dashboard-explanation-title';
  title.textContent = text.title;
  const date = document.createElement('p');
  date.className = 'fine-print';
  date.id = 'dashboard-explanation-date';
  const close = /** @type {HTMLButtonElement} */ ($('appearance-close').cloneNode(true));
  close.removeAttribute('id');
  heading.append(title, close);
  const body = document.createElement('div');
  body.className = 'explanation-body';
  body.dataset.scrollFocus = '';
  body.setAttribute('role', 'region');
  body.setAttribute('aria-label', text.title);
  const status = document.createElement('div');
  status.setAttribute('role', 'status');
  const content = document.createElement('div');
  // The date and zone open the scrolling text, so a short screen keeps room for the explanation.
  body.append(date, status, content);
  dialog.append(heading, body);
  dialog.setAttribute('aria-labelledby', title.id);
  dialog.setAttribute('aria-describedby', date.id);
  document.body.append(dialog);

  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    const opener = view.opener;
    view.opener = null;
    intents.cancel();
    status.replaceChildren();
    content.replaceChildren();
    const focused = document.activeElement;
    if (opener && (focused === document.body || dialog.contains(focused) || focused === opener.trigger)) restoreOpener(opener);
  });
  const modal = setupDialog(dialog);
  const view = { dialog, modal, date, close, body, status, content, opener: /** @type {Opener | null} */ (null) };
  close.addEventListener('click', dismiss);
  dialog.addEventListener('cancel', event => { event.preventDefault(); dismiss(); });
  $('history-month').addEventListener('change', dismiss);
  $('history-current').addEventListener('click', dismiss);
  window.addEventListener('pagehide', dismiss);
  window.addEventListener('hashchange', dismiss);
  return view;
}

/** @type {ReturnType<typeof createDialog> | undefined} */
let view;
const dialogView = () => view ??= createDialog();

/** Close as the user changes the originating day, month, page, or time zone. */
export function dismiss() {
  intents.cancel();
  view?.dialog.close();
}

/** @param {Node} number @param {Metric} metric */
function numberButton(number, metric) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'explanation-number';
  button.dataset.explain = metric;
  button.textContent = number.textContent;
  return button;
}

function cardTriggers() {
  /** @type {[string, Metric][]} */
  const ids = [['steps-value', 'steps'], ['sleep-value', 'sleep_seconds'], ['heart-value', 'resting_bpm']];
  return ids.map(([id, metric]) => {
    const number = $(id);
    const button = number.querySelector('button') ?? numberButton(number, metric);
    if (!button.isConnected) number.replaceChildren(button);
    return button;
  });
}

/** @param {HTMLElement} root */
function tableTriggers(root) {
  /** @type {Metric[]} */
  const columns = ['steps', 'sleep_seconds', 'resting_bpm', 'hrv_ms', 'spo2'];
  const primary = $$('tr[data-key]', root).flatMap(row => {
    const cells = /** @type {HTMLTableRowElement} */ (row).cells;
    return columns.flatMap((metric, index) => {
      const number = cells[index + 1]?.firstChild;
      if (number instanceof HTMLButtonElement) return [number];
      if (!(number instanceof Text)) return [];
      // The space before a source badge stays outside the button, so the cell keeps its width.
      const value = number.data.trimEnd();
      const button = numberButton(number, metric);
      button.textContent = value;
      number.replaceWith(button, number.data.slice(value.length));
      return [button];
    });
  });
  const alternatives = $$('.source-alternatives', root).flatMap(row =>
    $$('[data-explain]', row).map((number, index) => {
      if (number instanceof HTMLButtonElement) return number;
      const button = numberButton(number, /** @type {Metric} */ (number.dataset.explain));
      button.dataset.explainAlternative = String(index);
      number.replaceWith(button);
      return button;
    }));
  return [...primary, ...alternatives];
}

/** @param {HTMLButtonElement} trigger @param {string} firstDay */
function triggerDay(trigger, firstDay) {
  const row = trigger.closest('tr');
  return row?.dataset.key ?? row?.previousElementSibling?.getAttribute('data-key') ?? firstDay;
}

/** @param {MouseEvent} event */
function activate(event) {
  const button = closest(event, 'button[data-explain]');
  const opener = button instanceof HTMLButtonElement ? bindings.get(button) : undefined;
  if (opener) open(opener);
}

/**
 * Reuse the painted controls on a poll. Each root owns the binding from the board that painted it.
 * @param {Surface} surface @param {import('./state.js').DashboardData} board
 * @param {Cell['ref']} ref @param {() => unknown} refresh
 */
function mount(surface, board, ref, refresh) {
  const root = surface === 'cards' ? document.querySelector('.metric-cards') : $('history-rows');
  if (!(root instanceof HTMLElement)) return;
  if (!replacements.has(root)) root.addEventListener('click', activate);
  const current = new Map();
  replacements.set(root, current);
  for (const trigger of surface === 'cards' ? cardTriggers() : tableTriggers(root)) {
    const day = triggerDay(trigger, board.days[0].date);
    const metric = /** @type {Metric} */ (trigger.dataset.explain);
    const slot = `${surface}/${day}/${metric}/${trigger.dataset.explainAlternative ?? ''}`;
    current.set(slot, trigger);
    bindings.set(trigger, { slot, root, trigger, cell: bindCell(board, ref, day, metric), refresh });
    setAttr(trigger, 'aria-label', text.trigger(metrics[metric], civilFull(day)));
    setAttr(trigger, 'aria-haspopup', 'dialog');
    setAttr(trigger, 'aria-description', trigger.textContent ?? '');
  }
}

/**
 * The existing painters render the board text. Rebind the controls synchronously, restoring
 * the keyed number if a poll replaced the focused button.
 * @param {Surface} surface @param {import('./state.js').DashboardData} board
 * @param {Cell['ref']} ref @param {() => unknown} refresh @param {() => void} [draw]
 */
export function paint(surface, board, ref, refresh, draw) {
  const active = document.activeElement;
  const opener = active instanceof HTMLButtonElement ? bindings.get(active) : undefined;
  draw?.();
  mount(surface, board, ref, refresh);
  if (opener && document.activeElement === document.body) restoreOpener(opener);
}
