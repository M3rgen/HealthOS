// Synthetic fixtures. Four warnings stand on the page while a theme is in force: that no login is set, that the
// data is a sample, what Umay sends to OpenAI, and an error, which stays until it is closed. Under a theme each
// carries a dark or a light pair of ground and text of its own (src/styles/accessibility.css). The page says which
// (<html data-notices>, src/theme-ids.js), by the scheme the sheet declares. Five hostile sheets try to hide them,
// each declared dark and declared light, whatever its colours are. Without a theme nothing applies.
const assert = require('node:assert/strict');
const { launch, run } = require('./lib.cjs');
const { close } = require('./helpers/plugin-page.cjs');
const { contained } = require('./helpers/accessibility.cjs');
const { STANDING } = require('./helpers/hostile-themes.cjs');
const { NIL, ground, open, overview, look, still } = require('./helpers/plain-look.cjs');
const all = require('../../frontend/preview/fixtures.cjs');

/** The standing notices: how each comes on screen. */
const NOTICES = {
  'login off': { read: '#login-disabled-warning', health: { ui_login_disabled: true } },
  'sample data': { read: '#sample-banner', sample: true },
  'not saved': { read: '#notice', go: async page => {
    await page.route('**/sync/all', route => route.fulfill({ status: 503, json: { detail: 'Sentetik hata' } }));
    await page.locator('#sync-button').evaluate(button => button.click());
    await page.locator('#notice.error').waitFor();
  } },
  'data to OpenAI': { read: '#assistant-data-notice', go: page => page.locator('#assistant-open').click() },
};
async function stands(browser, size, notice, { theme, css } = {}) {
  const { page, problems } = await open(browser, size, theme, css), { read, go, health, sample } = NOTICES[notice];
  if (health) await page.route('**/health', route => route.fulfill({ json: { ...all.health, ...health } }));
  if (sample) await page.route('**/api/dashboard?**', route => {
    const answer = all.dashboard(new URL(route.request().url()).searchParams);
    for (const day of answer.days) day.sources = { ...day.sources, steps: { ...day.sources?.steps, source: 'DEMO' } };
    return route.fulfill({ json: answer });
  });
  await overview(page);
  if (!css && size[0] > 900) await page.locator('#body-model[data-model-loaded]').waitFor(); // For the still.
  await go?.(page);
  await page.locator(read).waitFor();
  const themed = await ground(page), seen = await look(page, read, 4);
  const [accent, says, surface] = await page.evaluate(() => { const s = getComputedStyle(document.documentElement); return [s.getPropertyValue('--amber').trim(), document.documentElement.dataset.notices, s.getPropertyValue('--surface').trim()]; });
  await contained(page);
  if (!css) await still(page, `standing-${notice.replaceAll(' ', '-')}-${size.join('x')}-${theme ?? 'nil'}`);
  await close(page, problems);
  return { ...seen, themed, accent, says, surface, colours: seen.styles.map(line => line.split(' | ').slice(0, 2).concat(line.split(' | ').slice(3, 6)).join(' | ')) };
}
/** Text and ground of a computed style as red, green and blue; a mixed colour is written in parts of one. */
const channels = style => style.split(' | ').slice(0, 2).map(colour => {
  const parts = colour.slice(colour.indexOf('(')).match(/[\d.]+/g).slice(0, 3).map(Number);
  return colour.includes('srgb') ? parts.map(part => part * 255) : parts;
});
/** The sheet with this scheme on the page. @param {string} css @param {'dark' | 'light'} kind */
const declared = (css, kind) => css.replace(/(:root \{ )color-scheme: \w+;/, '$1').replace('@layer theme {\n', `$&:root { color-scheme: ${kind}; }\n`);

async function standing(browser, size) {
  for (const notice of Object.keys(NOTICES)) {
    const label = `${size.join('x')} ${notice}`, plain = await stands(browser, size, notice);
    assert.equal(plain.says, 'default', `${label}: without a theme the page's own colours`);
    const pairs = { dark: await stands(browser, size, notice, { theme: 'fosfor' }), light: await stands(browser, size, notice, { theme: 'baski' }) };
    for (const [kind, pair] of Object.entries(pairs)) {
      assert.equal(pair.says, kind);
      assert.notEqual(pair.themed, NIL, `${label}, ${kind}: the page keeps the theme`);
      assert.ok(pair.contrast >= 8, `${label}, ${kind}: ${pair.contrast.toFixed(1)}:1`);
    }
    // Umay's notice has no ground of its own in the default look, so there only the text is compared.
    const wanted = channels(plain.styles[0]), dark = channels(pairs.dark.styles[0]);
    for (const part of notice === 'data to OpenAI' ? [0] : [0, 1])
      assert.ok(dark[part].every((value, i) => Math.abs(value - wanted[part][i]) <= 1), `${label}: the dark pair is the default look's, ${dark[part]} and ${wanted[part]}`);
    assert.notDeepEqual(pairs.dark.colours, pairs.light.colours);
    const same = (seen, kind, how) => {
      assert.equal(seen.says, kind, `${label}, ${how}`);
      assert.deepEqual(seen.colours, pairs[kind].colours, `${label}, ${how}: the ${kind} pair and its letters`);
      assert.ok(seen.contrast >= 8, `${label}, ${how}: painted at ${seen.contrast.toFixed(1)}:1`);
      if (!how.startsWith('by-name') && how !== 'kehribar') assert.equal(seen.accent, seen.surface, `${label}, ${how}: the sheet is in force`);
    };
    same(await stands(browser, size, notice, { theme: 'kehribar' }), 'dark', 'kehribar');
    for (const [name, css] of Object.entries(STANDING)) {
      for (const kind of ['dark', 'light']) same(await stands(browser, size, notice, { theme: 'deniz', css: declared(css, kind) }), kind, `${name}, declared ${kind}`);
    }
    console.log(`PASS ${label}: dark pair ${pairs.dark.contrast.toFixed(1)}:1, light pair ${pairs.light.contrast.toFixed(1)}:1, under ${Object.keys(STANDING).length} hostile sheets, each declared dark and light`);
  }
}

run(async () => {
  const browser = await launch();
  try { for (const size of [[1440, 900], [320, 568]]) await standing(browser, size); }
  finally { await browser.close(); }
});
