import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import installedThemes from '../../frontend/preview/installed-themes.cjs';
import { cleanSelection } from '../../frontend/src/appearance-store.js';
import { setupThemeChoice } from '../../frontend/src/theme-choice.js';
import { NIL, createThemeList } from '../../frontend/src/theme-catalog.js';
import { plainLook, settleLook } from '../../frontend/src/plain-look.js';
import { applySavedTheme, applyTheme, dropTheme, endHold, holdTheme, isThemeId, settleTheme, themeSkipped } from '../../frontend/src/theme-ids.js';
import { FIGURE_TOKENS, OPTIONAL_FIGURE_TOKENS, SHEET_THEMES, sheetText } from './theme-fixture.mjs';

/** The project's own themes, and ids that a plain object would answer for. */
const IDS = [...SHEET_THEMES, 'constructor', '0', 'a'.repeat(48)];
const NOT_IDS = ['Nil', 'fosfor ', '', 'a'.repeat(49), '-a', '__proto__', 'a/b', '../x', 'a"b', 'a\n', 'şist', null, undefined, 3, {}, ['nil']];
const read = path => readFileSync(new URL(`../../${path}`, import.meta.url), 'utf8');
/** The sheet's own media list is the switch; its link stays "not all", so that a sheet made anew comes switched off. */
const inForce = link => link.sheet.media.mediaText === 'all';
const sheetAt = id => `/api/themes/${id}.css`;
/** An address without the number that makes each request new. */
const plain = href => href.replace(/\?0\.\d+(e-\d+)?(?=$|")/, '');

// A fake page (one <head> of links, one meta), localStorage and event target; restored after each test.
function environment(t, { items = {}, blocked = false, search = '', page = ' #123456' } = {}) {
  const keys = ['document', 'location', 'localStorage', 'CustomEvent', 'getComputedStyle'];
  const saved = keys.map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
  t.after(() => saved.forEach(([key, descriptor]) => {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor); else delete globalThis[key];
  }));
  const events = [], links = [], written = [], meta = {};
  const link = () => {
    const listeners = {};
    const element = { dataset: {}, sheet: { cssRules: [{}], media: { mediaText: '' } }, getAttribute: name => element[name], remove() { links.splice(links.indexOf(element), 1); },
      listeners, addEventListener: (type, listener) => { listeners[type] = listener; }, emit: type => listeners[type](),
      removeEventListener(type, listener) { if (listeners[type] === listener) delete listeners[type]; } };
    return element;
  };
  const document = {
    documentElement: { dataset: {} },
    head: { append: element => links.push(element) }, createElement: link,
    getElementById: id => links.find(element => element.id === id) ?? null,
    querySelectorAll: () => links.filter(({ dataset }) => 'themeSheet' in dataset),
    querySelector: () => ({ setAttribute: (name, value) => { meta[name] = value; } }),
    write: html => written.push(html), dispatchEvent: event => events.push(event), addEventListener() {},
  };
  const store = new Map(Object.entries(items));
  const localStorage = blocked
    ? { getItem() { throw new DOMException('denied', 'SecurityError'); } }
    : { getItem: key => (store.has(key) ? store.get(key) : null) };
  class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } }
  // Baskı is the light theme, as far as its sheet is in force.
  const getComputedStyle = () => ({ getPropertyValue: () => page, get colorScheme() { return links.some(({ id, dataset, sheet }) => id && dataset.themeSheet === 'baski' && sheet?.media.mediaText !== 'not all') ? 'light' : 'dark'; } });
  for (const [key, value] of Object.entries({ document, location: { search }, localStorage, CustomEvent, getComputedStyle })) {
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true });
  }
  return { document, events, links, written, meta };
}

// Runs the classic first-paint script against the fake page, as a browser would.
const runBoot = () => new Function(read('frontend/public/assets/theme-boot.js'))();

test('an id is what the pattern says, and no list decides', () => {
  for (const id of [...IDS, 'nil', 'dark']) assert.equal(isThemeId(id), true, id);
  for (const id of NOT_IDS) assert.equal(isThemeId(id), false, String(id));
});

test('cleanSelection keeps every theme id, installed or not, and drops what is none', () => {
  for (const id of [...IDS, 'nil', 'dark']) assert.deepEqual(cleanSelection({ logo: 'dial', theme: id }), { logo: 'dial', theme: id });
  for (const id of NOT_IDS) assert.deepEqual(cleanSelection({ logo: 'dial', theme: id }), { logo: 'dial' });
  assert.deepEqual(cleanSelection({ logo: 'dial' }), { logo: 'dial' });
  assert.deepEqual(cleanSelection(null), {});
});

test('a theme with a sheet changes the page only when the sheet has loaded, and is announced once', async t => {
  const { document, events, links, meta } = environment(t);
  const done = applyTheme('pist');
  assert.equal('theme' in document.documentElement.dataset, false, 'nothing changes before the sheet is there');
  assert.deepEqual([links.length, plain(links[0].href), links[0].media, events.length], [1, sheetAt('pist'), 'not all', 0]);
  links[0].emit('load');
  assert.equal(await done, 'pist');
  assert.equal(document.documentElement.dataset.theme, 'pist');
  assert.deepEqual([links[0].id, inForce(links[0]), meta.content], ['theme-sheet', true, '#123456']);
  assert.deepEqual([events[0].type, events[0].detail], ['healthos:theme', { theme: 'pist' }]);
  assert.equal(await applyTheme('pist'), 'pist');
  assert.deepEqual([links.length, events.length], [1, 1], 'the same theme loads and announces nothing');
  assert.equal(await applyTheme('No id'), null);
  assert.equal('theme' in document.documentElement.dataset, false);
  assert.deepEqual([links.length, events.length], [0, 2]);
  assert.equal(await applyTheme(undefined), null);
  assert.equal(events.length, 2);
});

test("the browser's bars get the page colour as the theme writes it: the tag takes any CSS colour", async t => {
  for (const page of ['#fff', ' #FFF ', '#ebe7de', '\n#EBE7DE\t', 'rgb(235 231 222)', 'hsl(42 25% 90%)', ' oklch(0.93 0.01 85) ']) {
    const { links, meta } = environment(t, { page });
    const done = applyTheme('pist');
    links[0].emit('load');
    await done;
    assert.equal(meta.content, page.trim());
  }
});

test('the default theme needs no sheet, and a later choice wins over a slower earlier one', async t => {
  const { document, links } = environment(t);
  assert.equal(await applyTheme('nil'), 'nil');
  assert.equal(links.length, 0);
  const slow = applyTheme('kobalt'), quick = applyTheme('fosfor');
  const [first, second] = links;
  second.emit('load');
  first.emit('load');
  assert.deepEqual([await slow, await quick], ['fosfor', 'fosfor']);
  assert.equal(document.documentElement.dataset.theme, 'fosfor');
  assert.deepEqual(links, [second]);
});

test('a sheet that cannot be loaded leaves the page as it was', async t => {
  const { document, events, links } = environment(t);
  const done = applyTheme('kobalt');
  links[0].emit('error');
  assert.equal(await done, null);
  assert.equal('theme' in document.documentElement.dataset, false);
  assert.deepEqual([links.length, events.length], [0, 0]);
});

test('an attribute without its sheet (an older first-paint script) still gets the sheet', async t => {
  const { document, links } = environment(t);
  document.documentElement.dataset.theme = 'kobalt';
  const done = applyTheme('kobalt');
  links[0].emit('load');
  assert.equal(await done, 'kobalt');
  assert.equal(links[0].id, 'theme-sheet');
});

test('a stored theme whose sheet cannot be fetched becomes the default theme', async t => {
  const { document, links } = environment(t);
  document.documentElement.dataset.theme = 'kobalt';
  document.head.append(Object.assign(document.createElement('link'), { id: 'theme-sheet', href: sheetAt('kobalt'), sheet: { cssRules: [], media: { mediaText: '' } } }));
  const done = applyTheme('kobalt');
  links[1].emit('error');
  assert.equal(await done, null);
  assert.equal('theme' in document.documentElement.dataset, false);
  assert.equal(links.length, 0, 'the broken link goes too');
});

test('a stored sheet that got no answer at all, whose rules the browser refuses to show, is asked for again', async t => {
  const { document, links } = environment(t);
  document.documentElement.dataset.theme = 'kobalt';
  const refused = { media: { mediaText: '' }, get cssRules() { throw new DOMException('Cannot access rules', 'SecurityError'); } };
  document.head.append(Object.assign(document.createElement('link'), { id: 'theme-sheet', href: sheetAt('kobalt'), sheet: refused }));
  holdTheme();
  endHold(true);
  assert.equal('theme' in document.documentElement.dataset, false, 'such a look is not worth coming back to');
  document.documentElement.dataset.theme = 'kobalt';
  const done = applyTheme('kobalt');
  links.at(-1).emit('load');
  assert.equal(await done, 'kobalt');
});

test('a sheet that comes after its theme was named is announced: the figure and the map read their colours from it', async t => {
  const { document, events, links } = environment(t);
  document.documentElement.dataset.theme = 'kobalt';
  document.head.append(Object.assign(document.createElement('link'), { id: 'theme-sheet', href: sheetAt('kobalt'), sheet: { cssRules: [], media: { mediaText: '' } } }));
  const done = applyTheme('kobalt');
  assert.equal(events.length, 0);
  links[1].emit('load');
  assert.equal(await done, 'kobalt');
  assert.deepEqual([links.length, links[0].id, events.map(event => event.detail)], [1, 'theme-sheet', [{ theme: 'kobalt' }]]);
  await applyTheme('kobalt');
  assert.equal(events.length, 1, 'nothing changed, nothing to announce');
});

test('two failed sheets in a row leave the default theme, and a failed choice keeps a loaded one', async t => {
  const { document, events, links } = environment(t);
  document.documentElement.dataset.theme = 'kobalt';
  document.head.append(Object.assign(document.createElement('link'), { id: 'theme-sheet', href: sheetAt('kobalt'), sheet: { cssRules: [], media: { mediaText: '' } } }));
  const first = applyTheme('kobalt'), second = applyTheme('baski');
  links[1].emit('error');
  links.at(-1).emit('error');
  assert.deepEqual([await first, await second], ['kobalt', null], 'the last answer counts');
  assert.equal('theme' in document.documentElement.dataset, false);
  assert.deepEqual([links.length, events.at(-1).detail], [0, { theme: null }]);
  const shown = applyTheme('pist');
  links[0].emit('load');
  await shown;
  const failed = applyTheme('fosfor');
  links[1].emit('error');
  assert.equal(await failed, 'pist');
  assert.equal(document.documentElement.dataset.theme, 'pist');
});

test('the gallery offers Nil and what the server has installed, in its order and words', async t => {
  const before = globalThis.fetch;
  t.after(() => { globalThis.fetch = before; });
  const calls = [], list = createThemeList();
  const answer = (body, status = 200) => { globalThis.fetch = async url => { calls.push(url); return new Response(JSON.stringify(body), { status }); }; };
  assert.deepEqual([list.state, list.themes, list.name('kobalt')], ['loading', [NIL], 'kobalt'], 'before the answer');
  answer({ detail: 'down' }, 503);
  await list.refresh();
  assert.deepEqual([list.state, list.themes], ['failed', [NIL]]);
  answer({ themes: 3 });
  await list.refresh();
  assert.equal(list.state, 'failed', 'an answer of another shape is no list');
  answer(JSON.parse(installedThemes.themeAnswer('/api/themes').body));
  await list.refresh();
  assert.deepEqual([list.state, list.themes.map(({ id }) => id)], ['ready', ['nil', ...SHEET_THEMES]]);
  assert.deepEqual([list.name('baski'), list.name('nil'), list.find('constructor'), list.name('constructor')], ['Baskı', 'Nil', undefined, 'constructor']);
  answer({ detail: 'down' }, 503);
  await list.refresh();
  assert.deepEqual([list.state, list.themes.length], ['failed', SHEET_THEMES.length + 1], 'the last known themes stay');
  const entry = { name: { tr: 'Gece', en: 'Night' }, style: { tr: 'Mor', en: 'Purple' }, swatches: ['#141420', '#b9a6f0', '#f0b8a6'] };
  answer({ themes: [{ id: 'constructor', ...entry }, { id: 'nil', ...entry }, { id: '__proto__', ...entry }] });
  await list.refresh();
  assert.deepEqual([list.themes.map(({ id }) => id), list.name('constructor')], [['nil', 'constructor'], 'Gece'], 'Nil is the page\'s own');
  assert.deepEqual(new Set(calls), new Set(['/api/themes']));
});

test('no entry of the list can stop the gallery: what has no id is left out, what is missing is made up for', async t => {
  const before = globalThis.fetch;
  t.after(() => { globalThis.fetch = before; });
  const list = createThemeList(), whole = { id: 'gece', name: { tr: 'Gece', en: 'Night' }, style: { tr: 'Mor', en: 'Purple' }, swatches: ['#141420', '#b9a6f0', '#f0b8a6'] };
  const read = async body => { globalThis.fetch = async () => Response.json(body); await list.refresh(); return [list.state, list.themes.slice(1)]; };
  const shown = { id: 'gece', name: 'Gece', style: 'Mor', swatches: whole.swatches };
  for (const [change, expected] of [
    [{}, shown], [{ name: undefined }, { ...shown, name: 'gece' }], [{ style: undefined }, { ...shown, style: '' }], [{ swatches: undefined }, { ...shown, swatches: [] }],
    [{ name: 7, style: ['x'], swatches: 'red' }, { ...shown, name: 'gece', style: '', swatches: [] }], [{ name: null, style: null, swatches: null }, { ...shown, name: 'gece', style: '', swatches: [] }],
    [{ name: { en: 'Night' }, style: { tr: 5 }, swatches: ['#141420', 3, null] }, { ...shown, name: 'gece', style: '', swatches: ['#141420'] }], [{ name: { tr: '  ' } }, { ...shown, name: 'gece' }],
  ]) assert.deepEqual(await read({ themes: [null, { ...whole, ...change }, 3, 'x', [], {}, { ...whole, id: 'Bad' }] }), ['ready', [expected]], JSON.stringify(change));
  for (const none of [null, [], {}, 3, 'x', { themes: null }, { themes: {} }, { themes: 'none' }, { themes: 5 }])
    assert.deepEqual(await read(none), ['failed', [{ ...shown, name: 'gece' }]], JSON.stringify(none));
});

test("each of the project's themes has its description, and its sheet the colour scheme the description says", () => {
  const { themes } = JSON.parse(installedThemes.themeAnswer('/api/themes').body);
  assert.deepEqual(themes.map(({ id }) => id), SHEET_THEMES);
  for (const { id, light, name, style, swatches } of themes) {
    for (const words of [name, style]) assert.ok(words.tr && words.en, id);
    for (const colour of swatches) assert.match(colour, /^#[0-9a-f]{6}$/, id);
    assert.match(sheetText(id), new RegExp(`color-scheme: ${light ? 'light' : 'dark'};`), id);
  }
});

test('every theme sets the same colour tokens, and only tokens base.css or the figure has', () => {
  const tokens = css => new Set([...css.matchAll(/^\s+(--[\w-]+):/gm)].map(match => match[1]));
  const base = tokens(read('frontend/src/styles/base.css').split('}')[0]), figure = [...FIGURE_TOKENS, ...OPTIONAL_FIGURE_TOKENS]; // Nil's are in atlas-inks.js.
  assert.deepEqual(figure.filter(name => base.has(name)), []);
  const themes = SHEET_THEMES.map(id => [id, tokens(sheetText(id).split('}')[0])]);
  const colours = [...themes.find(([id]) => id === 'alacakaranlik')[1]];
  for (const [id, own] of themes) {
    assert.deepEqual(colours.filter(name => !own.has(name)), [], `${id} leaves a colour to Nil`);
    assert.deepEqual([...own].filter(name => !base.has(name) && !figure.includes(name) && name !== '--bg-blend'), [], `${id} sets an unknown token`);
  }
});

test('the first-paint script writes the sheet of any stored id, and of nothing that is no id', t => {
  for (const id of [...IDS, 'nil']) {
    const { document, written } = environment(t, { items: { 'healthos.appearance': JSON.stringify({ logo: 'dial', theme: id }) } });
    runBoot();
    assert.equal(document.documentElement.dataset.theme, id);
    assert.deepEqual(written.map(plain), id === 'nil' ? [] : [`<link rel="stylesheet" id="theme-sheet" data-theme-sheet="${id}" href="${sheetAt(id)}">`]);
  }
  const strange = NOT_IDS.map(id => JSON.stringify({ theme: id }));
  for (const stored of [...strange, JSON.stringify({ logo: 'dial' }), '{broken', 'null', undefined]) {
    const { document, written } = environment(t, { items: stored === undefined ? {} : { 'healthos.appearance': stored } });
    assert.doesNotThrow(runBoot);
    assert.deepEqual([document.documentElement.dataset, written], [{}, []], stored);
  }
});

test('no two requests for a sheet have the same address, at the first paint or later: no copy of a browser can answer one', async t => {
  const seen = [];
  for (let load = 0; load < 50; load++) {
    const { links, written } = environment(t, { items: { 'healthos.appearance': JSON.stringify({ theme: 'kobalt' }) } });
    runBoot();
    seen.push(/href="([^"]+)"/.exec(written[0])[1]);
    for (const id of ['pist', 'kobalt', 'pist']) {
      const done = applyTheme(id);
      links.at(-1).emit('load');
      await done;
      seen.push(links.at(-1).href);
    }
  }
  assert.equal(new Set(seen).size, 200);
  for (const href of seen) assert.match(href, /^\/api\/themes\/(pist|kobalt)\.css\?0\.\d+(e-\d+)?$/);
});

test('the sheet of the first-paint script is the one in use: the page asks for it no second time', async t => {
  const { document, events, links } = environment(t);
  document.documentElement.dataset.theme = 'kobalt';
  document.head.append(Object.assign(document.createElement('link'), { id: 'theme-sheet', dataset: { themeSheet: 'kobalt' }, href: `${sheetAt('kobalt')}?0.5` }));
  assert.equal(await applyTheme('kobalt'), 'kobalt');
  assert.deepEqual([links.length, events.length], [1, 0]);
});

test('a theme that is gone from the server leaves the page with its sheet, and a sheet still on its way does not bring it back', async t => {
  const { document, events, links } = environment(t);
  const done = applyTheme('kobalt');
  links[0].emit('load');
  await done;
  const late = applyTheme('fosfor');
  dropTheme();
  links.at(-1).emit('load');
  await late;
  assert.deepEqual([links, 'theme' in document.documentElement.dataset, events.at(-1).detail], [[], false, { theme: null }]);
});

test('/?theme=nil leaves the stored theme out, for the first paint and for the page alike; no other value does', t => {
  const items = { 'healthos.appearance': JSON.stringify({ theme: 'kobalt' }) };
  for (const [search, skipped] of [['?theme=nil', true], ['?a=1&theme=nil', true], ['', false], ['?theme=fosfor', false], ['?theme=', false], ['?nil', false], ['?theme=nil&a=1', true], ['?theme=nile', false], ['?mytheme=nil', false]]) {
    const { document, written } = environment(t, { items, search });
    runBoot();
    assert.deepEqual([themeSkipped(), written.length, document.documentElement.dataset.theme], [skipped, skipped ? 0 : 1, skipped ? 'nil' : 'kobalt'], search);
  }
});

test('the first-paint script leaves the page alone when storage is blocked', t => {
  const { document } = environment(t, { blocked: true });
  assert.doesNotThrow(runBoot);
  assert.equal('theme' in document.documentElement.dataset, false);
});

/** The link of a theme once its sheet has arrived. */
const load = async (links, id, anew) => {
  const done = applyTheme(id, anew);
  links.at(-1).emit('load');
  assert.equal(await done, id);
  return links.at(-1);
};

test('the standing warnings are told what is in force: nothing, or a dark or a light theme', async t => {
  const { document, links } = environment(t), says = () => document.documentElement.dataset.notices;
  settleTheme();
  assert.equal(says(), 'default');
  await load(links, 'kobalt');
  assert.equal(says(), 'dark');
  holdTheme();
  await load(links, 'baski');
  assert.equal(says(), 'light');
  endHold(true);
  assert.equal(says(), 'dark', 'the held sheet is in force again');
  applyTheme('baski');
  assert.equal(says(), 'dark', 'a sheet still on its way is not in force');
  dropTheme();
  assert.equal(says(), 'default');
  // The first-paint script has written a link and nothing else yet.
  document.head.append(Object.assign(document.createElement('link'), { id: 'theme-sheet', dataset: { themeSheet: 'kobalt' }, sheet: null }));
  settleTheme();
  assert.equal(says(), 'dark', 'protected before the sheet is there');
});

test('during a step in the default look every sheet is off, also one that arrives then, and the theme is back afterwards', async t => {
  const { document, events, links } = environment(t), says = () => document.documentElement.dataset.notices;
  plainLook('plugins')();
  assert.deepEqual([says(), events.length], ['default', 0], 'without a theme there is nothing to tell');
  const kobalt = await load(links, 'kobalt'), manager = plainLook('plugins'), approval = plainLook('approval');
  assert.deepEqual([inForce(kobalt), says(), events.at(-1).detail.theme, document.documentElement.dataset.theme], [false, 'default', 'nil', 'kobalt']);
  holdTheme();
  const baski = await load(links, 'baski');
  assert.deepEqual([inForce(kobalt), inForce(baski), says(), events.at(-1).detail.theme], [false, false, 'default', 'nil']);
  manager();
  assert.equal(inForce(baski), false, 'another step is still open');
  approval();
  assert.deepEqual([inForce(baski), says(), events.at(-1).detail.theme], [true, 'light', 'baski']);
  endHold(true);
  assert.deepEqual([inForce(kobalt), links, says()], [true, [kobalt], 'dark']);
  plainLook('elsewhere');
  assert.equal(says(), 'dark', 'only the listed steps switch');
});

test('a step with an element counts only while nothing around it is hidden, as soon as the page is told', async t => {
  const { events, links } = environment(t), kobalt = await load(links, 'kobalt'), told = events.length;
  let hidden = false;
  const question = { closest: selector => (selector === '[hidden]' && hidden ? {} : null) };
  const end = plainLook('approval', question);
  assert.equal(inForce(kobalt), false);
  settleLook();
  assert.equal(events.length, told + 1, 'nothing changed, so nothing is told');
  hidden = true;
  settleLook();
  assert.equal(inForce(kobalt), true, 'the chat is closed');
  settleLook(true);
  assert.equal(inForce(kobalt), false, 'about to be opened');
  settleLook();
  assert.equal(inForce(kobalt), true, 'still closed');
  const manager = plainLook('plugins');
  hidden = false;
  settleLook();
  manager();
  assert.equal(inForce(kobalt), false, 'opened again meanwhile');
  end();
  assert.equal(inForce(kobalt), true);
});

test('a first sheet that comes after the page has started is read when it is there, and stays off during a step', async t => {
  const start = () => {
    const env = environment(t), link = env.document.createElement('link');
    env.document.documentElement.dataset.theme = 'baski';
    env.document.head.append(Object.assign(link, { id: 'theme-sheet', dataset: { themeSheet: 'baski' }, sheet: null }));
    settleTheme();
    return { ...env, link, arrive() { link.sheet = { cssRules: [{}], media: { mediaText: link.media ?? '' } }; link.emit('load'); } };
  };
  const page = start();
  page.arrive();
  assert.deepEqual([inForce(page.link), page.document.documentElement.dataset.notices, page.events.map(event => event.detail.theme)], [true, 'light', ['baski']]);
  // The plugin manager is open before the sheet has come (WebKit).
  const step = start(), end = plainLook('plugins');
  assert.equal(step.link.media, 'not all', 'it arrives switched off');
  step.arrive();
  assert.deepEqual([inForce(step.link), step.document.documentElement.dataset.notices], [false, 'default']);
  end();
  assert.deepEqual([inForce(step.link), step.document.documentElement.dataset.notices, step.events.at(-1).detail.theme], [true, 'light', 'baski']);
});

test('another version of the theme on the page is fetched and takes the place of the old one; if it fails the old one stays', async t => {
  const { document, events, links } = environment(t), old = await load(links, 'kobalt');
  const next = await load(links, 'kobalt', true);
  assert.notEqual(next, old);
  assert.deepEqual([links, next.id, events.map(event => event.detail.theme)], [[next], 'theme-sheet', ['kobalt', 'kobalt']]);
  const failed = applyTheme('kobalt', true);
  links.at(-1).emit('error');
  await failed;
  assert.deepEqual([links, document.documentElement.dataset.theme], [[next], 'kobalt']);
});

test('a held theme keeps its sheet in the page and returns without a request', async t => {
  const { document, events, links } = environment(t);
  const stored = applyTheme('kobalt');
  links[0].emit('load');
  await stored;
  const [kobalt] = links;
  holdTheme();
  const tried = applyTheme('fosfor');
  links[1].emit('load');
  assert.equal(await tried, 'fosfor');
  assert.deepEqual(links.map(link => [plain(link.href), link.id, inForce(link)]), [[sheetAt('kobalt'), '', false], [sheetAt('fosfor'), 'theme-sheet', true]]);
  const late = applyTheme('baski'); // Still on its way when the hold ends.
  endHold(true);
  assert.equal(document.documentElement.dataset.theme, 'kobalt');
  links.at(-1).emit('load');
  await late;
  assert.deepEqual([links, kobalt.id, inForce(kobalt), document.documentElement.dataset.theme], [[kobalt], 'theme-sheet', true, 'kobalt']);
  assert.deepEqual(events.map(event => event.detail.theme), ['kobalt', 'fosfor', 'kobalt']);
  // Stepping onto the held theme needs no request either; ending the hold without `back` drops it.
  holdTheme();
  await applyTheme('nil');
  assert.equal(await applyTheme('kobalt'), 'kobalt');
  assert.deepEqual(links, [kobalt]);
  await applyTheme('nil');
  endHold(false);
  assert.deepEqual([links, document.documentElement.dataset.theme], [[], 'nil']);
});

test('a missing server selection drops an unrelated cached look without forgetting the selection', async t => {
  const { document, links } = environment(t);
  await load(links, 'kobalt');
  const state = { saved: { theme: 'baski' } };
  const choice = setupThemeChoice({ state });
  choice.show();
  assert.equal(links.at(-1).dataset.themeSheet, 'baski');
  links.at(-1).emit('error');
  await Promise.resolve();
  assert.equal(document.documentElement.dataset.theme, undefined);
  assert.equal(links.length, 0);
  assert.equal(state.saved.theme, 'baski');
  choice.show();
  links.at(-1).emit('load');
  assert.equal(document.documentElement.dataset.theme, 'baski');
});

test('completed, failed and superseded stylesheets release both request listeners', async t => {
  const { links } = environment(t);
  const old = await load(links, 'kobalt');
  const late = applyTheme('pist'), stale = links.at(-1);
  const current = await load(links, 'baski');
  stale.emit('load');
  await late;
  const failure = applyTheme('kobalt'), refused = links.at(-1);
  refused.emit('error');
  await failure;
  assert.deepEqual(links, [current]);
  for (const link of [old, stale, current, refused]) assert.deepEqual(Object.keys(link.listeners), []);
});

test('a saved sheet update started before a trial is retried when the trial ends', async t => {
  const { links, document } = environment(t);
  const old = await load(links, 'baski');
  const update = applySavedTheme('baski', true), late = links.at(-1);
  holdTheme();
  const tried = await load(links, 'pist');
  late.emit('load');
  await update;
  const during = document.documentElement.dataset.theme;
  endHold(true);
  assert.equal(during, 'pist');
  assert.ok(!links.includes(tried) && inForce(old));
  const resumed = applySavedTheme('baski'), replacement = links.at(-1);
  assert.notEqual(replacement, old, 'the old sheet still needs the update');
  assert.equal(inForce(old), true, 'the previous look remains usable until the new sheet loads');
  replacement.emit('load');
  await resumed;
  assert.deepEqual(links, [replacement]);
  assert.ok(inForce(replacement));
  const unchanged = applySavedTheme('baski');
  assert.equal(links.length, 1, 'a successful update is not fetched again');
  await unchanged;
});
