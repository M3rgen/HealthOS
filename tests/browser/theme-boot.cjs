// Synthetic fixtures; no live account records.
// The chosen theme is kept in the offline copy of the appearance selection and put on <html> before
// the first paint: store an id, reload, and read data-theme at DOMContentLoaded and after boot. The sheets come
// from the runner's stand-in backend, which has every theme of themes/ installed.
//   HEALTHOS_TEST_URL=http://127.0.0.1:5174 node tests/browser/theme-boot.cjs
const assert = require('node:assert/strict');
const path = require('node:path');
const { BASE, launch } = require('./lib.cjs');
const fx = require(path.join(__dirname, '../../frontend/preview/fixtures.cjs'));
const { installed } = require('../../frontend/preview/installed-themes.cjs');

async function mock(page, problems) {
  const origin = new URL(BASE).origin;
  await page.route('**/*', (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) { problems.push(`external request: ${url.href}`); return route.abort(); }
    const p = url.pathname;
    if (p === '/health') return route.fulfill({ json: fx.health });
    if (p === '/api/dashboard') return route.fulfill({ json: fx.dashboard(url.searchParams) });
    if (p === '/sync/status') return route.fulfill({ json: fx.syncStatus });
    if (p.startsWith('/api/themes')) return route.continue();
    if (/^\/(api|sync|auth)\//.test(p)) return route.fulfill({ status: 404, json: {} });
    return route.continue();
  });
  await page.routeWebSocket(u => u.searchParams.has('token'), ws => ws.send(JSON.stringify({ type: 'connected' })));
  await page.routeWebSocket(/\/api\/codex\/chat$/, () => {});
}

(async () => {
  const browser = await launch();
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const page = await context.newPage();
    const problems = [];
    page.on('pageerror', e => problems.push(`pageerror: ${e.message}`));
    await mock(page, problems);
    // The attribute at the moment the parser reaches <body>: after the head scripts, before any
    // module of the bundle (deferred) has run, so only a script in <head> can have set it.
    await page.addInitScript(() => {
      const watch = new MutationObserver(() => {
        if (!document.body) return;
        window.__themeAtBody = document.documentElement.dataset.theme ?? null;
        watch.disconnect();
      });
      watch.observe(document, { childList: true, subtree: true });
      // No frame is produced while a stylesheet the parser wrote is pending, so the first animation
      // frame sees what the first paint will show.
      requestAnimationFrame(() => {
        window.__firstFrame = { at: performance.now(), page: getComputedStyle(document.documentElement).getPropertyValue('--page').trim() };
      });
    });
    const early = () => page.evaluate(() => window.__themeAtBody);
    const store = value => page.evaluate(v => localStorage.setItem('healthos.appearance', v), JSON.stringify(value));

    await page.goto(BASE);
    await page.waitForFunction(() => document.documentElement.dataset.appearanceReady === '');
    assert.equal(await early(), null, 'no theme chosen: no attribute');

    const token = name => page.evaluate(n => getComputedStyle(document.documentElement).getPropertyValue(n).trim(), name);
    const nil = await token('--page');
    // Every sheet is held back for a moment: the page must not paint without it.
    await page.route('**/api/themes/*.css?*', async route => {
      await new Promise(resolve => setTimeout(resolve, 300));
      return route.continue();
    });
    const pages = new Set([nil]);
    for (const theme of ['nil', ...installed()]) {
      await store({ logo: 'yurt', theme });
      await page.reload();
      await page.waitForFunction(() => document.documentElement.dataset.appearanceReady === '');
      assert.equal(await early(), theme);
      assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), theme, `${theme} stays after boot`);
      const sheets = await page.evaluate(() => [...document.querySelectorAll('link[data-theme-sheet]')].map(link => ({
        id: link.id, frame: window.__firstFrame, arrived: performance.getEntriesByName(link.href)[0].responseEnd })));
      if (theme === 'nil') {
        assert.deepEqual(sheets, [], 'the default theme loads no sheet');
        assert.equal(await token('--page'), nil);
        continue;
      }
      assert.equal(sheets.length, 1, `${theme}: one sheet`);
      const colour = await token('--page');
      assert.ok(sheets[0].arrived > 250 && sheets[0].frame.at >= sheets[0].arrived && sheets[0].frame.page === colour,
        `${theme}: the first frame already has the theme ${JSON.stringify(sheets[0])}`);
      assert.ok(!pages.has(colour), `${theme} has its own page colour`);
      pages.add(colour);
      // Read when the sheet is there, also where the page starts before it (WebKit).
      assert.deepEqual(await page.evaluate(() => [document.querySelector('meta[name="theme-color"]').content, document.documentElement.dataset.notices]), [colour, theme === 'baski' ? 'light' : 'dark'], theme);
    }
    for (const bad of [{ theme: 'No id' }, { theme: 'Nil' }, { theme: '../x' }, { theme: 3 }, { logo: 'yurt' }]) {
      await store(bad);
      await page.reload();
      await page.waitForFunction(() => document.documentElement.dataset.appearanceReady === '');
      assert.equal(await early(), null, `${JSON.stringify(bad)}: attribute stays off`);
    }
    // A theme chosen on another device arrives with the server's answer and replaces this one.
    await store({ theme: 'kobalt' });
    await page.route('**/api/settings/appearance', route => route.fulfill({ json: { selection: { theme: 'baski' }, updated_at: '2026-10-16T10:00:00Z' } }));
    await page.reload();
    await page.waitForFunction(() => document.documentElement.dataset.theme === 'baski');
    assert.deepEqual(await page.evaluate(() => [...document.querySelectorAll('link[data-theme-sheet]')].map(link => [link.id, link.sheet.media.mediaText])), [['theme-sheet', 'all']]);
    assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme), 'light');
    // A sheet that cannot be fetched leaves the default theme, not the full-screen start failure.
    await page.unroute('**/api/settings/appearance');
    for (const [failure, answer] of Object.entries({ 'not installed': { status: 404, json: { detail: 'theme_not_installed' } }, 'server error': { status: 502, body: '<h1>502</h1>' }, 'no answer': null })) {
      await page.route('**/api/themes/kobalt.css?*', route => (answer ? route.fulfill(answer) : route.abort()));
      await store({ logo: 'dial', theme: 'kobalt' });
      await page.reload();
      await page.waitForFunction(() => document.documentElement.dataset.booted === 'true' && document.documentElement.dataset.appearanceReady === '');
      await page.waitForFunction(() => !('theme' in document.documentElement.dataset)); // A missing sheet: the default theme.
      assert.equal(await token('--page'), nil, failure);
      assert.equal(await page.evaluate(() => document.querySelectorAll('link[data-theme-sheet]').length), 0, `${failure}: no broken link stays`);
      assert.equal(await page.locator('#boot-failure').count(), 0);
      assert.deepEqual(await page.evaluate(() => JSON.parse(localStorage.getItem('healthos.appearance'))), { logo: 'dial', theme: 'kobalt' }, `${failure}: the choice stays`);
      await page.unroute('**/api/themes/kobalt.css?*');
    }
    assert.deepEqual(problems, [], 'no page errors or external requests');
    console.log(`PASS theme-boot: Nil and ${installed().length} installed themes in place before first paint; what is no id, empty storage and a sheet that fails show the default`);
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
