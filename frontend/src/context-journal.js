import './styles/context-journal.css';
import { focusVisible, replaceWithFocus, setupDialog } from './accessibility.js';
import { ApiError } from './api.js';
import { actions, button, element, journalRows, labelPicker, timePicker, windowChoice } from './context-journal-form.js';
import { entryLine, newId, statementBody, windowFor } from './context-journal-format.js';
import { fullDateTime } from './dates.js';
import { $ } from './dom.js';
import { en, tr } from './i18n/context-journal.js';
import { language } from './i18n/index.js';

/** @typedef {import('./context-journal-format.js').Kind} Kind */
/** @typedef {import('./context-journal-format.js').JournalEntry} Entry */
/** @typedef {import('./context-journal-format.js').JournalLabel} Label */
/** @typedef {import('./context-journal-format.js').Precision} Precision */
/** @typedef {import('./context-journal-form.js').Action} Action */

const text = language === 'en' ? en : tr;
const API = '/api/context-journal';
const headers = { 'Content-Type': 'application/json', 'X-HealthOS-Request': '1' };

/** @param {{request: typeof import('./api.js').request, getZone: () => string}} options */
export function setupContextJournal(options) {
  /** @type {ContextJournal | undefined} */
  let journal;
  return { open: () => (journal ??= new ContextJournal(options)).open() };
}

class ContextJournal {
  /** @type {Entry[]} */
  entries = [];
  /** @type {Map<string, string>} */
  labels = new Map();
  /** @type {Entry | undefined} */
  target;
  /** @type {{control: HTMLButtonElement, timer: number} | undefined} */
  confirmation;
  saving = false;
  readSequence = 0;
  labelsReady = false;
  labelsLoading = false;

  /** @param {{request: typeof import('./api.js').request, getZone: () => string}} options */
  constructor({ request, getZone }) {
    this.request = request;
    this.getZone = getZone;
    this.view = createDialog();
    this.modal = setupDialog(this.view.dialog);
    this.rows = journalRows(text, {
      onAction: (kind, action, control) => this.recordAction(kind, action, control),
      onScore: (score, control) => this.recordRating(score, control),
    });
    this.time = timePicker(text, (kind, at, zone, control) => this.recordValue(kind, at, 'approximate', zone, control));
    this.medication = labelPicker(text, (name, control) => this.saveLabel(name, control));
    const medicationRow = this.rows.get('medication');
    medicationRow?.controls.before(this.medication.group, this.view.labelStatus);
    this.endControls = actions();
    this.rows.get('feeling_ill')?.field.append(this.endControls);
    for (const { row } of this.rows.values()) this.view.body.insertBefore(row, this.view.recent);
    this.view.cancel.addEventListener('click', () => this.cancelCorrection());
    this.view.dialog.addEventListener('close', () => this.resetOnClose());
  }

  open() {
    if (this.view.dialog.open) return;
    this.view.status.textContent = '';
    this.modal.open({ initial: this.view.close, trigger: $('context-open') });
    this.view.body.scrollTop = 0;
    void this.loadEntries();
    void this.loadLabels();
  }

  resetOnClose() {
    if (this.view.dialog.open) return;
    this.cancelCorrection(false);
    this.clearConfirmation();
    this.medication.show(this.labels, '', this.labelsReady);
    this.view.windowChoice.reset();
  }

  async loadEntries() {
    const sequence = ++this.readSequence;
    const now = new Date();
    const query = new URLSearchParams({
      start: windowFor(now, 48).start.toISOString(),
      end: new Date(now.getTime() + 10 * 60000).toISOString(),
    });
    this.view.listStatus.textContent = text.loading;
    try {
      const result = await /** @type {Promise<{entries: Entry[]}>} */ (this.request(`${API}/entries?${query}`));
      if (sequence !== this.readSequence) return;
      this.entries = result.entries.toReversed();
      this.renderEntries();
      this.view.listStatus.textContent = this.entries.length ? '' : text.empty;
    } catch (error) {
      if (sequence === this.readSequence) {
        this.view.listStatus.textContent = error instanceof ApiError && error.status === 504 ? text.readTimeout : text.readFailed;
      }
    }
  }

  async loadLabels() {
    if (this.labelsLoading) return;
    this.labelsLoading = true;
    if (!this.labelsReady) this.view.labelStatus.textContent = text.loadingLabels;
    try {
      const result = await /** @type {Promise<{labels: Label[]}>} */ (this.request(`${API}/labels`));
      for (const label of result.labels) this.labels.set(label.id, label.name);
      this.labelsReady = true;
      if (this.medication.select.value !== 'new') {
        this.medication.show(this.labels, this.medication.select.value, true);
      }
      this.view.labelStatus.textContent = '';
      this.renderEntries();
    } catch {
      this.view.labelStatus.textContent = text.labelsFailed;
    } finally {
      this.labelsLoading = false;
    }
  }

  /** @param {Kind} kind @param {Action} action @param {HTMLButtonElement} control */
  recordAction(kind, action, control) {
    if (this.saving) return;
    const now = new Date();
    const zone = this.getZone();
    if (action === 'pick') {
      this.showTimePicker(kind, control, zone, now);
    } else if (action === 'absent' || action === 'unknown') {
      const window = windowFor(now, Number(this.view.windowChoice.select.value));
      void this.saveEntry(statementBody({ kind, answer: action, zone, ...window }), control, this.target);
    } else {
      const at = action === 'now' ? now : new Date(now.getTime() - 30 * 60000);
      this.recordValue(kind, at, action === 'now' ? 'exact' : 'approximate', zone, control);
    }
  }

  /** @param {Kind} kind @param {HTMLButtonElement} trigger @param {string} zone @param {Date} now */
  showTimePicker(kind, trigger, zone, now) {
    const previous = this.target?.event_at || this.target?.window_start;
    const row = this.rows.get(kind)?.field;
    if (row) this.time.open({ kind, zone, trigger, at: previous ? new Date(previous) : now, row });
  }

  /** @param {Kind} kind @param {Date} at @param {Precision} precision @param {string} zone @param {HTMLButtonElement} control */
  recordValue(kind, at, precision, zone, control) {
    const labelId = kind === 'medication' ? this.medication.select.value : undefined;
    if (labelId === 'new') {
      focusVisible(this.medication.name);
      return;
    }
    const previousEnd = kind === 'feeling_ill' && this.target?.answer === 'value' ? this.target.window_end : null;
    const timing = kind === 'feeling_ill' ? { start: at, end: previousEnd ?? undefined } : { at };
    void this.saveEntry(statementBody({ kind, answer: 'value', zone, precision, labelId, ...timing }), control, this.target);
  }

  /** @param {number} score @param {HTMLButtonElement} control */
  recordRating(score, control) {
    const body = statementBody({ kind: 'restedness', answer: 'value', at: new Date(), score, precision: 'exact', zone: this.getZone() });
    void this.saveEntry(body, control, this.target);
  }

  /** @param {Entry} entry @param {HTMLButtonElement} control */
  closeIllness(entry, control) {
    if (!entry.window_start || !entry.precision) return;
    const body = statementBody({
      kind: 'feeling_ill', answer: 'value', zone: entry.timezone, precision: entry.precision,
      start: entry.window_start, end: new Date(),
    });
    void this.saveEntry(body, control, entry);
  }

  /** @param {Entry} entry */
  beginCorrection(entry) {
    if (this.saving) return;
    this.cancelCorrection(false);
    this.clearConfirmation();
    this.target = entry;
    for (const [kind, { field }] of this.rows) field.disabled = kind !== entry.kind;
    const row = this.rows.get(entry.kind);
    row?.title.after(this.view.correction);
    this.view.correctionText.textContent = text.correcting(text.kinds[entry.kind]);
    this.view.correction.hidden = false;
    if (entry.kind === 'medication') this.medication.show(this.labels, entry.label_id ?? '', this.labelsReady);
    this.renderEndControls();
    focusVisible(this.view.cancel);
  }

  cancelCorrection(restoreFocus = true) {
    const previous = this.target;
    this.target = undefined;
    this.time.hide(this.view.dialog.open);
    this.view.correction.hidden = true;
    for (const { field } of this.rows.values()) field.disabled = false;
    if (previous?.kind === 'medication') this.medication.show(this.labels, '', this.labelsReady);
    this.renderEndControls();
    if (restoreFocus && previous) focusVisible(this.rows.get(previous.kind)?.controls.firstElementChild);
  }

  /** @param {ReturnType<typeof statementBody>} body @param {HTMLButtonElement} control @param {Entry} [target] */
  async saveEntry(body, control, target) {
    const path = target ? `/entries/${target.id}/correct` : '/entries';
    await this.post(path, body, control, text.saved, async () => {
      this.cancelCorrection(false);
      await this.loadEntries();
    });
  }

  /** @param {string} name @param {HTMLButtonElement} control */
  async saveLabel(name, control) {
    await this.post('/labels', { kind: 'medication', name }, control, text.saved, (/** @type {Label} */ label) => {
      this.labels.set(label.id, label.name);
      this.medication.show(this.labels, this.view.dialog.open ? label.id : '', this.labelsReady);
      focusVisible(this.medication.select);
      this.renderEntries();
    });
  }

  /** @param {Entry} entry @param {HTMLButtonElement} control */
  async withdraw(entry, control) {
    if (this.saving) return;
    if (this.confirmation?.control !== control) {
      this.clearConfirmation();
      control.textContent = text.confirm;
      this.confirmation = { control, timer: window.setTimeout(() => this.clearConfirmation(), 4000) };
      return;
    }
    this.clearConfirmation();
    const body = { id: newId(), timezone: this.getZone() };
    await this.post(`/entries/${entry.id}/withdraw`, body, control, text.withdrawn, async () => {
      if (this.target?.id === entry.id) this.cancelCorrection(false);
      await this.loadEntries();
    });
  }

  clearConfirmation() {
    if (!this.confirmation) return;
    const { control, timer } = this.confirmation;
    window.clearTimeout(timer);
    control.textContent = text.withdraw;
    this.confirmation = undefined;
  }

  /**
   * @template T
   * @param {string} path @param {object} body @param {HTMLButtonElement} control @param {string} success
   * @param {(result: T) => void | Promise<void>} saved
   */
  async post(path, body, control, success, saved) {
    if (this.saving) return;
    this.saving = true;
    control.disabled = true;
    this.view.status.textContent = '';
    try {
      const result = await /** @type {Promise<T>} */ (this.request(API + path, { method: 'POST', headers, body: JSON.stringify(body) }))
        .catch(error => {
          const status = error instanceof ApiError ? error.status : undefined;
          this.view.status.textContent = status === 422 || status === 409 || status === 404 ? text.errors[status] : text.errors.other;
          return undefined;
        });
      if (result === undefined) return;
      this.view.status.textContent = success;
      await saved(result);
    } finally {
      control.disabled = false;
      this.saving = false;
      if (document.activeElement === document.body) focusVisible(control);
    }
  }

  renderEntries() {
    this.clearConfirmation();
    const zone = this.getZone();
    const { list, recentTitle } = this.view;
    replaceWithFocus(list, () => list.replaceChildren(...this.entries.map(entry => this.entryRow(entry, zone))), () => recentTitle);
    this.renderEndControls();
  }

  /** @param {Entry} entry @param {string} zone */
  entryRow(entry, zone) {
    const row = element('li');
    row.dataset.entryId = entry.id;
    const label = entry.label_id ? this.labels.get(entry.label_id) ?? text.labelUnavailable : undefined;
    const line = element('p', entryLine({ ...entry, label }, text, zone));
    const correct = button(text.correct, 'correct');
    correct.addEventListener('click', () => this.beginCorrection(entry));
    const withdraw = button(text.withdraw, 'withdraw');
    withdraw.addEventListener('click', () => void this.withdraw(entry, withdraw));
    row.append(line, actions(correct, withdraw));
    return row;
  }

  renderEndControls() {
    const open = this.entries.filter(entry => entry.kind === 'feeling_ill' &&
      entry.answer === 'value' && entry.window_start && !entry.window_end && (!this.target || this.target.id === entry.id));
    this.endControls.replaceChildren(...open.map(entry => {
      const control = button(text.ended, 'ended');
      const start = fullDateTime(/** @type {string} */ (entry.window_start), entry.timezone);
      control.setAttribute('aria-label', text.endFrom(start));
      if (open.length > 1) control.textContent = text.endFrom(start);
      control.addEventListener('click', () => this.closeIllness(entry, control));
      return control;
    }));
  }
}

function createDialog() {
  const dialog = element('dialog');
  dialog.id = 'context-journal-dialog';
  const heading = element('header');
  heading.className = 'dialog-heading';
  const title = element('h2', text.title);
  title.id = 'context-journal-title';
  const close = button(text.close, 'close');
  close.addEventListener('click', () => dialog.close());
  heading.append(title, close);
  dialog.setAttribute('aria-labelledby', title.id);

  const status = element('p');
  status.className = 'journal-status';
  status.setAttribute('role', 'status');
  const labelStatus = element('p');
  labelStatus.setAttribute('role', 'status');
  const body = element('div');
  body.className = 'journal-body';
  const window = windowChoice(text);
  const recent = element('section');
  recent.className = 'journal-recent';
  const recentTitle = element('h3', text.recent);
  recentTitle.tabIndex = -1;
  const listStatus = element('p');
  listStatus.setAttribute('role', 'status');
  const list = element('ul');
  recent.append(recentTitle, listStatus, list);
  const correctionText = element('span');
  correctionText.setAttribute('role', 'status');
  const cancel = button(text.cancel, 'cancel-correction');
  const correction = actions(correctionText, cancel);
  correction.hidden = true;
  body.append(element('p', text.intro), window.label, recent);
  dialog.append(heading, status, body);
  document.body.append(dialog);
  return { dialog, body, close, status, labelStatus, windowChoice: window, listStatus, list, recent, recentTitle, correction, correctionText, cancel };
}
