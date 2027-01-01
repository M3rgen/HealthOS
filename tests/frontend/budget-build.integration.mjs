// Real Vite builds exercise the same config used by npm, direct CLI, CI and preview tests.
import test from 'node:test';
import assert from 'node:assert/strict';
import { closeSync, mkdirSync, mkdtempSync, openSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { build } from '../../frontend/node_modules/vite/dist/node/index.js';
import { limits, publicScriptLimits } from '../../frontend/build-budget.js';
import { assertThemeTabTrigger, sourceId } from './budget-theme-tab.mjs';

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
  assert.match(compiled.log, /initial JS: raw \d+ B; gzip \d+ B; gzip limit 53395 B \(enforced\)/);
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
    assert.match(result.log, new RegExp(`Initial ${kind} gzip budget exceeded: measured \\d+ B > limit ${kind === 'JS' ? 53395 : 20000} B`));
  });
}

test('a real production build stops at a script or stylesheet that no line counts, emitted or copied', async t => {
  const root = fixture(t);
  const built = plugins => build({ root, configFile: productionConfig, logLevel: 'silent', plugins,
    build: { outDir: path.join(root, 'stray-dist'), emptyOutDir: true } });
  for (const name of ['stray.js', 'stray.JS', 'stray.cjs', 'stray.CSS']) {
    const stray = { name: 'stray', generateBundle() { this.emitFile({ type: 'asset', fileName: `assets/${name}`, source: '1;' }); } };
    await assert.rejects(built([stray]), new RegExp(`Budget: no line counts assets/${name}`));
  }
  mkdirSync(path.join(root, 'public/assets'), { recursive: true });
  writeFileSync(path.join(root, 'public/assets/extra.JS'), '1;');
  await assert.rejects(built([]), /Budget: no line counts \/public\/assets\/extra.JS/);
});

test('a real production build rejects a static import of body and three.js', t => {
  const root = fixture(t);
  writeFileSync(path.join(root, 'src/main.js'), 'import "./body.js"; import "./style.css";');
  const result = cli(root, path.join(root, 'static-dist'));
  assert.notEqual(result.status, 0, result.log);
  assert.match(result.log, /body\/three.js entered the initial static graph/);
});

test('a real production build stops at a theme sheet that is built as a file of its own', async t => {
  const root = fixture(t);
  writeFileSync(path.join(root, 'src/ink.css'), '@layer theme { :root { --page: teal; } }');
  const own = { name: 'own-sheet', buildStart() { this.emitFile({ type: 'chunk', id: path.join(root, 'src/ink.css'), name: 'theme-ink' }); } };
  await assert.rejects(build({ root, configFile: productionConfig, logLevel: 'silent', plugins: [own],
    build: { outDir: path.join(root, 'theme-dist'), emptyOutDir: true } }), /Budget: no line counts assets\/theme-ink/);
});

test('the production graph keeps the Themes tab and the receipt view on demand', async () => {
  const src = path.join(frontend, 'src');
  assertThemeTabTrigger(readFileSync(path.join(src, 'plugins/registry.js'), 'utf8'));
  let chunks, themeImporters;
  await build({
    root: frontend, configFile: productionConfig, logLevel: 'silent',
    build: { write: false },
    plugins: [{
      name: 'observe-lazy-chunks',
      generateBundle(_options, bundle) {
        chunks = new Map(Object.values(bundle).filter(item => item.type === 'chunk')
          .map(chunk => [chunk.fileName, chunk]));
        const themeId = [...this.getModuleIds()].find(id => sourceId(src, id) === 'plugins/themes.js');
        themeImporters = themeId && this.getModuleInfo(themeId).dynamicImporters.map(id => sourceId(src, id));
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
  const modules = chunk => chunk.moduleIds.map(id => sourceId(src, id));
  const tab = [...chunks.values()].filter(chunk => modules(chunk).includes('plugins/themes.js'));
  assert.deepEqual(tab.map(chunk => modules(chunk).sort()), [['plugins/theme-calls.js', 'plugins/theme-rules.js', 'plugins/themes.css', 'plugins/themes.js']],
    'the Themes tab is one chunk with its page, its calls, its rule texts and its styles, and nothing from elsewhere');
  const file = tab[0].fileName;
  assert.ok(!initial.has(file) && ![...chunks.values()].some(chunk => chunk.imports.includes(file)), 'the Themes tab has no static importer');
  assert.deepEqual(themeImporters, ['plugins/registry.js'], 'only the plugin manager loads the Themes tab');
  const reachable = closure(entries, chunk => [...chunk.imports, ...chunk.dynamicImports]);
  assert.ok(reachable.has(file), 'the Themes tab is reachable on demand');
  function containing(module) {
    return [...chunks.values()].filter(chunk => modules(chunk).includes(module))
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

test('the real frontend build budgets every model the figure manifest lists', () => {
  const report = cliRealBuild();
  const { figure, deferred, initial, notice, themed } = report;
  assert.deepEqual(themed, [], 'no file of the build holds a theme sheet');
  assert.equal(notice, readFileSync(new URL('../../THIRD_PARTY_LICENSES.md', import.meta.url), 'utf8'),
    'the build ships the third-party licence notices beside index.html');
  const manifest = JSON.parse(readFileSync(new URL('../../frontend/public/models/figures.json', import.meta.url), 'utf8'));
  assert.ok(Object.keys(manifest).length > 0);
  for (const name of Object.values(manifest)) assert.ok(figure.files.includes(`/models/${name}`), `the listed model ${name} is measured`);
  const listed = Object.values(manifest).reduce((sum, name) => sum + statSync(new URL(`../../frontend/public/models/${name}`, import.meta.url)).size, 0);
  assert.equal(figure.bytes, listed, `figure assets are the listed models: ${figure.bytes} B`);
  assert.ok(figure.bytes > 1_000_000, `a real model is measured (${figure.bytes} B)`);
  assert.ok(deferred.js.gzip > 100_000, 'three.js is in the deferred budget');
  assert.ok(initial.js.gzip < deferred.js.gzip);
  for (const part of ['figure-regions', 'trend-card', 'body-review', 'figure-reference', 'theme-store'])
    assert.ok(report.lazy.js.files.some(file => file.includes(`/${part}-`)), `${part} is counted with the code loaded on demand`);
  const mapFiles = report.map.js.files.map(file => file.replace(/^assets\/|-[\w-]{8}\.m?js$/g, ''));
  assert.deepEqual(mapFiles.sort(), ['maplibre-gl-worker', 'workout-map'], 'the map line is the library and its worker, nothing else');
  assert.deepEqual([...report.themesTab.js.files, ...report.themesTab.css.files].map(file => file.replace(/^assets\/|-[\w-]{8}(?=\.)/g, '')), ['themes.js', 'themes.css']);
  assert.deepEqual(Object.keys(report.publicScripts).sort(), Object.keys(publicScriptLimits).sort(), 'every script copied from /public is measured');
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
    const themed = readdirSync(out, { recursive: true }).map(String).filter(name => name.endsWith('.css') && /@layer theme\s*\{/.test(readFileSync(path.join(out, name), 'utf8')));
    return { ...JSON.parse(readFileSync(path.join(out, 'performance-budget-report.json'), 'utf8')), notice, themed };
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
}
