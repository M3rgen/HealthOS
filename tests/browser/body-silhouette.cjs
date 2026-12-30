// Synthetic fixtures, the real model. The loading silhouette pulses only while a model loads: not
// under a drawn athlete, and not when a lost GPU context uncovers it again. The computed animation
// is read, because the viewer's own draw counters cannot see a CSS animation.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { BASE, launch, run, until } = require('./lib.cjs');

const silhouette = page => page.evaluate(() => {
  const fallback = document.querySelector('#body-model .model-fallback'), svg = fallback.querySelector('svg');
  return {
    name: getComputedStyle(svg).animationName,
    running: svg.getAnimations().filter(animation => animation instanceof CSSAnimation).length,
    visible: getComputedStyle(fallback).visibility === 'visible',
  };
});
const PULSE = { name: 'model-loading', running: 1, visible: true };
const STILL = { name: 'none', running: 0, visible: true };
const COVERED = { ...STILL, visible: false };

async function check(browser, { motion, reducedMotion }) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 }, reducedMotion });
  const name = `animation ${motion ? 'on' : 'off'}, reduced motion ${reducedMotion}`;
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(value => localStorage.setItem('healthos.motion', value), String(motion));
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const models = [];
  await page.route('**/*', async route => {
    const url = new URL(route.request().url()), p = url.pathname;
    if (p.endsWith('.glb')) { models.push(p); await gate; return route.continue(); }
    if (p === '/health') return route.fulfill({ json: fx.health });
    if (p === '/api/dashboard') return route.fulfill({ json: fx.dashboard(url.searchParams) });
    if (/^\/(api|sync|auth|google-health)\//.test(p)) return route.fulfill({ status: 404, json: {} });
    return route.continue();
  });
  await page.routeWebSocket(/\/api\/codex\/chat$/, () => {});
  const drawn = () => page.waitForFunction(() => document.getElementById('body-model').dataset.modelLoaded === 'true', undefined, { timeout: 60000 });
  const covered = message => until(async () => !(await silhouette(page)).visible, message, 5000);
  try {
    await page.goto(BASE);
    await until(() => models.length === 1, 'the model is requested', 60000);
    assert.deepEqual(await silhouette(page), reducedMotion === 'reduce' ? STILL : PULSE, `${name}: loading`);
    release();
    await drawn();
    await covered(`${name}: the silhouette fades under the athlete`);
    assert.deepEqual(await silhouette(page), COVERED, `${name}: loaded`);
    if (motion) {
      // Switched off on the loaded figure, as in Sistem › Görünüm.
      await page.evaluate(() => document.getElementById('model-motion').click());
      await page.waitForFunction(() => document.getElementById('body-model').dataset.figurePhase === 'still');
      assert.deepEqual(await silhouette(page), COVERED, `${name}: switched off`);
    }
    await page.evaluate(() => {
      const canvas = document.querySelector('#body-model canvas');
      window.loseExtension = (canvas.getContext('webgl2') || canvas.getContext('webgl')).getExtension('WEBGL_lose_context');
      window.loseExtension.loseContext();
    });
    await page.waitForFunction(() => !('modelLoaded' in document.getElementById('body-model').dataset));
    await until(async () => (await silhouette(page)).visible, `${name}: the silhouette returns`, 5000);
    assert.deepEqual(await silhouette(page), STILL, `${name}: context lost`);
    await page.evaluate(() => window.loseExtension.restoreContext());
    await drawn();
    await covered(`${name}: the athlete returns`);
    assert.deepEqual(await silhouette(page), COVERED, `${name}: context restored`);
    assert.deepEqual(errors, []);
    console.log(`PASS ${name}: ${reducedMotion === 'reduce' ? 'the silhouette is always still' : 'a pulse while loading only'}`);
  } finally { release(); await page.close(); }
}

run(async () => {
  const browser = await launch();
  try {
    await check(browser, { motion: true, reducedMotion: 'no-preference' });
    await check(browser, { motion: false, reducedMotion: 'no-preference' });
    await check(browser, { motion: true, reducedMotion: 'reduce' });
  } finally { await browser.close(); }
});
