// The theme routes' stand-in server (app/api/themes.py), for the browser checks and the preview. It answers as the
// real one does, headers and refusals included: tests/test_theme_preview_fixture.py puts the same requests to
// both and compares. It checks no sheet; which themes are refused, and why, a check says itself.
// Any word of the id pattern may name a theme, `constructor` too, so ids are never looked up in plain objects.
const { createHash } = require('node:crypto');

const digest = text => createHash('sha256').update(text).digest('hex');
const ordered = value => (Array.isArray(value) ? value.map(ordered) : value && typeof value === 'object'
  ? Object.fromEntries(Object.keys(value).sort().map(key => [key, ordered(value[key])])) : value);

/** A whole package entry, as a list carries it and the server stores it. @param {string} id @param {object} fields @param {string} css */
const pack = (id, fields, css) => ({ id, ...fields, sha256: digest(css), css });
/** What an answer tells of an entry: everything but the sheet, with the digest of the whole entry. */
function info({ css, ...entry }) {
  return { ...entry, sha256: digest(JSON.stringify(ordered({ ...entry, css }))) };
}

/** The store's own themes in the checks; names, texts and colours are invented. */
const INVENTED = new Map([
  ['deniz', [['#0c2030', '#7fc8e8', '#e8c87f'], { tr: 'Deniz', en: 'Sea' }, { tr: 'Gece mavisi', en: 'Night blue' }]],
  ['kagit', [['#f4efe2', '#8a4a1c', '#2c5a6a'], { tr: 'Kâğıt', en: 'Paper' }, { tr: 'Açık zemin, kahverengi vurgu', en: 'Light ground, brown accent' }]],
  ['orman', [['#12241a', '#8fd19a', '#e0c070'], { tr: 'Orman', en: 'Forest' }, { tr: 'Koyu yeşil ve sarı', en: 'Dark green and yellow' }]],
  ['constructor', [['#141420', '#b9a6f0', '#f0b8a6'], { tr: 'Gece', en: 'Night' }, { tr: 'Mor ve somon', en: 'Purple and salmon' }]],
]);
const HEAD = '@layer base, components, theme, overrides;\n@layer theme {\n';

/** One invented theme as an entry. @param {string} id @param {string} [version] */
function invented(id, version = '1.0.0') {
  const [swatches, name, style] = INVENTED.get(id), light = id === 'kagit', [page, accent] = swatches;
  const css = `${HEAD}  :root {\n    color-scheme: ${light ? 'light' : 'dark'};\n    --page: ${page};\n    --amber: ${accent};\n  }\n}\n`;
  return pack(id, { version, name, style, swatches, light, changes: { tr: 'Grafik çizgileri daha belirgin.', en: 'Chart lines are easier to see.' },
    healthos_min: '0.3.1.1', healthos_max_exclusive: '0.4.0', author: 'Example Author', license: 'MIT' }, css);
}

/** One broken rule, as the server words it (app/core/theme_sheet.py). */
const fault = (rule, message, about, allowed, line, field = null) => ({ rule, message, line, field, about, allowed });
/** A refusal with every broken rule; without one another HealthOS version is needed. */
const refused = (...refusals) => ({ code: 'theme_refused', ...refusals[0], refusals });
const INCOMPATIBLE = { code: 'theme_incompatible', ...fault(null, null, null, null, null), refusals: [] };
const PROPERTY = fault(15, 'Only the listed properties are set.', 'display', null, 12);
const RULE = refused(PROPERTY);
const THREE = refused(PROPERTY,
  fault(20, 'A value has the form and stays within the limits of its property.', 'border-radius', "Allowed: lengths up to 24px or var() of --radius-panel or --radius-control; on the figure's guide also shares in %", 18),
  // A rule of a newer server than this page.
  fault(99, 'A sheet is written in blue ink.', null, null, 31));
/** A list with an entry whose digest is not that of its sheet. */
const LIST_REFUSED = { ...refused(fault(1, 'The package has every documented field, each in its documented form, and no other.', null, null, null, 'sha256')), code: 'theme_list_refused' };
/** A sheet that breaks the rules of RULE, and of THREE as far as they exist. */
const broken = faults => `${HEAD}  :root { color-scheme: dark; }\n  .panel {${'\n'.repeat(8)}    display: none;${faults > 1 ? `${'\n'.repeat(6)}    border-radius: 40px;` : ''}\n  }\n}\n`;

const STATUS = { registry_off: 503, registry_unavailable: 503, theme_storage_unavailable: 503, theme_list_refused: 502,
  theme_list_busy: 429, theme_changed: 409, theme_older: 409, theme_limit: 409, theme_incompatible: 409, theme_not_listed: 404,
  theme_not_installed: 404, theme_refused: 422, theme_body_timeout: 408, invalid_theme_request: 422,
  plugin_authentication_required: 403, plugin_same_origin_required: 403 };
const FIXED = { 'cache-control': 'no-store', 'x-content-type-options': 'nosniff', 'referrer-policy': 'same-origin' };
const json = (body, status = 200, headers = {}) => ({ status, headers: { ...FIXED, 'content-type': 'application/json', ...headers }, body: JSON.stringify(body) });
const refuse = detail => json({ detail }, STATUS[detail.code ?? detail] ?? 403);

/** SemVer precedence of valid package versions, like app/core/plugin_versions.py. */
function newer(a, b) {
  const [left, leftPre] = a.split('+', 1)[0].split(/-(.*)/s, 2);
  const [right, rightPre] = b.split('+', 1)[0].split(/-(.*)/s, 2);
  const core = left.split('.').map(BigInt), other = right.split('.').map(BigInt);
  for (const [i, part] of core.entries()) if (part !== other[i]) return part > other[i];
  if (!leftPre || !rightPre) return !leftPre && !!rightPre;
  const parts = leftPre.split('.'), theirs = rightPre.split('.');
  for (let i = 0; i < Math.min(parts.length, theirs.length); i++) {
    const x = parts[i], y = theirs[i];
    if (x === y) continue;
    const xNumeric = /^\d+$/.test(x), yNumeric = /^\d+$/.test(y);
    if (xNumeric !== yNumeric) return yNumeric;
    return xNumeric ? BigInt(x) > BigInt(y) : x > y;
  }
  return parts.length > theirs.length;
}

/** Keep malformed JSON out of the request log and let the route refuse it normally. */
function readJSON(text) {
  try { return JSON.parse(text); } catch { return null; }
}

/** The install request, or null for a body the server does not take. @param {string | null | undefined} text */
function installRequest(text) {
  const { sha256, downgrade = false, ...rest } = readJSON(text) ?? {};
  return typeof sha256 === 'string' && sha256.length === 64 && /^[0-9a-f]{64}$/.test(sha256)
    && typeof downgrade === 'boolean' && !Object.keys(rest).length ? { sha256, downgrade } : null;
}

/**
 * One server: `installed` maps an id to its entry, `listed` is the registry's list, `problems` maps an id to why it is
 * refused, `storeError` and `installError` are the detail of a refused call, `login` false is an installation
 * without one, and `forget` is told of each theme whose removal ends a stored choice of it.
 * @param {{installed?: ReturnType<typeof pack>[], listed?: ReturnType<typeof pack>[]}} [themes]
 */
function themeServer({ installed = [], listed = [] } = {}) {
  const state = { listed, installed: new Map(installed.map(entry => [entry.id, entry])), problems: new Map(), storeError: null, installError: null,
    login: true, forget: /** @param {string} id */ id => void id, requests: [] };
  const offer = entry => {
    const present = state.installed.get(entry.id)?.version ?? null;
    return { ...info(entry), installed_version: present, update: !!present && newer(entry.version, present), problem: state.problems.get(entry.id) ?? null };
  };
  /** Why this theme may not be installed, in the server's order, or null. */
  function hindrance(id, { sha256, downgrade }) {
    const entry = state.listed.find(theme => theme.id === id), present = state.installed.get(id), problem = state.problems.get(id);
    if (state.installError ?? state.storeError) return state.installError ?? state.storeError;
    if (!entry) return 'theme_not_listed';
    if (sha256 !== info(entry).sha256) return 'theme_changed';
    if (problem) return problem.rule === null ? problem.code : problem;
    if (!present && state.installed.size >= 64) return 'theme_limit';
    return present && newer(present.version, entry.version) && !downgrade ? 'theme_older' : null;
  }
  /** Asking the registry and writing: the write header, a login, and this page's own origin. */
  function refusal({ headers }, own) {
    if (headers['x-healthos-request'] !== '1') return 'X-HealthOS-Request: 1 is required';
    if (headers.origin && headers.origin !== own) return 'A same-origin job request is required';
    if (!state.login) return 'plugin_authentication_required';
    return headers.origin ? null : 'plugin_same_origin_required';
  }
  const routes = [
    ['GET', /^$/, () => json({ themes: [...state.installed.values()].sort((a, b) => (a.id < b.id ? -1 : 1)).map(info) })],
    ['GET', /^\/([^/]+)\.css$/, id => {
      const entry = state.installed.get(id);
      return entry ? { status: 200, headers: { ...FIXED, 'content-type': 'text/css; charset=utf-8' }, body: entry.css } : refuse('theme_not_installed');
    }],
    ['POST', /^\/store$/, () => (state.storeError ? refuse(state.storeError) : json({ themes: state.listed.map(offer) }))],
    ['PUT', /^\/([^/]+)$/, (id, { body }) => {
      const wanted = installRequest(body), stop = wanted ? hindrance(id, wanted) : 'invalid_theme_request';
      if (stop) return refuse(stop);
      state.installed.set(id, state.listed.find(entry => entry.id === id));
      return json(info(state.installed.get(id)));
    }],
    ['DELETE', /^\/([^/]+)$/, id => {
      if (!state.installed.delete(id)) return refuse('theme_not_installed');
      state.forget(id);
      return json({ removed: id });
    }],
  ];
  /**
   * The answer to a request below /api/themes, or null for any other address.
   * @param {{method?: string, path: string, headers?: Record<string, string>, body?: string | null}} request `own`: this server's origin
   */
  state.answer = ({ method = 'GET', path, headers = {}, body = null }, own = '') => {
    const [place] = path.split('?');
    if (place !== '/api/themes' && !place.startsWith('/api/themes/')) return null;
    let rest;
    try { rest = decodeURIComponent(place.slice('/api/themes'.length)); } catch { rest = '//'; }
    const found = routes.filter(([, pattern]) => pattern.test(rest)), route = found.find(([wanted]) => wanted === method);
    if (!route) return found.length ? json({ detail: 'Method Not Allowed' }, 405, { allow: found[0][0] }) : json({ detail: 'Not Found' }, 404);
    const stop = method === 'GET' ? null : refusal({ headers }, own);
    return stop ? refuse(stop) : route[2](route[1].exec(rest)[1], { body });
  };
  /** Answers a request of a Playwright page. @param {import('playwright').Route} route */
  state.handle = (route, path, method) => {
    const request = route.request(), body = request.postData();
    state.requests.push({ path, method, body: body && readJSON(body) });
    return route.fulfill(state.answer({ method, path, headers: request.headers(), body }, new URL(request.url()).origin));
  };
  return state;
}

/** The store of the checks: four invented themes on the list, and the light one installed in an older version. */
const themeRoutes = () => themeServer({ listed: [...INVENTED.keys()].map(id => invented(id, id === 'kagit' ? '1.1.0' : '1.0.0')), installed: [invented('kagit')] });
/** What GET /api/themes tells about an invented theme. @param {string} id @param {string} [version] */
const theme = (id, version) => info(invented(id, version));

module.exports = { themeServer, themeRoutes, pack, info, invented, theme, broken, RULE, THREE, INCOMPATIBLE, LIST_REFUSED, STATUS, fault, refused };
