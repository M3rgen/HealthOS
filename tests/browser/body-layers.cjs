// Synthetic fixtures. The layers that lie over the page: the opened history, the Appearance dialog, the
// theme gallery and Umay. At phone sizes each hides the whole figure, which then draws nothing and goes
// on when the layer closes; on a wide screen the figure beside or behind one keeps moving. The history
// also stays where its handle is left: what comes into view then moves, and shows what changed meanwhile.
const assert = require('node:assert/strict');
const { BASE, launch, run, showCard, until } = require('./lib.cjs');
const { mock } = require('./helpers/accessibility.cjs');
const { watchFigureDraws, changeFigureInk, inkDrawn, assertChangedInk } = require('./helpers/figure.cjs');

const LAYERS = [
  { name: 'history', open: '#history-toggle', layer: '.history.expanded' },
  { name: 'appearance', open: '#appearance-open', layer: '#appearance-dialog[open]' },
  { name: 'themes', open: '#themes-open', layer: '#appearance-dialog[open]' },
  { name: 'umay', open: '#assistant-open', layer: '#assistant-dialog:not([hidden])' },
];
const draws = page => page.evaluate(() => window.figureDraws);
// The opening animation transforms the panel after .expanded is already visible.
// Wait only for that animation, then test the final bounds independently.
const historySettled = page => page.waitForFunction(() => document.querySelector('.history.expanded')?.getAnimations().length === 0);
/** Draw calls of the figure's canvas within `ms`. */
async function during(page, ms) {
  const before = await draws(page);
  await page.waitForTimeout(ms);
  return await draws(page) - before;
}
/** Whether the layer lies over the whole figure. */
const hides = (page, layer) => page.evaluate(selector => {
  const over = document.querySelector(selector).getBoundingClientRect(), under = document.getElementById('body-model').getBoundingClientRect();
  return over.left <= under.left && over.top <= under.top && over.right >= under.right && over.bottom >= under.bottom;
}, layer);

async function open(browser, width, height, { phone, motion = true, model = null }) {
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'no-preference', hasTouch: phone });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(watchFigureDraws, motion);
  await mock(page);
  await page.route('**/api/settings/display', route => route.fulfill({ json: { schema_version: 1, preferences: { timezone: 'UTC', motion }, updated_at: '2026-10-16T09:00:00Z' } }));
  if (model) await page.route('**/models/*.glb', model);
  await page.goto(BASE);
  if (phone) await showCard(page, 'profile');
  if (!model) await page.locator('#body-model[data-model-loaded]').waitFor();
  return { page, errors };
}

async function check(browser, width, height, phone) {
  const { page, errors } = await open(browser, width, height, { phone }), found = [];
  for (const { name, open, layer } of LAYERS) {
    assert.ok(await during(page, 600) > 0, `${name}: the figure moves before`);
    // The control itself, wherever this size puts it: how it is reached is not this check's subject.
    await page.evaluate(selector => document.querySelector(selector).click(), open);
    await page.locator(layer).waitFor();
    if (name === 'history') await historySettled(page);
    else await page.waitForTimeout(900); // opened and at rest
    const hidden = await hides(page, layer), drawn = await during(page, 1000);
    if (phone) assert.ok(hidden, `${name}: lies over the whole figure at ${width}x${height}`);
    assert.equal(drawn === 0, hidden, `${name} at ${width}x${height}: ${drawn} draw calls, figure ${hidden ? 'hidden' : 'in view'}`);
    found.push(`${name} ${hidden ? 'hides' : 'shows'}`);
    // A moving focus wakes the figure too, so the history closes without one: nothing had the focus.
    if (name === 'history') await page.evaluate(() => document.activeElement.blur());
    const before = await draws(page);
    if (name === 'history') await page.evaluate(selector => document.querySelector(selector).click(), open);
    else await page.keyboard.press('Escape');
    await page.locator(layer).waitFor({ state: name === 'history' ? 'detached' : 'hidden' });
    await until(async () => await draws(page) > before, `${name}: the figure goes on when it closes`, 3000);
  }
  if (!phone) assert.ok(found.filter(text => text.endsWith('shows')).length >= 3, `beside the dialogs and Umay the figure stays in view: ${found}`);
  assert.deepEqual(errors, []);
  await page.close();
  console.log(`PASS ${width}x${height}: the figure draws only while a part of it is in view (${found.join(', ')})`);
}

const HISTORY = '.history.expanded';
/** Opens the history whole, at rest over the figure. */
async function coverWithHistory(page) {
  await page.evaluate(() => document.querySelector('#history-toggle').click());
  await page.locator(HISTORY).waitFor();
  await historySettled(page);
  assert.ok(await hides(page, HISTORY), 'the history hides the figure');
}
/** Pulls the history's handle down (sideways beside the cards) until a part of the figure shows, and lets go. */
async function pull(page) {
  const box = await page.locator('#history-toggle').boundingBox();
  const x = box.x + box.width / 2, y = box.y + box.height / 2, sideways = await page.evaluate(() => matchMedia('(max-height: 30em) and (min-width: 35.5em)').matches);
  const { width, height } = page.viewportSize();
  await page.mouse.move(x, y);
  await page.mouse.down();
  for (let i = 1; i <= 12 && await hides(page, HISTORY); i++) await page.mouse.move(x + (sideways ? width * .04 * i : 0), y + (sideways ? 0 : height * .05 * i));
  await page.mouse.up();
  assert.ok(await page.locator(HISTORY).count(), 'the history stays open where it is left');
  assert.ok(!await hides(page, HISTORY), 'a part of the figure is in view');
}
/** The same with the keyboard. */
async function step(page) {
  await page.locator('#history-toggle').focus();
  for (let i = 0; i < 6 && await hides(page, HISTORY); i++) await page.keyboard.press('ArrowDown');
  assert.ok(await page.locator(HISTORY).count(), 'the history is still open');
  assert.ok(!await hides(page, HISTORY), 'a part of the figure is in view');
}

/** The on-screen keyboard shrinks Umay: the part of the figure above or below it moves again. */
async function keyboardUp(browser) {
  const { page, errors } = await open(browser, 390, 844, { phone: true }), umay = LAYERS[3];
  await page.evaluate(selector => document.querySelector(selector).click(), umay.open);
  await page.locator(umay.layer).waitFor();
  await page.waitForTimeout(900);
  assert.equal(await during(page, 500), 0, 'the hidden figure rests');
  await page.evaluate(() => {
    Object.defineProperty(visualViewport, 'height', { configurable: true, get: () => 300 });
    visualViewport.dispatchEvent(new Event('resize'));
  });
  assert.ok(!await hides(page, umay.layer), 'Umay is smaller now');
  assert.ok(await during(page, 1000) > 0, 'the figure moves');
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS 390x844: Umay made smaller by the keyboard gives the figure back');
}

async function pulledDown(browser, width, height, phone) {
  const moving = await open(browser, width, height, { phone });
  for (const [how, uncover] of [['its handle', pull], ['ArrowDown', step]]) {
    await coverWithHistory(moving.page);
    assert.equal(await during(moving.page, 500), 0, 'the hidden figure rests');
    await uncover(moving.page);
    assert.ok(await during(moving.page, 1000) > 0, `the figure moves with the history pulled down by ${how}`);
    await moving.page.keyboard.press('Escape');
    await moving.page.locator(HISTORY).waitFor({ state: 'detached' });
  }
  assert.deepEqual(moving.errors, []);
  await moving.page.close();

  const still = await open(browser, width, height, { phone, motion: false });
  await coverWithHistory(still.page);
  const before = await draws(still.page);
  await pull(still.page);
  assert.equal(await during(still.page, 500) + await draws(still.page) - before, 0, 'a drag alone draws nothing on a still figure');
  await still.page.keyboard.press('Escape');
  await still.page.locator(HISTORY).waitFor({ state: 'detached' });
  await coverWithHistory(still.page);
  const resting = await draws(still.page);
  await changeFigureInk(still.page);
  assert.equal(await during(still.page, 500), 0, 'new colours wait under the history');
  assert.equal(await draws(still.page), resting, 'changing the ink causes no covered draw');
  assert.equal(await inkDrawn(still.page), null);
  await pull(still.page);
  await until(() => inkDrawn(still.page), 'the figure is drawn once the history is pulled down', 3000);
  await assertChangedInk(still.page);
  assert.deepEqual(still.errors, []);
  await still.page.close();

  let send;
  const late = await open(browser, width, height, { phone, motion: false, model: async route => { await new Promise(resolve => { send = resolve; }); await route.continue(); } });
  await until(() => send, 'the model is on its way');
  const loaded = () => late.page.locator('#body-model[data-model-loaded]').count();
  await coverWithHistory(late.page);
  const answer = late.page.waitForResponse(/\/models\/.*\.glb/);
  send();
  await (await answer).finished();
  await late.page.waitForFunction(() => document.getElementById('body-model').dataset.model);
  await late.page.waitForTimeout(300);
  assert.equal(await loaded(), 0, 'the silhouette stays while nothing is drawn');
  await pull(late.page);
  await until(loaded, 'the late model takes the silhouette\'s place once it is in view', 3000);
  assert.deepEqual(late.errors, []);
  await late.page.close();
  console.log(`PASS ${width}x${height}: with the history pulled down the figure moves, has its new colours and its late model`);
}

run(async () => {
  const browser = await launch();
  try {
    await check(browser, 390, 844, true);
    await check(browser, 360, 640, true);
    await check(browser, 1440, 900, false);
    await keyboardUp(browser);
    await pulledDown(browser, 390, 844, true);
    await pulledDown(browser, 360, 640, true);
    await pulledDown(browser, 844, 390, true);
    await pulledDown(browser, 1440, 900, false);
  } finally { await browser.close(); }
});
