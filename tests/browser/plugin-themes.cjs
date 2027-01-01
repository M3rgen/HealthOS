// Synthetic themes from the stand-in server (frontend/preview/theme-routes.cjs); no registry is asked.
// The store's Themes tab: the list, install, update, remove, an older version, a refused theme with its rule, and the five ways
// there is nothing to choose from. On a desktop and the smallest phone, in Turkish and English, without a theme and
// with a light one chosen; then at every supported size with 200 % text. Nothing scrolls but the tab's own panel.
const assert = require('node:assert/strict');
const { BASE, launch, run, shot } = require('./lib.cjs');
const { pluginPage, manager, close } = require('./helpers/plugin-page.cjs');
const { contained } = require('./helpers/accessibility.cjs');
const { auditText } = require('./helpers/contrast.cjs');
const { INCOMPATIBLE, LIST_REFUSED, RULE, THREE, invented, theme } = require('../../frontend/preview/theme-routes.cjs');
const { sizes } = require('./viewport-floors.json');

const WORDS = {
  tr: { tab: 'Temalar', about: 'Tema yalnızca arayüzün görünümünü değiştirir, kod çalıştırmaz.', install: 'Kur', update: 'Güncelle', remove: 'Kaldır',
    keep: 'Vazgeç', confirm: 'Temayı kaldır', older: 'Kurulu sürüm daha yeni. Listedeki eski sürüm kurulsun mu?', downgrade: 'Eski sürümü kur',
    limit: 'En çok 64 tema kurulabilir. Önce birini kaldırın.', late: 'İstek sunucuya zamanında ulaşmadı. Yeniden deneyin.', often: 'Çok sık denendi. Biraz sonra yeniden deneyin.',
    origin: 'Sunucu isteğin bu sayfadan geldiğini doğrulayamadı. HealthOS’u kendi adresinden açın.', locked: 'Bu kurulumda oturum açma ayarlı değil. Temalar bu sayfadan yönetilemez.', again: 'Yeniden denetle', installed: 'kuruldu. Kendiliğinden uygulanmaz.', updated: 'güncellendi.', removed: 'kaldırıldı.', current: 'Kurulu · ', version: 'Sürüm ', news: 'Yenilikler: ',
    one: '1 sorun', three: '3 sorun', refused: 'HealthOS’un denetimi bu temayı reddetti. Tema yapımcısının düzeltmesi gerekir.',
    faults: ['Kural 15 · display · satır 12Tema yalnızca izin verilen görünüm özelliklerini değiştirebilir.', 'Kural 20 · border-radius · satır 18Her değer izin verilen biçimde ve sınırlar içinde olmalı.Tema yapımcısına not: ', 'Kural 99 · satır 31'],
    unsuited: 'Bu HealthOS sürümüne uygun değil.', changed: 'Tema bu arada değişti. Yeniden denetleyip kurun.',
    empty: 'Listede tema yok.', off: 'Kayıt deposu kapalı.', unreachable: 'Tema listesine ulaşılamadı.', list: 'HealthOS’un denetimi bu tema listesini reddetti. Listeyi yayımlayanın düzeltmesi gerekir.', listRule: 'Kural 1 · alan sha256',
    warning: /sağlık verilerine|İzinler/ },
  en: { tab: 'Themes', about: 'A theme changes how the interface looks. It runs no code.', install: 'Install', update: 'Update', remove: 'Remove',
    keep: 'Cancel', confirm: 'Remove theme', older: 'The installed version is newer. Install the older version from the list?', downgrade: 'Install older version',
    limit: 'At most 64 themes can be installed. Remove one first.', late: 'The request did not reach the server in time. Try again.', often: 'Too many requests. Try again in a moment.',
    origin: 'The server could not confirm that the request came from this page. Open HealthOS at its own address.', locked: 'No sign-in is configured on this installation. Themes cannot be managed on this page.', again: 'Check again', installed: 'installed. It is not applied by itself.', updated: 'updated.', removed: 'removed.', current: 'Installed · ', version: 'Version ', news: 'What is new: ',
    one: '1 problem', three: '3 problems', refused: 'HealthOS’s checks refused this theme. Its author has to fix it.',
    faults: ['Rule 15 · display · line 12Only the listed properties are set.', 'Rule 20 · border-radius · line 18A value has the form and stays within the limits of its property.Note for the theme’s author: ', 'Rule 99 · line 31'],
    unsuited: 'Not made for this version of HealthOS.', changed: 'The theme has changed in the meantime. Check again, then install it.',
    empty: 'The list has no themes.', off: 'Registry is off.', unreachable: 'The theme list could not be reached.', list: 'HealthOS’s checks refused this theme list. Its publisher has to fix it.', listRule: 'Rule 1 · field sha256',
    warning: /health data|Permissions/ },
};
const COMMANDS = ['add - < themes.json', 'list', 'remove ID'].map(words => `docker compose exec -T app healthos theme ${words}`);

const rows = page => manager(page).locator('.theme-card');
const row = (page, name) => rows(page).filter({ has: page.getByRole('heading', { name, exact: true }) });
const press = (page, label, name) => row(page, name).getByRole('button', { name: `${label}: ${name}`, exact: true });
const buttons = async (page, name) => row(page, name).getByRole('button').allTextContents();
const said = (page, text) => page.waitForFunction(wanted => document.querySelector('.plugin-notice').textContent === wanted, text);
const names = page => rows(page).getByRole('heading').allTextContents();

async function open(browser, { width, height, language, look, enlarged }) {
  const opened = await pluginPage(browser, { width, height, en: language === 'en', enlarged });
  if (look) {
    await opened.page.route('**/api/settings/appearance', route => route.fulfill({ json: { selection: { theme: look }, updated_at: null } }));
    await opened.page.addInitScript(id => localStorage.setItem('healthos.appearance', JSON.stringify({ theme: id })), look);
  }
  await opened.page.goto(BASE + '/#/system/plugins');
  await openTab(opened.page, WORDS[language]);
  // The plugin manager always shows the default look (src/plain-look.js); the chosen theme waits behind it.
  if (look) assert.deepEqual(await opened.page.evaluate(() => [document.documentElement.dataset.theme, getComputedStyle(document.documentElement).colorScheme]), [look, 'dark']);
  return opened;
}
async function openTab(page, words) {
  await manager(page).getByRole('button', { name: words.tab, exact: true }).click();
  await loaded(page);
  assert.equal(await manager(page).locator('[aria-current="page"]').textContent(), words.tab);
}
const loaded = page => page.waitForFunction(() => document.querySelector('.plugin-scroll > .theme-grid') && !document.querySelector('.plugin-notice').textContent);

/**
 * What is in view before anything is scrolled. `fits` below only proves that each control can be reached, which was
 * also true while the list stood in a strip of 138 px with a quarter of the phone empty under it.
 * The panel ends where the window does, at least one card has begun, the chosen tab is on screen, and `whole`
 * cards are in full view with their buttons.
 */
async function atRest(page, label, { whole, height }) {
  const seen = await manager(page).evaluate(el => {
    const panel = el.querySelector('.plugin-scroll'), r = panel.getBoundingClientRect(), outer = el.getBoundingClientRect();
    const top = Math.max(r.top, outer.top), bottom = Math.min(r.bottom, outer.bottom);
    const inside = node => { const b = node.getBoundingClientRect(); return b.top >= top - 1 && b.bottom <= bottom + 1; };
    // Umay's launcher floats over the page's corner: at rest it stands clear of the first row.
    const umay = document.getElementById('assistant-open').getBoundingClientRect(), cards = [...panel.querySelectorAll('.theme-card')].map(card => card.getBoundingClientRect());
    const covered = cards.filter(b => b.top < cards[0].top + 2 && b.right > umay.left && b.bottom > umay.top).length;
    const tab = el.querySelector('[aria-current="page"]').getBoundingClientRect();
    return { covered, tab: tab.left >= outer.left - 1 && tab.right <= outer.right + 1, begun: [...panel.querySelectorAll('.theme-card')].filter(card => card.getBoundingClientRect().top <= bottom - 24).length, empty: Math.round(innerHeight - outer.bottom), height: Math.round(bottom - top),
      whole: [...panel.querySelectorAll('.theme-card')].filter(card => inside(card) && [...card.querySelectorAll('button')].every(inside)).length };
  });
  assert.ok(seen.tab, `${label}: the chosen tab is on screen`);
  if (whole) assert.equal(seen.covered, 0, `${label}: the launcher lies over the first row`);
  assert.ok(seen.begun > 0, `${label}: no theme in view`);
  assert.ok(seen.empty <= 32, `${label}: ${seen.empty} px of the window are empty under the panel`);
  assert.ok(seen.height >= height, `${label}: the list has ${seen.height} px, at least ${height} wanted`);
  assert.ok(seen.whole >= whole, `${label}: ${seen.whole} whole themes in view, at least ${whole} wanted`);
  return seen;
}
/** Everything the tab shows fits its own panel, and its last control can be reached and is not covered. */
async function fits(page, label) {
  await contained(page);
  const state = await manager(page).evaluate(el => {
    const panel = el.querySelector('.plugin-scroll'), last = [...panel.querySelectorAll('button, code')].at(-1);
    const start = [el.scrollTop, panel.scrollTop];
    last.scrollIntoView({ block: 'center' });
    const r = last.getBoundingClientRect(), hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    // Scrolled to its end, Umay's launcher is clear of the last control, over its whole width.
    el.scrollTop = el.scrollHeight; panel.scrollTop = panel.scrollHeight;
    const end = last.getBoundingClientRect(), umay = document.getElementById('assistant-open').getBoundingClientRect();
    const result = { under: end.right > umay.left && end.bottom > umay.top, wide: panel.scrollWidth - panel.clientWidth, reached: last.contains(hit),
      cut: [...panel.querySelectorAll('p, strong, small, button, code, summary')].filter(node => node.scrollWidth > node.clientWidth + 1).map(node => node.textContent) };
    [el.scrollTop, panel.scrollTop] = start;
    return result;
  });
  assert.deepEqual(state, { under: false, wide: 0, reached: true, cut: [] }, label);
}

async function journey(browser, options) {
  const { width, height, language, look } = options, words = WORDS[language], other = language === 'tr' ? 0 : 1;
  const name = id => theme(id).name[language], label = `${width}x${height} ${language} ${look ?? 'nil'}`;
  const { page, state, problems } = await open(browser, options), server = state.themes;
  /** Audits a state and takes its still, on a phone with the row it is about in view. */
  const settled = async (step, about, text = 4) => {
    await fits(page, `${label} ${step}`);
    await auditText(page, `${label} ${step}`, { minimumSamples: text });
    if (about) await row(page, name(about)).evaluate(el => el.scrollIntoView({ block: 'start' }));
    await page.screenshot({ path: shot(`themes-${step}-${width}x${height}-${language}-${look ?? 'nil'}.png`) });
  };
  const again = async () => { await manager(page).getByRole('button', { name: words.again, exact: true }).click(); await loaded(page); };

  // The list: names, the one-line style, three swatches and the version, with no warning and no permissions.
  assert.deepEqual(await names(page), ['deniz', 'kagit', 'orman', 'constructor'].map(name));
  const panel = await manager(page).locator('.plugin-scroll').textContent();
  assert.ok(panel.startsWith(words.about), 'with nothing wrong, what a theme is comes first');
  assert.doesNotMatch(panel, words.warning);
  assert.equal(await manager(page).locator('.plugin-warning, .plugin-guarded').count(), 0);
  assert.match(await row(page, name('deniz')).textContent(), new RegExp(`${theme('deniz').style[language]}${words.version}1\\.0\\.0`));
  assert.deepEqual(await row(page, name('deniz')).locator('.theme-sample').evaluate(el => [getComputedStyle(el).backgroundColor, ...getComputedStyle(el).backgroundImage.match(/rgb\([^)]*\)/g).filter((colour, i, all) => all.indexOf(colour) === i)]),
    ['rgb(12, 32, 48)', 'rgb(127, 200, 232)', 'rgb(232, 200, 127)']);
  await atRest(page, `${label} list`, width > 900 ? { whole: 4, height: 500 } : { whole: 1, height: 270 });
  await settled('list');

  await press(page, words.install, name('deniz')).click();
  await said(page, `${name('deniz')} ${words.installed}`);
  assert.deepEqual(server.requests.filter(({ method }) => method === 'PUT').map(({ path, body }) => [path, body]), [['/api/themes/deniz', { sha256: theme('deniz').sha256 }]]);
  assert.deepEqual(await buttons(page, name('deniz')), [words.remove]);
  assert.ok(await press(page, words.remove, name('deniz')).evaluate(el => el === document.activeElement), 'the focus stays in the row');
  await settled('installed', 'deniz');

  assert.match(await row(page, name('kagit')).textContent(), new RegExp(`${words.current}1\\.0\\.0 → 1\\.1\\.0${words.news}`));
  assert.deepEqual(await buttons(page, name('kagit')), [words.update, words.remove]);
  await press(page, words.update, name('kagit')).click();
  await said(page, `${name('kagit')} ${words.updated}`);
  assert.equal(server.installed.get('kagit').version, '1.1.0');
  assert.ok((await row(page, name('kagit')).textContent()).includes(`${words.current}1.1.0`));
  assert.deepEqual(await buttons(page, name('kagit')), [words.remove]);
  await settled('updated', 'kagit');

  await press(page, words.remove, name('deniz')).click();
  assert.ok(await press(page, words.keep, name('deniz')).evaluate(el => el === document.activeElement), 'a second Enter does not remove');
  await settled('remove', 'deniz');
  await press(page, words.keep, name('deniz')).click();
  assert.equal(server.installed.get('deniz').version, '1.0.0');
  await press(page, words.remove, name('deniz')).click();
  await press(page, words.confirm, name('deniz')).click();
  await said(page, `${name('deniz')} ${words.removed}`);
  assert.deepEqual([...server.installed.values()].map(({ id, version }) => [id, version]), [['kagit', '1.1.0']]);
  assert.deepEqual(await buttons(page, name('deniz')), [words.install]);
  await settled('removed', 'deniz');

  // The list offers an older version than the installed one: asked first, then repeated with `downgrade`.
  server.installed.set('orman', invented('orman', '2.0.0'));
  await again();
  assert.ok((await row(page, name('orman')).textContent()).includes(`${words.current}2.0.0${words.version}1.0.0`));
  await press(page, words.install, name('orman')).click();
  await row(page, name('orman')).getByText(words.older, { exact: true }).waitFor();
  assert.equal(server.installed.get('orman').version, '2.0.0');
  assert.ok(await press(page, words.keep, name('orman')).evaluate(el => el === document.activeElement));
  await settled('older', 'orman');
  await press(page, words.downgrade, name('orman')).click();
  await said(page, `${name('orman')} ${words.updated}`);
  assert.deepEqual(server.requests.filter(({ method }) => method === 'PUT').slice(-2).map(({ body }) => body),
    [{ sha256: theme('orman').sha256 }, { sha256: theme('orman').sha256, downgrade: true }]);
  assert.equal(server.installed.get('orman').version, '1.0.0');
  server.installed.delete('orman');

  // Any id of the pattern is an ordinary theme.
  await press(page, words.install, name('constructor')).click();
  await said(page, `${name('constructor')} ${words.installed}`);
  server.installed.delete('constructor');

  // Refused when it is installed, when it is listed, and because this HealthOS is not meant.
  for (const [code, sentence] of [['theme_changed', words.changed], ['theme_limit', words.limit], ['theme_body_timeout', words.late], ['theme_list_busy', words.often], ['plugin_same_origin_required', words.origin], ['A same-origin job request is required', words.origin]]) {
    server.installError = code;
    await press(page, words.install, name('deniz')).click();
    await said(page, sentence);
    assert.deepEqual(await buttons(page, name('deniz')), [words.install], `${label}: ${code} leaves the row as it was`);
  }
  server.installError = RULE;
  await press(page, words.install, name('deniz')).click();
  await said(page, words.refused);
  assert.ok((await row(page, name('deniz')).textContent()).includes(`${words.refused}${words.one}${words.faults[0]}`));
  assert.deepEqual(await buttons(page, name('deniz')), []);
  server.installError = null;
  server.problems = new Map([['deniz', THREE], ['constructor', INCOMPATIBLE]]);
  await again();
  // One sentence for whoever installs a theme; the three problems open by keyboard, each in the page's language.
  const refusal = row(page, name('deniz')), summary = refusal.locator('summary');
  assert.equal(await refusal.locator('.plugin-warning').textContent(), words.refused);
  assert.equal(await summary.textContent(), words.three);
  assert.equal(await refusal.locator('li').first().isVisible(), false, 'closed at first');
  await settled('refused', 'deniz');
  await summary.focus();
  await page.keyboard.press('Enter');
  assert.deepEqual(await refusal.locator('li').allTextContents(), [words.faults[0], words.faults[1] + THREE.refusals[1].allowed, words.faults[2] + THREE.refusals[2].message]);
  assert.ok(await refusal.locator('li').last().isVisible());
  assert.deepEqual(await refusal.locator('[lang="en"]').allTextContents(), [THREE.refusals[1].allowed, THREE.refusals[2].message], "only the author's note and an unknown rule are the server's English words");
  assert.match(await row(page, name('constructor')).textContent(), new RegExp(`${words.unsuited.replace('.', '\\.')}HealthOS ≥ 0\\.3\\.1\\.1, < 0\\.4\\.0`));
  assert.deepEqual([await buttons(page, name('constructor')), await buttons(page, name('orman'))], [[], [words.install]]);
  await settled('refused-open', 'deniz');

  // Nothing on the list; the theme installed earlier is still shown and can go.
  server.problems = new Map(); server.listed = [];
  const nothing = async (step, ...texts) => {
    for (const text of texts) assert.equal(await manager(page).locator('.plugin-scroll > *').filter({ hasText: text }).count(), 1, `${label} ${step}: ${text}`);
    assert.deepEqual(await manager(page).locator('code').allTextContents(), step === 'no-login' ? COMMANDS : COMMANDS.slice(0, 1));
    await settled(step);
  };
  await again();
  assert.deepEqual([await names(page), await buttons(page, name('kagit'))], [[name('kagit')], [words.remove]]);
  await nothing('empty', words.empty);
  server.storeError = 'registry_unavailable';
  await again();
  await nothing('unreachable', words.unreachable);
  server.storeError = LIST_REFUSED;
  await again();
  await nothing('list-refused', words.list, words.one);
  await manager(page).locator('summary').click();
  assert.ok((await manager(page).locator('.plugin-scroll > details li').textContent()).startsWith(words.listRule));
  server.storeError = null; server.login = false;
  await again();
  assert.deepEqual([await names(page), await manager(page).locator('.plugin-scroll button').count()], [[name('kagit')], 0], 'without a login nothing here can be pressed');
  await nothing('no-login', words.locked);
  server.login = true; server.storeError = 'registry_off';
  await openTab(page, words);
  assert.equal(await manager(page).getByRole('button', { name: words.again, exact: true }).count(), 0, 'asking again cannot help while the registry is off');
  await nothing('off', words.off);
  await press(page, words.remove, name('kagit')).click();
  await press(page, words.confirm, name('kagit')).click();
  await said(page, `${name('kagit')} ${words.removed}`);
  assert.equal(await rows(page).count(), 0);

  // Nothing of the other language, and no request but the theme routes and the store's own.
  const text = await manager(page).textContent();
  for (const [key, value] of Object.entries(WORDS[other ? 'tr' : 'en'])) if (typeof value === 'string' && value.length > 12) assert.ok(!text.includes(value), `${label}: ${key} in the other language`);
  await close(page, problems);
  console.log(`PASS ${label}: list, install, update, remove, older, refused, empty, unreachable, list refused, no login and off`);
}

/** The resting view at every supported size: what must be in view follows from the height. */
async function resting(browser, width, height, language) {
  const { page, problems } = await open(browser, { width, height, language });
  const seen = await atRest(page, `${width}x${height}`, { whole: height >= 568 ? Math.min(4, Math.floor(width / 260)) : 0, height: height >= 568 ? 270 : 60 });
  if (width <= 390 || height <= 420) await page.screenshot({ path: shot(`themes-rest-${width}x${height}-${language}.png`) });
  await fits(page, `${width}x${height} list`);
  await close(page, problems);
  console.log(`PASS ${width}x${height} ${language}: at rest the list has ${seen.height} px and shows ${seen.whole} whole of ${seen.begun} begun themes`);
}
/** The same tab at every supported size with a 200 % browser font. */
async function enlarged(browser, width, height, language) {
  const words = WORDS[language], { page, state, problems } = await open(browser, { width, height, language, enlarged: true });
  assert.equal(await page.locator('html').evaluate(el => getComputedStyle(el).fontSize), '32px');
  const seen = await atRest(page, `${width}x${height} 200 % list`, { whole: 0, height: 0 });
  await fits(page, `${width}x${height} 200 % list`);
  if (width <= 390) await page.screenshot({ path: shot(`themes-200-${width}x${height}-${language}.png`) });
  const last = manager(page).locator('.theme-card button').last();
  await last.focus();
  assert.ok(await last.evaluate(el => {
    const r = el.getBoundingClientRect();
    return el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
  }), `${width}x${height}: the last row's button is on screen with the focus`);
  state.themes.storeError = 'registry_off';
  await openTab(page, words);
  await fits(page, `${width}x${height} 200 % off`);
  await close(page, problems);
  console.log(`PASS ${width}x${height} ${language} at 200 %: the list has ${seen.height} px, all of it can be reached`);
}

run(async () => {
  const browser = await launch();
  try {
    for (const [width, height] of [[1440, 900], [320, 568]]) for (const language of ['tr', 'en']) for (const look of [undefined, 'baski'])
      await journey(browser, { width, height, language, look });
    const all = [...new Set([...sizes.map(([width, height]) => `${width}x${height}`), '320x568', '320x700'])];
    for (const [i, size] of all.entries()) await resting(browser, ...size.split('x').map(Number), i % 2 ? 'en' : 'tr');
    for (const [i, size] of all.entries()) await enlarged(browser, ...size.split('x').map(Number), i % 2 ? 'en' : 'tr');
  } finally { await browser.close(); }
});
