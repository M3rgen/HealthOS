import assert from 'node:assert/strict';
import { test } from 'node:test';
import { en, tr } from '../../frontend/src/i18n/apple.js';
import { historyDetails, memberDetails, packageLine, progressText, receiverDetails, sizeText, skippedText, uploadFailure } from '../../frontend/src/apple-import-format.js';

test('Apple import dictionaries have matching entries and parameters', () => {
  assert.deepEqual(Object.keys(en).sort(), Object.keys(tr).sort());
  assert.deepEqual(Object.keys(en.states).sort(), Object.keys(tr.states).sort());
  for (const key of Object.keys(tr)) {
    assert.equal(typeof en[key], typeof tr[key], key);
    if (typeof en[key] === 'function') assert.equal(en[key].length, tr[key].length, key);
    if (typeof en[key] === 'string') assert.ok(en[key].trim() && tr[key].trim(), key);
  }
});

test('Apple progress uses the server byte and record counters in the chosen locale', () => {
  const progress = { bytes_read: 2621440, records_read: 7303, records_new: 61 };
  const format = locale => (value, maximumFractionDigits = 0) => new Intl.NumberFormat(locale, { maximumFractionDigits }).format(value);
  assert.equal(progressText(progress, tr, format('tr')), 'İçe aktarılıyor… 2,5 MiB okundu · 7.303 kayıt incelendi · 61 yeni');
  assert.equal(progressText(progress, en, format('en')), 'Importing… 2.5 MiB read · 7,303 records checked · 61 new');
  assert.match(progressText({ ...progress, bytes_read: 12 }, en, format('en')), /12 B read/);
});

test('Apple history prefers the finish time and localizes failed and unknown states', () => {
  const row = { id: 1, status: 'failed', filename: 'fixture.xml', started_at: 'start', finished_at: 'end', records_read: 8, records_new: 3 };
  assert.deepEqual(historyDetails(row, tr, String, String), {
    name: 'fixture.xml', time: 'end', dateLabel: 'end', status: 'Başarısız', counts: '8 kayıt incelendi · 3 yeni',
  });
  const running = { ...row, status: 'running', filename: null, finished_at: null };
  assert.deepEqual(historyDetails(running, en, String, String), {
    name: 'Health export', time: 'start', dateLabel: 'start', status: 'In progress', counts: '8 records checked · 3 new',
  });
  assert.equal(historyDetails({ ...row, status: 'constructor' }, en, String, String).status, 'Unknown status');
});

test('Apple upload refusals select localized messages from status codes', () => {
  for (const text of [tr, en]) {
    assert.deepEqual([400, 401, 409, 413, 415, 503].map(code => uploadFailure(code, text)),
      [text.invalid, text.sessionExpired, text.conflict, text.tooLarge, text.wrongType, text.failed]);
  }
});

test('Apple skipped text shows only present counters', () => {
  for (const text of [tr, en]) {
    for (const summary of [undefined, {}, { format: 'zip' }]) {
      assert.equal(skippedText(summary, text, String), '');
    }
    for (const skipped of ['7', -1, 1.5, null, Infinity]) {
      assert.equal(skippedText({ skipped, normalize: { skipped } }, text, String), '');
    }
  }
  assert.equal(skippedText({ skipped: 0 }, tr, String), '0 öğe atlandı');
  assert.equal(skippedText({ skipped: 0 }, en, String), '0 elements skipped');
  const summary = { skipped: 4, normalize: { skipped: 9 } };
  assert.equal(skippedText(summary, tr, String), '4 öğe atlandı · 9 kayıt ölçümlere işlenmedi (ham arşivde saklı)');
  assert.equal(skippedText(summary, en, String), '4 elements skipped · 9 records not turned into measurements (kept in the raw archive)');
});

test('Apple receiver rows show present counters and fixed error texts', () => {
  const done = { status: 'done', finished_at: '2026-10-16T15:05:00Z', error: null,
    summary: { accepted: 48, invalid: 2, skipped: 5, normalization_skipped: 11 } };
  const failed = { status: 'failed', finished_at: '2026-10-16T14:40:00Z', error: 'format', summary: { accepted: 0, invalid: 1 } };
  const legacy = { status: 'done', finished_at: '2026-10-16T14:10:00Z', error: null, summary: {} };
  const scenarios = [
    [done, 'good', 'Tamamlandı', 'Complete',
      '48 kayıt alındı · 2 hatalı parça · 5 öğe atlandı · 11 kayıt ölçümlere işlenmedi (ham arşivde saklı)',
      '48 records received · 2 malformed parts · 5 elements skipped · 11 records not turned into measurements (kept in the raw archive)'],
    [failed, 'bad', 'Başarısız', 'Failed',
      '0 kayıt alındı · 1 hatalı parça · Gövde okunamadı', '0 records received · 1 malformed parts · The body could not be read'],
    [legacy, 'good', 'Tamamlandı', 'Complete', '', ''],
    [{ ...legacy, summary: { accepted: 0, invalid: 0, skipped: 0, normalization_skipped: 0 } },
      'good', 'Tamamlandı', 'Complete', '0 kayıt alındı', '0 records received'],
    [{ ...failed, error: 'weird', summary: {} }, 'bad', 'Başarısız', 'Failed',
      'Alım işlenemedi', 'The delivery could not be processed'],
  ];
  for (const [row, tone, trStatus, enStatus, trCounts, enCounts] of scenarios) {
    assert.deepEqual(receiverDetails(row, tr, String), { status: trStatus, tone, counts: trCounts });
    assert.deepEqual(receiverDetails(row, en, String), { status: enStatus, tone, counts: enCounts });
  }
});

test('Apple package line shows digest, kinds not imported and repeats', () => {
  const pkg = { sha256: '0123456789abcdef'.repeat(4), member_count: 7, skipped_members: { route: 3, ecg: 2, other: 1 },
    previous: { import_id: 1, started_at: 'first date', count: 2 } };
  assert.deepEqual(packageLine(pkg, tr, String, String), {
    line: 'SHA-256 0123456789ab… · 7 üye · Alınmadı: 3 rota, 2 EKG, 1 diğer dosya',
    repeat: 'Aynı dosya daha önce 2 kez yüklendi (ilk: first date)',
  });
  assert.deepEqual(packageLine(pkg, en, String, String), {
    line: 'SHA-256 0123456789ab… · 7 members · Not imported: 3 routes, 2 ECGs, 1 other files',
    repeat: 'The same file was uploaded 2 times before (first: first date)',
  });
  assert.deepEqual(packageLine({ ...pkg, member_count: 1, skipped_members: { route: 0 }, previous: null }, en, String, String),
    { line: 'SHA-256 0123456789ab… · 1 member', repeat: '' });
  assert.deepEqual(packageLine({ ...pkg, member_count: null, skipped_members: {}, previous: { ...pkg.previous, count: 1, started_at: null } }, en, String, String),
    { line: 'SHA-256 0123456789ab…', repeat: 'The same file was uploaded before' });
  assert.deepEqual(packageLine({ ...pkg, member_count: 0, skipped_members: {}, previous: null }, en, String, String),
    { line: 'SHA-256 0123456789ab… · 0 members', repeat: '' });
  assert.deepEqual(packageLine(null, tr, String, String), { line: '', repeat: '' });
  assert.deepEqual(packageLine(undefined, en, String, String), { line: '', repeat: '' });
});

test('Apple member details mark only the main XML as imported', () => {
  const main = { name: 'fixture.xml', kind: 'main', compressed_size: 128, uncompressed_size: 1024 };
  assert.deepEqual(memberDetails(main, 'done', en, String), {
    name: 'fixture.xml', kind: 'Main XML', state: 'Imported', sizes: '1 KiB · 128 B compressed',
  });
  assert.equal(memberDetails(main, 'failed', tr, String).state, 'Başarısız');
  assert.equal(memberDetails(main, 'running', en, String).state, 'In progress');
  assert.equal(memberDetails(main, 'constructor', en, String).state, 'Unknown status');
  for (const [kind, label] of [['route', 'Rota'], ['ecg', 'EKG'], ['other', 'Diğer']]) {
    assert.deepEqual(memberDetails({ ...main, kind }, 'done', tr, String), {
      name: 'fixture.xml', kind: label, state: 'Alınmadı', sizes: '1 KiB · sıkıştırılmış 128 B',
    });
  }
});

test('Apple sizes use MiB, KiB and B', () => {
  const number = (value, maximumFractionDigits = 0) => new Intl.NumberFormat('tr', { maximumFractionDigits }).format(value);
  assert.equal(sizeText(0, number), '0 B');
  assert.equal(sizeText(1023, number), '1.023 B');
  assert.equal(sizeText(1024, number), '1 KiB');
  assert.equal(sizeText(1536, number), '1,5 KiB');
  assert.equal(sizeText(1024 ** 2, number), '1 MiB');
  assert.equal(sizeText(1.75 * 1024 ** 2, number), '1,8 MiB');
});
