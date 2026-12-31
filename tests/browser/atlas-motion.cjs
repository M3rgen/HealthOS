// Synthetic fixtures, a fake clock, real frames. The Atlas figure's motion as the owner approved it
// (port of the Atlas 18 prototype's yapim/verify-breath.cjs with tolerances instead of pixel hashes):
// the breath shows in the torso, the head rises with it but does not turn, the feet stay planted
// while the weight shifts, the breath ends where it began, and the stripes carry the figure upward
// and bring it back from below. Needs a model with the Atlas joints; with the previous figures
// (the public build until the Atlas models are packaged) it skips. The bone-level measurements
// (9 mm chest rise, lagging hands, 5–6 mm pelvis shift) are unit tests: atlas-rig.test.mjs.
const assert = require('node:assert/strict');
const { BASE, launch, run, showCard, skip, STEP_TIMEOUT } = require('./lib.cjs');
const { mock } = require('./helpers/accessibility.cjs');
const { hasWebgl2 } = require('./helpers/webgl.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

/** The figure's panel as RGBA, with the published figure frame (CSS px from the panel's top). */
async function frame(page) {
  const model = page.locator('#body-model');
  const box = await model.boundingBox();
  const png = (await page.screenshot({ clip: box })).toString('base64');
  const picture = await page.evaluate(async data => {
    const image = new Image();
    image.src = `data:image/png;base64,${data}`;
    await image.decode();
    const canvas = document.createElement('canvas');
    canvas.width = image.width; canvas.height = image.height;
    const context = canvas.getContext('2d');
    context.drawImage(image, 0, 0);
    const style = getComputedStyle(document.getElementById('body-model'));
    const y = parseFloat(style.getPropertyValue('--figure-y')), h = parseFloat(style.getPropertyValue('--figure-h'));
    // As base64: a list of half a million numbers per picture takes far longer to hand over.
    const bytes = context.getImageData(0, 0, image.width, image.height).data;
    let text = '';
    for (let i = 0; i < bytes.length; i += 8192) text += String.fromCharCode(...bytes.subarray(i, i + 8192));
    return { width: image.width, height: image.height, data: btoa(text), top: y - h / 2, h };
  }, png);
  return { ...picture, data: Buffer.from(picture.data, 'base64') };
}

// Pixels that differ from the panel's background (sampled in the top corners) belong to the figure.
function analyse(picture) {
  const { width, data } = picture;
  const at = (x, y) => 4 * (y * width + x);
  const bg = [0, 1, 2].map(c => (data[at(2, 2) + c] + data[at(width - 3, 2) + c]) / 2);
  const ink = (x, y) => Math.abs(data[at(x, y)] - bg[0]) + Math.abs(data[at(x, y) + 1] - bg[1]) + Math.abs(data[at(x, y) + 2] - bg[2]) > 60;
  return { ...picture, ink };
}
/** Centroid and extent of figure pixels between two fractions of the figure's height. */
function band(picture, from, to) {
  const y0 = Math.max(0, Math.round(picture.top + from * picture.h)), y1 = Math.min(picture.height, Math.round(picture.top + to * picture.h));
  let n = 0, sx = 0, sy = 0, left = Infinity, right = -Infinity, first = Infinity;
  for (let y = y0; y < y1; y++) for (let x = 0; x < picture.width; x++) {
    if (!picture.ink(x, y)) continue;
    n++; sx += x; sy += y; left = Math.min(left, x); right = Math.max(right, x); first = Math.min(first, y);
  }
  return { n, x: sx / n, y: sy / n, width: right - left, first, y0, y1 };
}
/** Mean absolute colour difference (0–255) between two pictures inside a band. */
function difference(a, b, from = 0, to = 1) {
  const y0 = Math.max(0, Math.round(a.top + from * a.h)), y1 = Math.min(a.height, Math.round(a.top + to * a.h));
  let sum = 0, count = 0;
  for (let i = 4 * y0 * a.width; i < 4 * y1 * a.width; i++) if (i % 4 !== 3) { sum += Math.abs(a.data[i] - b.data[i]); count++; }
  return sum / count;
}
/** Inline styles on the figure's canvas; '' gives a property back to the page. */
const dress = (page, style) => page.evaluate(values => { Object.assign(document.querySelector('#body-model canvas').style, values); }, style);
/** The panel without its figure (the page's clock stands still). */
async function emptyPanel(page) {
  await dress(page, { visibility: 'hidden' });
  const picture = await frame(page);
  await dress(page, { visibility: '' });
  return picture;
}
/**
 * What the figure's canvas itself draws, without the theme's colours: the same frame over black and
 * over white gives every pixel's opacity (`cover`, 0–1). `contrast` is how far that ink then stands
 * out from the panel behind it (0–765). The theme's CSS filter is off (a drop shadow is no stripe)
 * and the canvas lies above the panel's heading and guides. Rows from the shoes down are left out:
 * the floor ring lies there and is no stripe.
 */
async function layer(page, empty) {
  const over = async background => { await dress(page, { background, filter: 'none', zIndex: '9999' }); return frame(page); };
  const black = await over('#000'), white = await over('#fff');
  const { width, h } = black, height = Math.round(black.top + .95 * h);
  const cover = new Float32Array(width * height), contrast = new Float32Array(width * height);
  for (let i = 0; i < cover.length; i++) {
    for (let c = 4 * i; c < 4 * i + 3; c++) cover[i] += (1 - (white.data[c] - black.data[c]) / 255) / 3;
    for (let c = 4 * i; c < 4 * i + 3; c++) contrast[i] += Math.abs(black.data[c] - cover[i] * empty.data[c]);
  }
  return { width, height, top: black.top, h, cover, contrast };
}
/** Gives the canvas back to the page. Chromium keeps the old backing under a CSS filter unless a transparent one is painted first. */
async function undress(page) {
  await dress(page, { background: 'transparent' });
  await frame(page);
  await dress(page, { background: '', filter: '', zIndex: '' });
}
const sum = values => values.reduce((total, value) => total + value, 0);
/** Centroid height of what is drawn, each pixel weighing its opacity (smaller is higher on screen). */
const centre = ({ width, cover }) => cover.reduce((total, value, i) => total + value * Math.floor(i / width), 0) / sum(cover);
/**
 * How far the bars moved between two frames a moment apart: the vertical shift (px, negative is
 * upward) at which the second frame matches the first best. Two frames without a common pixel
 * (nothing drawn) give 0, no movement.
 */
function flow(a, b, reach = 32) {
  let moved = 0, best = 0;
  for (let shift = -reach; shift <= reach; shift++) {
    let ab = 0, aa = 0, bb = 0;
    for (let y = Math.max(0, -shift); y < Math.min(a.height, a.height - shift); y++) for (let x = 0; x < a.width; x++) {
      const p = a.cover[y * a.width + x], q = b.cover[(y + shift) * a.width + x];
      ab += p * q; aa += p * p; bb += q * q;
    }
    const match = ab / Math.sqrt(aa * bb);
    if (match > best) { best = match; moved = shift; }
  }
  return moved;
}

// How well it can be seen: the stripes carry the figure's full light ink and none of its shading, so
// they stand out from the panel at least about as strongly as the figure at rest (.9; the themes
// give male 1.02 and up). On Baskı's paper the light ink would vanish (about .6), so its stripes are
// dark (--figure-streak-core in its sheet) and give male about 2.6.
const VISIBLE = .9;
/** Part of the resting figure's ink that is drawn. */
const shareOf = (picture, still) => sum(picture.cover) / sum(still.cover);
/** How strongly the drawn ink stands out beside the resting figure's. */
const strengthOf = (picture, still) => sum(picture.contrast) / sum(still.contrast) / shareOf(picture, still);
const standsOut = (strength, when) => assert.ok(strength > VISIBLE, `the stripes stand out from the panel, ${when} (${strength} of the resting figure's contrast, at least ${VISIBLE})`);

const BROKEN = 'synthetic-unreadable.glb';

async function open(browser, figure, { theme, broken = false } = {}) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: 'no-preference' });
  try { return await loadFigure(page, figure, { theme, broken }); }
  catch (error) { await page.close(); throw error; }
}

async function loadFigure(page, figure, { theme, broken }) {
  const errors = [];
  let manifest, badModelResponse;
  page.on('pageerror', error => errors.push(error.message));
  page.on('response', response => {
    const path = new URL(response.url()).pathname;
    if (path === '/models/figures.json') manifest = response;
    if (path.startsWith('/models/') && path.endsWith('.glb') && response.status() >= 400) badModelResponse = response.status();
  });
  await page.clock.install({ time: new Date(new Date(fx.NOW).getTime() - 10000) });
  await page.clock.pauseAt(new Date(fx.NOW));
  await page.addInitScript(choice => {
    localStorage.setItem('healthos.motion', 'true');
    localStorage.setItem('healthos.profile.sex', choice);
  }, figure);
  if (theme) await page.addInitScript(id => localStorage.setItem('healthos.appearance', JSON.stringify({ theme: id })), theme);
  await mock(page);
  await page.route('**/api/profile', route => route.fulfill({ json: { sex: figure, updated_at: fx.NOW } }));
  if (broken) {
    await page.route('**/models/figures.json', route => route.fulfill({ json: { [figure]: BROKEN } }));
    await page.route(`**/models/${BROKEN}`, route => route.fulfill({ status: 404, body: 'Synthetic missing model' }));
  }
  await page.goto(BASE);
  await showCard(page, 'profile');
  const stage = page.locator('#body-model');
  const state = () => stage.evaluate(el => ({
    ...el.dataset, fallback: Boolean(el.querySelector('.model-fallback:not(.model-loading)') && !el.querySelector('canvas')),
  }));
  let model = await state();
  for (const deadline = Date.now() + STEP_TIMEOUT; Date.now() < deadline; model = await state()) {
    if (errors.length || model.modelFailed || model.fallback || (manifest && (model.figureMissing || model.modelLoaded && model.model === figure))) break;
    await page.clock.runFor(16);
    await page.waitForTimeout(25);
  }
  assert.deepEqual(errors, [], `${figure}: page errors while loading the figure`);
  assert.ok(manifest?.ok(), `${figure}: figure manifest was not served successfully (HTTP ${manifest?.status() ?? 'no response'})`);
  const files = await manifest.json();
  assert.ok(files && typeof files === 'object' && !Array.isArray(files), 'the figure manifest must be an object');
  if (!Object.hasOwn(files, figure)) {
    assert.ok(model.figureMissing && !model.modelLoaded, `${figure}: an unlisted figure must show its missing-model state`);
    return { page, errors, unavailable: 'not listed in figures.json' };
  }
  assert.ok(model.modelLoaded && model.model === figure && !model.figureMissing && !model.modelFailed && !model.fallback,
    `${figure}: listed model ${JSON.stringify(files[figure])} did not draw${badModelResponse ? ` (HTTP ${badModelResponse})` : ''}: ${JSON.stringify(model)}`);
  assert.ok(['atlas', 'none'].includes(model.figureRig), `${figure}: the loaded model must report its rig`);
  if (model.figureRig === 'none') return { page, errors, unavailable: 'loaded without Atlas joints' };
  // The canvas fades in over 0.45 s of real time (a CSS transition the fake clock does not drive).
  await page.waitForTimeout(800);
  return { page, errors, model };
}

async function check(browser, figure) {
  const { page, errors, model, unavailable } = await open(browser, figure);
  try {
    if (unavailable) {
      console.log(`INFO ${figure}: ${unavailable}; motion was not measured`);
      return false;
    }
    assert.equal(model.model, figure);
    assert.equal(model.figurePhase, 'breath');
    // Seconds since the first frame (cycle time 1.85 s); breath frames draw at most every 33 ms.
    let now = 0;
    const until = async seconds => { await page.clock.runFor(Math.round((seconds - now) * 1000)); now = seconds; };
    const at = async seconds => { await until(seconds); return analyse(await frame(page)); };
    const empty = await emptyPanel(page);
    const rest = await at(0), peak = await at(1.03), end = await at(2.37);
    assert.equal(await page.evaluate(() => document.getElementById('body-model').dataset.figurePhase), 'breath');
    const torso = difference(rest, peak, .2, .5), legs = difference(rest, peak, .55, .85);
    const feet = difference(rest, peak, .95, 1.02), back = difference(rest, end);
    const [head0, head1] = [rest, peak].map(picture => band(picture, -.02, .12));
    const [shoe0, shoe1] = [rest, peak].map(picture => band(picture, .95, 1.02));
    const stats = {
      torso, legs, feet, back, headShift: head1.x - head0.x, headWidth: head1.width - head0.width,
      headRise: head0.first - head1.first, shoeShift: shoe1.x - shoe0.x,
    };
    console.log(`INFO ${figure}`, JSON.stringify(stats, (key, value) => (typeof value === 'number' ? +value.toFixed(3) : value)));
    assert.ok(torso > 1.5, `the breath shows in the torso (${torso})`);
    assert.ok(legs > .3, `the weight shift moves the legs a little (${legs})`);
    assert.ok(feet < legs && feet < .2, `the feet stay planted (${feet})`);
    assert.ok(Math.abs(stats.shoeShift) < .35, `the shoes do not slide (${stats.shoeShift} px)`);
    assert.ok(Math.abs(stats.headShift) < .35, `the head does not turn: its centre moves ${stats.headShift} px sideways`);
    assert.ok(Math.abs(stats.headWidth) <= 1, `the head does not turn: its width changes by ${stats.headWidth} px`);
    assert.ok(stats.headRise >= 0 && stats.headRise <= 4, `the head is carried up a little (${stats.headRise} px)`);
    assert.ok(back < torso / 4, `the breath ends where it began (${back} vs ${torso})`);

    // The stripes: the figure leaves upward (4.25–6 s of the cycle, 2.4–4.15 s here) and the same
    // athlete arrives from below (0–1.85 s, 4.15–6 s here), then stands exactly as before. All of it
    // is read from what the canvas draws, not from the panel behind it. Amount, contrast and rise are
    // measured against the same figure at rest, so one limit serves both figures. Only the contrast
    // looks at the theme's colours.
    const still = await layer(page, empty);
    const sample = async seconds => { await until(seconds); return layer(page, empty); };
    const flowing = async seconds => { const first = await sample(seconds); return { first, shift: flow(first, await sample(seconds + .032)) }; };
    const start = await sample(3.0), leave = await flowing(3.5), high = await flowing(3.8), seam = await flowing(4.1);
    const arrive = await flowing(4.4), settle = await flowing(4.9);
    const moments = { covered: start, leaving: leave.first, 'nearly gone': high.first, 'between the figures': seam.first, arriving: arrive.first, settling: settle.first };
    const of = read => Object.fromEntries(Object.entries(moments).map(([when, picture]) => [when, read(picture)]));
    const share = of(picture => shareOf(picture, still));
    const strength = of(picture => strengthOf(picture, still));
    const y = of(centre), rise = (from, to) => (y[from] - y[to]) / still.h;
    const rises = { leaving: rise('covered', 'leaving'), 'nearly gone': rise('covered', 'nearly gone'), arriving: rise('arriving', 'settling') };
    const flows = { leaving: leave.shift, 'nearly gone': high.shift, 'between the figures': seam.shift, arriving: arrive.shift, settling: settle.shift };
    console.log(`INFO ${figure} stripes`, JSON.stringify({ share, strength, rises, flows }, (key, value) => (typeof value === 'number' ? +value.toFixed(3) : value)));
    // How much is drawn. A bar fills just under half of its cell (.51 × .96, atlas/strands-vertex.glsl) and
    // its soft edges take more, so a covered figure keeps about .3 of its ink: a property of the grid,
    // hardly of the outline. More than .45 means the figure itself still stands there. The other
    // moments have fewer bars in view. The limits are 70 to 80 % of what the approved motion draws for
    // male, so clearly fainter, thinner or fewer stripes fail.
    assert.ok(share.covered < .45, `the stripes replace the figure (${share.covered} of its ink is still drawn)`);
    for (const [when, least] of Object.entries({ covered: .24, leaving: .18, 'nearly gone': .115, 'between the figures': .036, arriving: .09, settling: .18 })) {
      assert.ok(share[when] > least, `enough of the stripes is drawn, ${when} (${share[when]} of the resting figure's ink, at least ${least})`);
      standsOut(strength[when], when);
    }
    // Where it is: the drawn ink as a whole rises, in figure heights. How far still varies a little with
    // the figure's outline and with which frame the clock stops at.
    assert.ok(rises.leaving > .025, `leaving bars carry the figure upward (${rises.leaving} of its height)`);
    assert.ok(rises['nearly gone'] > .1, `leaving bars carry the figure up and out (${rises['nearly gone']} of its height)`);
    assert.ok(rises.arriving > .1, `arriving bars rise from below (${rises.arriving} of its height)`);
    // Which way the bars themselves move from one moment to the next. Their speed belongs to the
    // stripes and not to the outline. 32 ms is one or two drawn frames, and the slowest moment
    // (settling) moves 5–6 px in two, so about 3 px in one; the limit leaves 1 px for rounding.
    for (const [when, shift] of Object.entries(flows)) assert.ok(shift <= -2, `the bars flow upward, ${when} (${shift} px in 32 ms)`);
    await undress(page);
    const again = await at(6.05);
    assert.equal(await page.evaluate(() => document.getElementById('body-model').dataset.figureSweeps), '1');
    const repeat = difference(rest, again);
    assert.ok(repeat < torso / 4, `the same athlete stands as before the transition (${repeat})`);
    assert.deepEqual(errors, []);
    console.log(`PASS ${figure}: breath in the torso, head carried without turning, feet planted, upward stripes, same athlete back`);
    return true;
  } finally { await page.close(); }
}

/**
 * Parts of the figure, by the distance from its midline and the height from the crown, in figure heights.
 * @type {Record<string, (x: number, y: number) => boolean>}
 */
const PARTS = {
  whole: () => true, head: (x, y) => y < .14, torso: (x, y) => y >= .14 && y < .48, legs: (x, y) => y >= .48,
  // The torso's midline has an ink of its own (streakCore); the coloured stripes beside it make up for it.
  'middle of the torso': (x, y) => x < .04 && y >= .14 && y < .48,
};
/** What a `layer` holds inside one part. */
function part({ width, top, h, cover, contrast }, inside) {
  const kept = (_, i) => inside(Math.abs(i % width - width / 2) / h, (Math.floor(i / width) - top) / h);
  return { cover: cover.filter(kept), contrast: contrast.filter(kept) };
}

/**
 * The contrast alone, on a light ground. The check above sees the default theme, which is dark, where
 * light stripes always show. Baskı's dark ink stands far above the limit, so white stripes on one part of
 * the body or in one phase would vanish in an average: every part is held to the limit by itself, with
 * the bars in place before they leave, in flight, and in place again as the next figure.
 */
async function checkOnPaper(browser) {
  const { page, errors, unavailable } = await open(browser, 'male', { theme: 'baski' });
  try {
    if (unavailable) { console.log(`INFO male: ${unavailable}; Baskı stripes were not measured`); return; }
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), 'baski');
    const empty = await emptyPanel(page), still = await layer(page, empty);
    let steps = 0;
    const strengths = {};
    for (const [when, seconds] of Object.entries({ covered: 3, 'in flight': 3.75, 'back in place': 5.1 })) {
      // The largest steps the figure's clock takes (atlas-loop.js), one drawn frame each.
      for (; steps < Math.round(seconds / .075); steps++) await page.clock.fastForward(75);
      const picture = await layer(page, empty);
      strengths[when] = Object.fromEntries(Object.entries(PARTS).map(([name, inside]) => [name, strengthOf(part(picture, inside), part(still, inside))]));
      if (when !== 'in flight') assert.ok(shareOf(picture, still) < .45, `the stripes replace the figure on Baskı's paper, ${when}`);
    }
    console.log("INFO male stripes on Baskı's paper", JSON.stringify(strengths, (key, value) => (typeof value === 'number' ? +value.toFixed(2) : value)));
    for (const [when, parts] of Object.entries(strengths)) for (const [name, strength] of Object.entries(parts)) standsOut(strength, `${when}, ${name}, on Baskı's paper`);
    assert.deepEqual(errors, []);
    console.log("PASS male: the stripes show on Baskı's paper");
  } finally { await page.close(); }
}

async function checkModels(browser) {
  const probe = await browser.newPage();
  let webgl;
  try { webgl = await hasWebgl2(probe); } finally { await probe.close(); }
  if (!webgl) return 'WebGL2 unavailable: Atlas motion was not measured';
  await assert.rejects(open(browser, 'female', { broken: true }),
    /female: listed model "synthetic-unreadable\.glb" did not draw \(HTTP 404\)/);
  console.log('PASS a listed model that returns HTTP 404 fails the motion check');
  let checked = 0;
  for (const figure of ['male', 'female']) if (await check(browser, figure)) checked++;
  // A run under a chosen theme measures that theme and no other.
  if (checked && !process.env.HEALTHOS_TEST_THEME) await checkOnPaper(browser);
  if (!checked) return 'no loaded model has Atlas joints';
}

run(async () => {
  const browser = await launch();
  let reason;
  try { reason = await checkModels(browser); } finally { await browser.close(); }
  if (reason) skip(reason);
});
