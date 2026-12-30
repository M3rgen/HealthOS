// Synthetic fixtures; no live account records.
// Ways out of trying a theme when the server is slow, refuses, is gone or no longer has a file: the
// page, the bar, the gallery and the stored choice never name different themes. Every case runs, and
// the check lists the ones that failed.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { launch, run, until } = require('./lib.cjs');
const { sheetOf, open, ready, isShown, stored, galleryOpen, tryTheme, openGallery } = require('./helpers/theme-store.cjs');

const DESKTOP = { viewport: { width: 1280, height: 800 } };
const pageColour = page => page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--page').trim());
const alertText = page => page.locator('.theme-group [role="alert"]').textContent();
/** The stored theme is on the page in full (attribute, colours, gallery mark) and still stored. */
async function restored(page, id, colour) {
  await galleryOpen(page);
  await isShown(page, id);
  assert.equal(await pageColour(page), colour, `${id}: its colours are back`);
  assert.deepEqual(await page.locator('.theme-card[aria-current]').evaluateAll(cards => cards.map(card => card.dataset.themeId)), [id]);
  assert.equal(await stored(page), id);
}
const words = (page, text) => page.locator('.appearance-status').filter({ hasText: text }).waitFor();
/** Every write the page has sent, also one that has not reached the server. */
function writes(page) {
  const sent = [];
  page.on('request', request => { if (request.method() === 'PUT' && request.url().endsWith('/api/settings/appearance')) sent.push(request.postDataJSON()); });
  return sent;
}
/** Keeps the next writes on their way. → lets them arrive */
function hold(server) {
  let arrive;
  server.hold = new Promise(resolve => { arrive = resolve; });
  return async count => { arrive(); server.hold = null; await until(() => server.puts.length === count, 'the write arrives'); };
}
/** Applies the theme being tried and waits until its write is on its way. */
async function send(page) {
  const sent = page.waitForRequest(request => request.method() === 'PUT');
  await page.locator('.theme-bar .theme-apply').click();
  await sent;
}
/** Another device saves this. */
const elsewhere = (server, selection) => { server.selection = selection; server.updated = '2031-01-01T00:00:00.000Z'; };
/** The page shows what the server holds, whole, and has sent no more than `count` writes. */
async function agrees(page, server, sent, count) {
  await isShown(page, server.selection.theme);
  await page.waitForTimeout(300);
  assert.equal(sent.length, count, 'the page writes nothing by itself');
  assert.deepEqual(await page.evaluate(() => JSON.parse(localStorage.getItem('healthos.appearance'))), server.selection);
}
async function reopen(page) {
  await page.locator('#appearance-close').click();
  await openGallery(page);
}
/** The bar names the theme that is on the page. */
async function agree(page, id) {
  await page.waitForTimeout(150);
  assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), id);
  assert.equal(await page.locator('.theme-bar').getAttribute('aria-label'), `Tema deneniyor: ${id === 'baski' ? 'Baskı' : 'Fosfor'}`);
}

const CASES = {
  async 'server gone during Apply: the stored theme returns without it'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const colour = await pageColour(page);
    await openGallery(page);
    await tryTheme(page, 'nil');
    server.down = true;
    await page.locator('.theme-bar .primary').click();
    await restored(page, 'kobalt', colour);
    assert.match(await alertText(page), /kaydedilemedi/);
    return { page, server };
  },
  async 'the stored sheet is gone from the server: back and Escape still restore it'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const colour = await pageColour(page);
    await page.route(sheetOf('kobalt'), route => route.fulfill({ status: 404, body: '' }));
    for (const tried of ['nil', 'baski']) for (const leave of [() => page.locator('.theme-back').click(), () => page.keyboard.press('Escape')]) {
      if (!await page.locator('#appearance-dialog').evaluate(dialog => dialog.open)) await openGallery(page);
      await tryTheme(page, tried);
      await leave();
      await restored(page, 'kobalt', colour);
    }
    // Trying the stored theme itself needs no request either.
    await tryTheme(page, 'nil');
    await page.locator('.theme-previous').click();
    await page.locator('.theme-previous').click();
    await isShown(page, 'kobalt');
    assert.equal(await pageColour(page), colour);
    return { page, server };
  },
  async 'reload while trying: the stored theme, nothing saved'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const colour = await pageColour(page);
    await openGallery(page);
    await tryTheme(page, 'baski');
    await page.reload();
    await ready(page);
    await openGallery(page);
    await restored(page, 'kobalt', colour);
    assert.deepEqual(server.puts, []);
    return { page, server };
  },
  async 'Escape ends only the try: the trend, the pin and the 60-day view behind it stay'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    await page.locator('#body-model[data-model-loaded]').waitFor();
    const heart = page.locator('.region-zone[data-region="heart"]');
    const behind = () => page.evaluate(() => ({ trend: Boolean(document.querySelector('.trend-card')), review: Boolean(document.querySelector('#body-review')),
      pinned: Boolean(document.querySelector('.region-tag[data-locked]:not([hidden])')), light: document.getElementById('body-model').dataset.figureLight ?? null }));
    /** Tries a theme over what is open, moves the focus, and leaves with one Escape; the gallery is closed again. */
    const escape = async (label, focus) => {
      await openGallery(page);
      await tryTheme(page, 'baski');
      await focus();
      const before = await behind();
      await page.keyboard.press('Escape');
      await galleryOpen(page);
      await isShown(page, 'kobalt');
      assert.equal(await page.locator('.theme-bar').isVisible(), false, `${label}: the try has ended`);
      assert.deepEqual(await behind(), before, `${label}: nothing else has changed`);
      await page.keyboard.press('Escape');
      await page.waitForFunction(() => !document.querySelector('dialog[open]'));
      assert.deepEqual(await behind(), before, `${label}: the gallery's own Escape reaches nothing else either`);
      return before;
    };
    const stay = async () => {}, nowhere = () => page.evaluate(() => document.activeElement.blur());
    const places = { 'focus in the bar': stay, 'focus nowhere': nowhere, 'focus on another control': () => page.locator('#export-button').focus() };
    await heart.focus();
    await page.keyboard.press('Enter');
    await page.locator('.trend-plot svg').waitFor();
    await page.locator('.trend-pin').click();
    for (const [place, focus] of Object.entries({ ...places, 'focus on the chart': () => page.locator('.trend-plot').focus() })) {
      const { trend, pinned } = await escape(`trend open, ${place}`, focus);
      assert.deepEqual([trend, pinned], [true, true]);
    }
    await page.locator('.trend-close').click();
    for (const [place, focus] of Object.entries(places)) {
      const { trend, pinned, light } = await escape(`region pinned, ${place}`, focus);
      assert.deepEqual([trend, pinned, light], [false, true, 'heart']);
    }
    await page.route('**/api/dashboard/body?*', route => route.fulfill({ json: fx.body(new URL(route.request().url()).searchParams) }));
    await page.locator('#body-review-open').click();
    await page.locator('#body-review[data-state="ready"]').waitFor();
    for (const [place, focus] of Object.entries({ 'focus in the bar': stay, 'focus nowhere': nowhere, 'focus on the days': () => page.locator('#body-review input').focus() }))
      assert.equal((await escape(`60-day view, ${place}`, focus)).review, true);
    // Without a try each still answers its own Escape, and an open menu keeps the first one during a try.
    await page.locator('#body-review input').press('Escape');
    assert.equal((await behind()).review, false);
    await openGallery(page);
    await tryTheme(page, 'baski');
    await page.locator('#profile-sex').click();
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => !document.querySelector(':popover-open'));
    assert.equal(await page.locator('.theme-bar').isVisible(), true, 'the menu closes first');
    await page.keyboard.press('Escape');
    await isShown(page, 'kobalt');
    return { page, server };
  },
  async 'a slow reset does not overwrite a theme tried meanwhile'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    await openGallery(page);
    let answer;
    server.hold = new Promise(resolve => { answer = resolve; });
    await page.locator('#appearance-reset').click();
    await tryTheme(page, 'baski');
    answer();
    await until(() => server.selection.theme === 'nil', 'the reset is saved');
    await page.waitForFunction(() => JSON.parse(localStorage.getItem('healthos.appearance')).theme === 'nil');
    await agree(page, 'baski');
    // Going back shows what is stored now; applying another try saves the theme that is on the page.
    await page.keyboard.press('Escape');
    await isShown(page, 'nil');
    await galleryOpen(page);
    await page.locator('[data-theme-id="nil"][aria-current="true"]').waitFor();
    await tryTheme(page, 'fosfor');
    await agree(page, 'fosfor');
    await page.locator('.theme-bar .primary').click();
    await page.locator('.theme-bar').waitFor({ state: 'hidden' });
    assert.deepEqual([await stored(page), server.selection.theme], ['fosfor', 'fosfor']);
    await isShown(page, 'fosfor');
    return { page, server };
  },
  async 'Apply waits for the sheet, and a sheet that fails saves nothing'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const colour = await pageColour(page);
    let answer;
    const gate = new Promise(resolve => { answer = resolve; });
    await page.route(sheetOf('baski'), async route => { await gate; await route.fulfill({ status: 404, body: '' }); });
    await openGallery(page);
    await page.locator('[data-theme-id="baski"]').click();
    const apply = page.locator('.theme-bar > button').last();
    await apply.waitFor();
    // Not a word of the reason is lost on a screen reader: the button is off and described.
    assert.equal(await apply.getAttribute('aria-disabled'), 'true', 'Apply is off while the sheet loads');
    assert.equal(await apply.evaluate(button => document.getElementById(button.getAttribute('aria-describedby')).textContent), 'Yükleniyor…');
    await apply.click({ force: true });
    await page.keyboard.press('Enter');
    await page.waitForTimeout(200);
    assert.deepEqual(server.puts, [], 'nothing is sent');
    answer();
    await restored(page, 'kobalt', colour);
    assert.match(await alertText(page), /Baskı teması yüklenemedi/);
    assert.deepEqual([server.puts, server.selection.theme], [[], 'kobalt']);
    assert.ok(!(await page.locator('body > .sr-only[role="status"]').allTextContents()).join().includes('uygulandı'));
    return { page, server };
  },
  async 'Enter held on a card does not apply the theme'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    await openGallery(page);
    await page.locator('[data-theme-id="nil"]').focus();
    for (let i = 0; i < 4; i++) { await page.keyboard.down('Enter'); await page.waitForTimeout(60); }
    await page.keyboard.up('Enter');
    await isShown(page, 'nil');
    assert.deepEqual([await page.locator('.theme-bar').isVisible(), server.puts], [true, []]);
    return { page, server };
  },
  async 'a server that hangs: the bar says it is saving, and the user can stop waiting'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const sent = writes(page);
    const colour = await pageColour(page);
    await openGallery(page);
    for (const [i, leave] of [() => page.locator('.theme-back').click(), () => page.keyboard.press('Escape')].entries()) {
      const arrive = hold(server);
      await tryTheme(page, 'baski');
      assert.equal(await page.locator('.theme-back').getAttribute('aria-label'), 'Temalara dön');
      await send(page);
      await page.locator('.theme-bar[aria-busy="true"]').waitFor();
      assert.equal(await page.locator('#theme-bar-state').textContent(), 'Kaydediliyor…');
      assert.equal(await page.locator('.theme-back').getAttribute('aria-label'), 'Beklemeyi bırak');
      assert.ok(await page.locator('.theme-bar button').evaluateAll(buttons => buttons.every(button => button.scrollWidth <= button.clientWidth + 1)), 'the words fit');
      assert.deepEqual(await page.locator('.theme-bar button').evaluateAll(buttons => buttons.map(button => button.getAttribute('aria-disabled'))),
        [null, 'true', 'true', 'true'], 'only going back is offered');
      await leave();
      await restored(page, 'kobalt', colour);
      await words(page, 'geç ulaşırsa');
      await arrive(i + 1); // The late yes: it wins, and the next look at the themes shows it.
      await reopen(page);
      await agrees(page, server, sent, i + 1);
      await page.locator('[data-theme-id="baski"][aria-current="true"]').waitFor();
      elsewhere(server, { theme: 'kobalt' });
      await page.reload();
      await ready(page);
      await isShown(page, 'kobalt');
      await openGallery(page);
    }
    return { page, server };
  },
  async 'after a cancel the page takes what the server holds, another device\'s choices included'(browser) {
    for (const blocked of [false, true]) for (const arrives of [false, true]) {
      const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
      const sent = writes(page);
      if (blocked) {
        await page.addInitScript(() => Object.defineProperty(window, 'localStorage', { get() { throw new DOMException('blocked', 'SecurityError'); } }));
        await page.reload();
        await ready(page);
      }
      await page.waitForFunction(() => document.documentElement.dataset.appearanceSynced === '');
      const theirs = { theme: 'fosfor', logo: 'dial', umay: 'alt' };
      elsewhere(server, theirs);
      await openGallery(page);
      await tryTheme(page, 'baski');
      hold(server);
      await send(page);
      if (arrives) elsewhere(server, sent[0]); // Stored; its answer does not come.
      await page.keyboard.press('Escape');
      await galleryOpen(page);
      const theme = arrives ? 'baski' : 'fosfor';
      await isShown(page, theme);
      await words(page, arrives ? 'Baskı teması yine de kaydedilmiş' : 'geç ulaşırsa');
      await page.locator(`[data-theme-id="${theme}"][aria-current="true"]`).waitFor();
      await page.locator('input[name="appearance-logo"][value="dial"]:checked').waitFor();
      assert.deepEqual(server.selection, { ...theirs, theme }, 'the server keeps what it had');
      if (blocked) { await page.waitForTimeout(300); assert.equal(sent.length, 1); } else await agrees(page, server, sent, 1);
      assert.deepEqual(server.problems, []);
      if (blocked && arrives) return { page, server };
      await page.close();
    }
  },
  async 'the same theme saved on another device after a cancel stays'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const sent = writes(page);
    await openGallery(page);
    await tryTheme(page, 'baski');
    hold(server);
    await send(page);
    await page.keyboard.press('Escape');
    await words(page, 'geç ulaşırsa');
    await isShown(page, 'kobalt');
    elsewhere(server, { theme: 'baski', umay: 'alt' });
    await reopen(page);
    await agrees(page, server, sent, 1);
    await page.reload();
    await ready(page);
    await agrees(page, server, sent, 1);
    assert.deepEqual(server.selection, { theme: 'baski', umay: 'alt' });
    return { page, server };
  },
  async 'a first write that lands after a second Apply is shown at the next read'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const sent = writes(page);
    await openGallery(page);
    await tryTheme(page, 'baski');
    const arrive = hold(server);
    await send(page);
    await page.keyboard.press('Escape');
    await words(page, 'geç ulaşırsa');
    server.hold = null;
    await tryTheme(page, 'fosfor');
    await page.locator('.theme-bar .theme-apply').click();
    await page.locator('.theme-bar').waitFor({ state: 'hidden' });
    await agrees(page, server, sent, 2);
    await arrive(2);
    assert.equal(server.selection.theme, 'baski');
    await openGallery(page);
    await agrees(page, server, sent, 2);
    return { page, server };
  },
  async 'a write that lands after a reload wins and is shown at the next load'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const sent = writes(page);
    await openGallery(page);
    await tryTheme(page, 'baski');
    const arrive = hold(server);
    await send(page);
    await page.reload();
    await ready(page);
    await isShown(page, 'kobalt');
    await arrive(1);
    await page.reload();
    await ready(page);
    await agrees(page, server, sent, 1);
    assert.equal(server.selection.theme, 'baski');
    return { page, server };
  },
  async 'an answer lost after the server stored the theme: the words are true, and the next read settles it'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const sent = writes(page);
    const colour = await pageColour(page);
    await openGallery(page);
    for (const [i, settle] of [() => reopen(page), async () => { await page.reload(); await ready(page); await openGallery(page); }].entries()) {
      await tryTheme(page, 'baski');
      server.lose = 'down'; // Stored, and then nobody can be asked.
      await page.locator('.theme-bar .theme-apply').click();
      await restored(page, 'kobalt', colour);
      assert.match(await alertText(page), /kaydedilip kaydedilmediği bilinmiyor/);
      assert.equal(server.selection.theme, 'baski');
      Object.assign(server, { lose: false, down: false });
      await settle();
      await agrees(page, server, sent, i * 2 + 1);
      // Back to the start; with the server still there it is asked, and the theme counts as applied.
      await tryTheme(page, 'kobalt');
      server.lose = true;
      await page.locator('.theme-bar .theme-apply').click();
      await page.locator('.theme-bar').waitFor({ state: 'hidden' });
      server.lose = false;
      assert.equal(await page.locator('#appearance-dialog').evaluate(dialog => dialog.open), false);
      await agrees(page, server, sent, i * 2 + 2);
      await openGallery(page);
    }
    return { page, server };
  },
  async 'a reset whose theme gets no definite answer says so, whenever the theme tried meanwhile is left'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    const status = page.locator('.appearance-status');
    await openGallery(page);
    for (const leaveFirst of [true, false]) {
      let answer;
      server.hold = new Promise(resolve => { answer = resolve; });
      await page.locator('#appearance-reset').click();
      await tryTheme(page, 'baski');
      if (leaveFirst) await page.keyboard.press('Escape');
      server.fail = true;
      const refused = page.waitForResponse(async response => response.request().method() === 'PUT' && response.request().postDataJSON().theme === 'nil');
      answer();
      await refused;
      if (!leaveFirst) {
        await agree(page, 'baski');
        await page.keyboard.press('Escape');
      }
      await galleryOpen(page);
      await page.getByRole('status').filter({ hasText: 'Temanın kaydedilip kaydedilmediği henüz bilinmiyor' }).waitFor();
      await isShown(page, 'kobalt');
      server.fail = false;
    }
    // Said once: the next opening starts clean.
    await page.locator('#appearance-close').click();
    await openGallery(page);
    assert.equal(await status.textContent(), '');
    return { page, server };
  },
  async 'a reset that times out says that the theme can still change, and then shows it'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    await page.addInitScript(() => { const real = AbortSignal.timeout.bind(AbortSignal); AbortSignal.timeout = ms => real(ms === 20000 ? 3000 : ms); });
    await page.reload();
    await ready(page);
    let arrive;
    const gate = new Promise(resolve => { arrive = resolve; });
    await page.route('**/api/settings/appearance', async route => { // Only the theme's own write is slow.
      if (route.request().method() === 'PUT' && route.request().postDataJSON().theme === 'nil') await gate;
      return route.fallback();
    });
    await openGallery(page);
    await page.locator('#appearance-reset').click();
    await words(page, 'istek geç ulaşırsa tema yine de değişebilir');
    await isShown(page, 'kobalt');
    arrive();
    await until(() => server.selection.theme === 'nil', 'the write arrives');
    await reopen(page);
    await isShown(page, 'nil');
    return { page, server };
  },
  async 'an unsent logo never takes an older theme with it'(browser) {
    for (const reload of [true, false]) {
      const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
      const sent = writes(page);
      await openGallery(page);
      await tryTheme(page, 'baski');
      server.lose = 'down'; // Stored; then the server is away.
      await page.locator('.theme-bar .theme-apply').click();
      await galleryOpen(page);
      assert.match(await alertText(page), /kaydedilip kaydedilmediği bilinmiyor/);
      const tried = page.waitForEvent('requestfailed', request => request.url().endsWith('/api/settings/appearance')); // The write begins by asking for the server's theme.
      await page.locator('label.preset-tile', { hasText: 'Kadran' }).click();
      await tried;
      Object.assign(server, { lose: false, down: false });
      if (reload) { await page.reload(); await ready(page); } else await reopen(page);
      await until(() => server.selection.logo === 'dial', 'the logo is sent');
      assert.equal(server.selection.theme, 'baski');
      await agrees(page, server, sent, 2);
      assert.deepEqual(server.problems, []);
      await page.close();
    }
    // The same without an Apply: a logo picked while the first read is under way.
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    elsewhere(server, { theme: 'fosfor' });
    let answer;
    server.holdRead = new Promise(resolve => { answer = resolve; });
    await page.reload();
    await ready(page);
    const sent = writes(page);
    await openGallery(page);
    await page.locator('label.preset-tile', { hasText: 'Kadran' }).click();
    answer();
    await until(() => server.selection.logo === 'dial', 'the logo is sent');
    assert.deepEqual(server.selection, { theme: 'fosfor', logo: 'dial' });
    await agrees(page, server, sent, 1);
    await page.locator('input[name="appearance-logo"][value="dial"]:checked').waitFor();
    return { page, server };
  },
  async 'the wait for a save is bounded, the first exchange included'(browser) {
    // One request's time (REQUEST_TIMEOUT_MS, api.js), shortened here for every AbortSignal.timeout.
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    await page.addInitScript(() => { const real = AbortSignal.timeout.bind(AbortSignal); AbortSignal.timeout = ms => real(ms === 20000 ? 3000 : ms); });
    server.holdRead = new Promise(() => {}); // The page's first exchange never ends either.
    server.hold = new Promise(() => {});
    await page.reload();
    await ready(page);
    const colour = await pageColour(page);
    await openGallery(page);
    await tryTheme(page, 'baski');
    const started = Date.now();
    await page.locator('.theme-bar .theme-apply').click();
    await restored(page, 'kobalt', colour);
    assert.match(await alertText(page), /kaydedilemedi/);
    assert.ok(Date.now() - started < 4200, `the bar was busy for ${Date.now() - started} ms, longer than one request may take`);
    // Only the write hangs: it was sent, so the page says that it can still arrive.
    server.holdRead = null;
    await page.reload();
    await ready(page);
    await openGallery(page);
    await tryTheme(page, 'baski');
    await page.locator('.theme-bar .theme-apply').click();
    await restored(page, 'kobalt', colour);
    await words(page, 'geç ulaşırsa');
    // And when the server cannot be read either, the bar ends in the same time and the words follow.
    await tryTheme(page, 'baski');
    await send(page);
    await page.waitForTimeout(100); // The write is at the server, which holds it.
    server.down = true;
    const again = Date.now();
    await restored(page, 'kobalt', colour);
    await words(page, 'kaydedilip kaydedilmediği bilinmiyor');
    assert.ok(Date.now() - again < 4200);
    return { page, server };
  },
};

run(async () => {
  const browser = await launch();
  const failed = [];
  try {
    for (const [name, check] of Object.entries(CASES)) {
      try {
        const { page, server } = await check(browser);
        assert.deepEqual(server.problems, []);
        await page.close();
        console.log(`PASS ${name}`);
      } catch (error) {
        failed.push(name);
        console.log(`FAILED ${name}: ${error.message.split('\n').slice(0, 6).join(' | ')}`);
      }
    }
  } finally { await browser.close(); }
  assert.deepEqual(failed, []);
});
