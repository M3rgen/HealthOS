// Synthetic fixtures only. A cold archive can take the server most of a minute for the overview's
// first answer (after a restart or the nightly backup). Until that first answer the page keeps its
// loading state instead of giving up at the usual 20 s and saying the data could not be loaded;
// it does give up, with the usual notice, once the first-load limit has passed. Later refreshes,
// with data on screen, keep the short limit. Time runs on Playwright's clock (AbortSignal.timeout
// included), so the check takes seconds.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run, until } = require('./lib.cjs');

const OLD_LIMIT_MS = 20_000;
const FIRST_LOAD_MS = 75_000;

async function open(browser, viewport) {
  const page = await browser.newPage({ viewport, timezoneId: 'UTC', reducedMotion: 'reduce' });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  // held: dashboard requests left unanswered until the test answers them (or never).
  const state = { dashboards: 0, held: [], hold: true };
  await page.clock.install({ time: new Date(fx.NOW) });
  await page.route('**/*', route => {
    const url = new URL(route.request().url()), p = url.pathname;
    if (p.endsWith('.glb')) return route.abort();
    if (p === '/health') return route.fulfill({ json: fx.health });
    if (p === '/api/dashboard') {
      state.dashboards++;
      if (state.hold) { state.held.push(route); return undefined; }
      return route.fulfill({ json: fx.dashboard(url.searchParams) });
    }
    if (p === '/sync/status') return route.fulfill({ json: fx.syncStatus });
    if (/^\/(api|sync|auth|google-health)\//.test(p)) return route.fulfill({ status: 404, json: {} });
    return route.continue();
  });
  await page.routeWebSocket(/\/api\/codex\/chat$/, () => {});
  await page.goto(BASE);
  await page.waitForFunction(() => document.documentElement.dataset.booted === 'true');
  await until(() => state.held.length === 1, 'the first dashboard request was sent');
  return { page, state, errors };
}

/** Answers every held dashboard request; one the page has given up on is already gone. */
async function answer(state) {
  for (const route of state.held.splice(0))
    await route.fulfill({ json: fx.dashboard(new URL(route.request().url()).searchParams) }).catch(() => {});
}

const look = page => page.evaluate(() => ({
  busy: document.getElementById('overview').getAttribute('aria-busy'),
  notice: document.getElementById('notice').hidden ? null : document.getElementById('notice').dataset.source ?? null,
  noticeText: document.getElementById('notice-text').textContent,
  stepsNote: document.getElementById('steps-note').textContent,
  stale: Boolean(document.querySelector('.metric-cards[data-stale]')),
  rows: document.querySelectorAll('#history-rows tr').length,
  fits: document.scrollingElement.scrollHeight <= innerHeight && document.scrollingElement.scrollWidth <= innerWidth,
}));

run(async () => {
  const browser = await launch();
  try {
    // A slow first answer: still loading past the old 20 s cut, then painted, no failure on the way.
    for (const viewport of [{ width: 1366, height: 768 }, { width: 390, height: 844 }]) {
      const { page, state, errors } = await open(browser, viewport);
      await page.clock.runFor(OLD_LIMIT_MS + 10_000);
      const waiting = await look(page);
      assert.equal(waiting.busy, 'true', 'the figures keep their loading state');
      assert.notEqual(waiting.notice, 'dashboard', 'no "could not load" notice while the server works');
      assert.notEqual(waiting.stepsNote, 'Veri alınamadı');
      assert.equal(waiting.fits, true, 'the loading page does not scroll');
      assert.equal(state.dashboards, 1, 'no second request while the first is pending');
      state.hold = false;
      await answer(state);
      await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7 &&
        document.getElementById('overview').getAttribute('aria-busy') === 'false');
      const painted = await look(page);
      assert.notEqual(painted.notice, 'dashboard');
      assert.equal(painted.stale, false);
      assert.equal(painted.fits, true, `${viewport.width}×${viewport.height}: one screen`);
      assert.deepEqual(errors, []);
      await page.close();
    }
    console.log('PASS a slow first answer keeps the loading state past 20 s and is painted when it arrives');

    // No answer at all: the first load gives up only after its own limit, with the usual notice.
    // The installed clock keeps flowing with real time between the request and runFor, so the
    // checks stay 10 s clear of the limit: a 1 s margin failed on a loaded GitHub runner. 65 s is
    // still far past the old 20 s cut.
    {
      const { page, state, errors } = await open(browser, { width: 1366, height: 768 });
      await page.clock.runFor(FIRST_LOAD_MS - 10_000);
      assert.notEqual((await look(page)).notice, 'dashboard', 'not before the first-load limit');
      await page.clock.runFor(12_000);
      await page.waitForFunction(() => document.getElementById('notice').dataset.source === 'dashboard');
      const failed = await look(page);
      assert.equal(failed.busy, 'false');
      assert.match(failed.noticeText, /Veriler alınamadı/);
      assert.equal(failed.stepsNote, 'Veri alınamadı');
      assert.equal(failed.fits, true);
      // The poll that came due meanwhile asks again; its answer paints and clears the notice.
      state.hold = false;
      await answer(state);
      await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7 &&
        document.getElementById('notice').dataset.source !== 'dashboard');
      assert.deepEqual(errors, []);
      await page.close();
    }
    console.log('PASS an unanswered first load fails only after the first-load limit, with the usual notice');

    // With data on screen a refresh keeps the short limit: old data is marked stale after 20 s.
    {
      const { page, state, errors } = await open(browser, { width: 1366, height: 768 });
      state.hold = false;
      await answer(state);
      await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
      state.hold = true;
      await page.evaluate(() => document.dispatchEvent(new Event('healthos:retry')));
      await until(() => state.held.length === 1, 'the refresh asked again');
      await page.clock.runFor(OLD_LIMIT_MS + 1_000);
      await page.waitForFunction(() => document.querySelector('.metric-cards[data-stale]'));
      const stale = await look(page);
      assert.equal(stale.notice, 'dashboard');
      assert.equal(stale.rows, 7, 'the painted data stays');
      assert.deepEqual(errors, []);
      await page.close();
    }
    console.log('PASS a refresh with data on screen keeps the 20 s limit');
  } finally { await browser.close(); }
});
