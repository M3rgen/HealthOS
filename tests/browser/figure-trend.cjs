// Synthetic fixtures. From the figure to its trend card (ports the Atlas 18 prototype's
// yapim/routes.cjs): head, chest and feet open sleep, resting heart rate and steps by mouse, touch
// and keyboard; Escape and the close button bring back the covered panel and the focus; changing
// the metric or range asks for no more than it needs; and at every floor size the open card fits
// the page, moves nothing and keeps its controls whole and clear of the assistant's bubble.
const assert = require('node:assert/strict');
const { BASE, launch, run, shot, showCard, until } = require('./lib.cjs');
const { contained, mock, tabTo } = require('./helpers/accessibility.cjs');
const { lightOf } = require('./helpers/figure.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');
const { sizes } = require('./viewport-floors.json');

const TITLES = { sleep: 'Uyku trendi', heart: 'Dinlenme nabzı trendi', steps: 'Adım trendi' };
// The plot never gets smaller than this, at any floor size.
const PLOT_MIN = 72;

async function open(browser, width, height, options = {}) {
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce', hasTouch: width <= 900, ...options });
  const errors = [], reads = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.clock.setFixedTime(new Date(fx.NOW));
  await mock(page);
  await page.route('**/api/dashboard?*', route => {
    const query = new URL(route.request().url()).searchParams;
    if (query.get('days') === '30') reads.push(query.get('end_date'));
    if (page.failTrend && query.get('days') === '30') return route.fulfill({ status: 503, json: { detail: 'Sentetik hata' } });
    return route.fulfill({ json: fx.dashboard(query) });
  });
  await page.goto(BASE);
  await showCard(page, 'profile');
  await page.waitForSelector('#body-model[data-model-loaded]');
  await page.waitForSelector('.region-zone');
  return { page, errors, reads };
}
const zone = (page, region) => page.locator(`.region-zone[data-region="${region}"]`);
const covered = page => page.evaluate(() => ['.connection', '#history-panel'].filter(selector => getComputedStyle(document.querySelector(selector)).visibility === 'hidden'));
const ready = page => page.waitForSelector('.trend-plot svg');

async function choices(browser, width, height, touch) {
  const { page, errors, reads } = await open(browser, width, height);
  const wide = await page.evaluate(() => !document.querySelector('.overview-grid').hasAttribute('data-tabbed'));
  for (const [region, title] of Object.entries(TITLES)) {
    if (touch) await zone(page, region).tap(); else await zone(page, region).click();
    await ready(page);
    assert.equal(await page.locator('#trend-title').innerText(), title);
    assert.equal(await lightOf(page), region, `${region} lights up when chosen`);
    assert.equal(await zone(page, region).getAttribute('aria-expanded'), 'true');
    assert.equal(await page.locator('.region-zone[aria-expanded="true"]').count(), 1);
  }
  assert.deepEqual(await covered(page), [wide ? '.connection' : '#history-panel']);
  assert.deepEqual(reads, [fx.dashboard(new URLSearchParams()).end_date], 'three metrics, one read');
  await page.locator('.trend-periods button', { hasText: '7G' }).click();
  await page.locator('.trend-compare').click();
  await page.locator('.trend-periods button', { hasText: '30G' }).click();
  assert.equal(reads.length, 1, 'other ranges come from the same read');
  assert.equal(await page.locator('.trend-previous').count(), 0);
  await page.locator('.trend-compare').click();
  await until(() => reads.length === 2, 'thirty compared days read the thirty before');
  await page.waitForSelector('.trend-previous');
  await page.locator('.trend-close').click();
  assert.equal(await page.locator('.trend-card').count(), 0);
  assert.deepEqual(await covered(page), []);

  // The range and the comparison stay for the next region; the keyboard goes on to the chart.
  await page.locator('#profile-sex').focus();
  await tabTo(page, '.region-zone[data-region="heart"]', true);
  await page.waitForFunction(() => document.getElementById('body-model').dataset.figureLight === 'heart'); // focus lights the region
  await page.keyboard.press('Enter');
  await ready(page);
  assert.equal(await page.locator('#trend-title').innerText(), TITLES.heart);
  assert.equal(await page.locator('.trend-periods [aria-pressed="true"]').innerText(), '30G');
  const plot = page.locator('.trend-plot');
  assert.equal(await page.evaluate(() => document.activeElement.className), 'trend-plot');
  const newest = await plot.getAttribute('aria-valuetext');
  assert.match(newest, /^16 Ekim 2026: 55 atım\/dk, gün devam ediyor, önceki dönemde \d+ atım\/dk$/);
  await page.keyboard.press('ArrowLeft');
  assert.match(await plot.getAttribute('aria-valuetext'), /^15 Ekim 2026: /);
  await page.keyboard.press('Home');
  assert.match(await plot.getAttribute('aria-valuetext'), /^17 Eylül 2026: /);
  assert.equal(reads.length, 2);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('.trend-card').count(), 0);
  assert.equal(await page.evaluate(() => document.activeElement.dataset.region), 'heart', 'Escape returns to the region');
  assert.deepEqual(errors, []);
  await page.close();
  console.log(`PASS ${width}x${height}: ${touch ? 'touch' : 'mouse'} and keyboard open each trend, one read per window, Escape returns`);
}

/** The pin in the card, and the way back from the figure. */
async function pinning(browser) {
  const { page, errors } = await open(browser, 1440, 900);
  await zone(page, 'sleep').click();
  await ready(page);
  await page.locator('.trend-pin').click();
  await page.locator('.trend-close').click();
  await page.mouse.move(700, 5);
  await page.locator('.heart-card').hover();
  assert.equal(await lightOf(page), 'heart');
  await page.mouse.move(700, 5);
  await page.waitForFunction(() => document.getElementById('body-model').dataset.figureLight === 'sleep');
  assert.equal(await page.locator('.region-tag').getAttribute('aria-label'), '7 sa 26 dk: modeldeki vurguyu kapat');
  await page.locator('.region-tag').click();
  assert.notEqual(await page.locator('.region-tag').getAttribute('data-locked'), '');
  await zone(page, 'sleep').click();
  await page.locator('.trend-pin').click();
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('.trend-card').count(), 0, 'Escape first closes the card');
  assert.equal(await lightOf(page), 'sleep', 'and keeps the pin');
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('.region-tag[data-locked]').count(), 0, 'then ends the pin');
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS a pinned region outlasts other lights and ends from its value or Escape');
}

async function failure(browser) {
  const { page, errors } = await open(browser, 390, 844);
  page.failTrend = true;
  await zone(page, 'steps').tap();
  await page.locator('.trend-status button').waitFor();
  page.failTrend = false;
  await page.locator('.trend-status button').click();
  await ready(page);
  assert.equal(await page.locator('.trend-status').innerText(), '');
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS a failed read offers a retry');
}

/** Boxes of the parts that must not move when the card opens. */
const boxes = page => page.evaluate(() => ['.profile-panel', '#body-model', '.metric-cards', '.connection', '#history-panel'].map(selector => {
  const r = document.querySelector(selector).getBoundingClientRect();
  return [r.x, r.y, r.width, r.height].map(Math.round).join(' ');
}));
const layout = page => page.evaluate(() => {
  const card = document.querySelector('.trend-card'), box = card.getBoundingClientRect(), bubble = document.getElementById('assistant-open').getBoundingClientRect();
  const parts = [...card.querySelectorAll('button, .trend-plot')].map(node => ({ name: node.className, r: node.getBoundingClientRect() }));
  const hits = (a, b) => a.left < b.right - 1 && a.right > b.left + 1 && a.top < b.bottom - 1 && a.bottom > b.top + 1;
  return {
    plot: Math.round(card.querySelector('.trend-plot').getBoundingClientRect().height),
    scrolls: card.scrollHeight > card.clientHeight + 1 || card.scrollWidth > card.clientWidth + 1,
    outside: parts.filter(({ r }) => r.left < box.left || r.right > box.right || r.top < box.top || r.bottom > box.bottom).map(part => part.name),
    underBubble: parts.filter(({ r }) => hits(r, bubble)).map(part => part.name),
    overlapping: parts.flatMap((a, i) => parts.slice(i + 1).filter(b => hits(a.r, b.r)).map(b => `${a.name} x ${b.name}`)),
    small: parts.filter(({ r }) => r.width < 44 || r.height < 44).map(part => part.name),
    tiny: parts.filter(({ r }) => r.width < 24 || r.height < 24).map(part => part.name),
  };
});

async function floors(browser) {
  for (const [width, height] of [...sizes, [1024, 650], [901, 600], [768, 1024], [320, 700]]) {
    const { page, errors } = await open(browser, width, height), name = `${width}x${height}`;
    await zone(page, 'heart').focus(); // Scrolls the small profile panel inside itself, before the card opens.
    const before = await boxes(page);
    await page.keyboard.press('Enter');
    await ready(page);
    await contained(page);
    assert.deepEqual(await boxes(page), before, `${name}: opening the card moves nothing`);
    const { small, ...rest } = await layout(page);
    assert.ok(rest.plot >= PLOT_MIN, `${name}: the plot is ${rest.plot}px high, wanted ≥ ${PLOT_MIN}`);
    assert.deepEqual(rest, { plot: rest.plot, scrolls: false, outside: [], underBubble: [], overlapping: [], tiny: [] }, name);
    if (width <= 900 || height <= 480) assert.deepEqual(small, [], `${name}: targets under 44 px`);
    await page.screenshot({ path: shot(`figure-trend-${name}.png`) }).catch(() => {});
    assert.deepEqual(errors, []);
    await page.close();
    console.log(`PASS ${name}: the card fits, plot ${rest.plot}px`);
  }
}

/** A resize across the tab breakpoint moves the open card with its focus; a 200 % font still reaches everything. */
async function changes(browser) {
  const { page, errors } = await open(browser, 1440, 900);
  await zone(page, 'steps').focus();
  await page.keyboard.press('Enter');
  await ready(page);
  await page.setViewportSize({ width: 768, height: 1024 });
  await page.waitForFunction(() => document.querySelector('#overview > .trend-card'));
  assert.deepEqual(await covered(page), ['#history-panel']);
  assert.equal(await page.evaluate(() => document.activeElement.className), 'trend-plot', 'focus stays in the card');
  await contained(page);
  await page.setViewportSize({ width: 1366, height: 768 });
  await page.waitForFunction(() => document.querySelector('.right-column > .trend-card'));
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Page.setFontSizes', { fontSizes: { standard: 32, fixed: 26 } });
  await page.waitForFunction(() => document.querySelector('#overview > .trend-card'));
  await contained(page);
  for (const button of await page.locator('.trend-card button').all()) {
    await button.scrollIntoViewIfNeeded();
    assert.ok(await button.evaluate(node => { const r = node.getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight && r.right <= innerWidth; }), 'every control can be reached at 200 %');
  }
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS resize and a 200 % font: the open card follows the layout');
}

run(async () => {
  const browser = await launch();
  try {
    await choices(browser, 1440, 900, false);
    await choices(browser, 390, 844, true);
    await choices(browser, 768, 1024, true);
    await pinning(browser);
    await failure(browser);
    await changes(browser);
    await floors(browser);
  } finally { await browser.close(); }
});
