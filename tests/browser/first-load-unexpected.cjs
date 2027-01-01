// Synthetic fixtures only. The first load can fail in a way no part of the page expects (main.js,
// firstRefresh). A failed request or a paint error has its own notice with a retry; anything else is
// said with a reload, in the interface's words only, and is no uncaught error of the page.
// Stood in for here by a browser call that throws while the saved time zone is applied.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run } = require('./lib.cjs');

const ZONE = 'Pacific/Auckland', DETAIL = 'synthetic-unexpected-detail';

run(async () => {
  const browser = await launch();
  try {
    for (const [language, viewport, message, label] of [
      ['tr', { width: 1366, height: 768 }, /^Veriler alınamadı/, 'Sayfayı yenile'],
      ['en', { width: 390, height: 844 }, /^Could not load the data/, 'Reload page'],
    ]) {
      const page = await browser.newPage({ viewport, timezoneId: 'UTC', reducedMotion: 'reduce' });
      const errors = [], logged = [];
      page.on('pageerror', error => errors.push(error.message));
      page.on('console', entry => logged.push(entry.text()));
      await page.addInitScript(({ language, zone, detail }) => {
        localStorage.setItem('healthos.language', language);
        // Only the first load fails: the reload the notice offers has to help.
        if (sessionStorage.getItem('loaded')) return;
        sessionStorage.setItem('loaded', '1');
        const Native = window.Option;
        window.Option = function (text, value, ...rest) {
          if (value === zone) throw new Error(detail);
          return new Native(text, value, ...rest);
        };
      }, { language, zone: ZONE, detail: DETAIL });
      let loads = 0;
      await page.route('**/*', route => {
        const url = new URL(route.request().url()), p = url.pathname;
        if (route.request().isNavigationRequest()) loads++;
        if (p.endsWith('.glb')) return route.abort();
        if (p === '/health') return route.fulfill({ json: fx.health });
        if (p === '/api/dashboard') return route.fulfill({ json: fx.dashboard(url.searchParams) });
        if (p === '/sync/status') return route.fulfill({ json: fx.syncStatus });
        if (p === '/api/settings/display') return route.fulfill({ json: {
          schema_version: 1, preferences: { timezone: ZONE, motion: false }, updated_at: '2026-09-01T08:00:00Z',
        } });
        if (/^\/(api|sync|auth|google-health)\//.test(p)) return route.fulfill({ status: 404, json: {} });
        return route.continue();
      });
      await page.routeWebSocket(/\/api\/codex\/chat$/, () => {});
      await page.goto(BASE);
      await page.locator('#notice .notice-action').waitFor();
      const notice = await page.evaluate(() => ({
        text: document.getElementById('notice-text').textContent,
        all: document.getElementById('notice').textContent,
        label: document.querySelector('#notice .notice-action').textContent,
        source: document.getElementById('notice').dataset.source,
        rows: document.querySelectorAll('#history-rows tr').length,
        fits: document.scrollingElement.scrollHeight <= innerHeight && document.scrollingElement.scrollWidth <= innerWidth,
      }));
      assert.match(notice.text, message);
      assert.equal(notice.label, label, 'a retry would run into the same failure: the page is loaded anew');
      assert.equal(notice.source, 'dashboard');
      assert.equal(notice.rows, 7, 'what had arrived stays on the page');
      assert.equal(notice.fits, true);
      assert.doesNotMatch([notice.all, ...logged].join('\n'), new RegExp(DETAIL), 'the cause is neither shown nor logged');
      assert.deepEqual(errors, []);
      assert.equal(loads, 1);
      await Promise.all([page.waitForEvent('load'), page.locator('#notice .notice-action').click()]);
      await page.waitForFunction(zone => document.getElementById('timezone').value === zone, ZONE);
      await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
      assert.equal(loads, 2);
      assert.equal(await page.locator('#notice').isHidden(), true, 'the page works after the reload');
      assert.deepEqual(errors, []);
      await page.close();
      console.log(`PASS an unexpected failure of the first load offers a reload (${language}, ${viewport.width}px)`);
    }
  } finally { await browser.close(); }
});
