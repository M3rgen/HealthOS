// The figure's pose picker with the real rigged model and synthetic fixtures: chosen by keyboard and
// pointer, remembered in this browser, eased in (at once under reduced motion), the turn stopping in
// the side profile, inside one screen on desktop and phone, in Turkish and English.
const assert = require('node:assert/strict');
const { BASE, launch, run, showCard } = require('./lib.cjs');
const { mock, contained } = require('./helpers/accessibility.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const TEXT = {
  tr: { trigger: name => `Duruş: ${name}. Değiştir`, relaxed: 'Rahat duruş', flex: 'Kol bükme', side: 'Yan profil', run: 'Koşu', walk: 'Yürüyüş' },
  en: { trigger: name => `Pose: ${name}. Change`, relaxed: 'Relaxed', flex: 'Flex', side: 'Side profile', run: 'Run', walk: 'Walk' },
};

async function open(browser, { viewport, language = 'tr', reduced = false, motion = false }) {
  const page = await browser.newPage({ viewport, reducedMotion: reduced ? 'reduce' : 'no-preference' });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.clock.setFixedTime(new Date(fx.NOW));
  await page.addInitScript(([lang, turning]) => {
    localStorage.setItem('healthos.language', lang);
    if (turning) localStorage.setItem('healthos.motion', 'true'); // lib.cjs starts every check still
  }, [language, motion]);
  await mock(page);
  const load = async () => {
    await page.goto(BASE);
    await page.locator('#history-rows tr').first().waitFor();
    await showCard(page, 'profile');
    await page.waitForFunction(() => document.getElementById('body-model').dataset.modelLoaded === 'true');
  };
  await load();
  return { page, errors, load };
}

const pose = page => page.evaluate(() => document.getElementById('body-model').dataset.pose);
const angle = page => page.evaluate(() => document.getElementById('body-model').dataset.rotationDegrees);
const menuOpen = page => page.waitForFunction(() => document.getElementById('figure-pose').getAttribute('aria-expanded') === 'true');
const menuClosed = page => page.waitForFunction(() => !document.getElementById('figure-pose-menu').matches(':popover-open'));

/** The menu is open, whole inside the window, and keyboard focus is on one of its choices. */
const openInside = page => page.evaluate(() => {
  const menu = document.getElementById('figure-pose-menu'), r = menu.getBoundingClientRect();
  return menu.matches(':popover-open') && r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight &&
    menu.contains(document.activeElement);
});

async function pick(page, name) {
  await page.locator('#figure-pose').click();
  await menuOpen(page);
  await page.locator(`#figure-pose-menu [data-pose="${name}"]`).click();
  await menuClosed(page);
}

async function keyboardAndMemory(browser, viewport, language) {
  const text = TEXT[language], name = `${viewport.width}x${viewport.height}-${language}`;
  const { page, errors, load } = await open(browser, { viewport, language });
  try {
    const trigger = page.locator('#figure-pose');
    assert.equal(await pose(page), 'relaxed', `${name}: the relaxed stance by default`);
    assert.equal(await trigger.getAttribute('aria-label'), text.trigger(text.relaxed));
    const box = await trigger.boundingBox();
    const minimum = viewport.width <= 900 ? 44 : 24;
    assert.ok(box.width >= minimum && box.height >= minimum, `${name}: a ${minimum} px target (${box.width}×${box.height})`);
    await contained(page);

    // Keyboard: open, the current pose has focus, Tab moves, Enter picks, focus comes back.
    await trigger.focus();
    await page.keyboard.press('Enter');
    await menuOpen(page);
    assert.ok(await openInside(page), `${name}: the poses open inside the window with focus`);
    assert.equal(await page.evaluate(() => document.activeElement.textContent), text.relaxed);
    assert.deepEqual(await page.locator('#figure-pose-menu [data-pose]').allTextContents(), ['relaxed', 'flex', 'side', 'run', 'walk'].map(key => text[key]));
    await contained(page);
    await page.keyboard.press('Tab');
    assert.equal(await page.evaluate(() => document.activeElement.textContent), text.flex);
    await page.keyboard.press('Enter');
    await menuClosed(page);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'figure-pose');
    assert.equal(await pose(page), 'flex');
    assert.equal(await trigger.getAttribute('aria-label'), text.trigger(text.flex));
    assert.equal(await page.evaluate(() => localStorage.getItem('healthos.body.pose')), 'flex');

    // Remembered in this browser: a reload loads the figure in the same pose.
    await load();
    assert.equal(await pose(page), 'flex', `${name}: the stored pose survives a reload`);
    assert.equal(await page.locator('#figure-pose-menu [data-pose="flex"]').getAttribute('aria-pressed'), 'true');

    // Pointer: every pose, still one screen.
    for (const key of ['side', 'run', 'walk', 'relaxed']) {
      await pick(page, key);
      assert.equal(await pose(page), key);
      await contained(page);
    }
    assert.deepEqual(errors, []);
    console.log(`PASS ${name}: keyboard and pointer choice, focus return, stored across a reload, one screen`);
  } finally { await page.close(); }
}

async function sideStopsTheTurn(browser) {
  const { page, errors } = await open(browser, { viewport: { width: 1280, height: 800 }, motion: true });
  try {
    const first = await angle(page);
    await page.waitForFunction(start => document.getElementById('body-model').dataset.rotationDegrees !== start, first);
    await pick(page, 'side');
    // The 600 ms transition eases the turntable to the profile's angle, then it stays there.
    await page.waitForFunction(() => document.getElementById('body-model').dataset.rotationDegrees === '-40.1');
    await page.waitForTimeout(700);
    assert.equal(await angle(page), '-40.1', 'the side profile does not turn');
    await pick(page, 'walk');
    await page.waitForFunction(() => document.getElementById('body-model').dataset.rotationDegrees === '0.0');
    await page.waitForFunction(() => document.getElementById('body-model').dataset.rotationDegrees !== '0.0');
    assert.deepEqual(errors, []);
    console.log('PASS turning figure: the side profile stops at its angle; another pose turns again from the start');
  } finally { await page.close(); }
}

async function reducedMotion(browser) {
  const { page, errors } = await open(browser, { viewport: { width: 1280, height: 800 }, motion: true, reduced: true });
  try {
    assert.equal(await angle(page), '0.0');
    await page.locator('#figure-pose').click();
    await menuOpen(page);
    // The click handler hands the pose over synchronously; read the result in the same task.
    const result = await page.evaluate(() => {
      document.querySelector('#figure-pose-menu [data-pose="side"]').click();
      const model = document.getElementById('body-model');
      return [model.dataset.pose, model.dataset.rotationDegrees];
    });
    assert.deepEqual(result, ['side', '-40.1'], 'reduced motion: the profile at once, without a transition');
    assert.deepEqual(errors, []);
    console.log('PASS reduced motion: a pose is taken at once');
  } finally { await page.close(); }
}

run(async () => {
  const browser = await launch();
  try {
    for (const [viewport, language] of [[{ width: 1280, height: 800 }, 'tr'], [{ width: 390, height: 844 }, 'tr'], [{ width: 360, height: 640 }, 'en']]) {
      await keyboardAndMemory(browser, viewport, language);
    }
    await sideStopsTheTurn(browser);
    await reducedMotion(browser);
  } finally { await browser.close(); }
});
