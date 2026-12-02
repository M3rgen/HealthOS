// Cihazlarım on the System page: one card per physical device, the details dialog with the card's
// source records, the empty, Google-unavailable and failure states, an older service without
// cards, keyboard access and page containment at four viewport sizes. Synthetic fixtures only;
// no live account records.
const assert = require('node:assert/strict');
const path = require('node:path');
const { BASE, launch, run, until, shot, showSystemGroup } = require('./lib.cjs');
const fx = require(path.join(__dirname, '../../frontend/preview/fixtures.cjs'));

const sizes = [{width:1440,height:900}, {width:1280,height:720},
  {width:390,height:844}, {width:320,height:700}];
const contained = async page => assert.deepEqual(await page.evaluate(() => ({
  x:document.documentElement.scrollWidth > innerWidth,
  y:document.documentElement.scrollHeight > innerHeight,
  bodyX:document.body.scrollWidth > innerWidth, bodyY:document.body.scrollHeight > innerHeight,
})), {x:false,y:false,bodyX:false,bodyY:false});
const inside = async (page, selector, viewport) => {
  const box = await page.locator(selector).boundingBox();
  assert.ok(box && box.x >= 0 && box.y >= 0 && box.x + box.width <= viewport.width + 1 && box.y + box.height <= viewport.height + 1,
    `${selector} leaves the viewport: ${JSON.stringify(box)}`);
};

run(async () => {
  const browser = await launch();
  try {
    for (const viewport of sizes) {
      // Brussels on a New York machine: every shown time must follow the chosen zone.
      const context = await browser.newContext({viewport, timezoneId:'America/New_York'});
      await context.addInitScript(() => localStorage.setItem('healthos.timezone.v2', 'Europe/Brussels'));
      const page = await context.newPage();
      await page.clock.setFixedTime(new Date(fx.NOW));
      const errors = []; page.on('pageerror', error => errors.push(error.message));
      const state = {mode:'ok', requests:0};
      await page.route('**/health', route => route.fulfill({json:fx.health}));
      await page.route('**/api/dashboard?**', route => route.fulfill({json:fx.dashboard(new URL(route.request().url()).searchParams)}));
      await page.route('**/sync/status', route => route.fulfill({json:fx.syncStatus}));
      await page.route('**/api/sync/coverage?**', route => route.fulfill({json:fx.coverage(new URL(route.request().url()).searchParams)}));
      await page.route('**/api/webhooks/status', route => route.fulfill({json:fx.webhookStatus}));
      await page.route('**/api/devices', route => {
        state.requests++;
        if (state.mode === 'fail') return route.fulfill({status:503,json:{detail:'private upstream error'}});
        if (state.mode === 'empty') return route.fulfill({json:{...fx.devices, devices:[], groups:[]}});
        if (state.mode === 'seven') return route.fulfill({json:fx.sevenRecords});
        if (state.mode === 'legacy') { const { groups, ...report } = fx.devices; return route.fulfill({json:report}); }
        if (state.mode === 'apple-archive') return route.fulfill({json:fx.appleDevices});
        if (state.mode === 'google-down') return route.fulfill({json:{...fx.devices, google:'unavailable',
          devices:fx.devices.devices.map(({google_last_sync, google_device_type, ...device}) => device)}});
        return route.fulfill({json:fx.devices});
      });
      await page.goto(BASE);
      await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
      assert.equal(state.requests, 0, 'the overview never asks for the device list');
      await page.getByRole('button', {name:'Sistem', exact:true}).click();
      await until(() => state.requests === 1, 'device request starts with the System page');
      await page.waitForFunction(() => document.querySelectorAll('#devices-list .device-row').length === 4);
      await showSystemGroup(page, 'devices');

      // One card per device, the renamed watch merged; status text next to its colour.
      const rows = page.locator('#devices-list .device-row');
      assert.deepEqual(await rows.locator('.device-name').allTextContents(), ['Fitbit Air', 'Garmin', 'iPhone', 'Aria Example']);
      assert.deepEqual(await rows.locator('.dot').allTextContents(), ['Bağlı', 'Bağlı', 'Gecikmeli', 'Kopuk']);
      assert.deepEqual(await rows.locator('.dot').evaluateAll(els => els.map(el => el.className)), ['dot good', 'dot good', 'dot warning', 'dot bad']);
      assert.doesNotMatch(await page.locator('#devices-list').textContent(), /Google Fitbit Air/);
      assert.match(await page.locator('#devices-summary').textContent(), /^4 cihaz · 2 bağlı · 1 gecikmeli · 1 kopuk$/);
      const thresholds = page.locator('#devices-thresholds');
      const statusNote = page.locator('.device-status-note summary');
      assert(await thresholds.isHidden());
      await statusNote.press('Space');
      assert(await thresholds.isVisible());
      assert.match(await thresholds.textContent(), /48 saat.*7 gün/);
      await statusNote.press('Space');
      assert(await thresholds.isHidden());
      // Relative age from the frozen clock, exact Brussels time in the tooltip (CEST = UTC+2).
      const watch = rows.nth(0);
      assert.match(await watch.locator('.device-meta').textContent(), /Son veri: 25 dk önce/);
      assert.match(await watch.locator('.device-meta time').first().getAttribute('title'), /16 Ekim 2026 16:05/);
      assert.match(await watch.locator('.device-meta').textContent(), /5 veri türü/);
      assert.match(await watch.locator('.device-meta').textContent(), /Google son eşitleme: 18 dk önce/);
      assert.doesNotMatch(await rows.nth(2).locator('.device-meta').textContent(), /Google son eşitleme/);
      assert.match(await rows.nth(2).locator('.device-meta').textContent(), /Son veri: 2 gün önce/);
      assert.match(await rows.nth(3).locator('.device-meta').textContent(), /Son veri: 1 ay önce/);
      assert.deepEqual(await rows.locator('.device-kind').allTextContents(),
        ['Google Health üzerinden', 'Garmin Connect', 'Google Health üzerinden', 'Google Health üzerinden']);
      assert.equal(await page.locator('#devices-google-note').isHidden(), true);
      await contained(page);
      await page.screenshot({path:shot(`devices-${viewport.width}.png`)});

      // Details by keyboard: the old name, every data type and the sightings; focus returns.
      const open = page.getByRole('button', {name:'Fitbit Air ayrıntıları', exact:true});
      await open.focus(); await page.keyboard.press('Enter');
      assert.equal(await page.locator('#devices-dialog').evaluate(el => el.open), true);
      assert.equal(await page.locator('#devices-dialog-title').textContent(), 'Fitbit Air');
      const details = await page.locator('#devices-details').textContent();
      assert.match(details, /Eski adlar.*Google Fitbit Air/);
      assert.match(details, /Günlük dinlenme nabzı.*Nabız.*Oksijen doygunluğu.*Uyku.*Adım/);
      assert.match(details, /İlk görülme.*2 Kasım 2025/);
      assert.match(details, /Son görülme.*16 Ekim 2026 16:15/);
      assert.match(details, /Son veri.*16 Ekim 2026 16:05 · 25 dk önce/);
      assert.match(details, /Google son eşitleme.*16 Ekim 2026 16:12/);
      assert.match(details, /Durum\s*Bağlı/);
      assert.match(details, /Bağlantı\s*Google Health üzerinden/);
      assert.match(details, /Platform\s*Fitbit.*Cihaz türü\s*Saat/);
      assert.match(details, /Kaynak kayıtları \(1\)\s*Fitbit AirVeri türleri \(5\): /);
      assert.doesNotMatch(details, /A4B5C6D7E8F9|\.json|fingerprint/i);
      await inside(page, '#devices-dialog', viewport);
      await contained(page);
      await page.keyboard.press('Escape');
      assert.equal(await open.evaluate(el => el === document.activeElement), true);
      await page.getByRole('button', {name:'iPhone ayrıntıları', exact:true}).click();
      assert.match(await page.locator('#devices-details').textContent(), /Üretici\s*Example Inc\..*Uygulama\s*com\.example\.health/);
      assert.doesNotMatch(await page.locator('#devices-details').textContent(), /Eski adlar/);
      await page.getByRole('button', {name:'Cihaz ayrıntılarını kapat', exact:true}).click();
      assert.equal(await page.locator('#devices-dialog').evaluate(el => el.open), false);

      // Google unavailable: the archive rows stay, the note appears, no sync line.
      state.mode = 'google-down';
      await page.getByRole('button', {name:'Durumu yenile', exact:true}).click();
      await page.waitForFunction(() => !document.querySelector('#devices-google-note').hidden);
      assert.equal(await rows.count(), 4);
      assert.doesNotMatch(await page.locator('#devices-list').textContent(), /Google son eşitleme/);
      await contained(page);

      // Empty archive.
      state.mode = 'empty';
      await page.getByRole('button', {name:'Durumu yenile', exact:true}).click();
      await page.waitForFunction(() => document.querySelector('#devices-summary').textContent === 'Henüz cihaz görülmedi.');
      assert.equal(await rows.count(), 0);
      await contained(page);

      // Failure: a retry button, no upstream detail, then recovery by keyboard.
      state.mode = 'fail';
      await page.getByRole('button', {name:'Durumu yenile', exact:true}).click();
      await page.waitForFunction(() => document.querySelector('#devices-summary').textContent === 'Cihaz listesi alınamadı.');
      assert.doesNotMatch(await page.locator('.devices-panel').textContent(), /private/);
      assert.equal(await rows.count(), 0);
      state.mode = 'ok';
      const retry = page.getByRole('button', {name:'Cihazları yeniden al', exact:true});
      await retry.focus(); await page.keyboard.press('Enter');
      await page.waitForFunction(() => document.querySelectorAll('#devices-list .device-row').length === 4);
      assert.equal(await retry.isHidden(), true);

      // Seven source records of one account: three cards, each naming its connection; the
      // record without a dataSource and the one named only "FITBIT" sit inside the watch's card.
      state.mode = 'seven';
      await page.getByRole('button', {name:'Durumu yenile', exact:true}).click();
      await page.waitForFunction(() => document.querySelectorAll('#devices-list .device-row').length === 3);
      assert.deepEqual(await rows.locator('.device-name').allTextContents(), ['Fitbit Charge 7', 'Venu 3', 'Apple Sağlık']);
      assert.deepEqual(await rows.locator('.device-kind').allTextContents(), ['Google Health üzerinden', 'Garmin Connect', 'Google Health üzerinden']);
      assert.deepEqual(await rows.locator('.dot').allTextContents(), ['Bağlı', 'Bağlı', 'Gecikmeli']);
      assert.match(await page.locator('#devices-summary').textContent(), /^3 cihaz · 2 bağlı · 1 gecikmeli$/);
      assert.doesNotMatch(await page.locator('#devices-list').textContent(), /no dataSource|FITBIT|com\.apple/);
      await contained(page);
      await page.screenshot({path:shot(`devices-seven-${viewport.width}.png`)});
      await page.getByRole('button', {name:'Fitbit Charge 7 ayrıntıları', exact:true}).click();
      const watchCard = await page.locator('#devices-details').textContent();
      assert.match(watchCard, /Kaynak kayıtları \(4\)/);
      assert.deepEqual(await page.locator('#devices-details .device-member-name').allTextContents(),
        ['Fitbit Charge 7', 'Fitbit Charge 7', '(no dataSource)', 'FITBIT']);
      assert.match(watchCard, /Kaynak kimlikleri\s*7a0000000001, 7a0000000002, 7a0000000003, 7a0000000004/);
      await inside(page, '#devices-dialog', viewport);
      await page.keyboard.press('Escape');
      await page.getByRole('button', {name:'Apple Sağlık ayrıntıları', exact:true}).click();
      assert.equal(await page.locator('#devices-dialog-title').textContent(), 'Apple Sağlık');
      assert.deepEqual(await page.locator('#devices-details .device-member-name').allTextContents(),
        ['com.apple.workout', 'com.apple.mindfulsession']);
      await page.keyboard.press('Escape');

      // An older service sends no cards: one row per record, as before.
      state.mode = 'legacy';
      await page.getByRole('button', {name:'Durumu yenile', exact:true}).click();
      await page.waitForFunction(() => document.querySelectorAll('#devices-list .device-row').length === 4);
      assert.deepEqual(await rows.locator('.device-name').allTextContents(), ['Fitbit Air', 'iPhone', 'Aria Example', 'Garmin']);
      assert.match(await rows.nth(0).locator('.device-kind').textContent(), /Fitbit · Saat/);
      assert.match(await rows.nth(1).locator('.device-kind').textContent(), /Apple Sağlık · Telefon/);
      await page.getByRole('button', {name:'iPhone ayrıntıları', exact:true}).click();
      assert.match(await page.locator('#devices-details').textContent(), /Üretici\s*Example Inc\./);
      assert.doesNotMatch(await page.locator('#devices-details').textContent(), /Kaynak kayıtları/);
      await page.keyboard.press('Escape');

      // Apple remains in the archive when deselected. The relayed phone has only one card.
      state.mode = 'apple-archive';
      await page.getByRole('button', {name:'Durumu yenile', exact:true}).click();
      const directApple = rows.filter({ hasText: 'iPhone SE' });
      await directApple.waitFor();
      const phone = rows.filter({ has: page.locator('.device-name', { hasText: /^iPhone$/ }) });
      assert.equal(await phone.count(), 1);
      assert.deepEqual(await phone.locator('.device-kind').allTextContents(), ['Google', 'Apple Sağlık']);
      assert.match(await directApple.locator('.device-kind').textContent(), /Apple Sağlık · Telefon/);
      assert.equal(await page.locator('#apple-import-panel').isHidden(), true);
      await phone.getByRole('button').click();
      const appleDetails = await page.locator('#devices-details').textContent();
      assert.match(appleDetails, /Apple Sağlık son içe aktarma\s*16 Ekim 2026 16:21/);
      assert.match(appleDetails, /Apple Sağlık kanalları\s*Sağlık dışa aktarması · Health Auto Export/);
      assert.match(appleDetails, /Apple Sağlık veri türleri\s*AdımNabız değişkenliği \(HRV\) · SDNN/);
      await page.keyboard.press('Escape');
      await directApple.getByRole('button').click();
      assert.match(await page.locator('#devices-details').textContent(), /Sağlayıcılar\s*Apple Sağlık/);
      await inside(page, '#devices-dialog', viewport);
      await page.keyboard.press('Escape');
      await contained(page);
      assert.deepEqual(errors, []);
      await context.close();
    }
  } finally { await browser.close(); }
});
