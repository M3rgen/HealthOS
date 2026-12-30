import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import { createReviewView } from '../../frontend/src/body-review-view.js';
import { state } from '../../frontend/src/state.js';
import { tr } from '../../frontend/src/i18n/body-review.js';

const hooks = registerHooks({
  load(url, context, next) {
    if (url.endsWith('/styles/body-review.css')) return { format: 'module', source: '', shortCircuit: true };
    return next(url, context);
  },
});
const { openReview } = await import('../../frontend/src/body-review.js');
hooks.deregister();

test('the review module arriving after a tab switch leaves the selected card alone', t => {
  const panel = { hidden: true };
  const page = { hidden: false, dataset: {}, querySelector: () => panel };
  const previous = globalThis.document, active = state.activePage;
  t.after(() => { globalThis.document = previous; state.activePage = active; });
  globalThis.document = { getElementById: () => page, createElement: () => assert.fail('inactive review mounted') };
  state.activePage = 'overview';
  openReview({});
  assert.equal(state.reviewing, false);
  assert.equal('review' in page.dataset, false);
});

test('the close button keeps its translated name even when CSS hides its text', t => {
  const previous = globalThis.document;
  t.after(() => { globalThis.document = previous; });
  globalThis.document = { createElement: () => ({
    dataset: {}, setAttribute() {}, querySelector: () => ({ append() {} }),
  }) };
  const { section } = createReviewView();
  const close = section.innerHTML.match(/<button[^>]*data-act="close"[^>]*>/)[0];
  assert.ok(close.includes('aria-label="' + tr.close + '"'));
});
