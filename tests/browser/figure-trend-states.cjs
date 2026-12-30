// Synthetic fixtures, a paused clock and a server the check steers. What the trend card and the
// region lights do when reads are slow, fail or change: a late answer after closing lights nothing,
// the inspected day outlasts its light, a failed repeat keeps the chart, a sync reaches the open
// trend, a still figure is not redrawn by polls, a missing figure offers no pin, a hidden connection
// problem is named, and another view, the 60-day review above all, can take the figure for a
// while. A refresh during the first read,
// another source order chosen on another device meanwhile, a card closed while its code loads, a pin ended from its value, a value lost under the focus and an error in an update are here too.
// Every part runs; all failures are listed.
const assert = require('node:assert/strict');
const { BASE, launch, run, showCard, until } = require('./lib.cjs');
const { contained, mock } = require('./helpers/accessibility.cjs');
const { lightOf, pinnedValue } = require('./helpers/figure.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const POLL = 60000;

async function open(browser, { width = 1440, height = 900, figures = true, focusShell = false } = {}) {
  const tab = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce' });
  const server = { errors: [], polls: 0, reads: 0, hold: null, holdPage: null, fail: false, failPage: false, order: null, change: row => row, health: fx.health, tab };
  await configure(tab, server, figures);
  if (focusShell) {
    const url = `${BASE}/synthetic-focus-shell`;
    await tab.route(url, route => route.fulfill({ contentType: 'text/html', body: `
      <button id="outside" style="position:fixed;z-index:1">Outside dashboard</button>
      <iframe name="dashboard" title="Dashboard" src="/" style="position:fixed;inset:0;width:100%;height:100%;border:0"></iframe>` }));
    await tab.goto(url);
  } else await tab.goto(BASE);
  const page = focusShell ? tab.frame({ name: 'dashboard' }) : tab;
  assert.ok(page, 'the dashboard document opened');
  await showCard(page, 'profile');
  for (let i = 0; i < 400 && !await page.locator('#body-model:is([data-model-loaded], [data-figure-missing])').count(); i++) { await tab.clock.runFor(16); await page.waitForTimeout(25); }
  await page.waitForSelector('.region-zone');
  return Object.assign(server, { page });
}

async function configure(page, server, figures) {
  page.on('pageerror', error => server.errors.push(error.message));
  await page.clock.install({ time: new Date(new Date(fx.NOW).getTime() - 10000) });
  await page.clock.pauseAt(new Date(fx.NOW));
  await page.addInitScript(() => {
    window.figureDraws = 0;
    const draw = WebGL2RenderingContext.prototype.drawElements;
    WebGL2RenderingContext.prototype.drawElements = function (...args) {
      if (this.canvas.closest?.('#body-model')) window.figureDraws++;
      return draw.apply(this, args);
    };
  });
  await mock(page);
  await page.route('**/health', route => (server.health ? route.fulfill({ json: server.health }) : route.abort()));
  if (!figures) await page.route('**/models/figures.json', route => route.fulfill({ json: {} }));
  await page.route('**/api/dashboard?*', async route => {
    const query = new URL(route.request().url()).searchParams, trend = query.get('days') === '30';
    if (trend) { server.reads++; await server.hold; } else { server.polls++; await server.holdPage; }
    if (trend ? server.fail : server.failPage) return route.fulfill({ status: 503, json: { detail: 'Sentetik hata' } });
    const data = fx.dashboard(query), order = server.order?.(trend);
    const change = order ? row => ({ ...row, steps: order.steps }) : server.change;
    return route.fulfill({ json: { ...data, ...server.extra, ...(order && { selection_key: order.key }), days: data.days.map(row => change(row)) } });
  });
}
const zone = (page, region) => page.locator(`.region-zone[data-region="${region}"]`);
const valueText = page => page.locator('.trend-plot').getAttribute('aria-valuetext');
async function openTrend(page, region = 'steps', keyboard = page.keyboard) {
  await zone(page, region).focus();
  await keyboard.press('Enter');
  await page.waitForSelector('.trend-plot svg');
}
/** One minute later: the page's own refresh, and the open trend's read with it. */
async function poll(server, { trend = false } = {}) {
  const { polls, reads } = server;
  await server.tab.clock.runFor(POLL);
  await until(() => server.polls > polls && (!trend || server.reads > reads), 'the poll reads');
  await server.page.waitForTimeout(150);
  await server.tab.clock.runFor(200);
}

/** Holds the trend's reads; the returned function lets them go. */
function holdReads(server) {
  let release;
  server.hold = new Promise(resolve => { release = resolve; });
  return () => { server.hold = null; release(); };
}
/** Gives answers and the page's timers time, and checks after every step. */
async function during(page, check) {
  for (let i = 0; i < 15; i++) { await page.waitForTimeout(30); await page.clock.runFor(40); await check(); }
}

/** Move focus across documents in one tab, so dashboard visibility and window focus can vary independently. */
async function withWindowBlur({ tab, page }, whileAway) {
  assert.ok(await page.evaluate(() => document.hasFocus()), 'the dashboard starts focused');
  await page.evaluate(() => {
    window.figureFocusChanges = [];
    for (const type of ['blur', 'focus']) {
      window.addEventListener(type, event => {
        if (event.isTrusted && event.target === window) window.figureFocusChanges.push([type, document.hasFocus()]);
      });
    }
  });
  await tab.locator('#outside').focus();
  assert.deepEqual(await page.evaluate(() => [document.hasFocus(), document.hidden]), [false, false], 'the visible dashboard loses window focus');
  await whileAway();
  assert.equal(await page.evaluate(() => document.hasFocus()), false, 'the dashboard stays unfocused during the check');
  await page.locator('.region-tag[data-locked]').focus();
  assert.equal(await page.evaluate(() => document.hasFocus()), true, 'the dashboard regains window focus');
  assert.deepEqual(await page.evaluate(() => window.figureFocusChanges), [['blur', false], ['focus', true]]);
}

// Two source orders: every day has the one's step count or the other's.
const OLD = { key: 'aaaaaaaaaaaaaaaa', steps: 1111 }, NEW = { key: 'bbbbbbbbbbbbbbbb', steps: 2222 };
/** Records every pair of step counts, the metric card's and the drawn trend's, that a frame can show together:
 *  looked at in a task after each change, as a frame is never drawn inside one (the clock here is paused). */
const watchPairs = page => page.evaluate(() => {
  window.pairs = [];
  const digits = value => value?.replace(/\D/g, '');
  const look = () => {
    const plot = document.querySelector('.trend-plot');
    if (!plot?.querySelector('svg')) return;
    const pair = `${digits(document.querySelector('.steps-card strong').textContent)}/${digits(plot.getAttribute('aria-valuetext')?.split(':')[1].split(' ad')[0])}`;
    if (window.pairs.at(-1) !== pair) window.pairs.push(pair);
  };
  const task = new MessageChannel();
  task.port1.onmessage = look;
  new MutationObserver(() => task.port2.postMessage(null)).observe(document.getElementById('overview'), { subtree: true, childList: true, characterData: true, attributes: true });
});
const pairs = page => page.evaluate(() => window.pairs);
const statusOf = page => page.locator('.trend-status').innerText();

const parts = {
  async 'a source order changed on another device: the trend is drawn only with cards of the same order'(browser) {
    const server = await open(browser), { page } = server;
    server.order = () => OLD;
    await poll(server);
    await watchPairs(page);
    server.order = () => NEW;
    let release;
    server.holdPage = new Promise(resolve => { release = resolve; });
    const { polls } = server;
    await zone(page, 'steps').click();
    await until(() => server.polls > polls, 'the page refreshes');
    await during(page, async () => {
      assert.equal(await page.locator('.trend-plot svg').count(), 0, 'new days beside old cards');
      assert.equal(await statusOf(page), 'Trend yükleniyor…');
    });
    await page.mouse.move(700, 5);
    await page.clock.runFor(3000); // The chosen region's own light has ended.
    server.holdPage = null;
    release();
    await page.waitForSelector('.trend-plot svg');
    assert.equal(server.polls, polls + 1, 'one refresh');
    assert.equal(await lightOf(page), 'day', 'the opening still lights its day');
    // The other way round: the page's own refresh brings the change while the old chart is drawn.
    server.order = () => OLD;
    const releaseReads = holdReads(server);
    await poll(server, { trend: true });
    assert.equal(await page.locator('.trend-plot svg').count(), 0, 'old days beside new cards');
    releaseReads();
    await page.waitForSelector('.trend-plot svg');
    // The previous thirty days are read later than the shown ones, under the new order.
    await page.locator('.trend-compare').click();
    await page.locator('.trend-periods button', { hasText: '30G' }).click();
    await page.waitForSelector('.trend-plot[aria-valuemax="30"] svg');
    server.order = () => NEW;
    await page.locator('.trend-compare').click();
    await until(async () => (await pairs(page)).at(-1) === '2222/2222', 'both periods and the cards have the new order');
    assert.deepEqual(await pairs(page), ['2222/2222', '1111/1111', '2222/2222']);
    return server;
  },
  async 'orders that keep differing end in an error, not in a loop'(browser) {
    const server = await open(browser), { page } = server;
    server.order = trend => (trend ? NEW : OLD);
    await poll(server);
    await watchPairs(page);
    const { polls } = server;
    await zone(page, 'steps').click();
    const retry = page.locator('.trend-status button');
    await until(async () => { await page.clock.runFor(40); return await retry.count(); }, 'the error');
    assert.match(await statusOf(page), /^Trend alınamadı\./);
    await during(page, async () => {});
    assert.equal(server.polls, polls + 1, 'one refresh');
    await poll(server, { trend: true });
    await during(page, async () => {});
    assert.equal(server.polls, polls + 2, 'a later poll asks for no refresh of its own');
    await retry.click();
    await until(() => server.polls === polls + 3, 'the button asks once more');
    await until(async () => { await page.clock.runFor(40); return await retry.count(); }, 'the error again');
    assert.deepEqual(await pairs(page), []);
    server.order = () => NEW;
    await poll(server);
    await page.waitForSelector('.trend-plot svg');
    assert.deepEqual(await pairs(page), ['2222/2222']);
    return server;
  },
  async 'a refresh queued behind one with the old order: loading until it answers, never an error'(browser) {
    const server = await open(browser), { page } = server;
    const holdPage = () => { let release; server.holdPage = new Promise(resolve => { release = resolve; }); return release; };
    for (const failPage of [false, true]) {
      server.order = () => OLD;
      await poll(server);
      await watchPairs(page);
      const releaseRunning = holdPage(), { polls, reads } = server;
      await page.clock.runFor(POLL);
      await until(() => server.polls === polls + 1, 'a refresh runs');
      // The running refresh still answers with the old order, or fails; the trend has the new one.
      Object.assign(server, { order: trend => (trend ? NEW : OLD), failPage });
      await zone(page, 'steps').click();
      await until(() => server.reads > reads, 'the trend reads');
      await during(page, async () => {});
      const releaseQueued = holdPage();
      releaseRunning();
      await until(() => server.polls === polls + 2, 'the queued refresh runs');
      await during(page, async () => {
        assert.equal(await statusOf(page), 'Trend yükleniyor…', `the running refresh ${failPage ? 'failed' : 'had the old order'}`);
        assert.equal(await page.locator('.trend-status button, .trend-plot svg').count(), 0);
      });
      Object.assign(server, { order: () => NEW, failPage: false, holdPage: null });
      releaseQueued();
      await page.waitForSelector('.trend-plot svg');
      assert.equal(server.polls, polls + 2, 'no further refresh');
      assert.deepEqual(await pairs(page), ['2222/2222']);
      await page.locator('.trend-close').click();
    }
    return server;
  },
  async 'a refresh that fails leaves an error, not an endless loading state'(browser) {
    const server = await open(browser), { page } = server;
    server.order = () => OLD;
    await poll(server);
    await watchPairs(page);
    Object.assign(server, { order: () => NEW, failPage: true });
    await zone(page, 'steps').click();
    const retry = page.locator('.trend-status button');
    await until(async () => { await page.clock.runFor(40); return await retry.count(); }, 'the error');
    server.failPage = false;
    await retry.click();
    await page.waitForSelector('.trend-plot svg');
    assert.deepEqual(await pairs(page), ['2222/2222']);
    return server;
  },
  async 'polls, a blur and a leaving pointer do not redraw a still figure'(browser) {
    const server = await open(browser, { focusShell: true }), { page, tab } = server;
    await openTrend(page, 'sleep', tab.keyboard);
    await page.locator('.trend-pin').click();
    await page.locator('.trend-close').click();
    await tab.mouse.move(700, 5);
    await tab.clock.runFor(3000);
    assert.equal(await lightOf(page), 'sleep');
    const drawn = await page.evaluate(() => window.figureDraws);
    assert.ok(drawn > 0);
    for (let i = 0; i < 3; i++) await poll(server);
    const rests = async when => {
      assert.equal(await page.evaluate(() => window.figureDraws), drawn, `a pinned region costs no draws ${when}`);
      assert.equal(await lightOf(page), 'sleep', `the pin stays ${when}`);
    };
    await rests('after polling');
    await withWindowBlur(server, async () => {
      await tab.clock.runFor(500);
      await rests('while unfocused');
    });
    await tab.clock.runFor(500);
    await rests('after focus returns');
    return server;
  },
  async 'a late answer after closing lights nothing'(browser) {
    const server = await open(browser), { page } = server;
    let release;
    server.hold = new Promise(resolve => { release = resolve; });
    await zone(page, 'steps').click();
    await page.waitForSelector('.trend-card');
    await until(() => server.reads === 1, 'the trend reads');
    await page.locator('.trend-close').click();
    await page.mouse.move(700, 5);
    await page.clock.runFor(3000);
    assert.equal(await lightOf(page), null, 'the chosen light has ended');
    release();
    for (let i = 0; i < 10; i++) { await page.waitForTimeout(30); await page.clock.runFor(20); assert.equal(await lightOf(page), null, 'the closed card lights the feet'); }
    return server;
  },
  async 'closing while the card is still being fetched keeps it closed'(browser) {
    const server = await open(browser), { page } = server;
    let release, url;
    const hold = new Promise(resolve => { release = resolve; });
    await page.route(/\/trend-card[^/]*\.js(\?|$)/, async route => { url = route.request().url(); await hold; await route.continue(); });
    await zone(page, 'steps').click();
    await until(() => url, 'the card is fetched');
    await page.keyboard.press('Escape');
    release();
    await page.evaluate(address => import(address), url); // Now the page's own import has its answer too.
    await during(page, async () => assert.equal(await page.locator('.trend-card').count(), 0, 'the closed card opens'));
    assert.equal(server.reads, 0);
    await openTrend(page);
    return server;
  },
  async 'a slow read never stands under the last chart'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page, 'steps');
    await page.locator('.trend-close').click();
    await page.locator('#header-date').click();
    await page.locator('#calendar-days [data-date="2026-10-15"]').click();
    await page.waitForTimeout(150); // The page paints the other day before the trend opens on it.
    const release = holdReads(server), { reads } = server;
    await zone(page, 'sleep').click();
    await until(() => server.reads > reads, 'the other day is read');
    assert.equal(await page.locator('#trend-title').innerText(), 'Uyku trendi');
    await during(page, async () => {
      assert.equal(await page.locator('.trend-plot svg').count(), 0, 'the step chart under the sleep title');
      assert.equal(await page.locator('.trend-tip').isVisible(), false);
      assert.equal(await valueText(page), null);
    });
    release();
    await page.waitForSelector('.trend-plot svg');
    assert.match(await valueText(page), /^15 Ekim 2026: \d+ sa/);
    return server;
  },
  async 'a refresh during the first read costs neither the opening light nor a second read'(browser) {
    const server = await open(browser), { page } = server;
    await page.clock.runFor(POLL - 12000); // The next refresh is near, well before the read's time limit.
    const release = holdReads(server), { polls } = server;
    await zone(page, 'steps').click();
    await until(() => server.reads === 1, 'the trend reads');
    await page.mouse.move(700, 5);
    for (let i = 0; i < 30 && server.polls === polls; i++) { await page.clock.runFor(1000); await page.waitForTimeout(50); }
    assert.ok(server.polls > polls, 'the page refreshed');
    await during(page, async () => {});
    await page.clock.runFor(3000);
    assert.equal(await lightOf(page), null, 'the chosen light has ended');
    release();
    await page.waitForSelector('.trend-plot svg');
    assert.equal(await lightOf(page), 'day', 'the newest day lights the feet');
    assert.equal(server.reads, 1, 'one read');
    return server;
  },
  async 'a pin ended from its value stays dark'(browser) {
    const server = await open(browser), { page } = server;
    for (const key of ['Escape', 'Enter']) {
      await openTrend(page, 'heart');
      await page.locator('.trend-pin').click();
      await page.locator('.trend-close').click();
      await page.locator('.region-tag').focus();
      await page.keyboard.press(key);
      assert.equal(await page.evaluate(() => document.activeElement.dataset.region), 'heart', `${key} returns to the region`);
      await during(page, async () => assert.equal(await lightOf(page), null, `${key}: the region lights again`));
    }
    return server;
  },
  async 'a failed refresh keeps the pin and the focus of the shown day, and a lost value hands the focus to its region'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page, 'heart');
    await page.locator('.trend-pin').click();
    await page.locator('.trend-close').click();
    await page.clock.runFor(3000);
    const look = () => page.evaluate(() => ({ value: document.querySelector('.region-tag').checkVisibility(), light: document.getElementById('body-model').dataset.figureLight ?? null,
      focus: document.activeElement.className, region: document.activeElement.dataset.region }));
    const pinned = { value: true, light: 'heart', focus: 'region-tag', region: 'heart' }, away = { value: false, light: null, focus: 'region-zone', region: 'heart' };
    await page.locator('.region-tag').focus();
    server.failPage = true;
    await poll(server);
    assert.equal(await page.locator('.metric-cards[data-stale]').count(), 1, 'the refresh failed');
    assert.deepEqual(await look(), pinned, 'the same day');
    // Another day is chosen and its read fails: the cards still show the day before it, the figure must not.
    const { polls } = server;
    await page.locator('#header-date').click();
    await page.locator('#calendar-days [data-date="2026-10-12"]').waitFor();
    await page.evaluate(() => { document.getElementById('calendar-days').querySelector('[data-date="2026-10-12"]').click(); document.querySelector('.region-tag').focus(); });
    await until(() => server.polls > polls, 'the chosen day is read');
    await until(async () => !(await look()).value, 'the other day keeps the value');
    assert.deepEqual(await look(), away, 'another day');
    server.failPage = false;
    await poll(server);
    assert.deepEqual(await look(), { ...pinned, focus: 'region-zone' }, 'the pin is back with the data');
    // A read that succeeds can take the value too.
    await page.locator('.region-tag').focus();
    server.change = row => ({ ...row, resting_bpm: null });
    await poll(server);
    assert.deepEqual(await look(), away, 'a day without a value');
    return server;
  },
  async 'the pin button of an open trend hands its focus on when the value goes'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page, 'heart');
    await page.locator('.trend-pin').focus();
    server.change = row => ({ ...row, resting_bpm: null });
    await poll(server);
    assert.equal(await page.locator('.trend-pin').isDisabled(), true);
    assert.equal(await page.evaluate(() => document.activeElement.className), await page.locator('.trend-close').getAttribute('class'));
    return server;
  },
  async 'an error while the regions update does not set them up twice'(browser) {
    const server = await open(browser), { page } = server;
    await page.evaluate(() => {
      const toggle = Element.prototype.toggleAttribute;
      Element.prototype.toggleAttribute = function (name, ...rest) {
        if (name !== 'data-linked') return toggle.call(this, name, ...rest);
        Element.prototype.toggleAttribute = toggle;
        throw new Error('synthetic update error');
      };
    });
    await poll(server);
    await poll(server);
    assert.equal(await page.locator('.figure-regions').count(), 1, 'one layer over the figure');
    assert.equal(await page.locator('.region-zone').count(), 3);
    assert.deepEqual(server.errors.splice(0), ['synthetic update error'], 'the error is not swallowed');
    return server;
  },
  async 'the inspected day outlasts its light'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page);
    for (let i = 0; i < 4; i++) await page.keyboard.press('ArrowLeft');
    assert.match(await valueText(page), /^12 Ekim 2026/);
    await page.clock.runFor(2500);
    assert.equal(await lightOf(page), null, 'the light fades');
    assert.match(await valueText(page), /^12 Ekim 2026/, 'the day stays');
    assert.match(await page.locator('.trend-tip').innerText(), /^12 Eki/);
    await page.keyboard.press('ArrowLeft');
    assert.match(await valueText(page), /^11 Ekim 2026/, 'the next key goes on from there');
    assert.equal(await lightOf(page), 'day', 'and lights the feet again');
    await page.locator('.trend-compare').click();
    await page.locator('.trend-periods button', { hasText: '7G' }).click();
    assert.match(await valueText(page), /^11 Ekim 2026/, 'another range keeps the day it still shows');
    return server;
  },
  async 'a sync reaches the open trend at the next refresh'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page);
    await page.locator('.trend-periods button', { hasText: '30G' }).click();
    await page.waitForSelector('.trend-plot[aria-valuemax="30"]');
    await page.locator('.trend-plot').focus();
    for (let i = 0; i < 20; i++) await page.keyboard.press('ArrowLeft');
    assert.match(await valueText(page), /^26 Eylül 2026/);
    server.change = row => (row.date === '2026-09-26' ? { ...row, steps: 12345 } : row);
    await poll(server, { trend: true });
    assert.match(await valueText(page), /^26 Eylül 2026: 12\.345 adım/);
    return server;
  },
  async 'a failed repeat keeps the chart'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page);
    await page.keyboard.press('ArrowLeft');
    server.fail = true;
    // Past the half hour the windows were once kept for.
    await page.clock.fastForward(31 * POLL);
    await poll(server, { trend: true });
    assert.equal(await page.locator('.trend-plot svg').count(), 1, 'the chart stays');
    assert.equal(await page.locator('.trend-status').innerText(), '');
    assert.equal(await page.locator('.trend-note').innerText(), 'Güncel olmayabilir');
    assert.match(await valueText(page), /^15 Ekim 2026/);
    server.fail = false;
    await poll(server, { trend: true });
    assert.equal(await page.locator('.trend-note').innerText(), '', 'the next poll clears the mark');
    // With nothing to keep, the error and its button stay in place from poll to poll.
    await page.locator('.trend-close').click();
    server.fail = true;
    server.extra = { selection_key: 'feedfeedfeedfeed' };
    await poll(server);
    await zone(page, 'heart').click();
    await page.locator('.trend-status button').focus();
    await poll(server, { trend: true });
    assert.equal(await page.evaluate(() => document.activeElement.closest('.trend-status') !== null), true, 'the retry button keeps focus');
    return server;
  },
  async 'without a figure there is no pin, and the zones still open their trend'(browser) {
    const server = await open(browser, { figures: false, width: 390, height: 844 }), { page } = server;
    assert.equal(await page.locator('.region-zone').count(), 3);
    for (const [region, title] of [['sleep', 'Uyku trendi'], ['heart', 'Dinlenme nabzı trendi'], ['steps', 'Adım trendi']]) {
      await zone(page, region).click();
      await page.waitForFunction(text => document.getElementById('trend-title')?.textContent === text, title);
      assert.equal(await page.locator('.trend-pin').isVisible(), false, 'nothing to show on a model that is not there');
    }
    return server;
  },
  async 'a problem of the covered connection panel is named in the card'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page, 'heart');
    const note = () => page.locator('.trend-note').innerText();
    assert.equal(await note(), '');
    server.health = null;
    await poll(server);
    assert.equal(await note(), 'Servise ulaşılamıyor');
    server.health = { ...fx.health, active_sources: ['google', 'garmin'], reasons: ['garmin_pull_failed'] };
    await poll(server);
    assert.match(await note(), /Garmin: Son çekim başarısız$/);
    await page.setViewportSize({ width: 768, height: 1024 });
    await page.waitForFunction(() => document.querySelector('#overview > .trend-card'));
    assert.equal(await note(), '', 'the connection has its own tab there');
    return server;
  },
  async 'another view can take the figure and give it back'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page, 'heart');
    await page.locator('.trend-pin').click();
    const hold = on => page.evaluate(value => document.getElementById('body-model').toggleAttribute('data-figure-held', value), on);
    await hold(true);
    assert.equal(await page.locator('.trend-card').count(), 0);
    assert.equal(await page.locator('.region-zone:visible, .region-tag:visible').count(), 0);
    await page.locator('.steps-card').hover();
    assert.equal(await lightOf(page), null, 'cards light nothing meanwhile');
    await poll(server);
    assert.equal(await lightOf(page), null);
    await page.mouse.move(700, 5);
    await page.clock.runFor(500);
    await hold(false);
    assert.equal(await lightOf(page), 'heart', 'the pin comes back');
    assert.equal(await page.locator('.region-zone:visible').count(), 3);
    return server;
  },
  async 'a pinned value is shown in full beside the figure'(browser) {
    const server = await open(browser), { page } = server;
    for (const [width, height] of [[1440, 900], [1280, 800], [1024, 650]]) {
      await page.setViewportSize({ width, height });
      for (const [region, expected] of [['sleep', '7 sa 26 dk'], ['heart', '55 atım/dk'], ['steps', '5.847 adım']]) {
        await openTrend(page, region);
        await page.locator('.trend-pin').click();
        await pinnedValue(page, region, expected, `${width}x${height} ${region}`);
        await contained(page);
      }
    }
    return server;
  },
  async 'the day label is placed again when a theme brings wider letters'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page);
    for (const theme of ['fosfor', 'nil']) {
      await page.evaluate(async id => {
        const old = document.getElementById('theme-sheet');
        if (id !== 'nil') {
          const sheet = Object.assign(document.createElement('link'), { rel: 'stylesheet', id: 'theme-sheet', href: `/api/themes/${id}.css` });
          const loaded = new Promise(resolve => { sheet.onload = resolve; });
          document.head.append(sheet);
          await loaded;
        }
        old?.remove();
        document.documentElement.dataset.theme = id;
        document.dispatchEvent(new CustomEvent('healthos:theme', { detail: { theme: id } })); // As applyTheme() ends.
      }, theme);
      const past = await page.evaluate(() => document.querySelector('.trend-tip').getBoundingClientRect().right - document.querySelector('.trend-plot').getBoundingClientRect().right);
      assert.ok(past <= .5, `${theme}: the label stands ${past.toFixed(1)} px past the plot`);
    }
    return server;
  },
  async 'the 60-day review suspends the regions and their trend'(browser) {
    for (const size of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
      const server = await open(browser, size), { page } = server;
      const review = async () => { await page.locator('#body-review-open').click(); await page.locator('#body-review[data-state="ready"]').waitFor(); };
      const quiet = async when => {
        assert.equal(await lightOf(page), null, `${when}: nothing is lit`);
        assert.equal(await page.locator('.trend-card').count(), 0, `${when}: no trend card`);
        assert.equal(await page.locator('.region-zone:visible, .region-tag:visible').count(), 0, `${when}: no region to choose`);
      };
      // A pinned region under an open trend, then the review.
      await openTrend(page, 'heart');
      await page.locator('.trend-pin').click();
      assert.equal(await lightOf(page), 'heart');
      await review();
      await quiet('open');
      // Where the head is, a press reaches the figure only.
      const box = await page.locator('#body-model').boundingBox();
      for (const part of [.15, .3, .9]) await page.mouse.click(box.x + box.width / 2, box.y + box.height * part);
      await quiet('after presses on the figure');
      await poll(server);
      await page.clock.runFor(3000);
      await quiet('after a refresh');
      await page.locator('#body-review input').focus();
      await page.keyboard.press('ArrowLeft');
      await page.keyboard.press('Escape');
      await page.waitForSelector('#body-review', { state: 'detached' });
      await page.clock.runFor(300);
      assert.equal(await lightOf(page), 'heart', 'Escape closes the review only: the pin comes back');
      assert.equal(await page.locator('.region-zone:visible').count(), 3);
      assert.equal(await page.locator('.trend-card').count(), 0, 'the trend stays closed');
      // A trend still being read when the review opens does not arrive over it.
      let release;
      server.hold = new Promise(resolve => { release = resolve; });
      const { reads } = server;
      await poll(server); // Past the page's refresh, so the trend is read again.
      await zone(page, 'steps').click();
      await until(() => server.reads > reads, 'the trend reads');
      await review();
      release();
      await page.waitForTimeout(200);
      await page.clock.runFor(3000);
      await quiet('after a late trend');
      await page.locator('#body-review [data-act="close"]').click();
      await page.clock.runFor(300);
      await openTrend(page, 'sleep');
      assert.deepEqual(server.errors, []);
      if (size.width === 390) return server;
      await page.close();
    }
  },
  async 'Escape on another page leaves the overview alone, and on the tag returns to its region'(browser) {
    const server = await open(browser), { page } = server;
    await openTrend(page, 'heart');
    await page.locator('.trend-pin').click();
    await page.locator('[data-page="plan"]').click();
    await page.keyboard.press('Escape');
    await page.locator('[data-page="overview"]').click();
    assert.equal(await page.locator('.trend-card').count(), 1);
    await page.locator('.trend-close').click();
    await page.locator('.region-tag').focus();
    await page.keyboard.press('Escape');
    assert.equal(await page.evaluate(() => document.activeElement.dataset.region), 'heart');
    // An opened history sheet keeps its place when the window becomes narrow under an open trend.
    await openTrend(page, 'sleep');
    await page.locator('#history-toggle').click();
    await page.setViewportSize({ width: 768, height: 1024 });
    await page.waitForSelector('.trend-card', { state: 'detached' });
    assert.equal(await page.locator('#history-panel').evaluate(node => getComputedStyle(node).visibility), 'visible');
    return server;
  },
};

run(async () => {
  const browser = await launch(), failed = [];
  try {
    for (const [name, check] of Object.entries(parts)) {
      try {
        const { tab, errors } = await check(browser);
        assert.deepEqual(errors, []);
        await tab.close();
        console.log(`PASS ${name}`);
      } catch (error) { failed.push(name); console.error(`FAIL ${name}: ${String(error.message).slice(0, 400)}`); }
    }
  } finally { await browser.close(); }
  assert.deepEqual(failed, []);
});
