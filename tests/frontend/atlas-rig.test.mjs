import test from 'node:test';
import assert from 'node:assert/strict';
import * as THREE from '../../frontend/node_modules/three/build/three.module.js';
import { ACTIVE, createRig } from '../../frontend/src/atlas-rig.js';
import { bindNeck, bindSleeves, floatWeights, smooth } from '../../frontend/src/atlas-bind.js';
import { athlete, plainFigure } from './atlas-fixture.mjs';

// The bone measurements of the Atlas 18 prototype's breath check (yapim/verify-breath.cjs), on an
// invented skeleton with the Atlas joint names, sampled at 60 Hz through one breath. Pixel hashes
// of the prototype's frames are not ported: the browser check atlas-motion.cjs compares frames
// with tolerances instead.
const sample = (scene, names) => Object.fromEntries(names.map(name => [name, scene.getObjectByName(name).matrixWorld.toArray()]));
const distance = (a, b) => 1000 * Math.hypot(a[12] - b[12], a[13] - b[13], a[14] - b[14]);
const NAMES = [...ACTIVE, 'head', 'shin_L', 'shin_R'];

function breathe(female) {
  const { scene } = athlete(THREE);
  const fabric = new THREE.Vector2();
  const rig = createRig(scene, { female, sleeves: [], fabric });
  assert.ok(rig, 'a model with the Atlas joints gets a rig');
  rig.pose(1.85);
  const rest = sample(scene, NAMES);
  const stats = { turn: 0, drift: 0, highest: 0, stretch: 0, step: 0, pelvis: 0, cloth: 0, hands: { L: 0, R: 0 } };
  let previous = rest;
  for (let i = 111; i <= 255; i++) {
    rig.pose(i / 60);
    const now = sample(scene, NAMES);
    for (let j = 0; j < 12; j++) stats.turn = Math.max(stats.turn, Math.abs(rest.head[j] - now.head[j]));
    for (const foot of ['foot_L', 'foot_R']) for (let j = 0; j < 16; j++) stats.drift = Math.max(stats.drift, Math.abs(rest[foot][j] - now[foot][j]));
    for (const side of ['L', 'R']) {
      const hand = `hand_${side}`;
      stats.hands[side] = Math.max(stats.hands[side], distance(rest[hand], now[hand]));
      stats.step = Math.max(stats.step, distance(previous[hand], now[hand]));
      for (const [x, y] of [[`upper_${side}`, `lower_${side}`], [`lower_${side}`, hand], [`thigh_${side}`, `shin_${side}`], [`shin_${side}`, `foot_${side}`]])
        stats.stretch = Math.max(stats.stretch, Math.abs(distance(now[x], now[y]) - distance(rest[x], rest[y])));
    }
    stats.pelvis = Math.max(stats.pelvis, distance(rest.hips, now.hips));
    stats.cloth = Math.max(stats.cloth, Math.abs(fabric.x), Math.abs(fabric.y));
    stats.highest = Math.max(stats.highest, 1000 * (now.chest[13] - rest.chest[13]));
    previous = now;
  }
  rig.pose(4.25);
  const end = sample(scene, NAMES);
  rig.pose(0);
  const zero = sample(scene, NAMES);
  return { stats, rest, end, zero, fabric };
}

for (const female of [true, false]) test(`${female ? 'female' : 'male'} breath: 9 mm chest rise, lagging hands, 5–6 mm weight shift, planted feet, no head turn`, () => {
  const { stats, rest, end, zero, fabric } = breathe(female);
  assert.ok(stats.turn < 1e-6, `the head turns (${stats.turn})`);
  assert.ok(stats.drift < 1e-6, `a foot moves (${stats.drift})`);
  assert.ok(Math.abs(stats.highest - 9) < .001, `chest rise ${stats.highest} mm`);
  assert.ok(stats.stretch < 1e-6, `a limb changes length (${stats.stretch} mm)`);
  assert.ok(stats.hands.L > 5 && stats.hands.R > 5, `hands follow the shoulders (${JSON.stringify(stats.hands)} mm)`);
  assert.ok(stats.step < 1, `a hand jumps ${stats.step} mm between two frames`);
  assert.ok(stats.pelvis > 4 && stats.pelvis < 7, `pelvis shift ${stats.pelvis} mm`);
  assert.ok(stats.cloth > 0, 'the cloth lags the breath');
  for (const name of NAMES) {
    assert.deepEqual(end[name], rest[name], `${name} returns to rest at the end of the breath`);
    assert.deepEqual(zero[name], rest[name], `${name} rests during the transition`);
  }
  assert.deepEqual(fabric.toArray(), [0, 0]);
});

test('the weight moves to opposite sides for the two athletes', () => {
  const shift = female => {
    const { scene } = athlete(THREE);
    const rig = createRig(scene, { female, sleeves: [] });
    const x = scene.getObjectByName('hips').getWorldPosition(new THREE.Vector3()).x;
    rig.pose(3.1);
    return scene.getObjectByName('hips').getWorldPosition(new THREE.Vector3()).x - x;
  };
  assert.ok(shift(true) < -.005 && shift(false) > .004);
});

test('a model without the Atlas arm joints has no rig and is left untouched', () => {
  const { scene } = plainFigure(THREE);
  assert.equal(createRig(scene, { female: false, sleeves: [] }), null);
  const { scene: partial } = athlete(THREE);
  partial.getObjectByName('upper_L').name = 'upper_arm_L';
  assert.equal(createRig(partial, { female: false, sleeves: [] }), null);
});

test('sleeve weights switch on only while the figure moves', () => {
  const { scene } = athlete(THREE);
  const calls = [];
  const rig = createRig(scene, { female: true, sleeves: [moving => calls.push(moving)] });
  for (const t of [0, 1.85, 2, 3, 4.24, 4.25, 5]) rig.pose(t);
  assert.deepEqual(calls, [true, false]);
});

test('the neck shell blends skull, neck and chest; repaired sleeve weights stay normalised', () => {
  const { meshes } = athlete(THREE);
  const [core, , neck] = meshes;
  bindNeck(neck, true);
  const { skinWeight, skinIndex } = neck.geometry.attributes;
  const names = neck.skeleton.bones.map(bone => bone.name);
  for (let i = 0; i < skinWeight.count; i++) {
    assert.deepEqual([0, 1, 2].map(j => names[skinIndex.getComponent(i, j)]), ['head', 'neck', 'chest']);
    const sum = [0, 1, 2, 3].reduce((total, j) => total + skinWeight.getComponent(i, j), 0);
    assert.ok(Math.abs(sum - 1) < 1e-6);
  }
  const original = core.geometry.attributes.skinWeight;
  const apply = bindSleeves(core, false);
  apply(true);
  const repaired = core.geometry.attributes.skinWeight;
  assert.notEqual(repaired, original);
  let changed = 0;
  for (let i = 0; i < repaired.count; i++) {
    const sum = [0, 1, 2, 3].reduce((total, j) => total + repaired.getComponent(i, j), 0);
    assert.ok(Math.abs(sum - 1) < 1e-5, `vertex ${i} sums to ${sum}`);
    if (repaired.getComponent(i, 0) !== original.getComponent(i, 0)) changed++;
  }
  assert.ok(changed > 0, 'the underarm overlap is rebound');
  apply(false);
  assert.equal(core.geometry.attributes.skinWeight, original, 'the neutral silhouette keeps the original weights');
});

test('a neck shell without its joints is refused', () => {
  const { meshes } = athlete(THREE);
  const neck = meshes[2];
  neck.skeleton.bones.find(bone => bone.name === 'neck').name = 'collar';
  assert.throws(() => bindNeck(neck, false), /neck joints/);
});

test('the ramp is a quintic smoothstep with flat ends', () => {
  assert.equal(smooth(1, 2, 0), 0);
  assert.equal(smooth(1, 2, 3), 1);
  assert.equal(smooth(1, 2, 1.5), .5);
  assert.ok(smooth(1, 2, 1.01) < 1e-5);
});

test('8-bit skin weights of packaged models are rewritten as exact floats, not rounded to 1/255', () => {
  const { meshes } = athlete(THREE, { byteWeights: true });
  const [core, , neck] = meshes;
  assert.ok(neck.geometry.attributes.skinWeight.normalized);
  bindNeck(neck, true);
  const rewritten = neck.geometry.attributes.skinWeight;
  assert.ok(rewritten.array instanceof Float32Array);
  const fractional = [...rewritten.array].filter(w => w > 0 && w < 1);
  assert.ok(fractional.some(w => Math.abs(w * 255 - Math.round(w * 255)) > 1e-3), 'blends keep their full precision');
  const original = core.geometry.attributes.skinWeight;
  const apply = bindSleeves(core, false);
  apply(true);
  assert.ok(core.geometry.attributes.skinWeight.array instanceof Float32Array);
  apply(false);
  assert.equal(core.geometry.attributes.skinWeight, original);
  for (let i = 0; i < 4; i++) assert.equal(floatWeights(original).getComponent(0, i), original.getComponent(0, i));
});
