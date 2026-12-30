// The baseline mark beside each card's number (baseline.css, the number's ::after) takes no
// height at any size: every card, heading and chart measures the same with the mark and without
// it, the one-screen floors (viewport-floors.json) hold, and the mark adds no sideways overflow.
// Measured after the answer is painted, with the fixture values and with long ones (a five-digit
// step count, a ten-hour night, a three-digit pulse), for the ruler and for the "20/28" count.
// The focus ring of the mark's button stays clear of the number beside it. All values are synthetic.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run } = require('./lib.cjs');
const { visibleHeight } = require('./helpers/viewport.cjs');
const FLOORS = require('./viewport-floors.json').sizes;

const CARDS = ['steps', 'sleep', 'heart'];
const METRICS = { steps: 'steps', sleep: 'sleep_seconds', heart: 'resting_bpm' };
const LONG = { steps: 12345, sleep_seconds: 36300, resting_bpm: 105 };
const ATTRIBUTES = ['data-baseline', 'data-baseline-mark', 'data-baseline-count', 'data-baseline-cramped'];

function sizes() {
  const list = FLOORS.map(([width, height]) => [width, height]);
  for (const width of [1366, 1440]) for (let height = 481; height <= 925; height += 37) list.push([width, height]);
  for (const width of [901, 960, 1024, 1100, 1150, 1151, 1280, 1399, 1400, 1920]) for (const height of [600, 768, 900]) list.push([width, height]);
  const seen = new Set();
  return list.filter(([width, height]) => !seen.has(`${width}x${height}`) && seen.add(`${width}x${height}`))
    .sort(([w1, h1], [w2, h2]) => w1 - w2 || h1 - h2);
}

// `meter` with long values also marks the day (eligible, matching value); `count` reports 20/28.
async function open(browser, { values, state }) {
  const page = await browser.newPage({ viewport: { width: 1920, height: 1080 }, deviceScaleFactor: 1, timezoneId: 'UTC', reducedMotion: 'reduce' });
  await page.addInitScript(() => localStorage.setItem('healthos.language', 'tr'));
  await page.clock.setFixedTime(new Date(fx.NOW));
  await page.routeWebSocket(/\/api\/codex\/chat$/, socket => socket.close({ code: 1008 }));
  await page.route('**/*', route => {
    const { pathname, searchParams } = new URL(route.request().url());
    const json = body => route.fulfill({ json: body });
    if (pathname === '/health') return json(fx.health);
    if (pathname === '/api/dashboard') {
      const dashboard = fx.dashboard(searchParams);
      if (values === 'long') Object.assign(dashboard.days[0], LONG);
      return json(dashboard);
    }
    if (pathname === '/api/dashboard/history') return json(fx.history(searchParams));
    if (pathname === '/api/dashboard/baseline') {
      const reply = fx.baselineReply(searchParams);
      const answer = reply.json;
      for (const row of answer.rows.filter(row => Object.values(METRICS).includes(row.metric))) {
        if (values === 'long') Object.assign(row, { value: LONG[row.metric], eligible: true, percentile: 97, robust_z: 2.1 });
        if (state === 'count') Object.assign(row, { state: 'insufficient', support_days: 20, eligible: false, percentile: null, robust_z: null });
      }
      return route.fulfill(reply);
    }
    if (/^\/(api|sync|auth|google-health)\//.test(pathname)) return route.fulfill({ status: 404, json: {} });
    return route.continue();
  });
  await page.goto(BASE);
  await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
  await page.waitForFunction(state => ['steps', 'sleep', 'heart'].every(card =>
    document.getElementById(`${card}-value`).getAttribute('data-baseline') === state), state);
  if (values === 'long' && state === 'meter') {
    await page.waitForFunction(() => document.getElementById('sleep-value').hasAttribute('data-baseline-mark'));
  }
  return page;
}

// Two animation frames: layout, resize observers (panel-tabs.js) and the next layout have run.
const settle = page => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));

async function measure(page, card) {
  const box = await page.evaluate(card => {
    const element = document.querySelector(`.${card}-card`), value = document.getElementById(`${card}-value`);
    const height = selector => element.querySelector(selector).getBoundingClientRect().height;
    return { top: height('.metric-top'), chart: height('.chart'), card: element.getBoundingClientRect().height,
      scrollWidth: element.scrollWidth, clientWidth: element.clientWidth,
      shown: value.hasAttribute('data-baseline') && !value.hasAttribute('data-baseline-cramped'),
      numberFits: value.scrollWidth <= value.clientWidth };
  }, card);
  return { ...box, visibleCard: await visibleHeight(page, `.${card}-card`), visibleChart: await visibleHeight(page, `.${card}-card .chart`) };
}

// Remove the mark from the three numbers (the page's own attributes), run `body`, put it back.
async function withoutMark(page, body) {
  const saved = await page.evaluate(names => ['steps', 'sleep', 'heart'].map(card => {
    const element = document.getElementById(`${card}-value`);
    const pairs = names.map(name => [name, element.getAttribute(name)]);
    names.forEach(name => element.removeAttribute(name));
    return pairs;
  }), ATTRIBUTES);
  await settle(page);
  try { return await body(); } finally {
    await page.evaluate(saved => saved.forEach((pairs, index) => {
      const element = document.getElementById(`${['steps', 'sleep', 'heart'][index]}-value`);
      for (const [name, value] of pairs) if (value != null) element.setAttribute(name, value);
    }), saved);
    await settle(page);
  }
}

/** The free space between the number and the focus ring of its mark, in pixels. */
async function ringGap(page, card) {
  await page.keyboard.press('Shift'); // Script focus shows the ring only after keyboard use.
  return page.evaluate(card => {
    const value = document.getElementById(`${card}-value`), button = value.parentElement.querySelector('.baseline-mark');
    button.focus({ preventScroll: true });
    if (!button.matches(':focus-visible')) return NaN;
    const text = document.createRange(), style = getComputedStyle(button);
    text.selectNodeContents(value.firstElementChild ?? value);
    const gap = button.getBoundingClientRect().left - parseFloat(style.outlineOffset) - parseFloat(style.outlineWidth) - text.getBoundingClientRect().right;
    button.blur();
    return gap;
  }, card);
}

// Count of card samples where the mark was shown, and where it stepped aside.
const tally = { shown: 0, aside: 0 };

async function checkSize(page, [width, height], label) {
  await page.setViewportSize({ width, height });
  await settle(page);
  const name = `${label} ${width}x${height}`;
  const floor = FLOORS.find(([w, h]) => w === width && h === height);
  const tabbed = await page.evaluate(() => document.querySelector('.overview-grid').hasAttribute('data-tabbed'));
  for (const card of CARDS) {
    if (tabbed) {
      await page.locator(`#overview-tab-${card}`).click();
      await settle(page);
    }
    const shown = await measure(page, card);
    const bare = await withoutMark(page, () => measure(page, card));
    for (const key of ['top', 'chart', 'card', 'visibleCard', 'visibleChart']) {
      assert.ok(Math.abs(shown[key] - bare[key]) <= 0.5, `${name} ${card}: ${key} ${shown[key]} with the mark, ${bare[key]} without`);
    }
    // Shown only where number and mark fit the number's own box; elsewhere it steps aside.
    if (shown.shown) assert.ok(shown.numberFits, `${name} ${card}: the mark is shown but does not fit beside the number`);
    assert.ok(shown.scrollWidth <= Math.max(shown.clientWidth, bare.scrollWidth),
      `${name} ${card}: the mark makes the card scroll sideways (${shown.scrollWidth} > ${shown.clientWidth}, ${bare.scrollWidth} without it)`);
    if (shown.shown) {
      const gap = await ringGap(page, card);
      assert.ok(gap >= 1, `${name} ${card}: the ring of the mark is ${gap} px from the number, wanted ≥ 1`);
    }
    tally[shown.shown ? 'shown' : 'aside']++;
    // As viewport-matrix.cjs: behind tabs the floor is the first card's, otherwise every card's.
    if (floor && (!tabbed || card === 'steps')) {
      assert.ok(shown.visibleCard >= floor[2], `${name} .${card}-card visible ${shown.visibleCard}px, wanted ≥ ${floor[2]}`);
      assert.ok(shown.visibleChart >= floor[3], `${name} .${card}-card chart visible ${shown.visibleChart}px, wanted ≥ ${floor[3]}`);
    }
  }
  // Leave the first card selected, as a fresh page would have it, before the next size.
  if (tabbed) await page.locator('#overview-tab-steps').click();
}

run(async () => {
  const browser = await launch();
  const list = sizes();
  try {
    for (const values of ['fixture', 'long']) for (const state of ['meter', 'count']) {
      const page = await open(browser, { values, state });
      try { for (const size of list) await checkSize(page, size, `${values} ${state}`); } finally { await page.close(); }
      // A ten-hour night fills the number's box on narrow, tall desktops (901×900): the mark steps aside.
      if (values === 'long') assert.ok(tally.aside > 0, `${values} ${state}: the mark never stepped aside`);
      console.log(`PASS ${values} values, ${state}: ${list.length} sizes, no added height, no added sideways overflow, floors kept, the mark's ring clear of the number (mark shown on ${tally.shown} card samples, stepped aside on ${tally.aside})`);
      Object.assign(tally, { shown: 0, aside: 0 });
    }
  } finally { await browser.close(); }
});
