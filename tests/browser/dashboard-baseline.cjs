// The baseline is an independent dashboard read. All values and responses are synthetic.
// The cards show it as a small mark beside the number (baseline.css draws it as the number's
// ::after); the sentence stays in a hidden line that the card's history button names as its
// description, and the history dialog shows the whole baseline.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run, shot } = require('./lib.cjs');

const past = '2026-10-15';
const endpoint = '/api/dashboard/baseline';
const CARDS = ['steps', 'sleep', 'heart'];
const pluginSelection = { source: 'OTHER.1234567890abcdef', provider: 'OTHER.fedcba0987654321' };
const directGarmin = { source: 'GARMIN', provider: 'GARMIN' };

function tiedHrv(reply) {
  const name = 'X-HealthOS-Baseline-Rows';
  const indices = JSON.parse(reply.headers[name]);
  const index = indices.hrv_ms;
  const winner = reply.json.rows[index];
  const other = { ...winner, definition: 'daily_rmssd', percentile: 0,
    statistics: { ...winner.statistics, median: 79 } };
  Object.assign(winner, { definition: 'deep_sleep_rmssd', percentile: 100,
    statistics: { ...winner.statistics, median: 35 } });
  reply.json.rows.splice(index, 0, other);
  reply.headers[name] = JSON.stringify(Object.fromEntries(
    Object.entries(indices).map(([metric, i]) => [metric, i < index ? i : i + 1])
  ));
}

function mixedSteps(reply) {
  const name = 'X-HealthOS-Baseline-Rows';
  const indices = JSON.parse(reply.headers[name]);
  const row = reply.json.rows[indices.steps];
  reply.json.rows[indices.steps] = { ...row, provider: 'GOOGLE', percentile: 5 };
  indices.steps = reply.json.rows.push({
    ...row, ...directGarmin, percentile: 95,
  }) - 1;
  reply.headers[name] = JSON.stringify(indices);
  Object.assign(reply.json, { basis: 'streams', not_comparable: {} });
}

async function open(browser, { language = 'tr', scenario = 'ready', viewport = { width: 1920, height: 1080 }, forcedColors } = {}) {
  const page = await browser.newPage({ viewport, hasTouch: viewport.width <= 900, timezoneId: 'UTC', reducedMotion: 'reduce', ...(forcedColors ? { forcedColors } : {}) });
  await page.addInitScript(lang => localStorage.setItem('healthos.language', lang), language);
  await page.clock.setFixedTime(new Date(fx.NOW));
  await page.routeWebSocket(/\/api\/codex\/chat$/, socket => socket.close({ code: 1008 }));
  await page.route('**/*', route => {
    const { pathname, searchParams } = new URL(route.request().url());
    const json = body => route.fulfill({ json: body });
    if (pathname === '/health') return json(fx.health);
    if (pathname === '/api/dashboard') {
      const dashboard = fx.dashboard(searchParams);
      if (scenario === 'equal-hrv' && dashboard.end_date === past) dashboard.days[0].hrv_ms = 50;
      if (scenario === 'mixed-direct') Object.assign(dashboard.days[0].sources.steps.selected, directGarmin);
      if (scenario === 'not-comparable') {
        dashboard.days[0].steps = 913;
        dashboard.days[0].sources.steps = { source: 'EXAMPLE_SENSOR', label: 'Synthetic', alternatives: [], selected: pluginSelection };
      }
      if (scenario === 'mismatch') {
        const day = dashboard.days[0];
        day.sources.steps = { source: 'GARMIN', label: 'Garmin', alternatives: [], selected: directGarmin };
      }
      return json(dashboard);
    }
    if (pathname === '/api/dashboard/history') return json(fx.history(searchParams));
    if (pathname === endpoint) {
      if (scenario === '503') return route.fulfill({ status: 503, json: {} });
      const cached = fx.dashboard(searchParams);
      if (scenario === 'equal-hrv' && cached.end_date === past) cached.days[0].hrv_ms = 50;
      if (scenario === 'mixed-direct') Object.assign(cached.days[0].sources.steps.selected, directGarmin);
      if (scenario === 'mismatch') {
        cached.days[0].sources.steps.selected = { source: 'GARMIN', provider: 'GOOGLE' };
      }
      const reply = fx.baselineReply(searchParams, cached);
      const result = reply.json;
      if (scenario === 'equal-hrv' && result.date === past) tiedHrv(reply);
      if (scenario === 'mixed-direct' && result.date === past) mixedSteps(reply);
      if (scenario === 'history-budget' && result.date === past) {
        const name = 'X-HealthOS-Baseline-Rows';
        const indices = JSON.parse(reply.headers[name]);
        const removed = indices.steps;
        result.rows.splice(removed, 1);
        delete indices.steps;
        reply.headers[name] = JSON.stringify(Object.fromEntries(
          Object.entries(indices).map(([metric, i]) => [metric, i < removed ? i : i - 1])
        ));
        Object.assign(result, {
          basis: 'streams',
          selection_key: cached.selection_key,
          not_comparable: { steps: 'input_budget_exceeded' },
        });
      }
      if (scenario === 'insufficient') Object.assign(result.rows.find(row => row.metric === 'steps'), {
        state: 'insufficient', support_days: 20, eligible: false, percentile: null, robust_z: null,
      });
      return route.fulfill(reply);
    }
    if (/^\/(api|sync|auth|google-health)\//.test(pathname)) return route.fulfill({ status: 404, json: {} });
    return route.continue();
  });
  const fetched = page.waitForResponse(response => new URL(response.url()).pathname === endpoint);
  await page.goto(BASE);
  const response = await fetched;
  if (scenario === 'not-comparable' || scenario === 'mismatch') {
    const { searchParams } = new URL(response.request().url());
    const board = fx.dashboard(searchParams);
    const shown = Object.fromEntries(Object.entries(board.days[0].sources)
      .filter(([, details]) => details.selected).map(([metric, details]) => [metric, details.selected]));
    shown.steps = scenario === 'not-comparable' ? pluginSelection : directGarmin;
    assert.equal(searchParams.get('selection_key'), board.selection_key);
    assert.deepEqual(JSON.parse(searchParams.get('displayed_sources')), shown);
    assert.equal((await response.json()).not_comparable.steps,
      scenario === 'not-comparable' ? 'plugin_reader_not_cached' : 'displayed_selection_changed');
  }
  return page;
}

// On a phone the baseline can arrive while another overview tab is shown: the mark is painted in
// a hidden card and first laid over by the size observer in the frame after its tab is chosen.
// Focus that lands before that frame (here in the same task) still finds the button laid over
// the mark, never an empty box.
async function markFocusedOnReveal(browser) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, timezoneId: 'UTC', reducedMotion: 'reduce' });
  try {
    await page.clock.setFixedTime(new Date(fx.NOW));
    await page.routeWebSocket(/\/api\/codex\/chat$/, socket => socket.close({ code: 1008 }));
    let release;
    const held = new Promise(resolve => { release = resolve; });
    await page.route('**/*', async route => {
      const { pathname, searchParams } = new URL(route.request().url());
      if (pathname === '/health') return route.fulfill({ json: fx.health });
      if (pathname === '/api/dashboard') return route.fulfill({ json: fx.dashboard(searchParams) });
      if (pathname === '/api/dashboard/history') return route.fulfill({ json: fx.history(searchParams) });
      if (pathname === endpoint) {
        await held;
        return route.fulfill(fx.baselineReply(searchParams, fx.dashboard(searchParams)));
      }
      if (/^\/(api|sync|auth|google-health)\//.test(pathname)) return route.fulfill({ status: 404, json: {} });
      return route.continue();
    });
    const asked = page.waitForRequest(request => new URL(request.url()).pathname === endpoint);
    await page.goto(BASE);
    await asked;
    await page.locator('#overview-tab-profile').click();
    await page.locator('.steps-card').waitFor({ state: 'hidden' });
    release();
    await painted(page, 'steps', 'meter');
    await page.locator('#steps-value + .baseline-mark').waitFor({ state: 'attached' });
    assert.equal(await page.locator('#steps-value + .baseline-mark').getAttribute('style'), null,
      'precondition: the mark was painted while its card was hidden');
    const box = await page.evaluate(() => {
      document.getElementById('overview-tab-steps').click();
      const button = /** @type {HTMLButtonElement} */ (document.querySelector('#steps-value + .baseline-mark'));
      button.focus();
      const rect = button.getBoundingClientRect();
      return { focused: document.activeElement === button, width: rect.width, height: rect.height,
        inside: rect.top >= 0 && rect.bottom <= innerHeight && rect.left >= 0 && rect.right <= innerWidth };
    });
    assert.deepEqual({ focused: box.focused, inside: box.inside }, { focused: true, inside: true }, JSON.stringify(box));
    assert.ok(box.width >= 24 && box.height >= 24, JSON.stringify(box));
  } finally { await page.close(); }
}

async function selectPast(page) {
  await page.locator('#header-date').click();
  const fetched = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === endpoint && url.searchParams.get('end_date') === past;
  });
  await page.locator(`[data-date="${past}"]`).click();
  await fetched;
}

async function openHistory(page, card) {
  await page.locator(`.${card}-card .metric-open`).click();
  const detail = page.locator('#metric-baseline');
  await detail.waitFor();
  return detail;
}

const painted = (page, card, mark) => page.waitForFunction(([card, mark]) =>
  document.getElementById(`${card}-value`).getAttribute('data-baseline') === mark, [card, mark]);
const attribute = (page, card, name) => page.locator(`#${card}-value`).getAttribute(name);

// What a screen reader hears for a card: its history button's accessible description and the
// accessible text of the number (Chromium's accessibility tree, through CDP).
async function heard(page, card) {
  const cdp = await page.context().newCDPSession(page);
  try {
    const { nodes } = await cdp.send('Accessibility.getFullAXTree');
    const { result } = await cdp.send('Runtime.evaluate', { expression: `document.querySelector('.${card}-card .metric-open')` });
    const { node } = await cdp.send('DOM.describeNode', { objectId: result.objectId });
    const button = nodes.find(n => n.backendDOMNodeId === node.backendNodeId);
    const value = await cdp.send('Runtime.evaluate', { expression: `document.getElementById('${card}-value')` });
    const strong = await cdp.send('DOM.describeNode', { objectId: value.result.objectId });
    const { nodes: own } = await cdp.send('Accessibility.getPartialAXTree', { backendNodeId: strong.node.backendNodeId, fetchRelatives: false });
    const texts = (own[0].childIds ?? []).map(id => nodes.find(n => n.nodeId === id)?.name?.value ?? '');
    return { description: button?.description?.value ?? '', number: texts.join(' ') };
  } finally { await cdp.detach(); }
}

async function ready(browser) {
  const page = await open(browser);
  try {
    for (const card of CARDS) await painted(page, card, 'meter');
    // Today: the band without a marker (a partial day has no deviation).
    assert.equal(await attribute(page, 'steps', 'data-baseline-mark'), null);
    const after = await page.locator('#steps-value').evaluate(el => getComputedStyle(el, '::after').width);
    assert.equal(after, '8px');
    assert.equal(await page.locator('#steps-baseline').isVisible(), false);
    assert.match(await page.locator('#steps-baseline').textContent(), /Olağan .+–/);
    assert.match((await heard(page, 'steps')).description, /Olağan .+–/);
    const detail = await openHistory(page, 'sleep');
    assert.match(await detail.textContent(), /Yöntem:/);
    assert.match(await detail.textContent(), /Okunan sağlayıcılar: Google Health/);
    await page.locator('[data-history-tab="heart"]').click();
    await detail.waitFor();
    assert.deepEqual(await detail.locator('h4').allTextContents(), ['Dinlenme nabzı', 'HRV', 'SpO₂']);
    await page.locator('#metric-history-close').click();

    await page.locator('#assistant-open').click();
    await page.locator('#assistant-reconnect').waitFor();
    await page.locator('#assistant-close').click();
    await selectPast(page);
    await page.waitForFunction(() => document.getElementById('steps-value').hasAttribute('data-baseline-mark'));
    assert.match(await page.locator('#steps-value').evaluate(el => el.style.getPropertyValue('--baseline-at')), /^\d+(\.\d)?%$/);
    assert.match((await heard(page, 'steps')).description, /Olağan .+–.+ · yüzdelik/);
    assert.equal(await page.locator('#steps-baseline').isVisible(), false);
  } finally { await page.close(); }
}

async function checkScenario(browser, scenario) {
  const page = await open(browser, { scenario, language: scenario === 'english' ? 'en' : 'tr' });
  try {
    if (scenario === '503') {
      await page.waitForFunction(() => document.getElementById('steps-value').textContent !== '—');
      for (const card of CARDS) {
        assert.equal(await attribute(page, card, 'data-baseline'), null);
        assert.equal(await page.locator(`#${card}-baseline`).isVisible(), false);
      }
      assert.equal(await page.locator('#notice').isVisible(), false);
      return;
    }
    if (scenario === 'mismatch') {
      await selectPast(page);
      await painted(page, 'sleep', 'meter');
      assert.equal(await attribute(page, 'steps', 'data-baseline'), null);
      const { description } = await heard(page, 'steps');
      assert.match(description, /kaynak seçimini doğrulayamadı/);
      assert.doesNotMatch(description, /yüzdelik/);
      const detail = await openHistory(page, 'steps');
      assert.match(await detail.textContent(), /kaynak seçimini doğrulayamadı/);
      assert.doesNotMatch(await detail.textContent(), /kişisel dağılımda yüzdelik/);
      return;
    }
    if (scenario === 'english') {
      await painted(page, 'steps', 'meter');
      assert.match(await page.locator('#steps-baseline').textContent(), /^Usual /);
      assert.match((await heard(page, 'steps')).description, /Usual .+–/);
      return;
    }
    await painted(page, 'steps', 'count');
    assert.equal(await attribute(page, 'steps', 'data-baseline-count'), '20/28');
    assert.equal(await page.locator('#steps-value').evaluate(el => el.style.getPropertyValue('--baseline-lo')), '');
    assert.equal(await page.locator('#steps-baseline').textContent(), 'Taban için 20/28 gün');
    // The count beside the number is not read a second time: the description already says it.
    const { description, number } = await heard(page, 'steps');
    assert.doesNotMatch(number, /20\/28/);
    assert.equal(description.match(/20\/28/g)?.length, 1, description);
    assert.match(await (await openHistory(page, 'steps')).textContent(), /Yeterli veri yok.*56 günlük.*20.*28/);
  } finally { await page.close(); }
}

async function notComparable(browser) {
  for (const [language, viewport, message] of [
    ['tr', { width: 1366, height: 768 }, /canlı bir eklentiden geliyor/],
    ['en', { width: 390, height: 844 }, /comes from a live plugin/],
  ]) {
    const page = await open(browser, { language, viewport, scenario: 'not-comparable' });
    try {
      await painted(page, 'sleep', 'meter');
      assert.equal(await page.locator('#steps-value').textContent(), '913');
      assert.equal(await attribute(page, 'steps', 'data-baseline'), null);
      assert.equal(await page.locator('#steps-baseline').isVisible(), false);
      assert.equal(await page.evaluate(() => {
        const root = document.documentElement;
        return root.scrollHeight <= innerHeight && root.scrollWidth <= innerWidth;
      }), true);
      assert.match(await (await openHistory(page, 'steps')).textContent(), message);
    } finally { await page.close(); }
  }
}

async function sameProviderCorrection(browser, sameEvidence = false) {
  const page = await open(browser);
  try {
    await selectPast(page);
    await painted(page, 'steps', 'meter');
    const height = (await page.locator('.steps-card').boundingBox()).height;
    await page.route(/\/api\/dashboard\?/, route => {
      const board = fx.dashboard(new URL(route.request().url()).searchParams);
      board.days[0].steps = 913;
      board.days[0].sources.steps.selected.observation_id = 'b'.repeat(64);
      if (!sameEvidence) board.days[0].sources.steps.selected.evidence_digest = 'b'.repeat(64);
      return route.fulfill({ json: board });
    });
    await page.route(/\/api\/dashboard\/baseline\?/, route => {
      const params = new URL(route.request().url()).searchParams;
      const shown = JSON.parse(params.get('displayed_sources')).steps;
      const cached = fx.dashboard(params);
      const old = cached.days[0].sources.steps.selected;
      assert.equal(shown.observation_id, 'b'.repeat(64));
      assert.equal(shown.evidence_digest, sameEvidence ? old.evidence_digest : 'b'.repeat(64));
      cached.days[0].steps = 517;
      old.observation_id = 'c'.repeat(64);
      if (!sameEvidence) old.evidence_digest = 'c'.repeat(64);
      return route.fulfill(fx.baselineReply(params, cached));
    });
    const fetched = page.waitForResponse(response => new URL(response.url()).pathname === endpoint);
    await page.evaluate(() => window.dispatchEvent(new Event('healthos:plugin-wake')));
    const response = await fetched;
    assert.equal((await response.json()).not_comparable.steps, 'displayed_selection_changed');
    await painted(page, 'steps', null);
    assert.equal(await page.locator('#steps-value').textContent(), '913');
    assert.equal((await page.locator('.steps-card').boundingBox()).height, height);
    const detail = await openHistory(page, 'steps');
    assert.match(await detail.textContent(), /kaynak seçimini doğrulayamadı/);
    assert.doesNotMatch(await detail.textContent(), /517|yüzdelik/);
  } finally { await page.close(); }
}

async function exactHrvHistory(browser) {
  for (const [language, viewport, percentile] of [
    ['tr', { width: 1366, height: 768 }, /yüzdelik 100/],
    ['en', { width: 390, height: 844 }, /percentile 100/],
  ]) {
    const page = await open(browser, { language, viewport, scenario: 'equal-hrv' });
    try {
      await selectPast(page);
      const tab = page.locator('#overview-tab-heart');
      if (await tab.isVisible()) await tab.click();
      const detail = await openHistory(page, 'heart');
      const hrv = detail.locator('h4').filter({ hasText: 'HRV' });
      const lines = await hrv.evaluate(heading => {
        const paragraphs = [];
        for (let next = heading.nextElementSibling; next?.tagName === 'P'; next = next.nextElementSibling) {
          paragraphs.push(next.textContent);
        }
        return paragraphs.join(' ');
      });
      assert.match(lines, /35 ms/);
      assert.match(lines, percentile);
      assert.doesNotMatch(lines, /79 ms|(?:yüzdelik|percentile) 0\b/);
      assert.equal(await page.evaluate(() => {
        const root = document.documentElement;
        return root.scrollHeight <= innerHeight && root.scrollWidth <= innerWidth;
      }), true);
    } finally { await page.close(); }
  }
}

async function directHistoryAfterLegacyRows(browser) {
  for (const [language, viewport, percentile] of [
    ['tr', { width: 1366, height: 768 }, 'yüzdelik'],
    ['en', { width: 390, height: 844 }, 'percentile'],
  ]) {
    const page = await open(browser, { language, viewport, scenario: 'mixed-direct' });
    try {
      await selectPast(page);
      const detail = await openHistory(page, 'steps');
      const lines = await detail.textContent();
      assert.match(lines, new RegExp(`${percentile} 95\\b`));
      assert.doesNotMatch(lines, new RegExp(`${percentile} 5\\b`));
      assert.equal(await page.evaluate(() => {
        const root = document.documentElement;
        return root.scrollHeight <= innerHeight && root.scrollWidth <= innerWidth;
      }), true);
    } finally { await page.close(); }
  }
}

async function pluginComparisonScope(browser) {
  for (const [language, viewport, sentence] of [
    ['tr', { width: 1366, height: 768 }, 'Eklenti okuyucularına yalnızca karttaki değeri doğrulamak için başvurulur ve bu okuyucular karşılaştırmaya katılmaz.'],
    ['en', { width: 390, height: 844 }, 'Plugin readers are consulted only to verify the value on the card and are excluded from the comparison.'],
  ]) {
    const page = await open(browser, { language, viewport });
    try {
      const detail = await openHistory(page, 'steps');
      const lines = await detail.locator('.metric-baseline-scope').allTextContents();
      assert.equal(lines.filter(line => line.includes(sentence)).length, 1);
      assert.equal(lines.filter(line => /Eklenti okuyucuları|Plugin readers/.test(line)).length, 1);
      assert.equal(await page.evaluate(() => {
        const root = document.documentElement;
        return root.scrollHeight <= innerHeight && root.scrollWidth <= innerWidth;
      }), true);
    } finally { await page.close(); }
  }
}

async function budgetCutHistory(browser) {
  for (const viewport of [{ width: 1366, height: 768 }, { width: 390, height: 844 }]) {
    const page = await open(browser, { viewport, scenario: 'history-budget' });
    try {
      await selectPast(page);
      await painted(page, 'sleep', 'meter');
      await painted(page, 'steps', null);
      assert.notEqual(await page.locator('#steps-value').textContent(), '—');
      assert.equal(await attribute(page, 'steps', 'data-baseline-mark'), null);
      const detail = await openHistory(page, 'steps');
      assert.doesNotMatch(await detail.textContent(), /kişisel dağılımda yüzdelik/);
      assert.equal(await page.evaluate(() => {
        const root = document.documentElement;
        return root.scrollHeight <= innerHeight && root.scrollWidth <= innerWidth;
      }), true);
    } finally { await page.close(); }
  }
}

// Forced colours: the gradients would be dropped, so the mark keeps its own system colours.
async function forced(browser) {
  const page = await open(browser, { viewport: { width: 1366, height: 768 }, forcedColors: 'active' });
  try {
    await painted(page, 'steps', 'meter');
    const style = await page.locator('#steps-value').evaluate(el => {
      const after = getComputedStyle(el, '::after');
      return { adjust: after.forcedColorAdjust, image: after.backgroundImage };
    });
    assert.equal(style.adjust, 'none');
    assert.match(style.image, /linear-gradient/);
    await page.locator('.metric-cards').screenshot({ path: shot('baseline-meter-forced.png') });
  } finally { await page.close(); }
}

// The mark explains itself: a button over the drawn mark shows the card's own description line on
// hover, keyboard focus and tap, closes on Escape, a tap elsewhere and blur, and moves nothing.
// Where the number fills its box the mark steps aside, and so does its button (not focusable).
async function markExplains(browser) {
  for (const [language, viewport, words] of [
    ['tr', { width: 1366, height: 768 }, /^Olağan .+–/],
    ['en', { width: 360, height: 640 }, /^Usual .+–/],
  ]) {
    const page = await open(browser, { language, viewport });
    try {
      await painted(page, 'steps', 'meter');
      await page.locator('#steps-value button').waitFor();
      const tip = page.locator('.baseline-tip');
      const mark = page.locator('.steps-card .baseline-mark');
      const geometry = () => page.evaluate(() => {
        const card = document.querySelector('.steps-card'), root = document.documentElement;
        return { card: card.getBoundingClientRect().height, scroll: [root.scrollHeight - innerHeight, root.scrollWidth - innerWidth],
          wide: card.scrollWidth - card.clientWidth };
      });
      const before = await geometry();
      // The button lies over the drawn mark (the number's ::after), at least 24 px each way.
      const cover = await page.evaluate(() => {
        const value = document.getElementById('steps-value'), button = value.nextElementSibling;
        const range = document.createRange();
        range.selectNodeContents(value.firstElementChild);
        const text = range.getBoundingClientRect(), box = button.getBoundingClientRect();
        const after = getComputedStyle(value, '::after');
        const start = text.right + parseFloat(after.marginInlineStart), end = start + parseFloat(after.width);
        return { covers: box.left <= start && box.right >= end, width: box.width, height: box.height,
          name: button.getAttribute('aria-labelledby') };
      });
      assert.equal(cover.covers, true, JSON.stringify(cover));
      assert.ok(cover.width >= 24 && cover.height >= 24, JSON.stringify(cover));
      assert.equal(cover.name, 'steps-baseline');
      const line = await page.locator('#steps-baseline').textContent();
      assert.match(line, words);
      // Keyboard: one Tab from the number reaches the mark and shows the very same words.
      await page.locator('#steps-value button').focus();
      await page.keyboard.press('Tab');
      assert.equal(await page.evaluate(() => document.activeElement.classList.contains('baseline-mark')), true);
      await tip.and(page.locator(':popover-open')).waitFor();
      assert.equal(await tip.textContent(), line);
      assert.deepEqual(await geometry(), before, 'the bubble moved the card or the page');
      assert.equal(await page.locator('#steps-baseline').isVisible(), false);
      await page.keyboard.press('Escape');
      await tip.waitFor({ state: 'hidden' });
      assert.equal(await page.evaluate(() => document.activeElement.classList.contains('baseline-mark')), true, 'Escape keeps focus');
      await page.keyboard.press('Tab');
      assert.equal(await tip.isVisible(), false, 'blur closes it');
      // Pointer: hover shows it, leaving closes it; a tap shows it and a tap elsewhere closes it.
      if (viewport.width > 900) {
        await mark.hover();
        await tip.waitFor();
        await page.mouse.move(5, 5);
        await tip.waitFor({ state: 'hidden' });
      } else {
        await mark.tap();
        await tip.waitFor();
        assert.equal(await tip.textContent(), line);
        // A tap elsewhere (here the rest of the card, which opens the history) closes it.
        await page.locator('.steps-card .metric-open').tap({ position: { x: 20, y: 140 } });
        await tip.waitFor({ state: 'hidden' });
        await page.locator('#metric-history-dialog[open]').waitFor();
        await page.locator('#metric-history-close').click();
        await page.locator('#metric-history-dialog').waitFor({ state: 'hidden' });
      }
      // The history button keeps the card's description exactly once.
      const { description } = await heard(page, 'steps');
      assert.equal(description.split(line).length - 1, 1, description);
      // Number fills its box: the mark and its button step aside; the history button still describes it.
      await page.locator('#steps-value').evaluate(el => el.setAttribute('data-baseline-cramped', ''));
      assert.equal(await mark.isVisible(), false);
      await page.locator('#steps-value button').focus();
      await page.keyboard.press('Tab');
      assert.equal(await page.evaluate(() => document.activeElement.classList.contains('baseline-mark')), false);
      assert.equal(await tip.isVisible(), false);
      if (language === 'tr') await page.screenshot({ path: shot('baseline-mark-cramped.png') });
    } finally { await page.close(); }
  }
}

// Where the mark's button lies against the drawn mark (the number's ::after): across the whole
// drawn mark, and over the number's line.
const markCover = page => page.evaluate(() => {
  const value = document.getElementById('steps-value'), button = value.nextElementSibling;
  const range = document.createRange();
  range.selectNodeContents(value.firstElementChild);
  const text = range.getBoundingClientRect(), box = button.getBoundingClientRect();
  const after = getComputedStyle(value, '::after');
  const start = text.right + parseFloat(after.marginInlineStart), end = start + parseFloat(after.width);
  const middle = text.top + text.height / 2;
  return { covers: box.left <= start && box.right >= end && box.top <= middle && box.bottom >= middle,
    box: [box.left, box.top, box.right, box.bottom], mark: [start, middle, end] };
});

// Review follow-ups (11 Dec 2026): Escape reaches the explanation even while a hovered mark shows
// its bubble; the button follows the number when the history panel's drag only changes the card's
// height; focus that scrolls a short card to the mark keeps the bubble it opened, a later scroll
// closes it.
async function markFollowUps(browser) {
  for (const language of ['tr', 'en']) {
    // Wide enough that the Umay panel opens beside the steps card, not over its mark.
    const page = await open(browser, { language, viewport: { width: 1920, height: 1080 } });
    try {
      await painted(page, 'steps', 'meter');
      const tip = page.locator('.baseline-tip');
      const mark = page.locator('.steps-card .baseline-mark');
      // The explanation panel (modal) opened from the keyboard while a bubble is open. Chromium ends
      // the hover itself when the modal opens (pointerleave); a browser that keeps it is recreated
      // with the same pointerenter the mark listens to. One Escape still closes the panel.
      await page.locator('#steps-value button').focus();
      await page.keyboard.press('Enter');
      await page.locator('#dashboard-explanation[open]').waitFor();
      await mark.dispatchEvent('pointerenter', { pointerType: 'mouse' });
      await tip.waitFor();
      await page.keyboard.press('Escape');
      await page.locator('#dashboard-explanation').waitFor({ state: 'hidden' });
      assert.equal(await tip.isVisible(), false);
      // The non-modal Umay panel beside a really hovered mark: one Escape closes the bubble and the panel.
      await mark.hover();
      await tip.waitFor();
      await page.locator('#assistant-open').focus();
      await page.keyboard.press('Enter');
      await page.locator('#assistant-reconnect').waitFor();
      assert.equal(await tip.isVisible(), true, 'the hovered bubble is still open beside Umay');
      assert.equal(await page.evaluate(() => Boolean(document.activeElement.closest('#assistant-dialog'))), true);
      await page.keyboard.press('Escape');
      await page.locator('#assistant-dialog').waitFor({ state: 'hidden' });
      assert.equal(await tip.isVisible(), false);
    } finally { await page.close(); }
  }

  for (const language of ['tr', 'en']) {
    const page = await open(browser, { language, viewport: { width: 1366, height: 768 } });
    try {
      await painted(page, 'steps', 'meter');
      await page.locator('#steps-value button').waitFor();
      const tip = page.locator('.baseline-tip');
      const card = page.locator('.steps-card');
      const frames = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(resolve)))));
      const covered = async label => {
        await frames();
        const cover = await markCover(page);
        assert.equal(cover.covers, true, `${language} ${label}: ${JSON.stringify(cover)}`);
      };
      await covered('at rest');
      // The card layout: the history panel's drag (a sheet over the cards; measured: the cards keep
      // their size) and window heights that change only the cards' height (768 → 650 → 649 → 900).
      const height = (await card.boundingBox()).height;
      for (const distance of [-60, 100]) {
        const handle = await page.locator('#history-toggle').boundingBox();
        const [x, y] = [handle.x + handle.width / 2, handle.y + handle.height / 2];
        await page.mouse.move(x, y);
        await page.mouse.down();
        await page.mouse.move(x, y + distance, { steps: 8 });
        await page.mouse.up();
        await covered(`history drag ${distance}`);
      }
      assert.equal((await card.boundingBox()).height, height);
      const heights = [];
      for (const tall of [650, 649, 900, 768]) {
        await page.setViewportSize({ width: 1366, height: tall });
        await covered(`1366x${tall}`);
        heights.push((await card.boundingBox()).height);
      }
      assert.ok(new Set(heights).size > 1, `the card heights changed: ${heights}`);

      // A short card scrolls inside itself (the cards are scroll containers for that case). Scroll
      // the number out of view; Tab to the mark makes the browser scroll it back.
      await card.evaluate(el => { el.style.height = '72px'; });
      await covered('short card');
      await page.locator('#steps-value button').focus();
      await card.evaluate(el => { el.scrollTop = el.scrollHeight; });
      await frames();
      const away = await card.evaluate(el => el.scrollTop);
      assert.ok(away > 0, 'the short card scrolls');
      await page.keyboard.press('Tab');
      assert.equal(await page.evaluate(() => document.activeElement.classList.contains('baseline-mark')), true);
      await frames();
      assert.ok(await card.evaluate(el => el.scrollTop) < away, 'focus scrolled the card to the mark');
      assert.equal(await tip.isVisible(), true, 'the bubble opened by focus survives the scroll focus caused');
      await covered('after the focus scroll');
      const placed = await page.evaluate(() => {
        const bubble = document.querySelector('.baseline-tip').getBoundingClientRect();
        const mark = document.querySelector('.steps-card .baseline-mark').getBoundingClientRect();
        return Math.abs(bubble.top - mark.bottom - 6) < 1 || Math.abs(bubble.bottom - mark.top + 6) < 1;
      });
      assert.equal(placed, true, 'the bubble sits against the mark after the scroll');
      // A later scroll of the card (the user's) closes it.
      await card.evaluate(el => { el.scrollTop += 20; });
      await tip.waitFor({ state: 'hidden' });
      if (language === 'tr') await page.screenshot({ path: shot('baseline-mark-short-card.png') });
    } finally { await page.close(); }
  }
}

// Screenshots for review: today (band) and a past day (band and the day's marker).
async function screenshots(browser) {
  for (const [width, height] of [[1024, 600], [1366, 768], [1440, 900], [1920, 1080], [375, 667], [390, 844]]) {
    const page = await open(browser, { viewport: { width, height } });
    try {
      const target = width <= 900 ? page.locator('.steps-card') : page.locator('.metric-cards');
      await painted(page, 'steps', 'meter');
      await target.screenshot({ path: shot(`baseline-meter-${width}x${height}.png`) });
      await selectPast(page);
      await page.waitForFunction(() => document.getElementById('steps-value').hasAttribute('data-baseline-mark'));
      await target.screenshot({ path: shot(`baseline-meter-${width}x${height}-past.png`) });
    } finally { await page.close(); }
  }
}

run(async () => {
  const browser = await launch();
  try {
    await ready(browser);
    for (const scenario of ['insufficient', 'mismatch', '503', 'english']) await checkScenario(browser, scenario);
    console.log('PASS baseline marks, past-day marker with Umay off, support counts read once, provider mismatch, silent 503 and English');
    await notComparable(browser);
    await sameProviderCorrection(browser);
    await sameProviderCorrection(browser, true);
    await exactHrvHistory(browser);
    await directHistoryAfterLegacyRows(browser);
    await pluginComparisonScope(browser);
    await budgetCutHistory(browser);
    console.log('PASS source-checked baseline hides the plugin band and explains why on desktop and mobile');
    await forced(browser);
    console.log('PASS forced colours keep the mark');
    await markExplains(browser);
    console.log('PASS the mark shows its description on hover, focus and tap, closes on Escape, blur and a tap elsewhere, and steps aside when cramped');
    await markFollowUps(browser);
    console.log('PASS Escape reaches the explanation past a hovered bubble, the mark follows a dragged card, and focus scrolling keeps its bubble');
    await markFocusedOnReveal(browser);
    console.log('PASS a mark painted in a hidden phone tab is laid over its mark when focus reaches it first');
    await screenshots(browser);
    console.log('INFO screenshots baseline-meter-<size>.png and -past.png for review');
  } finally { await browser.close(); }
});
