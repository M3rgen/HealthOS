// Synthetic fixtures, a paused clock. While the step trend's days are inspected, the light on the
// shoes and ankles follows the inspected day (ports the Atlas 18 prototype's yapim/steps.cjs): it
// shows the day the label names, grows with its steps, stays in the bottom part of the figure, and
// goes 1.5 s after the mouse rests, 2.4 s after a touch or key, or at once when the pointer leaves.
// The inspected day itself stays marked; the prototype dropped it with the light.
const assert = require('node:assert/strict');
const { BASE, launch, run, showCard } = require('./lib.cjs');
const { mock } = require('./helpers/accessibility.cjs');
const { difference, figureFrame, lightOf } = require('./helpers/figure.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const LOW = 2, HIGH = 9, MISSING = 5; // days of the fourteen shown
/** Invented step counts for three days of the shown period. */
function dashboard(query) {
  const data = fx.dashboard(query), invented = { [13 - LOW]: 1200, [13 - HIGH]: 11800, [13 - MISSING]: null };
  const today = data.end_date === fx.dashboard(new URLSearchParams()).end_date;
  return { ...data, days: data.days.map((row, i) => (today && i in invented ? { ...row, steps: invented[i] } : row)) };
}

async function open(browser, width, height) {
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce', hasTouch: true });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.clock.install({ time: new Date(new Date(fx.NOW).getTime() - 10000) });
  await page.clock.pauseAt(new Date(fx.NOW));
  await mock(page);
  await page.route('**/api/dashboard?*', route => route.fulfill({ json: dashboard(new URL(route.request().url()).searchParams) }));
  await page.goto(BASE);
  await showCard(page, 'profile');
  for (let i = 0; i < 400 && !await page.locator('#body-model[data-model-loaded]').count(); i++) { await page.clock.runFor(16); await page.waitForTimeout(25); }
  await page.waitForSelector('.region-zone');
  await page.waitForTimeout(700); // the canvas fades in, in real time
  return { page, errors };
}
const reading = page => page.evaluate(() => Number(document.getElementById('body-model').dataset.figureReading));
/** Lets the page draw without moving the timers noticeably. */
const settle = page => page.clock.runFor(20);
/**
 * Where the first and the last day stand, and the plot's middle height. Read in one step: the card draws its
 * lines anew once its size is observed, and a line found before that and measured after it is no longer in the
 * page, so its place reads as 0.
 */
const dayPlaces = page => page.evaluate(() => {
  const place = selector => [...document.querySelectorAll(selector)].map(node => node.getBoundingClientRect());
  const [plot] = place('.trend-plot');
  return { left: place('.trend-line')[0].left, right: place('.trend-previous').at(-1).right, y: plot.top + plot.height / 2 };
});

async function check(browser, width, height) {
  const { page, errors } = await open(browser, width, height);
  await page.locator('.region-zone[data-region="steps"]').click();
  await page.waitForSelector('.trend-plot svg');
  assert.equal(await lightOf(page), 'steps', 'the chosen region answers first');
  await page.clock.runFor(2399);
  assert.equal(await lightOf(page), 'steps');
  await page.clock.runFor(60);
  assert.equal(await lightOf(page), null, 'the chosen light ends after 2.4 s');
  assert.match(await page.locator('.trend-tip').innerText(), /^16 Eki/, 'the marked day stays');

  const { left, right, y } = await dayPlaces(page);
  const x = day => left + (right - left) * day / 13;
  const plain = await figureFrame(page);
  const pictures = {};
  for (const [name, day, steps] of [['low', LOW, 1200], ['high', HIGH, 11800]]) {
    await page.mouse.move(x(day), y);
    await settle(page);
    assert.equal(await lightOf(page), 'day', `day ${day} lights the feet`);
    assert.equal(await reading(page), steps);
    assert.match(await page.locator('.trend-tip').innerText(), new RegExp(`${steps.toLocaleString('tr-TR')} adım$`));
    assert.equal(await page.locator('.region-tag').isVisible(), false, 'the value stands in the chart only');
    pictures[name] = difference(plain, await figureFrame(page));
    assert.ok(pictures[name].from >= .79 && pictures[name].to <= 1.05, `${name}: the light reaches ${pictures[name].from.toFixed(3)}–${pictures[name].to.toFixed(3)}`);
  }
  assert.ok(pictures.low.count > 20 && pictures.high.sum > pictures.low.sum * 1.15, `the light grows with the steps: ${JSON.stringify(pictures)}`);
  await page.mouse.move(x(MISSING), y);
  await settle(page);
  assert.equal(await lightOf(page), null, 'a day without a value has no light');
  assert.match(await page.locator('.trend-tip').innerText(), /Kayıt yok$/);

  // The mouse: 1.5 s after its last movement, or at once when it leaves.
  await page.mouse.move(x(HIGH), y);
  await page.clock.runFor(900);
  await page.mouse.move(x(HIGH) + 1, y);
  await page.clock.runFor(1450);
  assert.equal(await lightOf(page), 'day', 'movement starts the 1.5 s again');
  await page.clock.runFor(60);
  assert.equal(await lightOf(page), null, 'a resting mouse lets go after 1.5 s');
  await page.mouse.move(x(HIGH), y + 2);
  assert.equal(await lightOf(page), 'day');
  await page.mouse.move(5, 5);
  assert.equal(await lightOf(page), null, 'leaving the chart ends it at once');
  assert.match(await page.locator('.trend-tip').innerText(), /11\.800 adım$/, 'only the light: the day stays marked');

  // Touch and keys: 2.4 s.
  await page.touchscreen.tap(x(LOW), y);
  assert.equal(await reading(page), 1200);
  await page.clock.runFor(2350);
  assert.equal(await lightOf(page), 'day');
  await page.clock.runFor(60);
  assert.equal(await lightOf(page), null, 'a touch lets go after 2.4 s');
  await page.locator('.trend-plot').focus();
  await page.keyboard.press('Home');
  await page.keyboard.press('ArrowRight');
  await page.keyboard.press('ArrowRight');
  assert.equal(await reading(page), 1200, 'the arrow keys move the light day by day');
  await page.clock.runFor(2350);
  assert.equal(await lightOf(page), 'day');
  await page.clock.runFor(60);
  assert.equal(await lightOf(page), null, 'a key lets go after 2.4 s');

  // Only steps have a day light.
  await page.locator('.region-zone[data-region="sleep"]').click();
  await page.waitForFunction(() => document.getElementById('trend-title').textContent.startsWith('Uyku') && document.querySelector('.trend-plot svg'));
  await page.clock.runFor(2500);
  await page.mouse.move(x(HIGH), y);
  await settle(page);
  assert.equal(await lightOf(page), null);
  assert.equal(await page.locator('.trend-tip').isVisible(), true, 'the inspected night stays marked');
  assert.deepEqual(errors, []);
  await page.close();
  console.log(`PASS ${width}x${height}: feet light ${pictures.high.from.toFixed(2)}–${pictures.high.to.toFixed(2)} of the figure, follows the day; mouse 1.5 s, touch and keys 2.4 s`);
}

run(async () => {
  const browser = await launch();
  try {
    await check(browser, 1440, 900);
    await check(browser, 390, 844);
  } finally { await browser.close(); }
});
