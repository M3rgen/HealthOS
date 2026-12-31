// Synthetic fixtures. One theme's whole way through the page: the gallery with nothing installed, the store's Themes
// tab, installing, trying and applying, a reload, a step in the default look, an update, the removal, the way back at
// /?theme=nil, and a stored theme that is installed again. The parts have checks of their own; this one is about
// what they hand to each other. The page is loaded anew only where the text says so.
const assert = require('node:assert/strict');
const { BASE, launch, run, shot } = require('./lib.cjs');
const { manager, action, close } = require('./helpers/plugin-page.cjs');
const { contained } = require('./helpers/accessibility.cjs');
const { NIL, ground, grounded, open, overview, ask, propose, still, same } = require('./helpers/plain-look.cjs');
const { openGallery, tryTheme, stored, sheets, sheetOf } = require('./helpers/theme-store.cjs');
const { themeServer } = require('../../frontend/preview/theme-routes.cjs');
const { projectTheme } = require('../../frontend/preview/installed-themes.cjs');

const BASKI = '#ebe7de', NEWER = '#e3ded2';
const sheet = projectTheme('baski').css;
assert.ok(sheet.includes(BASKI));
/** The next version of Baskı, on another paper. */
const newer = () => projectTheme('baski', { version: '1.1.0' }, sheet.replaceAll(BASKI, NEWER));

const theme = page => page.evaluate(() => document.documentElement.dataset.theme ?? null);
const notices = page => page.evaluate(() => document.documentElement.dataset.notices);
const cards = page => page.locator('#appearance-dialog .theme-card').evaluateAll(all => all.map(card => card.dataset.themeId));
const choice = page => page.evaluate(async () => (await (await fetch('/api/settings/appearance')).json()).selection);
const row = page => manager(page).locator('.theme-card').filter({ has: page.getByRole('heading', { name: 'Baskı', exact: true }) });
const press = (page, label) => row(page).getByRole('button', { name: `${label}: Baskı`, exact: true }).click();
const said = (page, text) => page.waitForFunction(wanted => document.querySelector('.plugin-notice')?.textContent === wanted, text);
/** Every look the page has had, frame by frame, since it was loaded or `forget` was called. Before the page's own
 * stylesheet is there nothing is painted, and no colour has a value. */
const looks = page => page.evaluate(() => new Promise(resolve => { window.paintedFrame(() => window.paintedFrame(() => resolve([...new Set(window.__looks.filter(Boolean))]))); }));
const forget = page => page.evaluate(() => { window.__looks = []; });

/** Through the gallery's own link, which is there whatever is installed. */
async function toTheTab(page) {
  await openGallery(page);
  await page.locator('.theme-group a').click();
  await inTheTab(page);
}
async function inTheTab(page) {
  await page.waitForFunction(() => location.hash === '#/system/plugins/themes' && !document.querySelector('dialog[open]'));
  await row(page).waitFor();
  assert.equal(await manager(page).locator('[aria-current="page"]').textContent(), 'Temalar');
  assert.deepEqual([await ground(page), await notices(page)], [NIL, 'default'], 'the store shows the default look');
}
/** Applied from the gallery, which is opened where the page stands. */
async function apply(page, id) {
  await openGallery(page);
  await tryTheme(page, id);
  await page.locator('.theme-apply').click();
  await page.locator('.theme-bar').waitFor({ state: 'hidden' });
}
/** The theme's sheet comes later than the page's own: a page that paints without waiting for it is seen in the default look. */
async function load(page, address = BASE) {
  const late = async route => { await new Promise(resolve => setTimeout(resolve, 300)); return route.fallback(); };
  await page.goto('about:blank');
  await page.route(sheetOf('baski'), late, { times: 1 }); // Only the request that the first paint waits for.
  await page.goto(address);
  await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7 && 'appearanceSynced' in document.documentElement.dataset);
  await page.unroute(sheetOf('baski'), late);
  await page.waitForTimeout(200);
}
/** Umay's question on the overview, with the figure on a desktop. */
async function question(page, desktop) {
  if (desktop) await page.locator('#body-model[data-model-loaded]').waitFor();
  await ask(page);
  await propose(page);
}

async function journey(browser, size) {
  const label = size.join('x'), desktop = size[0] > 900, { page, state, problems } = await open(browser, size);
  const server = state.themes = themeServer({ listed: [projectTheme('baski'), projectTheme('kobalt')] });
  await page.addInitScript(() => {
    window.__looks = [];
    const next = () => {
      const root = document.documentElement; // Not there yet in a frame before the first line of the page has arrived.
      if (root) window.__looks.push(getComputedStyle(root).getPropertyValue('--page').trim());
      window.paintedFrame(next);
    };
    window.paintedFrame(next);
  });

  // Nothing installed: Nil, and what a protected step looks like without any theme.
  await overview(page);
  assert.deepEqual([await theme(page), await ground(page), await sheets(page)], [null, NIL, []]);
  // Another choice is stored too: it has to survive everything below.
  await openGallery(page);
  assert.deepEqual(await cards(page), ['nil']);
  await page.locator('input[name="appearance-logo"][value="dial"]').check();
  await load(page);
  await question(page, desktop);
  const plain = await still(page, `journey-${label}-question-nil`);
  await load(page);
  await toTheTab(page);

  // Installed in the tab, it is in the gallery at once. The try starts from the tab and can be seen.
  await press(page, 'Kur');
  await said(page, 'Baskı kuruldu. Kendiliğinden uygulanmaz.');
  assert.deepEqual([await theme(page), await choice(page)], [null, { logo: 'dial' }]);
  await openGallery(page);
  await page.locator('#appearance-dialog [data-theme-id="baski"]').waitFor();
  assert.deepEqual(await cards(page), ['nil', 'baski']);
  await tryTheme(page, 'baski');
  assert.deepEqual([await ground(page), await notices(page), await page.evaluate(() => location.hash)], [BASKI, 'light', '#/system'], `${label}: the try leaves the plugin manager`);
  await contained(page);
  await page.screenshot({ path: shot(`journey-${label}-try.png`) });
  await page.locator('.theme-apply').click();
  await page.locator('.theme-bar').waitFor({ state: 'hidden' });
  assert.deepEqual([await choice(page), await stored(page)], [{ logo: 'dial', theme: 'baski' }, 'baski']);

  // The next load is in the theme from its first frame.
  await load(page);
  assert.deepEqual([await looks(page), await theme(page), await notices(page)], [[BASKI], 'baski', 'light']);

  // A protected step: the default look with the figure, then the theme again.
  await question(page, desktop);
  assert.deepEqual([await ground(page), await notices(page)], [NIL, 'default']);
  assert.ok(same(await still(page, `journey-${label}-question-baski`), plain, page.viewportSize()), `${label}: Umay asks on the page as it is without a theme, the figure too`);
  await page.locator('.chat-confirmation button').click();
  await grounded(page, BASKI);
  assert.equal(await notices(page), 'light');
  assert.deepEqual(await looks(page), [BASKI, NIL], 'no third look');
  await load(page);

  // Updated in the tab: the page wears the new version without a reload.
  server.listed = [newer(), projectTheme('kobalt')];
  await toTheTab(page);
  await forget(page);
  await press(page, 'Güncelle');
  await said(page, 'Baskı güncellendi.');
  await page.waitForFunction(() => [...document.getElementById('theme-sheet').sheet.cssRules].some(({ cssText }) => cssText.includes('#e3ded2') || cssText.includes('227, 222, 210')));
  assert.deepEqual(await looks(page), [NIL], 'the new sheet is not seen in the store');
  await page.locator('#plugins-back').click();
  await grounded(page, NEWER);
  assert.deepEqual([(await sheets(page)).length, await looks(page)], [1, [NIL, NEWER]], 'nor is the old one afterwards');

  // Removed in the tab: Nil, the choice is gone on the server and here, the logo is not.
  await toTheTab(page);
  await press(page, 'Kaldır');
  await action(page, 'Temayı kaldır: Baskı').click();
  await said(page, 'Baskı kaldırıldı.');
  await page.waitForFunction(() => !('theme' in document.documentElement.dataset) && !JSON.parse(localStorage.getItem('healthos.appearance')).theme);
  await page.locator('#plugins-back').click();
  assert.deepEqual([await ground(page), await notices(page), await sheets(page), await choice(page)], [NIL, 'default', [], { logo: 'dial' }]);
  await openGallery(page);
  await page.locator('#appearance-dialog [data-theme-id="baski"]').waitFor({ state: 'detached' });
  assert.match(await page.locator('#theme-hint').textContent(), /^Etkin tema: Nil/);
  await page.locator('#appearance-close').click();
  await load(page);
  assert.deepEqual([await looks(page), await stored(page)], [[NIL], null]);

  // Applied once more, then the way back at /?theme=nil: Nil from the first frame, the choice stays.
  await toTheTab(page);
  await press(page, 'Kur');
  await said(page, 'Baskı kuruldu. Kendiliğinden uygulanmaz.');
  await apply(page, 'baski');
  await load(page, `${BASE}/?theme=nil`);
  assert.deepEqual([await looks(page), await sheets(page), await choice(page)], [[NIL], [], { logo: 'dial', theme: 'baski' }]);
  await page.locator('#notice .notice-action:not([hidden])').waitFor();
  await load(page);
  assert.deepEqual(await looks(page), [NEWER]);

  // The server lost the theme (a restored state directory): Nil, the choice kept; one install brings it back.
  server.installed.clear();
  await load(page);
  assert.deepEqual([await theme(page), await ground(page), await stored(page)], [null, NIL, 'baski']);
  await toTheTab(page);
  await press(page, 'Kur');
  await page.waitForFunction(() => document.documentElement.dataset.theme === 'baski');
  await page.locator('#plugins-back').click();
  await grounded(page, NEWER);
  await contained(page);
  await close(page, problems);
  console.log(`PASS ${label}: install, try, apply, reload, a step in the default look, update, remove, /?theme=nil, install again`);
}

/** The stored choice of `server`, a stand-in from theme-routes.cjs, kept as the application keeps it for every page that `route` is given. */
function household(server, theme) {
  const home = { selection: { theme }, updated_at: '2031-01-01T00:00:00Z' }, { answer } = server;
  server.answer = (request, own) => {
    const given = answer(request, own);
    if (request.method === 'DELETE' && given.status === 200) delete home.selection.theme;
    return given;
  };
  return { home, route: page => page.route('**/api/settings/appearance', route => {
    if (route.request().method() === 'PUT') home.selection = route.request().postDataJSON();
    return route.fulfill({ json: home });
  }) };
}

/** The tab is left before the server has answered: the page follows the answer all the same. */
async function leftEarly(browser) {
  const { page, state, problems } = await open(browser, [1440, 900]);
  const server = state.themes = themeServer({ listed: [newer()], installed: [projectTheme('baski')] });
  await household(server, 'baski').route(page);
  await overview(page);
  /** Presses in the tab, leaves it while the answer is held back, and lets the answer come. */
  const leaving = async (method, act) => {
    let answer;
    const held = new Promise(resolve => { answer = resolve; }), asked = page.waitForRequest(request => request.method() === method && request.url().endsWith('/api/themes/baski'));
    await page.route('**/api/themes/baski', async route => { await held; await route.fallback(); });
    await toTheTab(page);
    await act();
    await asked;
    await page.locator('#plugins-back').click();
    await page.locator('.plugin-manager').waitFor({ state: 'detached' });
    answer();
  };
  await leaving('PUT', () => press(page, 'Güncelle'));
  await grounded(page, NEWER);
  assert.equal(server.installed.get('baski').version, '1.1.0');
  await leaving('DELETE', async () => { await press(page, 'Kaldır'); await action(page, 'Temayı kaldır: Baskı').click(); });
  await grounded(page, NIL);
  await page.waitForFunction(() => !JSON.parse(localStorage.getItem('healthos.appearance')).theme);
  assert.deepEqual([await theme(page), await sheets(page), server.installed.size], [null, [], 0]);
  await close(page, problems);
  console.log('PASS an update and a removal whose answer comes after the tab was left');
}

/** Removed in one browser, while another still has the theme on its page: what is chosen there does not bring it back. */
async function elsewhere(browser) {
  const server = themeServer({ listed: [projectTheme('baski')], installed: [projectTheme('baski')] });
  const { home, route } = household(server, 'baski');
  const visit = async () => {
    const opened = await open(browser, [1440, 900]);
    opened.state.themes = server;
    await route(opened.page);
    await overview(opened.page);
    await grounded(opened.page, BASKI);
    return opened;
  };
  const here = await visit(), there = await visit();
  await toTheTab(here.page);
  await press(here.page, 'Kaldır');
  await action(here.page, 'Temayı kaldır: Baskı').click();
  await said(here.page, 'Baskı kaldırıldı.');
  await openGallery(there.page);
  const written = there.page.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith('/api/settings/appearance'));
  await there.page.locator('input[name="appearance-logo"][value="dial"]').check();
  await written;
  assert.deepEqual(home.selection, { logo: 'dial' }, 'the logo is saved, the removed theme is not chosen again');
  await press(here.page, 'Kur');
  await said(here.page, 'Baskı kuruldu. Kendiliğinden uygulanmaz.');
  await here.page.waitForTimeout(300);
  assert.deepEqual([await theme(here.page), home.selection], [null, { logo: 'dial' }], 'installed again it waits to be chosen');
  for (const { page, problems } of [here, there]) await close(page, problems);
  console.log('PASS a theme removed in one browser is not chosen again by another');
}

run(async () => {
  // Whole stills are compared: every repaint draws the whole tile (helpers/plain-look.cjs, still).
  const browser = await launch({ args: ['--disable-partial-raster'] });
  try { for (const size of [[1440, 900], [390, 844]]) await journey(browser, size); await leftEarly(browser); await elsewhere(browser); }
  finally { await browser.close(); }
});
