// Synthetic fixtures. A deployment may lack one figure: the model manifest (/models/figures.json)
// then has no entry for it. A profile set to that sex shows the still silhouette, fetches no model,
// never shows the other athlete, raises no error and keeps one screen; choosing the other sex loads
// that figure. The silhouette stands below the panel's heading, and one line says that there is no
// figure for this profile yet: on screen and as the picture's name, in both languages, without
// changing the panel's size. Phone, small phone and desktop, reduced motion off.
const assert = require('node:assert/strict');
const { BASE, launch, run, until, showCard, shot } = require('./lib.cjs');
const { mock, contained } = require('./helpers/accessibility.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const TEXT = {
  tr: { note: 'Bu profil için figür henüz yok.', name: 'Temsili üç boyutlu beden modeli' },
  en: { note: 'No figure for this profile yet.', name: 'Representative 3D body model' },
};

/** Heading, silhouette, note, stage and panel boxes; the silhouette's is its drawn path. */
const boxes = page => page.evaluate(() => Object.fromEntries(Object.entries({
  heading: '#profile-title', drawing: '#body-model .model-fallback path', note: '#figure-note', stage: '#body-model', panel: '.profile-panel',
}).map(([key, selector]) => {
  const { top, bottom, left, right, height } = document.querySelector(selector).getBoundingClientRect();
  return [key, { top, bottom, left, right, height }];
})));

/** How opaque silhouette and note are, with everything around them; the drawing's own .55 is its design. */
const opacities = page => page.evaluate(() => ['#body-model .model-fallback', '#figure-note'].map(selector => {
  let seen = 1;
  for (let element = document.querySelector(selector); element; element = element.parentElement) seen *= Number(getComputedStyle(element).opacity);
  return seen;
}));

/** The placeholder's frame: heading, silhouette and note one under the other, inside the stage, once they have faded in. */
async function framed(page, text) {
  await until(async () => (await opacities(page)).every(seen => seen === 1), 'the silhouette and the note reach full opacity');
  assert.ok(await page.locator('#body-model .model-fallback svg').evaluate(drawing => Number(getComputedStyle(drawing).opacity) >= .5), 'the drawing itself can be seen');
  assert.equal(await page.locator('#figure-note').innerText(), text.note);
  assert.ok(await page.locator('#figure-note').isVisible(), 'the note is on screen');
  assert.equal(await page.getByRole('img', { name: text.note, exact: true }).count(), 1, 'the picture is named by the note');
  const at = await boxes(page), seen = JSON.stringify(at);
  assert.ok(at.drawing.top >= at.heading.bottom + 4, `the silhouette starts below the heading ${seen}`);
  assert.ok(at.note.top >= at.drawing.bottom, `the note stands under the silhouette ${seen}`);
  assert.ok(at.note.bottom <= at.stage.bottom && at.note.left >= at.stage.left && at.note.right <= at.stage.right, `the note stays in the stage ${seen}`);
  assert.ok(at.drawing.height > 100, `the silhouette keeps a readable size ${seen}`);
  return at;
}

async function check(browser, viewport, language) {
  const text = TEXT[language];
  const page = await browser.newPage({ viewport });
  const errors = [], models = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => { if (new URL(request.url()).pathname.endsWith('.glb')) models.push(new URL(request.url()).pathname); });
  const server = { sex: 'female', updated_at: fx.NOW };
  try {
    await page.addInitScript(chosen => {
      localStorage.setItem('healthos.profile.sex', 'female');
      localStorage.setItem('healthos.language', chosen);
    }, language);
    await mock(page);
    let manifest, listed = true;
    // Registered after mock(): Playwright asks the newest route first.
    await page.route('**/models/figures.json', async route => {
      const shipped = await (await route.fetch()).json();
      assert.ok(shipped.male, 'the manifest lists a male figure');
      manifest = listed ? { male: shipped.male } : {};
      return route.fulfill({ json: manifest, headers: { 'cache-control': 'no-cache' } });
    });
    await page.route('**/api/profile', route => {
      if (route.request().method() === 'PUT') Object.assign(server, route.request().postDataJSON());
      return route.fulfill({ json: server });
    });
    await page.goto(BASE);
    await page.locator('#history-rows tr').first().waitFor();
    await showCard(page, 'profile');
    const model = page.locator('#body-model');
    await page.waitForFunction(() => document.getElementById('body-model').dataset.figureMissing === 'true');
    const state = await model.evaluate(element => ({
      loaded: element.dataset.modelLoaded, failed: element.dataset.modelFailed, shown: element.dataset.model,
      still: !element.querySelector('.model-fallback').classList.contains('model-loading'),
      canvas: Number(getComputedStyle(element.querySelector('canvas')).opacity),
    }));
    assert.deepEqual(state, { loaded: undefined, failed: undefined, shown: undefined, still: true, canvas: 0 });
    assert.ok(await page.locator('#body-model .model-fallback').isVisible(), 'the silhouette is shown');
    await framed(page, text);
    await page.screenshot({ path: shot(`figure-missing-${viewport.width}-${language}.png`) });
    const box = await model.boundingBox();
    assert.ok(box.width > 80 && box.height > 120, `the figure keeps its place (${JSON.stringify(box)})`);
    await page.waitForTimeout(500);
    assert.deepEqual(models, [], 'no model is fetched for the absent figure, and not the other one either');
    await contained(page);

    await page.locator('#profile-sex').click();
    await page.locator('[data-sex="male"]').click();
    await page.waitForFunction(() => document.getElementById('body-model').dataset.modelLoaded === 'true');
    assert.equal(await model.evaluate(element => element.dataset.model), 'male');
    assert.equal(await model.evaluate(element => 'figureMissing' in element.dataset), false);
    assert.equal(await page.locator('#figure-note').isVisible(), false, 'no note beside a figure');
    assert.equal(await page.getByRole('img', { name: text.name, exact: true }).count(), 1, 'the figure has its own name again');
    const shown = await boxes(page), answer = await page.locator('#profile-sex-value').innerText();
    assert.deepEqual(models, [`/models/${manifest.male}`]);
    // Most people switch once the silhouette has faded out under the athlete. It comes back with its
    // note in the frame that puts the athlete away, not after the time the fade took.
    await until(async () => !(await model.locator('.model-fallback').isVisible()), 'the silhouette fades out under the athlete');
    await page.locator('#profile-sex').click();
    await page.locator('[data-sex="female"]').click();
    const first = await page.waitForFunction(() => document.getElementById('body-model').dataset.figureMissing === 'true'
      && getComputedStyle(document.getElementById('figure-note')).visibility);
    assert.equal(await first.jsonValue(), 'visible', 'the note starts to fade in with the first frame without a figure');
    await until(async () => !(await model.evaluate(element => 'modelLoaded' in element.dataset)), 'the male athlete is put away');
    await framed(page, text);
    await contained(page);
    // The same profile without its figure. The answer under the stage stays the same: a longer or shorter
    // one may take another line there, and that line's height comes from the stage, figure or not.
    listed = false;
    server.sex = 'male';
    await page.reload();
    await page.locator('#history-rows tr').first().waitFor();
    await showCard(page, 'profile');
    await page.waitForFunction(value => document.getElementById('body-model').dataset.figureMissing === 'true'
      && document.getElementById('profile-sex-value').innerText === value, answer);
    const missing = await framed(page, text);
    for (const part of ['stage', 'panel']) assert.equal(missing[part].height, shown[part].height, `the ${part} is as high without a figure as with one`);
    assert.deepEqual(errors, []);
    console.log(`PASS ${viewport.width}x${viewport.height} ${language}: an absent figure keeps the still silhouette below the heading, says so, fetches nothing, never shows the other athlete`);
  } finally { await page.close(); }
}

run(async () => {
  const browser = await launch();
  try {
    for (const viewport of [{ width: 1440, height: 900 }, { width: 1024, height: 650 }, { width: 390, height: 844 }, { width: 320, height: 568 }])
      for (const language of ['tr', 'en']) await check(browser, viewport, language);
  } finally { await browser.close(); }
});
