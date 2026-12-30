import assert from 'node:assert/strict';
import { once } from 'node:events';
import fs from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { Readable, Writable } from 'node:stream';
import test from 'node:test';
import { atlasDevModels } from '../../frontend/atlas-dev-models.js';
import { MANIFEST_URL } from '../../frontend/src/atlas-models.js';

const MODEL = '/models/atlas-dev-male.glb';

function fixture(t) {
  const folder = fs.mkdtempSync(path.join(tmpdir(), 'atlas-dev-'));
  t.after(() => fs.rmSync(folder, { recursive: true, force: true }));
  const file = path.join(folder, 'male.glb');
  fs.writeFileSync(file, 'synthetic model');
  let serve;
  atlasDevModels(folder).configureServer({
    middlewares: { use: handler => { serve = handler; } }, config: { logger: { info() {} } },
  });
  return { file, serve };
}

function request(serve, url) {
  let body = '';
  const headers = {};
  const response = Object.assign(new Writable({ write(chunk, _, done) { this.headersSent = true; body += chunk; done(); } }), {
    statusCode: 200,
    setHeader(name, value) { headers[name] = value; },
    removeHeader(name) { delete headers[name]; },
    writeHead(status, fields) { this.statusCode = status; this.headersSent = true; Object.assign(headers, fields); },
  });
  const closed = once(response, 'close');
  serve({ url }, response, () => assert.fail(`Unhandled route: ${url}`));
  return closed.then(() => ({ status: response.statusCode, body, headers, complete: response.writableFinished }));
}

test('a stat-able model that cannot be opened gets a controlled response', { timeout: 5000 }, async t => {
  const { serve } = fixture(t);
  const stream = new Readable({ read() {} });
  const open = t.mock.method(fs, 'createReadStream', () => {
    queueMicrotask(() => stream.destroy(Object.assign(new Error('synthetic read failure'), { code: 'EACCES' })));
    return stream;
  });
  syncBuiltinESMExports();
  let failed;
  try { failed = await request(serve, MODEL); }
  finally { open.mock.restore(); syncBuiltinESMExports(); }
  assert.equal(failed.status, 500);
  assert.equal(failed.body, '');
  assert.equal(failed.complete, true);
  assert.equal(failed.headers['cache-control'], 'no-store');
  assert.equal((await request(serve, MODEL)).body, 'synthetic model');
});

test('a model that disappeared after discovery does not break other requests', { timeout: 5000 }, async t => {
  const { file, serve } = fixture(t);
  assert.deepEqual(JSON.parse((await request(serve, MANIFEST_URL)).body), { male: 'atlas-dev-male.glb' });
  fs.unlinkSync(file);
  assert.equal((await request(serve, MODEL)).status, 404);
  fs.writeFileSync(file, 'synthetic replacement');
  const recovered = await request(serve, `${MODEL}?v=2`);
  assert.deepEqual([recovered.status, recovered.body], [200, 'synthetic replacement']);
  assert.equal(recovered.headers['content-type'], 'model/gltf-binary');
  assert.equal(recovered.headers['content-length'], recovered.body.length);
});

test('a late read failure closes the partial response and the next request can finish', { timeout: 5000 }, async t => {
  const { file, serve } = fixture(t);
  const fd = fs.openSync(file, 'r');
  t.after(() => fs.closeSync(fd));
  let started = false;
  const stream = new Readable({ read() {
    if (started) return;
    started = true;
    this.push('synthetic');
    queueMicrotask(() => this.destroy(new Error('synthetic read failure')));
  } });
  const open = t.mock.method(fs, 'createReadStream', () => {
    queueMicrotask(() => stream.emit('open', fd));
    return stream;
  });
  syncBuiltinESMExports();
  let failed;
  try { failed = await request(serve, MODEL); }
  finally { open.mock.restore(); syncBuiltinESMExports(); }
  assert.deepEqual([failed.status, failed.body, failed.complete], [200, 'synthetic', false]);
  assert.equal((await request(serve, MODEL)).complete, true);
});
