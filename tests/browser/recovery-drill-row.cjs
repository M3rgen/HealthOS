// Synthetic health reports drive the Sistem row without adding a nested scroller.
const assert = require('node:assert/strict');
const { BASE, launch, run } = require('./lib.cjs');
const { contained, mock } = require('./helpers/accessibility.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const passed = fx.health.recovery_drill;
const previous = passed.kinds.backup_restore;
const staleAt = '2026-09-10T05:10:00Z';
const backupAt = '2026-10-12T03:30:00Z';
const report = (last_attempt, last_passed_at) => ({
  status: 'available', kinds: { backup_restore: { last_attempt, last_passed_at } },
});
const staleAttempt = { ...previous.last_attempt, backup_created_at: '2026-09-10T03:31:00Z', finished_at: staleAt };
const failed = { ...previous.last_attempt, result: 'failed', reason: 'restore_failed', finished_at: fx.NOW };
const CASES = [
  [{ status: 'missing', kinds: {} }, ['recovery_drill_missing'], 'Hiç yapılmadı', 'Never run'],
  [passed, [], '12 Eki 05:10 · geçti', '12 Oct 05:10 · passed'],
  [report(staleAttempt, staleAt), ['recovery_drill_stale', 'backup_stale'],
    '10 Eyl 05:10 · geçti · 35 günden eski', '10 Sept 05:10 · passed · older than 35 days'],
  [report(failed, previous.last_passed_at), ['recovery_drill_failed', 'backup_failed', 'backup_stale'],
    'Son tatbikat başarısız · son başarılı 12 Eki 05:10', 'Last drill failed · last passed 12 Oct 05:10'],
  [report(failed, null), ['recovery_drill_failed'], 'Son tatbikat başarısız', 'Last drill failed'],
  [report({ ...failed, result: 'restored_unverified', reason: 'inventory_missing' }, previous.last_passed_at),
    ['recovery_drill_unverified'], '16 Eki 14:30 · geri yüklendi, içerik doğrulanmadı', '16 Oct 14:30 · restored, content unverified'],
  [{ ...passed, status: 'in_progress' }, ['recovery_drill_in_progress'], 'Tatbikat tamamlanmadı', 'Drill unfinished'],
  [report({ ...failed, reason: 'interrupted' }, previous.last_passed_at), ['recovery_drill_failed'],
    'Son tatbikat yarıda kaldı · son başarılı 12 Eki 05:10', 'Last drill was interrupted · last passed 12 Oct 05:10'],
  [{ status: 'unreadable', kinds: {} }, ['recovery_drill_status_unreadable'], 'Tatbikat durumu okunamadı', 'Drill status unreadable'],
];

async function checkRows(browser, viewport, locale) {
  const page = await browser.newPage({ viewport, locale, timezoneId: 'UTC', reducedMotion: 'reduce' });
  try {
    const english = locale === 'en-GB';
    const drillLabel = english ? 'Last restore drill' : 'Son tatbikat';
    const backupLabel = english ? 'Last backup' : 'Son yedek';
    const row = label => page.locator('#system-details > div').filter({ has: page.getByText(label, { exact: true }) });
    await page.clock.setFixedTime(new Date(fx.NOW));
    await mock(page);
    let health;
    await page.route('**/health', route => route.fulfill({ json: health }));
    for (const [index, [recovery_drill, reasons, tr, en]] of CASES.entries()) {
      health = { ...fx.health, recovery_drill, reasons,
        last_backup_success: reasons.includes('backup_stale') ? backupAt : fx.health.last_backup_success };
      if (index === 0) {
        await page.goto(BASE);
        await page.locator('[data-page="system"]').click();
      } else {
        await page.locator('#refresh-system').click();
      }
      const expected = english ? en : tr;
      await page.waitForFunction(({ label, expected }) => [...document.querySelectorAll('#system-details > div')].some(
        entry => entry.firstElementChild.textContent === label && entry.lastElementChild.textContent === expected,
      ), { label: drillLabel, expected });
      assert.equal(await row(drillLabel).evaluate(el => el.previousElementSibling.firstElementChild.textContent), backupLabel);
      const backup = await row(backupLabel).locator('dd').textContent();
      const age = english ? ' · older than 48 hours' : ' · 48 saatten eski';
      assert.equal(backup.endsWith(age), reasons.includes('backup_stale') && !reasons.includes('backup_failed'), backup);
      await row(drillLabel).scrollIntoViewIfNeeded();
      await contained(page);
      assert(await row(drillLabel).evaluate(el => {
        const group = el.closest('.system-group');
        return ![...group.querySelectorAll('*')].some(child =>
          /auto|scroll/.test(getComputedStyle(child).overflowY) && child.scrollHeight > child.clientHeight + 1);
      }), 'the System group must have no nested vertical scroller');
    }
    console.log(`PASS ${viewport.width}x${viewport.height} ${locale}: recovery drill and backup age fit on one screen`);
  } finally { await page.close(); }
}

run(async () => {
  const browser = await launch();
  try {
    for (const [width, height] of [[1280, 800], [390, 844], [320, 640]]) {
      for (const locale of ['tr-TR', 'en-GB']) await checkRows(browser, { width, height }, locale);
    }
  } finally { await browser.close(); }
});
