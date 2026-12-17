import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import fixtures from '../../frontend/preview/fixtures.cjs';

const src = '../../frontend/src/';
const detail = () => import(`${src}dashboard-explanation.js`);
const session = () => import(`${src}explanation-session.js`);
const bindings = () => import(`${src}explanation-board.js`);
const board = value => ({ timezone: 'UTC', selection_key: 'a'.repeat(16),
  days: [{ date: '2026-10-16', steps: value }] });

test('both locales cover the response codes and every refusal', async () => {
  const { tr, en } = await import(`${src}i18n/dashboard-explanation.js`);
  const model = readFileSync(new URL('../../app/schemas/dashboard_explanation.py', import.meta.url), 'utf8');
  const codes = name => [...model.match(new RegExp(`type ${name} = Literal\\[([^\\]]+)\\]`))[1]
    .matchAll(/"([^"]+)"/g)].map(([, code]) => code);
  // Every measurement definition the server can send has a readable name in both languages.
  const contract = readFileSync(new URL('../../app/core/plugin_health_contract.py', import.meta.url), 'utf8');
  const definitions = (source, name) => [...source.match(new RegExp(`${name} = Literal\\[([^\\]]+)\\]`))[1]
    .matchAll(/"([^"]+)"/g)].map(([, code]) => code);
  const check = (dictionary, keys) => {
    assert.deepEqual(Object.keys(dictionary).sort(), [...keys].sort());
    for (const value of Object.values(dictionary)) assert(value === null || value.length || typeof value === 'function');
  };
  for (const locale of [tr, en]) {
    check(locale.rules, [...codes('Comparison'), 'empty', 'single']);
    check(locale.reasons, [...codes('Incomplete'), 'no_selected_measurement']);
    check(locale.states, ['selected', 'empty', 'displaced', 'uncertain']);
    check(locale.events, codes('EventKind'));
    check(locale.relations, codes('Relation'));
    check(locale.coverage, codes('Coverage'));
    check(locale.sleepStates, ['listed', 'none', 'daily_total_only', 'over_limit']);
    check(locale.mainBy, ['rule', 'user']);
    check(locale.refusals, ['capture_unavailable', 'board_unavailable', 'displayed_selection_changed', 'invalid_page']);
    check(locale.definitions, [...definitions(contract, 'DailyDefinition'), 'estimated_asleep_duration']);
  }
  assert.equal(tr.rules.stable_tie(), 'Kaynak kodu ve öncelik aynı. Okuma sırasında önce gelen kayıt seçildi.');
  assert.equal(en.rules.stable_tie(), 'The source code and priority match. The first observation in read order was selected.');
});

test('missing is a dash, measured zero gets the unit, and uncertainty never asserts emptiness', async () => {
  const { formatExplanationValue, describeRule } = await detail();
  const { tr, en } = await import(`${src}i18n/dashboard-explanation.js`);
  for (const unit of ['count', 's', 'bpm', 'ms', 'percent']) {
    assert.equal(formatExplanationValue(null, unit), '—');
    assert.match(formatExplanationValue(0, unit), /0/);
  }
  for (const text of [tr, en]) {
    const record = { state: 'uncertain', reason: 'input_budget_exceeded', rule: 'empty',
      displayed: { value: null, source: null, origin_kind: null }, google_rivals: null, alternatives: [] };
    assert.deepEqual(describeRule(record, text), [text.states.uncertain, text.reasons.input_budget_exceeded]);
    assert.deepEqual(describeRule({ ...record, state: 'empty', reason: 'no_selected_measurement' }, text),
      [text.rules.empty()]);
    assert.deepEqual(describeRule({ ...record, displayed: { value: 0, source: 'SYNTHETIC', origin_kind: 'live_plugin' },
      rule: 'single' }, text), [text.states.uncertain, text.live_plugin, text.amongResponded(text.rules.single(text.otherSource())),
      text.reasons.input_budget_exceeded]);
  }
});

test('board headers bind to the exact reply and an opener keeps the originating board through repaint', async () => {
  const { requestExplanationBoard, getBoardRef } = await bindings();
  const { bindCell, explanationQuery, matchesCell } = await session();
  const week = board(0), month = board(86);
  const refs = ['1'.repeat(32), '2'.repeat(32)];
  const request = async (url, options, timeout, headers) => {
    const weekly = url.endsWith('days=7');
    assert.equal(options.headers['X-HealthOS-Explain'], '1');
    assert.equal(timeout, weekly ? 75000 : undefined);
    const body = weekly ? week : month;
    headers(new Headers({ 'X-HealthOS-Board': refs[weekly ? 0 : 1] }), body);
    return body;
  };
  const received = await requestExplanationBoard(request, '/api/dashboard?days=7', 75000);
  const opened = bindCell(received, getBoardRef(received), week.days[0].date, 'steps');
  assert.equal(await requestExplanationBoard(request, '/api/dashboard?days=31'), month);
  const monthly = bindCell(month, getBoardRef(month), month.days[0].date, 'steps');
  assert.equal(opened.ref, refs[0]);
  assert.equal(monthly.ref, refs[1]);
  assert.equal(opened.value, 0);
  assert.equal(monthly.value, 86);
  const query = explanationQuery(opened, 16);
  assert.equal(query.get('offset'), '16');
  assert.equal(query.get('selection_key'), week.selection_key);
  assert(!query.toString().includes(refs[0]));
  const reply = { ...Object.fromEntries(query), displayed: { value: 0 } };
  assert(matchesCell(opened, reply));
  assert(!matchesCell(monthly, reply));
  assert(!matchesCell(opened, { ...reply, displayed: { value: null } }));
  assert(!matchesCell(opened, { ...reply, timezone: 'Etc/UTC' }));
});

test('pagination appends only the ordered alternative slice and preserves evidence and history', async () => {
  const { appendAlternatives } = await detail();
  const history = [{ kind: 'correction' }], evidence = { ids: ['raw.synthetic.one'] };
  const one = { source: 'HEALTH_KIT', provider: 'GOOGLE', value: 0 };
  const two = { source: 'HEALTH_KIT', provider: 'APPLE', value: 0 };
  const first = { alternatives: [one], alternatives_total: 2, next_offset: 1, evidence, history };
  const second = { ...first, alternatives: [two], next_offset: null, evidence: {}, history: [] };
  const combined = appendAlternatives(first, second, 1);
  assert.deepEqual(combined.alternatives, [one, two]);
  assert.equal(combined.history, history);
  assert.equal(combined.evidence, evidence);
  assert.equal(combined.next_offset, null);
  assert.equal(appendAlternatives(combined, second, 1), null);
  assert.equal(appendAlternatives(first, { ...second, next_offset: 1 }, 1), null);
});

test('import failure can retry, while closing or another opener invalidates pending replies', async () => {
  const { createExplanationIntent } = await session();
  let resolve;
  let loads = 0;
  const controller = createExplanationIntent(() => {
    loads++;
    if (loads === 1) return Promise.reject(new Error('chunk unavailable'));
    return new Promise(done => { resolve = done; });
  });
  const first = controller.begin();
  await assert.rejects(controller.load(), /chunk unavailable/);
  const second = controller.begin();
  assert(first.signal.aborted);
  const loading = controller.load();
  const third = controller.begin();
  assert(second.signal.aborted);
  assert(!third.signal.aborted);
  resolve({ render: true });
  assert.equal(await loading, await controller.load());
  controller.cancel();
  assert(third.signal.aborted);
  assert.equal(loads, 2);
});

test('shared mock follows the board binding for empty readings and individual HRV definitions', () => {
  const capture = fixtures.explanationMock();
  const opts = new URLSearchParams({ days: '7', timezone: 'UTC' });
  const request = headers => ({ headers: () => headers });
  const boardReply = data => capture.board(request({ 'x-healthos-explain': '1' }), data);
  const read = ({ json, headers }, day, metric) => capture.detail(request({ 'x-healthos-board': headers['X-HealthOS-Board'] }),
    new URLSearchParams({ day, metric, timezone: json.timezone, selection_key: json.selection_key }));
  const absent = boardReply(fixtures.scenario('empty').dashboard(opts));
  const empty = read(absent, absent.json.days[0].date, 'steps').json;
  assert.equal(empty.state, 'empty');
  assert.equal(empty.displayed.value, null);
  assert.equal(empty.displayed.source, null);
  assert.equal(empty.displayed.provider, null);
  assert.deepEqual(empty.evidence.ids, []);
  const hrv = boardReply(fixtures.scenario('sdnn').dashboard(opts));
  const response = read(hrv, hrv.json.days[1].date, 'hrv_ms').json;
  assert.deepEqual(response.alternatives.map(row => row.definition), ['RMSSD', 'SDNN']);
});

class Element {
  children = [];
  dataset = {};
  attributes = new Map();
  listeners = new Map();

  constructor(tag) { this.tag = tag; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  get childElementCount() { return this.children.filter(child => child instanceof Element).length; }
  get firstElementChild() { return this.children.find(child => child instanceof Element); }
  get textContent() { return this.children.map(child => child instanceof Element ? child.textContent : child).join(''); }
  set textContent(value) { this.replaceChildren(value); }
  contains(node) { return this === node; }
  getAttribute(name) { return this.attributes.get(name); }
  setAttribute(name, value) { this.attributes.set(name, value); }
  removeAttribute(name) { this.attributes.delete(name); }
  addEventListener(name, callback) { this.listeners.set(name, callback); }
}

/** Every rendered fact as [term, value], in document order. */
function facts(node) {
  if (!(node instanceof Element)) return [];
  const [term, value] = node.children;
  if (node.tag === 'div' && term?.tag === 'dt' && value?.tag === 'dd') return [[term.textContent, value.textContent]];
  return node.children.flatMap(facts);
}

function installGlobals(t, values) {
  for (const [name, value] of Object.entries(values)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, name, original);
      else delete globalThis[name];
    });
  }
}

function viewFixture(t) {
  installGlobals(t, {
    document: { createElement: tag => new Element(tag), querySelectorAll: () => [], documentElement: {} },
  });
  return { status: new Element('div'), content: new Element('div'), close: new Element('button') };
}

const day = '2026-10-16';
const reference = '1'.repeat(32);
const alias = hash => `OTHER.${hash}`;
const syntheticLabel = 'Synthetic 42@Example.Invalid';
const alternative = (source, provider, value, rule = 'configured', definition = 'daily_step_total') =>
  ({ source, provider, value, rule, definition });
const replyFor = (cell, displayed, alternatives) => ({
  ...cell, selection_key: cell.selection_key, state: 'selected', reason: null, rule: alternatives[0].rule,
  displayed: { ...displayed, unit: 'count', origin_kind: 'core' }, google_rivals: null,
  alternatives, alternatives_total: alternatives.length, next_offset: null,
  evidence: { ids: [], unavailable: null }, history: [], history_more: false, sleep: null,
  history_coverage: { corrections: 'recorded', quarantine: 'partial', sleep_choices: 'inapplicable', budgets: 'unavailable' },
});
const open = cell => ({ cell, signal: new AbortController().signal, alternative: false, refresh() {} });

test('rendered winner and loser use alias prefixes and vetted names, even with account-shaped board labels', async t => {
  const { bindCell } = await session();
  const { showExplanation, providerNamer, definitionName } = await detail();
  const { tr, en } = await import(`${src}i18n/dashboard-explanation.js`);
  const view = viewFixture(t);
  const known = alternative('HEALTH_KIT', 'APPLE', 40);
  const winner = alternative(alias('965f89546b1eb125'), 'GOOGLE', 57, 'unlisted_name');
  const loser = alternative(alias('8b0fb7aecbfa5124'), 'GOOGLE', 60, 'unlisted_name');
  const snapshot = board(winner.value);
  const row = snapshot.days[0];
  row.sources = { steps: { source: 'INVENTED_SENSOR', label: syntheticLabel, alternatives: [
    { ...loser, label: syntheticLabel }, { ...known, label: 'Ignored board label' },
  ] } };
  const cell = bindCell(snapshot, reference, day, 'steps');
  const record = replyFor(cell, winner, [loser, known]);
  t.mock.method(globalThis, 'fetch', async () => Response.json(record));
  await showExplanation(view, open(cell));
  const rendered = view.content.textContent;
  assert.ok(rendered.includes('Başka kaynak · 965f'));
  assert.ok(rendered.includes('Başka kaynak · 8b0f'));
  assert.ok(rendered.includes('Apple Sağlık'));
  assert.ok(rendered.includes('Google Health'));
  assert.ok(!rendered.includes(syntheticLabel));
  assert.ok(!rendered.includes('Ignored board label'));
  // Each provider field on its own: the displayed value, then the two other sources in order.
  const named = term => facts(view.content).filter(([label]) => label === term).map(([, value]) => value);
  assert.deepEqual(named(tr.provider), ['Google Health', 'Google Health', 'Apple Sağlık']);
  assert.deepEqual(named(tr.source), ['Başka kaynak · 965f', 'Başka kaynak · 8b0f', 'Apple Sağlık']);

  for (const words of [tr, en]) {
    const provider = providerNamer(words);
    assert.equal(provider(alias('0'.repeat(16))), words.pluginProvider);
    assert.equal(provider('UNKNOWN_CODE'), words.pluginProvider);
    assert.equal(definitionName(words, 'daily_step_total'), words.definitions.daily_step_total);
    assert.equal(definitionName(words, 'unknown_definition'), 'unknown_definition');
  }
});

test('mounting folded alternatives never reads the board source collections for each trigger', async t => {
  const hooks = registerHooks({
    load(url, context, next) {
      if (url.endsWith('/styles/dashboard-explanation.css')) return { format: 'module', source: '', shortCircuit: true };
      return next(url, context);
    },
  });
  t.after(() => hooks.deregister());
  const { paint } = await import(`${src}explanation-entry.js`);
  const snapshot = board(57), size = 64;
  let collectionReads = 0;
  const alternatives = Array.from({ length: size }, (_, i) => ({ source: `SYNTHETIC_${i}`, label: syntheticLabel, value: i }));
  snapshot.days[0].sources = { steps: { source: 'FITBIT', get alternatives() { collectionReads++; return alternatives; } } };
  const buttons = alternatives.map((_, i) => Object.assign(new Element('button'), {
    dataset: { explain: 'steps', explainAlternative: String(i) }, closest: () => ({ dataset: { key: day } }),
  }));
  const root = new Element('tbody');
  root.querySelectorAll = selector => selector === '.source-alternatives' ? [{ querySelectorAll: () => buttons }] : [];
  installGlobals(t, { document: { getElementById: () => root }, HTMLElement: Element, HTMLButtonElement: Element });
  paint('history', snapshot, reference, () => {});
  assert.equal(buttons.filter(button => button.getAttribute('aria-haspopup') === 'dialog').length, size);
  assert.equal(collectionReads, 0);
});

async function bilingualViews(t) {
  const turkishView = await detail();
  installGlobals(t, { localStorage: { getItem: key => key === 'healthos.language' ? 'en' : null } });
  // Load a second copy of the view with its own locale module, like opening an English tab.
  const hooks = registerHooks({
    resolve(specifier, context, next) {
      if (specifier === './i18n/index.js' && context.parentURL?.endsWith('?english')) {
        return next(specifier + '?english', context);
      }
      return next(specifier, context);
    },
  });
  t.after(() => hooks.deregister());
  const { tr, en } = await import(`${src}i18n/dashboard-explanation.js`);
  const englishView = await import(`${src}dashboard-explanation.js?english`);
  return [[turkishView, tr], [englishView, en]];
}

test('uncertain alternatives use both approved comparisons on their own pages in Turkish and English', async t => {
  const view = viewFixture(t);
  const { bindCell } = await session();
  const cell = bindCell(board(57), reference, day, 'steps');
  const winner = alternative('FITBIT', 'GOOGLE', 57);
  const first = Array.from({ length: 16 }, (_, i) => alternative('GARMIN', 'GARMIN', 40 + i));
  const later = alternative('FIT', 'FIT', 39, 'fit_last');
  const record = { ...replyFor(cell, winner, first), state: 'uncertain', reason: 'plugin_reader_not_cached',
    alternatives_total: 17, next_offset: 16 };
  const page = { ...record, alternatives: [later], next_offset: null };
  const offsets = [];
  t.mock.method(globalThis, 'fetch', async url => {
    const offset = new URL(url, 'http://localhost').searchParams.get('offset');
    offsets.push(offset);
    return Response.json(offset === '0' ? record : page);
  });
  for (const [viewModule, words] of await bilingualViews(t)) {
    await viewModule.showExplanation(view, open(cell));
    const section = view.content.children[2];
    const list = section.children.find(node => node.tag === 'ol');
    const more = section.children.find(node => node.tag === 'button');
    assert.equal(list.children.length, 16);
    const firstSentence = words.amongResponded(words.rules.configured('Fitbit', 'Garmin'));
    const laterSentence = words.amongResponded(words.rules.fit_last());
    // The sixteen rows share the summary's comparison: the sentence is said once, in the summary.
    const rule = view.content.children[1];
    assert.deepEqual(rule.children.slice(1).map(node => node.textContent),
      [words.states.uncertain, firstSentence, words.reasons.plugin_reader_not_cached]);
    for (const row of list.children) assert.equal(row.children[1].children.length, 1);
    assert.equal(view.content.textContent.split(firstSentence).length - 1, 1);
    assert.ok(!section.textContent.includes(laterSentence));
    await more.listeners.get('click')();
    assert.equal(list.children.length, 17);
    // A different comparison on a later page keeps its own sentence on its row.
    assert.equal(list.children[16].children[1].children[1].textContent, laterSentence);
    assert.equal(view.content.textContent.split(firstSentence).length - 1, 1);
    assert.equal(section.textContent.split(words.definitions.daily_step_total).length - 1, 1);
    const shared = section.children.find(node => node.tag === 'dl');
    assert.equal(shared.textContent, words.definition + words.definitions.daily_step_total);
  }
  assert.deepEqual(offsets, ['0', '16', '0', '16']);
});

test('a single alternative states the approved rule once, and only distinct sentences stay on rows', async t => {
  const view = viewFixture(t);
  const { bindCell } = await session();
  const cell = bindCell(board(57), reference, day, 'steps');
  const winner = alternative('FITBIT', 'GOOGLE', 57);
  const cases = [
    // One alternative: the summary's sentence is the row's sentence.
    { rows: [alternative('HEALTH_KIT', 'APPLE', 40)], kept: [] },
    // Same rule, same named source through two providers (screenshot 4 of goal 1.4): said once.
    { rows: [alternative('HEALTH_KIT', 'GOOGLE', 41), alternative('HEALTH_KIT', 'APPLE', 40)], kept: [] },
    // Same rule against another source: a different sentence, so its row keeps it.
    { rows: [alternative('HEALTH_KIT', 'APPLE', 40), alternative('GARMIN', 'GARMIN', 39)], kept: [1] },
  ];
  for (const [viewModule, words] of await bilingualViews(t)) {
    const names = { HEALTH_KIT: words === (await import(`${src}i18n/dashboard-explanation.js`)).tr ? 'Apple Sağlık' : 'Apple Health', GARMIN: 'Garmin' };
    for (const { rows, kept } of cases) {
      t.mock.method(globalThis, 'fetch', async () => Response.json(replyFor(cell, winner, rows)));
      await viewModule.showExplanation(view, open(cell));
      const summary = words.rules.configured('Fitbit', names.HEALTH_KIT);
      assert.deepEqual(view.content.children[1].children.slice(1).map(node => node.textContent), [summary]);
      assert.equal(view.content.textContent.split(summary).length - 1, 1);
      const list = view.content.children[2].children.find(node => node.tag === 'ol');
      const sentences = list.children.map(row => row.children[1].children[1]?.textContent ?? null);
      assert.deepEqual(sentences, rows.map((row, i) => kept.includes(i) ? words.rules.configured('Fitbit', names[row.source]) : null));
      t.mock.restoreAll();
    }
  }
});

test('a plugin\'s source reads as a plugin source, never by its account-shaped label', async t => {
  const view = viewFixture(t);
  const { bindCell } = await session();
  const plugin = alias('fedcba0987654321');
  const winner = alternative(alias('144b0a1e2c3d4f50'), plugin, 57, 'unlisted_name');
  const loser = alternative(alias('8b0fb7aecbfa5124'), plugin, 40, 'configured');
  const core = alternative(alias('965f89546b1eb125'), 'GOOGLE', 39, 'configured');
  const snapshot = board(winner.value);
  snapshot.days[0].sources = { steps: { source: 'INVENTED_SENSOR', label: syntheticLabel, alternatives: [
    { ...loser, label: syntheticLabel }, { ...core, label: syntheticLabel },
  ] } };
  const cell = bindCell(snapshot, reference, day, 'steps');
  const record = { ...replyFor(cell, winner, [loser, core]), history: [{ kind: 'correction', relation: 'contributor',
    provider: plugin, source: winner.source, at: null, version: 1, from_hash: null, to_hash: null, session_key: null, interval: null }] };
  for (const [viewModule, words, expected] of (await bilingualViews(t)).map(([module, words], i) => [module, words,
    i ? ['Plugin source · 144b', 'Plugin source · 8b0f', 'Other source · 965f', 'Plugin source · 144b'] :
      ['Eklenti kaynağı · 144b', 'Eklenti kaynağı · 8b0f', 'Başka kaynak · 965f', 'Eklenti kaynağı · 144b']])) {
    t.mock.method(globalThis, 'fetch', async () => Response.json(record));
    await viewModule.showExplanation(view, open(cell));
    const named = term => facts(view.content).filter(([label]) => label === term).map(([, value]) => value);
    assert.deepEqual(named(words.source), expected);
    assert.deepEqual(named(words.provider), [words.pluginProvider, words.pluginProvider, 'Google Health', words.pluginProvider]);
    assert.equal(words.pluginSource('144b'), expected[0]);
    // The rule sentences name the sources the same way.
    assert.deepEqual(view.content.children[1].children.slice(1).map(node => node.textContent),
      [words.rules.configured(expected[0], expected[1])]);
    const rendered = view.content.textContent;
    assert.ok(rendered.includes(words.rules.configured(expected[0], expected[2])));
    assert.ok(!rendered.includes(syntheticLabel));
    assert.ok(!rendered.includes(words.otherSource('144b')));
    t.mock.restoreAll();
  }
});

test('sleep shows both quarantine limits and refusal text is exact beside refresh', async t => {
  const view = viewFixture(t);
  const { bindCell } = await session();
  const snapshot = board(null);
  snapshot.days[0].sleep_seconds = 7200;
  const cell = bindCell(snapshot, reference, day, 'sleep_seconds');
  const selected = alternative('HEALTH_KIT', 'APPLE', 7200, 'configured', 'estimated_asleep_duration');
  const other = alternative('GARMIN', 'GARMIN', 7000, 'configured', 'estimated_asleep_duration');
  const record = replyFor(cell, selected, [other]);
  record.displayed.unit = 's';
  let expired = false;
  t.mock.method(globalThis, 'fetch', async () => expired ?
    Response.json({ detail: 'board_unavailable' }, { status: 410 }) : Response.json(record));
  const expected = [
    ['Bazı güncel uyku evresi dışlamaları uyanılan güne bağlanamaz.', 'Bu pano okumasının süresi doldu.', 'Panoyu yenile'],
    ['Some current sleep-stage exclusions cannot be assigned to a wake day.', 'This dashboard read is no longer available.', 'Refresh dashboard'],
  ];
  for (const [viewModule, words] of await bilingualViews(t)) {
    expired = false;
    await viewModule.showExplanation(view, open(cell));
    const history = view.content.children.at(-1).textContent;
    assert.ok(history.includes(words.quarantineLimit));
    expired = true;
    await viewModule.showExplanation(view, open(cell));
    const [caveat, refusal, refresh] = expected.shift();
    assert.deepEqual(view.status.children.slice(0, -1), [refusal, ' ']);
    assert.equal(view.status.children.at(-1).textContent, refresh);
    assert.ok(history.includes(caveat));
  }
});
