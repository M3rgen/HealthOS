import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { test } from 'node:test';
import fx from '../../frontend/preview/fixtures.cjs';

const passed = fx.health.recovery_drill.kinds.backup_restore;
const failed = { ...passed.last_attempt, result: 'failed', reason: 'restore_failed', finished_at: fx.NOW };
const interrupted = { ...failed, reason: 'interrupted' };
const unverified = { ...failed, result: 'restored_unverified', reason: 'inventory_missing' };
const record = (last_attempt, last_passed_at = null) => ({
  status: 'available', kinds: { backup_restore: { last_attempt, last_passed_at } },
});
const empty = status => ({ status, kinds: {} });
const cases = {
  'report without drill data': [{}, '—', '—'],
  unconfigured: [{ recovery_drill: empty('unconfigured') }, 'Bu kurulumda izlenmiyor', 'Not tracked on this install'],
  missing: [{ recovery_drill: empty('missing') }, 'Hiç yapılmadı', 'Never run'],
  'available without a restore attempt': [{ recovery_drill: empty('available') }, 'Hiç yapılmadı', 'Never run'],
  unreadable: [{ recovery_drill: empty('unreadable') }, 'Tatbikat durumu okunamadı', 'Drill status unreadable'],
  invalid: [{ recovery_drill: empty('invalid') }, 'Tatbikat durumu okunamadı', 'Drill status unreadable'],
  passed: [fx.health, '12 Eki 05:10 · geçti', '12 Oct 05:10 · passed'],
  stale: [{ ...fx.health, reasons: ['recovery_drill_stale'] }, '12 Eki 05:10 · geçti · 35 günden eski', '12 Oct 05:10 · passed · older than 35 days'],
  failed: [{ recovery_drill: record(failed) }, 'Son tatbikat başarısız', 'Last drill failed'],
  'failure after a previous pass': [{ recovery_drill: record(failed, passed.last_passed_at) },
    'Son tatbikat başarısız · son başarılı 12 Eki 05:10', 'Last drill failed · last passed 12 Oct 05:10'],
  'unverified restore after a previous pass': [{ recovery_drill: record(unverified, passed.last_passed_at) },
    '16 Eki 14:30 · geri yüklendi, içerik doğrulanmadı', '16 Oct 14:30 · restored, content unverified'],
  'unfinished attempt after a previous pass': [{ recovery_drill: { ...fx.health.recovery_drill, status: 'in_progress' } },
    'Tatbikat tamamlanmadı', 'Drill unfinished'],
  interrupted: [{ recovery_drill: record(interrupted) }, 'Son tatbikat yarıda kaldı', 'Last drill was interrupted'],
  'interruption after a previous pass': [{ recovery_drill: record(interrupted, passed.last_passed_at) },
    'Son tatbikat yarıda kaldı · son başarılı 12 Eki 05:10', 'Last drill was interrupted · last passed 12 Oct 05:10'],
};

for (const [language, column] of [['tr', 1], ['en', 2]]) {
  test(`${language}: the drill row uses the recorded outcome and keeps a previous pass distinct`, () => {
    const moduleUrl = new URL('../../frontend/src/recovery-drill.js', import.meta.url).href;
    const reports = Object.values(cases).map(([health]) => ({ status: 'healthy', ...health }));
    const output = execFileSync(process.execPath, ['--input-type=module', '-e', `
      globalThis.localStorage = { getItem: () => ${JSON.stringify(language)} };
      const { drillDetail } = await import(${JSON.stringify(moduleUrl)});
      console.log(JSON.stringify(${JSON.stringify(reports)}.map(drillDetail)));
    `], { encoding: 'utf8' });
    const actual = JSON.parse(output);
    for (const [index, [name, values]] of Object.entries(cases).entries()) {
      assert.equal(actual[index], values[column], name);
    }
  });
}
