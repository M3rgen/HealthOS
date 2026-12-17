import { focusVisible } from './accessibility.js';
import { wallCandidates } from './context-journal-format.js';
import { zonedInputValue } from './dates.js';
import { dateFormat } from './locale.js';

/** @typedef {import('./context-journal-format.js').JournalText} JournalText */
/** @typedef {import('./context-journal-format.js').Kind} Kind */
/** @typedef {'now' | 'ago30' | 'pick' | 'absent' | 'unknown'} Action */

/**
 * @template {keyof HTMLElementTagNameMap} Tag
 * @param {Tag} tag @param {string} [value]
 */
export function element(tag, value) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  return node;
}

/** @param {string} value @param {string} [action] */
export function button(value, action) {
  const node = element('button', value);
  node.type = 'button';
  node.className = 'button outline';
  if (action) node.dataset.action = action;
  return node;
}

/** @param {...HTMLElement} controls */
export function actions(...controls) {
  const row = element('div');
  row.className = 'journal-actions';
  row.append(...controls);
  return row;
}

/** @param {JournalText} text */
export function windowChoice(text) {
  const select = element('select');
  const label = element('label', text.windowLabel);
  label.className = 'journal-window';
  select.append(...[6, 12, 24].map(hours => new Option(text.lastHours(hours), String(hours))));
  function nameSelection() {
    select.setAttribute('aria-label', text.window(Number(select.value)));
  }
  function reset() {
    select.value = '12';
    nameSelection();
  }
  reset();
  select.addEventListener('change', nameSelection);
  label.append(select);
  return { label, select, reset };
}

/**
 * @param {JournalText} text
 * @param {{onAction: (kind: Kind, action: Action, control: HTMLButtonElement) => void,
 *   onScore: (score: number, control: HTMLButtonElement) => void}} handlers
 */
export function journalRows(text, { onAction, onScore }) {
  const kinds = /** @type {Kind[]} */ (Object.keys(text.kinds));
  return new Map(kinds.map(kind => {
    const row = element('section');
    row.className = 'journal-row';
    row.dataset.kind = kind;
    const title = element('h3', text.kinds[kind]);
    const field = element('fieldset');
    const legend = element('legend', text.kinds[kind]);
    legend.className = 'sr-only';
    const controls = kind === 'restedness' ? actions(...ratingButtons(onScore))
      : actions(...timeButtons(text, kind, onAction));
    field.append(legend, controls);
    if (kind === 'restedness') {
      const ends = actions(element('small', text.restedLow), element('small', text.restedHigh));
      field.append(ends);
    }
    row.append(title, field);
    return [kind, { row, title, field, controls }];
  }));
}

/** @param {(score: number, control: HTMLButtonElement) => void} pick */
function ratingButtons(pick) {
  return [1, 2, 3, 4, 5].map(score => {
    const control = button(String(score), 'rate');
    control.addEventListener('click', () => pick(score, control));
    return control;
  });
}

/** @param {JournalText} text @param {Kind} kind @param {(kind: Kind, action: Action, control: HTMLButtonElement) => void} pick */
function timeButtons(text, kind, pick) {
  /** @type {Action[]} */
  const names = ['now', 'pick', 'absent', 'unknown'];
  if (kind !== 'feeling_ill') names.splice(1, 0, 'ago30');
  return names.map(action => {
    const control = button(text[action], action);
    control.addEventListener('click', () => pick(kind, action, control));
    return control;
  });
}

/** @param {JournalText} text @param {(name: string, control: HTMLButtonElement) => void} onSave */
export function labelPicker(text, onSave) {
  const select = element('select');
  const label = element('label', text.label);
  label.append(select);
  const form = element('form');
  const name = element('input');
  name.required = true;
  name.maxLength = 40;
  name.autocomplete = 'off';
  const nameLabel = element('label', text.newLabel);
  nameLabel.append(name);
  const save = button(text.save, 'save-label');
  save.type = 'submit';
  const cancel = button(text.cancel, 'cancel-label');
  const hint = element('small', text.labelHint);
  const note = element('p', text.medicationNote);
  note.className = 'journal-hint';
  form.append(actions(nameLabel, save, cancel), hint);
  form.addEventListener('submit', event => { event.preventDefault(); onSave(name.value, save); });
  select.addEventListener('change', () => {
    form.hidden = select.value !== 'new';
    if (!form.hidden) {
      name.value = '';
      focusVisible(name);
    }
  });
  cancel.addEventListener('click', () => { select.value = ''; form.hidden = true; focusVisible(select); });
  const group = element('div');
  group.append(label, form, note);
  /**
   * @param {Map<string, string>} labels @param {string} selected @param {boolean} ready
   */
  function show(labels, selected, ready) {
    const options = [new Option(text.unlabeled, ''), ...Array.from(labels, ([id, name]) => new Option(name, id))];
    if (selected && !labels.has(selected)) options.push(new Option(text.labelUnavailable, selected));
    if (ready) options.push(new Option(text.newLabel, 'new'));
    select.replaceChildren(...options);
    select.value = selected;
    form.hidden = true;
    name.value = '';
    select.disabled = !ready;
  }
  show(new Map(), '', false);
  return { group, select, name, show };
}

/** @param {JournalText} text @param {(kind: Kind, at: Date, zone: string, control: HTMLButtonElement) => void} onPick */
export function timePicker(text, onPick) {
  const form = element('form');
  const label = element('label');
  const hint = element('span');
  const input = element('input');
  input.type = 'datetime-local';
  input.required = true;
  const save = button(text.save, 'save-time');
  save.type = 'submit';
  const cancel = button(text.cancel, 'cancel-time');
  const prompt = element('p');
  prompt.setAttribute('role', 'status');
  const alternatives = actions();
  label.append(hint, input);
  form.append(actions(label, save, cancel), prompt, alternatives);
  form.hidden = true;

  /** @type {{kind: Kind, zone: string, trigger: HTMLButtonElement} | undefined} */
  let active;
  function clearChoices() {
    prompt.textContent = '';
    alternatives.replaceChildren();
  }
  function hide(restoreFocus = false) {
    const trigger = restoreFocus && form.contains(document.activeElement) ? active?.trigger : undefined;
    active = undefined;
    form.hidden = true;
    clearChoices();
    if (trigger) focusVisible(trigger);
  }
  input.addEventListener('input', clearChoices);
  cancel.addEventListener('click', () => hide(true));
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!active) return;
    const { kind, zone } = active;
    const candidates = wallCandidates(input.value, zone);
    clearChoices();
    if (candidates.length === 1) {
      onPick(kind, candidates[0], zone, save);
    } else {
      prompt.textContent = candidates.length ? text.ambiguous : text.gap;
      alternatives.append(...offsetChoices(candidates, zone, (at, control) => onPick(kind, at, zone, control)));
      if (candidates.length) focusVisible(alternatives.firstElementChild);
    }
  });

  /** @param {{kind: Kind, zone: string, trigger: HTMLButtonElement, at: Date, row: HTMLElement}} options */
  function open({ kind, zone, trigger, at, row }) {
    clearChoices();
    active = { kind, zone, trigger };
    hint.textContent = text.pickInZone(zone);
    input.value = zonedInputValue(at, zone);
    row.append(form);
    form.hidden = false;
    focusVisible(input);
  }
  return { open, hide };
}

/** @param {Date[]} candidates @param {string} zone @param {(at: Date, control: HTMLButtonElement) => void} pick */
function offsetChoices(candidates, zone, pick) {
  const offset = dateFormat({ timeZone: zone, timeZoneName: 'shortOffset', hour: 'numeric' });
  return candidates.map(at => {
    const value = offset.formatToParts(at).find(part => part.type === 'timeZoneName')?.value ?? at.toISOString();
    const control = button(value, 'offset');
    control.addEventListener('click', () => pick(at, control));
    return control;
  });
}
