// Turn receipts stay with their answers; long metadata scrolls inside the Umay bubble.
const assert = require('node:assert/strict');
const { BASE, launch, run } = require('./lib.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');
const { scrollKey } = require('./helpers/accessibility.cjs');

const zero = {raw_records: 0, daily_summaries: 0, profile_measurements: 0, chart_points: 0,
  derived_summaries: 0, derived_observations: 0, metadata_items: 0};
const call = {action: 'daily', outcome: 'sent', counts: {...zero, daily_summaries: 1,
  profile_measurements: 1, derived_observations: 3}, unique_source_records: null,
requested: {first: '2026-09-29', last: '2026-09-29'}, timezone: 'Europe/Paris',
source_timezones: ['UTC'], data_dates: {first: '2026-09-01', last: '2026-09-29'},
profile_dates: {first: '2026-09-01', last: '2026-09-01'}, metadata_dates: null,
provider_scope: {version: 'provider_scope/1', parts: [
  {surface: 'dashboard_daily', included: ['google', 'garmin', 'fit', 'demo', 'manual', 'plugin'],
    excluded: [{provider: 'apple', reason: 'source_not_selected'}]},
  {surface: 'derived_daily', included: ['google', 'garmin', 'demo', 'manual'], excluded: [
    {provider: 'fit', reason: 'no_daily_reader'}, {provider: 'apple', reason: 'source_not_selected'},
    {provider: 'plugin', reason: 'not_read_by_surface'}]},
]},
fields: ['days[].selection.steps.evidence.digest', 'derived.days[].result.selected.steps.evidence.count',
  ...Array.from({length: 158}, (_, i) => `derived.days[].result.streams[].observations[].field_${i}`)]};

async function emit(page, message) {
  await page.evaluate(message => window.transferSocket.emit(message), message);
}

async function checkChunkOnlyReceipt(page, language) {
  const turn = `chunk-${language}`;
  await page.locator('#assistant-input').fill('Synthetic archive page');
  await page.locator('#assistant-send').click();
  const chunk = {...call, action: 'records', counts: zero, fields: ['records[].payload.chunk_base64'],
    by_provider: {google: 1}, by_representation: {json_chunk: 1}, chunk_bytes: 24576,
    response_bytes: 33563, profile_dates: null};
  await emit(page, {type: 'health_transfer', turn, status: 'active', calls: [chunk],
    counts: zero, failed_sends: 0});
  const transfer = page.locator('.chat-turn').last().locator('.chat-transfer');
  await transfer.locator(':scope > summary').click();
  const text = await transfer.locator('.chat-transfer-body').textContent();
  assert.match(text, language === 'tr' ? /bayt/i : /bytes/i);
  assert.match(text, language === 'tr' ? /parça/i : /chunk/i);
  const notice = language === 'tr'
    ? 'Sayılar gönderilen gösterim adedidir; tekrarlar olabilir. Benzersiz kaynak kayıt sayısı bilinmiyor.'
    : 'The counts are displayed quantities sent; repeats are possible. The number of unique source records is unknown.';
  assert.equal(await transfer.getByText(notice, {exact: true}).count(), 1);
  const format = new Intl.NumberFormat(language);
  for (const n of [chunk.chunk_bytes, chunk.response_bytes]) assert.ok(text.includes(format.format(n)));
  await emit(page, {type: 'done', status: 'completed'});
  await geometry(page);
}

async function checkFilteredArchiveReceipt(page, language, provider) {
  const turn = `filtered-${language}-${provider}`;
  await page.locator('#assistant-input').fill('Synthetic filtered archive page');
  await page.locator('#assistant-send').click();
  const filtered = {...call, action: 'records', counts: zero, fields: [
    'records[].payload.*', 'records[].payload_policy',
  ], by_provider: {[provider]: 1}, by_representation: {filtered_json: 1}, chunk_bytes: 0,
    response_bytes: 1420, profile_dates: null};
  await emit(page, {type: 'health_transfer', turn, status: 'active', calls: [filtered],
    counts: zero, failed_sends: 0});
  const transfer = page.locator('.chat-turn').last().locator('.chat-transfer');
  await transfer.locator(':scope > summary').click();
  const filteredLabel = language === 'tr' ? 'filtrelenmiş kayıt: 1' : 'filtered record: 1';
  await transfer.getByText(filteredLabel, {exact: true}).waitFor();
  const text = await transfer.locator('.chat-transfer-body').textContent();
  if (language === 'tr') {
    assert.match(text, /Benzersiz kaynak kayıt sayısı bilinmiyor/);
  } else {
    assert.match(text, /The number of unique source records is unknown/);
  }
  await emit(page, {type: 'done', status: 'completed'});
  await geometry(page);
}

async function checkSampleArchiveReceipts(page, language) {
  const name = language === 'tr' ? 'Örnek veri (kurgusal kişi): 1' : 'Sample data (invented person): 1';
  for (const representation of ['inventory', 'json_descriptor', 'json_chunk', 'sample_projection']) {
    await page.locator('#assistant-input').fill('Synthetic sample archive page');
    await page.locator('#assistant-send').click();
    const chunk = representation === 'json_chunk';
    const sample = {...call, action: representation === 'inventory' ? 'inventory' : 'records',
      counts: {...zero, metadata_items: Number(!chunk && representation !== 'sample_projection')},
      fields: ['records[].synthetic'], by_provider: {demo: 1},
      by_representation: {[representation]: 1}, chunk_bytes: chunk ? 24576 : 0,
      response_bytes: 1420, profile_dates: null, data_dates: null, metadata_dates: null};
    const transfer = page.locator('.chat-turn').last().locator('.chat-transfer');
    await emit(page, {type: 'health_transfer', turn: `sample-${representation}-${language}`,
      status: 'active', calls: [sample], counts: sample.counts, failed_sends: 0});
    await transfer.locator(':scope > summary').click();
    await transfer.getByText(name, {exact: true}).first().waitFor();
    assert.equal(await transfer.getByText(name, {exact: true}).count(), 2);
    const text = await transfer.locator('.chat-transfer-body').textContent();
    assert.doesNotMatch(text, language === 'tr' ? /Benzersiz kaynak kayıt sayısı bilinmiyor/ : /The number of unique source records is unknown/);
    await emit(page, {type: 'done', status: 'completed'});
    await geometry(page);
  }
  await checkAttributedSampleReceipts(page, language);
}

// Receipts that carry the sample share: invented zones and metadata stay apart from the owner's.
async function checkAttributedSampleReceipts(page, language) {
  const tr = language === 'tr';
  const text = tr ? {
    ownerZones: 'Kaynak saat dilimleri: America/Chicago, Europe/Paris',
    sampleZones: 'Kurgusal kişinin kaynak saat dilimleri · Asia/Tokyo, Europe/Paris',
    total: 'Açıklayıcı bilgi satırı, tüm kaynaklar (aktarım toplamı)',
    owner: 'Sizin verinizden açıklayıcı bilgi satırı',
    sample: 'Kurgusal kişiden açıklayıcı bilgi satırı',
    healthSent: /Benzersiz kaynak kayıt sayısı bilinmiyor/,
  } : {
    ownerZones: 'Source time zones: America/Chicago, Europe/Paris',
    sampleZones: 'Invented person’s source time zones · Asia/Tokyo, Europe/Paris',
    total: 'Descriptive rows, all origins (handoff total)',
    owner: 'Descriptive rows about your data',
    sample: 'Descriptive rows about the invented person',
    healthSent: /The number of unique source records is unknown/,
  };
  const subtotals = (total, sample) =>
    [`${text.total}: ${total}`, `${text.owner}: ${total - sample}`, `${text.sample}: ${sample}`];
  const dates = {first: '2026-12-01', last: '2026-12-01'};
  const records = {...call, action: 'records', counts: zero, fields: ['records[].synthetic'],
    by_provider: {demo: 2, google: 1}, by_representation: {sample_projection: 2, json_chunk: 1},
    chunk_bytes: 24576, response_bytes: 33563, profile_dates: null, data_dates: null,
    metadata_dates: null, source_timezones: ['America/Chicago', 'Europe/Paris'],
    sample_source_timezones: ['Asia/Tokyo', 'Europe/Paris'], sample_metadata_items: 0,
    sample_data_dates: dates, sample_metadata_dates: null};
  const inventory = {...records, action: 'inventory', counts: {...zero, metadata_items: 2},
    by_provider: {google: 1, demo: 1}, by_representation: {inventory: 2}, chunk_bytes: 0,
    response_bytes: 1420, source_timezones: [], sample_source_timezones: [],
    sample_metadata_items: 1, sample_data_dates: null, sample_metadata_dates: dates};
  const sampleOnly = {...inventory, counts: {...zero, metadata_items: 1}, by_provider: {demo: 1},
    by_representation: {inventory: 1}};
  for (const [turn, calls, expected, owner] of [
    ['mixed', [records, inventory], [...subtotals(0, 0), ...subtotals(2, 1),
      subtotals(2, 1).join(' · '), text.ownerZones, text.sampleZones], true],
    ['sample', [sampleOnly], [...subtotals(1, 1), subtotals(1, 1).join(' · ')], false],
  ]) {
    await page.locator('#assistant-input').fill('Synthetic attributed sample page');
    await page.locator('#assistant-send').click();
    const counts = {...zero, metadata_items: calls.reduce((sum, c) => sum + c.counts.metadata_items, 0)};
    await emit(page, {type: 'health_transfer', turn: `attributed-${turn}-${language}`,
      status: 'active', calls, counts, failed_sends: 0});
    const transfer = page.locator('.chat-turn').last().locator('.chat-transfer');
    await transfer.locator(':scope > summary').click();
    await transfer.getByText(expected[0], {exact: true}).first().waitFor();
    for (const line of expected) {
      assert.ok(await transfer.getByText(line, {exact: true}).count() >= 1, line);
    }
    const body = await transfer.locator('.chat-transfer-body').textContent();
    // An owner chunk is owner health even beside sample rows; sample rows alone never are.
    if (owner) assert.match(body, text.healthSent);
    else assert.doesNotMatch(body, text.healthSent);
    assert.equal(await transfer.getByText(/Asia\/Tokyo/).count(), owner ? 1 : 0);
    await emit(page, {type: 'done', status: 'completed'});
    await geometry(page);
  }
}

async function geometry(page, visibleHeight) {
  const result = await page.evaluate(visibleHeight => {
    const viewportTop = visualViewport.offsetTop;
    const height = visibleHeight ?? innerHeight;
    const fits = ['assistant-dialog', 'assistant-form', 'assistant-input', 'assistant-send', 'assistant-stop']
      .every(id => {
        const element = document.getElementById(id);
        if (element.hidden) return true;
        const rect = element.getBoundingClientRect();
        return rect.width > 0 && rect.height >= 30 && rect.left >= 0 && rect.right <= innerWidth + 1 &&
          rect.top >= viewportTop && rect.bottom <= viewportTop + height + 1;
      });
    const dialog = document.querySelector('#assistant-dialog');
    const messages = document.querySelector('#assistant-messages');
    return {fits, pageFits: document.documentElement.scrollWidth <= innerWidth &&
      document.documentElement.scrollHeight <= innerHeight,
    dialogFits: dialog.scrollHeight <= dialog.clientHeight + 1 && dialog.scrollWidth <= dialog.clientWidth + 1,
    reachable: messages.clientHeight >= 40 && getComputedStyle(messages).overflowY === 'auto'};
  }, visibleHeight);
  assert.deepEqual(result, {fits: true, pageFits: true, dialogFits: true, reachable: true});
}

// The receipt view loads on the first transfer frame. Chromium must survive a failed import
// (nothing painted, no unhandled rejection, a later frame retries) and a late one (the view
// paints the latest frame of its own turn in its own container, after a disconnect too).
async function checkLazyTransferView(browser) {
  const page = await browser.newPage({viewport: {width: 1280, height: 900}});
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  const loads = [];
  let release;
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin !== new URL(BASE).origin) return route.abort();
    if (/\/chat-transfer[^/]*\.js$/.test(url.pathname)) {
      loads.push(url.pathname);
      if (loads.length === 1) return route.abort('failed');
      if (loads.length === 2) return new Promise(resolve => { release = resolve; }).then(() => route.continue());
      return route.continue();
    }
    if (url.pathname === '/health') return route.fulfill({json: fx.health});
    if (url.pathname === '/api/dashboard') return route.fulfill({json: fx.dashboard(url.searchParams)});
    if (url.pathname === '/sync/status') return route.fulfill({json: fx.syncStatus});
    if (/^\/(api|sync|auth|google-health)\//.test(url.pathname)) return route.fulfill({status: 404, json: {}});
    return route.continue();
  });
  await page.addInitScript(() => {
    window.WebSocket = class {
      static CLOSING = 2; static CLOSED = 3;
      constructor() {
        window.transferSocket = this;
        this.readyState = 1;
        setTimeout(() => this.emit({type: 'ready'}), 20);
      }
      emit(message) { this.onmessage?.({data: JSON.stringify(message)}); }
      send(text) { window.transferRequest = JSON.parse(text); }
      close() { this.readyState = 3; this.onclose?.(); }
    };
  });
  await page.goto(BASE);
  await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
  await page.locator('#assistant-open').click();
  await page.waitForFunction(() => !document.querySelector('#assistant-input').disabled);
  await page.locator('#assistant-input').fill('Synthetic lazy receipt');
  await page.locator('#assistant-send').click();
  const turn = page.locator('.chat-turn').last();
  const active = {type: 'health_transfer', turn: 'lazy', status: 'active', calls: [call],
    counts: call.counts, failed_sends: 0};
  // A failed import paints nothing and raises nothing.
  await emit(page, active);
  await page.waitForFunction(() => true);
  await page.waitForTimeout(300);
  assert.equal(loads.length, 1);
  assert.equal(await turn.locator('.chat-transfer').count(), 0);
  // The next frame retries; this load is held back while frames keep arriving.
  await emit(page, {...active, calls: [call, call], counts: {...call.counts, daily_summaries: 2}});
  await page.waitForFunction(() => true);
  for (let i = 0; i < 50 && loads.length < 2; i++) await page.waitForTimeout(50);
  assert.equal(loads.length, 2, 'a later frame must retry the failed import');
  assert.equal(await turn.locator('.chat-transfer').count(), 0);
  // A frame of another turn is rejected; the connection drops before the view arrives.
  await emit(page, {...active, turn: 'other', calls: [], counts: zero});
  await emit(page, {type: 'done', status: 'disconnected'});
  await page.evaluate(() => window.transferSocket.close());
  release();
  const transfer = turn.locator('.chat-transfer');
  await transfer.waitFor();
  assert.equal(await page.locator('.chat-transfer').count(), 1);
  await transfer.locator(':scope > summary').click();
  const text = await transfer.locator('.chat-transfer-body').textContent();
  assert.match(text, /Günlük özet: 2/, text);
  assert.deepEqual(errors, []);
  console.log('PASS lazy receipt view: failed import retried, late load paints the latest own frame');
  await page.close();
}

// The import can also fail after the turn's last frame: no frame is left to retry it. The turn
// keeps a retry button, and only that turn paints its saved terminal receipt.
async function checkTerminalTransferRetry(browser) {
  const page = await browser.newPage({viewport: {width: 1280, height: 900}});
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  const loads = [];
  let fail;
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin !== new URL(BASE).origin) return route.abort();
    if (/\/chat-transfer[^/]*\.js$/.test(url.pathname)) {
      loads.push(url.pathname);
      if (loads.length === 1) return new Promise(resolve => { fail = resolve; }).then(() => route.abort('failed'));
      return route.continue();
    }
    if (url.pathname === '/health') return route.fulfill({json: fx.health});
    if (url.pathname === '/api/dashboard') return route.fulfill({json: fx.dashboard(url.searchParams)});
    if (url.pathname === '/sync/status') return route.fulfill({json: fx.syncStatus});
    if (/^\/(api|sync|auth|google-health)\//.test(url.pathname)) return route.fulfill({status: 404, json: {}});
    return route.continue();
  });
  await page.addInitScript(() => {
    window.WebSocket = class {
      static CLOSING = 2; static CLOSED = 3;
      constructor() {
        window.transferSocket = this;
        this.readyState = 1;
        setTimeout(() => this.emit({type: 'ready'}), 20);
      }
      emit(message) { this.onmessage?.({data: JSON.stringify(message)}); }
      send(text) { window.transferRequest = JSON.parse(text); }
      close() { this.readyState = 3; this.onclose?.(); }
    };
  });
  await page.goto(BASE);
  await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
  await page.locator('#assistant-open').click();
  await page.waitForFunction(() => !document.querySelector('#assistant-input').disabled);
  const before = await page.locator('.chat-turn').count();
  await page.locator('#assistant-input').fill('Synthetic terminal receipt');
  await page.locator('#assistant-send').click();
  const original = page.locator('.chat-turn').nth(before);
  const active = {type: 'health_transfer', turn: 'terminal', status: 'active', calls: [call],
    counts: call.counts, failed_sends: 0};
  await emit(page, active);
  for (let i = 0; i < 50 && !fail; i++) await page.waitForTimeout(50);
  assert.equal(loads.length, 1);
  // The terminal frame and the end of the turn arrive while the view is still loading.
  await emit(page, {...active, status: 'completed', calls: [call, call],
    counts: {...call.counts, daily_summaries: 2}});
  await emit(page, {type: 'done', status: 'completed'});
  fail();
  const retry = original.getByRole('button', {name: 'Aktarım özeti yüklenemedi · Yeniden dene'});
  await retry.waitFor();
  assert.equal(loads.length, 1);
  assert.equal(await page.locator('.chat-transfer').count(), 0);
  // A newer turn does not take the saved receipt; the retry paints into its own turn.
  await page.waitForFunction(() => !document.querySelector('#assistant-input').disabled);
  await page.locator('#assistant-input').fill('Synthetic next question');
  await page.locator('#assistant-send').click();
  await page.locator('.chat-turn').nth(before + 1).waitFor();
  await retry.click();
  const transfer = original.locator('.chat-transfer');
  await transfer.waitFor();
  assert.equal(loads.length, 2);
  assert.equal(await page.locator('.chat-transfer').count(), 1);
  assert.equal(await page.locator('.chat-turn').nth(before + 1).locator('.chat-transfer').count(), 0);
  assert.equal(await retry.count(), 0);
  await transfer.locator(':scope > summary').click();
  const text = await transfer.locator('.chat-transfer-body').textContent();
  assert.match(text, /Günlük özet: 2/, text);
  assert.deepEqual(errors, []);
  console.log('PASS terminal receipt: import failed after the last frame, retry paints its own turn');
  await page.close();
}

run(async () => {
  const browser = await launch();
  try {
    for (const [width, height] of [[1280, 900], [1280, 480], [390, 844], [320, 568], [320, 360]]) {
      const page = await browser.newPage({viewport: {width, height}});
      const approvals = [];
      let finishApproval;
      await page.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.origin !== new URL(BASE).origin) return route.abort();
        if (url.pathname === '/api/umay/plugin-confirmations') {
          const req = route.request();
          approvals.push([req.method(), req.headers()['x-healthos-request'], req.postDataJSON()]);
          if (req.postDataJSON().operation_id.startsWith('c')) {
            return new Promise(resolve => { finishApproval = resolve; }).then(() => route.fulfill({json: {confirmed: true}}));
          }
          return route.fulfill({json: {confirmed: true}});
        }
        if (url.pathname === '/health') return route.fulfill({json: fx.health});
        if (url.pathname === '/api/dashboard') return route.fulfill({json: fx.dashboard(url.searchParams)});
        if (url.pathname === '/sync/status') return route.fulfill({json: fx.syncStatus});
        if (/^\/(api|sync|auth|google-health)\//.test(url.pathname)) return route.fulfill({status: 404, json: {}});
        return route.continue();
      });
      await page.addInitScript(() => {
        window.WebSocket = class {
          static CLOSING = 2; static CLOSED = 3;
          constructor() {
            window.transferSocket = this;
            window.transferConnections = (window.transferConnections ?? 0) + 1;
            this.readyState = 1;
            setTimeout(() => this.emit({type: 'ready'}), 20);
          }
          emit(message) { this.onmessage?.({data: JSON.stringify(message)}); }
          send(text) { window.transferRequest = JSON.parse(text); }
          close() { this.readyState = 3; this.onclose?.(); }
        };
      });
      await page.goto(BASE);
      await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
      await page.locator('#assistant-open').click();
      await page.waitForFunction(() => !document.querySelector('#assistant-input').disabled);
      assert.match(await page.locator('#assistant-data-notice').textContent(), /OpenAI’ye gönderilir/);
      assert.ok(await page.locator('#assistant-data-notice').isVisible());
      assert.match(await page.locator('#assistant-data-notice').textContent(), /dayanak özetlerini ve sayılarını/);
      assert.match(await page.locator('#assistant-data-notice').textContent(), /Etkin eklentilerin araç açıklamaları ve çağrı sonuçları/);
      assert.match(await page.locator('#assistant-data-notice').textContent(), /aldığını doğrulamaz/);
      assert.match(await page.locator('#assistant-data-notice').textContent(), /bağlamında kalabilir/);
      // P12a: the short notice still says plainly that workout routes (GPS) reach OpenAI.
      assert.match(await page.locator('#assistant-data-notice').textContent(), /antrenmanlarının GPS rotası dahil, yanıt için OpenAI’ye gönderilir/);

      async function question(text, turn) {
        await page.locator('#assistant-input').fill(text);
        await page.locator('#assistant-send').click();
        await emit(page, {type: 'health_transfer', turn, status: 'active', calls: [], counts: zero, failed_sends: 0});
      }
      await question('İlk sorum', 'first');
      const first = page.locator('.chat-turn').first();
      const proposal = {type: 'plugin_confirmation', operation_id: 'a'.repeat(43),
        tool: 'plg_demo__sample_save', arguments: {note: '<sample>'}, destination: 'local', expires_in: 120};
      await emit(page, proposal);
      const panel = first.locator('.chat-confirmation');
      assert.equal(JSON.parse(await panel.locator('pre').textContent()).note, '<sample>');
      assert.match(await panel.textContent(), /plg_demo__sample_save/);
      assert.match(await panel.textContent(), /local/);
      assert.equal(approvals.length, 0);
      await panel.getByRole('button').click();
      await panel.getByText('Onay iletildi.').waitFor();
      assert.equal(await panel.getByRole('button').isDisabled(), true);
      assert.deepEqual(approvals, [['POST', '1', {operation_id: proposal.operation_id}]]);
      await emit(page, proposal);
      assert.equal(await panel.count(), 1);
      await first.locator('.chat-transfer > summary').click();
      assert.match(await first.locator('.chat-transfer-body').textContent(), /yeni sağlık verisi gönderilmedi/);
      const receipt = {type: 'health_transfer', turn: 'first', status: 'active', calls: [call],
        counts: call.counts, failed_sends: 0};
      await emit(page, receipt);
      assert.match(await first.locator('.chat-transfer-body').textContent(), /Günlük özet: 1/);
      assert.match(await first.locator('.chat-transfer-body').textContent(), /Benzersiz kaynak kayıt sayısı bilinmiyor/);
      assert.match(await first.locator('.chat-transfer-body').textContent(), /1 Eyl – 29 Eylül 2026/);
      assert.match(await first.locator('.chat-transfer-body').textContent(), /Europe\/Paris/);
      const scope = first.locator('.chat-transfer-body');
      assert.match(await scope.textContent(), /Türetilmiş günlük özet.*Garmin/);
      assert.match(await scope.textContent(), /Türetilmiş günlük özet.*günlük değer vermez/);

      await first.locator('.chat-transfer-fields > summary').click();
      const fields = first.getByRole('region', {name: '1. sorguda gönderilen alanlar'});
      assert.equal(await fields.locator('li').count(), 160);
      assert.equal(await fields.getByText('days[].selection.steps.evidence.digest', {exact: true}).count(), 1);
      assert.equal(await fields.getByText('derived.days[].result.selected.steps.evidence.count', {exact: true}).count(), 1);
      await fields.focus();
      // Wait for the animated keyboard scroll to land; a mid-animation position is not the one to keep.
      await scrollKey(page, '.chat-transfer-fields ul', 'End');
      const scroll = await fields.evaluate(el => ({top: el.scrollTop, height: el.clientHeight,
        content: el.scrollHeight}));
      assert.ok(scroll.content > scroll.height && scroll.top > 0);
      // New calls and terminal events keep the opened list, scroll position and keyboard focus.
      const updated = {...receipt, calls: [call, {...call, fields: ['records[].payload.*']}],
        counts: {...call.counts, derived_observations: 6}};
      await emit(page, updated);
      assert.ok(await fields.evaluate(el => el.scrollTop >= 1 && document.activeElement === el));
      await emit(page, {type: 'delta', id: 'answer', text: 'İlk yanıt'});
      await emit(page, {...updated, status: 'completed'});
      await emit(page, {type: 'done', status: 'completed'});
      assert.equal(await first.locator('.chat-assistant').count(), 1);
      assert.match(await first.locator('.chat-transfer > summary').textContent(), /Tamamlandı/);
      assert.equal(await fields.evaluate(el => el.scrollTop), scroll.top);
      await geometry(page);

      await question('Takip sorum', 'second');
      const second = page.locator('.chat-turn').nth(1);
      await second.locator('.chat-transfer > summary').click();
      assert.match(await second.locator('.chat-transfer-body').textContent(), /Ham kayıt: 0/);
      assert.equal(await second.locator('.chat-transfer-fields').count(), 0);
      await emit(page, {...receipt, turn: 'first'}); // stale turn cannot enter the follow-up
      assert.equal(await second.locator('.chat-transfer-fields').count(), 0);
      const pluginCall = {action: 'plugin_tool', outcome: 'sent', tool: proposal.tool,
        destination: 'OpenAI', response_bytes: 45};
      await emit(page, {...receipt, turn: 'second', calls: [pluginCall], counts: zero});
      assert.match(await second.locator('.chat-transfer-body').textContent(), /bu soru için Umay’a iletildi/);
      assert.match(await second.locator('.chat-transfer-body').textContent(), /45/);
      const refusal = {...pluginCall, outcome: 'refused',
        response_bytes: Buffer.byteLength('{"error":"plugin_tool_refused"}')};
      await emit(page, {...receipt, turn: 'second', calls: [pluginCall, refusal], counts: zero});
      const transferBody = second.locator('.chat-transfer-body');
      assert.match(await transferBody.locator('h3').last().textContent(), /Reddedildi/);
      assert.equal(await transferBody.getByText(`Yanıt boyutu · ${refusal.response_bytes} bayt`, {exact: true}).count(), 1);
      await emit(page, {...proposal, operation_id: 'b'.repeat(43)});
      await emit(page, {type: 'delta', id: 'answer', text: 'İkinci yanıt'});
      // Rendered Markdown ends with a newline text node after </p>; the words are what must not grow.
      assert.equal((await first.locator('.chat-assistant .chat-content').textContent()).trim(), 'İlk yanıt');
      await geometry(page);

      // Virtual keyboard: visual viewport shrinks and pans while the layout viewport stays put.
      await page.evaluate(() => {
        Object.defineProperty(visualViewport, 'height', {value: 250, configurable: true});
        Object.defineProperty(visualViewport, 'offsetTop', {value: 40, configurable: true});
        visualViewport.dispatchEvent(new Event('resize'));
      });
      await geometry(page, 250);
      await page.locator('#assistant-input').fill('Klavye açıkken erişilebilir');
      await page.locator('#assistant-stop').click();
      assert.deepEqual(await page.evaluate(() => window.transferRequest), {type: 'cancel'});
      await emit(page, {type: 'health_transfer', turn: 'second', status: 'interrupted',
        calls: [], counts: zero, failed_sends: 0});
      await emit(page, {type: 'done', status: 'interrupted'});
      assert.equal(await second.locator('.chat-confirmation button').isDisabled(), true);
      assert.equal(approvals.length, 1);
      await geometry(page, 250);
      await page.evaluate(() => {
        delete visualViewport.height; delete visualViewport.offsetTop;
        visualViewport.dispatchEvent(new Event('resize'));
      });

      await question('Bağlantı öncesi', 'third');
      await page.evaluate(() => window.transferSocket.close());
      assert.match(await page.locator('.chat-turn').nth(2).locator('.chat-transfer > summary').textContent(), /Bağlantı kesildi/);
      await page.locator('#assistant-reconnect').click();
      await page.waitForFunction(() => !document.querySelector('#assistant-input').disabled);
      const boundary = page.locator('.chat-boundary');
      assert.equal(await boundary.count(), 1);
      assert.match(await boundary.textContent(), /Yeni sohbet başladı/);
      assert.match(await boundary.textContent(), /Umay bu yeni sohbet içinde onları görmüyor/);
      assert.equal(await page.locator('.chat-turn').count(), 3);
      await question('Yeni bağlantıda sorum', 'fourth');
      assert.equal(await page.locator('.chat-turn').nth(3).locator('.chat-transfer-fields').count(), 0);
      const interpretation = {...call, action: 'analyze', counts: {...zero, derived_summaries: 2,
        derived_observations: 29}, data_dates: {first: '2026-09-01', last: '2026-09-29'},
        provider_scope: {version: 'provider_scope/1', parts: [{surface: 'interpretation_daily',
          included: ['google'], excluded: ['garmin', 'fit', 'apple', 'demo', 'manual', 'plugin']
            .map(provider => ({provider, reason: 'not_read_by_surface'}))}]},
        fields: ['summaries[].statistics.median', 'summaries[].evidence[].value', 'candidates[].priority_score']};
      await emit(page, {type: 'health_transfer', turn: 'fourth', status: 'active', calls: [interpretation],
        counts: interpretation.counts, failed_sends: 0});
      const fourth = page.locator('.chat-turn').nth(3);
      await fourth.locator('.chat-transfer > summary').click();
      assert.match(await fourth.locator('.chat-transfer-body').textContent(), /Kanıtlı yorum adayları/);
      assert.match(await fourth.locator('.chat-transfer-body').textContent(), /Türetilmiş özet: 2/);
      assert.match(await fourth.locator('.chat-transfer-body').textContent(), /Okunan sağlayıcılar: Google Health/);
      assert.match(await fourth.locator('.chat-transfer-body').textContent(), /Okunmayanlar \(bu sonuç okumaz\): Garmin Connect/);
      assert.doesNotMatch(await fourth.locator('.chat-transfer-body').textContent(), /yalnız üstveri gönderildi/);
      const journal = {...call, action: 'context_journal', counts: {...zero, context_entries: 2},
        requested: {first: '2026-10-25', last: '2026-10-25'}, timezone: 'Europe/Brussels',
        data_dates: {first: '2026-10-22', last: '2026-12-04'}, source_timezones: ['Pacific/Honolulu', 'UTC'],
        profile_dates: null, fields: ['entries[].corrected', 'entries[].entered_at', 'entries[].entry_timezone']};
      const fourthCalls = [interpretation, journal];
      const fourthCounts = {...interpretation.counts, context_entries: 2};
      await emit(page, {type: 'health_transfer', turn: 'fourth', status: 'active', calls: fourthCalls,
        counts: fourthCounts, failed_sends: 0});
      const fourthText = await fourth.locator('.chat-transfer-body').textContent();
      assert.match(fourthText, /Bağlam kaydı: 2/);
      assert.match(fourthText, /İstenen pencere: 25 Eki – 25 Ekim 2026 · Saat dilimi: Europe\/Brussels/);
      assert.match(fourthText, /Gönderilen veride bulunan tarihler: 22 Eki – 4 Aralık 2026/);
      assert.match(fourthText, /Kaynak saat dilimleri: Pacific\/Honolulu, UTC/);
      // Three fields fit without scrolling, so this list is not a named scroll region
      // (scroll-focus.js); the long list of the first turn is checked as one above.
      const journalFields = fourth.locator('.chat-transfer-fields').last();
      await journalFields.locator('summary').click();
      assert.equal(await journalFields.getByText('entries[].entered_at', {exact: true}).isVisible(), true);
      const boundedDaily = {...call, counts: {...zero, daily_summaries: 366},
        requested: {first: '2025-09-29', last: '2026-09-29'},
        data_dates: {first: '2025-09-29', last: '2026-09-29'}, profile_dates: null,
        fields: ['days[].steps', 'derived.detail', 'derived.size_bytes', 'derived.suggested_range.start_date']};
      const boundedCalls = [...fourthCalls, boundedDaily];
      const boundedCounts = {...fourthCounts, daily_summaries: 366};
      await emit(page, {type: 'health_transfer', turn: 'fourth', status: 'active', calls: boundedCalls,
        counts: boundedCounts, failed_sends: 0});
      assert.match(await fourth.locator('.chat-transfer-body').textContent(), /Günlük özet: 366/);
      assert.match(await fourth.locator('.chat-transfer-body').textContent(), /Türetilmiş özet: 0/);
      const boundedFields = fourth.locator('.chat-transfer-fields').last();
      await boundedFields.locator('summary').click();
      assert.equal(await boundedFields.getByText('derived.size_bytes', {exact: true}).isVisible(), true);
      assert.equal(await boundedFields.getByText('days[].selection.steps.evidence.digest', {exact: true}).count(), 0);
      await geometry(page);
      // Reused bridge item id must produce a new answer, leaving the old answer intact.
      await emit(page, {type: 'message', id: 'answer', text: 'Yeni sohbet yanıtı\n' + 'Uzun araç kanıtı ve yorum.\n'.repeat(180)});
      await page.locator('#assistant-messages').evaluate(el => { el.scrollTop = el.scrollHeight; });
      assert.ok(await page.locator('#assistant-messages').evaluate(el =>
        el.scrollHeight > el.clientHeight && el.scrollTop + el.clientHeight >= el.scrollHeight - 2));
      await geometry(page);
      // Rendered Markdown ends with a newline text node after </p>; the words are what must not grow.
      assert.equal((await first.locator('.chat-assistant .chat-content').textContent()).trim(), 'İlk yanıt');
      assert.equal(await page.locator('.chat-assistant').count(), 3);
      await emit(page, {type: 'health_transfer', turn: 'fourth', status: 'completed', calls: boundedCalls, counts: boundedCounts, failed_sends: 0});
      await emit(page, {type: 'done', status: 'completed'});
      await page.locator('#assistant-new').click();
      await page.waitForFunction(() => !document.querySelector('#assistant-input').disabled);
      assert.equal(await page.locator('.chat-turn, .chat-transfer, .chat-boundary').count(), 0);
      await question('Sıfırdan', 'fifth');
      assert.equal(await page.locator('.chat-transfer-fields').count(), 0);
      await emit(page, {...proposal, operation_id: 'c'.repeat(43)});
      const lastApproval = page.locator('.chat-confirmation');
      await Promise.all([page.waitForRequest(req => req.url().endsWith('/plugin-confirmations')),
        lastApproval.getByRole('button').click()]);
      await emit(page, {type: 'done', status: 'completed'});
      finishApproval();
      await lastApproval.getByText('Onay iletildi.').waitFor();
      await geometry(page);
      await checkChunkOnlyReceipt(page, 'tr');
      await checkFilteredArchiveReceipt(page, 'tr', 'apple');
      await checkFilteredArchiveReceipt(page, 'tr', 'garmin');
      await checkSampleArchiveReceipts(page, 'tr');
      await page.evaluate(() => localStorage.setItem('healthos.language', 'en'));
      await page.reload();
      await page.waitForFunction(() => document.documentElement.lang === 'en');
      await page.locator('#assistant-open').click();
      assert.match(await page.locator('#assistant-data-notice').textContent(), /evidence digests and counts/);
      assert.match(await page.locator('#assistant-data-notice').textContent(), /workout GPS routes included, is sent to OpenAI/);
      await geometry(page);
      await page.waitForFunction(() => !document.querySelector('#assistant-input').disabled);
      await checkChunkOnlyReceipt(page, 'en');
      await checkFilteredArchiveReceipt(page, 'en', 'apple');
      await checkFilteredArchiveReceipt(page, 'en', 'garmin');
      await checkSampleArchiveReceipts(page, 'en');
      console.log(`PASS ${width}x${height}: turn receipts, long accessible fields, reset, reconnect, keyboard and no page overflow`);
      await page.close();
    }
    await checkLazyTransferView(browser);
    await checkTerminalTransferRetry(browser);
  } finally {
    await browser.close();
  }
});
