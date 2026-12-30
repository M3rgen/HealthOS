// Synthetic fixtures; no live account records.
// The page knows no theme but Nil: what is stored and what the server has installed may disagree. A stored
// theme that is not installed, a list that is slow or gone, a server with no themes, an id that is a
// JavaScript property name, the way back at /?theme=nil, a first-paint script from before the themes left
// the build, and a sheet that something else switches off and on. Every case runs, and the check lists the
// ones that failed.
const assert = require('node:assert/strict');
const { launch, run, shot, until } = require('./lib.cjs');
const { figureFrame, difference } = require('./helpers/figure.cjs');
const { themeServer } = require('./helpers/theme-server.cjs');
const { auditText } = require('./helpers/text-audit.cjs');
const { LISTED, open, ready, isShown, stored, galleryOpen, tryTheme, openGallery, sheets, fits } = require('./helpers/theme-store.cjs');

const DESKTOP = { viewport: { width: 1280, height: 800 } }, PHONE = { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true };
const colour = page => page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--page').trim());
const NIL = '#101918';
const cards = page => page.locator('.theme-card').evaluateAll(all => all.map(card => card.dataset.themeId));
const marked = page => page.locator('.theme-card[aria-current]').evaluateAll(all => all.map(card => card.dataset.themeId));
const synced = page => page.waitForFunction(() => 'appearanceSynced' in document.documentElement.dataset);
const hint = page => page.locator('#theme-hint').textContent();
/** The line above the cards. */
const note = page => page.locator('.theme-group > [role="status"]');
/** The page does not scroll and its words are whole; with the gallery open, the gallery's are. */
async function whole(page, label) {
  assert.ok(await fits(page), `${label}: the page scrolls`);
  if (await page.locator('#appearance-dialog[open]').count()) {
    assert.deepEqual(await page.locator('.theme-group, .theme-group *').evaluateAll(all => all.filter(el => el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).display !== 'inline')
      .map(el => el.className || el.tagName)), [], label);
    return;
  }
  const text = await page.evaluate(auditText);
  assert.deepEqual([text.overflow, text.overlap], [[], []], label);
}
const logo = async (page, server, name, id) => {
  await page.locator('label.preset-tile', { hasText: name }).click();
  await until(() => server.selection.logo === id, 'the logo is saved');
};
const gece = { id: 'constructor', name: { tr: 'Gece', en: 'Night' }, style: { tr: 'Mor ve somon', en: 'Purple and salmon' }, swatches: ['#141420', '#b9a6f0', '#f0b8a6'] };
const geceSheet = '@layer base, components, theme, overrides;\n@layer theme {\n  :root {\n    color-scheme: dark;\n    --page: #141420;\n  }\n}\n';

/** The first-paint script as shipped while the sheets were part of the build: it names the theme and looks for a list on its tag. */
const OLD_BOOT = `(function () { try {
  var ids = ['fosfor', 'baski', 'pist', 'kobalt', 'nil', 'alacakaranlik', 'kehribar'];
  var selection = JSON.parse(localStorage.getItem('healthos.appearance') || '{}');
  var theme = selection && selection.theme;
  if (typeof theme !== 'string' || ids.indexOf(theme) === -1) return;
  document.documentElement.dataset.theme = theme;
  var sheet = new RegExp('(?:^| )' + theme + '=([\\\\w./@-]+)').exec(document.currentScript.dataset.themes);
  if (sheet) document.write('<link rel="stylesheet" id="theme-sheet" data-theme-sheet href="' + sheet[1] + '">');
} catch { } })();`;

const CASES = {
  async 'a stored theme that is not installed: Nil, the other choices stay, and nothing overwrites it'(browser) {
    for (const [size, options] of [['desktop', DESKTOP], ['phone', PHONE]]) {
      const { page, server } = await open(browser, { theme: 'deniz', ...options });
      await synced(page);
      await isShown(page, 'nil');
      assert.deepEqual([await colour(page), await sheets(page), await stored(page), server.puts], [NIL, [], 'deniz', []]);
      await openGallery(page);
      assert.deepEqual([await cards(page), await marked(page)], [LISTED, ['nil']]);
      assert.match(await hint(page), /Nil.*“deniz” bu sunucuda kurulu değil/);
      assert.match(await note(page).textContent(), /eklenti mağazasından/);
      await whole(page, `${size} missing theme`);
      await page.screenshot({ path: shot(`theme-installed-${size}-missing.png`) });
      await logo(page, server, 'Kadran', 'dial');
      assert.deepEqual([server.selection.theme, await stored(page)], ['deniz', 'deniz'], 'a logo change sends the stored theme back as it was');
      // Trying another and going back changes nothing either.
      await tryTheme(page, 'kobalt');
      await page.keyboard.press('Escape');
      await galleryOpen(page);
      await isShown(page, 'nil');
      assert.equal(server.selection.theme, 'deniz');
      await note(page).locator('a').click();
      await page.waitForFunction(() => location.hash === '#/system/plugins/themes' && !document.querySelector('dialog[open]'));
      assert.equal(await page.locator('#system').isVisible(), true, 'the link leads to the plugin store');
      assert.equal(await page.locator('.plugin-manager [aria-current="page"]').textContent(), 'Temalar', 'and there to the themes');
      // Installed in the meantime: the choice is there again, on a page that shows the chosen theme.
      await page.locator('[data-page="overview"]').click();
      await page.route('**/api/themes/deniz.css?*', route => route.fulfill({ body: geceSheet, contentType: 'text/css' }));
      await page.reload();
      await ready(page);
      await isShown(page, 'deniz');
      assert.equal(await colour(page), '#141420');
      assert.deepEqual(server.problems, []);
      await page.close();
    }
  },
  async 'a server without themes: Nil alone, and the way to the store'(browser) {
    const { page, server } = await open(browser, { ...PHONE });
    server.list = [];
    await openGallery(page);
    assert.deepEqual(await cards(page), ['nil']);
    assert.match(await hint(page), /^Etkin tema: Nil/);
    assert.match(await note(page).textContent(), /Başka temaları eklenti mağazasından/);
    await whole(page, 'no themes');
    await page.screenshot({ path: shot('theme-installed-phone-none.png') });
    return { page, server };
  },
  async 'a list that is slow, then one that fails'(browser) {
    const { page, server } = await open(browser, { theme: 'pist', ...DESKTOP });
    let arrive;
    server.holdList = new Promise(resolve => { arrive = resolve; });
    await page.locator('#themes-open').click();
    await page.locator('#appearance-dialog[open] .theme-card').first().waitFor();
    assert.deepEqual(await cards(page), ['nil'], 'the dialog does not wait for the list');
    assert.match(await note(page).textContent(), /alınıyor/);
    assert.equal(await page.evaluate(() => document.activeElement.dataset.themeId), 'nil');
    arrive();
    await galleryOpen(page);
    assert.deepEqual([await cards(page), await marked(page)], [LISTED, ['pist']]);
    assert.equal(await page.evaluate(() => document.activeElement.dataset.themeId), 'pist', 'the focus goes to the theme on the page');
    assert.match(await hint(page), /^Etkin tema: Pist/);
    const store = note(page).getByRole('link', { name: 'Mağazayı aç' });
    assert.equal(await store.getAttribute('href'), '#/system/plugins/themes', 'with every theme installed the store is still one step away');
    // The list is asked at every opening; the link stands still and keeps the focus meanwhile.
    await store.focus();
    await page.evaluate(() => document.dispatchEvent(new CustomEvent('healthos:theme')));
    assert.equal(await store.evaluate(link => link === document.activeElement), true);
    // Known themes stay when a later answer is lost; a page that never had one says so.
    await page.locator('#appearance-close').click();
    await page.route('**/api/themes', route => route.fulfill({ status: 503, json: { detail: 'Sentetik hata' } }));
    await openGallery(page);
    assert.deepEqual(await cards(page), LISTED);
    await page.reload();
    await ready(page);
    await openGallery(page);
    assert.deepEqual(await cards(page), ['nil']);
    await isShown(page, 'pist');
    assert.match(await note(page).textContent(), /Kurulu temalar alınamadı/);
    await whole(page, 'no list');
    return { page, server };
  },
  async 'an id that is the name of a JavaScript property'(browser) {
    const { page, server } = await open(browser, { theme: 'constructor', ...DESKTOP });
    await isShown(page, 'nil');
    await openGallery(page);
    assert.match(await hint(page), /“constructor” bu sunucuda kurulu değil/);
    await page.locator('#appearance-close').click();
    server.list = [gece];
    await page.route('**/api/themes/constructor.css?*', route => route.fulfill({ body: geceSheet, contentType: 'text/css' }));
    await openGallery(page);
    await page.locator('[data-theme-id="constructor"]').waitFor(); // A later opening shows the known list first.
    assert.deepEqual(await cards(page), ['nil', 'constructor']);
    await tryTheme(page, 'constructor');
    assert.equal(await page.locator('.theme-bar').getAttribute('aria-label'), 'Tema deneniyor: Gece');
    await page.locator('.theme-apply').click();
    await page.locator('.theme-bar').waitFor({ state: 'hidden' });
    assert.equal(server.selection.theme, 'constructor');
    await page.reload();
    await ready(page);
    assert.deepEqual([await page.evaluate(() => document.documentElement.dataset.theme), await colour(page)], ['constructor', '#141420']);
    return { page, server };
  },
  async '/?theme=nil keeps the dashboard retry visible after closing the error'(browser) {
    for (const options of [DESKTOP, PHONE]) {
      const { page, server } = await open(browser, { theme: 'baski', ...options });
      let answer;
      server.holdRead = new Promise(resolve => { answer = resolve; });
      try {
        await page.route('**/api/dashboard?**', route => route.fulfill({ status: 503, json: {} }), { times: 1 });
        await page.goto(`${page.url()}?theme=nil`, { waitUntil: 'commit' });
        await page.locator('#notice[data-source="dashboard"] .notice-action').waitFor();
        answer();
        await synced(page);
        await page.locator('#notice-close').click();
        const retry = page.locator('#overview-state[data-state="error"] #overview-state-action');
        await retry.waitFor();
        assert.equal(await page.locator('#notice .notice-action').isVisible(), false);
        assert.ok(await fits(page), 'the page retry fits without scrolling');
        await retry.click();
        await page.locator('#overview-state').waitFor({ state: 'hidden' });
        const choose = page.locator('#notice[data-source="theme"] .notice-action');
        await choose.waitFor();
        assert.equal(await choose.textContent(), 'Tema seç');
        assert.deepEqual([server.puts, server.problems], [[], []]);
      } finally { answer(); await page.close(); }
    }
  },
  async '/?theme=nil: Nil for this load, said on the page, the choice untouched until another is applied'(browser) {
    for (const [size, options] of [['desktop', DESKTOP], ['phone', PHONE]]) {
      const { page, server } = await open(browser, { theme: 'baski', clock: false, ...options });
      await isShown(page, 'baski');
      server.sheets.length = 0;
      const plain = page.url(), skipping = `${plain}?theme=nil`;
      await page.goto(skipping);
      await ready(page);
      assert.equal(await page.evaluate(() => window.__firstPage), NIL, 'the first frame is Nil');
      await synced(page);
      await page.locator('#notice .notice-action:not([hidden])').waitFor();
      assert.match(await page.locator('#notice-text').textContent(), /Nil temasıyla açıldı.*değişmedi/);
      assert.deepEqual([await colour(page), await sheets(page), server.sheets, await stored(page), server.puts], [NIL, [], [], 'baski', []]);
      await whole(page, `${size} skipped theme`);
      await page.screenshot({ path: shot(`theme-installed-${size}-skipped.png`) });
      await page.waitForTimeout(5300);
      assert.equal(await page.locator('#notice').isVisible(), true, 'the notice waits to be answered');
      // Its button opens the gallery; other choices and a try leave the stored theme alone.
      await page.locator('#notice .notice-action').click();
      await galleryOpen(page);
      assert.match(await hint(page), /\?theme=nil.*Kayıtlı tema Baskı değişmedi/);
      await whole(page, `${size} skipped theme, gallery`);
      await logo(page, server, 'Kadran', 'dial');
      assert.equal(server.selection.theme, 'baski');
      await tryTheme(page, 'fosfor');
      await page.keyboard.press('Escape');
      await galleryOpen(page);
      await isShown(page, 'nil');
      assert.match(page.url(), /\?theme=nil$/);
      await tryTheme(page, 'kobalt');
      await page.locator('.theme-apply').click();
      await page.locator('.theme-bar').waitFor({ state: 'hidden' });
      assert.deepEqual([server.selection.theme, page.url(), await page.locator('#notice').isVisible()], ['kobalt', plain, false], 'applied: the address and the notice go');
      await isShown(page, 'kobalt');
      await page.reload();
      await ready(page);
      await isShown(page, 'kobalt');
      // With Nil stored there is nothing to leave out, and nothing to say.
      server.selection = { theme: 'nil' };
      await page.goto(skipping);
      await synced(page);
      assert.equal(await page.locator('#notice').isVisible(), false);
      // Another device's choice arrives: still left out, and said.
      server.selection = { theme: 'pist' };
      await page.reload();
      await synced(page);
      await page.locator('#notice .notice-action:not([hidden])').waitFor();
      await isShown(page, 'nil');
      assert.deepEqual(server.problems, []);
      await page.close();
    }
  },
  async 'a theme the server has withdrawn: no way leads back to it, whatever the browser keeps'(browser) {
    // Once with the headers a sheet has, once with those that let the browser keep it: the page must not depend on them.
    for (const headers of [null, { 'cache-control': 'private, no-cache' }, { 'cache-control': 'private, max-age=3600' }]) {
      const { state, url, close } = await themeServer(), said = headers?.['cache-control'] ?? 'as served';
      const page = await browser.newPage({ reducedMotion: 'reduce', ...DESKTOP }), errors = [];
      page.on('pageerror', error => errors.push(error.message));
      const looks = async (id, step) => {
        await synced(page);
        await page.waitForTimeout(400);
        const seen = await page.evaluate(() => [document.documentElement.dataset.theme ?? 'nil', getComputedStyle(document.documentElement).getPropertyValue('--page').trim()]);
        assert.deepEqual(seen, [id, { nil: NIL, baski: '#ebe7de', kobalt: '#071e52' }[id]], `${said}: ${step}`);
      };
      const choose = async id => { await openGallery(page); await tryTheme(page, id); };
      try {
        state.sheetHeaders = headers;
        state.selection = { theme: 'baski' };
        // The browser's very first sheet of the theme is the first-paint script's; then a reload.
        await page.addInitScript(() => { if (location.protocol === 'http:' && !localStorage.getItem('healthos.appearance')) localStorage.setItem('healthos.appearance', '{"theme":"baski"}'); });
        await page.goto(url);
        await looks('baski', 'the first load');
        state.withdrawn.add('baski');
        await page.reload();
        await looks('nil', 'the first reload');
        state.withdrawn.clear();
        await page.reload();
        await looks('baski', 'installed');
        // Tried in this page before; then withdrawn; then tried again.
        await choose('kobalt');
        await page.keyboard.press('Escape');
        await galleryOpen(page);
        state.withdrawn.add('kobalt');
        await page.locator('[data-theme-id="kobalt"]').click();
        await page.locator('.theme-group [role="alert"]', { hasText: 'Kobalt teması yüklenemedi' }).waitFor();
        await looks('baski', 'tried again after it was withdrawn');
        await page.locator('[data-theme-id="kobalt"]').waitFor({ state: 'detached' });
        // The held look: withdrawn while another theme is tried.
        await tryTheme(page, 'fosfor');
        state.withdrawn.add('baski');
        await page.keyboard.press('Escape');
        await page.locator('[data-theme-id="baski"]').waitFor({ state: 'detached' });
        await looks('nil', 'going back to it after it was withdrawn');
        assert.match(await hint(page), /“baski” bu sunucuda kurulu değil/);
        await page.locator('#appearance-close').click();
        // The sheet switched off and on, as plain-look.js does; withdrawn in between, and the list asked.
        state.withdrawn.clear();
        await page.reload();
        await looks('baski', 'installed again');
        const paint = off => page.evaluate(disabled => {
          for (const { sheet } of document.querySelectorAll('link[data-theme-sheet]')) sheet.media.mediaText = disabled ? 'not all' : 'all';
          document.dispatchEvent(new CustomEvent('healthos:theme', { detail: { theme: null } }));
        }, off);
        await paint(true);
        state.withdrawn.add('baski');
        await openGallery(page);
        await page.locator('[data-theme-id="baski"]').waitFor({ state: 'detached' });
        await paint(false);
        await looks('nil', 'switched on again after it was withdrawn');
        await page.locator('#appearance-close').click();
        // Loads: a reload, another, and an address opened anew.
        state.withdrawn.clear();
        await page.reload();
        await looks('baski', 'installed once more');
        state.withdrawn.add('baski');
        await page.reload();
        await looks('nil', 'reload');
        await page.reload();
        await looks('nil', 'second reload');
        await page.goto('about:blank');
        await page.goto(url);
        await looks('nil', 'opened anew');
        assert.deepEqual(errors, []);
      } finally { await page.close(); close(); }
    }
  },
  async 'the browser still has the first-paint script of the version before: the new page does not use it'(browser) {
    const { state, url, close } = await themeServer();
    const page = await browser.newPage({ reducedMotion: 'reduce', ...DESKTOP });
    await page.addInitScript(() => {
      if (location.protocol === 'http:') localStorage.setItem('healthos.appearance', '{"theme":"kobalt"}');
      requestAnimationFrame(() => { window.__firstPage = getComputedStyle(document.documentElement).getPropertyValue('--page').trim(); });
    });
    const first = () => page.evaluate(() => [document.querySelector('script[src*="theme-boot"]').getAttribute('src'), window.__firstPage]);
    try {
      state.selection = { theme: 'kobalt' };
      const html = await (await fetch(url)).text(), before = html.replace(/theme-boot\.js\?v=\w+/, 'theme-boot.js');
      assert.notEqual(before, html, 'the script has the address of its content');
      state.files.set('/', { status: 200, headers: { 'content-type': 'text/html', 'cache-control': 'no-cache' }, body: before });
      state.files.set('/assets/theme-boot.js', { status: 200, headers: { 'content-type': 'text/javascript', 'cache-control': 'max-age=86400' }, body: OLD_BOOT });
      await page.goto(url);
      await synced(page);
      assert.deepEqual(await first(), ['/assets/theme-boot.js', NIL], 'the version before, kept by the browser');
      state.files.clear(); // The update.
      await page.goto('about:blank');
      await page.goto(url);
      await synced(page);
      const [address, colourOfFirstFrame] = await first();
      assert.match(address, /^\/assets\/theme-boot\.js\?v=[0-9a-f]{12}$/);
      assert.equal(colourOfFirstFrame, '#071e52', 'no frame of Nil at the first load after the update');
    } finally { await page.close(); close(); }
  },
  async 'a list with broken entries, and one that is no list: the dialog opens and the rest works'(browser) {
    const { page, server } = await open(browser, { theme: 'baski', ...DESKTOP });
    const words = { tr: 'Tamam', en: 'Fine' }, colours = ['#101010', '#202020', '#303030'];
    server.list = [null, 3, 'x', [], {}, { id: 'Bad Id', name: words }, { id: 'nil', name: words }, { id: 'a-name', style: words, swatches: colours }, { id: 'b-style', name: words, swatches: colours },
      { id: 'c-swatches', name: words, style: words }, { id: 'd-types', name: 7, style: ['x'], swatches: 'red' }, { id: 'e-nulls', name: { tr: null }, style: null, swatches: [null, 5, {}] }, { ...gece, id: 'baski' }, { ...gece, id: 'baski' }];
    await openGallery(page);
    assert.deepEqual(await page.locator('.theme-card').evaluateAll(all => all.map(card => [card.dataset.themeId, card.querySelector('strong').textContent])),
      [['nil', 'Nil'], ['a-name', 'a-name'], ['b-style', 'Tamam'], ['c-swatches', 'Tamam'], ['d-types', 'd-types'], ['e-nulls', 'e-nulls'], ['baski', 'Gece']]);
    await tryTheme(page, 'baski');
    await page.keyboard.press('Escape');
    await galleryOpen(page);
    await logo(page, server, 'Kadran', 'dial');
    for (const answer of [{ json: { themes: 'none' } }, { json: { themes: { length: 2 } } }, { json: {} }, { json: null }, { json: [] }, { body: '<h1>x</h1>' }]) {
      await page.unroute('**/api/themes');
      await page.route('**/api/themes', route => route.fulfill(answer));
      await page.reload();
      await ready(page);
      await openGallery(page);
      assert.deepEqual(await cards(page), ['nil'], JSON.stringify(answer));
      assert.match(await note(page).textContent(), /Kurulu temalar alınamadı/);
      await tryTheme(page, 'nil');
      await page.keyboard.press('Escape');
    }
    return { page, server };
  },
  async 'a first-paint script cached from before: at worst one flash, then the stored theme'(browser) {
    const { page, server } = await open(browser, { theme: 'kobalt', ...DESKTOP });
    await page.route('**/assets/theme-boot.js?*', route => route.fulfill({ body: OLD_BOOT, contentType: 'text/javascript' }));
    const plain = page.url();
    await page.reload();
    await ready(page);
    await page.waitForFunction(() => getComputedStyle(document.documentElement).getPropertyValue('--page').trim() === '#071e52');
    assert.deepEqual([await sheets(page), await page.evaluate(() => document.documentElement.dataset.theme)], [[['theme-sheet', 'all']], 'kobalt']);
    // The old script knows nothing of ?theme=nil; the page does.
    await page.goto(`${plain}?theme=nil`);
    await synced(page);
    await isShown(page, 'nil');
    assert.deepEqual([await colour(page), await sheets(page)], [NIL, []]);
    return { page, server };
  },
  async 'a sheet switched off and on again under its name: the figure goes to Nil and comes back'(browser) {
    const { page, server } = await open(browser, { theme: 'fosfor', ...DESKTOP });
    await page.locator('#body-model[data-model-loaded]').waitFor();
    // As plain-look.js does it while the user agrees to something.
    const paint = off => page.evaluate(disabled => {
      for (const { sheet } of document.querySelectorAll('link[data-theme-sheet]')) sheet.media.mediaText = disabled ? 'not all' : 'all';
      document.dispatchEvent(new CustomEvent('healthos:theme', { detail: { theme: disabled ? 'nil' : 'fosfor' } }));
    }, off);
    const frame = async () => { await page.mouse.move(700, 5); await page.waitForTimeout(900); return figureFrame(page); };
    const themed = await frame();
    await paint(true);
    const plain = await frame();
    await paint(false);
    const again = await frame();
    await openGallery(page);
    await tryTheme(page, 'nil');
    const nil = await frame();
    assert.ok(difference(themed, plain).count > 1000, 'Fosfor and Nil draw the figure in other colours');
    assert.equal(difference(plain, nil, 0).count, 0, 'switched off, the figure is exactly Nil\'s');
    assert.equal(difference(themed, again, 0).count, 0, 'switched on, it is exactly the theme\'s again');
    return { page, server };
  },
};

run(async () => {
  const only = process.env.HEALTHOS_TEST_CASE;
  const selected = Object.entries(CASES).filter(([title]) => !only || title.includes(only));
  assert.ok(selected.length, `HEALTHOS_TEST_CASE=${JSON.stringify(only)} matches no theme-installed case`);
  const browser = await launch(), failed = [];
  try {
    for (const [name, test] of selected) {
      try {
        const left = await test(browser);
        if (left) { assert.deepEqual(left.server.problems, []); await left.page.close(); }
        console.log(`PASS ${name}`);
      } catch (error) { failed.push(name); console.error(`FAIL ${name}\n`, error); }
    }
  } finally { await browser.close(); }
  assert.deepEqual(failed, []);
});
