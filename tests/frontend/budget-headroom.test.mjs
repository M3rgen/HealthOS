import test from 'node:test';
import assert from 'node:assert/strict';
import { baseline, limits, publicScriptLimits } from '../../frontend/build-budget.js';

test('measured budgets add 5% without silently exceeding historical ceilings', () => {
  const ceilings = { js: 56000, css: 20000, deferredJs: 170000, deferredCss: 500, lazyJs: 154290, lazyCss: 14650, mapJs: 459980, themesTabJs: 5800, themesTabCss: 490, figureAssets: 2960000 };
  const steps = { lazyJs: 10, lazyCss: 10, mapJs: 10, themesTabJs: 10, themesTabCss: 10 }; // Targets rounded up to the next 10 B; the others to the byte.
  assert.deepEqual(Object.keys(baseline.budgets).sort(), Object.keys(ceilings).sort());
  for (const [key, { measured, headroomPercent, ceiling, roundTo = 1 }] of Object.entries(baseline.budgets)) {
    assert.ok(Number.isSafeInteger(measured) && measured > 0);
    assert.equal(headroomPercent, 5);
    assert.equal(ceiling, ceilings[key]);
    assert.equal(roundTo, steps[key] ?? 1);
    assert.equal(limits[key], Math.min(ceiling, Math.ceil(measured * 1.05 / roundTo) * roundTo));
    assert.ok(limits[key] >= measured);
    assert.ok(limits[key] <= ceiling);
  }
});

test('the map and the other on-demand scripts together may not exceed the one line they came from', () => {
  assert.ok(limits.lazyJs + limits.mapJs <= 614270);
});

test('each script copied from /public has a line under the same rule', () => {
  const ceilings = { 'assets/boot-guard.js': 1860, 'assets/theme-boot.js': 970 };
  assert.deepEqual(Object.keys(baseline.publicScripts).sort(), Object.keys(ceilings).sort());
  for (const [file, { measured, headroomPercent, ceiling, roundTo }] of Object.entries(baseline.publicScripts)) {
    assert.ok(Number.isSafeInteger(measured) && measured > 0);
    assert.deepEqual([headroomPercent, roundTo, ceiling], [5, 10, ceilings[file]]);
    assert.equal(publicScriptLimits[file], Math.min(ceiling, Math.ceil(measured * 1.05 / 10) * 10));
    assert.ok(measured <= publicScriptLimits[file]);
  }
});

test('the themes are not built, so the budget has no line for them', () => {
  assert.deepEqual(Object.keys(baseline), ['_note', 'budgets', 'publicScripts']);
});
