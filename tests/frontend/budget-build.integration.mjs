// Real Vite builds exercise the same config used by npm, direct CLI, CI and preview tests.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, rmSync, openSync, closeSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { build } from '../../frontend/node_modules/vite/dist/node/index.js';
import { limits } from '../../frontend/build-budget.js';

const frontend = fileURLToPath(new URL('../../frontend/', import.meta.url));
const productionConfig = path.join(frontend, 'vite.config.js');
const viteCLI = path.join(frontend, 'node_modules/vite/bin/vite.js');
function fixture(t) {
  const output = path.join(frontend, '.test-output');
  mkdirSync(output, { recursive: true });
  const root = mkdtempSync(path.join(output, 'budget-build-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(path.join(root, 'src'));
  writeFileSync(path.join(root, 'index.html'), '<script type="module" src="/src/main.js"></script>');
  writeFileSync(path.join(root, 'src/main.js'), 'import "./style.css"; document.onclick = () => import("./body.js");');
  writeFileSync(path.join(root, 'src/style.css'), 'body { color: red; }');
  writeFileSync(path.join(root, 'src/body.js'), 'import { Vector3 } from "three"; console.log(new Vector3(1, 2, 3));');
  return root;
}
function cli(root, outDir) {
  const logfile = path.join(root, 'build.log'), fd = openSync(logfile, 'w');
  let result;
  try {
    result = spawnSync(process.execPath, [viteCLI, 'build', root, '--config', productionConfig,
      '--outDir', outDir, '--emptyOutDir'], {
      cwd: frontend, stdio: ['ignore', fd, fd], timeout: 120000,
    });
  } finally { closeSync(fd); }
  assert.ifError(result.error);
  return { ...result, log: readFileSync(logfile, 'utf8') };
}

test('programmatic build and direct CLI enforce production config in alternative output directories', async t => {
  const root = fixture(t);
  const result = await build({ root, configFile: productionConfig, logLevel: 'silent',
    build: { outDir: path.join(root, 'programmatic-dist'), emptyOutDir: true } });
  assert.ok(result.output.some(item => item.fileName === 'index.html'));
  const compiled = cli(root, path.join(root, 'ci-alternative-dist'));
  assert.equal(compiled.status, 0, compiled.log);
  assert.match(compiled.log, /initial JS: raw \d+ B; gzip \d+ B; gzip limit 53088 B \(enforced\)/);
  assert.match(compiled.log, /initial CSS: raw \d+ B; gzip \d+ B; gzip limit 20000 B \(enforced\)/);
  assert.match(compiled.log, /deferred JS: raw \d+ B; gzip \d+ B; gzip limit 170000 B \(enforced\)/);
});

for (const kind of ['JS', 'CSS']) {
  test(`controlled ${kind} overflow fails a real production CLI build with alternative outDir`, t => {
    const root = fixture(t), noise = randomBytes(100000).toString('hex');
    const file = path.join(root, kind === 'JS' ? 'src/main.js' : 'src/style.css');
    const padding = kind === 'JS' ? `\nconsole.log(${JSON.stringify(noise)});` : `\nbody { --budget: ${noise}; }`;
    writeFileSync(file, readFileSync(file, 'utf8') + padding);
    const result = cli(root, path.join(root, 'oversized-dist'));
    assert.notEqual(result.status, 0, result.log);
    assert.match(result.log, new RegExp(`Initial ${kind} gzip budget exceeded: measured \\d+ B > limit ${kind === 'JS' ? 53088 : 20000} B`));
  });
}

test('a real production build rejects a static import of body and three.js', t => {
  const root = fixture(t);
  writeFileSync(path.join(root, 'src/main.js'), 'import "./body.js"; import "./style.css";');
  const result = cli(root, path.join(root, 'static-dist'));
  assert.notEqual(result.status, 0, result.log);
  assert.match(result.log, /body\/three.js entered the initial static graph/);
});

test('the production graph loads the receipt view and its painters on demand', async () => {
  let chunks;
  await build({
    root: frontend, configFile: productionConfig, logLevel: 'silent',
    build: { write: false },
    plugins: [{
      name: 'observe-receipt-chunks',
      generateBundle(_options, bundle) {
        chunks = new Map(Object.values(bundle).filter(item => item.type === 'chunk')
          .map(chunk => [chunk.fileName, chunk]));
      },
    }],
  });
  const closure = (roots, edges) => {
    const seen = new Set(roots);
    for (const file of seen) for (const dependency of edges(chunks.get(file))) seen.add(dependency);
    return seen;
  };
  const entries = [...chunks.values()].filter(chunk => chunk.isEntry).map(chunk => chunk.fileName);
  const statics = chunk => chunk.imports;
  const initial = closure(entries, statics);
  const reachable = closure(entries, chunk => [...chunk.imports, ...chunk.dynamicImports]);
  function containing(module) {
    return [...chunks.values()].filter(chunk => chunk.moduleIds.some(id => id.endsWith(`/src/${module}`)))
      .map(chunk => chunk.fileName);
  }
  const views = containing('chat-transfer.js'), painters = containing('i18n/umay-archive.js');
  for (const [module, files] of [['chat-transfer.js', views], ['i18n/umay-archive.js', painters]]) {
    assert.ok(files.length, `${module} is absent from the production graph`);
    assert.ok(files.every(file => !initial.has(file) && reachable.has(file)), `${module} must be deferred`);
  }
  const receiptGraph = closure(views, statics);
  assert.ok(painters.every(file => receiptGraph.has(file)), 'the deferred view loads its painters together');
});

test('the real frontend build budgets the model and its textures', () => {
  const report = cliRealBuild();
  const { figure, deferred, initial, notice } = report;
  assert.equal(notice, readFileSync(new URL('../../THIRD_PARTY_LICENSES.md', import.meta.url), 'utf8'),
    'the build ships the third-party licence notices beside index.html');
  assert.ok(figure.files.some(file => file.endsWith('.glb')), 'the body model is measured');
  assert.ok(figure.files.some(file => file.includes('skin-detail')), 'the skin textures are measured');
  assert.ok(figure.bytes > 1_500_000, `figure assets measured as ${figure.bytes} B`);
  assert.ok(deferred.js.gzip > 100_000, 'three.js is in the deferred budget');
  assert.ok(initial.js.gzip < deferred.js.gzip);
  assert.ok(initial.js.gzip <= limits.js - 800, `initial JS must retain 800 B headroom; measured ${initial.js.gzip} B`);
});

function cliRealBuild() {
  const output = path.join(frontend, '.test-output');
  mkdirSync(output, { recursive: true });
  const out = mkdtempSync(path.join(output, 'budget-real-'));
  try {
    const result = spawnSync(process.execPath, [viteCLI, 'build', '--outDir', out, '--emptyOutDir'], { cwd: frontend, timeout: 180000, encoding: 'utf8' });
    assert.equal(result.status, 0, result.stdout + result.stderr);
    const notice = readFileSync(path.join(out, 'THIRD_PARTY_LICENSES.md'), 'utf8');
    return { ...JSON.parse(readFileSync(path.join(out, 'performance-budget-report.json'), 'utf8')), notice };
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
}
