// The page and the small appearance server shared by the theme gallery's checks. Synthetic fixtures.
const fx = require('../../../frontend/preview/fixtures.cjs');
const { BASE, showSystemGroup } = require('../lib.cjs');

const LISTED = ['nil', ...require('../../../frontend/preview/installed-themes.cjs').installed()];
const SETTINGS = '/api/settings/appearance';
const sheetOf = id => new RegExp(`/api/themes/${id}\\.css(\\?|$)`); // Every request has a number after it (theme-ids.js).

/**
 * A page with its own small server for the appearance selection; `server.fail` refuses writes (with this status, or 503),
 * `server.hold` (a promise) keeps them waiting, `server.lose` stores them but loses the answer (and with
 * 'down' the server with it), `server.down` leaves every request without an answer. The installed themes are the
 * runner's (all of themes/), or `server.list`; `server.holdList` keeps their list waiting. */
async function open(browser, { theme, font, language = 'tr', clock = true, ...options }) {
  const page = await browser.newPage({ reducedMotion: 'reduce', timezoneId: 'UTC', ...options });
  const server = { selection: theme ? { theme } : {}, updated: theme ? fx.NOW : null, puts: [], sheets: [], fail: false, problems: [], hold: null, lose: false, down: false };
  if (font) {
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Page.setFontSizes', { fontSizes: { standard: font, fixed: Math.round(font * 0.8125) } });
  }
  page.on('pageerror', error => server.problems.push(error.message));
  // A fixed clock also replaces requestAnimationFrame, so the first-frame check runs without one.
  if (clock) await page.clock.setFixedTime(new Date(fx.NOW));
  await page.addInitScript(([lang, id]) => {
    localStorage.setItem('healthos.language', lang);
    if (id && !localStorage.getItem('healthos.appearance')) localStorage.setItem('healthos.appearance', JSON.stringify({ theme: id }));
    requestAnimationFrame(() => { window.__firstPage = getComputedStyle(document.documentElement).getPropertyValue('--page').trim(); });
  }, [language, theme]);
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname, q = url.searchParams;
    if (url.origin !== new URL(BASE).origin) { server.problems.push(`external request: ${url.href}`); return route.abort(); }
    if (server.down) return route.abort();
    if (p === SETTINGS) {
      if (request.method() === 'PUT') {
        await server.hold;
        if (server.fail) return route.fulfill({ status: server.fail === true ? 503 : server.fail, json: { detail: 'Sentetik hata' } });
        server.selection = request.postDataJSON();
        server.puts.push(server.selection);
        server.updated = new Date(Date.parse(fx.NOW) + server.puts.length).toISOString(); // Every write has its own time.
        if (server.lose) { server.down = server.lose === 'down'; return route.abort('connectionreset'); }
      } else await server.holdRead;
      return route.fulfill({ json: { selection: server.selection, updated_at: server.updated } });
    }
    if (p === '/api/dashboard/baseline') return route.fulfill(fx.baselineReply(q));
    const known = { '/health': fx.health, '/api/dashboard': fx.dashboard, '/api/dashboard/history': fx.history,
      '/api/dashboard/measurements': fx.measurements, '/api/dashboard/workouts': fx.workouts, '/api/sync/coverage': fx.coverage,
      '/api/webhooks/status': fx.webhookStatus, '/api/devices': fx.devices, '/sync/status': fx.syncStatus }[p];
    if (known) return route.fulfill({ json: typeof known === 'function' ? known(q) : known });
    if (p === '/api/themes') { await server.holdList; return server.list ? route.fulfill({ json: { themes: server.list } }) : route.continue(); }
    if (sheetOf('[^/]+').test(p)) { server.sheets.push(p); return route.continue(); } // From the runner's stand-in.
    if (/^\/(api|sync|auth|google-health)\//.test(p)) return route.fulfill({ status: 404, json: {} });
    return route.continue();
  });
  await page.routeWebSocket(u => u.searchParams.has('token'), ws => ws.send(JSON.stringify({ type: 'connected' })));
  await page.routeWebSocket(/\/api\/codex\/chat$/, () => {});
  await page.goto(BASE);
  await ready(page);
  return { page, server };
}
const ready = page => page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7 &&
  document.documentElement.dataset.appearanceReady === '');
const shown = page => page.evaluate(() => document.documentElement.dataset.theme ?? 'nil');
const isShown = (page, id) => page.waitForFunction(theme => (document.documentElement.dataset.theme ?? 'nil') === theme, id);
const stored = page => page.evaluate(() => JSON.parse(localStorage.getItem('healthos.appearance') ?? '{}').theme ?? null);
const galleryOpen = page => page.locator('#appearance-dialog[open] .theme-grid[aria-busy="false"] .theme-card').first().waitFor();
/** Tries a theme from the gallery and waits until it is on the page and can be applied. */
const tryTheme = async (page, id) => {
  await page.locator(`[data-theme-id="${id}"]`).click();
  await isShown(page, id);
  await page.locator('.theme-bar .primary:not([aria-disabled="true"])').waitFor();
};
const focused = (page, selector) => page.waitForFunction(target => document.activeElement?.matches(target), selector);
const sheets = page => page.evaluate(() => [...document.querySelectorAll('link[data-theme-sheet]')].map(link => [link.id, link.sheet?.media.mediaText || 'all']));
const fits = page => page.evaluate(() => {
  const root = document.scrollingElement;
  return root.scrollWidth <= innerWidth && root.scrollHeight <= innerHeight;
});
/** Opened from the header where its button is on screen, else from Sistem › Ayarlar. */
async function openGallery(page) {
  if (await page.locator('#themes-open').isVisible()) await page.locator('#themes-open').click();
  else await openFromSystem(page);
  await galleryOpen(page);
}
async function openFromSystem(page) {
  await page.locator('[data-page="system"]').click();
  await showSystemGroup(page, 'settings');
  await page.locator('#appearance-open').click();
  await galleryOpen(page);
}

module.exports = { LISTED, sheetOf, open, ready, shown, isShown, stored, galleryOpen, tryTheme, focused, sheets, fits, openGallery, openFromSystem };
