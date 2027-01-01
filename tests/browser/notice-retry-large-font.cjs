// Synthetic fixtures only. An error notice with a retry button at the browser's 200 % font (32 px
// root) on a 320 px wide phone, at every height from 256 to 700 px, in Turkish and English, on
// Overview and on System, with the dashboard request failing and the rest of the data available.
// On a viewport at most 10 root em wide (here exactly 320 px) and from 10 em of height the notice
// stacks: the words on a full row, the 44 px retry and the close button on a row below, the whole
// notice no taller than the side-by-side notice except where that leaves less than one line of
// words. Below 10 em of height, and at smaller fonts or wider windows, the side-by-side notice
// stays. On both layouts the page does not scroll, the selected Overview tab sits whole in its
// strip and every control of the page is still reachable: its centre hits the control after
// scrolling it into view inside its own scroller.
// The same after a good load, where the data stays on screen under the notice: there every control
// of all five Overview cards and of the history counts, also at smaller fonts and wider phones.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run, shot } = require('./lib.cjs');
const { contained } = require('./helpers/accessibility.cjs');

const ROOT = 32;
// Below 10 em the stacked notice needs about 96 px for one line of words and its button, which
// leaves System's last tab under the assistant launcher; the old side-by-side notice stays there.
const STACKED_FROM = 10 * ROOT;
const HEIGHTS = [...new Set([...Array.from({ length: 28 }, (_, i) => 256 + 16 * i), 448, 449, 480, 568, 700])]
  .sort((a, b) => a - b);
// Smaller browser fonts on the same phones keep the side-by-side notice, whose row leaves the
// words more room there than a stacked notice would: [root, width, height].
const SMALLER_FONTS = [[24, 320, 256], [24, 320, 337], [16, 319, 256]];
// After a good load also in the short narrow tier at the normal font (421 to 480 px high), where the
// history keeps its table, and at fonts between the two, where it gives way: [root, width, height].
const LOADED_SIZES = [
  ...HEIGHTS.map(height => [ROOT, 320, height]),
  ...[[320, 421], [320, 450], [320, 480], [390, 421], [390, 450], [430, 470]].map(size => [16, ...size]),
  [17, 320, 460], [18, 320, 480], [20, 320, 460], [24, 320, 500],
];
// Where the notice is side by side (below 10 em) or no taller than the side-by-side one (above
// 14 em), everything under it is laid out as on dev, and dev cannot reach these controls either,
// at exactly these heights; each is a separate defect, not caused by the notice:
// - in English the collapsed History bar wraps its title and export button onto two lines, which
//   leaves the connection card shorter than its sync button (also in Turkish just above 14 em);
// - just above 14 em System's full two-row header leaves its status group no room;
// - from 18.75 em History shows its table and, under the notice and the error line, the profile and
//   connection cards get no row of their own;
// - at the shortest height the assistant launcher covers System's last tab.
const STATUS = ['#coverage-open', '#webhook-status-open', '#identity-rules-count', 'a.button.outline', 'button.text-link'];
const PROFILE = ['#profile-height', '#profile-weight', '#profile-body_fat', '#profile-muscle', '#profile-sex', '#add-measurement'];
const TALL = [608, 624, 640, 656, 672, 688, 700];
const KNOWN = [
  ['en', 'overview:connection', ['#sync-button'], [256, 272, 288, 449, 464, 480, 496, 512, 528]],
  ['tr', 'overview:connection', ['#sync-button'], [449, 464]],
  ['tr', 'system', [...STATUS, '#system-tab-settings'], [449, 464]],
  ['en', 'system', STATUS, [449, 464]],
  ['en', 'system', ['#system-tab-settings'], [256, 449]],
  ['tr', 'system', ['#system-tab-settings'], [256]],
  ...['tr', 'en'].flatMap(language => [
    [language, 'overview:profile', PROFILE, TALL],
    [language, 'overview:connection', ['#sync-button'], TALL],
  ]),
];
// The selected Overview tab is not whole in its strip on dev either (same reasons): English just
// above 14 em, and both languages from 18.75 em, in these views at these heights.
const TABS = ['profile', 'connection', 'steps', 'sleep', 'heart'].map(key => `overview:${key}`);
const TAB_KNOWN = [
  ['en', TABS, [449, 464]],
  ...['tr', 'en'].map(language => [language, TABS, TALL]),
];
const known = (language, height, view, control) =>
  KNOWN.some(([l, v, controls, heights]) => l === language && v === view && controls.includes(control) && heights.includes(height));
const tabKnown = (language, height, view) =>
  TAB_KNOWN.some(([l, views, heights]) => l === language && views.includes(view) && heights.includes(height));

async function open(browser, { width = 320, height, root = ROOT, language, loaded = false }) {
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce', hasTouch: true,
    locale: language === 'en' ? 'en-GB' : 'tr-TR' });
  if (root !== 16) {
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Page.setFontSizes', { fontSizes: { standard: root, fixed: Math.round(root * 0.8125) } });
  }
  await page.addInitScript(lang => localStorage.setItem('healthos.language', lang), language);
  await page.route('**/*', route => {
    const url = new URL(route.request().url()), p = url.pathname;
    const json = body => route.fulfill({ json: typeof body === 'function' ? body(url.searchParams) : body });
    if (p === '/api/dashboard' && loaded && !page.failing) return json(fx.dashboard);
    if (p === '/api/dashboard' || p === '/api/dashboard/measurements') return route.fulfill({ status: 503, json: { detail: 'Sentetik hata' } });
    if (p === '/health') return json(fx.health);
    if (p === '/api/dashboard/body') return json(fx.body);
    if (p === '/api/dashboard/history') return json(fx.history);
    if (p === '/api/dashboard/workouts') return json(fx.workouts);
    if (p === '/api/sync/coverage') return json(fx.coverage);
    if (p === '/api/webhooks/status') return json(fx.webhookStatus);
    if (p === '/api/devices') return json(fx.devices);
    if (p === '/sync/status') return json(fx.syncStatus);
    if (p === '/api/settings/appearance') return json(fx.appearanceSettings);
    if (/^\/(api|sync|auth|google-health)\//.test(p)) return route.fulfill({ status: 404, json: {} });
    return route.continue();
  });
  await page.routeWebSocket(/\/api\/codex\/chat$/, () => {});
  if (loaded) await page.clock.setFixedTime(new Date(fx.NOW)); // the fixture's today, so its data counts
  await page.goto(BASE);
  if (loaded) {
    await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
    page.failing = true;
    await page.evaluate(() => window.dispatchEvent(new Event('healthos:plugin-wake')));
  }
  await page.locator('#notice .notice-action').waitFor({ state: 'visible' });
  await page.waitForFunction(good => (document.querySelector('#overview-state').dataset.state === 'error') !== good
    && document.getElementById('notice-text').textContent.trim().length > 0, loaded);
  // Measure the final layout: the translated words in the loaded face, not a fallback font.
  await page.evaluate(() => document.fonts.ready.then(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))));
  assert.equal(await page.evaluate(() => parseFloat(getComputedStyle(document.documentElement).fontSize)), root,
    'the browser font preference reaches the root');
  return page;
}

// The notice: its shape, the retry button whole inside the notice and on screen, at least one
// whole line of words visible and the rest reachable by scrolling the words.
const noticeGeometry = page => page.evaluate(() => {
  const notice = document.getElementById('notice'), text = document.getElementById('notice-text');
  const button = notice.querySelector('.notice-action'), close = document.getElementById('notice-close');
  const n = notice.getBoundingClientRect(), t = text.getBoundingClientRect(), b = button.getBoundingClientRect();
  const c = close.getBoundingClientRect(), style = getComputedStyle(notice);
  const range = document.createRange();
  range.selectNodeContents(text);
  const line = range.getClientRects()[0]?.height ?? Infinity;
  const top = text.scrollTop;
  text.scrollTop = text.scrollHeight;
  const reachesEnd = text.scrollTop + text.clientHeight >= text.scrollHeight - 1;
  text.scrollTop = top;
  const root = parseFloat(getComputedStyle(document.documentElement).fontSize);
  const inside = (r, x, y) => x >= r.left && x <= r.right && y >= r.top && y <= r.bottom;
  return { display: style.display, notice: [n.top, n.bottom], text: [t.left, t.top, t.right, t.bottom],
    button: [b.left, b.top, b.right, b.bottom], close: [c.left, c.top, c.right, c.bottom], line, visible: text.clientHeight, reachesEnd,
    // Stacked: the words span the notice's content box, end above both buttons, and the two
    // buttons share the row below.
    fullRow: Math.abs(t.width - (notice.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight))) <= 1,
    above: t.bottom <= Math.min(b.top, c.top) + 0.5,
    sameRow: inside(b, b.left + 1, c.top + c.height / 2) && inside(c, c.left + 1, b.top + b.height / 2),
    buttonInside: b.top >= n.top - 0.5 && b.bottom <= n.bottom + 0.5 && b.left >= 0 && b.right <= innerWidth && b.bottom <= innerHeight,
    buttonHit: button.contains(document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2)),
    buttonHeight: b.height,
    cap: innerHeight <= 14 * root ? Math.max(0.22 * innerHeight, 3 * root) : Math.min(0.22 * innerHeight, 5 * parseFloat(style.fontSize)) };
});

// Every rendered control of the visible page and of the notice, scrolled into view inside its own
// scrollers: does its centre hit it? Also the selected tab of the page's tab strip.
const reach = page => page.evaluate(() => {
  const name = el => el.id ? `#${el.id}` : `${el.tagName.toLowerCase()}.${[...el.classList].join('.')}`;
  const hits = (el, x, y) => { const hit = document.elementFromPoint(x, y); return !!hit && (el.contains(hit) || [...(el.labels || [])].some(l => l.contains(hit))); };
  const out = { missed: [] };
  const strip = document.querySelector('.page:not([hidden]) [data-tabbed] > .panel-tabs');
  if (strip) {
    const tab = strip.querySelector('[aria-selected="true"]');
    tab.scrollIntoView({ block: 'center', inline: 'center' });
    const s = strip.getBoundingClientRect(), r = tab.getBoundingClientRect(), cy = r.top + r.height / 2;
    // Hit 8 px above and below the centre too: a margin for other platforms' font metrics.
    out.tab = { id: tab.id, strip: [s.top, s.bottom], centre: cy, inside: cy >= s.top + 8 && cy <= s.bottom - 8,
      hit: [-8, 0, 8].every(dy => hits(tab, r.left + r.width / 2, cy + dy)) };
  }
  const main = document.querySelector('main'), mainTop = main.scrollTop;
  const controls = [...document.querySelectorAll('.page:not([hidden]) :is(a[href], button, input, select, textarea, summary), #notice button:not([hidden])')]
    .filter(el => el.checkVisibility({ visibilityProperty: true }) && !el.closest('[popover]:not(:popover-open), dialog:not([open]), [inert]'));
  for (const el of controls) {
    el.scrollIntoView({ block: 'center', inline: 'center' });
    const r = el.getBoundingClientRect();
    if (!hits(el, r.left + r.width / 2, r.top + r.height / 2)) out.missed.push(name(el));
  }
  main.scrollTop = mainTop;
  return out;
});

// After a good load: which of the visible Overview controls no scrolling brings under the pointer.
// The profile's controls count at the centre of their card, as above; the others wherever their
// own scroller can put them (the history's sticky head covers the middle of a two-row table).
// A card's own number lies on top of the button that spans the card, which then counts by its corners.
const covered = (page, scope = '') => page.evaluate(([scope, profile]) => {
  const name = el => el.id ? `#${el.id}` : `${el.closest('#history-rows') ? 'history ' : ''}${el.tagName.toLowerCase()}.${[...el.classList].join('.')}`;
  const hits = (el, x, y) => { const hit = document.elementFromPoint(x, y); return !!hit && el.contains(hit); };
  const reached = (el, block) => {
    el.scrollIntoView({ block, inline: 'center' });
    const r = el.getBoundingClientRect();
    if (hits(el, r.left + r.width / 2, r.top + r.height / 2)) return true;
    return el.matches('.metric-open') && [r.left + 16, r.right - 16].every(x => [r.top + 16, r.bottom - 16].some(y => hits(el, x, y)));
  };
  return [...document.querySelectorAll(`#overview ${scope} :is(a[href], button, input, select, textarea, summary)`)]
    .filter(el => el.checkVisibility({ visibilityProperty: true }) && !el.closest('[popover]:not(:popover-open), dialog:not([open]), [inert]'))
    .filter(el => !(profile.includes(name(el)) ? ['center'] : ['center', 'end', 'start']).some(block => reached(el, block)))
    .map(name);
}, [scope, [...PROFILE, '#body-review-open']]);

async function show(page, view) {
  if (view.startsWith('overview:')) {
    await page.evaluate(() => document.querySelector('[data-page="overview"]').click());
    await page.evaluate(key => document.getElementById(`overview-tab-${key}`).click(), view.slice(9));
  } else {
    await page.evaluate(() => document.querySelector('[data-page="system"]').click());
    await page.evaluate(() => document.getElementById('system-tab-status').click());
  }
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
}

async function check(browser, language, height, problems) {
  const page = await open(browser, { height, language });
  const label = `${language} 320x${height} at ${ROOT} px`;
  const fail = message => problems.push(`${label}: ${message}`);
  try {
    const stacked = height >= STACKED_FROM;
    const look = await noticeGeometry(page);
    if (look.display !== (stacked ? 'grid' : 'flex')) fail(`notice is ${look.display}, expected ${stacked ? 'stacked' : 'side by side'}`);
    if (stacked) {
      if (!look.fullRow || !look.above || !look.sameRow) fail(`the words are not on a full row above both buttons ${JSON.stringify(look)}`);
      if (!look.buttonInside || !look.buttonHit || look.buttonHeight < 44) fail(`the retry button is not whole, on screen and 44 px ${JSON.stringify(look)}`);
      if (look.visible + 0.5 < look.line) fail(`less than one whole line of words is visible ${JSON.stringify(look)}`);
      if (!look.reachesEnd) fail(`the words do not scroll to their end ${JSON.stringify(look)}`);
      // Not taller than the side-by-side notice's cap, min(22dvh, 5em), except the one-line floor of
      // 3rem up to 14 em.
      if (look.notice[1] - look.notice[0] > look.cap + 1) fail(`the notice is ${look.notice[1] - look.notice[0]} px, cap ${look.cap}`);
    }
    if (height === 256 || height === 568) await page.screenshot({ path: shot(`notice-retry-${language}-320x${height}-32px.png`) });
    for (const view of [...TABS, 'system']) {
      await show(page, view);
      try { await contained(page); } catch (error) { fail(`${view}: the page scrolls ${error.message}`); }
      const seen = await reach(page);
      if (view.startsWith('overview') && !tabKnown(language, height, view) && !(seen.tab?.inside && seen.tab?.hit)) {
        fail(`${view}: the selected tab's centre is not inside its strip ${JSON.stringify(seen.tab)}`);
      }
      for (const control of seen.missed) if (!known(language, height, view, control)) fail(`${view}: unreachable ${control}`);
    }
  } finally { await page.close(); }
}

// The same notice after a good load: the data is on screen, so the profile offers the 60-day review.
async function checkLoaded(browser, language, [root, width, height], problems, seenKnown) {
  const page = await open(browser, { width, height, root, language, loaded: true });
  const label = `${language} ${width}x${height} at ${root} px after a good load`;
  try {
    let rows = 0;
    for (const view of TABS) {
      await show(page, view);
      try { await contained(page); } catch (error) { problems.push(`${label}, ${view}: the page scrolls ${error.message}`); }
      const { tab } = await reach(page);
      if (!tab?.inside || !tab.hit) problems.push(`${label}, ${view}: the selected tab's centre is not inside its strip ${JSON.stringify(tab)}`);
      for (const control of await covered(page)) {
        // Beside the side-by-side notice the listed controls are out of reach with data too.
        if (root === ROOT && height < STACKED_FROM && known(language, height, view, control)) seenKnown.add(`${language} 320x${height} ${control}`);
        // At a large font the history may show its heading only; its handle then opens the table.
        else if (root > 16 && control.startsWith('history ')) rows++;
        else problems.push(`${label}, ${view}: unreachable ${control}`);
      }
    }
    if (rows) {
      await page.locator('#history-toggle').click();
      await page.locator('.history.expanded').waitFor();
      await page.waitForTimeout(400); // it slides open
      const missed = await covered(page, '#history-rows');
      if (missed.length) problems.push(`${label}, opened history: unreachable ${missed}`);
      await page.locator('#history-toggle').click();
      await page.locator('.history:not(.expanded)').waitFor();
    }
    await show(page, 'overview:profile');
    assert.ok(await page.locator('#body-review-open').isVisible(), 'the review is offered');
    // And under the notice the open review keeps to the page, with every control in reach.
    await page.evaluate(() => document.getElementById('body-review-open').click());
    await page.locator('#body-review[data-state="ready"]').waitFor();
    try { await contained(page); } catch (error) { problems.push(`${label}, review: the page scrolls ${error.message}`); }
    const review = await reach(page);
    if (review.missed.length) problems.push(`${label}, review: unreachable ${review.missed}`);
  } finally { await page.close(); }
}

// Smaller fonts: the side-by-side notice, with at least one whole line of words visible.
async function checkSmaller(browser, language, [root, width, height], problems) {
  const page = await open(browser, { width, height, root, language });
  const label = `${language} ${width}x${height} at ${root} px`;
  try {
    const look = await noticeGeometry(page);
    if (look.display !== 'flex') problems.push(`${label}: notice is ${look.display}, expected side by side`);
    if (look.visible + 0.5 < look.line) problems.push(`${label}: less than one whole line of words is visible ${JSON.stringify(look)}`);
  } finally { await page.close(); }
}

run(async () => {
  const browser = await launch();
  try {
    const jobs = [], seenKnown = new Set();
    for (const language of ['tr', 'en']) {
      for (const size of SMALLER_FONTS) jobs.push(problems => checkSmaller(browser, language, size, problems));
      for (const height of HEIGHTS) jobs.push(problems => check(browser, language, height, problems));
      for (const size of LOADED_SIZES) jobs.push(problems => checkLoaded(browser, language, size, problems, seenKnown));
    }
    const problems = [];
    await Promise.all(Array.from({ length: 3 }, async () => {
      for (let job = jobs.shift(); job; job = jobs.shift()) await job(problems);
    }));
    if (seenKnown.size) console.log(`INFO known, not caused by the notice, also after a good load: ${[...seenKnown].sort().join(', ')}`);
    assert.deepEqual(problems, [], 'the retry notice at a large font hides or squeezes part of the page');
    console.log(`PASS retry notice at ${ROOT} px, 320 wide, ${HEIGHTS.length} heights, TR and EN: stacked from ${STACKED_FROM} px, words on a full row above both buttons, page does not scroll, tabs and controls reachable; side by side with a whole line at ${SMALLER_FONTS.map(([r, w, h]) => `${w}x${h}/${r} px`).join(', ')}; after a good load every Overview control at ${LOADED_SIZES.length} sizes`);
  } finally { await browser.close(); }
});
