import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { MANIFEST_URL, cleanManifest, fetchManifest } from '../../frontend/src/atlas-models.js';
import { atlasDevFiles } from '../../frontend/atlas-dev-models.js';

test('the figure manifest maps each figure to a plain file name in /models; anything else is absent', () => {
  assert.deepEqual(cleanManifest({ male: 'm.1a2b.glb', female: 'f.glb' }), { male: '/models/m.1a2b.glb', female: '/models/f.glb' });
  assert.deepEqual(cleanManifest({ male: 'm.glb' }), { male: '/models/m.glb' }, 'an absent female figure stays absent');
  for (const bad of ['../m.glb', '/models/m.glb', 'https://x.invalid/m.glb', 'm.png', '', 7, null])
    assert.deepEqual(cleanManifest({ male: bad }), {}, `rejects ${JSON.stringify(bad)}`);
  for (const value of [null, 'male', [], { toString: 'm.glb' }]) assert.deepEqual(cleanManifest(value), {});
  assert.deepEqual(cleanManifest(Object.create({ male: 'inherited.glb' })), {});
});

test('the shipped manifest lists only files that exist in public/models', () => {
  const folder = new URL('../../frontend/public/models/', import.meta.url);
  const shipped = JSON.parse(readFileSync(new URL('figures.json', folder), 'utf8'));
  const files = cleanManifest(shipped);
  assert.deepEqual(Object.keys(files).sort(), Object.keys(shipped).sort(), 'every entry is a valid file name');
  for (const url of Object.values(files)) assert.ok(readFileSync(new URL(url.slice('/models/'.length), folder)).length > 0);
});

test('fetchManifest reads the manifest once from its URL and refuses a failed response', async () => {
  const calls = [];
  const files = await fetchManifest(async (url, options) => { calls.push([url, options]); return { ok: true, json: async () => ({ male: 'm.glb' }) }; });
  assert.deepEqual(files, { male: '/models/m.glb' });
  assert.deepEqual(calls, [[MANIFEST_URL, { credentials: 'same-origin' }]]);
  await assert.rejects(fetchManifest(async () => ({ ok: false, status: 404 })), /404/);
});

test('the dev server lists only the raw figures present in the folder it is given', t => {
  assert.deepEqual(atlasDevFiles(undefined).manifest, null, 'without the variable nothing is served');
  const folder = mkdtempSync(path.join(tmpdir(), 'atlas-dev-'));
  t.after(() => rmSync(folder, { recursive: true, force: true }));
  writeFileSync(path.join(folder, 'male.glb'), 'synthetic');
  const { manifest, files } = atlasDevFiles(folder);
  assert.deepEqual(manifest, { male: 'atlas-dev-male.glb' });
  assert.deepEqual([...files], [['/models/atlas-dev-male.glb', path.join(folder, 'male.glb')]]);
  assert.deepEqual(cleanManifest(manifest), { male: '/models/atlas-dev-male.glb' });
});

test('no figure shader writes a colour of its own: every colour comes from the inks', async () => {
  const { readdirSync } = await import('node:fs');
  const folder = new URL('../../frontend/src/atlas/', import.meta.url);
  // Luminance weights are not a colour.
  const allowed = new Set(['vec3(.2126, .7152, .0722)']);
  for (const name of readdirSync(folder).filter(file => file.endsWith('.glsl'))) {
    const source = readFileSync(new URL(name, folder), 'utf8').replace(/\/\/.*$/gm, '');
    const literals = [...source.matchAll(/vec3\(\s*[-\d.]+\s*,\s*[-\d.]+\s*,\s*[-\d.]+[^)]*\)/g)].map(([text]) => text).filter(text => !allowed.has(text));
    assert.deepEqual(literals, [], `${name} holds a colour literal`);
  }
});

test('the figure ships no texture of its own beside its models, and the asset inventory lists only files that exist', async () => {
  const { existsSync, readdirSync } = await import('node:fs');
  const assets = new URL('../../frontend/public/assets/', import.meta.url);
  // The Atlas viewer is unlit: no pedestal glow, no skin-detail maps (the previous figure's).
  for (const folder of ['3d', 'skin']) assert.ok(!existsSync(new URL(`${folder}/`, assets)) || readdirSync(new URL(`${folder}/`, assets)).length === 0, `public/assets/${folder} still ships files`);
  const inventory = readFileSync(new URL('ASSETS.md', assets), 'utf8');
  for (const [, file] of inventory.matchAll(/^\| ([\w-]+\/[\w.-]+\.(?:webp|png|svg)) \|/gm)) assert.ok(existsSync(new URL(file, assets)), `ASSETS.md lists a missing file ${file}`);
});

test('the public model list names the packaged male Atlas athlete only: the female figure is not in this repository', () => {
  const shipped = JSON.parse(readFileSync(new URL('../../frontend/public/models/figures.json', import.meta.url), 'utf8'));
  assert.deepEqual(Object.keys(shipped), ['male']);
  assert.match(shipped.male, /^atlas-male\.[0-9a-f]{8}\.glb$/);
});
