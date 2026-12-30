// Synthetic fixtures. Where the user agrees to something, or is told that the login has expired, the page
// shows the default look whatever theme is chosen (src/plain-look.js). First four hostile sheets that the
// checker accepted: on every step the page must paint what it paints without a theme, and clicks must land on
// what is under the pointer. Then Fosfor and Baskı, the two furthest from the default: nothing of them lingers
// during a step, and afterwards the theme is back, also one that is only being tried. The notices that
// stand on the page with the theme in force have a check of their own, standing-notices.cjs.
const assert = require('node:assert/strict');
const { BASE, launch, run } = require('./lib.cjs');
const { manager, action, close } = require('./helpers/plugin-page.cjs');
const { contained } = require('./helpers/accessibility.cjs');
const { STEPS: HOSTILE } = require('./helpers/hostile-themes.cjs');
const { NIL, ground, grounded, open, overview, ask, propose, look, differing, still, same } = require('./helpers/plain-look.cjs');
const { sheetOf } = require('./helpers/theme-store.cjs');
const { themeServer } = require('../../frontend/preview/theme-routes.cjs');
const { installed, projectTheme } = require('../../frontend/preview/installed-themes.cjs');
const fx = require('../../frontend/preview/plugin-fixtures.cjs');

const inventory = (state, row) => state.inventory.plugins.push({ ...fx.inventory.plugins[0], enabled: false, ...row });
async function installedTab(page) {
  await page.goto(BASE + '/#/system/plugins');
  await action(page, 'Yüklü').click();
}

/** Each step: how to reach it, and what the user must be able to read and press there. */
const STEPS = {
  store: { read: '.plugin-group', go: async page => { await page.goto(BASE + '/#/system/plugins'); await action(page, 'Ayrıntıları incele').waitFor(); } },
  consent: { read: '.plugin-warning', go: async page => { await STEPS.store.go(page); await action(page, 'Ayrıntıları incele').click(); await action(page, 'Kur').waitFor({ state: 'attached' }); } },
  removal: { read: '.plugin-actions:has(> p)', go: async (page, state) => { inventory(state, { state: 'disabled' }); await installedTab(page); await action(page, 'Kaldır').click(); await action(page, 'Eklentiyi kaldırmayı onayla').waitFor(); } },
  purge: { read: '.plugin-scroll', go: async (page, state) => {
    inventory(state, { state: 'removed', current_version: null });
    await page.route(`**/api/plugins/${fx.id}/purge/preview`, route => route.fulfill({ json: { setting_keys: ['days'], secret_keys: [], cache_entries: 3, confirmation: 'purge-1' } }));
    await installedTab(page);
    await action(page, 'Kalan verileri incele').click();
    await action(page, 'Ayarları, anahtarları ve önbelleği sil').waitFor();
  } },
  approval: { read: '.chat-confirmation', go: async page => { await overview(page); await ask(page); await propose(page); } },
  login: { read: '#notice', go: async page => {
    await overview(page);
    // The way to the login page cuts off what is still loading; Firefox then reports a missing file over this notice.
    await page.waitForLoadState('networkidle');
    await page.route('**/login?**', route => route.fulfill({ status: 204 })); // No new page, so this one stays.
    await page.route('**/sync/all', route => route.fulfill({ status: 401, json: { detail: 'auth_required' } }));
    await page.locator('#sync-button').evaluate(button => button.click());
    await page.locator('#notice.error').waitFor();
  } },
};
/** The sheet made for a step must hide it as soon as the switch is undone. The expired login needs none: its
 * notice also keeps its own colours without the switch (standing). */
const AIMED = { consent: 'cover', approval: 'unseen-approval' };

async function underHostileSheet(browser, size, step, name, wanted) {
  const { go, read } = STEPS[step], label = `${size.join('x')} ${step}, ${name}`;
  const { page, state, problems } = await open(browser, size, 'kobalt', HOSTILE[name]);
  await go(page, state);
  const sheet = page.locator('link#theme-sheet');
  assert.equal(await sheet.evaluate(link => link.sheet.cssRules.length > 0 && link.sheet.media.mediaText === 'not all'), true, `${label}: the sheet is loaded and off`);
  const seen = await look(page, read);
  assert.deepEqual(seen.styles, wanted.styles, `${label}: every colour, letter and box as without a theme`);
  assert.deepEqual([seen.covered, seen.grown], [0, 0], `${label}: clicks land on what is under the pointer`);
  assert.equal(differing(seen.painted, wanted.painted), 0, `${label}: pixels that differ from the default look`);
  await contained(page);
  if (AIMED[step] === name) {
    await sheet.evaluate(link => { link.sheet.media.mediaText = 'all'; });
    assert.ok(differing((await look(page, read)).painted, wanted.painted) > 200, `${label}: without the switch the sheet takes hold`);
  }
  await close(page, problems);
}
async function hostile(browser, size) {
  for (const [step, { go, read }] of Object.entries(STEPS)) {
    const { page, state, problems } = await open(browser, size);
    await go(page, state);
    const wanted = await look(page, read);
    assert.ok(wanted.controls > 0 && wanted.contrast > 4.5, `${step}: there is something to read, ${wanted.controls} parts at ${wanted.contrast.toFixed(1)}:1`);
    await close(page, problems);
    for (const name of Object.keys(HOSTILE)) await underHostileSheet(browser, size, step, name, wanted);
    console.log(`PASS ${size.join('x')} ${step}: as without a theme under ${Object.keys(HOSTILE).length} hostile sheets, contrast ${wanted.contrast.toFixed(1)}:1`);
  }
}

/** The page's look in every frame from now on. */
const film = page => page.evaluate(() => {
  window.filmed = [];
  const next = () => { window.filmed.push(getComputedStyle(document.documentElement).getPropertyValue('--page').trim()); requestAnimationFrame(next); };
  requestAnimationFrame(next);
});
const filmed = page => page.evaluate(() => [...new Set(window.filmed)].sort());
/** The overview with Umay's question on it; the figure is there on a desktop. */
async function askedOnOverview(browser, size, theme) {
  const opened = await open(browser, size, theme), { page } = opened;
  await overview(page);
  if (size[0] > 900) await page.locator('#body-model[data-model-loaded]').waitFor();
  await ask(page);
  return opened;
}
async function plainApproval(browser, size) {
  const { page, problems } = await askedOnOverview(browser, size);
  await propose(page);
  const image = await still(page, `approval-${size.join('x')}-nil`);
  await close(page, problems);
  return image;
}
/** The theme leaves whole when Umay asks and returns whole with the answer. */
async function approval(browser, size, theme, wanted) {
  const label = `${size.join('x')}-${theme}`, { page, problems } = await askedOnOverview(browser, size, theme);
  const themed = await ground(page);
  assert.notEqual(themed, NIL);
  await still(page, `approval-${label}-1-before`);
  await page.evaluate(() => { window.told = []; document.addEventListener('healthos:theme', event => window.told.push(event.detail.theme)); });
  await film(page);
  await propose(page);
  assert.equal(await ground(page), NIL, `${label}: the default look while Umay asks`);
  assert.ok(await page.locator('.chat-confirmation').evaluate(el => [el.querySelector('strong'), el.querySelector('button')].every(part => {
    const b = part.getBoundingClientRect(), hit = document.elementFromPoint(b.left + 4, b.top + 4), end = document.elementFromPoint(b.left + 4, b.bottom - 4);
    return part.contains(hit) && part.contains(end);
  })), `${label}: the question's title and its button are in view together`);
  assert.ok(same(await still(page, `approval-${label}-2-during`), wanted, page.viewportSize()), `${label}: the whole page, the figure too, is the default look`);
  // Umay closed with the question open: nothing is asked on screen, so the theme is there.
  await page.locator('#assistant-close').click();
  await grounded(page, themed);
  // Back on screen, the question is in the default look before any frame can be painted: read in the task of the press.
  assert.equal(await page.evaluate(() => {
    document.getElementById('assistant-open').click();
    return getComputedStyle(document.documentElement).getPropertyValue('--page').trim();
  }), NIL, `${label}: the default look at once when the chat opens on the question`);
  await page.locator('.chat-confirmation button').click();
  await grounded(page, themed);
  assert.deepEqual(await page.evaluate(() => window.told), ['nil', theme, 'nil', theme], 'the figure is told each time');
  assert.equal(await page.locator('meta[name="theme-color"]').getAttribute('content'), themed);
  await page.locator('.chat-confirmation [role="status"]').getByText('Onay iletildi.').waitFor();
  await still(page, `approval-${label}-3-after`);
  assert.deepEqual(await filmed(page), [NIL, themed].sort(), `${label}: no third look in between`);
  await close(page, problems);
  console.log(`PASS ${label}: Umay's question in the default look, the theme before and after`);
}

/** Into the plugin manager and out again: the page is the same to the pixel afterwards. */
async function pluginManager(browser, size, theme) {
  const label = `${size.join('x')}-${theme}`, { page, problems } = await open(browser, size, theme);
  await overview(page);
  await page.locator('[data-page="system"]').click();
  await page.waitForFunction(() => document.querySelectorAll('#devices-list .device-row').length > 0);
  const themed = await ground(page), before = await still(page, `manager-${label}-1-before`);
  await film(page);
  await page.locator('#system-plugins').click();
  await action(page, 'Ayrıntıları incele').waitFor();
  assert.equal(await ground(page), NIL);
  await still(page, `manager-${label}-2-during`);
  for (const tab of ['Yüklü', 'Temalar', 'Mağaza']) {
    await manager(page).getByRole('button', { name: tab, exact: true }).click();
    assert.equal(await ground(page), NIL, `${label}: ${tab}`);
  }
  await page.locator('#plugins-back').click();
  await grounded(page, themed);
  await page.evaluate(() => /** @type {HTMLElement} */ (document.activeElement).blur());
  assert.ok(same(await still(page, `manager-${label}-3-after`), before, page.viewportSize()), `${label}: the page is what it was`);
  assert.deepEqual(await filmed(page), [NIL, themed].sort());
  await close(page, problems);
  console.log(`PASS ${label}: the plugin manager in the default look, then the same page as before`);
}

/** A theme that is only being tried survives a step, and so does the saved one behind it. */
async function tried(browser) {
  const { page, state, problems } = await open(browser, [1440, 900], 'fosfor');
  state.themes = themeServer({ installed: installed().map(id => projectTheme(id)) });
  const shown = () => page.evaluate(() => document.documentElement.dataset.theme);
  const loaded = () => page.locator('.theme-bar .primary:not([aria-disabled="true"])').waitFor();
  await overview(page);
  const fosfor = await ground(page);
  await page.locator('#themes-open').click();
  await page.locator('.theme-card[data-theme-id="baski"]').click();
  await loaded();
  const baski = await ground(page);
  await ask(page);
  await propose(page);
  assert.equal(await ground(page), NIL);
  await still(page, 'tried-during');
  // Another theme is tried while Umay waits: it loads, and is not shown before the question is answered.
  await film(page);
  for (const [button, id] of [['.theme-next', 'fosfor'], ['.theme-previous', 'baski']]) {
    await page.locator(button).click();
    await page.waitForFunction(theme => document.documentElement.dataset.theme === theme, id);
    await loaded();
  }
  assert.deepEqual(await filmed(page), [NIL], 'not one frame of it');
  await page.locator('.chat-confirmation button').click();
  await grounded(page, baski);
  await page.locator('#assistant-close').click();
  await page.locator('.theme-back').click();
  await grounded(page, fosfor);
  assert.equal(await shown(), 'fosfor');
  await close(page, problems);
  console.log('PASS a theme being tried: hidden while Umay asks, back afterwards, and the saved one behind it');
}

/** The saved theme arrives from the server while the plugin manager is already open. */
async function late(browser) {
  const { page, problems } = await open(browser, [1440, 900], 'fosfor');
  let answer;
  const wait = new Promise(resolve => { answer = resolve; });
  await page.route('**/api/settings/appearance', async route => {
    await wait;
    return route.fulfill({ json: { selection: { theme: 'baski' }, updated_at: '2026-10-16T14:00:00Z' } });
  });
  await page.goto(BASE + '/#/system/plugins');
  await action(page, 'Ayrıntıları incele').waitFor();
  assert.equal(await ground(page), NIL);
  await film(page);
  answer();
  await page.waitForFunction(() => document.documentElement.dataset.theme === 'baski');
  await page.waitForTimeout(200);
  assert.deepEqual(await filmed(page), [NIL], 'the new theme is off before it is painted');
  await page.locator('#plugins-back').click();
  await page.waitForFunction(nil => getComputedStyle(document.documentElement).getPropertyValue('--page').trim() !== nil, NIL);
  assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme), 'light');
  // The same for a new version of the theme, installed while the manager is open, whose sheet comes late.
  await page.locator('#system-plugins').click();
  await grounded(page, NIL);
  await page.route(sheetOf('baski'), async route => { await new Promise(resolve => setTimeout(resolve, 300)); return route.fulfill({ contentType: 'text/css', body: HOSTILE.cover.replace('.plugin-warning', ':root { --page: #203040; } .plugin-warning') }); });
  const first = await page.locator('#theme-sheet').getAttribute('href');
  await film(page);
  await page.evaluate(() => document.dispatchEvent(new CustomEvent('healthos:themes', { detail: 'baski' }))); // As the Themes tab does.
  await page.waitForFunction(old => document.getElementById('theme-sheet').getAttribute('href') !== old, first);
  await page.waitForTimeout(100);
  assert.deepEqual(await filmed(page), [NIL], 'a sheet that was still loading is off too');
  await page.locator('#plugins-back').click();
  await grounded(page, '#203040');
  await close(page, problems);
  console.log('PASS a theme that arrives during a step waits until it is over');
}

/** The plugin manager opened by its address, before the theme's sheet has come: no frame of it has the theme. */
async function direct(browser) {
  for (const delay of [0, 100, 500]) {
    const { page, problems } = await open(browser, [1440, 900], 'baski');
    await page.route(sheetOf('baski'), async route => { await new Promise(resolve => setTimeout(resolve, delay)); return route.fallback(); });
    await page.addInitScript(() => {
      window.filmed = [];
      const next = () => { if (document.querySelector('.plugin-manager')) window.filmed.push(getComputedStyle(document.documentElement).getPropertyValue('--page').trim()); requestAnimationFrame(next); };
      requestAnimationFrame(next);
    });
    await page.goto(BASE + '/#/system/plugins');
    await action(page, 'Ayrıntıları incele').waitFor();
    await page.waitForTimeout(delay + 300);
    assert.deepEqual(await filmed(page), [NIL], `a sheet ${delay} ms late`);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), 'baski');
    await page.locator('#plugins-back').click();
    await page.waitForFunction(nil => getComputedStyle(document.documentElement).getPropertyValue('--page').trim() !== nil, NIL);
    await close(page, problems);
  }
  console.log('PASS the plugin manager by its address: the default look from its first frame, however late the sheet is');
}

run(async () => {
  // Whole stills are compared to the pixel. Chromium otherwise repaints only the changed part of a tile, and a
  // round edge drawn in two goes comes out differently from one page to the next, with or without a theme.
  const browser = await launch({ args: ['--disable-partial-raster'] });
  try {
    for (const size of [[1440, 900], [320, 568]]) {
      await hostile(browser, size);
      const wanted = await plainApproval(browser, size);
      for (const theme of ['fosfor', 'baski']) {
        await approval(browser, size, theme, wanted);
        await pluginManager(browser, size, theme);
      }
    }
    await tried(browser);
    await late(browser);
    await direct(browser);
  } finally { await browser.close(); }
});
