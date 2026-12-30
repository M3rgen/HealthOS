// Exercise a real poll with invented values. No animation on the initial paint, missing
// data, identical updates or when the user requests less motion. The number never depends on the
// animation's own files: blocked or late, the cards show the current value; under reduced motion the
// files are not even requested. The moving digits end on the baseline of the text beside them.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run, showCard, until } = require('./lib.cjs');
const { mock, contained } = require('./helpers/accessibility.cjs');

const source = fs.readFileSync(path.join(__dirname, '../../app/core/security_headers.py'), 'utf8');
const policy = source.split('APP_POLICY = (')[1].split(')\n')[0];
const directives = [...policy.matchAll(/^\s+"([^"]+)",/gm)].map(match => match[1]);
directives.push(`connect-src 'self' blob: ws://${new URL(BASE).host}`);
const initial = { steps: 9876, sleep_seconds: 24060, resting_bpm: 75 };
const changed = { steps: 12345, sleep_seconds: 29640, resting_bpm: 68 };

const texts = { [initial.steps]: ['9.876', '6 sa 41 dk', '75 atım/dk'], [changed.steps]: ['12.345', '8 sa 14 dk', '68 atım/dk'] };
const DESKTOP = { width: 1440, height: 900 };
/** The animation's own script and stylesheet, in a production build and on the dev server. */
const flowFile = url => /\/metric-flow[^/]*\.(js|css)$/.exec(new URL(url).pathname)?.[1];

const frames = page => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
const loaded = page => page.waitForFunction(() => customElements.get('number-flow') !== undefined);

/**
 * The overview with the server's policy and invented values. `files` answers the animation's own
 * requests; `hold` stops every transition as it starts (window.held).
 */
async function open(browser, { viewport = DESKTOP, language = 'tr', theme, reducedMotion = 'no-preference', files, hold = false } = {}) {
  const page = await browser.newPage({ viewport, timezoneId: 'UTC', reducedMotion });
  const errors = [], requested = [], failed = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => { const kind = flowFile(request.url()); if (kind) requested.push(kind); });
  page.on('requestfailed', request => { const kind = flowFile(request.url()); if (kind) failed.push(kind); });
  await page.addInitScript(({ language, theme, hold }) => {
    localStorage.setItem('healthos.language', language);
    if (theme) localStorage.setItem('healthos.appearance', JSON.stringify({ theme }));
    window.rolls = [];
    window.held = [];
    window.violations = [];
    document.addEventListener('securitypolicyviolation', event => window.violations.push(event.violatedDirective));
    document.addEventListener('animationsstart', event => {
      const flow = event.target;
      const button = flow.closest('button');
      window.rolls.push([button.parentElement.id, button.textContent, flow.getAttribute('aria-hidden')]);
      // The event comes just before the animations are made.
      if (hold) queueMicrotask(() => flow.shadowRoot.getAnimations().forEach(animation => { animation.pause(); window.held.push(animation); }));
    }, true);
  }, { language, theme, hold });
  await page.clock.setFixedTime(new Date(fx.NOW));
  await mock(page);
  let values = initial;
  await page.route('**/api/dashboard?*', route => {
    const data = fx.dashboard(new URL(route.request().url()).searchParams);
    Object.assign(data.days[0], values);
    return route.fulfill({ json: data });
  });
  await page.route(url => url.pathname === '/', async route => {
    const response = await route.fetch();
    await route.fulfill({ response, headers: { ...response.headers(), 'content-security-policy': directives.join('; ') } });
  });
  if (files) await page.route(url => Boolean(flowFile(url)), route => files(route, flowFile(route.request().url())));
  // A held file can also hold the page's load event.
  await page.goto(BASE, { waitUntil: files ? 'domcontentloaded' : 'load' });
  const number = page.locator('#steps-value button');
  await number.waitFor({ state: 'attached' });
  await showCard(page, 'steps');
  const refresh = async (data, expected) => {
    values = data;
    const response = page.waitForResponse(url => url.url().includes('/api/dashboard?'));
    await page.evaluate(() => document.dispatchEvent(new Event('healthos:retry')));
    await (await response).finished();
    await page.waitForFunction(value => document.querySelector('#steps-value button').textContent === value, expected);
    await frames(page);
  };
  return { page, errors, requested, failed, number, refresh };
}

async function check(browser, viewport, language) {
  const { page, errors, number, refresh } = await open(browser, { viewport, language });
  await loaded(page);
  const en = language === 'en';
  const original = en ? '9,876' : '9.876';
  const next = en ? '12,345' : '12.345';
  await number.focus();
  await refresh(initial, original);
  assert.deepEqual(await page.evaluate(() => window.rolls), []);
  await refresh(changed, next);
  await page.waitForFunction(() => window.rolls.length > 0);
  assert.equal(await number.getAttribute('aria-description'), next);
  assert(await number.evaluate(el => document.activeElement === el));
  await contained(page);
  await page.waitForFunction(() => !document.querySelector('.metric-flow'));
  const rolls = await page.evaluate(() => window.rolls);
  assert.deepEqual(rolls.filter(row => row[0] === 'steps-value'), [['steps-value', next, 'true']]);
  if (viewport.width > 900) {
    assert.equal(rolls.filter(row => row[0] === 'sleep-value').length, 2);
    assert.deepEqual(rolls.find(row => row[0] === 'heart-value'), ['heart-value', '68 atım/dk', 'true']);
  }
  assert.equal(await page.locator('#sleep-value').textContent(), en ? '8 h 14 min' : '8 sa 14 dk');
  await refresh(changed, next);
  // Dropping or adding the hours leaves the 14 minutes unchanged. Do not roll
  // the previous hour into the minute field or vice versa.
  await refresh({ ...changed, sleep_seconds: 840 }, next);
  assert.equal(await page.locator('#sleep-value').textContent(), en ? '14 min' : '14 dk');
  await refresh(changed, next);
  await refresh({ steps: null, sleep_seconds: null, resting_bpm: null }, '—');
  await refresh(initial, original);
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await refresh(changed, next);
  assert.deepEqual(await page.evaluate(() => window.rolls), rolls);
  assert.deepEqual(await page.evaluate(() => window.violations), []);
  assert.deepEqual(errors, []);
  await contained(page);
  await page.close();
}

/** The three cards show these values as plain, visible text, and nothing has rolled. */
async function isPlain({ page }, values, where) {
  const shown = await page.evaluate(() => ['steps', 'sleep', 'heart'].map(key => {
    const button = document.querySelector(`#${key}-value button`);
    return button.checkVisibility({ opacityProperty: true, visibilityProperty: true }) && !button.firstElementChild ? button.textContent : `not plain: ${button.innerHTML}`;
  }));
  assert.deepEqual(shown, texts[values.steps], `${where}: the current numbers, as plain text`);
  assert.deepEqual(await page.evaluate(() => window.rolls), [], `${where}: nothing rolls`);
}

async function pollsPlain(view, values, where) {
  const [steps] = texts[values.steps];
  await view.refresh(values, steps).catch(error => { throw new Error(`${where}: the steps card does not show ${steps}: ${error.message}`); });
  await isPlain(view, values, where);
}

/** One of the two files never arrives, or arrives after the value has changed. */
async function withoutFile(browser, kind, late) {
  const where = `${kind} ${late ? 'late' : 'blocked'}`;
  let release;
  const arrival = new Promise(resolve => { release = resolve; });
  const view = await open(browser, { files: async (route, file) => {
    if (file === kind && !late) return route.abort('failed');
    if (file === kind) await arrival;
    return route.continue();
  } });
  const { page, errors, requested, failed, refresh } = view;
  // First the numbers of the first paint, once the file is known to be missing; then two polls.
  await until(() => (late ? requested : failed).includes(kind), `${where}: the page asks for the file`);
  await frames(page);
  for (const [i, values] of [initial, changed, initial].entries()) await (i ? pollsPlain : isPlain)(view, values, where);
  if (late) {
    release();
    await loaded(page);
    await frames(page);
    assert.deepEqual(await page.evaluate(() => window.rolls), [], `${where}: its arrival does not replay an old change`);
    await refresh(changed, texts[changed.steps][0]);
    await page.waitForFunction(() => window.rolls.length > 0);
  }
  assert.deepEqual(errors, [], where);
  await page.close();
}

async function reducedMotion(browser) {
  const view = await open(browser, { reducedMotion: 'reduce' });
  for (const values of [changed, initial, changed]) await pollsPlain(view, values, 'reduced motion');
  await view.page.waitForLoadState('networkidle');
  assert.deepEqual(view.requested, [], 'reduced motion: the animation files are not requested');
  assert.deepEqual(view.errors, []);
  await view.page.close();
}

/** Lowest edges of the resting characters, and how far each moving digit's baseline is from its line's. */
const baselines = page => page.evaluate(() => ['steps', 'sleep', 'heart'].map(key => {
  const button = document.querySelector(`#${key}-value button`);
  const baseline = (parent, before) => {
    const probe = document.createElement('span');
    probe.style.cssText = 'display: inline-block; width: 0; height: 0';
    parent.insertBefore(probe, before);
    const y = probe.getBoundingClientRect().bottom;
    probe.remove();
    return y;
  };
  const line = baseline(button, null);
  const bottoms = [];
  const walker = document.createTreeWalker(button, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) for (let i = 0; i < node.length; i++) {
    const range = document.createRange();
    range.setStart(node, i);
    range.setEnd(node, i + 1);
    if (node.data[i].trim()) bottoms.push(range.getBoundingClientRect().bottom);
  }
  const digits = [...button.querySelectorAll('number-flow')].flatMap(flow => [...flow.shadowRoot.querySelectorAll('.digit:not([inert]) > .digit__num:not([inert])')]);
  return { key, line, spread: Math.max(...bottoms) - Math.min(...bottoms), off: digits.map(digit => baseline(digit, digit.firstChild) - line) };
}));

/** @param {string} theme @param {string} font the first family of the theme's card numbers */
async function onBaseline(browser, theme, font) {
  const { page, errors, refresh } = await open(browser, { theme, hold: true });
  await loaded(page);
  await page.evaluate(() => document.fonts.ready);
  // Engines write the same family with and without quotes.
  const family = await page.locator('#steps-value').evaluate(el => getComputedStyle(el).fontFamily.split(',')[0].replace(/["']/g, '').trim());
  assert.equal(family, font, `${theme}: its own font`);
  const even = (cards, when) => cards.forEach(({ key, spread }) => assert.ok(spread < .1, `${theme} ${key} ${when}: digits and unit on one line, ${spread} px apart`));
  even(await baselines(page), 'at rest');
  await refresh(changed, texts[changed.steps][0]);
  await page.evaluate(() => window.held.forEach(animation => { animation.currentTime = animation.effect.getComputedTiming().endTime - .01; }));
  const end = await baselines(page);
  assert.deepEqual(end.map(({ off }) => off.length), [5, 3, 2], `${theme}: every changed field is moving`);
  for (const { key, off } of end) for (const gap of off) assert.ok(Math.abs(gap) < .1, `${theme} ${key} at the end of the transition: a digit is ${gap.toFixed(2)} px off the baseline`);
  await page.evaluate(() => window.held.forEach(animation => animation.finish()));
  await page.waitForFunction(() => !document.querySelector('.metric-flow'));
  const rest = await baselines(page);
  even(rest, 'at rest again');
  rest.forEach(({ key, line }, i) => assert.ok(Math.abs(line - end[i].line) < .1, `${theme} ${key}: the line moves ${line - end[i].line} px when the transition ends`));
  assert.deepEqual(errors, []);
  await page.close();
}

run(async () => {
  const browser = await launch();
  try {
    await check(browser, { width: 1440, height: 900 }, 'tr');
    await check(browser, { width: 390, height: 844 }, 'en');
    console.log('PASS metric flow: poll, layout, localized text, focus, missing values, reduced motion and CSP');
    for (const kind of ['js', 'css']) for (const late of [false, true]) await withoutFile(browser, kind, late);
    console.log('PASS metric flow: with its script or stylesheet blocked or late, the cards show the current numbers');
    await reducedMotion(browser);
    console.log('PASS metric flow: reduced motion never requests the animation files');
    for (const [theme, font] of [['nil', 'Inter Variable'], ['fosfor', 'ui-monospace'], ['baski', 'Georgia']]) await onBaseline(browser, theme, font);
    console.log('PASS metric flow: digits on the baseline of their line at rest and at the end, in Nil, Fosfor and Baskı');
  } finally { await browser.close(); }
});
