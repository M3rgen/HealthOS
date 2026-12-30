import assert from 'node:assert/strict';
import { test } from 'node:test';
import { themeRules } from '../../frontend/src/plugins/theme-rules.js';

test('every rule of the theme standard, 1 to 27, is explained in both languages', () => {
  assert.equal(themeRules.length, 27);
  themeRules.forEach((sentences, i) => {
    assert.equal(sentences.length, 2, `rule ${i + 1}`);
    for (const sentence of sentences) assert.match(sentence, /^\p{Lu}.{15,}\.$/su, `rule ${i + 1}: ${sentence}`);
  });
  for (const language of [0, 1]) assert.equal(new Set(themeRules.map(rule => rule[language])).size, 27, 'no sentence stands twice');
});

test('the Turkish sentences are Turkish and spare the reader the code', () => {
  const texts = themeRules.map(([turkish]) => turkish);
  for (const text of texts) {
    assert.doesNotMatch(text, /\b(the|only|and|sheet|property|selector|token|comment)\b|[@!{}\\]|:root/i, text);
    assert.match(text, /[çğıöşüÇĞİÖŞÜ]/, text);
  }
});
