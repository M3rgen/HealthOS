// One synthetic board per response; the reference must identify that exact board, even on a poll.
const assert = require('node:assert/strict');
const { existsSync } = require('node:fs');
const { join } = require('node:path');
const fx = require('../../frontend/preview/fixtures.cjs');

if (process.argv.includes('--preflight')) {
  assert(existsSync(join(__dirname, '../../frontend/src/explanation-entry.js')), 'dashboard explanation entry is missing');
  console.log('PASS dashboard explanation entry exists; browser execution is separate');
  process.exit(0);
}

const { BASE, launch, run, shot, showCard } = require('./lib.cjs');
const FLOORS = require('./viewport-floors.json');
const { contained, mock, scrollKey, tabTo, visibleFocus } = require('./helpers/accessibility.cjs');
const endpoint = '/api/dashboard/explanation';
const date = fx.TODAY;
const boxes = [{ width: 1366, height: 768 }, { width: 375, height: 667 }];
const labels = {
  tr: { title: 'Bu sayı neden böyle?', loading: 'Açıklama yükleniyor…', tie: 'önce gelen kayıt seçildi',
    more: 'Diğerlerini göster', correction: 'Önceki sürüm değiştirildi', quarantine: 'Ham kayıt karantinada',
    partial: 'Kalanlar sayfa sınırını aşıyor', empty: 'Bu gün için uygun ölçüm yok.',
    live: 'Pano bu değeri canlı eklentiden aldı.', expired: 'Bu pano okumasının süresi doldu.', refresh: 'Panoyu yenile', retry: 'Yeniden dene' },
  en: { title: 'Why this number?', loading: 'Loading explanation…', tie: 'first observation in read order was selected',
    more: 'Show more', correction: 'Earlier version replaced', quarantine: 'Raw record quarantined',
    partial: 'The rest exceed the page limit', empty: 'No eligible measurement for this day.',
    live: 'The dashboard received this value from a live plugin.', expired: 'This dashboard read is no longer available.', refresh: 'Refresh dashboard', retry: 'Try again' },
};
const deferred = () => { let release; const wait = new Promise(resolve => { release = resolve; }); return { wait, release }; };
const cell = (metric, day = date) => `#history-rows tr[data-key="${day}"] button[data-explain="${metric}"]`;

async function scenario(page) {
  await mock(page);
  await page.clock.setFixedTime(new Date(fx.NOW));
  const capture = fx.explanationMock();
  const state = { boards: [], details: [], unexpected: [], scripts: [], expire: false, hold: null, monthly: 0, poll: 0 };
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.origin !== new URL(BASE).origin || url.pathname.startsWith('/api/plugins') ||
      url.pathname.startsWith('/api/codex')) state.unexpected.push(url.pathname);
    if (/\/dashboard-explanation(?:-[^/]+)?\.js$/.test(url.pathname)) state.scripts.push(url.pathname);
  });
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== '/api/codex/chat') return;
    socket.on('framesent', frame => state.unexpected.push(frame.payload));
  });
  await page.route('**/api/dashboard?*', route => {
    const params = new URL(route.request().url()).searchParams;
    const board = fx.dashboard(params);
    const row = board.days[0], month = Number(params.get('days')) !== 7;
    row.steps = (month ? 801 : 103) + state.poll;
    row.spo2 = null;
    const winner = row.sources.steps;
    Object.assign(winner, { source: 'HEALTH_KIT', label: 'Apple Health' });
    Object.assign(winner.selected, { source: 'HEALTH_KIT', provider: 'GOOGLE' });
    winner.alternatives = Array.from({ length: 17 }, (_, i) => ({
      source: i ? `OTHER:synthetic-${i}` : 'HEALTH_KIT', provider: i ? 'GARMIN' : 'APPLE', value: i,
    }));
    Object.assign(row.sources.sleep_seconds.selected, { source: 'OTHER:synthetic', provider: 'OTHER:synthetic' });
    const answer = capture.board(route.request(), board);
    state.boards.push({ month, ref: answer.headers?.['X-HealthOS-Board'], value: row.steps });
    if (month) state.monthly++;
    return route.fulfill(answer);
  });
  await page.route('**/api/dashboard/explanation?*', async route => {
    const params = new URL(route.request().url()).searchParams;
    const ref = route.request().headers()['x-healthos-board'];
    state.details.push({ ref, params });
    assert(ref && !route.request().url().includes(ref));
    if (state.hold) await state.hold.wait;
    if (state.expire) {
      state.expire = false;
      return route.fulfill({ status: 410, json: { detail: 'board_unavailable' } });
    }
    const answer = capture.detail(route.request(), params);
    if (answer.status) return route.fulfill(answer);
    const { json } = answer;
    if (json.metric === 'sleep_seconds' && json.day === date) {
      json.state = 'displaced';
      json.reason = 'plugin_reader_not_cached';
      json.displayed.origin_kind = 'live_plugin';
      json.displayed.observation_id = null;
      json.evidence = { ids: [], count: null, digest: null, complete: false, unavailable: json.reason };
    }
    if (json.metric === 'steps' && json.day === date) {
      json.evidence = { ids: Array.from({ length: 64 }, (_, i) => `raw.synthetic.${i}.${'a'.repeat(215)}`),
        count: 65, digest: 'c'.repeat(64), complete: false, unavailable: null };
      const entry = { relation: 'contributor', provider: 'GOOGLE', source: 'HEALTH_KIT',
        at: '2026-10-16T12:00:00Z', version: 1, from_hash: 'a'.repeat(64), to_hash: 'b'.repeat(64),
        interval: null, session_key: null };
      json.history = [{ ...entry, kind: 'correction' }, { ...entry, kind: 'quarantine_raw',
        relation: 'excluded_candidate', at: null, version: null, from_hash: null, to_hash: null }];
    }
    return route.fulfill(answer);
  });
  return state;
}

async function reply(page, action) {
  const waiting = page.waitForResponse(response => new URL(response.url()).pathname === endpoint);
  await action();
  return (await waiting).json();
}

async function dialogContained(page, dialog) {
  await contained(page);
  const dims = await dialog.evaluate(el => {
    const body = el.querySelector('[data-scroll-focus]');
    const box = el.getBoundingClientRect();
    return { top: box.top, bottom: innerHeight - box.bottom, left: box.left, right: innerWidth - box.right,
      horizontal: body.scrollWidth - body.clientWidth, vertical: body.scrollHeight - body.clientHeight };
  });
  for (const edge of ['top', 'left', 'right', 'bottom']) assert(dims[edge] >= 0, JSON.stringify(dims));
  assert(dims.horizontal <= 1, JSON.stringify(dims));
  assert(dims.vertical > 0, JSON.stringify(dims));
}

async function exercise(page, viewport, language) {
  const text = labels[language], state = await scenario(page);
  const dialog = page.getByRole('dialog', { name: text.title, exact: true });
  await page.goto(BASE);
  await showCard(page, 'steps');
  const opener = page.locator('#steps-value button');
  await opener.waitFor();
  assert.match(await opener.getAttribute('aria-label'), /16/);
  assert.equal(state.details.length, 0);
  assert.equal(state.scripts.length, 0, 'detail renderer loads only on first activation');
  const week = state.boards.find(board => !board.month);
  assert(week.ref, 'weekly request opted in');
  const before = await page.locator('.steps-card').boundingBox();
  state.hold = deferred();
  await tabTo(page, '#steps-value button');
  const firstRequest = page.waitForRequest(request => new URL(request.url()).pathname === endpoint);
  await page.keyboard.press('Enter');
  await dialog.getByText(text.loading, { exact: true }).waitFor();
  await firstRequest;
  const response = await reply(page, () => { state.hold.release(); state.hold = null; });
  assert.equal(response.displayed.value, week.value);
  assert.equal(state.details[0].ref, week.ref);
  assert(state.scripts.length > 0, 'first activation loads the deferred content');
  await dialog.getByText(text.tie, { exact: false }).first().waitFor();
  await dialog.getByText(text.correction, { exact: true }).waitFor();
  await dialog.getByText(text.quarantine, { exact: true }).waitFor();
  await dialog.getByText(text.partial, { exact: false }).waitFor();
  await page.keyboard.press('Tab');
  await visibleFocus(page);
  await dialogContained(page, dialog);
  await dialog.screenshot({ path: shot(`explanation-tie-${viewport.width}-${language}.png`) });
  await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
  await dialogContained(page, dialog);
  await page.evaluate(() => { document.documentElement.style.removeProperty('font-size'); });
  const more = dialog.getByRole('button', { name: text.more, exact: true });
  await reply(page, () => more.click());
  assert.equal(state.details.at(-1).params.get('offset'), '16');
  assert.equal(state.details.at(-1).ref, week.ref);

  // The dialog stays on the opened data even as this date's visible card changes.
  state.poll++;
  const paint = page.waitForResponse(response => new URL(response.url()).pathname === '/api/dashboard');
  await page.evaluate(() => window.dispatchEvent(new Event('healthos:plugin-wake')));
  await paint;
  await page.waitForFunction(value => document.querySelector('#steps-value').textContent === value, String(week.value + 1));
  assert.equal(await dialog.getByText(String(week.value), { exact: true }).count(), 1);
  await page.keyboard.press('Escape');
  await dialog.waitFor({ state: 'hidden' });
  await page.waitForFunction(() => document.activeElement.matches('#steps-value button'));
  assert.equal((await page.locator('.steps-card').boundingBox()).height, before.height);
  await page.locator('.steps-card .metric-open').focus();
  await page.keyboard.press('Enter');
  await page.locator('#metric-history-dialog').waitFor();
  await page.keyboard.press('Escape');

  await showCard(page, 'sleep');
  const sleep = page.locator('#sleep-value button');
  const live = await reply(page, () => viewport.width < 400 ? sleep.tap() : sleep.click());
  assert.equal(live.state, 'displaced');
  await dialog.getByText(text.live, { exact: false }).first().waitFor();
  await dialog.screenshot({ path: shot(`explanation-live-${viewport.width}-${language}.png`) });
  await page.keyboard.press('Escape');
  assert.deepEqual(state.unexpected, []);

  await page.locator('#history-toggle').click();
  const steps = page.locator(cell('steps'));
  await steps.waitFor();
  const month = state.boards.findLast(board => board.month);
  assert(month.ref && month.ref !== week.ref);
  await steps.focus();
  const expanded = await reply(page, () => page.keyboard.press('Space'));
  assert.equal(expanded.displayed.value, month.value);
  assert.equal(state.details.at(-1).ref, month.ref);
  await dialog.getByText(String(month.value), { exact: true }).waitFor();
  await page.keyboard.press('Escape');

  for (const metric of ['hrv_ms', 'spo2']) {
    const trigger = page.locator(cell(metric));
    await reply(page, () => trigger.click());
    if (metric === 'spo2') {
      assert.equal(await trigger.textContent(), '—');
      await dialog.getByText(text.empty, { exact: true }).waitFor();
    }
    await dialog.locator('.icon-button').click();
    await page.waitForFunction(selector => document.activeElement.matches(selector), cell(metric));
  }

  await page.locator(`#history-rows tr[data-key="${date}"] .source-toggle`).click();
  const alternative = page.locator(`#source-alternatives-${date} button[data-explain="steps"]`).first();
  await reply(page, () => alternative.click());
  await dialog.getByRole('button', { name: text.more, exact: true }).waitFor();
  await page.keyboard.press('Escape');

  state.expire = true;
  await reply(page, () => steps.click());
  // The exact refusal sentence, and beside it exactly one refresh control.
  await refusalShown(page, text.expired, text.refresh);
  const refreshed = page.waitForResponse(response => new URL(response.url()).pathname === '/api/dashboard');
  await dialog.getByRole('button', { name: text.refresh }).click();
  assert.notEqual(new URL((await refreshed).url()).searchParams.get('days'), '7');
  await dialog.waitFor({ state: 'hidden' });
  assert(state.monthly >= 2);
  assert.deepEqual(state.unexpected, []);
  await contained(page);
}

// The owner's rule (goal 1.4, decision 7): opening, using and closing the view never scrolls the
// document or moves the board, at every one-screen floor, in both languages, at the default and an
// enlarged (200 %) font. The endpoint bounds a page (16 alternatives), an evidence list (64 IDs of at
// most 255 characters) and history (32 entries), but not the number of alternatives. So the long case
// puts every per-item and per-page bound at its maximum, with 57 alternatives (four pages, the last
// partial) in the 56-case matrix, and one extra case at the smallest floor with enlarged font and 320
// alternatives (20 pages). One fixture (longCell) builds both the painted board's cell, winner metadata
// included, and the detail; unknown sources arrive as OTHER.<16 hex> aliases, as the endpoint sends them.
const ENLARGED = 32;
const PAGE = 16;
const TOTAL = 3 * PAGE + 9;
const STRESS = 20 * PAGE;
const RULES = ['configured', 'listed_before_unlisted', 'google_fallback', 'unlisted_name', 'fit_last', 'stable_tie'];
const DEFINITIONS = ['estimated_asleep_duration', 'daily_step_total', 'daily_average', 'mean_distinct_timestamps'];
const pageText = { tr: (n, total) => `${n}/${total} alternatif gösteriliyor.`, en: (n, total) => `Showing ${n} of ${total} alternatives.` };
const sha = text => require('node:crypto').createHash('sha256').update(text).digest('hex');
const alias = code => `OTHER.${sha(code).slice(0, 16)}`;
// app/core/plugin_evidence_codec.py: raw.<provider>.<[a-z0-9-]+>.<64 hex>, at most 255 characters.
const witness = i => {
  const head = `raw.google.${String(i).padStart(2, '0')}-`, tail = `.${sha(`witness ${i}`)}`;
  return head + 'a'.repeat(255 - head.length - tail.length) + tail;
};

/** One cell: the board's own entry (winner metadata included) and the detail's facts, from one source. */
function longCell(total) {
  const code = i => `SYNTHETIC_${String(i).padStart(4, '0')}_${'S'.repeat(113)}`;
  const winner = code(9999), provider = 'EXAMPLE';
  const evidence = { ids: Array.from({ length: 64 }, (_, i) => witness(i)).sort(), count: 2_147_483_647,
    digest: sha('evidence set'), complete: false, unavailable: null };
  const observation = sha('observation');
  const others = Array.from({ length: total }, (_, i) => ({ code: code(i), value: 2_147_483_647 - i,
    provider: i % 2 ? 'GOOGLE' : provider, rule: RULES[i % RULES.length], definition: DEFINITIONS[i % DEFINITIONS.length] }));
  const providerCode = name => name === 'GOOGLE' ? 'GOOGLE' : alias(name);
  return {
    board: {
      source: winner, label: winner,
      selected: { source: alias(winner), provider: providerCode(provider), evidence_digest: evidence.digest, observation_id: observation },
      alternatives: others.map(item => ({ source: item.code, label: item.code, value: item.value, provider: providerCode(item.provider) })),
    },
    displayed: { source: alias(winner), provider: providerCode(provider), origin_kind: 'core', unit: 's',
      definition: 'estimated_asleep_duration', method_version: 'm'.repeat(128), observation_id: observation },
    alternatives: others.map(item => ({ source: alias(item.code), provider: providerCode(item.provider), value: item.value,
      definition: item.definition, rule: item.rule })),
    evidence,
  };
}

/** The painted board: today's sleep cell is the long cell. */
function longBoard(params, long) {
  const board = fx.dashboard(params);
  board.days[0].sources.sleep_seconds = long.board;
  return board;
}

/** The detail for that exact board, paged like the endpoint. */
function longDetail(board, params, long) {
  const day = params.get('day'), metric = params.get('metric'), offset = Number(params.get('offset') ?? '0');
  const row = board.days.find(item => item.date === day);
  const selected = row.sources[metric].selected;
  assert.equal(selected.observation_id, long.displayed.observation_id, 'board and detail share one winner');
  const at = '2026-10-16T12:34:56.123456Z', hash = 'f'.repeat(64);
  const interval = { start: '2026-10-15T22:00:00Z', end: '2026-10-16T05:30:00Z' };
  const kinds = ['correction', 'superseded', 'quarantine_raw', 'quarantine_normalized', 'quarantine_both',
    'sleep_main', 'sleep_auto', 'budget_cached', 'budget_history'];
  const alternatives = long.alternatives.slice(offset, offset + PAGE);
  return {
    day, timezone: board.timezone, metric, selection_key: board.selection_key, state: 'selected', reason: null,
    displayed: { ...long.displayed, value: row[metric] }, rule: long.alternatives[0].rule, google_rivals: 2_147_483_647,
    alternatives, alternatives_total: long.alternatives.length,
    next_offset: offset + alternatives.length < long.alternatives.length ? offset + alternatives.length : null,
    evidence: long.evidence,
    history: Array.from({ length: 32 }, (_, i) => ({
      kind: kinds[i % kinds.length], relation: i % 2 ? 'related_record' : 'contributor', provider: selected.provider,
      source: selected.source, at, version: 2_147_483_647, from_hash: hash, to_hash: hash,
      session_key: `sleep.${'a'.repeat(32)}`, interval })),
    history_more: true,
    history_coverage: { corrections: 'partial', quarantine: 'partial', sleep_choices: 'partial', budgets: 'partial' },
    sleep: { state: 'listed', main_by: 'rule', main_session_key: `sleep.${'b'.repeat(32)}`, main_interval: interval,
      choice_stale: true },
  };
}

// Fonts loaded and two frames painted, so ResizeObserver work (scroll-focus.js) has run.
const settle = page => page.evaluate(() => document.fonts.ready.then(() =>
  new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))));

// Every frame and every scroll event outside the dialog is watched from before opening until after
// closing; a movement restored between two samples is still recorded.
const watchPage = page => page.evaluate(() => {
  const panels = () => ['main', '.page:not([hidden])', '.overview-grid', '#history-table']
    .map(selector => document.querySelector(selector)).filter(Boolean);
  const start = new Map(panels().map(el => [el, [el.scrollTop, el.scrollLeft]]));
  const regions = () => [...document.querySelectorAll('.metric-card, #history-panel, .topbar, main')];
  const box = el => { const r = el.getBoundingClientRect(); return [r.x, r.y, r.width, r.height].map(Math.round).join(','); };
  const boxes = new Map(regions().map(el => [el, box(el)]));
  const moves = [];
  const check = when => {
    const root = document.scrollingElement;
    if (root.scrollTop || root.scrollLeft || root.scrollHeight !== innerHeight || root.scrollWidth > innerWidth) {
      moves.push({ when, top: root.scrollTop, left: root.scrollLeft, height: root.scrollHeight, width: root.scrollWidth });
    }
    for (const el of regions()) {
      if (boxes.has(el) && box(el) !== boxes.get(el)) moves.push({ when, region: el.id || el.className, from: boxes.get(el), to: box(el) });
    }
    for (const el of panels()) {
      const [top, left] = start.get(el) ?? [0, 0];
      if (el.scrollTop !== top || el.scrollLeft !== left) moves.push({ when, panel: el.id || el.className, top: el.scrollTop });
    }
  };
  const onScroll = event => {
    const target = event.target === document ? document.scrollingElement : event.target;
    if (!target.closest?.('#dashboard-explanation')) moves.push({ when: 'scroll event', target: target.id || target.className || target.nodeName });
  };
  document.addEventListener('scroll', onScroll, true);
  let frame = requestAnimationFrame(function sample() { check('frame'); frame = requestAnimationFrame(sample); });
  window.__pageWatch = { moves, stop() { cancelAnimationFrame(frame); document.removeEventListener('scroll', onScroll, true); } };
});
async function stillUnmoved(page, label) {
  await settle(page);
  const moves = await page.evaluate(() => window.__pageWatch.moves.slice(0, 5));
  assert.deepEqual(moves, [], `${label}: the page moved`);
}

// The board's boxes and panel offsets, to compare before and after.
const layout = page => page.evaluate(() => {
  const root = document.scrollingElement;
  const scrolled = ['main', '.page:not([hidden])', '.overview-grid', '#history-table']
    .map(selector => document.querySelector(selector))
    .map(el => el ? [el.scrollTop, el.scrollLeft] : null);
  const boxes = [...document.querySelectorAll('.metric-card, #history-panel, .topbar, main')]
    .map(el => { const r = el.getBoundingClientRect(); return [r.x, r.y, r.width, r.height].map(Math.round); });
  return { height: innerHeight, width: innerWidth, scrollHeight: root.scrollHeight, scrollWidth: root.scrollWidth,
    top: root.scrollTop, left: root.scrollLeft, scrolled, boxes };
});

// The dialog: inside the viewport, its frame never overflows or scrolls, the heading whole, the text
// region bounded with no sideways overflow.
async function frameContained(page, label) {
  const box = await page.locator('#dashboard-explanation').evaluate(el => {
    const r = el.getBoundingClientRect(), body = el.querySelector('.explanation-body');
    const title = el.querySelector('h2').getBoundingClientRect(), b = body.getBoundingClientRect();
    return { top: r.top, left: r.left, right: innerWidth - r.right, bottom: innerHeight - r.bottom,
      frameOverflowY: el.scrollHeight - el.clientHeight, frameOverflowX: el.scrollWidth - el.clientWidth,
      frameScroll: el.scrollTop + el.scrollLeft, sideways: body.scrollWidth - body.clientWidth,
      titleInside: title.top >= r.top && title.bottom <= b.top, bodyInside: b.bottom <= r.bottom + 1,
      lines: body.clientHeight /
        (parseFloat(getComputedStyle(body).lineHeight) || 1.2 * parseFloat(getComputedStyle(body).fontSize)) };
  });
  for (const edge of ['top', 'left', 'right', 'bottom']) assert(box[edge] >= 0, `${label}: ${JSON.stringify(box)}`);
  assert(box.frameOverflowY <= 1 && box.frameOverflowX <= 1 && box.frameScroll === 0, `${label}: frame ${JSON.stringify(box)}`);
  assert(box.sideways <= 1 && box.titleInside && box.bodyInside && box.lines >= 2.5, `${label}: ${JSON.stringify(box)}`);
}

// Walk Tab from the close button until focus leaves the modal. Every stop must be fully visible: inside
// the viewport, the dialog and, below the heading, the visible part of the scrolling region.
async function tabWalk(page, label, before) {
  await page.locator('#dashboard-explanation .icon-button').focus();
  const reached = [];
  for (let step = 0; step < 40; step++) {
    if (step && await page.evaluate(() => document.activeElement === document.body)) break;
    await settle(page);
    const place = await page.evaluate(() => {
      const el = document.activeElement, dialog = document.querySelector('#dashboard-explanation');
      const body = dialog.querySelector('.explanation-body');
      const r = el.getBoundingClientRect(), d = dialog.getBoundingClientRect(), b = body.getBoundingClientRect();
      const inBody = body.contains(el) && el !== body;
      const clip = inBody ? { top: Math.max(b.top, d.top), bottom: Math.min(b.bottom, d.bottom),
        left: Math.max(b.left, d.left), right: Math.min(b.right, d.right) } : d;
      const name = el === body ? 'region' : el.matches('.icon-button') ? 'close' : el.textContent.trim();
      return { name, inDialog: dialog.contains(el), width: r.width, height: r.height,
        fully: r.top >= Math.max(0, clip.top) - 1 && r.bottom <= Math.min(innerHeight, clip.bottom) + 1 &&
          r.left >= Math.max(0, clip.left) - 1 && r.right <= Math.min(innerWidth, clip.right) + 1 };
    });
    assert(place.inDialog && place.width > 0 && place.height > 0, `${label}: ${JSON.stringify(place)}`);
    // The scrolling region may be taller than its own visible part; every control must be whole.
    assert(place.name === 'region' || place.fully, `${label}: not fully visible ${JSON.stringify(place)}`);
    assert.deepEqual((await layout(page)).boxes, before.boxes, `${label} at ${place.name}: the board moved`);
    if (reached.includes(place.name)) break;
    reached.push(place.name);
    await page.keyboard.press('Tab');
  }
  await stillUnmoved(page, `${label} tab walk`);
  return reached;
}

async function refusalShown(page, sentence, action) {
  await page.waitForFunction(([sentence, action]) => [...document.querySelectorAll('#dashboard-explanation [role="status"]')]
    .some(status => {
      const own = [...status.childNodes].filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.data).join('').trim();
      const buttons = [...status.querySelectorAll('button')].map(button => button.textContent);
      return own === sentence && buttons.length === 1 && buttons[0] === action;
    }), [sentence, action]);
}

async function floor(browser, [width, height], language, font, { total = TOTAL, retry = false } = {}) {
  const label = `${width}x${height} ${language} ${font ? '200%' : '100%'}${total === TOTAL ? '' : ` ${total} alternatives`}`;
  const long = longCell(total);
  const text = labels[language];
  const page = await browser.newPage({ viewport: { width, height }, locale: language, deviceScaleFactor: 1,
    reducedMotion: 'reduce', hasTouch: width <= 900, timezoneId: 'America/Argentina/Buenos_Aires' });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  try {
    if (font) {
      const cdp = await page.context().newCDPSession(page);
      await cdp.send('Page.setFontSizes', { fontSizes: { standard: font, fixed: Math.round(font * 0.8125) } });
    }
    await mock(page);
    await page.clock.setFixedTime(new Date(fx.NOW));
    const capture = fx.explanationMock(), boards = new Map(), held = { gate: null, expire: false, fail: false };
    await page.route('**/api/dashboard?*', route => {
      const answer = capture.board(route.request(), longBoard(new URL(route.request().url()).searchParams, long));
      boards.set(answer.headers?.['X-HealthOS-Board'], answer.json);
      return route.fulfill(answer);
    });
    await page.route('**/api/dashboard/explanation?*', async route => {
      if (held.gate) await held.gate.wait;
      const headers = { 'Cache-Control': 'private, no-store' };
      if (held.expire) return route.fulfill({ status: 410, headers, json: { detail: 'board_unavailable' } });
      if (held.fail) return route.fulfill({ status: 503, headers, json: { detail: 'Synthetic service failure.' } });
      const board = boards.get(route.request().headers()['x-healthos-board']);
      return route.fulfill({ headers, json: longDetail(board, new URL(route.request().url()).searchParams, long) });
    });
    await page.goto(BASE);
    await showCard(page, 'sleep');
    const opener = page.locator('#sleep-value button');
    await opener.waitFor();
    await opener.focus();
    await settle(page);
    const before = await layout(page);
    assert.equal(before.scrollHeight, before.height, `${label}: the document scrolls before opening`);
    await watchPage(page);
    const dialog = page.getByRole('dialog', { name: text.title, exact: true });

    // Loading, held open: the frame is already bounded and the close control reachable.
    held.gate = deferred();
    held.fail = retry;
    await page.keyboard.press('Enter');
    await dialog.getByText(text.loading, { exact: true }).waitFor();
    // The modal starts on its close control, before any walk moves focus.
    assert(await page.evaluate(() => document.activeElement.matches('#dashboard-explanation .icon-button')), `${label}: initial focus`);
    await stillUnmoved(page, `${label} loading`);
    await frameContained(page, `${label} loading`);
    // The region is a Tab stop exactly while it overflows (scroll-focus.js), even while loading.
    const scrolls = () => page.evaluate(() => document.querySelector('.explanation-body').hasAttribute('tabindex'));
    assert.deepEqual(await tabWalk(page, `${label} loading`, before), await scrolls() ? ['close', 'region'] : ['close']);
    const shown = n => dialog.getByText(pageText[language](n, total), { exact: true }).waitFor();

    if (retry) {
      // A failed read offers the distinct Retry control; Tab reaches it whole and Enter reads again.
      held.gate.release();
      await dialog.getByRole('button', { name: text.retry, exact: true }).waitFor();
      await stillUnmoved(page, `${label} failed`);
      await frameContained(page, `${label} failed`);
      const stops = await tabWalk(page, `${label} failed`, before);
      assert.deepEqual(stops.filter(stop => stop !== 'region'), ['close', text.retry], `${label} failed`);
      held.fail = false;
      held.gate = deferred();
      await page.getByRole('button', { name: text.retry, exact: true }).focus();
      await page.keyboard.press('Enter');
      await dialog.getByText(text.loading, { exact: true }).waitFor();
      await stillUnmoved(page, `${label} retrying`);
    }

    // Each page: held while loading, then the rendered count; every control reached by Tab.
    for (let n = PAGE; ; n = Math.min(n + PAGE, total)) {
      held.gate.release();
      held.gate = null;
      await shown(n);
      await page.waitForFunction(() => document.querySelector('.explanation-body').hasAttribute('tabindex'));
      await stillUnmoved(page, `${label} page ${n}`);
      await frameContained(page, `${label} page ${n}`);
      assert.deepEqual((await layout(page)).boxes, before.boxes, `${label} page ${n}: the board moved`);
      const reached = await tabWalk(page, `${label} page ${n}`, before);
      const expected = n < total ? ['close', 'region', text.more] : ['close', 'region'];
      assert.deepEqual(reached, expected, `${label} page ${n}`);
      if (n === total) break;
      // Reach "Show more" by Tab and activate it by keyboard.
      await page.locator('#dashboard-explanation .icon-button').focus();
      await page.keyboard.press('Tab');
      await page.keyboard.press('Tab');
      assert.equal(await page.evaluate(() => document.activeElement.textContent.trim()), text.more);
      held.gate = deferred();
      const requested = page.waitForRequest(request => new URL(request.url()).pathname === endpoint);
      await page.keyboard.press('Enter');
      await requested;
      await stillUnmoved(page, `${label} page ${n} loading more`);
    }
    // The region scrolls by keyboard; the page does not.
    await dialog.locator('.explanation-body').focus();
    await scrollKey(page, '.explanation-body', 'End');
    assert(await dialog.locator('.explanation-body').evaluate(el => el.scrollTop > 0), label);
    await stillUnmoved(page, `${label} scrolled`);
    await scrollKey(page, '.explanation-body', 'Home');
    if (width === 320 && height === 256 && font) {
      await page.screenshot({ path: shot(`explanation-floor-320x256-200-${total}-${language}.png`) });
    }
    await page.keyboard.press('Escape');
    await dialog.waitFor({ state: 'hidden' });
    await page.waitForFunction(() => document.activeElement.matches('#sleep-value button'));
    await stillUnmoved(page, `${label} closed`);
    assert.deepEqual(await layout(page), before, `${label}: the board moved`);

    // Recovery: an expired reference, its exact refusal and the refresh control, reached by Tab.
    held.expire = true;
    await page.keyboard.press('Enter');
    await refusalShown(page, text.expired, text.refresh);
    await stillUnmoved(page, `${label} expired`);
    await frameContained(page, `${label} expired`);
    assert.deepEqual(await tabWalk(page, `${label} expired`, before),
      await scrolls() ? ['close', 'region', text.refresh] : ['close', text.refresh]);
    held.expire = false;
    await page.locator('#dashboard-explanation [role="status"] button').focus();
    const repainted = page.waitForResponse(response => new URL(response.url()).pathname === '/api/dashboard');
    await page.keyboard.press('Enter');
    await repainted;
    await dialog.waitFor({ state: 'hidden' });
    await page.locator('#sleep-value button').waitFor();
    await stillUnmoved(page, `${label} refreshed`);
    const after = await layout(page);
    assert.deepEqual({ ...after, scrolled: null }, { ...before, scrolled: null }, `${label}: the board moved after refresh`);
    await page.evaluate(() => window.__pageWatch.stop());
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
  return label;
}

// The opened alternatives row on phones: each number a 44 × 44 target, no two overlapping, each one
// hit at its own centre; the folded row keeps its geometry.
async function openedAlternatives(browser, viewport, language) {
  const page = await browser.newPage({ viewport, locale: language, hasTouch: true, reducedMotion: 'reduce' });
  try {
    await mock(page);
    await page.clock.setFixedTime(new Date(fx.NOW));
    await page.route('**/api/dashboard?*', route => {
      const board = fx.dashboard(new URL(route.request().url()).searchParams);
      const row = board.days[0];
      for (const metric of ['steps', 'sleep_seconds']) {
        row.sources[metric].alternatives = Array.from({ length: 6 }, (_, i) => ({
          source: ['GARMIN', 'HEALTH_KIT', 'FITBIT'][i % 3], label: ['Garmin', 'Apple', 'Fitbit'][i % 3],
          value: (metric === 'steps' ? 900 : 3600) + i, provider: 'GOOGLE' }));
      }
      return route.fulfill({ json: board });
    });
    await page.goto(BASE);
    const toggle = page.locator(`#history-rows tr[data-key="${date}"] .source-toggle`);
    await toggle.waitFor();
    await page.locator(`#source-alternatives-${date} button[data-explain]`).first().waitFor({ state: 'attached' });
    const rows = () => page.evaluate(() => [...document.querySelectorAll('#history-rows tr[data-key]')]
      .map(row => { const r = row.getBoundingClientRect(); return [Math.round(r.height), Math.round(r.width)]; }));
    const folded = await rows();
    await toggle.focus();
    await page.keyboard.press('Enter');
    await settle(page);
    const targets = await page.evaluate(id => {
      const buttons = [...document.querySelectorAll(`#${CSS.escape(id)} button[data-explain]`)];
      const boxes = buttons.map(button => button.getBoundingClientRect());
      const table = document.querySelector('#history-table');
      return boxes.map((r, i) => {
        // Bring the number into the table's own view (the table scrolls; the page does not).
        buttons[i].scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
        const s = buttons[i].getBoundingClientRect(), t = table.getBoundingClientRect();
        const x = s.left + s.width / 2, y = s.top + s.height / 2;
        const visible = x > Math.max(0, t.left) && x < Math.min(innerWidth, t.right) &&
          y > Math.max(0, t.top) && y < Math.min(innerHeight, t.bottom);
        const hit = visible ? document.elementFromPoint(x, y) : null;
        const overlaps = boxes.some((o, j) => j !== i && Math.min(r.right, o.right) - Math.max(r.left, o.left) > 0.5 &&
          Math.min(r.bottom, o.bottom) - Math.max(r.top, o.top) > 0.5);
        return { w: r.width, h: r.height, overlaps, visible, hit: hit === buttons[i],
          found: hit && hit !== buttons[i] ? hit.outerHTML.slice(0, 60) : null };
      });
    }, `source-alternatives-${date}`);
    assert(targets.length === 12, JSON.stringify(targets));
    for (const target of targets) {
      assert(target.w >= 44 && target.h >= 44 && !target.overlaps && target.hit, `${viewport.width} ${language}: ${JSON.stringify(targets)}`);
    }
    await toggle.focus();
    await page.keyboard.press('Enter');
    await settle(page);
    assert.deepEqual(await rows(), folded, 'the folded rows keep their geometry');
  } finally { await page.close(); }
}

run(async () => {
  const browser = await launch();
  try {
    for (const viewport of boxes) for (const language of ['tr', 'en']) {
      const page = await browser.newPage({ viewport, locale: language, hasTouch: viewport.width < 400, reducedMotion: 'reduce' });
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      try {
        await exercise(page, viewport, language);
        assert.deepEqual(errors, []);
        console.log(`PASS ${viewport.width}x${viewport.height} ${language}: board binding, explanation states and focus`);
      } finally { await page.close(); }
    }
    // The phone sizes of the viewport matrix's own touch-target sweep.
    for (const viewport of [{ width: 390, height: 844 }, { width: 375, height: 667 }, { width: 844, height: 390 }]) {
      for (const language of ['tr', 'en']) await openedAlternatives(browser, viewport, language);
    }
    console.log('PASS opened alternatives: 44 px targets on phones, no overlap, each hit at its centre');
    const passed = [];
    for (const [width, height] of FLOORS.sizes) for (const language of ['tr', 'en']) for (const font of [null, ENLARGED]) {
      // The distinct Retry control is driven once across the floors, at the smallest one enlarged.
      const retry = width === 320 && height === 256 && language === 'tr' && font === ENLARGED;
      passed.push(await floor(browser, [width, height], language, font, { retry }));
    }
    const started = Date.now();
    passed.push(await floor(browser, FLOORS.sizes[0].slice(0, 2), 'en', ENLARGED, { total: STRESS }));
    console.log(`PASS ${STRESS} alternatives (${STRESS / PAGE} pages) at the smallest floor, enlarged: ${Math.round((Date.now() - started) / 1000)} s`);
    console.log(`PASS no page movement, every control reached and whole, at ${passed.length} sizes: ${passed.join(', ')}`);
  } finally { await browser.close(); }
});
