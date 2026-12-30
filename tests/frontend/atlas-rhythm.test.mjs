import test from 'node:test';
import assert from 'node:assert/strict';
import {
  BREATH, CYCLE, IDLE_SPACING, OPEN_END, OPEN_START, QUIET, breathing, createRhythm, exposed, timing,
} from '../../frontend/src/atlas-rhythm.js';

// The Atlas 18 rhythm (prototype yapim/ritim.cjs: the first transition after one breath, then
// about 15.6 s apart; reading data delays it), on a pure clock stepped at 60 Hz.
const FRAME = 1 / 60;
function run(rhythm, seconds, { each = () => {}, held = () => false } = {}) {
  const starts = [];
  let sweeps = rhythm.sweeps;
  for (let i = 0; i < Math.round(seconds / FRAME); i++) {
    each(rhythm);
    rhythm.advance(FRAME, held);
    if (rhythm.sweeps > sweeps) { sweeps = rhythm.sweeps; starts.push(rhythm.live); }
  }
  return starts;
}
const near = (actual, expected, tolerance, message) => assert.ok(Math.abs(actual - expected) < tolerance, `${message}: ${actual} vs ${expected}`);

test('constants match the prototype: 6 s cycle, a 2.4 s breath, 15.6 s idle spacing, 8 s quiet', () => {
  assert.equal(CYCLE, 6);
  near(BREATH, 2.4, 1e-12, 'breath');
  near(IDLE_SPACING, 15.6, 1e-12, 'spacing');
  assert.equal(QUIET, 8);
});

test('idle: the first transition follows one breath, the next ones come about 15.6 s apart', () => {
  const rhythm = createRhythm();
  assert.equal(rhythm.t, OPEN_START, 'the page opens on the uncovered figure at the start of a breath');
  const starts = run(rhythm, 45);
  assert.equal(starts.length, 3);
  near(starts[0], 2.4, .05, 'first transition');
  near(starts[1] - starts[0], 15.6, .05, 'spacing');
  near(starts[2] - starts[1], 15.6, .05, 'spacing');
  assert.ok(rhythm.breaths >= 13, `breaths between transitions (${rhythm.breaths})`);
});

test('between transitions the figure only breathes: uncovered, inside the breath window', () => {
  const rhythm = createRhythm();
  run(rhythm, 9);
  run(rhythm, 9, {
    each: r => {
      assert.ok(breathing(r.t), `t=${r.t} at ${r.live}`);
      assert.ok(exposed(timing(r.t)));
    },
  });
});

test('reading data keeps the next transition away for eight seconds after the last interaction', () => {
  const rhythm = createRhythm();
  run(rhythm, 6.5);
  let last = 0;
  const during = run(rhythm, 13.5, { each: r => { if (Math.round(r.live / FRAME) % 30 === 0) { r.note(); last = r.live; } } });
  assert.deepEqual(during, [], 'no transition while the owner reads');
  const [next] = run(rhythm, 15);
  assert.ok(next >= last + QUIET, `the next transition waits for the quiet period (${next}, last read ${last})`);
  assert.ok(next <= last + QUIET + BREATH + .05, `and for the end of the breath only (${next})`);
});

test('an open dialog holds the transition; it starts at the end of the breath after closing', () => {
  const rhythm = createRhythm();
  let open = true;
  assert.deepEqual(run(rhythm, 10, { held: () => open }), []);
  open = false;
  const [next] = run(rhythm, 3);
  assert.ok(next !== undefined && next <= 10 + BREATH + .05, `released after the dialog (${next})`);
});

test('a viewed region holds the clock inside the breath and quiets the stripes after it closes', () => {
  const rhythm = createRhythm();
  run(rhythm, 3.2); // mid-transition
  assert.ok(!breathing(rhythm.t));
  rhythm.setViewing(true);
  assert.equal(rhythm.t, OPEN_START, 'viewing starts a breath at once');
  assert.deepEqual(run(rhythm, 20, { each: r => assert.ok(breathing(r.t)) }), []);
  rhythm.setViewing(false);
  assert.ok(rhythm.quiet, 'eight quiet seconds after the region is left');
});

test('restart begins again like a page load', () => {
  const rhythm = createRhythm();
  run(rhythm, 30);
  rhythm.restart();
  assert.equal(rhythm.t, OPEN_START);
  const [first] = run(rhythm, 3);
  near(first - 30, 2.4, .05, 'first transition after the restart');
});

test('stripe timing: the reveal rises over 1.02–1.85 s, the cover over 4.25–4.87 s', () => {
  assert.deepEqual(timing(0), { open: -.14, close: -.14, transition: 0 });
  near(timing(1.85).open, 1.14, 1e-9, 'fully open');
  assert.ok(exposed(timing(OPEN_START)) && exposed(timing(OPEN_END)));
  assert.ok(!exposed(timing(4.5)) && !exposed(timing(1.5)));
  near(timing(4.87).close, 1.14, 1e-9, 'fully covered');
  assert.equal(timing(5).transition, -1, 'the stripes count down to the hand-over');
  for (let t = 0; t < 6; t += .05) {
    const a = timing(t), b = timing(t + .05);
    assert.ok(b.open >= a.open && b.close >= a.close, 'the edges only ever rise');
  }
});

test('a breath started over in place stays inside the breath window despite rounding', () => {
  // Steps as the page takes them: differences of rAF timestamps, which do not add up exactly.
  const rhythm = createRhythm();
  let ts = 1000, last = 1000;
  for (let i = 0; i < 60 * 60; i++) {
    ts += 1000 / 60;
    rhythm.advance((ts - last) / 1000);
    last = ts;
    if (rhythm.sweeps === 1 && rhythm.live > 7 && rhythm.live < 17.9) assert.ok(breathing(rhythm.t), `t=${rhythm.t} at ${rhythm.live}`);
  }
});
