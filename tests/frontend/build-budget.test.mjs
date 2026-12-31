import test from 'node:test';
import assert from 'node:assert/strict';
import { gzipSync } from 'node:zlib';
import { randomBytes } from 'node:crypto';
import { existsSync, mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { baseline, measureBudget, enforceBudget, performanceBudget, limits, publicScriptLimits } from '../../frontend/build-budget.js';

const asset = source => ({ type: 'asset', source });
const chunk = (code, imports = [], modules = {}, css = [], dynamicImports = []) => ({
  type: 'chunk', code, imports, modules, dynamicImports, viteMetadata: { importedCss: new Set(css) },
});
function fixture() {
  return {
    'index.html': asset(`<script type="module" src="/assets/entry.js"></script>
      <link rel="modulepreload" href="/assets/left.js">
      <link rel="stylesheet" href="/assets/entry.css">
      <link rel="preload" href="/assets/font.woff2" as="font">`),
    'assets/entry.js': chunk('console.log("entry");', ['assets/left.js', 'assets/right.js'], {}, ['assets/entry.css'], ['assets/viewer.js']),
    'assets/left.js': chunk('export const left = 1;', ['assets/shared.js'], {}, ['assets/shared.css']),
    'assets/right.js': chunk('export const right = 2;', ['assets/shared.js'], {}, ['assets/shared.css']),
    'assets/shared.js': chunk('export const shared = "Türkçe";'),
    'assets/entry.css': asset('@import "./shared.css"; body { color: red; }'),
    'assets/shared.css': asset('html { background: url("image.webp"); }'),
    'assets/viewer.js': chunk('export const createBody = () => {};', ['assets/engine.js', 'assets/shared.js'],
      { '/project/frontend/src/body.js': {} }, ['assets/viewer.css']),
    'assets/engine.js': chunk('export const THREE = {};', [], { '/project/frontend/node_modules/three/build/three.module.js': {} }),
    'assets/viewer.css': asset('canvas { opacity: 1; }'),
    'assets/font.woff2': asset(Buffer.alloc(100000)),
    'assets/image.webp': asset(Buffer.alloc(200000)),
    'models/body.glb': asset(Buffer.alloc(300000)),
  };
}
const sum = (bundle, files, gzip = false) => files.reduce((total, file) => {
  const value = Buffer.from(bundle[file].code ?? bundle[file].source);
  return total + (gzip ? gzipSync(value, { level: 9 }).length : value.length);
}, 0);

test('static imports, modulepreloads and CSS form a transitive deduplicated graph', () => {
  const bundle = fixture(), report = measureBudget(bundle);
  assert.deepEqual(report.initial.js.files, ['assets/entry.js', 'assets/left.js', 'assets/right.js', 'assets/shared.js']);
  assert.deepEqual(report.initial.css.files, ['assets/entry.css', 'assets/shared.css']);
  for (const kind of ['js', 'css']) {
    const { files, raw, gzip } = report.initial[kind];
    assert.equal(raw, sum(bundle, files)); assert.equal(gzip, sum(bundle, files, true));
  }
  assert.equal(report.initial.js.files.filter(file => file === 'assets/shared.js').length, 1);
  for (const extension of ['woff2', 'webp', 'glb']) assert.ok(!JSON.stringify(report).includes(extension));
});

test('dynamic body and three.js are reported apart from initial and shared dependencies', () => {
  const bundle = fixture(), report = measureBudget(bundle);
  assert.deepEqual(report.deferred.js.files, ['assets/engine.js', 'assets/viewer.js']);
  assert.deepEqual(report.deferred.css.files, ['assets/viewer.css']);
  assert.equal(report.deferred.js.raw, sum(bundle, report.deferred.js.files)); assert.equal(report.deferred.js.gzip, sum(bundle, report.deferred.js.files, true));
  bundle['assets/viewer.js'].dynamicImports.push('assets/detail.js');
  bundle['assets/detail.js'] = chunk('console.log("detail");');
  assert.ok(measureBudget(bundle).deferred.js.files.includes('assets/detail.js'));
});

test('CSS url imports with quotes, whitespace and media conditions retain the same dependency', () => {
  for (const reference of ['url(shared.css)', 'url( "shared.css" )', "url('shared.css')"]) {
    const bundle = fixture();
    bundle['assets/entry.css'].source = `@import ${reference} screen;`;
    assert.deepEqual(measureBudget(bundle).initial.css.files, ['assets/entry.css', 'assets/shared.css']);
  }
});

test('exact gzip limits pass; one byte over JS or CSS fails with measurement and limit', () => {
  const report = measureBudget(fixture());
  const exact = { js: report.initial.js.gzip, css: report.initial.css.gzip };
  const messages = [];
  assert.doesNotThrow(() => enforceBudget(report, exact, message => messages.push(message)));
  assert.match(messages.join('\n'), /raw \d+ B; gzip \d+ B; gzip limit \d+ B \(enforced\)/);
    for (const kind of ['js', 'css']) {
    const budget = { ...exact, [kind]: exact[kind] - 1 };
    assert.throws(() => enforceBudget(report, budget, () => {}),
      new RegExp(`${kind.toUpperCase()} gzip budget exceeded: measured ${exact[kind]} B > limit ${budget[kind]} B`));
  }
});

test('fixed repository limits are numeric and enforcement uses gzip rather than raw bytes', () => {
  assert.deepEqual(limits, { js: 53395, css: 20000, deferredJs: 170000, deferredCss: 137, lazyJs: 154290, lazyCss: 14650, mapJs: 459980, themesTabJs: 5800, themesTabCss: 490, figureAssets: 2958144 });
  const bundle = fixture();
  bundle['assets/entry.js'].code = 'a'.repeat(1000000);
  const report = measureBudget(bundle);
  assert.ok(report.initial.js.raw > limits.js); assert.ok(report.initial.js.gzip < limits.js);
  assert.doesNotThrow(() => enforceBudget(report, limits, () => {}));
  for (const invalid of [undefined, null, '60000', -1, 0, 1.5, NaN, Infinity]) {
    assert.throws(() => enforceBudget(report, { ...limits, js: invalid }, () => {}), /positive integer/);
    assert.throws(() => enforceBudget(report, { ...limits, css: invalid }, () => {}), /positive integer/);
  }
});

test('body or three.js anywhere in the static closure fails even under budget', () => {
  for (const file of ['assets/viewer.js', 'assets/engine.js']) {
    const bundle = fixture();
    bundle['assets/shared.js'].imports.push(file);
    assert.throws(() => measureBudget(bundle), /body\/three.js entered the initial static graph/);
  }
  const bundle = fixture();
  bundle['index.html'].source += '<link rel="modulepreload" href="/assets/viewer.js">';
  assert.throws(() => measureBudget(bundle), /initial static graph/);
});

test('module identities detect a body merged into entry, without depending on chunk names', () => {
  const bundle = fixture();
  bundle['assets/entry.js'].modules['C:\\project\\frontend\\src\\body.js'] = {};
  assert.throws(() => measureBudget(bundle), /initial static graph: assets\/entry.js/);
  delete bundle['assets/entry.js'].modules['C:\\project\\frontend\\src\\body.js'];
  bundle['assets/entry.js'].modules['/project/node_modules/three/src/Three.js'] = {};
  assert.throws(() => measureBudget(bundle), /initial static graph/);
});

test('missing protected output, HTML or dependencies fail closed', () => {
  for (const file of ['index.html', 'assets/engine.js', 'assets/shared.js', 'assets/shared.css']) {
    const bundle = fixture(); delete bundle[file];
    assert.throws(() => measureBudget(bundle), /Budget:/);
  }
  const bundle = fixture();
  bundle['assets/engine.js'].modules = {};
  assert.throws(() => measureBudget(bundle), /output is missing/);
});

test('HTML attribute order, comments, repeated roots and circular imports do not alter totals', () => {
  const bundle = fixture(), expected = measureBudget(bundle);
  bundle['index.html'].source += `<!-- <script type="module" src="missing.js"></script> -->
    <LINK href="/assets/shared.js" rel="modulepreload">
    <SCRIPT src=/assets/entry.js type=module></SCRIPT>`;
  bundle['assets/shared.js'].imports.push('assets/entry.js');
  assert.deepEqual(measureBudget(bundle), expected);
});

test('external or missing emitted HTML dependencies cannot silently bypass the check', () => {
  for (const path of ['https://external.invalid/app.js', '/assets/missing.js']) {
    const bundle = fixture();
    bundle['index.html'].source += `<script type="module" src="${path}"></script>`;
    assert.throws(() => measureBudget(bundle), /Budget: (external|missing) dependency/);
  }
});

test('production plugin runs late and does not depend on the output directory', () => {
  for (const outDir of ['../app/static', '/tmp/alternative-output']) {
    const plugin = performanceBudget();
    assert.equal(plugin.apply, 'build'); assert.equal(plugin.enforce, 'post'); assert.equal(plugin.generateBundle.order, 'post');
    plugin.configResolved({ base: '/', build: { outDir } });
    const original = console.log;
    console.log = () => {};
    const emitted = [];
    try { plugin.generateBundle.handler.call({ emitFile: value => emitted.push(value) }, {}, fixture()); }
    finally { console.log = original; }
    assert.equal(emitted[0].fileName, 'performance-budget-report.json');
    assert.deepEqual(JSON.parse(emitted[0].source), { gzipLevel: 9, limits, publicScriptLimits, ...measureBudget(fixture()) });
    const oversized = fixture();
    oversized['assets/entry.js'].code = randomBytes(100000).toString('hex');
    console.log = () => {};
    try { assert.throws(() => plugin.generateBundle.handler({}, oversized), /measured \d+ B > limit 53395 B/); }
    finally { console.log = original; }
  }
});

test('the build refuses a budget file with a line it cannot enforce, whatever the kind of line', t => {
  t.mock.method(console, 'log', () => {});
  const build = change => {
    const file = structuredClone(baseline);
    change(file);
    const plugin = performanceBudget(file);
    plugin.configResolved({ base: '/' });
    plugin.generateBundle.handler.call({ emitFile() {} }, {}, fixture());
  };
  assert.doesNotThrow(() => build(() => {}));
  for (const section of ['budgets', 'publicScripts']) {
    for (const key of Object.keys(baseline[section])) {
      const refused = new RegExp(`Budget: the line ${key} of performance-budget.json gives no limit to enforce`);
      for (const field of ['measured', 'headroomPercent', 'ceiling']) assert.throws(() => build(file => { delete file[section][key][field]; }), refused, `${key} without ${field}`);
      for (const ceiling of [null, 0, -1, 'x']) assert.throws(() => build(file => { file[section][key].ceiling = ceiling; }), refused, `${key} with the ceiling ${ceiling}`);
    }
  }
  for (const key of Object.keys(baseline.budgets))
    assert.throws(() => build(file => { delete file.budgets[key]; }), new RegExp(`Budget: performance-budget.json has no line ${key}$`));
  assert.throws(() => build(file => { file.budgets.mapJS = file.budgets.mapJs; }), /nothing is measured for the line mapJS/);
});

test('deferred body and three.js are enforced like the initial code', () => {
  const report = measureBudget(fixture());
  const exact = { js: report.initial.js.gzip, css: report.initial.css.gzip, deferredJs: report.deferred.js.gzip, deferredCss: report.deferred.css.gzip };
  const messages = [];
  assert.doesNotThrow(() => enforceBudget(report, exact, message => messages.push(message)));
  assert.match(messages.join('\n'), /deferred JS: raw \d+ B; gzip \d+ B; gzip limit \d+ B \(enforced\)/);
  assert.throws(() => enforceBudget(report, { ...exact, deferredJs: exact.deferredJs - 1 }, () => {}), /Deferred JS gzip budget exceeded/);
  assert.throws(() => enforceBudget(report, { ...exact, deferredCss: exact.deferredCss - 1 }, () => {}), /Deferred CSS gzip budget exceeded/);
  for (const invalid of [0, -1, 1.5, '1']) assert.throws(() => enforceBudget(report, { ...exact, deferredJs: invalid }, () => {}), /deferredJs limit must be a positive integer/);
});

/** The fixture with a page loaded on demand: its own code, style, a worker named by address and a part it loads later. */
function lazyFixture() {
  const bundle = fixture();
  bundle['assets/entry.js'].dynamicImports.push('assets/map.js');
  bundle['assets/map.js'] = chunk('export const map = new Worker("/assets/worker.mjs");', ['assets/shared.js'], {}, ['assets/map.css'], ['assets/legend.js', 'assets/viewer.js']);
  bundle['assets/map.js'].viteMetadata.importedAssets = new Set(['assets/worker.mjs', 'assets/image.webp']);
  bundle['assets/legend.js'] = chunk('export const legend = 1;');
  bundle['assets/map.css'] = asset('.map { color: teal; }');
  bundle['assets/worker.mjs'] = asset('self.onmessage = () => {};');
  return bundle;
}

test('everything else loaded on demand has its own two lines, and nothing is counted twice', () => {
  const bundle = lazyFixture(), report = measureBudget(bundle), plain = measureBudget(fixture());
  assert.deepEqual([report.initial, report.deferred], [plain.initial, plain.deferred]);
  assert.deepEqual(plain.lazy, { js: { raw: 0, gzip: 0, files: [] }, css: { raw: 0, gzip: 0, files: [] } });
  assert.deepEqual(report.lazy.js.files, ['assets/legend.js', 'assets/map.js', 'assets/worker.mjs']);
  assert.deepEqual(report.lazy.css.files, ['assets/map.css']);
  assert.equal(report.lazy.js.gzip, sum(bundle, report.lazy.js.files, true));
  const exact = { js: limits.js, css: limits.css, lazyJs: report.lazy.js.gzip, lazyCss: report.lazy.css.gzip }, messages = [];
  assert.doesNotThrow(() => enforceBudget(report, exact, message => messages.push(message)));
  assert.match(messages.join('\n'), /lazy JS: raw \d+ B; gzip \d+ B; gzip limit \d+ B \(enforced\)/);
  for (const [key, name] of [['lazyJs', 'Lazy JS'], ['lazyCss', 'Lazy CSS']]) {
    assert.throws(() => enforceBudget(report, { ...exact, [key]: exact[key] - 1 }, () => {}),
      new RegExp(`${name} gzip budget exceeded: measured ${exact[key]} B > limit ${exact[key] - 1} B`));
    assert.throws(() => enforceBudget(report, { ...exact, [key]: 0 }, () => {}), new RegExp(`${key} limit must be a positive integer`));
  }
});

test("the store's Themes tab has its own line, and nothing beside its chunk moves there with it", () => {
  const bundle = lazyFixture(), before = measureBudget(bundle);
  assert.deepEqual(before.themesTab.js.files, []);
  bundle['assets/legend.js'].modules['C:\\project\\src\\plugins\\themes.js'] = {};
  const report = measureBudget(bundle);
  assert.deepEqual([report.themesTab.js.files, report.lazy.js.files], [['assets/legend.js'], ['assets/map.js', 'assets/worker.mjs']]);
  assert.deepEqual([report.themesTab.css.files, report.lazy.css], [[], before.lazy.css]);
  assert.equal(report.themesTab.js.gzip + report.lazy.js.gzip, before.lazy.js.gzip, 'no byte is lost or counted twice');
  const exact = { js: limits.js, css: limits.css, themesTabJs: report.themesTab.js.gzip };
  assert.doesNotThrow(() => enforceBudget(report, exact, () => {}));
  assert.throws(() => enforceBudget(report, { ...exact, themesTabJs: exact.themesTabJs - 1 }, () => {}), /ThemesTab JS gzip budget exceeded/);
  // Styles that come with this chunk alone have a line too; what another chunk also brings stays with the lazy ones.
  bundle['assets/legend.js'].viteMetadata = { importedCss: new Set(['assets/map.css', 'assets/tab.css']) };
  bundle['assets/tab.css'] = asset('.tab { color: plum; }');
  const styled = measureBudget(bundle), both = { ...exact, themesTabCss: styled.themesTab.css.gzip };
  assert.deepEqual([styled.themesTab.css.files, styled.lazy.css.files], [['assets/tab.css'], ['assets/map.css']]);
  assert.doesNotThrow(() => enforceBudget(styled, both, () => {}));
  assert.throws(() => enforceBudget(styled, { ...both, themesTabCss: both.themesTabCss - 1 }, () => {}), /ThemesTab CSS gzip budget exceeded/);
  // Back in the store's own chunk, all of that would count here and break the line; in the first load, there.
  bundle['assets/entry.js'].modules['/src/plugins/themes.js'] = {};
  assert.ok(measureBudget(bundle).initial.js.files.includes('assets/entry.js'));
  assert.ok(!measureBudget(bundle).themesTab.js.files.includes('assets/entry.js'));
});

test('the map library and its worker have their own line; everything around them stays in the lazy line', () => {
  for (const library of ['maplibre-gl/dist/maplibre-gl.mjs', 'pmtiles/dist/index.js']) {
    const bundle = lazyFixture(), before = measureBudget(bundle);
    assert.deepEqual(before.map.js.files, [], 'told by its modules, not by its name');
    bundle['assets/map.js'].modules[`C:\\project\\node_modules\\${library.replaceAll('/', '\\')}`] = {};
    const report = measureBudget(bundle);
    assert.deepEqual(report.map.js.files, ['assets/map.js', 'assets/worker.mjs']);
    assert.deepEqual(report.lazy.js.files, ['assets/legend.js'], 'a part the map loads later is not the library');
    assert.deepEqual(report.lazy.css, before.lazy.css);
    assert.equal(report.map.js.gzip + report.lazy.js.gzip, before.lazy.js.gzip, 'no byte is lost or counted twice');
    const exact = { js: limits.js, css: limits.css, lazyJs: report.lazy.js.gzip, mapJs: report.map.js.gzip };
    assert.doesNotThrow(() => enforceBudget(report, exact, () => {}));
    assert.throws(() => enforceBudget(report, { ...exact, mapJs: exact.mapJs - 1 }, () => {}),
      new RegExp(`Map JS gzip budget exceeded: measured ${exact.mapJs} B > limit ${exact.mapJs - 1} B`));
    assert.throws(() => enforceBudget(report, { ...exact, mapJs: 0 }, () => {}), /mapJs limit must be a positive integer/);
    // A file added tomorrow, also one only the map loads, uses up the lazy line and not the map's room.
    for (const from of ['assets/entry.js', 'assets/map.js']) {
      const grown = { ...bundle, [from]: { ...bundle[from], dynamicImports: [...bundle[from].dynamicImports, 'assets/tomorrow.js'] }, 'assets/tomorrow.js': chunk('export const tomorrow = 1;') };
      const next = measureBudget(grown);
      assert.ok(next.lazy.js.files.includes('assets/tomorrow.js'));
      assert.equal(next.map.js.gzip, report.map.js.gzip);
      assert.throws(() => enforceBudget(next, exact, () => {}), /Lazy JS gzip budget exceeded/);
    }
  }
});

test('an emitted script or stylesheet that no line counts stops the build', () => {
  for (const [file, item] of [['assets/orphan.js', chunk('1;')], ['assets/orphan.mjs', asset('1;')], ['assets/orphan.css', asset('a { color: red; }')]]) {
    assert.throws(() => measureBudget({ ...lazyFixture(), [file]: item }), new RegExp(`Budget: no line counts ${file}`));
  }
  const unnamed = lazyFixture();
  unnamed['assets/map.js'].viteMetadata.importedAssets.clear();
  assert.throws(() => measureBudget(unnamed), /no line counts assets\/worker.mjs/);
  const lost = lazyFixture();
  delete lost['assets/worker.mjs'];
  assert.throws(() => measureBudget(lost), /missing dependency assets\/worker.mjs/);
  assert.doesNotThrow(() => measureBudget({ ...lazyFixture(), 'assets/orphan.png': asset('x') }), 'pictures and fonts are outside the lines');
});

test('no spelling of an extension escapes the lines: any case, .mjs and .cjs', () => {
  for (const extension of ['JS', 'Mjs', 'cjs', 'CJS', 'CSS', 'Css']) {
    const file = `assets/extra.${extension}`, style = extension.toLowerCase() === 'css';
    for (const item of [asset('a{}'), ...(style ? [] : [chunk('1;')])])
      assert.throws(() => measureBudget({ ...fixture(), [file]: item }), new RegExp(`Budget: no line counts ${file}$`));
    // Where the page does load it, it is measured with its kind.
    const kind = style ? 'css' : 'js', loaded = { ...fixture(), [file]: style ? asset('a { color: red; }') : chunk('console.log(1);') };
    loaded['index.html'].source += style ? `<link rel="stylesheet" href="/${file}">` : `<script type="module" src="/${file}"></script>`;
    const report = measureBudget(loaded), plain = measureBudget(fixture());
    assert.ok(report.initial[kind].files.includes(file));
    assert.equal(report.initial[kind].gzip, plain.initial[kind].gzip + sum(loaded, [file], true));
  }
  const nested = fixture();
  nested['assets/entry.css'].source += '@import "./Extra.CSS";';
  nested['assets/Extra.CSS'] = asset('@import "./shared.css"; a { color: red; }');
  assert.ok(measureBudget(nested).initial.css.files.includes('assets/Extra.CSS'), 'an import is followed too');
});

test('every script copied from /public has a line of its own', t => {
  const publicDir = mkdtempSync(path.join(tmpdir(), 'budget-copied-'));
  t.after(() => rmSync(publicDir, { recursive: true, force: true }));
  mkdirSync(path.join(publicDir, 'assets/deep'), { recursive: true });
  const files = Object.keys(publicScriptLimits);
  for (const file of files) {
    assert.ok(existsSync(new URL(`../../frontend/public/${file}`, import.meta.url)), `${file} still ships`);
    writeFileSync(path.join(publicDir, file), '1;');
  }
  const report = measureBudget(fixture(), '/', { publicDir }), size = { raw: 2, gzip: gzipSync('1;', { level: 9 }).length }, messages = [];
  assert.deepEqual(report.publicScripts, Object.fromEntries(files.map(file => [file, size])), 'their sizes are reported');
  enforceBudget(report, limits, message => messages.push(message));
  for (const file of files) {
    assert.ok(messages.includes(`[budget] public script ${file}: raw 2 B; gzip ${size.gzip} B; gzip limit ${publicScriptLimits[file]} B (enforced)`));
    const exact = { ...publicScriptLimits, [file]: size.gzip }, enforce = budget => enforceBudget(report, limits, () => {}, budget);
    assert.doesNotThrow(() => enforce(exact));
    assert.throws(() => enforce({ ...exact, [file]: size.gzip - 1 }), new RegExp(`Public script ${file} gzip budget exceeded: measured ${size.gzip} B > limit ${size.gzip - 1} B`));
  }
  for (const name of ['extra.js', 'extra.JS', 'extra.mjs', 'extra.cjs', 'extra.css', 'extra.CSS']) {
    const file = path.join(publicDir, 'assets/deep', name);
    writeFileSync(file, '1;');
    assert.throws(() => measureBudget(fixture(), '/', { publicDir }), new RegExp(`no line counts /public/assets/deep/${name}$`));
    rmSync(file);
  }
});

test('figure assets are the public files deferred code references, measured from disk', t => {
  const publicDir = mkdtempSync(path.join(tmpdir(), 'budget-public-'));
  t.after(() => rmSync(publicDir, { recursive: true, force: true }));
  mkdirSync(path.join(publicDir, 'models'), { recursive: true });
  writeFileSync(path.join(publicDir, 'models/body.glb'), Buffer.alloc(300000));
  mkdirSync(path.join(publicDir, 'assets/skin'), { recursive: true });
  writeFileSync(path.join(publicDir, 'assets/skin/a.webp'), Buffer.alloc(1000));
  writeFileSync(path.join(publicDir, 'unused.webp'), Buffer.alloc(5));
  const bundle = fixture();
  bundle['assets/viewer.js'].code = 'load("/models/body.glb");load(\'/assets/skin/a.webp\');load(`/assets/skin/a.webp`);';
  const report = measureBudget(bundle, '/', { publicDir });
  assert.deepEqual(report.figure, { bytes: 301000, files: ['/assets/skin/a.webp', '/models/body.glb'] });
  assert.doesNotThrow(() => enforceBudget(report, { js: 60000, css: 20000, figureAssets: 301000 }, () => {}));
  assert.throws(() => enforceBudget(report, { js: 60000, css: 20000, figureAssets: 300999 }, () => {}), /Figure assets budget exceeded: measured 301000 B > limit 300999 B/);
  writeFileSync(path.join(publicDir, 'models/loud.GLB'), Buffer.alloc(10));
  bundle['assets/viewer.js'].code += 'load("/models/loud.GLB");';
  assert.equal(measureBudget(bundle, '/', { publicDir }).figure.bytes, 301010, 'an extension in capitals is counted too');
  bundle['assets/viewer.js'].code += 'load("/models/gone.glb");';
  assert.throws(() => measureBudget(bundle, '/', { publicDir }), /missing file \/models\/gone.glb/);
});

test('a theme sheet that slips back into the build is stopped, or counted with what loads it', () => {
  const bundle = fixture(), sheet = asset('@layer theme { :root { --page: teal; } }');
  bundle['assets/theme-ink-abc12345.css'] = sheet;
  assert.throws(() => measureBudget(bundle), /no line counts assets\/theme-ink-abc12345.css/);
  bundle['index.html'].source += '<link rel="stylesheet" href="/assets/theme-ink-abc12345.css">';
  assert.equal(measureBudget(bundle).initial.css.gzip, measureBudget(fixture()).initial.css.gzip + sum(bundle, ['assets/theme-ink-abc12345.css'], true));
});

test('every model a figure manifest lists is counted; a listed file must exist and be a model', t => {
  const publicDir = mkdtempSync(path.join(tmpdir(), 'budget-public-'));
  t.after(() => rmSync(publicDir, { recursive: true, force: true }));
  mkdirSync(path.join(publicDir, 'models'), { recursive: true });
  writeFileSync(path.join(publicDir, 'models/a.glb'), Buffer.alloc(2000));
  writeFileSync(path.join(publicDir, 'models/b.glb'), Buffer.alloc(3000));
  const manifest = value => writeFileSync(path.join(publicDir, 'models/figures.json'), JSON.stringify(value));
  manifest({ male: 'a.glb', female: 'b.glb' });
  const bundle = fixture();
  bundle['assets/viewer.js'].code = 'fetch("/models/figures.json");';
  assert.deepEqual(measureBudget(bundle, '/', { publicDir }).figure, { bytes: 5000, files: ['/models/a.glb', '/models/b.glb'] });
  manifest({ male: 'a.glb' });
  assert.deepEqual(measureBudget(bundle, '/', { publicDir }).figure, { bytes: 2000, files: ['/models/a.glb'] }, 'an absent figure costs nothing');
  manifest({ male: 'gone.glb' });
  assert.throws(() => measureBudget(bundle, '/', { publicDir }), /missing file \/models\/gone.glb/);
  manifest({ male: '../secret.glb' });
  assert.throws(() => measureBudget(bundle, '/', { publicDir }), /must map figures to model file names/);
  rmSync(path.join(publicDir, 'models/figures.json'));
  assert.throws(() => measureBudget(bundle, '/', { publicDir }), /missing file \/models\/figures.json/);
});

for (const headroom of [499, 500]) {
  test(`runtime and headroom are logged; ${headroom} B warns only below 500 B`, () => {
    const report = measureBudget(fixture()), messages = [];
    enforceBudget(report, { js: report.initial.js.gzip + headroom, css: limits.css }, message => messages.push(message));
    const runtime = messages.find(message => message.includes('initial JS headroom'));
    assert.ok(runtime.includes(`Node ${process.versions.node}; zlib ${process.versions.zlib}`));
    assert.ok(runtime.includes(`headroom ${headroom} B`));
    assert.equal(runtime.includes('WARNING: below 500 B'), headroom < 500);
  });
}
