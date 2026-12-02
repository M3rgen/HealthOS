// The profile's sex under the body figure: not set until answered, chosen by pointer or keyboard,
// stored on the (synthetic) server, inside one screen on desktop and phone, in Turkish and English.
// HEALTHOS_PROFILE_SEX_SHOTS=<dir> also writes the review screenshots there.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { BASE, launch, run, shot, showCard } = require('./lib.cjs');
const { mock, contained } = require('./helpers/accessibility.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const SHOTS = process.env.HEALTHOS_PROFILE_SEX_SHOTS;
const TEXT = {
  tr: { notSet: 'Belirtilmedi', female: 'Kadın', male: 'Erkek', label: 'Cinsiyet' },
  en: { notSet: 'Not set', female: 'Female', male: 'Male', label: 'Sex' },
};

async function picture(page, name) {
  const file = SHOTS ? path.join(SHOTS, `${name}.png`) : shot(`profile-sex-${name}.png`);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  await page.screenshot({ path: file });
}

/** The popover is open, whole inside the window, and keyboard focus is on one of its choices. */
async function openInside(page) {
  return page.evaluate(() => {
    const menu = document.getElementById('profile-sex-menu');
    const r = menu.getBoundingClientRect();
    return menu.matches(':popover-open') && r.left >= 0 && r.top >= 0 && r.right <= innerWidth &&
      r.bottom <= innerHeight && menu.contains(document.activeElement);
  });
}

async function check(browser, [width, height], language) {
  const text = TEXT[language];
  const name = `${width}x${height}-${language}`;
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce' });
  const server = { sex: null, updated_at: null, puts: [] };
  try {
    await page.clock.setFixedTime(new Date(fx.NOW));
    await page.addInitScript(lang => localStorage.setItem('healthos.language', lang), language);
    await mock(page);
    // Registered after mock(): Playwright asks the newest route first.
    await page.route('**/api/profile', route => {
      if (route.request().method() === 'PUT') {
        assert.equal(route.request().headers()['x-healthos-request'], '1');
        const body = route.request().postDataJSON();
        server.puts.push(body);
        Object.assign(server, body, { updated_at: fx.NOW });
      }
      return route.fulfill({ json: { sex: server.sex, updated_at: server.updated_at } });
    });
    const open = async () => {
      await page.goto(BASE);
      await page.locator('#history-rows tr').first().waitFor();
      await showCard(page, 'profile');
      await page.locator('#profile-sex').waitFor({ state: 'visible' });
    };
    const trigger = page.locator('#profile-sex');
    const value = page.locator('#profile-sex-value');

    await open();
    await assert.doesNotReject(contained(page));
    assert.equal(await value.textContent(), text.notSet);
    assert.match(await trigger.getAttribute('aria-label'), new RegExp(`${text.label}: ${text.notSet}`));
    assert.equal(await trigger.getAttribute('aria-expanded'), 'false');
    await picture(page, `${name}-not-set`);

    // Keyboard: open, the current choice has focus, Tab moves, Enter picks, focus comes back.
    await trigger.focus();
    await page.keyboard.press('Enter');
    // `toggle` fires a task after the popover opens: it sets aria-expanded and moves focus.
    await page.waitForFunction(() => document.getElementById('profile-sex').getAttribute('aria-expanded') === 'true');
    assert.ok(await openInside(page), `${name}: the choices open inside the window with focus`);
    assert.equal(await page.evaluate(() => document.activeElement.textContent), text.notSet);
    assert.equal(await page.locator('[data-sex=""]').getAttribute('aria-pressed'), 'true');
    await page.keyboard.press('Shift+Tab');
    await page.keyboard.press('Shift+Tab');
    assert.equal(await page.evaluate(() => document.activeElement.textContent), text.female);
    await contained(page);
    await picture(page, `${name}-editing`);
    await page.keyboard.press('Escape'); // Closes without a change.
    await page.waitForFunction(() => !document.getElementById('profile-sex-menu').matches(':popover-open'));
    assert.deepEqual(server.puts, []);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'profile-sex');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.getElementById('profile-sex-menu').contains(document.activeElement));
    await page.keyboard.press('Shift+Tab');
    await page.keyboard.press('Shift+Tab');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => !document.getElementById('profile-sex-menu').matches(':popover-open'));
    assert.equal(await page.evaluate(() => document.activeElement.id), 'profile-sex');
    assert.equal(await value.textContent(), text.female);
    await page.waitForFunction(() => document.querySelector('#notice').hidden);
    assert.deepEqual(server.puts, [{ sex: 'female' }]);
    await contained(page);
    await picture(page, `${name}-female`);

    // Stored on the server: a fresh page (empty browser storage) reads it back.
    await page.evaluate(() => localStorage.removeItem('healthos.profile.sex'));
    await open();
    await page.waitForFunction(t => document.getElementById('profile-sex-value').textContent === t, text.female);

    // Pointer: the other answer, then back to not set.
    await trigger.click();
    await page.locator('[data-sex="male"]').click();
    assert.equal(await value.textContent(), text.male);
    await contained(page);
    await picture(page, `${name}-male`);
    await trigger.click();
    assert.equal(await page.locator('[data-sex="male"]').getAttribute('aria-pressed'), 'true');
    await page.locator('[data-sex=""]').click();
    assert.equal(await value.textContent(), text.notSet);
    assert.deepEqual(server.puts, [{ sex: 'female' }, { sex: 'male' }, { sex: null }]);
    console.log(`PASS ${name}: not set → female (keyboard) → stored → male → not set (pointer), one screen`);
  } finally {
    await page.close();
  }
}

run(async () => {
  const browser = await launch();
  try {
    for (const size of [[1440, 900], [1024, 650], [390, 844], [320, 568]]) await check(browser, size, 'tr');
    for (const size of [[1440, 900], [390, 844]]) await check(browser, size, 'en');
  } finally {
    await browser.close();
  }
});
