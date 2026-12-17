// The System page counts synthetic identity outcomes only on request.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run, showSystemGroup } = require('./lib.cjs');

const sizes = [[1440, 900], [390, 844], [320, 700]];
const languages = {
  tr: { count: 'Say', value: '1.234', counted: 'Sayıldı:', failed: 'Sayılamadı. Yeniden deneyebilirsin.',
    known: 'Yeniden adlandırma zinciri kuruldu', missing: 'Geçmiş eksik: önce tam çalıştırma gerekli' },
  en: { count: 'Count', value: '1,234', counted: 'Counted:', failed: 'Could not count. You can try again.',
    known: 'Rename chain linked', missing: 'History incomplete: a full run is needed first' },
};

async function openSystem(page, language, health) {
  const state = { requests: 0, fail: false };
  await page.clock.setFixedTime(new Date(fx.NOW));
  await page.addInitScript(lang => localStorage.setItem('healthos.language', lang), language);
  await page.route('**/health', route => route.fulfill({ json: health }));
  await page.route('**/api/dashboard?**', route => route.fulfill({
    json: fx.dashboard(new URL(route.request().url()).searchParams),
  }));
  await page.route('**/sync/status', route => route.fulfill({ json: fx.syncStatus }));
  await page.route('**/api/sync/coverage?**', route => route.fulfill({
    json: fx.coverage(new URL(route.request().url()).searchParams),
  }));
  await page.route('**/api/webhooks/status', route => route.fulfill({ json: fx.webhookStatus }));
  await page.route('**/api/devices', route => route.fulfill({ json: fx.devices }));
  await page.route('**/api/settings/appearance', route => route.fulfill({ json: fx.appearanceSettings }));
  await page.route('**/api/identity/rules', route => {
    state.requests++;
    return state.fail
      ? route.fulfill({ status: 503, json: { detail: 'private upstream error' } })
      : route.fulfill({ json: fx.identityRules });
  });
  await page.routeWebSocket(/\/api\/codex\/chat$/, () => {});
  await page.goto(`${BASE}/#/system`);
  await page.waitForFunction(() => document.querySelectorAll('#devices-list .device-row').length > 0);
  await showSystemGroup(page, 'status');
  return state;
}

const measure = page => page.evaluate(() => {
  const root = document.scrollingElement, system = document.getElementById('system');
  const group = document.querySelector('.system-group[data-group="status"]');
  const vertical = el => /auto|scroll/.test(getComputedStyle(el).overflowY)
    && el.scrollHeight > el.clientHeight + 1;
  return {
    doc: root.scrollHeight <= innerHeight && root.scrollWidth <= innerWidth,
    systemFits: system.scrollHeight <= system.clientHeight + 1,
    nested: [...group.querySelectorAll('*')].filter(vertical).map(el => el.id || el.className),
  };
});

async function checkCounters(page, language, size) {
  const state = await openSystem(page, language, fx.health);
  const copy = languages[language];
  const button = page.locator('#identity-rules-count');
  await button.waitFor({ state: 'visible' });
  assert.equal(await button.textContent(), copy.count);
  assert.equal(state.requests, 0, 'opening System sends no counter request');
  await button.click();
  const status = page.locator('#identity-rules-status');
  await page.waitForFunction(prefix => document.getElementById('identity-rules-status').textContent.startsWith(prefix), copy.counted);
  assert.equal(state.requests, 1);
  assert.ok((await status.textContent()).startsWith(copy.counted));
  const table = page.locator('#identity-rules-result table');
  assert.equal(await table.count(), 1);
  assert.equal(await table.locator('th[scope="row"]').count(), 35);
  assert.equal(await table.locator('th[scope="rowgroup"]').count(), 6);
  assert.equal(await table.locator('tr').filter({ hasText: copy.known }).locator('td').first().textContent(), copy.value);
  assert.equal(await table.locator('tr').filter({ hasText: copy.missing }).locator('td').first().textContent(), '—');
  const last = table.locator('tbody tr').last();
  await last.scrollIntoViewIfNeeded();
  assert.ok(await last.evaluate(row => {
    const box = row.getBoundingClientRect();
    const group = row.closest('.system-group').getBoundingClientRect();
    return box.bottom <= group.bottom + 1 && box.top >= group.top - 1;
  }), 'the last counter is reachable in the status group');
  assert.deepEqual(await measure(page), { doc: true, systemFits: true, nested: [] }, size);

  state.fail = true;
  const previous = await table.textContent();
  await button.click();
  await page.waitForFunction(message => document.getElementById('identity-rules-status').textContent === message, copy.failed);
  assert.equal(state.requests, 2);
  assert.equal(await table.textContent(), previous);
  assert.equal(await button.isEnabled(), true);
}

run(async () => {
  const browser = await launch();
  try {
    for (const [width, height] of sizes) {
      for (const language of Object.keys(languages)) {
        const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce', hasTouch: width < 500 });
        await checkCounters(page, language, `${width}x${height} ${language}`);
        await page.close();
      }
    }
    const page = await browser.newPage();
    const state = await openSystem(page, 'tr', { ...fx.health, active_sources: [] });
    assert.equal(await page.locator('#identity-rules-panel').isVisible(), false);
    assert.equal(state.requests, 0);
    await page.close();
    console.log('PASS identity counters stay on demand at three screen sizes in both languages');
  } finally {
    await browser.close();
  }
});
