const assert = require('node:assert/strict');
const { BASE } = require('../lib.cjs');
const { mock } = require('../../../frontend/preview/shoot.cjs');
const fx = require('../../../frontend/preview/fixtures.cjs');

async function pluginPage(browser, {width = 1280, height = 720, en = true, enlarged = false, active = false, development = false} = {}) {
  const page = await browser.newPage({viewport:{width,height}, locale:en ? 'en-US' : 'tr-TR', reducedMotion:'reduce'});
  const problems = [];
  page.on('pageerror', error => problems.push(error.message));
  if (enlarged) {
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Page.setFontSizes', {fontSizes:{standard:32, fixed:26}});
  }
  // The fixed clock puts a 16 ms timer in the place of requestAnimationFrame. It also ticks while a stylesheet holds
  // the first paint back, so a check of what is painted asks for the browser's own frames, kept here before the clock.
  await page.addInitScript(() => { window.paintedFrame = requestAnimationFrame.bind(window); });
  await page.clock.setFixedTime(new Date(fx.NOW));
  const state = await mock(page, BASE, problems, development ? 'development-plugin' : active ? 'active-plugin' : undefined);
  return {page, state, problems};
}
function manager(page) { return page.locator('.plugin-manager'); }
function action(page, name) { return manager(page).getByRole('button',{name,exact:true}); }
async function close(page, problems) {
  await page.close();
  assert.deepEqual(problems, [], 'the shell only loaded expected requests on this origin');
}
module.exports = {pluginPage, manager, action, close};
