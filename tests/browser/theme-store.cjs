// Synthetic fixtures; no live account records.
// The theme gallery and the try bar: opened from the header and from Sistem › Ayarlar, a theme is
// tried on the page, stepped through, applied or given up; only Apply writes anything; the applied
// theme is there on the first frame after a reload; a failed save or sheet keeps the old theme. The
// bar never moves the page: at every viewport floor, in every theme and at larger browser fonts the
// page's own boxes stay where they were, the bar covers the top bar and nothing else, and no text is
// cut or overlapped.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { launch, run, shot, until } = require('./lib.cjs');
const { auditText } = require('./helpers/text-audit.cjs');
const { auditText: auditContrast, auditFocus, auditBorders } = require('./helpers/contrast.cjs');
const { LISTED, sheetOf, open, ready, shown, isShown, stored, galleryOpen, tryTheme, focused, sheets, fits, openGallery, openFromSystem } = require('./helpers/theme-store.cjs');
const { sizes } = require('./viewport-floors.json');

async function journey(browser, width, height) {
  const label = `${width}x${height}`;
  const { page, server } = await open(browser, { clock: false, viewport: { width, height }, hasTouch: width <= 768, isMobile: width < 740 });
  const chunks = [];
  page.on('request', request => { if (request.url().includes('theme-store')) chunks.push(request.url()); });
  assert.equal(await page.locator('.theme-card, .theme-bar').count(), 0, 'the gallery is not part of the first load');
  await openGallery(page);
  assert.ok(chunks.length > 0, 'its code comes with the first opening');
  assert.deepEqual(await page.locator('.theme-card').evaluateAll(cards => cards.map(card => card.dataset.themeId)), LISTED, 'every theme is offered');
  await focused(page, '.theme-card[aria-current="true"][data-theme-id="nil"]');
  assert.equal(await page.getByRole('group', { name: 'Temalar', exact: true }).count(), 1);
  assert.ok(await page.locator('.theme-card').evaluateAll(cards => cards.every(card => card.scrollWidth <= card.clientWidth + 1 &&
    [...card.children].every(part => part.getBoundingClientRect().bottom <= card.getBoundingClientRect().bottom + 1))), `${label}: a card cuts its text`);
  await page.screenshot({ path: shot(`theme-store-${label}-gallery.png`) });
  assert.deepEqual(server.sheets, [], 'opening the gallery fetches no theme');

  await tryTheme(page, 'fosfor');
  assert.equal(await page.locator('#appearance-dialog').evaluate(dialog => dialog.open), false);
  await focused(page, '.theme-bar .primary');
  assert.equal(await page.locator('.theme-bar').getAttribute('aria-label'), 'Tema deneniyor: Fosfor');
  assert.match(await page.locator('.sr-only[role="status"]').last().textContent(), /Fosfor/);
  await page.screenshot({ path: shot(`theme-store-${label}-try.png`) });
  assert.ok(await fits(page), `${label}: the page scrolls with the bar`);
  await page.locator('.theme-previous').click();
  await isShown(page, 'baski');
  await page.locator('.theme-next').click();
  await isShown(page, 'fosfor');
  await page.keyboard.press('ArrowLeft');
  await isShown(page, 'baski');
  await page.keyboard.press('Escape');
  await galleryOpen(page);
  assert.equal(await shown(page), 'nil', 'Escape restores');
  await focused(page, '[data-theme-id="baski"]');
  await tryTheme(page, 'kobalt');
  await page.locator('.theme-back').click();
  await galleryOpen(page);
  assert.equal(await shown(page), 'nil', 'back restores');
  assert.deepEqual([server.puts, await stored(page)], [[], null], 'trying stores nothing');

  // Reloading in the middle of a try starts from the saved theme.
  await tryTheme(page, 'kobalt');
  await page.reload();
  await ready(page);
  assert.equal(await shown(page), 'nil');

  for (const id of [...LISTED.slice(1), 'nil']) {
    await openGallery(page);
    await tryTheme(page, id);
    await page.locator('.theme-bar .primary').click();
    await page.locator('.theme-bar').waitFor({ state: 'hidden' });
    assert.deepEqual([await shown(page), await stored(page), server.selection.theme], [id, id, id], `${label}: ${id} applied`);
    await focused(page, '#themes-open, #appearance-open');
    assert.ok(await fits(page), `${label}: ${id} scrolls the page`);
  }
  await openGallery(page);
  await tryTheme(page, 'baski');
  await page.locator('.theme-bar .primary').click();
  await page.locator('.theme-bar').waitFor({ state: 'hidden' });
  const colour = await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--page').trim());
  await page.reload();
  await ready(page);
  assert.equal(await page.evaluate(() => window.__firstPage), colour, `${label}: the first frame has the applied theme`);

  // The System page opens the same gallery; the dialog's reset returns to Nil.
  await openFromSystem(page);
  await focused(page, '[data-theme-id="baski"][aria-current="true"]');
  await page.getByRole('button', { name: 'Tümünü varsayılana döndür' }).click();
  await isShown(page, 'nil');
  await page.getByRole('status').filter({ hasText: 'Tema, logo, Umay ve arka plan varsayılana döndü.' }).waitFor();
  await until(() => server.selection.theme === 'nil', 'the reset is saved');
  await page.locator('[data-theme-id="nil"][aria-current="true"]').waitFor();
  await page.screenshot({ path: shot(`theme-store-${label}-reset.png`) });
  await page.keyboard.press('Escape');
  await focused(page, '#appearance-open');
  await page.reload();
  await page.waitForFunction(() => 'appearanceSynced' in document.documentElement.dataset);
  assert.equal(await shown(page), 'nil');
  assert.deepEqual(server.problems, []);
  console.log(`PASS ${label}: both entries, try, step, back, Escape, apply, reload, reset`);
  await page.close();
}

async function failures(browser) {
  const { page, server } = await open(browser, { theme: 'kobalt', viewport: { width: 1280, height: 800 } });
  await page.waitForFunction(() => 'appearanceSynced' in document.documentElement.dataset);
  // A refused save says so and keeps the theme that was there.
  server.fail = true;
  await openGallery(page);
  await tryTheme(page, 'baski');
  await page.locator('.theme-bar .primary').click();
  await galleryOpen(page);
  assert.match(await page.locator('.theme-group [role="alert"]').textContent(), /kaydedilemedi/);
  await isShown(page, 'kobalt');
  assert.deepEqual([await stored(page), await page.evaluate(() => localStorage.getItem('healthos.appearance.pending'))], ['kobalt', null]);
  server.fail = 422; // A definite no; without one the words are others (theme-exits.cjs).
  await page.locator('#appearance-reset').click();
  await page.getByRole('status').filter({ hasText: 'Tema kaydedilemediği için değişmedi' }).waitFor();
  assert.deepEqual([await shown(page), await stored(page)], ['kobalt', 'kobalt'], 'a reset that is not saved keeps the theme too');
  server.fail = false;

  // A sheet that cannot be fetched ends the try.
  await page.route(sheetOf('fosfor'), route => route.fulfill({ status: 404, body: '' }));
  await page.locator('[data-theme-id="fosfor"]').click();
  await galleryOpen(page);
  assert.match(await page.locator('.theme-group [role="alert"]').textContent(), /Fosfor teması yüklenemedi/);
  await isShown(page, 'kobalt');
  await page.unroute(sheetOf('fosfor'));

  // Stepping faster than the sheets arrive ends on the last one, with one sheet on the page.
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route(sheetOf('(alacakaranlik|fosfor|baski)'), async route => { await gate; await route.fallback(); });
  await page.locator('[data-theme-id="alacakaranlik"]').click();
  for (let i = 0; i < 3; i++) await page.locator('.theme-next').click(); // baski, fosfor, kehribar
  release();
  await isShown(page, 'kehribar');
  await page.waitForLoadState('networkidle');
  assert.deepEqual([await shown(page), await sheets(page)], ['kehribar', [['', 'not all'], ['theme-sheet', 'all']]], 'the stored sheet waits, switched off');

  // Back/Forward ends the try, and the focus is not lost with the bar.
  await page.evaluate(() => { location.hash = '#/measurements'; });
  await page.locator('.theme-bar').waitFor({ state: 'hidden' });
  await isShown(page, 'kobalt');
  await focused(page, '#themes-open');
  assert.equal(await page.locator('#measurements').isVisible(), true);

  // One save at a time: a second press and a step do nothing until the answer is there.
  await openGallery(page);
  await tryTheme(page, 'baski');
  const puts = server.puts.length;
  let answer;
  server.hold = new Promise(resolve => { answer = resolve; });
  await page.locator('.theme-bar .primary').click();
  await page.locator('.theme-bar[aria-busy="true"]').waitFor();
  for (const key of ['Enter', 'ArrowRight']) await page.keyboard.press(key);
  assert.equal(await shown(page), 'baski');
  answer();
  await page.locator('.theme-bar').waitFor({ state: 'hidden' });
  assert.deepEqual([await shown(page), await stored(page), server.puts.length], ['baski', 'baski', puts + 1]);
  assert.deepEqual(server.problems, []);
  await page.close();
  console.log('PASS a failed save or sheet keeps the old theme; quick steps, Back and a slow save stay consistent');
}

async function others(browser) {
  // A stored theme applies, and the gallery marks its card and names it.
  const { page, server } = await open(browser, { theme: 'pist', viewport: { width: 1280, height: 800 } });
  assert.equal(await shown(page), 'pist');
  await openGallery(page);
  assert.deepEqual(await page.locator('.theme-card[aria-current]').evaluateAll(cards => cards.map(card => card.dataset.themeId)), ['pist']);
  assert.match(await page.locator('#theme-hint').textContent(), /Pist/);
  // The other choices of the dialog are saved together with the theme.
  await page.locator('label.preset-tile', { hasText: 'Kadran' }).click();
  await until(() => server.selection.logo === 'dial', 'the logo is saved');
  assert.equal(server.selection.theme, 'pist');
  await tryTheme(page, 'kehribar');
  await page.locator('.theme-bar .primary').click();
  await until(() => server.selection.theme === 'kehribar', 'the theme is saved');
  assert.equal(server.selection.logo, 'dial');
  await page.close();

  // The server's answer to the first load arrives during a try: the try stays, back shows the answer.
  const late = await open(browser, { viewport: { width: 1280, height: 800 } });
  let answer;
  late.server.holdRead = new Promise(resolve => { answer = resolve; });
  late.server.selection = { theme: 'baski' };
  late.server.updated = fx.NOW;
  await late.page.reload();
  await ready(late.page);
  await openGallery(late.page);
  await tryTheme(late.page, 'kobalt');
  answer();
  await late.page.waitForFunction(() => 'appearanceSynced' in document.documentElement.dataset);
  assert.equal(await shown(late.page), 'kobalt');
  await late.page.keyboard.press('Escape');
  await isShown(late.page, 'baski');
  await late.page.locator('[data-theme-id="baski"][aria-current="true"]').waitFor();
  assert.deepEqual([...server.problems, ...late.server.problems], []);
  await late.page.close();
  console.log('PASS a stored theme applies and its card is marked; the first server answer does not end a try');
}

const boxes = page => page.evaluate(() => ['.topbar', 'main', '.page:not([hidden])', '#history-panel', '.overview-grid', '#history-table', '#assistant-open']
  .map(selector => { const r = document.querySelector(selector).getBoundingClientRect(); return [selector, r.x, r.y, r.width, r.height].join(' '); }));
/** The bar at one size: nothing on the page moves, its words are whole but for the name in `cut`, its controls are on screen. */
async function auditBar(page, label, cut = []) {
  assert.ok(await fits(page), `${label}: the page scrolls`);
  const text = await page.evaluate(auditText);
  assert.deepEqual([text.overflow.filter(found => !cut.some(name => found.startsWith(`strong.: ${name.slice(0, 40)}`))), text.overlap], [[], []], label);
  const height = selector => page.locator(selector).evaluate(el => el.getBoundingClientRect().height);
  const [bar, top] = [await height('.theme-bar'), await height('.topbar')];
  assert.ok(bar <= top + 1, `${label}: the bar (${bar} px) covers more than the top bar (${top} px)`);
  const controls = await page.locator('.theme-bar button').evaluateAll(buttons => buttons.map(button => {
    const r = button.getBoundingClientRect();
    const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return { name: button.className, w: r.width, h: r.height, whole: button.scrollWidth <= button.clientWidth + 1 && r.x >= 0 && r.y >= 0 &&
      r.right <= innerWidth && r.bottom <= innerHeight, reachable: button.contains(top) };
  }));
  const least = await page.evaluate(() => (matchMedia('(max-width: 56.25em)').matches ? 44 : 36));
  assert.equal(controls.length, 4);
  for (const control of controls) assert.ok(control.whole && control.reachable && control.w >= least - 0.1 && control.h >= least - 0.1, `${label}: ${JSON.stringify(control)}`);
}
async function layout(browser) {
  const cases = [...sizes.map(([width, height]) => [width, height, null]), [320, 568, null],
    ...[[1366, 768], [1024, 600], [844, 390], [390, 844], [320, 568], [320, 256]].flatMap(([w, h]) => [[w, h, 24], [w, h, 32]])];
  for (const [width, height, font] of cases) for (const language of ['tr', 'en']) {
    const { page, server } = await open(browser, { viewport: { width, height }, font, language });
    // The same theme before and during the try: the bar alone makes the difference.
    await openGallery(page);
    await page.locator('#appearance-close').click();
    await page.evaluate(() => { document.querySelector('[data-page="overview"]').click(); document.activeElement.blur(); });
    for (const id of LISTED) {
      await page.evaluate(() => (document.querySelector('#themes-open').checkVisibility() ? document.querySelector('#themes-open') : document.querySelector('#appearance-open')).click());
      await galleryOpen(page);
      await page.locator(`[data-theme-id="${id}"]`).click();
      await isShown(page, id);
      await page.evaluate(() => document.fonts.ready);
      const label = `${width}x${height} font=${font ?? 16} ${language} ${id}`;
      await auditBar(page, label);
      const during = await boxes(page);
      const without = await page.evaluate(() => {
        const bar = document.querySelector('.theme-bar');
        bar.hidden = true;
      }).then(() => boxes(page));
      assert.deepEqual(during, without, `${label}: the bar moves the page`);
      await page.evaluate(() => { document.querySelector('.theme-bar').hidden = false; });
      await page.locator('.theme-back').click();
      await page.locator('#appearance-close').click();
    }
    // While it saves, going back has other words.
    await page.evaluate(() => (document.querySelector('#themes-open').checkVisibility() ? document.querySelector('#themes-open') : document.querySelector('#appearance-open')).click());
    await tryTheme(page, 'baski');
    server.hold = new Promise(() => {});
    await page.locator('.theme-bar .theme-apply').click();
    await page.locator('.theme-bar[aria-busy="true"]').waitFor();
    await auditBar(page, `${width}x${height} font=${font ?? 16} ${language} saving`);
    assert.deepEqual(server.problems, []);
    await page.close();
  }
  console.log(`PASS the bar at ${cases.length} sizes and fonts, two languages, ${LISTED.length} themes: the page keeps its layout`);
}

/** Names as long as the server allows them (40 characters, app/core/theme_package.py), and an id of 48. */
async function longNames(browser) {
  const swatches = ['#141420', '#b9a6f0', '#f0b8a6'], both = text => ({ tr: text, en: text });
  const list = [['one-word', 'Ğ'.repeat(40)], ['words', 'Gece Mavisi ve Uzun Kış Yolu Işıkları Az'], ['w'.repeat(48), 'W'.repeat(40)]]
    .map(([id, name]) => ({ id, name: both(name), style: both('Ş'.repeat(120)), swatches }));
  assert.deepEqual(list.map(({ name }) => name.tr.length), [40, 40, 40]);
  const cases = [...sizes.filter(([width]) => width < 500).map(([width, height]) => [width, height, null]), [320, 568, null], [1280, 800, null], [844, 390, null], ...[[390, 844], [320, 568], [320, 256]].flatMap(([w, h]) => [[w, h, 24], [w, h, 32]])];
  for (const [width, height, font] of cases) for (const language of ['tr', 'en']) {
    const { page, server } = await open(browser, { viewport: { width, height }, font, language, theme: 'x'.repeat(48) });
    server.list = list;
    await page.route(sheetOf('[^/?]+'), route => route.fulfill({ contentType: 'text/css', body: '@layer base, components, theme, overrides;\n@layer theme { :root { --page: #141420; } }' }));
    const size = `${width}x${height} font=${font ?? 16} ${language}`;
    await page.evaluate(() => (document.querySelector('#themes-open').checkVisibility() ? document.querySelector('#themes-open') : document.querySelector('#appearance-open')).click());
    await galleryOpen(page);
    const wide = await page.locator('.theme-group, .theme-group *').evaluateAll(all => all.filter(el => el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).display !== 'inline').map(el => el.className || el.tagName));
    assert.deepEqual(wide, [], `${size}: the gallery keeps long names in its cards and hint`);
    for (const { id, name } of list) {
      await page.locator(`[data-theme-id="${id}"]`).click();
      await isShown(page, id);
      await page.locator('.theme-bar .primary:not([aria-disabled="true"])').waitFor();
      await auditBar(page, `${size} ${id}`, [name.tr]);
      assert.equal(await page.locator('.theme-bar-name > strong').getAttribute('title'), name.tr, 'the whole name is there on demand');
      if (font === null && width === 320 && language === 'tr') await page.screenshot({ path: shot(`theme-store-${width}x${height}-long-${id.slice(0, 8)}.png`) });
      await page.locator('.theme-back').click();
      await galleryOpen(page);
    }
    assert.deepEqual(server.problems, []);
    await page.close();
  }
  console.log(`PASS names of 40 characters, one word and several, at ${cases.length} sizes and fonts in two languages`);
}

async function contrast(browser) {
  const { page } = await open(browser, { viewport: { width: 1280, height: 800 } });
  for (const id of LISTED) {
    await openGallery(page);
    await tryTheme(page, id);
    await auditContrast(page, `${id} try bar`);
    await page.keyboard.press('Shift+Tab');
    await auditFocus(page, `${id} next theme`);
    await page.locator('.theme-bar .primary').click();
    await page.locator('.theme-bar').waitFor({ state: 'hidden' });
    await openGallery(page);
    await auditContrast(page, `${id} gallery`);
    await auditBorders(page, '.theme-card');
    await page.keyboard.press('Tab');
    await auditFocus(page, `${id} theme card`);
    await page.locator('#appearance-close').click();
  }
  await page.close();
  console.log('PASS the gallery and the bar meet the contrast limits in every listed theme');
}

run(async () => {
  const browser = await launch();
  try {
    for (const [width, height] of [[1440, 900], [390, 844], [320, 640], [768, 1024], [1024, 650], [1280, 720]]) await journey(browser, width, height);
    await failures(browser);
    await others(browser);
    await layout(browser);
    await longNames(browser);
    await contrast(browser);
  } finally { await browser.close(); }
});
