// Synthetic fixtures, the real male model. Changing the profile's sex must not leave GPU objects
// behind. The list of models has no female figure here, so choosing it empties the stage: the live
// WebGL buffers, textures, framebuffers and renderbuffers of the figure's canvas (created minus
// deleted) must then be exactly the stage's own, every one of ten times. The athlete breathes before
// each change, so the repaired skin weights and the bone textures are uploaded too. Counted at the
// WebGL calls: the viewer keeps no global, and three's renderer.info.memory does not count vertex
// buffers, which is where a skin-weight leak shows.
const assert = require('node:assert/strict');
const { BASE, launch, run, showCard } = require('./lib.cjs');
const { mock } = require('./helpers/accessibility.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const KINDS = ['Buffer', 'Texture', 'Framebuffer', 'Renderbuffer'];

run(async () => {
  const browser = await launch();
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 }, reducedMotion: 'no-preference' });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(kinds => {
      localStorage.setItem('healthos.motion', 'true'); // lib.cjs starts every check still
      localStorage.setItem('healthos.profile.sex', 'male');
      window.liveGL = Object.fromEntries(kinds.map(kind => [kind, 0]));
      const figure = context => context.canvas.closest?.('#body-model');
      for (const kind of kinds) {
        const create = WebGL2RenderingContext.prototype[`create${kind}`], remove = WebGL2RenderingContext.prototype[`delete${kind}`];
        WebGL2RenderingContext.prototype[`create${kind}`] = function (...args) { if (figure(this)) window.liveGL[kind]++; return create.apply(this, args); };
        WebGL2RenderingContext.prototype[`delete${kind}`] = function (object) { if (object && figure(this)) window.liveGL[kind]--; return remove.call(this, object); };
      }
    }, KINDS);
    const server = { sex: 'male', updated_at: fx.NOW };
    await mock(page);
    await page.route('**/api/profile', route => {
      if (route.request().method() === 'PUT') Object.assign(server, route.request().postDataJSON());
      return route.fulfill({ json: server });
    });
    await page.route('**/models/figures.json', async route => {
      const { male } = await (await route.fetch()).json();
      return route.fulfill({ json: { male } });
    });
    await page.goto(BASE);
    await page.locator('#history-rows tr').first().waitFor();
    await showCard(page, 'profile');
    await page.waitForFunction(() => document.getElementById('body-model').dataset.modelLoaded === 'true');
    const state = expected => page.waitForFunction(value => {
      const data = document.getElementById('body-model').dataset;
      return value === 'female' ? data.figureMissing === 'true' : data.modelLoaded === 'true' && data.model === value;
    }, expected);
    // The male athlete breathes for a while: both weight pairs and the bone textures are uploaded.
    const breathe = async () => {
      await state('male');
      await page.waitForFunction(() => document.getElementById('body-model').dataset.figurePhase === 'breath');
      await page.waitForTimeout(700);
    };
    const choose = async sex => {
      await page.locator('#profile-sex').click();
      await page.locator(`[data-sex="${sex}"]`).click();
    };
    // The stage uploads its stripes on the first transition and keeps them; count only after that.
    await page.waitForFunction(() => Number(document.getElementById('body-model').dataset.figureSweeps) >= 1);
    const counts = [];
    for (let change = 1; change <= 10; change++) {
      await breathe();
      await choose('female');
      await state('female');
      counts.push(await page.evaluate(() => ({ ...window.liveGL })));
      await choose('male');
    }
    console.log(`INFO live GL objects with no athlete shown: ${counts.map(count => KINDS.map(kind => count[kind]).join('/')).join(' ')} (${KINDS.join('/')})`);
    assert.ok(counts[0].Buffer > 0, 'the stage keeps its own buffers');
    for (const count of counts) assert.deepEqual(count, counts[0], 'every athlete put away leaves only the stage itself');
    assert.deepEqual(errors, []);
    console.log('PASS ten athletes loaded and put away leave no GPU buffers, textures or framebuffers behind');
    await page.close();
  } finally { await browser.close(); }
});
