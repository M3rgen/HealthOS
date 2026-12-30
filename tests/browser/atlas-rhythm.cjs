// Synthetic fixtures, a fake clock. The figure's rhythm in the real page (port of the Atlas 18
// prototype's yapim/ritim.cjs, with tolerances): the first stripe transition follows one breath,
// the next comes about 15.6 s later; pointer movement over the metric cards keeps it away until 8 s
// after the last movement and the end of a breath; a hidden page holds the clock. Also reports the
// WebGL draws a minute of animation costs (the breath is capped at 30 frames a second).
const assert = require('node:assert/strict');
const { BASE, launch, run, showCard } = require('./lib.cjs');
const { mock } = require('./helpers/accessibility.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const STEP = 250;

async function open(browser) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 }, reducedMotion: 'no-preference' });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  // Paused: time moves only when the check runs the clock, never with the machine's speed.
  await page.clock.install({ time: new Date(new Date(fx.NOW).getTime() - 10000) });
  await page.clock.pauseAt(new Date(fx.NOW));
  await page.addInitScript(() => {
    // lib.cjs starts every check still; here the preference is never set, so the figure animates.
    localStorage.removeItem('healthos.motion');
    window.figureDraws = 0;
    for (const type of [WebGLRenderingContext, WebGL2RenderingContext]) for (const name of ['drawArrays', 'drawElements', 'drawArraysInstanced', 'drawElementsInstanced']) {
      const draw = type.prototype[name];
      if (!draw) continue;
      type.prototype[name] = function (...args) {
        if (this.canvas.closest?.('#body-model')) window.figureDraws++;
        return draw.apply(this, args);
      };
    }
  });
  await mock(page);
  await page.goto(BASE);
  for (let i = 0; i < 400; i++) {
    await page.clock.runFor(16);
    if (await page.evaluate(() => document.getElementById('body-model')?.dataset.figurePhase)) break;
    if (i % 10 === 0) await showCard(page, 'profile').catch(() => {});
    await page.waitForTimeout(25);
  }
  assert.equal(await page.evaluate(() => document.getElementById('body-model').dataset.figurePhase), 'breath', 'the page opens on the breathing figure');
  return { page, errors };
}

const state = page => page.evaluate(() => {
  const { figureSweeps, figureBreaths, figurePhase } = document.getElementById('body-model').dataset;
  return { sweeps: Number(figureSweeps), breaths: Number(figureBreaths), phase: figurePhase, draws: window.figureDraws };
});

/** Steps the clock in 250 ms steps; returns when each transition started (s since the first frame). */
async function watch(page, steps, { reading = false } = {}) {
  const card = await page.locator('.steps-card').boundingBox();
  const starts = [];
  let last = 0, sweeps = 0;
  for (let i = 0; i < steps; i++) {
    if (reading && i >= 26 && i <= 80 && i % 8 === 0) { await page.mouse.move(card.x + 20 + i, card.y + 30); last = i * STEP / 1000; }
    await page.clock.runFor(STEP);
    const now = await state(page);
    if (now.sweeps > sweeps) { sweeps = now.sweeps; starts.push((i + 1) * STEP / 1000); }
  }
  return { starts, last };
}

const near = (actual, expected, message) => assert.ok(Math.abs(actual - expected) <= .3, `${message}: ${actual} s, expected ${expected} s`);

run(async () => {
  const browser = await launch();
  try {
    {
      const { page, errors } = await open(browser);
      const { starts } = await watch(page, 80);
      assert.equal(starts.length, 2, `transitions in 20 s: ${starts}`);
      near(starts[0], 2.4, 'first transition');
      near(starts[1], 18, 'second transition');
      const before = await state(page);
      await page.clock.runFor(15600);
      const after = await state(page);
      const perMinute = Math.round((after.draws - before.draws) * 60 / 15.6);
      console.log(`INFO one idle rhythm (15.6 s: one transition, four breaths) costs ${after.draws - before.draws} WebGL draws, about ${perMinute} a minute`);
      await page.evaluate(() => {
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        document.dispatchEvent(new Event('visibilitychange'));
      });
      const hidden = await state(page);
      await page.clock.runFor(20000);
      const held = await state(page);
      assert.deepEqual({ ...held, draws: 0 }, { ...hidden, draws: 0 }, 'a hidden page holds the rhythm');
      assert.equal(held.draws, hidden.draws, 'and draws nothing');
      assert.deepEqual(errors, []);
      console.log(`PASS idle: transitions at ${starts.join(' s and ')} s (one breath, then 15.6 s); a hidden page holds the clock`);
      await page.close();
    }
    {
      const { page, errors } = await open(browser);
      const { starts, last } = await watch(page, 140, { reading: true });
      assert.equal(starts.length, 2, `transitions in 35 s: ${starts}`);
      near(starts[0], 2.4, 'first transition');
      assert.ok(starts[1] >= last + 8 && starts[1] <= last + 8 + 2.4 + .3,
        `the second transition waits 8 s after the last movement (${last} s) and for the end of a breath: ${starts[1]} s`);
      assert.ok((await state(page)).breaths >= 10, 'the figure kept breathing while the data was read');
      assert.deepEqual(errors, []);
      console.log(`PASS reading: last movement at ${last} s, next transition at ${starts[1]} s`);
      await page.close();
    }
  } finally { await browser.close(); }
});
