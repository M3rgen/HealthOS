// Synthetic data. Kobalt, Fosfor and Pist draw a guide around the athlete (a reticle, an ellipse and
// a slanted stripe). Its centre must be the figure's own centre, within half a CSS pixel, and it must
// enclose the figure from head to floor, at every panel size (port of the Atlas 18 prototype's
// yapim/hiza.cjs). The figure's place is computed here from the panel and the camera's published
// numbers, not read back from the --figure-* properties the guides use. The other themes of themes/ draw
// none: one that does is added to GUIDED.
const assert = require('node:assert/strict');
const { installed } = require('../../frontend/preview/installed-themes.cjs');
const { BASE, launch, run, showCard } = require('./lib.cjs');
const { mock } = require('./helpers/accessibility.cjs');

const GUIDED = ['kobalt', 'fosfor', 'pist'];
const SIZES = [[1440, 900], [390, 844], [768, 1024], [320, 640], [1280, 720], [1920, 1080]];
// The male athlete: camera centre height and standing height in model units (src/atlas-models.js).
const FIGURE = { mid: .905, stature: 1.81 };

async function open(browser, theme) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await mock(page);
  await page.addInitScript(id => localStorage.setItem('healthos.appearance', JSON.stringify({ theme: id })), theme);
  await page.goto(BASE);
  await page.waitForFunction(() => document.querySelector('#body-model').dataset.modelLoaded === 'true');
  return { page, errors };
}

const settle = page => page.evaluate(() => new Promise(resolve =>
  requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(resolve)))));

const measure = page => page.evaluate(({ mid, stature }) => {
  const stage = document.querySelector('#body-model'), style = getComputedStyle(stage, '::before');
  if (style.content === 'none') return null;
  const box = stage.getBoundingClientRect(), heading = stage.parentElement.querySelector('h2').getBoundingClientRect();
  const covered = heading.bottom - box.top;
  const inset = covered > 0 ? Math.min(Math.ceil(covered + 6), Math.floor(stage.clientHeight / 5)) : 0;
  const w = stage.clientWidth, h = stage.clientHeight - inset;
  const span = 2 * Math.max(mid * 1.092, .39 * h / w);
  const foot = inset + h * (.5 + mid / span), head = foot - stature * h / span;
  const matrix = new DOMMatrix(style.transform), px = name => parseFloat(style[name]);
  const y = px('top') + matrix.f + px('height') / 2;
  return { dx: px('left') + matrix.e + px('width') / 2 - w / 2, dy: y - (head + foot) / 2,
    above: head - (y - px('height') / 2), below: y + px('height') / 2 - foot, width: px('width'), panel: w, skew: matrix.c };
}, FIGURE);

run(async () => {
  const browser = await launch();
  try {
    for (const theme of GUIDED) {
      const { page, errors } = await open(browser, theme);
      let worst = 0;
      for (const [width, height] of SIZES) {
        await page.setViewportSize({ width, height });
        await settle(page); // The tab bar follows a media query.
        await showCard(page, 'profile');
        await settle(page); // The frame follows the panel through a ResizeObserver.
        const guide = await measure(page), where = `${theme} ${width}x${height} ${JSON.stringify(guide)}`;
        assert.ok(guide, `${theme} draws its guide`);
        worst = Math.max(worst, Math.abs(guide.dx), Math.abs(guide.dy));
        assert.ok(Math.abs(guide.dx) <= .5 && Math.abs(guide.dy) <= .5, `off centre: ${where}`);
        assert.ok(guide.above >= 0 && guide.below >= 0, `cuts the figure: ${where}`);
        assert.ok(guide.width <= guide.panel, `wider than the panel: ${where}`);
        if (theme === 'pist') assert.ok(guide.skew < -.1, `the stripe is slanted: ${where}`);
      }
      assert.deepEqual(errors, []);
      console.log(`PASS ${theme}: guide centred on the figure at ${SIZES.length} sizes, largest error ${worst.toFixed(3)} CSS px`);
      await page.close();
    }
    for (const theme of ['nil', ...installed().filter(id => !GUIDED.includes(id))]) {
      const { page } = await open(browser, theme);
      assert.equal(await measure(page), null, `${theme} draws no guide`);
      await page.close();
    }
    console.log('PASS the other themes draw no guide');
  } finally { await browser.close(); }
});
