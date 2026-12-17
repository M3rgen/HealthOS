import assert from 'node:assert/strict';
import test from 'node:test';

import {en} from '../../frontend/src/i18n/en.js';
import {tr} from '../../frontend/src/i18n/tr.js';
import {scopeLines} from '../../frontend/src/provider-scope.js';

const daily = {
  surface: 'interpretation_daily',
  included: ['google'],
  excluded: [
    {provider: 'garmin', reason: 'not_read_by_surface'},
    {provider: 'fit', reason: 'not_read_by_surface'},
    {provider: 'apple', reason: 'source_not_selected'},
  ],
};
const empty = {surface: 'coverage_presence', included: [], excluded: []};
const scope = (...parts) => ({version: 'provider_scope/1', parts});

test('one provider scope part groups exclusions in Turkish and English', () => {
  assert.deepEqual(scopeLines(scope(daily), tr.providerScope), [
    'Okunan sağlayıcılar: Google Health',
    'Okunmayanlar (bu sonuç okumaz): Garmin Connect, FIT dosyası',
    'Okunmayanlar (kaynak seçili değil): Apple Sağlık',
  ]);
  assert.deepEqual(scopeLines(scope(daily), en.providerScope), [
    'Providers read: Google Health',
    'Not read (this result does not read it): Garmin Connect, FIT file',
    'Not read (source not selected): Apple Health',
  ]);
});

test('two provider scope parts label each line with its surface in both languages', () => {
  assert.deepEqual(scopeLines(scope(daily, empty), tr.providerScope), [
    'Günlük yorum · Okunan sağlayıcılar: Google Health',
    'Günlük yorum · Okunmayanlar (bu sonuç okumaz): Garmin Connect, FIT dosyası',
    'Günlük yorum · Okunmayanlar (kaynak seçili değil): Apple Sağlık',
    'Kayıt ve çekim kapsamı · Okunan sağlayıcı yok',
  ]);
  assert.deepEqual(scopeLines(scope(daily, empty), en.providerScope), [
    'Daily interpretation · Providers read: Google Health',
    'Daily interpretation · Not read (this result does not read it): Garmin Connect, FIT file',
    'Daily interpretation · Not read (source not selected): Apple Health',
    'Record and retrieval coverage · No provider read',
  ]);
});

test('unknown scope codes are rendered verbatim and absent scope has no lines', () => {
  const future = {
    surface: 'new_surface',
    included: ['constructor'],
    excluded: [{provider: 'new_provider', reason: 'new_reason'}],
  };
  assert.deepEqual(scopeLines(scope(future, empty), tr.providerScope).slice(0, 2), [
    'new_surface · Okunan sağlayıcılar: constructor',
    'new_surface · Okunmayanlar (new_reason): new_provider',
  ]);
  assert.deepEqual(scopeLines(scope(future, empty), en.providerScope).slice(0, 2), [
    'new_surface · Providers read: constructor',
    'new_surface · Not read (new_reason): new_provider',
  ]);
  assert.deepEqual(scopeLines(null, tr.providerScope), []);
  assert.deepEqual(scopeLines(undefined, en.providerScope), []);
});
