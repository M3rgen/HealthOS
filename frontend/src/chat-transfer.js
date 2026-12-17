import { civilRange } from './dates.js';
import { num } from './format.js';
import { t } from './i18n/index.js';
import { archiveRepresentations, chunkBytes, paintArchiveDetails, paintArchiveNotice } from './i18n/umay-archive.js';
import { scopeLines } from './provider-scope.js';

const { states, actions, counts } = t.transfer;

/**
 * @template {keyof HTMLElementTagNameMap} K
 * @param {K} tag @param {string} text @param {Element} parent @param {string} [className]
 */
function node(tag, text, parent, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  parent.append(element);
  return element;
}

// The API's yyyy-mm-dd bounds (or null) in the interface language.
/** @param {{first?: string|null, last?: string|null} | null | undefined} value */
function range(value) {
  if (!value) return t.transfer.none;
  const dated = [value.first, value.last].every(day => /^\d{4}-\d{2}-\d{2}$/.test(day ?? ''));
  return dated ? civilRange(/** @type {string} */ (value.first), /** @type {string} */ (value.last)) : `${value.first} – ${value.last}`;
}

/** @param {Record<string, number | undefined>} values */
function countText(values) {
  return Object.entries(counts).map(([key, label]) => t.transfer.count(label, num(values[key] ?? 0))).join(' · ');
}

/** @param {import('./ui-types').TransferCall} call @param {HTMLElement} body */
function showArchiveCounts(call, body) {
  const values = call.by_representation;
  if (!values) return;
  const representations = Object.entries(archiveRepresentations)
    .filter(([kind]) => (values[kind] ?? 0) > 0)
    .map(([kind, label]) => t.transfer.count(label, num(values[kind])));
  if (representations.length) node('p', representations.join(' · '), body);
  if (call.by_provider || values.filtered_json) {
    const labels = node('div', '', body);
    paintArchiveDetails(labels, call, range);
  }
  if (call.response_bytes !== undefined) node('p', t.transfer.payloadBytes(num(call.response_bytes)), body);
  if (call.chunk_bytes) node('p', chunkBytes(num(call.chunk_bytes)), body);
}

/**
 * @param {import('./ui-types').TransferReceipt} event @param {HTMLElement} notice
 * @param {HTMLElement} sampleNotice @param {HTMLElement} sampleTotals
 */
function showNotice(event, notice, sampleNotice, sampleTotals) {
  if (event.calls.some(call => call.by_provider)) {
    paintArchiveNotice(event, notice, sampleNotice, sampleTotals);
    return;
  }
  const healthSent = Object.keys(counts).some(key => key !== 'metadata_items' && event.counts[key] > 0) ||
    event.calls.some(call => (call.chunk_bytes ?? 0) > 0 || (call.by_representation?.filtered_json ?? 0) > 0);
  const pluginSent = event.calls.some(call => call.action === 'plugin_tool');
  notice.textContent = pluginSent ? [healthSent && t.transfer.healthSent, t.transfer.pluginSent].filter(Boolean).join(' ') :
    healthSent ? t.transfer.healthSent :
    event.calls.length ? t.transfer.metadataOnly : t.transfer.nothingSent;
}

// Kept beside this turn's question and answers; never stored or reused by a new socket.
/** @param {HTMLElement} container */
function buildView(container) {
  const details = node('details', '', container, 'chat-transfer');
  const title = node('summary', '', details);
  const body = node('div', '', details, 'chat-transfer-body');
  body.setAttribute('data-scroll-focus', '');
  body.setAttribute('role', 'region');
  body.setAttribute('aria-label', t.transfer.region);
  const totals = node('p', '', body), notice = node('p', '', body), failure = node('p', '', body);
  const sampleNotice = node('p', '', body), sampleTotals = node('p', '', body);
  sampleNotice.hidden = sampleTotals.hidden = true;
  node('p', t.transfer.fieldLegend, body);
  return { details, title, body, totals, notice, failure, sampleNotice, sampleTotals };
}

/** @param {HTMLElement} container */
export function createTransfer(container) {
  /** @type {ReturnType<typeof buildView> | null} */
  let view = null;
  let shownCalls = 0;
  /** @param {import('./ui-types').TransferReceipt} event */
  return function update(event) {
    view ??= buildView(container);
    const { title, body, totals, notice, failure, sampleNotice, sampleTotals } = view;
    title.textContent = t.transfer.title(/** @type {Record<string, string>} */ (states)[event.status] ?? states.failed);
    totals.textContent = countText(event.counts);
    showNotice(event, notice, sampleNotice, sampleTotals);
    failure.hidden = !event.failed_sends;
    failure.textContent = t.transfer.failedSends(num(event.failed_sends));
    event.calls.slice(shownCalls).forEach((/** @type {import('./ui-types').TransferCall} */ call, /** @type {number} */ offset) => {
      const index = shownCalls + offset;
      node('h3', `${index + 1}. ${/** @type {Record<string, string>} */ (actions)[call.action] ?? actions.invalid}${call.outcome === 'refused' ? t.transfer.refused : ''}`, body);
      if (call.action === 'plugin_tool') {
        node('p', String(call.tool ?? ''), body);
        node('p', t.umay.destination + ' · ' + String(call.destination ?? ''), body);
        node('p', t.transfer.payloadBytes(num(call.response_bytes ?? 0)), body);
        return;
      }
      node('p', countText(call.counts), body);
      showArchiveCounts(call, body);
      scopeLines(call.provider_scope, t.providerScope).forEach(line => node('p', line, body));
      node('p', t.transfer.window(range(call.requested), call.timezone), body);
      node('p', t.transfer.dataDates(range(call.data_dates)), body);
      if (call.profile_dates) node('p', t.transfer.profileDates(range(call.profile_dates)), body);
      if (call.metadata_dates) node('p', t.transfer.metadataDates(range(call.metadata_dates)), body);
      if (call.source_timezones.length) node('p', t.transfer.sourceTimezones(call.source_timezones.join(', ')), body);
      const fields = node('details', '', body, 'chat-transfer-fields');
      node('summary', t.transfer.fields(num(call.fields.length)), fields);
      const list = node('ul', '', fields);
      list.setAttribute('data-scroll-focus', '');
      list.setAttribute('role', 'region');
      list.setAttribute('aria-label', t.transfer.fieldsRegion(index + 1));
      call.fields.forEach((/** @type {string} */ field) => node('li', field, list));
    });
    shownCalls = event.calls.length;
  };
}
