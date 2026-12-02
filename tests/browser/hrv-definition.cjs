// Synthetic dashboard days cover selected, alternate and unknown HRV definitions.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { mock } = require('../../frontend/preview/shoot.cjs');
const { BASE, launch, run } = require('./lib.cjs');
const { contained } = require('./helpers/accessibility.cjs');

const notes = {
  tr: 'Bu değer SDNN yöntemiyle hesaplandı ve RMSSD değerleriyle doğrudan karşılaştırılamaz.',
  en: 'This value was calculated using SDNN and cannot be directly compared with RMSSD values.',
};

const dimensions = rows => rows.evaluateAll(elements => elements.map(row =>
  Array.from(row.cells, cell => [cell.offsetWidth, cell.offsetHeight])));

async function check(page, language) {
  const problems = [];
  page.on('pageerror', error => problems.push(error.message));
  await page.addInitScript(lang => localStorage.setItem('healthos.language', lang), language);
  await page.clock.setFixedTime(new Date(fx.NOW));
  await mock(page, BASE, problems, 'sdnn');
  let marked = false;
  await page.route('**/api/dashboard?**', route => {
    const data = fx.scenario('sdnn').dashboard(new URL(route.request().url()).searchParams);
    const [selected, withAlternatives, , anotherDay] = data.days;
    if (!marked) selected.hrv_definition = 'RMSSD';
    anotherDay.hrv_definition = selected.hrv_definition;
    anotherDay.sources.hrv_ms = {
      ...selected.sources.hrv_ms,
      alternatives: [withAlternatives.sources.hrv_ms.alternatives[0]],
    };
    return route.fulfill({ json: data });
  });
  const rows = page.locator('#history-rows tr:not(.source-alternatives)');
  const selected = rows.first().locator('.hrv-definition');
  await page.goto(BASE);
  await rows.last().waitFor();
  await page.evaluate(() => document.fonts.ready);
  const before = await dimensions(rows);

  marked = true;
  await page.reload();
  await selected.waitFor();
  await page.evaluate(() => document.fonts.ready);
  assert.deepEqual(await rows.evaluateAll(elements => elements.map(row => Boolean(row.cells[4].querySelector('.hrv-definition')))),
    [true, false, false, true, false, false, false]);
  assert.deepEqual(await dimensions(rows), before);
  assert.equal(await selected.textContent(), 'SDNN');
  assert.equal(await selected.getAttribute('title'), notes[language]);
  assert.equal(await rows.first().getByRole('img', { name: notes[language] }).count(), 1);
  await selected.focus();
  assert.equal(await selected.evaluate(badge => document.activeElement === badge), true);
  await contained(page);

  await rows.nth(1).locator('.source-toggle').click();
  const alternatives = page.locator('#history-rows .source-alternatives:not([hidden])');
  const badge = alternatives.getByRole('img', { name: notes[language] });
  assert.equal(await badge.textContent(), 'SDNN');
  assert.equal(await badge.getAttribute('title'), notes[language]);
  assert.equal(await alternatives.locator('.hrv-definition').count(), 1);
  assert.match(await alternatives.textContent(), /Garmin [\d.,]+ ms · HRV: (?:Apple Health|Apple Sağlık) [\d.,]+ ms\s+SDNN/);
  await contained(page);
  assert.deepEqual(problems, []);
}

run(async () => {
  const browser = await launch();
  try {
    for (const [width, height] of [[1440, 900], [1280, 720], [1024, 580], [390, 844]]) {
      for (const language of Object.keys(notes)) {
        const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce' });
        try {
          await check(page, language);
          console.log(`PASS ${width}x${height} ${language}: HRV definitions, accessible badges, unchanged cell sizes and containment`);
        } finally { await page.close(); }
      }
    }
  } finally { await browser.close(); }
});
