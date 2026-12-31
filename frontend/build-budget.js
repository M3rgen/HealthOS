import { gzipSync } from 'node:zlib';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import path from 'node:path';
import { stripComments } from './scripts/strip-comments.mjs';

export const baseline = JSON.parse(readFileSync(new URL('./performance-budget.json', import.meta.url)));
// Never silently raise a historical ceiling when the requested margin does not fit.
// `roundTo` (1 unless given) rounds a target up to the next multiple of it.
const effective = budgets => Object.fromEntries(Object.entries(budgets).map(([key, { measured, headroomPercent, ceiling, roundTo = 1 }]) =>
  [key, Math.min(ceiling, Math.ceil(measured * (1 + headroomPercent / 100) / roundTo) * roundTo)]));
export const limits = effective(baseline.budgets);
// One line per script copied from /public as it is, by its path there. The page reads both beside its
// modules: theme-boot.js puts the stored theme in place before the first paint, and boot-guard.js
// shows a message when the modules cannot start, so neither can be part of them.
export const publicScriptLimits = effective(baseline.publicScripts);
const bytes = item => Buffer.from(item.type === 'chunk' ? item.code : item.source);
const bodyModule = id => /\/src\/body\.js$/.test(id.replaceAll('\\', '/'));
const threeModule = id => /\/node_modules\/three\//.test(id.replaceAll('\\', '/'));
const themesTabModule = id => /\/src\/plugins\/themes\.js$/.test(id.replaceAll('\\', '/'));
const mapModule = id => /\/node_modules\/(?:maplibre-gl|pmtiles)\//.test(id.replaceAll('\\', '/'));

// Files of /public a deferred chunk asks for at run time: the 3D model and its textures. They are
// the largest part of the page's download, so they are measured from the real references.
const PUBLIC_REFERENCE = /["'`](\/(?:models|assets)\/[\w./@-]+\.(?:glb|gltf|webp|png|jpe?g|ktx2|hdr))["'`]/gi;
// A figure manifest (/models/<name>.json: {"<figure>": "<file in /models>"}) names the models a
// viewer picks from at run time; every file it lists is counted as if the code named it.
const MANIFEST_REFERENCE = /["'`](\/models\/[\w.-]+\.json)["'`]/gi;
const MODEL_FILE = /^[\w.-]+\.(?:glb|gltf)$/;
function manifestFiles(reference, publicDir) {
  const file = path.join(publicDir, reference);
  if (!existsSync(file)) throw new Error(`Budget: deferred code references a missing file ${reference}`);
  const entries = Object.values(JSON.parse(readFileSync(file, 'utf8')));
  if (entries.some(name => typeof name !== 'string' || !MODEL_FILE.test(name)))
    throw new Error(`Budget: ${reference} must map figures to model file names`);
  return entries.map(name => `/models/${name}`);
}
function figureAssets(chunks, publicDir) {
  if (!publicDir) return { bytes: 0, files: [] };
  const found = new Map();
  for (const code of chunks) {
    const listed = [...code.matchAll(MANIFEST_REFERENCE)].flatMap(([, reference]) => manifestFiles(reference, publicDir));
    for (const reference of [...[...code.matchAll(PUBLIC_REFERENCE)].map(([, reference]) => reference), ...listed]) {
      const file = path.join(publicDir, reference);
      if (!existsSync(file)) throw new Error(`Budget: deferred code references a missing file ${reference}`);
      found.set(reference, statSync(file).size);
    }
  }
  const files = [...found.keys()].sort();
  return { bytes: files.reduce((sum, file) => sum + found.get(file), 0), files };
}

/** What a browser would run or apply, by the file's extension in any case. @param {string} file @returns {'js' | 'css' | null} */
const kindOf = file => (/\.[cm]?js$/i.test(file) ? 'js' : /\.css$/i.test(file) ? 'css' : null);
/**
 * The size of every script and stylesheet in /public; one without a line of its own stops the build.
 * @param {string | undefined} publicDir @returns {Record<string, {raw: number, gzip: number}>}
 */
function publicScriptSizes(publicDir) {
  if (!publicDir || !existsSync(publicDir)) return {};
  const files = readdirSync(publicDir, { recursive: true }).map(name => String(name).replaceAll('\\', '/')).filter(kindOf).sort();
  return Object.fromEntries(files.map(file => {
    if (!Object.hasOwn(publicScriptLimits, file)) throw new Error(`Budget: no line counts /public/${file}`);
    const content = readFileSync(path.join(publicDir, file));
    return [file, { raw: content.length, gzip: gzipSync(content, { level: 9 }).length }];
  }));
}

// Inspect emitted HTML and the bundler's import metadata, never hashed name patterns or outDir.
export function measureBudget(bundle, base = '/', { publicDir } = {}) {
  const origin = 'https://build.invalid';
  const baseURL = new URL(base, origin);
  const resolve = (reference, from) => {
    const url = new URL(reference, new URL(from, baseURL));
    if (url.origin !== baseURL.origin || !url.pathname.startsWith(baseURL.pathname))
      throw new Error(`Budget: external dependency ${reference}`);
    const file = decodeURIComponent(url.pathname.slice(baseURL.pathname.length));
    if (!bundle[file]) throw new Error(`Budget: missing dependency ${file}`);
    return file;
  };
  const visit = (roots, dynamic = false) => {
    const seen = new Set();
    function walk(file) {
      if (seen.has(file)) return;
      const item = bundle[file];
      if (!item) throw new Error(`Budget: missing dependency ${file}`);
      seen.add(file);
      if (item.type === 'chunk') {
        for (const dependency of item.imports) walk(dependency);
        for (const css of item.viteMetadata?.importedCss ?? []) walk(css);
        if (dynamic) for (const dependency of item.dynamicImports) walk(dependency);
      } else if (kindOf(file) === 'css') {
        const css = stripComments(bytes(item).toString(), '/*', '*/');
        const imports = /@import\s+(?:url\(\s*(?:"([^"]+)"|'([^']+)'|([^\s)]+))\s*\)|"([^"]+)"|'([^']+)')/gi;
        for (const match of css.matchAll(imports)) {
          const reference = match.slice(1).find(value => value !== undefined);
          walk(resolve(reference, file));
        }
      }
    }
    for (const root of roots) walk(root);
    return seen;
  };
  const roots = [];
  for (const [file, item] of Object.entries(bundle)) {
    if (!file.endsWith('.html')) continue;
    const html = stripComments(bytes(item).toString(), '<!--', '-->');
    for (const match of html.matchAll(/<(script|link)\b([^>]+)>/gi)) {
      const attributes = Object.fromEntries([...match[2].matchAll(/([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/g)]
        .map(([, key, double, single, bare]) => [key.toLowerCase(), double ?? single ?? bare]));
      const script = match[1].toLowerCase() === 'script' && attributes.type === 'module';
      const link = match[1].toLowerCase() === 'link' && /\b(modulepreload|stylesheet)\b/.test(attributes.rel);
      const reference = script ? attributes.src : link ? attributes.href : null;
      if (reference) roots.push(resolve(reference, file));
    }
  }
  if (!roots.length) throw new Error('Budget: no entry HTML dependencies');
  const initial = visit(roots);
  const chunks = Object.entries(bundle).filter(([, item]) => item.type === 'chunk');
  const protectedChunks = chunks.filter(([, item]) => Object.keys(item.modules).some(id => bodyModule(id) || threeModule(id)));
  for (const identify of [bodyModule, threeModule]) {
    if (!chunks.some(([, item]) => Object.keys(item.modules).some(identify)))
      throw new Error('Budget: body/three.js output is missing');
  }
  for (const [file] of protectedChunks) {
    if (initial.has(file)) throw new Error(`Budget: body/three.js entered the initial static graph: ${file}`);
  }
  const deferred = visit(protectedChunks.map(([file]) => file), true).difference(initial);
  function totals(files) {
    const result = { js: { raw: 0, gzip: 0, files: [] }, css: { raw: 0, gzip: 0, files: [] } };
    for (const file of [...files].sort()) {
      const kind = kindOf(file);
      if (!kind) continue; // Fonts, images and maps are outside the JS/CSS totals.
      const content = bytes(bundle[file]);
      result[kind].raw += content.length;
      result[kind].gzip += gzipSync(content, { level: 9 }).length;
      result[kind].files.push(file);
    }
    return result;
  }
  // What the page may still load on demand: every other script and stylesheet it can reach, also the
  // ones a chunk names by address only (a worker).
  const reachable = visit(roots, true);
  for (const file of reachable) for (const named of bundle[file].viteMetadata?.importedAssets ?? []) {
    if (!kindOf(named)) continue;
    if (!bundle[named]) throw new Error(`Budget: missing dependency ${named}`);
    reachable.add(named);
  }
  const lazy = reachable.difference(initial).difference(deferred);
  for (const file of Object.keys(bundle)) {
    if (kindOf(file) && ![initial, deferred, lazy].some(line => line.has(file))) throw new Error(`Budget: no line counts ${file}`);
  }
  // The map library has a line of its own: the chunks its modules are in and every script those name by
  // address (its worker). Everything else stays in the lazy line, so a new on-demand file is counted there.
  const map = new Set([...lazy].filter(file => Object.keys(bundle[file].modules ?? {}).some(mapModule))
    .flatMap(file => [file, ...(bundle[file].viteMetadata?.importedAssets ?? [])]).filter(file => lazy.has(file) && kindOf(file) === 'js'));
  // So has the store's Themes tab: the chunk its page module is in, which is fetched when the tab is opened,
  // and in a second line the styles that come with this chunk alone.
  const isTab = file => lazy.has(file) && Object.keys(bundle[file].modules ?? {}).some(themesTabModule);
  const stylesOf = files => new Set(files.flatMap(file => [...bundle[file].viteMetadata?.importedCss ?? []]));
  const scripts = chunks.map(([file]) => file);
  const themesTab = new Set(scripts.filter(isTab)).union(stylesOf(scripts.filter(isTab)).difference(stylesOf(scripts.filter(file => !isTab(file)))));
  const deferredReport = totals(deferred);
  const figure = figureAssets(deferredReport.js.files.map(file => bytes(bundle[file]).toString()), publicDir);
  return { initial: totals(initial), deferred: deferredReport, lazy: totals(lazy.difference(map).difference(themesTab)), map: { js: totals(map).js }, themesTab: totals(themesTab), figure, publicScripts: publicScriptSizes(publicDir) };
}

const LIMITS = ['js', 'css', 'deferredJs', 'deferredCss', 'lazyJs', 'lazyCss', 'mapJs', 'themesTabJs', 'themesTabCss', 'figureAssets'];
const REQUIRED_LIMITS = ['js', 'css'];

function checkLimits(budget) {
  for (const key of LIMITS) {
    if (budget[key] === undefined && !REQUIRED_LIMITS.includes(key)) continue;
    if (!Number.isSafeInteger(budget[key]) || budget[key] <= 0)
      throw new Error(`Budget: ${REQUIRED_LIMITS.includes(key) ? `${key.toUpperCase()} gzip` : key} limit must be a positive integer`);
  }
}

/**
 * Every line of the budget file must give a limit the build can enforce, and every group must have its
 * line: a missing, misspelled or incomplete one stops the build instead of leaving its files unlimited.
 * @param {typeof baseline} file
 */
function checkLines(file) {
  for (const key of new Set([...LIMITS, ...Object.keys(file.budgets)])) {
    if (!LIMITS.includes(key)) throw new Error(`Budget: nothing is measured for the line ${key} of performance-budget.json`);
    if (!file.budgets[key]) throw new Error(`Budget: performance-budget.json has no line ${key}`);
  }
  for (const section of ['budgets', 'publicScripts']) {
    for (const [key, limit] of Object.entries(effective(file[section]))) {
      if (!Number.isSafeInteger(limit) || limit <= 0) throw new Error(`Budget: the line ${key} of performance-budget.json gives no limit to enforce (${limit})`);
    }
  }
}

const groupLimit = (group, kind, budget) => (group === 'initial' ? budget[kind] : budget[`${group}${kind[0].toUpperCase()}${kind.slice(1)}`]);

function logGroup(group, values, budget, log) {
  for (const [kind, value] of Object.entries(values)) {
    const limit = groupLimit(group, kind, budget);
    log(`[budget] ${group} ${kind.toUpperCase()}: raw ${value.raw} B; gzip ${value.gzip} B${limit ? `; gzip limit ${limit} B (enforced)` : ''}`);
    log(`[budget]   ${value.files.join(', ') || '(none)'}`);
  }
}

function assertWithin(measured, limit, label) {
  if (limit !== undefined && measured > limit) throw new Error(`${label} budget exceeded: measured ${measured} B > limit ${limit} B`);
}

export function enforceBudget(report, budget = limits, log = console.log, publicScriptBudget = publicScriptLimits) {
  checkLimits(budget);
  const headroom = budget.js - report.initial.js.gzip;
  log(`[budget] Node ${process.versions.node}; zlib ${process.versions.zlib}; initial JS headroom ${headroom} B${headroom < 500 ? '; WARNING: below 500 B' : ''}`);
  logGroup('initial', report.initial, budget, log);
  logGroup('deferred', report.deferred, budget, log);
  logGroup('lazy', report.lazy, budget, log);
  logGroup('map', report.map, budget, log);
  logGroup('themesTab', report.themesTab, budget, log);
  const figure = report.figure ?? { bytes: 0, files: [] };
  log(`[budget] figure assets: ${figure.bytes} B${budget.figureAssets ? `; limit ${budget.figureAssets} B (enforced)` : ''}`);
  log(`[budget]   ${figure.files.join(', ') || '(none)'}`);
  const publicScripts = Object.entries(report.publicScripts ?? {});
  for (const [file, { raw, gzip }] of publicScripts) log(`[budget] public script ${file}: raw ${raw} B; gzip ${gzip} B; gzip limit ${publicScriptBudget[file]} B (enforced)`);
  for (const kind of ['js', 'css']) {
    for (const group of ['initial', 'deferred', 'lazy', 'map', 'themesTab'])
      assertWithin(report[group][kind]?.gzip, groupLimit(group, kind, budget), `${group[0].toUpperCase()}${group.slice(1)} ${kind.toUpperCase()} gzip`);
  }
  for (const [file, { gzip }] of publicScripts) assertWithin(gzip, publicScriptBudget[file], `Public script ${file} gzip`);
  assertWithin(figure.bytes, budget.figureAssets, 'Figure assets');
}

// publicDir: the /public directory whose files the deferred code references (Vite passes it).
// `file` lets a test hand in a broken budget file; the limits enforced are always the repository's.
export function performanceBudget(file = baseline) {
  let base, publicDir;
  return {
    name: 'healthos-performance-budget',
    apply: 'build',
    enforce: 'post',
    configResolved(config) { base = config.base; publicDir = config.publicDir; },
    generateBundle: {
      order: 'post',
      handler(_options, bundle) {
        checkLines(file);
        const report = measureBudget(bundle, base, { publicDir });
        enforceBudget(report);
        this.emitFile({
          type: 'asset', fileName: 'performance-budget-report.json',
          source: JSON.stringify({ gzipLevel: 9, limits, publicScriptLimits, ...report }, null, 2),
        });
      },
    },
  };
}
