// Synthetic fixtures, a fixed date, the real model. The athlete's build follows the shown day's
// profile values relative to today's record (atlas-shape.js): a heavier and a lighter day give
// measurably different outlines, never beyond the shape's limits; a still figure draws exactly
// once per change, not at all for a day with the same (clamped) shape, and rests afterwards.
const assert = require('node:assert/strict');
const { BASE, launch, run, until } = require('./lib.cjs');
const { mock } = require('./helpers/accessibility.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const [HEAVY, LIGHT, LIMIT, BEYOND] = [1, 2, 3, 4].map(n => new Date(Date.parse(`${fx.TODAY}T12:00:00Z`) - n * 864e5).toISOString().slice(0, 10));
// Invented values: height, weight, body fat, muscle.
const PROFILES = {
  [fx.TODAY]: [175, 70, 20, 40], [HEAVY]: [175, 79, 26, 39], [LIGHT]: [175, 63, 15, 41],
  [LIMIT]: [190, 160, 55, 60], [BEYOND]: [230, 300, 70, 90],
};
const profile = values => Object.fromEntries(['height', 'weight', 'body_fat', 'muscle'].map((metric, i) =>
  [metric, { metric, value: values[i], measured_at: `${LIGHT}T08:00:00Z`, source: 'Manuel' }]));

/** The outline: width in CSS px at a height (fraction of the standing athlete), its top edge, and the published frame. */
async function outline(page) {
  const png = (await page.screenshot({ clip: await page.locator('#body-model').boundingBox() })).toString('base64');
  return page.evaluate(async data => {
    const image = new Image();
    image.src = `data:image/png;base64,${data}`;
    await image.decode();
    const { width, height } = image, canvas = Object.assign(document.createElement('canvas'), { width, height });
    const context = canvas.getContext('2d');
    context.drawImage(image, 0, 0);
    const pixels = context.getImageData(0, 0, width, height).data;
    const at = (x, y, c) => pixels[4 * (y * width + x) + c];
    // Pixels unlike the panel's background (sampled in the top corners) belong to the figure.
    const ink = (x, y) => [0, 1, 2].reduce((sum, c) => sum + Math.abs(at(x, y, c) - (at(2, 2, c) + at(width - 3, 2, c)) / 2), 0) > 60;
    const rows = Array.from({ length: height }, (_, y) => {
      const xs = Array.from({ length: width }, (_, x) => x).filter(x => ink(x, y));
      return xs.length ? xs.at(-1) - xs[0] + 1 : 0;
    });
    const style = document.getElementById('body-model').style;
    const [middle, tall] = ['--figure-y', '--figure-h'].map(name => parseFloat(style.getPropertyValue(name)));
    return { rows, base: middle + tall / 2, tall, png: data };
  }, png);
}
const widthAt = ({ rows, base }, metres, scale) => rows[Math.round(base - metres * scale)];

async function open(browser) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.clock.setFixedTime(new Date(fx.NOW));
  await page.addInitScript(() => {
    localStorage.setItem('healthos.profile.sex', 'male');
    // One render makes all its draw calls in one task, so a microtask closes it.
    window.figureRenders = 0;
    let open = false;
    for (const name of ['drawArrays', 'drawElements', 'drawArraysInstanced', 'drawElementsInstanced']) {
      const draw = WebGL2RenderingContext.prototype[name];
      WebGL2RenderingContext.prototype[name] = function (...args) {
        if (!open && this.canvas.closest?.('#body-model')) { open = true; window.figureRenders++; queueMicrotask(() => { open = false; }); }
        return draw.apply(this, args);
      };
    }
  });
  await mock(page);
  await page.route('**/api/profile', route => route.fulfill({ json: { sex: 'male', updated_at: fx.NOW } }));
  await page.route('**/api/dashboard?*', route => {
    const params = new URL(route.request().url()).searchParams;
    const data = fx.dashboard(params);
    return route.fulfill({ json: { ...data, profile: profile(PROFILES[data.end_date] ?? PROFILES[fx.TODAY]) } });
  });
  // The newest record, which the figure asks for while an earlier day is shown.
  await page.route('**/api/dashboard/body?*', route => {
    const params = new URL(route.request().url()).searchParams, [height, weight, bodyFat, muscle] = PROFILES[fx.TODAY];
    return route.fulfill({ json: fx.body(params, { height: [[LIGHT, height]], weight: [[LIGHT, weight]], body_fat: [[LIGHT, bodyFat]], muscle: [[LIGHT, muscle]] }) });
  });
  await page.goto(BASE);
  await page.waitForFunction(() => document.querySelector('#body-model[data-model-loaded]'));
  await page.waitForTimeout(1200); // the canvas fades in
  return { page, errors };
}

run(async () => {
  const browser = await launch();
  try {
    const { page, errors } = await open(browser);
    const renders = () => page.evaluate(() => window.figureRenders);
    /** Shows a day; returns the renders it cost and the settled outline. */
    const show = async date => {
      const before = await renders();
      await page.locator('#header-date').click();
      await page.locator(`#date-calendar [data-date="${date}"]`).click();
      const weight = String(PROFILES[date][1]);
      await until(async () => (await page.locator('#profile-weight').textContent()).includes(weight), `${date} is shown`);
      await page.waitForTimeout(600);
      const cost = await renders() - before;
      await page.waitForTimeout(2000);
      assert.equal(await renders() - before, cost, `${date}: zero draws in two seconds once the change settled`);
      return { cost, ...await outline(page) };
    };
    assert.ok(await renders() > 0, 'the real model was drawn');
    const today = await outline(page), scale = today.tall / 1.81; // CSS px per metre
    const heavy = await show(HEAVY), light = await show(LIGHT), limit = await show(LIMIT), beyond = await show(BEYOND), back = await show(fx.TODAY);
    const waist = [light, today, heavy, limit].map(picture => widthAt(picture, .585 * 1.81, scale));
    const area = [light, today, heavy, limit].map(picture => picture.rows.reduce((sum, n) => sum + n, 0));
    const tall = [light, today, heavy, limit].map(picture => picture.base - picture.rows.findIndex((n, y) => n > 0 && y > picture.base - 1.03 * picture.tall)); // below the heading
    console.log('INFO', JSON.stringify({ waist, area, tall, scale: +scale.toFixed(1), renders: [heavy, light, limit, beyond, back].map(day => day.cost) }));

    assert.ok(waist[1] - waist[0] >= 3 && waist[2] - waist[1] >= 3, `lighter < today < heavier at the waist (${waist} px)`);
    assert.ok(area[0] < area[1] && area[1] < area[2] && area[2] < area[3], `the outline grows with the values (${area})`);
    assert.ok(Math.abs(tall[2] - tall[1]) <= 1, 'the same height stays the same height');
    // At the waist the shader moves an outline point by at most .132 m × (waist limit + the pelvis band's tail).
    const most = 2 * .132 * (.21 + .14 * Math.exp(-(((.585 - .492) / .076) ** 2))) * scale;
    assert.ok(waist[3] - waist[1] <= most + 2, `extreme values stop at the limit (${waist[3] - waist[1]} of at most ${most} px)`);
    assert.ok(Math.abs(limit.tall / today.tall - 1.032) < 1e-6 && Math.abs((tall[3] - tall[1]) - .032 * today.tall) <= 2, `height stops at 3.2 % (${tall} px)`);

    assert.deepEqual([heavy, light, limit, back].map(day => day.cost), [1, 1, 1, 1], 'a still figure draws once per change');
    assert.equal(beyond.cost, 0, 'values further beyond the limits change nothing');
    assert.equal(beyond.png, limit.png);
    assert.equal(back.png, today.png, 'today is the neutral athlete again');
    assert.deepEqual(errors, []);
    console.log('PASS the build follows the profile within its limits; one draw per change, then zero');
    await page.close();
  } finally { await browser.close(); }
});
