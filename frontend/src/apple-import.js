import { ApiError, handleUnauthorized } from './api.js';
import { historyDetails, memberDetails, packageLine, progressText, receiverDetails, sizeText, skippedText, uploadFailure } from './apple-import-format.js';
import { fullDateTime } from './dates.js';
import { $, setText } from './dom.js';
import { num } from './format.js';
import { language } from './i18n/index.js';
import { en, tr } from './i18n/apple.js';
import './styles/apple-import.css';

const text = language === 'en' ? en : tr;
const POLL_MS = 1000;
/** @typedef {import('./apple-import-format.js').AppleStatus} AppleStatus */
/** @typedef {import('./apple-import-format.js').PackagePage} PackagePage */

/** @param {File} file */
function send(file) {
  const contentType = /\.zip$/i.test(file.name) ? 'application/zip' : 'application/xml';
  // A File is a browser-managed request body. There is no JS copy of the export or upload timer.
  return fetch('/api/apple/import', {
    method: 'POST',
    headers: {
      'Content-Type': contentType,
      'X-HealthOS-Request': '1',
      'X-Apple-Export-Filename': encodeURIComponent(file.name),
    },
    body: file,
  });
}

/** @param {AppleStatus} report @param {(value: string) => string} date */
function paintHistory(report, date) {
  const list = $('apple-import-history');
  list.hidden = !report.imports.length;
  $('apple-import-empty').hidden = !list.hidden;
  const rows = report.imports.map(row => historyRow(row, date));
  if (rows.length === list.children.length && rows.every((row, index) => row.isEqualNode(list.children[index]))) return;
  list.replaceChildren(...rows);
}

/** @param {string} tag @param {string} className @param {string} [value] */
function historyCell(tag, className, value = '') {
  const cell = document.createElement(tag);
  cell.className = className;
  cell.textContent = value;
  return cell;
}

/** @param {AppleStatus['imports'][number]} row @param {(value: string) => string} date */
function historyRow(row, date) {
  const item = historyDetails(row, text, num, date);
  const tone = row.status === 'done' ? 'good' : row.status === 'failed' ? 'bad' : 'warning';
  const entry = historyCell('li', 'device-row');
  const main = historyCell('div', 'device-main');
  const meta = historyCell('div', 'device-meta');
  main.append(historyCell('bdi', 'device-name', item.name), historyCell('span', `dot ${tone}`, item.status));
  if (item.time) {
    const time = document.createElement('time');
    time.dateTime = item.time;
    time.textContent = item.dateLabel;
    meta.append(time);
  }
  meta.append(historyCell('span', '', item.counts));
  const skipped = skippedText(row.summary, text, num);
  if (skipped) meta.append(historyCell('span', 'apple-skipped', skipped));
  entry.append(main, meta);
  if (row.package && typeof row.package === 'object') {
    const { line, repeat } = packageLine(row.package, text, num, date);
    const contents = historyCell('div', 'apple-package-line');
    contents.append(historyCell('span', '', line));
    if (repeat) contents.append(historyCell('span', 'apple-package-repeat', repeat));
    const button = historyCell('button', 'button outline', text.showContents);
    button.setAttribute('type', 'button');
    button.dataset.importId = String(row.id);
    button.setAttribute('aria-controls', 'apple-package');
    contents.append(button);
    entry.append(contents);
  }
  return entry;
}

/** @param {PackagePage['members'][number]} member @param {string} status */
function memberRow(member, status) {
  const { name, kind, state, sizes } = memberDetails(member, status, text, num);
  const entry = historyCell('li', 'device-row');
  const main = historyCell('div', 'device-main');
  const meta = historyCell('div', 'device-meta');
  main.append(historyCell('bdi', 'device-name', name), historyCell('span', 'apple-member-state', state));
  meta.append(historyCell('span', '', `${kind} · ${sizes}`));
  entry.append(main, meta);
  return entry;
}

/** @param {PackagePage['package']} pkg */
function packageNote(pkg) {
  switch (pkg.member_list) {
    case 'capped': return pkg.member_count === null ? '' : text.membersCapped(num(pkg.members_listed), num(pkg.member_count));
    case 'too_large': return text.membersTooLarge;
    case 'unreadable': return text.membersUnreadable;
    case 'none': return text.singleXml;
    default: return '';
  }
}

/** @param {PackagePage} page */
function paintPackage({ package: pkg, status, members }) {
  const code = historyCell('code', '', pkg.sha256);
  $('apple-package-digest').replaceChildren(`${text.digestLabel}: `, code, ` · ${sizeText(pkg.byte_size, num)} · ${pkg.format.toUpperCase()}`);
  const note = packageNote(pkg);
  setText($('apple-package-note'), note);
  $('apple-package-note').hidden = !note;
  const list = $('apple-package-members');
  list.replaceChildren(...members.map(member => memberRow(member, status)));
  list.hidden = !members.length;
  const more = pkg.members_listed - members.length;
  setText($('apple-package-more'), more > 0 ? text.moreMembers(num(more)) : '');
  $('apple-package-more').hidden = more <= 0;
}

/** @param {import('./apple-import-format.js').ReceiverRow} row @param {(value: string) => string} date */
function receiverRow(row, date) {
  const item = receiverDetails(row, text, num);
  const entry = historyCell('li', 'device-row');
  const main = historyCell('div', 'device-main');
  if (row.finished_at) {
    const time = historyCell('time', '', date(row.finished_at));
    time.setAttribute('datetime', row.finished_at);
    main.append(time);
  }
  main.append(historyCell('span', `dot ${item.tone}`, item.status));
  entry.append(main);
  if (item.counts) {
    const meta = historyCell('div', 'device-meta');
    meta.append(historyCell('span', '', item.counts));
    entry.append(meta);
  }
  return entry;
}

/** @param {AppleStatus} report @param {(value: string) => string} date */
function paintReceiver(report, date) {
  const receiver = report.receiver ?? [];
  const waiting = report.pending_payloads;
  const pending = $('apple-receiver-pending');
  const last = $('apple-receiver-last');
  const list = $('apple-receiver-list');
  const rows = receiver.slice(0, 5).map(row => receiverRow(row, date));
  const pendingLabel = waiting && waiting > 0 && Number.isInteger(waiting) ? text.receiverPending(waiting, num(waiting)) : '';
  pending.hidden = !pendingLabel;
  setText(pending, pendingLabel);
  list.hidden = !rows.length;
  $('apple-receiver').hidden = list.hidden && pending.hidden;
  if (rows.length === list.children.length && rows.every((row, index) => row.isEqualNode(list.children[index]))) return;
  const latest = rows[0]?.querySelector('time');
  last.hidden = !latest;
  if (latest) last.replaceChildren(text.receiverLast(''), latest.cloneNode(true));
  else setText(last, '');
  list.replaceChildren(...rows);
}

function setupLabels() {
  setText($('apple-import-title'), text.title);
  setText($('apple-import-label'), text.choose);
  setText($('apple-import-hint'), text.file);
  setText($('apple-import-start'), text.start);
  setText($('apple-import-history-title'), text.history);
  setText($('apple-import-empty'), text.empty);
  setText($('apple-import-retry'), text.retry);
  setText($('apple-package-title'), text.packageTitle);
  setText($('apple-receiver-title'), text.receiver);
}

function importState() {
  return {
    uploading: false,
    get busy() { return Boolean(this.uploading || this.running); },
    checking: false,
    suspended: false,
    revision: 0,
    statusFailed: false,
    /** @type {AppleStatus['running']} */
    running: null,
    outcome: text.loading,
    error: '',
    timer: 0,
  };
}

/**
 * @param {ReturnType<typeof importState>} state
 */
function paintControls(state) {
  const file = $('apple-import-file');
  file.disabled = state.busy;
  const chosen = file.files?.[0];
  setText($('apple-import-filename'), chosen?.name ?? text.noFile);
  $('apple-import-start').disabled = state.busy || !chosen;
  $('apple-import-retry').hidden = !state.statusFailed;
  $('apple-import-progress').hidden = !state.busy;
  const message = state.running ? progressText(state.running, text, num) : state.uploading ? text.starting : state.outcome;
  setText($('apple-import-status'), message);
  const errors = [state.error, state.statusFailed ? text.statusFailed : ''].filter(Boolean);
  setText($('apple-import-error'), errors.join(' '));
}

/** @typedef {{request: typeof import('./api.js').request, getZone: () => string, onFinished: () => Promise<void>}} Parts */
/** @param {Parts} parts */
function packageReader(parts) {
  const block = $('apple-package');
  let selected = '';
  let revision = 0;

  /** @param {string} id */
  async function showPackage(id) {
    block.hidden = true;
    $('apple-package-members').replaceChildren();
    const current = ++revision;
    selected = selected === id ? '' : id;
    if (!selected) return;
    try {
      const page = await /** @type {Promise<PackagePage>} */ (parts.request(`/api/apple/imports/${id}/package?limit=200`));
      if (current !== revision) return;
      paintPackage(page);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      if (current !== revision) return;
      $('apple-package-digest').replaceChildren();
      $('apple-package-members').hidden = true;
      $('apple-package-more').hidden = true;
      setText($('apple-package-note'), text.packageFailed);
      $('apple-package-note').hidden = false;
    }
    block.hidden = false;
    $('apple-package-title').scrollIntoView({ block: 'nearest' });
  }
  return showPackage;
}

/** @param {Response} response @param {Parts['getZone']} getZone */
async function uploadOutcome(response, getZone) {
  /** @type {AppleStatus['imports'][number] | null} */
  let row;
  try {
    row = await response.json();
  } catch (error) {
    if (!(error instanceof SyntaxError || error instanceof TypeError)) throw error;
    return text.done;
  }
  const previous = row?.package?.previous;
  return previous ? text.doneSameFile(previous.started_at ? fullDateTime(previous.started_at, getZone()) : '') : text.done;
}

/** @param {ReturnType<typeof importState>} state @param {Parts} parts */
function statusReader(state, { request, getZone, onFinished }) {
  const panel = $('apple-import-panel');

  /** @param {AppleStatus} report */
  function accept(report) {
    const previous = state.running;
    state.running = report.running;
    state.statusFailed = false;
    if (state.outcome === text.loading) state.outcome = '';
    if (previous && !report.running && !state.uploading) {
      const finished = report.imports.find(row => row.id === previous.import_id);
      state.outcome = finished?.status === 'done' ? text.done : '';
      if (finished?.status === 'failed') state.error ||= text.failed;
      void onFinished();
    }
    paintHistory(report, value => fullDateTime(value, getZone()));
    paintReceiver(report, value => fullDateTime(value, getZone()));
  }

  function schedule() {
    window.clearTimeout(state.timer);
    if (state.busy && !panel.hidden && !state.suspended) state.timer = window.setTimeout(read, POLL_MS);
  }

  async function read() {
    window.clearTimeout(state.timer);
    if (panel.hidden || state.checking || state.suspended) return;
    state.checking = true;
    const revision = state.revision;
    try {
      const report = await /** @type {Promise<AppleStatus>} */ (request('/api/apple/status'));
      if (revision === state.revision) accept(report);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      if (revision === state.revision) {
        state.statusFailed = true;
        if (state.outcome === text.loading) state.outcome = '';
      }
    } finally {
      state.checking = false;
      paintControls(state);
    }
    // The POST may have finished while the GET held the previous snapshot.
    if (revision !== state.revision) return read();
    schedule();
  }
  return read;
}

/** @param {Parts} parts */
export function setupAppleImport(parts) {
  const panel = $('apple-import-panel');
  const file = $('apple-import-file');
  const state = importState();
  const read = statusReader(state, parts);
  const showPackage = packageReader(parts);
  const paint = () => paintControls(state);

  /** @param {File} chosen */
  async function upload(chosen) {
    if (!/\.(zip|xml)$/i.test(chosen.name)) {
      state.error = text.wrongType;
      paint();
      return;
    }
    state.uploading = true;
    state.outcome = state.error = '';
    paint();
    void read();
    try {
      const response = await send(chosen);
      handleUnauthorized(response);
      if (response.ok) {
        file.value = '';
        state.outcome = await uploadOutcome(response, parts.getZone);
        void parts.onFinished();
      } else {
        state.error = uploadFailure(response.status, text);
      }
    } catch (error) {
      if (!(error instanceof TypeError)) throw error;
      state.error = text.interrupted;
    } finally {
      if (state.outcome && state.running) state.running = null;
      state.revision++;
      state.uploading = false;
      paint();
      void read();
    }
  }

  setupLabels();
  file.addEventListener('change', paint);
  $('apple-import-form').addEventListener('submit', event => {
    event.preventDefault();
    const chosen = file.files?.[0];
    if (chosen && !state.busy) void upload(chosen);
  });
  $('apple-import-retry').addEventListener('click', read);
  $('apple-import-history').addEventListener('click', event => {
    const button = event.target instanceof Element ? event.target.closest('button[data-import-id]') : null;
    const id = button?.getAttribute('data-import-id');
    if (id) void showPackage(id);
  });
  window.addEventListener('pagehide', () => { state.suspended = true; window.clearTimeout(state.timer); });
  window.addEventListener('pageshow', () => { state.suspended = false; void read(); });
  return {
    show() { panel.hidden = false; paint(); return read(); },
    hide() { panel.hidden = true; window.clearTimeout(state.timer); },
  };
}
