import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createChatMessages } from '../../frontend/src/chat-messages.js';

function setup(t) {
  const turns = [], loads = [], painted = [];
  const log = { insertBefore: section => { section.parentNode = log; turns.push(section); } };
  const oldDocument = globalThis.document;
  globalThis.document = {
    getElementById: id => id === 'assistant-messages' ? log : null,
    createElement: tag => ({
      tag, children: [], listeners: [],
      remove() { this.parentNode?.children?.splice(this.parentNode.children.indexOf(this), 1); this.parentNode = null; },
      append(...nodes) { for (const node of nodes) { node.parentNode = this; this.children.push(node); } },
      addEventListener(type, listener, options) { this.listeners.push({ type, listener, once: options?.once }); },
    }),
    querySelectorAll: () => turns,
  };
  t.after(() => { globalThis.document = oldDocument; });
  const view = { createTransfer: section => frame => painted.push([section, frame]) };
  const messages = createChatMessages(() => {
    const pending = Promise.withResolvers();
    loads.push(pending);
    return pending.promise;
  });
  return {
    messages, turns, loads, painted,
    async finish(index) { loads[index].resolve(view); await loads[index].promise; },
  };
}

function receipt(turn, status, calls = [], failed_sends = 0) {
  return { turn, status, calls, failed_sends };
}

test('the first receipt starts loading and the newest cumulative frame paints exactly once', async t => {
  const { messages, turns, loads, painted, finish } = setup(t);
  messages.beginTurn();
  assert.equal(loads.length, 0);
  const first = { action: 'archive_page' }, second = { action: 'archive_inventory' };
  messages.updateTransfer(receipt('a', 'active', [first]));
  messages.updateTransfer(receipt('wrong', 'active'));
  const completed = receipt('a', 'completed', [first, second], 1);
  messages.updateTransfer(completed);
  assert.equal(loads.length, 1);
  assert.deepEqual(painted, []);
  await finish(0);
  messages.updateTransfer(receipt('wrong', 'completed'));
  messages.disconnect();
  assert.deepEqual(painted, [[turns[0], completed]]);
});

test('late loading keeps a disconnected receipt with its original turn', async t => {
  const { messages, turns, painted, finish } = setup(t);
  messages.beginTurn();
  const active = receipt('a', 'active', [{ action: 'archive_page' }], 1);
  messages.updateTransfer(active);
  messages.disconnect();
  messages.beginTurn();
  const newer = receipt('b', 'completed');
  messages.updateTransfer(newer);
  await finish(1);
  await finish(0);
  assert.deepEqual(painted, [[turns[1], newer], [turns[0], { ...active, status: 'disconnected' }]]);
});

test('clearing discards work for every removed turn, including one already replaced', async t => {
  const { messages, loads, painted, finish } = setup(t);
  messages.beginTurn();
  messages.updateTransfer(receipt('a', 'active'));
  messages.beginTurn();
  messages.updateTransfer(receipt('b', 'active'));
  messages.clearAll();
  messages.updateTransfer(receipt('b', 'completed'));
  await finish(0);
  await finish(1);
  assert.equal(loads.length, 2);
  assert.deepEqual(painted, []);
});

test('a failed import paints nothing and a later frame retries the load', async t => {
  const { messages, turns, loads, painted, finish } = setup(t);
  messages.beginTurn();
  messages.updateTransfer(receipt('a', 'active'));
  loads[0].reject(new Error('test import failure'));
  await assert.rejects(loads[0].promise, /test import failure/);
  assert.deepEqual(painted, []);
  const completed = receipt('a', 'completed', [{ action: 'archive_page' }]);
  messages.updateTransfer(completed);
  await finish(1);
  assert.deepEqual(painted, [[turns[0], completed]]);
});

/** @param {{listeners: {type: string, listener: () => void, once?: boolean}[]}} button */
function click(button) {
  for (const entry of [...button.listeners]) {
    if (entry.once) button.listeners.splice(button.listeners.indexOf(entry), 1);
    if (entry.type === 'click') entry.listener();
  }
}
const retries = turn => turn.children.filter(child => child.tag === 'button');
function trackRejections(t) {
  const unhandled = [];
  const record = reason => unhandled.push(reason);
  process.on('unhandledRejection', record);
  t.after(() => process.off('unhandledRejection', record));
  return unhandled;
}
const settle = () => new Promise(resolve => setTimeout(resolve, 0));

test('a failed import after the last, terminal frame keeps a retry on its own turn', async t => {
  const { t: text } = await import('../../frontend/src/i18n/index.js');
  const unhandled = trackRejections(t);
  const { messages, turns, loads, painted, finish } = setup(t);
  messages.beginTurn();
  messages.updateTransfer(receipt('a', 'active', [{ action: 'archive_page' }]));
  const completed = receipt('a', 'completed', [{ action: 'archive_page' }], 1);
  messages.updateTransfer(completed);
  loads[0].reject(new Error('test import failure'));
  await settle();
  assert.equal(loads.length, 1);
  assert.deepEqual(painted, []);
  const [button] = retries(turns[0]);
  assert.equal(button.type, 'button');
  assert.equal(button.textContent, text.umay.transferRetry);
  // A newer turn neither takes nor removes the retry of the original one.
  messages.beginTurn();
  const newer = receipt('b', 'active');
  messages.updateTransfer(newer);
  assert.equal(retries(turns[0]).length, 1);
  assert.equal(retries(turns[1]).length, 0);
  click(button);
  assert.equal(loads.length, 3);
  assert.equal(retries(turns[0]).length, 0);
  click(button);
  assert.equal(loads.length, 3);
  await finish(2);
  await finish(1);
  assert.deepEqual(painted, [[turns[0], completed], [turns[1], newer]]);
  await settle();
  assert.deepEqual(unhandled, []);
});

test('a retry that fails again offers itself again; a removed turn gets none', async t => {
  const unhandled = trackRejections(t);
  const { messages, turns, loads, painted, finish } = setup(t);
  messages.beginTurn();
  const active = receipt('a', 'active', [{ action: 'archive_page' }]);
  messages.updateTransfer(active);
  loads[0].reject(new Error('test import failure'));
  await settle();
  // An active frame keeps no control: its next frame retries by itself.
  assert.equal(retries(turns[0]).length, 0);
  messages.disconnect();
  assert.equal(loads.length, 2);
  loads[1].reject(new Error('test import failure'));
  await settle();
  click(retries(turns[0])[0]);
  loads[2].reject(new Error('test import failure'));
  await settle();
  assert.equal(retries(turns[0]).length, 1);
  click(retries(turns[0])[0]);
  await finish(3);
  assert.deepEqual(painted, [[turns[0], { ...active, status: 'disconnected' }]]);
  messages.beginTurn();
  messages.updateTransfer(receipt('c', 'completed'));
  messages.clearAll();
  loads[4].reject(new Error('test import failure'));
  await settle();
  assert.equal(turns[1].parentNode, null);
  assert.deepEqual(retries(turns[1]), []);
  assert.equal(painted.length, 1);
  assert.deepEqual(unhandled, []);
});

// Rendering through the real deferred view: sample attribution stays apart from the owner's.
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = ''; this.hidden = false; this.parentNode = null; }
  append(...nodes) { for (const node of nodes) { node.parentNode = this; this.children.push(node); } }
  setAttribute() {}
  remove() { this.parentNode = null; }
  get classList() { return { toggle() {}, add() {} }; }
}
/** @param {Element} element @returns {string[]} */
const visible = element => element.hidden ? [] :
  [element.textContent, ...element.children.flatMap(visible)].filter(Boolean);

async function renderReal(t, event) {
  const log = new Element('div');
  log.insertBefore = section => log.append(section);
  const oldDocument = globalThis.document;
  globalThis.document = {
    getElementById: id => id === 'assistant-messages' ? log : null,
    createElement: tag => new Element(tag),
    querySelectorAll: () => [],
  };
  t.after(() => { globalThis.document = oldDocument; });
  let loaded;
  const messages = createChatMessages(() => (loaded = import('../../frontend/src/chat-transfer.js')));
  messages.beginTurn();
  messages.updateTransfer(event);
  await loaded;
  return visible(log);
}

const zero = { raw_records: 0, daily_summaries: 0, profile_measurements: 0, chart_points: 0,
  derived_summaries: 0, derived_observations: 0, metadata_items: 0, context_entries: 0 };
const base = { outcome: 'sent', requested: null, timezone: 'UTC', data_dates: null, fields: [],
  response_bytes: 10, chunk_bytes: 0 };
const mixedRecords = { ...base, action: 'records', counts: zero,
  by_provider: { demo: 2, google: 2 }, by_representation: { sample_projection: 2, raw: 2 },
  source_timezones: ['America/Chicago', 'Europe/Paris'],
  sample_source_timezones: ['Asia/Tokyo', 'Europe/Paris'], sample_metadata_items: 0,
  sample_data_dates: { first: '2026-12-01', last: '2026-12-01' }, sample_metadata_dates: null };
const mixedInventory = { ...base, action: 'inventory', counts: { ...zero, metadata_items: 2 },
  by_provider: { google: 1, demo: 1 }, by_representation: { inventory: 2 }, source_timezones: [],
  sample_source_timezones: [], sample_metadata_items: 1, sample_data_dates: null,
  sample_metadata_dates: { first: '2026-12-01', last: '2026-12-01' } };
const sampleInventory = { ...mixedInventory, counts: { ...zero, metadata_items: 1 },
  by_provider: { demo: 1 }, by_representation: { inventory: 1 } };
const turnOf = (...calls) => ({ turn: 'r', status: 'completed', calls, failed_sends: 0,
  counts: { ...zero, metadata_items: calls.reduce((sum, call) => sum + call.counts.metadata_items, 0) } });

test('the deferred view attributes sample zones and metadata apart from the owner', async t => {
  const lines = await renderReal(t, turnOf(mixedRecords, mixedInventory));
  for (const line of [
    'Kaynak saat dilimleri: America/Chicago, Europe/Paris',
    'Kurgusal kişinin kaynak saat dilimleri · Asia/Tokyo, Europe/Paris',
    'Açıklayıcı bilgi satırı, tüm kaynaklar (aktarım toplamı): 2',
    'Sizin verinizden açıklayıcı bilgi satırı: 1',
    'Kurgusal kişiden açıklayıcı bilgi satırı: 1',
    'Açıklayıcı bilgi satırı, tüm kaynaklar (aktarım toplamı): 2 · Sizin verinizden açıklayıcı bilgi satırı: 1 · Kurgusal kişiden açıklayıcı bilgi satırı: 1',
  ]) assert.ok(lines.includes(line), line);
  assert.ok(!lines.some(line => line.startsWith('Kaynak saat dilimleri') && line.includes('Asia/Tokyo')));
});

test('a sample-only receipt sends no owner notice and counts no owner metadata', async t => {
  const lines = await renderReal(t, turnOf(sampleInventory));
  assert.ok(!lines.some(line => /Benzersiz kaynak kayıt|yalnız açıklayıcı bilgi/.test(line)));
  assert.ok(lines.includes('Sizin verinizden açıklayıcı bilgi satırı: 0'));
  assert.ok(lines.includes('Kurgusal kişiden açıklayıcı bilgi satırı: 1'));
  assert.ok(!lines.some(line => line.startsWith('Kaynak saat dilimleri')));
});

test('an older receipt without the sample share shows no subtotal', async t => {
  const { sample_metadata_items: _, sample_source_timezones: __, ...older } = mixedInventory;
  const lines = await renderReal(t, turnOf(older, mixedRecords));
  assert.ok(lines.includes('Örnek veri (kurgusal kişi): 1'));
  // Only the newer call has a known share; the turn total cannot be split.
  assert.deepEqual(lines.filter(line => line.includes('tüm kaynaklar')),
    ['Açıklayıcı bilgi satırı, tüm kaynaklar (aktarım toplamı): 0']);
  assert.ok(lines.some(line => line.includes(' · Açıklayıcı bilgi satırı: 2 · ')));
});

test('both languages label origin subtotals; only an owner chunk is owner health', async () => {
  const { archiveHealthSent, archiveReceiptLabels, sampleCallLines, turnMetadataSubtotals } =
    await import('../../frontend/src/i18n/umay-archive.js');
  const range = value => value ? `${value.first} – ${value.last}` : '-';
  assert.deepEqual(sampleCallLines(mixedInventory, archiveReceiptLabels.en, range), [
    'Sample data (invented person): 1',
    'Invented person’s sample metadata dates · 2026-12-01 – 2026-12-01',
    'Descriptive rows, all origins (handoff total): 2',
    'Descriptive rows about your data: 1',
    'Descriptive rows about the invented person: 1',
  ]);
  assert.deepEqual(sampleCallLines(mixedRecords, archiveReceiptLabels.en, range).slice(2, 3),
    ['Invented person’s source time zones · Asia/Tokyo, Europe/Paris']);
  assert.deepEqual(turnMetadataSubtotals(turnOf(mixedRecords, mixedInventory, sampleInventory), archiveReceiptLabels.en), [
    'Descriptive rows, all origins (handoff total): 3',
    'Descriptive rows about your data: 1',
    'Descriptive rows about the invented person: 2',
  ]);
  assert.deepEqual(Object.keys(archiveReceiptLabels.en).sort(), Object.keys(archiveReceiptLabels.tr).sort());
  assert.deepEqual(sampleCallLines({ ...base, counts: zero, by_provider: { google: 1 }, source_timezones: [] },
    archiveReceiptLabels.tr, range), []);
  const chunk = { ...base, action: 'records', counts: zero, source_timezones: [], chunk_bytes: 24576,
    by_representation: { json_chunk: 1 } };
  assert.equal(archiveHealthSent({ ...chunk, by_provider: { google: 1 } }), true);
  assert.equal(archiveHealthSent({ ...chunk, by_provider: { google: 1, demo: 1 } }), true);
  assert.equal(archiveHealthSent({ ...chunk, by_provider: { demo: 1 } }), false);
  assert.equal(archiveHealthSent({ ...mixedRecords, by_representation: { sample_projection: 2 }, by_provider: { demo: 2 } }), false);
});

test('a FIT track section counts its rows and says when a location was sent', async () => {
  const { archiveHealthSent, archiveReceiptLabels, trackLines } =
    await import('../../frontend/src/i18n/umay-archive.js');
  const samples = { ...base, action: 'records', source_timezones: [], by_provider: { fit: 1 },
    by_representation: { track_samples: 1 }, counts: { ...zero, track_rows: 700, location_rows: 650 } };
  const laps = { ...samples, by_representation: { track_laps: 1 },
    counts: { ...zero, track_rows: 3, location_rows: 0 } };
  assert.equal(archiveHealthSent(samples), true);
  assert.equal(archiveHealthSent(laps), true);
  assert.deepEqual(trackLines(samples, archiveReceiptLabels.en), [
    'Track rows sent: 700',
    'Location (GPS route) sent · Rows with a location: 650',
  ]);
  assert.deepEqual(trackLines(samples, archiveReceiptLabels.tr), [
    'Gönderilen iz satırı: 700',
    'Konum (GPS rotası) gönderildi · Konum taşıyan satır: 650',
  ]);
  assert.deepEqual(trackLines(laps, archiveReceiptLabels.en), ['Track rows sent: 3']);
  // A receipt without a section shows no track line at all.
  assert.deepEqual(trackLines({ ...base, counts: zero }, archiveReceiptLabels.tr), []);
});
