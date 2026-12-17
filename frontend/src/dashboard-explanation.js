import { focusVisible } from './accessibility.js';
import { ApiError, errorText, request } from './api.js';
import { duration, num, percent } from './format.js';
import { en as metricsEn, tr as metricsTr } from './i18n/baseline.js';
import { en, tr } from './i18n/dashboard-explanation.js';
import { en as entryEn, tr as entryTr } from './i18n/explanation-entry.js';
import { language, t } from './i18n/index.js';
import { dateFormat } from './locale.js';
import { explanationQuery, matchesCell } from './explanation-session.js';

/** @typedef {import('./explanation-types').DashboardExplanation} Explanation */
/** @typedef {import('./explanation-types').Cell} Cell */
/** @typedef {import('./explanation-types').Alternative} Alternative */
/** @typedef {import('./explanation-types').Unit} Unit */
/** @typedef {keyof Explanation['history_coverage']} Scope */
/** @typedef {typeof tr} Text */
/** @typedef {{body: HTMLElement, status: HTMLElement, content: HTMLElement, close: HTMLButtonElement}} View */
/** @typedef {{cell: Cell, signal: AbortSignal, alternative: boolean, refresh: () => void}} Opened */
/** @typedef {(code: string | null | undefined, provider?: string | null) => string} Namer */
/** @typedef {{source: string | null, provider: string | null}} Origin */

const text = language === 'en' ? en : tr;
const entryText = language === 'en' ? entryEn : entryTr;
const metrics = (language === 'en' ? metricsEn : metricsTr).metrics;
const formats = {
  count: num,
  s: duration,
  bpm: (/** @type {number} */ value) => t.common.bpm(num(value)),
  ms: (/** @type {number} */ value) => t.common.ms(num(value, 1)),
  percent,
};

/** @param {number | null} value @param {Unit} unit */
export const formatExplanationValue = (value, unit) => value === null ? num(null) : formats[unit](value);

/** @param {Record<string, string>} names @param {string} code */
const vettedName = (names, code) => Object.hasOwn(names, code) ? names[code] : undefined;

/** A provider outside the vetted table is an installed plugin. @param {string | null | undefined} code */
const fromPlugin = code => Boolean(code) && vettedName(t.providerScope.providers, String(code).toLowerCase()) === undefined;

/** @param {Text} words @returns {Namer} */
const sourceNamer = words => (code, provider) => {
  if (!code) return '';
  const known = vettedName(t.devices.platforms, code);
  const alias = /^OTHER\.([a-f0-9]{4})[a-f0-9]{12}$/.exec(code)?.[1];
  return known ?? (fromPlugin(provider) ? words.pluginSource(alias) : words.otherSource(alias));
};

/** @param {Text} words @returns {Namer} */
export const providerNamer = words => code =>
  code ? vettedName(t.providerScope.providers, code.toLowerCase()) ?? words.pluginProvider : '';

/** @param {Text} words @param {string | null | undefined} code */
export const definitionName = (words, code) =>
  code ? /** @type {Record<string, string>} */ (words.definitions)[code] ?? code : '';

/**
 * @param {Explanation} record @param {Explanation['rule']} rule @param {Origin | undefined} other
 * @param {Text} words @param {Namer} name
 */
function observedRule(record, rule, other, words, name) {
  const { source, provider } = record.displayed;
  const sentence = words.rules[rule](name(source, provider), name(other?.source, other?.provider));
  return record.state === 'uncertain' ? words.amongResponded(sentence) : sentence;
}

/** The summary's rule sentence, or null where the summary states none. @param {Explanation} record @param {Text} words @param {Namer} name */
const summaryRule = (record, words, name) => record.state === 'uncertain' && record.displayed.value === null ? null :
  observedRule(record, record.rule, record.alternatives[0], words, name);

/** @param {Explanation} record @param {Text} words @param {Namer} [name] */
export function describeRule(record, words, name = sourceNamer(words)) {
  const { state, reason, displayed, google_rivals: rivals } = record;
  const live = displayed.origin_kind === 'live_plugin';
  const lines = [
    words.states[state],
    live ? words.live_plugin : null,
    summaryRule(record, words, name),
    reason && !(live && reason === 'plugin_reader_not_cached') ? words.reasons[reason] : null,
    rivals ? words.rivals(num(rivals)) : null,
  ];
  return lines.filter(line => line !== null);
}

/** @param {Explanation} page @param {number} offset */
function validPage(page, offset) {
  if (!Array.isArray(page.alternatives) || page.alternatives.length > 16 ||
    !Number.isSafeInteger(page.alternatives_total)) return false;
  const count = offset + page.alternatives.length;
  return count <= page.alternatives_total &&
    page.next_offset === (count < page.alternatives_total ? count : null) &&
    (page.alternatives.length > 0 || count === page.alternatives_total);
}

/** @param {Explanation} record @param {Explanation} page @param {number} offset */
export function appendAlternatives(record, page, offset) {
  if (record.next_offset !== offset || record.alternatives.length !== offset ||
    page.alternatives_total !== record.alternatives_total || !validPage(page, offset)) return null;
  return { ...record, alternatives: [...record.alternatives, ...page.alternatives], next_offset: page.next_offset };
}

/** @template {keyof HTMLElementTagNameMap} Tag @param {Tag} tag @param {string} [value] */
function element(tag, value) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  return node;
}

/** @param {string} title */
function section(title) {
  const root = element('section');
  root.append(element('h3', title));
  return root;
}

/** @param {string} label @param {() => void} run */
function button(label, run) {
  const node = element('button', label);
  node.type = 'button';
  node.className = 'button outline';
  node.addEventListener('click', run);
  return node;
}

/** @param {string} label @param {string} value @param {boolean} [code] */
function fact(label, value, code = false) {
  const group = element('div'), detail = element('dd');
  detail.append(code ? element('code', value) : value);
  group.append(element('dt', label), detail);
  return group;
}

const providerName = providerNamer(text);

/**
 * @param {{source: string | null, provider: string | null, definition?: string | null}} origin
 * @param {Namer} name
 */
function originFacts({ source, provider, definition }, name) {
  const facts = element('dl');
  if (source !== null) facts.append(fact(text.source, name(source, provider)));
  if (provider !== null) facts.append(fact(text.provider, providerName(provider)));
  if (definition) facts.append(fact(text.definition, definitionName(text, definition)));
  return facts;
}

/** @param {Explanation} record @param {Namer} name */
function displayedSection({ displayed, metric }, name) {
  const root = section(text.displayed);
  const value = element('dl');
  value.append(fact(metrics[metric], formatExplanationValue(displayed.value, displayed.unit)));
  root.append(value);
  if (displayed.value !== null) root.append(originFacts(displayed, name));
  return root;
}

/** @param {Explanation} record @param {Namer} name */
function ruleSection(record, name) {
  const root = section(text.selection);
  for (const line of describeRule(record, text, name)) root.append(element('p', line));
  return root;
}

/**
 * A row repeats no sentence the summary already says: with one alternative, or where every
 * alternative shares the summary's comparison, the approved sentence appears once.
 * @param {Alternative} alternate @param {Explanation} record @param {Namer} name
 * @param {string | null} sharedDefinition @param {string | null} said
 */
function alternativeItem(alternate, record, name, sharedDefinition, said) {
  const item = element('li');
  const definition = sharedDefinition ? null : alternate.definition;
  const sentence = observedRule(record, alternate.rule, alternate, text, name);
  const details = element('div');
  details.append(originFacts({ ...alternate, definition }, name));
  if (sentence !== said) {
    const why = element('p', sentence);
    why.className = 'fine-print';
    details.append(why);
  }
  item.append(element('strong', formatExplanationValue(alternate.value, record.displayed.unit)), details);
  return item;
}

/** @param {Explanation} record */
function evidenceSection({ evidence, displayed }) {
  const root = section(text.evidence);
  const live = displayed.origin_kind === 'live_plugin';
  if (live) root.append(element('p', text.liveEvidence));
  if (evidence.unavailable) {
    if (!live || evidence.unavailable !== 'plugin_reader_not_cached') root.append(element('p', text.reasons[evidence.unavailable]));
    return root;
  }
  if (!evidence.ids.length) {
    root.append(element('p', text.emptyEvidence));
    return root;
  }
  const ids = element('ul');
  for (const id of evidence.ids) {
    const item = element('li');
    item.append(evidenceLabel(id), ' ', element('code', id));
    ids.append(item);
  }
  root.append(ids);
  if (evidence.complete && evidence.ids.every(id => id.startsWith('projection.'))) {
    root.append(element('p', text.projectionOnly));
  }
  if (!evidence.complete) root.append(element('p', text.evidenceLimit(num(evidence.ids.length), num(evidence.count))));
  return root;
}

/** @param {string} id */
function evidenceLabel(id) {
  if (id.startsWith('raw.')) return text.raw;
  if (id.startsWith('projection.')) return text.projection;
  return text.witness;
}

/** @param {string} timezone */
function instantIn(timezone) {
  const format = dateFormat({
    timeZone: timezone, year: 'numeric', month: 'short', day: 'numeric',
    hour: '2-digit', minute: '2-digit', second: '2-digit', timeZoneName: 'longOffset',
  });
  return (/** @type {string} */ instant) => format.format(new Date(instant));
}

/** @type {Record<import('./explanation-types').EventKind, Scope>} */
const scopes = {
  correction: 'corrections', superseded: 'corrections', quarantine_raw: 'quarantine',
  quarantine_normalized: 'quarantine', quarantine_both: 'quarantine', sleep_main: 'sleep_choices',
  sleep_auto: 'sleep_choices', budget_cached: 'budgets', budget_history: 'budgets',
};

/**
 * @param {import('./explanation-types').ExplanationEvent} event @param {(value: string) => string} instant
 * @param {Namer} name
 */
function historyItem(event, instant, name) {
  const item = element('li');
  item.append(element('strong', text.events[event.kind]));
  item.append(element('p', event.at ? instant(event.at) : text.undated));
  const origin = originFacts(event, name);
  if (origin.childElementCount) item.append(origin);
  if (event.version !== null) item.append(element('p', text.version(num(event.version))));
  const hashes = element('dl');
  if (event.from_hash) hashes.append(fact(text.previous, event.from_hash, true));
  if (event.to_hash) hashes.append(fact(text.replacement, event.to_hash, true));
  if (hashes.childElementCount) item.append(hashes);
  if (event.interval) item.append(element('p', text.session(instant(event.interval.start), instant(event.interval.end))));
  if (event.session_key) item.append(element('code', event.session_key));
  const qualifier = text.relations[event.relation];
  if (qualifier) item.append(element('p', qualifier));
  return item;
}

/** @param {Explanation} record */
function historyCoverage(record) {
  const group = element('dl');
  const present = new Set(record.history.map(event => scopes[event.kind]));
  for (const scope of /** @type {Scope[]} */ (Object.keys(text.scopes))) {
    const coverage = record.history_coverage[scope];
    if (coverage === 'recorded' && (record.history_more || present.has(scope))) continue;
    const message = coverage === 'partial' && scope === 'quarantine' ? text.quarantineLimit :
      coverage === 'partial' && scope === 'budgets' ? text.budgetLimit : text.coverage[coverage];
    if (message) group.append(fact(text.scopes[scope], message));
  }
  group.className = 'fine-print';
  return group;
}

/** @param {NonNullable<Explanation['sleep']>} sleep @param {(value: string) => string} instant */
function sleepRole(sleep, instant) {
  const group = element('div');
  group.append(element('h4', text.scopes.sleep_choices));
  const role = sleep.main_by ? text.mainBy[sleep.main_by] : text.sleepStates[sleep.state];
  if (role) group.append(element('p', role));
  if (sleep.main_interval) group.append(element('p', text.session(instant(sleep.main_interval.start), instant(sleep.main_interval.end))));
  if (sleep.main_session_key) group.append(element('code', sleep.main_session_key));
  if (sleep.choice_stale) group.append(element('p', text.stale));
  if (sleep.main_by === 'rule') group.append(element('p', text.automatic));
  if (sleep.state === 'listed' || sleep.choice_stale) group.append(element('p', text.sleepTotal));
  return group;
}

/** @param {Explanation} record @param {Namer} name */
function historySection(record, name) {
  const root = section(text.history);
  const instant = instantIn(record.timezone);
  if (record.history.length) {
    const list = element('ol');
    list.append(...record.history.map(event => historyItem(event, instant, name)));
    root.append(list);
  }
  if (record.history_more) root.append(element('p', text.historyLimit(num(record.history.length))));
  root.append(historyCoverage(record));
  if (record.metric === 'sleep_seconds') root.append(element('p', text.quarantineWakeDayLimit));
  if (record.sleep) root.append(sleepRole(record.sleep, instant));
  return root;
}

const refusalStatus = /** @type {const} */ ({ 409: 'displayed_selection_changed', 410: 'board_unavailable', 422: 'invalid_page' });

/** @param {Cell} cell @returns {cell is Cell & {ref: string, selection_key: string}} */
function hasCapture(cell) {
  return Boolean(cell.ref && cell.selection_key && cell.ref !== 'capture_unavailable');
}

/** @param {Opened} opened @param {number} offset */
async function fetchPage({ cell, signal }, offset) {
  if (!hasCapture(cell)) {
    throw new ApiError(text.refusals.capture_unavailable, { kind: 'rejected' });
  }
  /** @type {Explanation} */
  const response = await request(`/api/dashboard/explanation?${explanationQuery(cell, offset)}`, {
    headers: { 'X-HealthOS-Board': cell.ref }, signal,
  });
  if (!matchesCell(cell, response)) {
    throw new ApiError(text.refusals.displayed_selection_changed, { kind: 'rejected', status: 409 });
  }
  if (!validPage(response, offset)) throw new ApiError(t.common.api.unexpectedResponse, { kind: 'malformed' });
  return response;
}

/** @param {HTMLElement} status @param {unknown} error @param {() => void} retry @param {Opened} opened */
function showFailure(status, error, retry, opened) {
  const http = error instanceof ApiError ? error.status : undefined;
  const code = refusalStatus[/** @type {keyof typeof refusalStatus} */ (http)];
  const needsRefresh = http === 409 || http === 410 || !hasCapture(opened.cell);
  status.textContent = code ? text.refusals[code] : error instanceof ApiError ? errorText(error) : t.common.api.unexpectedResponse;
  if (needsRefresh) status.append(' ', button(text.refresh, opened.refresh));
  else if (http !== 401 && http !== 422) status.append(' ', button(t.common.retry, retry));
}

/** @param {Explanation} first @param {Namer} name */
function alternativeRows(first, name) {
  const list = element('ol');
  list.className = 'explanation-alternatives';
  const definition = element('dl');
  let shared = first.alternatives[0]?.definition ?? null;
  if (first.alternatives.some(item => item.definition !== shared)) shared = null;
  if (shared) definition.append(fact(text.definition, definitionName(text, shared)));
  const said = summaryRule(first, text, name);
  /** @param {Explanation} record @param {Alternative[]} rows */
  const items = (record, rows) => rows.map(alternate => alternativeItem(alternate, record, name, shared, said));
  list.append(...items(first, first.alternatives));
  return {
    nodes: shared ? [definition, list] : [list],
    /** @param {Explanation} record @param {Alternative[]} page */
    appendPage(record, page) {
      if (shared && page.some(item => item.definition !== shared)) {
        shared = null;
        definition.remove();
        list.replaceChildren(...items(record, record.alternatives));
      } else {
        list.append(...items(record, page));
      }
    },
  };
}

/** @param {Explanation} first @param {Opened} opened @param {Namer} name */
function alternativesSection(first, opened, name) {
  const root = section(text.alternatives);
  const heading = /** @type {HTMLElement} */ (root.firstElementChild);
  heading.tabIndex = -1;
  if (!first.alternatives_total) {
    if (first.state === 'uncertain') root.hidden = true;
    else root.append(element('p', text.emptyAlternatives));
    return { root, heading };
  }
  let record = first, pending = false;
  const rows = alternativeRows(first, name);
  const count = element('p'), status = element('div');
  count.setAttribute('role', 'status');
  status.setAttribute('role', 'status');
  const more = button(text.showMore, loadMore);
  function updateCount() {
    count.textContent = text.alternativePage(num(record.alternatives.length), num(record.alternatives_total));
    if (record.next_offset === null && document.activeElement === more) focusVisible(heading);
    more.hidden = record.next_offset === null;
  }
  async function loadMore() {
    const offset = record.next_offset;
    if (offset === null || pending || opened.signal.aborted) return;
    pending = true;
    more.setAttribute('aria-disabled', 'true');
    status.textContent = entryText.loading;
    try {
      const page = await fetchPage(opened, offset);
      if (opened.signal.aborted) return;
      const combined = appendAlternatives(record, page, offset);
      if (!combined) throw new ApiError(t.common.api.unexpectedResponse, { kind: 'malformed' });
      record = combined;
      rows.appendPage(record, page.alternatives);
      status.replaceChildren();
      updateCount();
    } catch (error) {
      if (!opened.signal.aborted) {
        if (status.contains(document.activeElement)) focusVisible(more);
        showFailure(status, error, loadMore, opened);
      }
    } finally {
      pending = false;
      more.removeAttribute('aria-disabled');
    }
  }
  root.append(...rows.nodes, count, more, status);
  updateCount();
  return { root, heading };
}

/** @param {View} view @param {Opened} opened */
export async function showExplanation({ status, content, close }, opened) {
  async function load() {
    if (opened.signal.aborted) return;
    if (status.contains(document.activeElement)) focusVisible(close);
    status.textContent = entryText.loading;
    try {
      const record = await fetchPage(opened, 0);
      if (opened.signal.aborted) return;
      const name = sourceNamer(text);
      const alternatives = alternativesSection(record, opened, name);
      content.replaceChildren(displayedSection(record, name), ruleSection(record, name), alternatives.root,
        evidenceSection(record), historySection(record, name));
      status.replaceChildren();
      if (opened.alternative && document.activeElement === close) focusVisible(alternatives.heading);
    } catch (error) {
      if (!opened.signal.aborted) showFailure(status, error, load, opened);
    }
  }
  await load();
}
