// Synthetic fixtures, a fixed date, the real model. The 60-day change view of the profile, ported
// from the Atlas 18 prototype's check of measured and estimated values: every one of the 61 dates
// says what each value is, an estimate always carries its mark (also in the change since the first
// day), and the figure follows the chosen day. One request serves a review; a still review draws
// nothing; a refresh waits for it; the newest record decides the comparison whichever day is shown.
const assert = require('node:assert/strict');
const { BASE, launch, run, until } = require('./lib.cjs');
const { mock, contained } = require('./helpers/accessibility.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const back = days => new Date(Date.parse(`${fx.TODAY}T12:00:00Z`) - days * 864e5).toISOString().slice(0, 10);
const METRICS = ['height', 'weight', 'body_fat', 'muscle'];
// Invented: a complete record every 15 days (the first 60 days ago) up to 15 days ago.
const DAYS = [60, 45, 30, 15];
const FULL = { height: [170, 172, 173, 175], weight: [82, 80, 78, 76], body_fat: [24, 22.6, 21.2, 19.7], muscle: [36.5, 38, 40, 42] };
const copy = () => Object.fromEntries(METRICS.map(metric => [metric, DAYS.map((day, i) => [back(day), FULL[metric][i], i % 2 ? 'device' : 'manual'])]));

/** The archive both routes answer from, so the panel and the review can only agree or be wrong. */
function archive(records) {
  const asked = [];
  const state = { records, asked, fail: false, flagged: false, hang: null };
  const known = end => Object.fromEntries(Object.entries(state.records).map(([metric, rows]) => [metric, rows.filter(([date]) => date <= end)]));
  state.held = []; // requests for `hang` days stay without an answer
  state.body = params => fx.body(params, known(params.get('end_date')));
  state.dashboard = params => {
    const data = fx.dashboard(params);
    const newest = Object.entries(known(data.end_date)).filter(([, rows]) => rows.length)
      .map(([metric, rows]) => [metric, { metric, ...fx.bodyPoint(...[...rows].sort(([a], [b]) => a.localeCompare(b)).at(-1)) }]);
    return { ...data, profile: Object.fromEntries(newest) };
  };
  return state;
}

async function open(browser, { width = 1440, height = 900, motion = false, reduced = false, records = copy(), model = null, dashboard = null } = {}) {
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: reduced ? 'reduce' : 'no-preference', hasTouch: width <= 900 });
  const errors = [], data = archive(records);
  page.on('pageerror', error => errors.push(error.message));
  await page.clock.setFixedTime(new Date(fx.NOW));
  await page.addInitScript(moving => {
    localStorage.setItem('healthos.profile.sex', 'male');
    localStorage.setItem('healthos.motion', String(moving));
    window.figureRenders = 0;
    let counted = false;
    for (const name of ['drawArrays', 'drawElements', 'drawArraysInstanced', 'drawElementsInstanced']) {
      const draw = WebGL2RenderingContext.prototype[name];
      WebGL2RenderingContext.prototype[name] = function (...args) {
        if (!counted && this.canvas.closest?.('#body-model')) { counted = true; window.figureRenders++; queueMicrotask(() => { counted = false; }); }
        return draw.apply(this, args);
      };
    }
  }, motion);
  await mock(page);
  await page.route('**/api/profile', route => route.fulfill({ json: { sex: 'male', updated_at: fx.NOW } }));
  await page.route('**/api/settings/display', route => route.fulfill({ json: { schema_version: 1, preferences: { timezone: 'UTC', motion }, updated_at: fx.NOW } }));
  await page.route('**/api/dashboard?*', async route => { await dashboard; await route.fulfill({ json: data.dashboard(new URL(route.request().url()).searchParams) }); });
  await page.route('**/api/dashboard/body?*', route => {
    const params = new URL(route.request().url()).searchParams;
    data.asked.push(Object.fromEntries(params));
    if (data.hang === params.get('days')) return data.held.push(route);
    return data.fail ? route.fulfill({ status: 503, json: { detail: 'Sentetik hata' } }) : route.fulfill({ json: data.body(params) });
  });
  if (model) await page.route('**/models/*.glb', model);
  await page.goto(BASE);
  if (!dashboard) await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
  if (model) return { page, data, errors };
  if (width <= 900) await page.locator('#overview-tab-profile').click();
  await page.waitForFunction(() => document.querySelector('#body-model[data-model-loaded]'));
  await page.waitForTimeout(900); // the canvas fades in
  return { page, data, errors };
}

const review = async (page, state = 'ready') => {
  await page.locator('#body-review-open').click();
  await page.locator(`#body-review[data-state="${state}"]`).waitFor();
};
const renders = page => page.evaluate(() => window.figureRenders);
/** The figure's standing height over its neutral height: height values move it (at most 3.2 %). */
const figure = page => page.locator('#body-model').evaluate(el => parseFloat(el.style.getPropertyValue('--figure-h')));
const shown = page => page.evaluate(() => {
  const text = (root, selector) => root.querySelector(selector).textContent;
  const section = document.querySelector('#body-review');
  return {
    date: text(section, '.review-day strong'), kind: section.querySelector('.review-kind').dataset.kind, label: text(section, '.review-kind'),
    spoken: section.querySelector('input').getAttribute('aria-valuetext'), day: section.querySelector('input').valueAsNumber,
    values: Object.fromEntries([...section.querySelectorAll('.review-value')].map(box => [box.dataset.reviewMetric, {
      state: box.dataset.state, value: text(box, 'b'), change: text(box, '.review-change'), source: text(box, '.review-source'),
      name: document.getElementById(box.getAttribute('aria-labelledby')).textContent }])),
  };
});
const choose = (page, day) => page.locator('#body-review input').fill(String(day));

/** All 61 dates of an archive with a weight-only record yesterday. */
async function everyDate(browser, size) {
  const records = copy();
  records.weight.push([back(1), 74.5]);
  const { page, data, errors } = await open(browser, { ...size, records, reduced: true });
  const panel = Object.fromEntries(await Promise.all(METRICS.map(async metric => [metric, await page.locator(`#profile-${metric}`).textContent()])));
  await review(page);
  assert.equal(await page.evaluate(() => document.activeElement.type), 'range', 'focus is on the days');
  const last = await shown(page);
  assert.equal(last.day, 60);
  for (const metric of METRICS) assert.equal(last.values[metric].value, panel[metric], `the last day is the profile panel (${metric})`);
  assert.equal(await page.locator('.review-dots i').count(), 5);
  assert.match(await page.locator('#review-note').textContent(), /30 günden uzunsa tahmin yapılmaz/);
  const complete = DAYS.map(day => 60 - day);
  for (let day = 0; day <= 60; day++) {
    await choose(page, day);
    const { values, kind, spoken, date } = await shown(page), states = METRICS.map(metric => values[metric].state);
    const others = complete.includes(day) ? 'recorded' : day < 45 ? 'estimated' : 'carried';
    const weight = complete.includes(day) || day === 59 ? 'recorded' : day < 59 ? 'estimated' : 'carried';
    assert.deepEqual(states, [others, weight, others, others], `day ${day}`);
    assert.equal(kind, complete.includes(day) ? 'record' : day === 59 ? 'partial' : day < 59 ? 'estimate' : 'carried', `day ${day}`);
    assert.ok(spoken.startsWith(`${date}.`), spoken);
    for (const { state, value, change, name, source } of Object.values(values)) {
      const estimated = state === 'estimated';
      assert.equal(value.includes('≈'), estimated, `day ${day}: ${value}`);
      assert.equal(change.includes('≈'), estimated, `day ${day}: ${change}`);
      assert.equal(/yaklaşık/.test(name), estimated, name);
      assert.ok(spoken.includes(name), 'the slider says every value');
      assert.match(source, { recorded: /^(Elle girildi|Cihaz ölçümü)$/, estimated: /^Tahmini$/, carried: /^Son kayıt · \d+ \S+$/ }[state]);
    }
  }
  await choose(page, 7);
  const weight = (await shown(page)).values.weight; // 82 → 80 over 15 days, 7 of them passed
  assert.deepEqual([weight.value, weight.change], ['≈ 81,1 kg', '≈ -0,9 kg']);
  await choose(page, 60);
  const today = (await shown(page)).values;
  assert.deepEqual([today.weight.source, today.weight.change, today.muscle.change], ['Son kayıt · 15 Eki', '-7,5 kg', '+5,5 puan']);

  const slider = page.locator('#body-review input'), day = async () => (await shown(page)).day;
  await slider.press('Home'); assert.equal(await day(), 0);
  await slider.press('ArrowRight'); assert.equal(await day(), 1);
  await slider.press('End'); await slider.press('ArrowLeft'); assert.equal(await day(), 59);
  await page.locator('[data-act="first"]').click(); assert.equal(await day(), 0);
  await page.locator('[data-act="last"]').click(); assert.equal(await day(), 60);
  assert.deepEqual(data.asked.map(({ days, end_date }) => [days, end_date]), [['61', fx.TODAY]], 'one request for the whole review');
  await contained(page);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#body-review').count(), 0);
  assert.equal(await page.evaluate(() => document.activeElement.id), 'body-review-open');
  assert.deepEqual(errors, []);
  await page.close();
  console.log(`PASS ${size.width}x${size.height}: 61 dates, a partial record, carried dates, estimates and their marks, keyboard, one request`);
}

/** The figure follows the day, costs one draw per change and nothing while the review is still. */
async function stillFigure(browser) {
  const { page, data, errors } = await open(browser, { reduced: true });
  await review(page);
  await page.waitForTimeout(600);
  const neutral = await figure(page);
  const cost = async action => {
    const before = await renders(page);
    await action();
    await page.waitForTimeout(400);
    const drawn = await renders(page) - before;
    await page.waitForTimeout(2000);
    assert.equal(await renders(page) - before, drawn, 'zero draws in two still seconds');
    return drawn;
  };
  assert.equal(await cost(() => {}), 0);
  assert.equal(await cost(() => choose(page, 0)), 1);
  const first = await figure(page);
  assert.ok(Math.abs(first / neutral - (1 - 5 / 175)) < 1e-6, `170 cm next to 175 cm (${first} / ${neutral})`);
  // A refresh in between, with a newer height that would change the shown figure.
  data.records.height.push([back(0), 174]);
  const refreshed = page.waitForResponse('**/api/dashboard?*');
  assert.equal(await cost(async () => { await page.evaluate(() => window.dispatchEvent(new Event('healthos:plugin-wake'))); await refreshed; }), 1);
  assert.equal(await page.locator('#profile-height').textContent(), '174 cm', 'the panel behind it did take the refresh');
  const renewed = await figure(page);
  assert.ok(Math.abs(renewed / neutral - (1 - 4 / 174)) < 1e-6, `still the first day, now next to 174 cm (${renewed} / ${neutral})`);
  // Without animation play changes the days at once and ends by itself.
  const days = new Set();
  await page.exposeFunction('sawDay', value => days.add(value));
  await page.evaluate(() => new MutationObserver(() => window.sawDay(document.querySelector('#body-review input').getAttribute('aria-valuetext')))
    .observe(document.querySelector('#body-review input'), { attributeFilter: ['aria-valuetext'] }));
  const before = await renders(page);
  await page.locator('[data-act="play"]').click();
  assert.equal(await page.locator('[data-act="play"]').getAttribute('aria-label'), 'Değişimi duraklat');
  await page.waitForFunction(() => document.querySelector('#body-review input').value === '60' && !document.querySelector('[data-act="play"][data-playing]'), null, { timeout: 60_000 });
  assert.ok(days.size >= 55, `play passes the days one by one (${days.size})`);
  const drawn = await renders(page) - before;
  assert.ok(drawn > 20 && drawn <= 61, `at most one draw per day (${drawn})`);
  assert.equal(await cost(() => {}), 0);
  await page.locator('[data-act="close"]').click();
  await page.waitForTimeout(400);
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS the figure follows the day: one draw per change, none while still, a refresh waits');
}

/** Refreshes the page like a poll and waits until `check` holds. */
const refresh = async (page, check, message) => {
  await page.evaluate(() => window.dispatchEvent(new Event('healthos:plugin-wake')));
  await until(check, message);
};

/** Records that come, go or fail while the review is open: each refresh of the page renews it once. */
async function renewal(browser) {
  const { page, data, errors } = await open(browser, { reduced: true });
  data.records.weight.push([back(2), 850]);
  await review(page);
  const value = async () => (await shown(page)).values.weight, windows = () => data.asked.filter(({ days }) => days === '61').length;
  await choose(page, 58);
  assert.deepEqual([(await value()).value, (await value()).state], ['850 kg', 'recorded']);
  assert.equal(await page.locator('.review-dots i').count(), 5);
  // Another device flags the mistyped entry as a test: value, dot and changes go, the day stays.
  data.records.weight.pop();
  await refresh(page, async () => (await value()).value === '76 kg', 'the flagged record is gone');
  assert.equal((await shown(page)).day, 58);
  assert.equal(await page.evaluate(() => document.activeElement.type), 'range', 'focus did not move');
  assert.equal(await page.locator('.review-dots i').count(), 4);
  assert.equal(windows(), 2, 'one request per refresh');
  // A reading of today arrives with a sync: the last day is the panel again.
  data.records.weight.push([back(0), 74]);
  await refresh(page, () => page.locator('.review-dots i').count().then(count => count === 5), 'the new record has its dot');
  await page.locator('[data-act="last"]').click();
  assert.deepEqual([(await value()).value, (await value()).state], [await page.locator('#profile-weight').textContent(), 'recorded']);
  // Play goes on through a refresh, and a failed one leaves the records on screen.
  await page.locator('[data-act="first"]').click();
  await page.locator('[data-act="play"]').click();
  data.records.weight[0][1] = 90;
  await refresh(page, async () => windows() === 4, 'asked again while it plays');
  await page.waitForFunction(() => document.querySelector('[data-act="play"][data-playing]') && document.querySelector('#body-review input').valueAsNumber > 15);
  assert.match((await value()).change, /-\d\d/, 'changes since the renewed first day');
  await page.waitForFunction(() => !document.querySelector('[data-act="play"][data-playing]'), null, { timeout: 60_000 });
  data.fail = true;
  await refresh(page, async () => windows() === 5, 'asked again');
  await page.waitForTimeout(300);
  assert.equal(await page.locator('#body-review').getAttribute('data-state'), 'ready');
  data.fail = false;
  // Everything flagged: the review is empty; the next record fills it without another click.
  const { records } = data;
  data.records = { height: [], weight: [], body_fat: [], muscle: [] };
  await refresh(page, () => page.locator('#body-review[data-state="empty"]').count(), 'nothing is left');
  data.records = records;
  await refresh(page, () => page.locator('#body-review[data-state="ready"]').count(), 'it fills again');
  // Midnight: the days move by one, the shown date stays.
  await choose(page, 30);
  const { date } = await shown(page);
  await page.clock.setFixedTime(new Date(Date.parse(fx.NOW) + 864e5));
  await refresh(page, async () => (await shown(page)).day === 29, 'the window moved on with today');
  assert.equal((await shown(page)).date, date);
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS each refresh renews the records once; day, focus and play stay');
}

/** In a review of an earlier window a newer record changes the comparison with its own refresh. */
async function earlierWindow(browser) {
  const { page, data, errors } = await open(browser, { reduced: true });
  await page.locator('#header-date').click();
  await page.locator(`#date-calendar [data-date="${back(3)}"]`).click();
  await until(() => data.asked.some(({ days }) => days === '1'), 'the newest record is asked for');
  await review(page);
  await page.waitForTimeout(500);
  const neutral = await figure(page);
  data.records.height.push([back(0), 178]);
  await refresh(page, async () => Math.abs(await figure(page) / neutral - (1 - 3 / 178)) < 1e-6, '175 cm next to 178 cm after one refresh');
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS a review of an earlier window compares with the record of the same refresh');
}

/** A newest record that does not come holds no value back, and only one question for it runs. */
async function slowReference(browser) {
  const { page, data, errors } = await open(browser, { reduced: true });
  // Counted in the page: a question ends with its answer or in the moment it is given up.
  await page.evaluate(() => {
    const { fetch } = window, running = new Set();
    window.questions = { running, most: 0 };
    window.fetch = (url, options) => {
      const answer = fetch(url, options);
      if (new URL(url, location.href).searchParams.get('days') !== '1') return answer;
      const question = {}, end = () => running.delete(question);
      running.add(question);
      window.questions.most = Math.max(window.questions.most, running.size);
      options.signal.addEventListener('abort', end);
      answer.then(end, end);
      return answer;
    };
  });
  data.hang = '1';
  await page.locator('#header-date').click();
  await page.locator(`#date-calendar [data-date="${back(3)}"]`).click();
  await until(() => data.held.length === 1, 'the newest record is asked for');
  await review(page); // it opens without that answer
  const weight = async () => (await shown(page)).values.weight.value;
  assert.equal(await weight(), '76 kg');
  await page.waitForTimeout(400);
  const alone = await figure(page); // next to its own newest record
  data.records.height.push([back(0), 178]);
  for (const [i, value] of [75, 74, 73].entries()) {
    data.records.weight.push([back(4), value]);
    await refresh(page, async () => await weight() === `${value} kg`, `refresh ${i + 1} shows ${value} kg`);
    await until(() => data.held.length === i + 2, 'and asks for the newest record again');
  }
  await page.waitForTimeout(300);
  assert.deepEqual(await page.evaluate(() => [window.questions.running.size, window.questions.most]), [1, 1], 'the last question still runs, never two at once');
  assert.ok(Math.abs(await figure(page) / alone - 1) < 1e-6, 'the figure waits as it was');
  data.hang = null;
  await data.held.at(-1).fulfill({ json: data.body(new URL(data.held.at(-1).request().url()).searchParams) });
  await until(async () => Math.abs(await figure(page) / alone - (1 - 3 / 178)) < 1e-6, 'the late answer reaches the figure: 175 cm next to 178 cm');
  assert.equal(await weight(), '73 kg');
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS a hanging newest record holds no value back; one question at a time');
}

/** A refresh that changes nothing leaves the focus where it is, in every state of the review. */
async function keptFocus(browser) {
  const { page, data, errors } = await open(browser, { reduced: true });
  const { records } = data, focused = () => page.evaluate(() => document.activeElement.dataset.act ?? document.activeElement.id);
  const windows = () => data.asked.filter(({ days }) => days === '61').length;
  const again = async () => {
    const before = windows();
    await refresh(page, () => windows() > before, 'asked again');
    await page.waitForTimeout(200);
  };
  const stays = async (state, act) => {
    await page.locator(`#body-review [data-act="${act}"]`).focus();
    for (let i = 0; i < 2; i++) {
      await again();
      assert.equal(await page.locator('#body-review').getAttribute('data-state'), state);
      assert.equal(await focused(), act, `${state}: a refresh leaves the focus on "${act}"`);
    }
  };
  data.fail = true;
  await review(page, 'failed');
  await stays('failed', 'close');
  await stays('failed', 'retry');
  data.fail = false;
  data.records = { height: [], weight: [], body_fat: [], muscle: [] };
  await refresh(page, () => page.locator('#body-review[data-state="empty"]').count(), 'the answer is empty now');
  assert.equal(await focused(), 'review-title', 'the button went away: the title takes over');
  await stays('empty', 'close');
  // A window that does not come: the review is still loading at the next refresh.
  await page.locator('[data-act="close"]').click();
  data.hang = '61';
  await review(page, 'loading');
  await stays('loading', 'close');
  data.hang = null; data.fail = true;
  await refresh(page, () => page.locator('#body-review[data-state="failed"]').count(), 'it failed');
  await page.locator('[data-act="retry"]').focus();
  data.fail = false; data.records = records;
  await refresh(page, () => page.locator('#body-review[data-state="ready"]').count(), 'the next refresh has the records');
  assert.equal(await page.evaluate(() => document.activeElement.type), 'range', 'from "try again" to the days');
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS a refresh leaves the focus alone while the review stays empty, failed or loading');
}

/** Each missing value names its own reason, on its day and as the first day of a change. */
async function reasons(browser) {
  const { page, data, errors } = await open(browser, { reduced: true });
  const { body } = data, empty = { points: [], before: null, unreadable: [], truncated: false };
  const none = (days, uncertainties) => ({ ...fx.bodyPoint(back(days), null, 'device'), uncertainties });
  const now = value => fx.bodyPoint(back(0), value);
  data.body = params => (params.get('days') === '1' ? body(params) : { ...body(params), metrics: {
    height: { ...empty, points: [now(175)], truncated: true },
    weight: { ...empty, points: [fx.bodyPoint(back(60), 80.04), now(75.16)] },
    body_fat: { ...empty, points: [none(60, []), now(20)] },
    muscle: { ...empty, points: [none(60, ['conflicting_values']), now(40)] },
  } });
  await review(page);
  const read = async part => Object.values((await shown(page)).values).map(value => value[part]);
  const why = ['İlk günün kayıtları yüklenmedi', '-4,8 kg', 'İlk günün değeri geçersiz', 'İlk günün kayıtları çelişiyor'];
  assert.deepEqual(await read('change'), why);
  // What the eye reads there is in an aria-hidden part: each sentence and the slider say it too, once.
  const { spoken } = await shown(page), names = await read('name');
  for (const [i, reason] of why.entries()) {
    if (i === 1) continue;
    assert.ok(names[i].endsWith(`. ${reason}.`), names[i]);
    for (const said of [names[i], spoken]) assert.equal(said.split(reason).length, 2, `"${reason}" once in: ${said}`);
  }
  assert.match(names[1], /İlk güne göre -4,8 kg\.$/);
  await choose(page, 0);
  assert.deepEqual(await read('value'), ['—', '80 kg', '—', '—']);
  assert.deepEqual(await read('source'), ['Eski kayıtlar yüklenmedi', 'Elle girildi', 'Kayıttaki değer geçersiz', 'Kayıtlar çelişiyor']);
  assert.ok(!/İlk günün/.test((await shown(page)).spoken), 'a day without a value has only its own reason');
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS a missing value says why: not loaded, invalid or contradictory; the change fits the written values');
}

const focus = (page, focused) => page.evaluate(value => {
  document.hasFocus = () => value;
  window.dispatchEvent(new Event(value ? 'focus' : 'blur'));
}, focused);
/** Play is held, without a draw, where it is and goes on from there. */
async function waits(page, away, back, what) {
  await away();
  const { day } = await shown(page), drawn = await renders(page);
  assert.ok(day < 55, `${what}: it still plays (${day})`);
  await page.waitForTimeout(500);
  assert.deepEqual([(await shown(page)).day, await renders(page)], [day, drawn], `${what} holds play`);
  await back();
  await until(async () => (await shown(page)).day > day, `${what}: play goes on`);
  assert.ok((await shown(page)).day < day + 15, `${what}: from where it was`);
}

/** With the animation on the figure passes between days; play waits for a page that is seen and focused. */
async function movingFigure(browser) {
  const { page, errors } = await open(browser, { motion: true });
  await review(page);
  await page.bringToFront();
  // Wait for the review layout before measuring its neutral figure. The player's 220 ms
  // transition advances by at most 75 ms per frame, even when a software renderer takes longer.
  const first = page.locator('[data-act="first"]');
  await first.click({ trial: true });
  const neutral = await figure(page), ratio = FULL.height[0] / FULL.height.at(-1);
  await first.click();
  await until(async () => Math.abs(await figure(page) / neutral - ratio) < 1e-6, 'the figure reaches the first measured height before play');
  const start = await figure(page), seen = new Set();
  await page.locator('[data-act="play"]').click();
  while ((await shown(page)).day < 20) seen.add(await figure(page));
  assert.ok(seen.size > 3 && [...seen].every(size => size >= start - .001),
    `it grows step by step (${seen.size} sizes, start ${start}, minimum ${Math.min(...seen)})`);
  assert.equal(await page.locator('#body-model').getAttribute('data-figure-phase'), 'breath', 'the stripes wait');
  const hide = hidden => page.evaluate(value => {
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => value });
    document.dispatchEvent(new Event('visibilitychange'));
  }, hidden);
  await waits(page, () => hide(true), () => hide(false), 'a hidden page');
  await waits(page, () => focus(page, false), () => focus(page, true), 'a window without focus');
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS the figure passes between days; a hidden page or an unfocused window holds play');
}

/** A figure that goes away in the middle of play: play stops, says so, and starts again. */
async function lostFigure(browser) {
  const button = page => page.locator('[data-act="play"]');
  const playing = page => button(page).evaluate(el => el.hasAttribute('data-playing'));
  const stops = async (page, message, meanwhile = () => {}) => {
    await until(async () => !await playing(page), message, 3000);
    const { day } = await shown(page);
    assert.ok(day < 55, `it stopped on the way (${day})`);
    await meanwhile(day);
    await button(page).click();
    await until(async () => (await shown(page)).day > day + 3, 'and goes on when asked');
  };
  const start = async page => {
    await review(page);
    await page.locator('[data-act="first"]').click();
    await button(page).click();
    await until(async () => (await shown(page)).day > 3, 'it plays');
  };
  const lost = await open(browser, { reduced: true });
  await start(lost.page);
  const context = action => lost.page.evaluate(name => {
    const canvas = document.querySelector('#body-model canvas');
    window.loseContext ??= canvas.getContext('webgl2').getExtension('WEBGL_lose_context');
    window.loseContext[name]();
  }, action);
  await context('loseContext');
  await stops(lost.page, 'a lost context stops play', async day => {
    const says = () => button(lost.page).evaluate(el => [el.getAttribute('aria-disabled'), document.getElementById(el.getAttribute('aria-describedby'))?.textContent ?? '']);
    const [disabled, reason] = await says();
    assert.equal(disabled, 'true', 'play is unavailable without a context');
    assert.match(reason, /3B modeli şu an çizemiyor/, 'and says why');
    assert.equal(await lost.page.locator('#review-note').isVisible(), true, 'also to the eye');
    await contained(lost.page);
    await button(lost.page).evaluate(el => el.click());
    await lost.page.waitForTimeout(400);
    assert.deepEqual([(await shown(lost.page)).day, await playing(lost.page)], [day, false], 'pressing it changes nothing');
    await choose(lost.page, day + 1);
    assert.equal((await shown(lost.page)).day, day + 1, 'the days can still be chosen');
    // A review opened during the loss knows it too.
    await lost.page.locator('[data-act="close"]').click();
    await review(lost.page);
    assert.deepEqual(await says(), ['true', reason]);
    await choose(lost.page, day);
    await context('restoreContext');
    await until(async () => (await says())[0] === 'false', 'play is back with the context', 5000);
    assert.deepEqual(await says(), ['false', '']);
    assert.match(await lost.page.locator('#review-note').textContent(), /Fark ilk güne göredir/);
  });
  await lost.page.waitForFunction(() => document.querySelector('#body-model[data-model-loaded]'));
  assert.deepEqual(lost.errors, []);
  await lost.page.close();

  let fail;
  const failed = await open(browser, { reduced: true, model: async route => { await new Promise(resolve => { fail = resolve; }); await route.abort(); } });
  await until(() => fail, 'the model is on its way');
  await start(failed.page);
  fail();
  await stops(failed.page, 'a failed model stops play');
  // Without a figure the review runs on the page's own frames, held in the same way.
  await waits(failed.page, () => focus(failed.page, false), () => focus(failed.page, true), 'without a figure, a window without focus');
  assert.deepEqual(failed.errors, []);
  await failed.page.close();
  console.log('PASS a lost context or a failed model stops play; it is unavailable, with its reason, until the context is back');
}

/** A review closed before the first dashboard answer leaves the neutral figure, not an estimated one. */
async function slowDashboard(browser) {
  let release;
  const { page, errors } = await open(browser, { reduced: true, dashboard: new Promise(resolve => { release = resolve; }) });
  const neutral = await figure(page);
  await review(page);
  const last = await figure(page); // the review's stage has its own size
  await choose(page, 7);
  await until(async () => await figure(page) < last * .99, 'an estimated day shapes the figure', 5000);
  await page.locator('[data-act="close"]').click();
  await until(async () => await figure(page) === neutral, 'the estimate ends with the review', 5000);
  assert.equal(await page.locator('#overview-state[data-state="error"]').count(), 0, 'the review works before the dashboard times out');
  release();
  await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7);
  assert.equal(await figure(page), neutral, 'the newest record is the reference itself');
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS a review closed before the first dashboard answer leaves no estimated figure');
}

/** Failure, an empty archive, another end date, other pages and a window that becomes narrow. */
async function states(browser) {
  const { page, data, errors } = await open(browser, { reduced: true });
  data.fail = true;
  await review(page, 'failed');
  assert.equal(await page.locator('.review-timeline').isVisible(), false);
  data.fail = false;
  await page.locator('[data-act="retry"]').click();
  await page.locator('#body-review[data-state="ready"]').waitFor();
  assert.equal(await page.evaluate(() => document.activeElement.type), 'range');

  const asked = data.asked.length;
  await page.locator('#header-date').click();
  await page.locator(`#date-calendar [data-date="${back(3)}"]`).click();
  await until(() => data.asked.slice(asked).some(({ days, end_date }) => days === '61' && end_date === back(3)), 'the new window is asked for');
  await page.waitForFunction(() => document.querySelector('#body-review[data-state="ready"] .review-day strong')?.textContent === '13 Ekim 2026');
  assert.equal(await page.locator('[data-act="last"]').textContent(), 'Son gün');
  assert.equal(data.asked.slice(asked).filter(({ days }) => days === '61').length, 1);

  assert.equal(await page.locator('#body-model').getAttribute('data-figure-held'), '', 'the review holds the figure');
  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForFunction(() => document.querySelector('.overview-grid').hasAttribute('data-tabbed'));
  assert.equal(await page.locator('#body-review').isVisible(), true, 'the review stays when the cards become tabs');
  await contained(page);
  await page.locator('[data-page="measurements"]').click();
  assert.equal(await page.locator('#body-review').count(), 0, 'leaving the page closes it');
  await page.locator('[data-page="overview"]').click();
  assert.equal(await page.locator('#overview').getAttribute('data-review'), null);
  assert.equal(await page.locator('#body-model').getAttribute('data-figure-held'), null, 'the figure is given back');
  assert.equal(await page.locator('#profile-values').isVisible(), true);

  // Themes set the radius tokens (4 px and 1 px here); the button follows them at both sizes, as its colours do.
  const radius = () => page.locator('#body-review-open').evaluate(el => getComputedStyle(el).borderRadius);
  const theme = values => page.evaluate(set => Object.entries(set).forEach(([name, value]) => document.documentElement.style.setProperty(name, value)), values);
  assert.equal(await radius(), '14px');
  await theme({ '--radius-pill': '4px', '--radius-panel': '6px' });
  assert.equal(await radius(), '4px');
  await page.setViewportSize({ width: 1440, height: 900 });
  await theme({ '--radius-pill': '1px', '--radius-panel': '1px' });
  await page.waitForFunction(() => getComputedStyle(document.getElementById('body-review-open')).borderRadius === '1px');

  data.records = { height: [], weight: [], body_fat: [], muscle: [] };
  await review(page, 'empty');
  assert.match(await page.locator('.review-message').textContent(), /ölçümü yok/);
  await page.locator('[data-act="close"]').click();
  assert.deepEqual(errors, []);
  await page.close();

  // Without any answer from the server the review is not offered; the first answer brings it back.
  const late = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion: 'reduce' });
  let up = false;
  await mock(late);
  await late.route('**/api/dashboard?*', route => (up ? route.fallback() : route.fulfill({ status: 503, json: { detail: 'Sentetik hata' } })));
  await late.goto(BASE);
  await late.locator('#overview-state[data-state="error"]').waitFor();
  await late.locator('#overview-tab-profile').click();
  const button = late.getByRole('button', { name: 'Değişim: son 60 gün', exact: true });
  assert.equal(await button.count(), 0);
  up = true;
  await late.evaluate(() => window.dispatchEvent(new Event('healthos:plugin-wake')));
  await button.waitFor();
  await late.close();
  console.log('PASS failure and retry, a changed end date, tabs, leaving the page, an empty archive');
}

/**
 * 80 kg today, 75 kg on an earlier day: a new 85 kg saved while the earlier day is shown, then
 * flagged as a test entry, changes what that day's figure is compared with, without opening today.
 */
async function newestRecord(browser) {
  const records = { height: [[back(40), 175]], weight: [[back(40), 75], [back(0), 80]], body_fat: [], muscle: [] };
  const { page, data, errors } = await open(browser, { reduced: true, records });
  const entry = { id: 'b3a1c2d4-0000-4000-8000-000000000009', metric: 'weight', value: 85, measured_at: fx.NOW, source: 'Manuel' };
  await page.route('**/api/dashboard/measurements', route => {
    if (route.request().method() === 'POST') { data.records.weight = [[back(40), 75], [back(0), 85]]; return route.fulfill({ status: 201, json: entry }); }
    return route.fulfill({ json: [{ ...entry, flags: data.flagged ? ['test'] : [] }] });
  });
  await page.route('**/api/dashboard/measurements/*/*', route => {
    data.flagged = route.request().url().endsWith('/flag');
    data.records.weight = [[back(40), 75], [back(0), data.flagged ? 80 : 85]];
    return route.fulfill({ status: 201, json: { id: entry.id, flags: data.flagged ? ['test'] : [], changed: true } });
  });
  const settle = async before => {
    await until(() => data.asked.length > before, 'the newest record is asked for');
    await page.waitForTimeout(400);
  };
  const picture = async () => {
    // A notice about the saved or flagged entry would make the panel shorter.
    if (await page.locator('#notice-close').isVisible()) await page.locator('#notice-close').click();
    await page.mouse.move(0, 0);
    await page.waitForTimeout(700);
    return (await page.locator('#body-model').screenshot()).toString('base64');
  };
  let asked = data.asked.length;
  await page.locator('#header-date').click();
  for (let i = 0; i < 3 && !await page.locator(`#date-calendar [data-date="${back(20)}"]`).count(); i++) await page.locator('#calendar-prev').click();
  await page.locator(`#date-calendar [data-date="${back(20)}"]`).click();
  await settle(asked);
  assert.equal(await page.locator('#profile-weight').textContent(), '75 kg');
  const nextTo80 = await picture();

  asked = data.asked.length;
  await page.locator('#profile-weight').click();
  await page.locator('#measurement-value').fill('85');
  await page.locator('#measurement-form [type="submit"]').click();
  await settle(asked);
  await page.waitForFunction(() => !document.querySelector('#measurement-dialog').open);
  assert.equal(await page.locator('#profile-weight').textContent(), '75 kg', 'the earlier day is still shown');
  const nextTo85 = await picture();
  assert.ok(nextTo85 !== nextTo80, 'the saved 85 kg is the new comparison');
  await review(page);
  await page.locator('[data-act="close"]').click();
  assert.ok(await picture() === nextTo85, 'the review compares with the same record and gives the figure back');

  for (const [expected, message] of [[nextTo80, 'a flagged test entry no longer counts'], [nextTo85, 'unflagged it counts again']]) {
    await page.locator('[data-page="measurements"]').click();
    asked = data.asked.length;
    await page.locator('#measurement-rows .row-action').first().click();
    await settle(asked);
    await page.locator('[data-page="overview"]').click();
    assert.ok(await picture() === expected, message);
  }
  assert.ok(data.asked.filter(({ days }) => days === '1').every(({ end_date }) => end_date === fx.TODAY));
  assert.deepEqual(errors, []);
  await page.close();
  console.log('PASS a measurement saved, flagged or unflagged on an earlier day changes the comparison at once');
}

const cases = {
  desktop: browser => everyDate(browser, { width: 1440, height: 900 }),
  phone: browser => everyDate(browser, { width: 390, height: 844 }),
  stillFigure, renewal, earlierWindow, slowReference, keptFocus, reasons, movingFigure,
  lostFigure, slowDashboard, states, newestRecord,
};

run(async () => {
  const selected = process.env.HEALTHOS_TEST_CASE?.split(',') ?? Object.keys(cases);
  for (const name of selected) assert.ok(Object.hasOwn(cases, name), `Unknown body-review case: ${name}`);
  const browser = await launch();
  try {
    for (const name of selected) await cases[name](browser);
  } finally { await browser.close(); }
});
