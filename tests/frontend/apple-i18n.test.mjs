import assert from 'node:assert/strict';
import { test } from 'node:test';
import { en, tr } from '../../frontend/src/i18n/apple.js';
import { historyDetails, progressText, uploadFailure } from '../../frontend/src/apple-import-format.js';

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
