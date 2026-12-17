// Narrow, tall desktops (901 px up to about 1340 px wide, 821 px and taller): the card numbers
// grow with the window's height there, while the three cards stay narrow. No card may scroll
// sideways, in Turkish or English, with the fixture values or with long ones (a five-digit step
// count, a ten-hour night, a three-digit pulse), with the baseline ruler or the "20/28" count.
// With the usual fixture values the ruler stays beside every number (overview-metrics.css,
// baseline.css). All values are synthetic.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run } = require('./lib.cjs');

const CARDS = ['steps', 'sleep', 'heart'];
const METRICS = { steps: 'steps', sleep: 'sleep_seconds', heart: 'resting_bpm' };
const LONG = { steps: 12345, sleep_seconds: 36300, resting_bpm: 105 };
const WIDTHS = [901, 960, 1024, 1100, 1150, 1151, 1180, 1181, 1280, 1340];
const HEIGHTS = [821, 900, 1000, 1080, 1200, 1440];
const CASES = [
  { values: 'fixture', state: 'meter' },
  { values: 'long', state: 'meter' },
  { values: 'long', state: 'count' },
];

async function open(browser, language, { values, state }) {
  const page = await browser.newPage({ viewport: { width: 1920, height: 1080 }, deviceScaleFactor: 1, timezoneId: 'UTC', reducedMotion: 'reduce' });
  await page.addInitScript(lang => localStorage.setItem('healthos.language', lang), language);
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
  await page.evaluate(() => document.fonts.ready);
  return page;
}

// Layout, the resize observers (baseline.js, panel-tabs.js) and the next layout must have run. Two
// frames are usually enough; under load an observer can arrive a frame late, so wait until the
// card geometry and the ruler state are identical on two consecutive frames (at most 30 frames).
const settle = page => page.evaluate(cards => new Promise(resolve => {
  const read = () => cards.map(card => {
    const value = document.getElementById(`${card}-value`);
    return [value.scrollWidth, value.clientWidth, getComputedStyle(value).fontSize,
      value.hasAttribute('data-baseline-cramped')].join('/');
  }).join('|');
  let last = null, frames = 0;
  const step = () => {
    const now = read();
    if ((frames >= 2 && now === last) || frames >= 30) return resolve();
    last = now; frames += 1;
    requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}), CARDS);

const measure = page => page.evaluate(cards => ({
  tabbed: document.querySelector('.overview-grid').hasAttribute('data-tabbed'),
  page: { scrollWidth: document.documentElement.scrollWidth, width: innerWidth },
  cards: cards.map(card => {
    const element = document.querySelector(`.${card}-card`), value = document.getElementById(`${card}-value`);
    return { card, text: value.textContent, font: getComputedStyle(value).fontSize,
      scrollWidth: element.scrollWidth, clientWidth: element.clientWidth,
      valueScroll: value.scrollWidth, valueClient: value.clientWidth,
      shown: value.hasAttribute('data-baseline') && !value.hasAttribute('data-baseline-cramped') };
  }),
}), CARDS);

run(async () => {
  const browser = await launch();
  try {
    for (const language of ['tr', 'en']) for (const testCase of CASES) {
      const page = await open(browser, language, testCase);
      let shown = 0, aside = 0;
      try {
        for (const width of WIDTHS) for (const height of HEIGHTS) {
          await page.setViewportSize({ width, height });
          await settle(page);
          const box = await measure(page);
          const name = `${language} ${testCase.values} ${testCase.state} ${width}x${height}`;
          // Three cards side by side in this whole band; the tabbed layout starts at 900 px.
          assert.equal(box.tabbed, false, `${name}: the overview is tabbed`);
          assert.ok(box.page.scrollWidth <= box.page.width, `${name}: the page scrolls sideways (${box.page.scrollWidth} > ${box.page.width})`);
          for (const card of box.cards) {
            const where = `${name} ${card.card} "${card.text}" at ${card.font}`;
            assert.ok(card.scrollWidth <= card.clientWidth,
              `${where}: the card scrolls sideways (${card.scrollWidth} > ${card.clientWidth})`);
            assert.ok(card.valueScroll <= card.valueClient,
              `${where}: the number runs out of its box (${card.valueScroll} > ${card.valueClient})`);
            // The usual values leave room for the ruler: it stays beside the number.
            if (testCase.values === 'fixture') assert.ok(card.shown, `${where}: the baseline ruler stepped aside`);
            if (card.shown) shown++; else aside++;
          }
        }
      } finally { await page.close(); }
      console.log(`PASS ${language} ${testCase.values} values, ${testCase.state}: ${WIDTHS.length * HEIGHTS.length} sizes, no card scrolls sideways (mark shown on ${shown} card samples, stepped aside on ${aside})`);
    }
  } finally { await browser.close(); }
});
