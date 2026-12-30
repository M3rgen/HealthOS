// Synthetic fixtures. The figure's region lights in the real page (ports the light part of the
// Atlas 18 prototype's yapim/steps.cjs): a metric card under the pointer or keyboard focus lights
// its region with the card's value beside it, a missing value lights nothing, the feet light stays
// on shoes and ankles, and a still figure draws once per light and rests again.
const assert = require('node:assert/strict');
const { BASE, launch, run } = require('./lib.cjs');
const { mock, tabTo } = require('./helpers/accessibility.cjs');
const { difference, figureFrame, lightOf } = require('./helpers/figure.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

async function open(browser, { dashboard = fx.dashboard, theme = null, ...options } = {}) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce', ...options });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(() => {
    window.figureDraws = 0;
    const draw = WebGL2RenderingContext.prototype.drawElements;
    WebGL2RenderingContext.prototype.drawElements = function (...args) {
      if (this.canvas.closest?.('#body-model')) window.figureDraws++;
      return draw.apply(this, args);
    };
  });
  await mock(page);
  if (theme) await page.addInitScript(id => localStorage.setItem('healthos.appearance', JSON.stringify({ theme: id })), theme);
  await page.route('**/api/dashboard?*', route => route.fulfill({ json: dashboard(new URL(route.request().url()).searchParams) }));
  await page.goto(BASE);
  await page.waitForSelector('#body-model[data-model-loaded]');
  await page.waitForSelector('.figure-regions', { state: 'attached' });
  await page.waitForTimeout(800); // the canvas fades in
  return { page, errors };
}

run(async () => {
  const browser = await launch();
  try {
    const { page, errors } = await open(browser);
    const away = () => page.mouse.move(700, 5);
    await away();
    const plain = await figureFrame(page);
    for (const [region, value] of [['steps', '5.847 adım'], ['sleep', '7 sa 26 dk'], ['heart', '55 atım/dk']]) {
      await page.locator(`.${region}-card`).hover();
      assert.equal(await lightOf(page), region, `${region} card under the pointer`);
      assert.equal((await page.locator('.region-tag').innerText()).trim(), value);
      assert.equal(await page.locator('.region-tag').getAttribute('aria-hidden'), 'true', 'a passing light has no button');
      await away();
      await page.waitForFunction(() => !document.getElementById('body-model').dataset.figureLight);
      assert.equal(await page.locator('.region-tag').isVisible(), false);
    }
    // Keyboard focus keeps the light as long as it stays, so its picture can be taken in peace.
    await page.locator('#sync-button').focus();
    for (const [region, from, to] of [['steps', .79, 1.03], ['sleep', -.06, .24], ['heart', .13, .44]]) {
      await tabTo(page, `[data-history-metric="${region}"]`);
      await page.waitForFunction(name => document.getElementById('body-model').dataset.figureLight === name, region);
      await page.waitForTimeout(100);
      const drawn = await page.evaluate(() => window.figureDraws);
      const change = difference(plain, await figureFrame(page));
      assert.ok(change.count > 50, `${region}: ${change.count} changed pixels`);
      assert.ok(change.from >= from && change.to <= to, `${region}: the light reaches ${change.from.toFixed(3)}–${change.to.toFixed(3)} of the figure`);
      await page.waitForTimeout(400);
      assert.equal(await page.evaluate(() => window.figureDraws), drawn, `${region}: a still figure rests under a light`);
    }
    await page.keyboard.press('Escape');
    assert.equal(await lightOf(page), null, 'Escape ends the light');
    assert.deepEqual(errors, []);
    await page.close();
    console.log('PASS region lights: cards under pointer and focus, inside their region, no draws at rest');

    // Fosfor shows the figure in one green; its regions share one light, which keeps its own hue on it (Eugenia Red).
    const green = await open(browser, { theme: 'fosfor' });
    await green.page.mouse.move(700, 5);
    const unlit = await figureFrame(green.page), figurePixels = [];
    for (let i = 0; i < unlit.data.length; i += 4) if (unlit.data[i + 1] > 150) figurePixels.push(i);
    assert.ok(figurePixels.length > 5000 && figurePixels.every(i => unlit.data[i + 1] > unlit.data[i] && unlit.data[i + 1] > unlit.data[i + 2]), 'the unlit figure is green');
    for (const region of ['steps', 'sleep', 'heart']) {
      await green.page.locator(`.${region}-card`).hover();
      await green.page.waitForFunction(name => document.getElementById('body-model').dataset.figureLight === name, region);
      await green.page.waitForTimeout(150);
      const lit = await figureFrame(green.page), warm = figurePixels.filter(i => lit.data[i] > lit.data[i + 1] + 10).length;
      assert.ok(warm > 150, `fosfor ${region}: ${warm} pixels of the figure left the green`);
    }
    assert.deepEqual(green.errors, []);
    await green.page.close();
    console.log('PASS Fosfor: the light keeps its hue on the green figure in every region');

    const empty = await open(browser, { dashboard: query => {
      const data = fx.dashboard(query);
      return { ...data, days: data.days.map(row => ({ ...row, steps: null, sleep_seconds: 0 })) };
    } });
    await empty.page.locator('.steps-card').hover();
    await empty.page.waitForTimeout(200);
    assert.equal(await lightOf(empty.page), null, 'no steps, no light');
    await empty.page.locator('.sleep-card').hover();
    assert.equal(await lightOf(empty.page), 'sleep', 'zero is a measured value');
    assert.deepEqual(empty.errors, []);
    await empty.page.close();
    console.log('PASS a missing value lights nothing');

    // A phone's profile tab opens after the regions were set up. Until the browser has measured the
    // stage the layer has no place: it offers no zone and lies over no button under the figure. That
    // is measured in the same task as the click, before any frame.
    for (const language of ['tr', 'en']) {
      const phone = await browser.newPage({ viewport: { width: 390, height: 450 }, reducedMotion: 'reduce', hasTouch: true });
      await phone.addInitScript(lang => localStorage.setItem('healthos.language', lang), language);
      await mock(phone);
      await phone.route('**/api/dashboard?*', route => route.fulfill({ json: fx.dashboard(new URL(route.request().url()).searchParams) }));
      await phone.goto(BASE);
      await phone.waitForSelector('.region-zone', { state: 'attached' });
      const look = (open = false) => phone.evaluate(open => {
        const hidden = !document.getElementById('body-model').clientHeight;
        if (open) document.getElementById('overview-tab-profile').click();
        const covered = ['profile-sex', 'body-review-open'].filter(id => {
          const button = document.getElementById(id);
          button.scrollIntoView({ block: 'center' });
          const r = button.getBoundingClientRect();
          return !button.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
        });
        const zones = [...document.querySelectorAll('.region-zone')].filter(zone => zone.checkVisibility({ visibilityProperty: true }));
        return { hidden, placed: document.querySelector('.figure-regions').style.height !== '', covered,
          zones: zones.length, missed: zones.filter(zone => {
            zone.scrollIntoView({ block: 'center' });
            const r = zone.getBoundingClientRect();
            return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2) !== zone;
          }).length };
      }, open);
      assert.deepEqual(await look(true), { hidden: true, placed: false, covered: [], zones: 0, missed: 0 }, `${language}: the buttons under the figure before the first measurement`);
      await phone.waitForFunction(() => document.querySelector('.figure-regions').style.height !== '');
      assert.deepEqual(await look(), { hidden: false, placed: true, covered: [], zones: 3, missed: 0 }, `${language}: the placed regions and the buttons under them`);
      await phone.close();
    }
    console.log('PASS 390x450: the regions cover no button before or after their first measurement');
  } finally { await browser.close(); }
});
