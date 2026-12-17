const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run, showCard } = require('./lib.cjs');
const { contained, mock } = require('./helpers/accessibility.cjs');

const list = '#sleep-sessions-days';
const getSleep = /\/api\/dashboard\/sleep\?/;
const postSleep = /\/api\/dashboard\/sleep\/main$/;
const fixture = fx.sleepSessions(new URLSearchParams({days: '30', timezone: 'UTC'}));

async function open(page) {
  await page.goto(BASE);
  await page.locator('#history-rows tr').first().waitFor();
  await showCard(page, 'sleep');
  await page.locator('.sleep-card .metric-open').click();
}

async function choose(page, control, expected) {
  const [response] = await Promise.all([page.waitForResponse(postSleep), control.click()]);
  const { date, key, choice } = expected;
  assert.equal(response.status(), 201);
  assert.deepEqual(response.request().postDataJSON(), { date, timezone: 'UTC', key, choice });
  assert.equal(response.request().headers()['x-healthos-request'], '1');
}

async function assertNoOverflow(page) {
  await contained(page);
  assert.ok(await page.locator('#metric-history-content').evaluate(el => el.scrollWidth <= el.clientWidth + 1));
}

async function turkish(page) {
  await mock(page);
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route(getSleep, async route => { await gate; await route.fallback(); }, {times: 1});
  await open(page);
  await page.locator('#metric-history-chart svg').waitFor();
  await page.locator('#metric-history-days li').last().waitFor();
  assert.equal(await page.locator(`${list} > li`).count(), 0, 'history renders while the session load is pending');
  release();

  const date = fx.TODAY, [today] = fixture.days;
  const day = page.locator(`${list} > li`).first();
  const roles = day.locator('.sleep-session strong');
  const nap = today.sessions.find(row => row.role === 'additional');
  await roles.last().waitFor();
  assert.deepEqual(await roles.allTextContents(), ['Ana uyku', 'Ek uyku']);
  assert.match(await day.locator('.sleep-session').last().textContent(), /13:30–15:00/);
  const makeMain = day.getByRole('button', {name: /^Ana uyku yap/});
  await choose(page, makeMain, {date, key: nap.key, choice: 'main'});
  await day.getByText('Senin seçimin').waitFor();
  assert.match(await day.locator('.sleep-session').first().textContent(), /13:30–15:00/);
  await choose(page, day.getByRole('button', {name: /^Otomatik seçime dön/}), {date, key: nap.key, choice: 'auto'});
  await day.getByText('Senin seçimin').waitFor({state: 'detached'});

  for (const [status, message] of [[409, 'Bu oturum şu anda seçilemiyor.'], [422, 'Bu seçim şu anda kaydedilemiyor.']]) {
    await page.route(postSleep, route => route.fulfill({status, json: {detail: 'Sentetik yanıt'}}), {times: 1});
    await makeMain.click();
    await day.getByRole('status').filter({hasText: message}).waitFor();
    assert.equal(await day.getByRole('alert').count(), 0);
    assert.deepEqual(await roles.allTextContents(), ['Ana uyku', 'Ek uyku']);
  }

  const stale = page.locator(`${list} > li`).filter({hasText: 'Önceki seçim artık bir oturumla eşleşmiyor.'});
  const ready = stale.filter({has: page.getByRole('button', {name: /^Otomatik seçime dön/})});
  const marked = stale.filter({hasNot: page.getByRole('button')});
  await ready.waitFor();
  await marked.waitFor();
  assert.match(await marked.textContent(), /Otomatik kural uygulanıyor/);
  assert.equal(await marked.getByRole('button').count(), 0);
  assert.match(await ready.locator('.sleep-session').first().textContent(), /başka bir kayıttan ayırt edilemiyor/);
  assert.equal(await ready.locator('.sleep-session').first().getByRole('button').count(), 0);
  const resettable = fixture.days.find(row => row.choice_stale && row.sessions.some(session => session.choosable));
  await choose(page, ready.getByRole('button', {name: /^Otomatik seçime dön/}),
    {date: resettable.date, key: resettable.sessions.find(session => session.choosable).key, choice: 'auto'});
  await ready.waitFor({state: 'detached'});
  assert.equal(await stale.count(), 1);
  await assertNoOverflow(page);

  await page.locator('[data-history-tab="steps"]').click();
  await page.locator('#sleep-sessions').waitFor({state: 'hidden'});
  await page.route(getSleep, route => route.fulfill({status: 503, json: {detail: 'Sentetik yanıt'}}), {times: 1});
  const failed = page.waitForResponse(getSleep);
  await page.locator('[data-history-tab="sleep"]').click();
  assert.equal((await failed).status(), 503);
  await page.locator('#sleep-sessions').waitFor({state: 'hidden'});
  await page.locator('#metric-history-chart svg').waitFor();
  assert.equal(await page.locator('#metric-history-status').isVisible(), false);
  console.log('PASS Turkish history, correction and reset, both stale states, inline 409/422, and failed GET');
}

async function english(page) {
  await page.addInitScript(() => localStorage.setItem('healthos.language', 'en'));
  await mock(page);
  await open(page);
  await page.getByRole('heading', {name: 'Sleep sessions'}).waitFor();
  const day = page.locator(`${list} > li`).first();
  await day.getByText('Main sleep', {exact: true}).waitFor();
  await day.getByText('Additional sleep', {exact: true}).waitFor();
  await assertNoOverflow(page);
  console.log('PASS English mobile history and page containment');
}

async function measuredZero(page, totalLabel) {
  const [present, missing] = fixture.days;
  const response = {
    ...fixture,
    days: [{
      ...present, total_seconds: 0, main_by: null, choice_stale: false, other_sources: [],
      sessions: [{...present.sessions[0], role: 'additional', asleep_seconds: 0}],
    }, {
      ...missing, total_seconds: null, sessions_state: 'none', main_by: null,
      choice_stale: false, source: null, other_sources: [], sessions: [],
    }],
  };
  await page.route(getSleep, route => route.fulfill({json: response}), {times: 1});
  await open(page);
  await page.getByText(totalLabel, {exact: true}).waitFor();
  assert.equal(await page.locator(`${list} > li`).count(), 1);
  assert.equal(await page.locator(`${list} .sleep-session`).count(), 1);
  await assertNoOverflow(page);
}

run(async () => {
  const browser = await launch();
  try {
    const desktop = await browser.newPage({viewport: {width: 1280, height: 900}, timezoneId: 'UTC', reducedMotion: 'reduce'});
    await turkish(desktop);
    await measuredZero(desktop, "Günün toplamı: 0 dk");
    await desktop.close();
    const mobile = await browser.newPage({viewport: {width: 390, height: 844}, timezoneId: 'UTC', reducedMotion: 'reduce'});
    await english(mobile);
    await measuredZero(mobile, "Day total: 0 min");
    await mobile.close();
  } finally { await browser.close(); }
});
