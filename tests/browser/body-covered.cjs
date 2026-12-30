// Synthetic fixtures. At the smallest sizes the trend card covers the whole overview, the figure
// included (styles/trend-card.css): a moving figure behind it draws nothing, what changes meanwhile
// is drawn when the card closes, and hiding the figure moves nothing on the page.
const assert = require('node:assert/strict');
const { BASE, launch, run, showCard, until } = require('./lib.cjs');
const { contained, mock } = require('./helpers/accessibility.cjs');
const { watchFigureDraws, changeFigureInk, inkDrawn, assertChangedInk } = require('./helpers/figure.cjs');

/** Draw calls of the figure's canvas so far. */
const draws = page => page.evaluate(() => window.figureDraws);
/** Draw calls within a second. */
async function second(page) {
  const before = await draws(page);
  await page.waitForTimeout(1000);
  return await draws(page) - before;
}

async function check(browser, motion) {
  const page = await browser.newPage({ viewport: { width: 375, height: 400 }, reducedMotion: 'no-preference', hasTouch: true });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(watchFigureDraws, motion);
  await mock(page);
  await page.route('**/api/settings/display', route => route.fulfill({ json: { schema_version: 1, preferences: { timezone: 'UTC', motion }, updated_at: '2026-10-16T09:00:00Z' } }));
  await page.goto(BASE);
  await showCard(page, 'profile');
  await page.locator('#body-model[data-model-loaded]').waitFor();
  const layout = () => page.evaluate(() => ['#overview', '.overview-grid', '#history-panel'].map(selector => {
    const { x, y, width, height } = document.querySelector(selector).getBoundingClientRect();
    return [x, y, width, height].map(Math.round);
  }));
  const place = await layout();
  if (motion) assert.ok(await second(page) > 0, 'the figure moves');
  await page.locator('.region-zone[data-region="heart"]').tap();
  await page.locator('.trend-plot svg').waitFor();
  assert.equal(await page.locator('.overview-grid').evaluate(el => getComputedStyle(el).visibility), 'hidden', 'the card covers the figure');
  assert.deepEqual(await layout(), place, 'nothing moves');
  await contained(page);
  await page.waitForTimeout(300);
  assert.equal(await second(page), 0, 'a covered figure draws nothing');
  const resting = await draws(page);
  await changeFigureInk(page);
  assert.equal(await second(page), 0, 'a change waits');
  assert.equal(await draws(page), resting, 'changing the ink causes no covered draw');
  assert.equal(await inkDrawn(page), null);
  // Without focus to give back no region lights up, so only the uncovering itself can wake the figure.
  await page.evaluate(() => document.activeElement.blur());
  await page.keyboard.press('Escape');
  await page.locator('.trend-card').waitFor({ state: 'detached' });
  await until(() => inkDrawn(page), 'the figure is drawn when the card is gone', 5000);
  await assertChangedInk(page);
  assert.deepEqual(await layout(), place);
  if (motion) {
    await page.waitForTimeout(300);
    assert.ok(await second(page) > 0, 'and it moves again');
  }
  assert.deepEqual(errors, []);
  await page.close();
  console.log(`PASS a covered figure draws nothing and comes back with the card gone (animation ${motion ? 'on' : 'off'})`);
}

run(async () => {
  const browser = await launch();
  try {
    await check(browser, true);
    await check(browser, false);
  } finally { await browser.close(); }
});
