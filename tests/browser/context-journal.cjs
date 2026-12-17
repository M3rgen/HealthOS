// Synthetic entries and labels. Exercise the dialog through the same shared mock as other browser checks.
const assert = require('node:assert/strict');
const { BASE, launch, run } = require('./lib.cjs');
const { mock, contained } = require('./helpers/accessibility.cjs');

const root = '/api/context-journal';
const zone = 'Europe/Brussels';
const now = '2026-10-25T05:30:00.000Z';
const cutoff = '2026-10-24T17:30:00.000Z';
const seededLabelId = '00000000-0000-4000-8000-000000000001';
const modulePath = /\/(?:styles\/)?context-journal(?:-[\w-]+)?\.(?:js|css)$/;

const row = (dialog, kind) => dialog.locator(`[data-kind="${kind}"]`);
const action = (parent, name) => parent.locator(`button[data-action="${name}"]`);
const entryRow = (dialog, id) => dialog.locator(`li[data-entry-id="${id}"]`);

// Everything the page can keep in the browser: Web Storage, every IndexedDB database with each
// store's keys and records, cookies and Cache Storage. The app keeps its own appearance database;
// the journal must leave all of it exactly as it was before the journal was opened.
async function storage(page) {
  const kept = await page.evaluate(async () => {
    const request = action => new Promise((resolve, reject) => {
      const pending = action();
      pending.onsuccess = () => resolve(pending.result);
      pending.onerror = () => reject(pending.error);
    });
    const databases = [];
    for (const { name, version } of (await indexedDB.databases()).sort((a, b) => a.name.localeCompare(b.name))) {
      const db = await request(() => indexedDB.open(name));
      const stores = {};
      for (const store of [...db.objectStoreNames].sort()) {
        const objects = db.transaction(store, 'readonly').objectStore(store);
        const [keys, values] = await Promise.all([request(() => objects.getAllKeys()), request(() => objects.getAll())]);
        stores[store] = JSON.stringify([keys, values]);
      }
      db.close();
      databases.push({ name, version, stores });
    }
    const caches = [];
    for (const name of (await self.caches.keys()).sort()) {
      const cache = await self.caches.open(name);
      caches.push({ name, requests: (await cache.keys()).map(item => item.url).sort() });
    }
    return {
      local: Object.entries(localStorage).sort(),
      session: Object.entries(sessionStorage).sort(),
      cookie: document.cookie,
      databases,
      caches,
    };
  });
  return { ...kept, cookies: await page.context().cookies() };
}

async function start(page) {
  await page.clock.setFixedTime(new Date(now));
  await page.addInitScript(zone => localStorage.setItem('healthos.timezone.v2', zone), zone);
  await mock(page);
  await page.goto(`${BASE}/#/measurements`);
  await page.waitForFunction(() => document.documentElement.dataset.booted === 'true');
  await page.locator('#measurement-rows tr').first().waitFor();
  await contained(page);
}

async function post(page, path, click) {
  const posted = page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname === root + path);
  await click();
  const response = await posted;
  assert.equal(response.status(), 201);
  const request = response.request();
  assert.equal(request.headers()['x-healthos-request'], '1');
  return { body: request.postDataJSON(), result: await response.json() };
}

async function phone(browser) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, timezoneId: zone,
    locale: 'tr-TR', isMobile: true, hasTouch: true, reducedMotion: 'reduce' });
  const errors = [], resources = [], writes = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith(root) || modulePath.test(path)) resources.push(path);
    if (path.startsWith(root) && request.method() === 'POST') writes.push(path);
  });
  await start(page);
  assert.deepEqual(resources, []);
  assert.equal(await page.locator('#context-journal-dialog').count(), 0);
  const before = await storage(page);
  const opener = page.getByRole('button', { name: 'Bağlam', exact: true });
  const dialog = page.getByRole('dialog', { name: 'Bağlam günlüğü' });
  await opener.tap();
  await dialog.getByText('Son 48 saatte kayıt yok.', { exact: false }).waitFor();
  const caffeine = row(dialog, 'caffeine');
  const first = await post(page, '/entries', () => caffeine.getByRole('button', { name: 'Şimdi', exact: true }).tap());
  await entryRow(dialog, first.body.id).waitFor();
  assert.deepEqual(writes, [root + '/entries']);
  assert.deepEqual(first.body, { id: first.body.id, kind: 'caffeine', answer: 'value', timezone: zone, event_at: now, precision: 'exact' });
  assert(resources.some(path => /context-journal(?:-[\w-]+)?\.js$/.test(path)));
  assert(resources.some(path => /context-journal(?:-[\w-]+)?\.css$/.test(path)));

  for (const [label, answer] of [['Yok', 'absent'], ['Bilmiyorum', 'unknown']]) {
    const { body } = await post(page, '/entries', () => caffeine.getByRole('button', { name: label, exact: true }).click());
    assert.deepEqual(body, { id: body.id, kind: 'caffeine', answer, timezone: zone, window_start: cutoff, window_end: now });
    await entryRow(dialog, body.id).getByText(answer === 'absent' ? /içinde yok/ : /için bilinmiyor/).waitFor();
  }
  const rested = await post(page, '/entries', () => row(dialog, 'restedness').getByRole('button', { name: '3', exact: true }).click());
  assert.equal(rested.body.score, 3);
  assert.equal(rested.body.event_at, now);
  assert.equal(rested.body.precision, 'exact');
  await entryRow(dialog, rested.body.id).waitFor();

  const medication = row(dialog, 'medication');
  const labels = medication.getByRole('combobox', { name: 'Etiket' });
  await labels.selectOption({ label: 'fixture-label-qz7' });
  const med = await post(page, '/entries', () => action(medication, 'now').click());
  assert.equal(med.body.label_id, seededLabelId);
  await entryRow(dialog, med.body.id).getByText(/fixture-label-qz7/).waitFor();
  await labels.selectOption({ label: 'Yeni etiket' });
  await medication.getByLabel('Yeni etiket', { exact: true }).fill('fixture-label-qz8');
  const label = await post(page, '/labels', () => action(medication, 'save-label').click());
  assert.deepEqual(label.body, { kind: 'medication', name: 'fixture-label-qz8' });
  await page.waitForFunction(id => document.querySelector('[data-kind="medication"] select').value === id, label.result.id);

  await entryRow(dialog, first.body.id).getByRole('button', { name: 'Düzelt' }).click();
  await dialog.getByText('Düzeltiliyor: Kafein').waitFor();
  const correction = await post(page, `/entries/${first.body.id}/correct`, () => action(caffeine, 'ago30').click());
  assert.equal(correction.body.event_at, '2026-10-25T05:00:00.000Z');
  assert.equal(correction.body.precision, 'approximate');
  await entryRow(dialog, first.body.id).waitFor({ state: 'detached' });
  const corrected = entryRow(dialog, correction.body.id);
  const count = writes.length;
  await corrected.getByRole('button', { name: 'Geri al' }).click();
  await corrected.getByRole('button', { name: 'Onayla' }).waitFor();
  await corrected.getByRole('button', { name: 'Geri al' }).waitFor();
  assert.equal(writes.length, count);
  await corrected.getByRole('button', { name: 'Geri al' }).click();
  const withdrawal = await post(page, `/entries/${correction.body.id}/withdraw`, () => corrected.getByRole('button', { name: 'Onayla' }).click());
  assert.deepEqual(withdrawal.body, { id: withdrawal.body.id, timezone: zone });
  await corrected.waitFor({ state: 'detached' });

  await action(caffeine, 'pick').click();
  await caffeine.locator('input[type="datetime-local"]').fill('2026-03-29T02:30');
  await action(caffeine, 'save-time').click();
  await caffeine.getByText('Bu saat bu saat diliminde yok.').waitFor();
  await caffeine.locator('input[type="datetime-local"]').fill('2026-10-25T02:30');
  const beforeChoice = writes.length;
  await action(caffeine, 'save-time').click();
  await caffeine.getByText('Bu saat iki kez geçti; hangisi?').waitFor();
  assert.equal(writes.length, beforeChoice);
  const offsets = action(caffeine, 'offset');
  assert.equal(await offsets.count(), 2);
  assert.notEqual(await offsets.first().textContent(), await offsets.last().textContent());
  const overlap = await post(page, '/entries', () => offsets.last().click());
  assert.equal(overlap.body.event_at, '2026-10-25T01:30:00.000Z');
  assert.equal(overlap.body.precision, 'approximate');
  await entryRow(dialog, overlap.body.id).waitFor();

  const illness = row(dialog, 'feeling_ill');
  const onset = await post(page, '/entries', () => action(illness, 'now').click());
  await entryRow(dialog, onset.body.id).waitFor();
  await page.clock.setFixedTime(new Date('2026-10-25T05:35:00Z'));
  const ended = await post(page, `/entries/${onset.body.id}/correct`, () => action(illness, 'ended').click());
  assert.equal(ended.body.window_start, now);
  assert.equal(ended.body.window_end, '2026-10-25T05:35:00.000Z');
  await entryRow(dialog, ended.body.id).waitFor();

  await contained(page);
  await page.keyboard.press('Escape');
  await dialog.waitFor({ state: 'hidden' });
  await page.waitForFunction(() => document.activeElement?.id === 'context-open');
  await contained(page);
  assert.deepEqual(await storage(page), before);
  assert.deepEqual(errors, []);
  console.log('PASS 390x844: lazy assets, two taps, distinct answers, rating, labels, correction, withdrawal, overlap, illness and storage');
  await page.close();
}

async function englishFloor(browser) {
  const page = await browser.newPage({ viewport: { width: 320, height: 256 }, timezoneId: zone, locale: 'en-GB', reducedMotion: 'reduce' });
  await start(page);
  const dialog = page.getByRole('dialog', { name: 'Context journal' });
  await page.route(url => url.pathname === root + '/entries', route =>
    route.fulfill({ status: 504, json: { detail: 'Database read timed out. Please try again.' } }), { times: 1 });
  const opener = page.getByRole('button', { name: 'Context', exact: true });
  await opener.click();
  await dialog.getByText(/Reading entries timed out/).waitFor();
  assert.equal(await dialog.getByText(/No entries in the last 48 hours/).count(), 0);
  const bounds = await dialog.boundingBox();
  assert(bounds.x >= 0 && bounds.y >= 0 && bounds.x + bounds.width <= 320 && bounds.y + bounds.height <= 256, JSON.stringify(bounds));
  assert(await dialog.locator('.journal-body').evaluate(body => body.scrollHeight > body.clientHeight));
  await contained(page);
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await opener.click();
  await dialog.getByText(/No entries in the last 48 hours/).waitFor();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await contained(page);
  console.log('PASS 320x256: English dialog, distinct timeout and empty states, internal scrolling and page containment');
  await page.close();
}

async function desktop(browser) {
  const page = await browser.newPage({ viewport: { width: 1366, height: 768 }, timezoneId: zone,
    locale: 'en-GB', reducedMotion: 'reduce' });
  await start(page);
  await page.getByRole('button', { name: 'Context', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Context journal' });
  await dialog.getByRole('heading', { name: 'Caffeine' }).waitFor();
  await contained(page);
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await contained(page);
  console.log('PASS 1366x768: English dialog and page containment');
  await page.close();
}

run(async () => {
  const browser = await launch();
  try {
    await phone(browser);
    await englishFloor(browser);
    await desktop(browser);
  } finally { await browser.close(); }
});
