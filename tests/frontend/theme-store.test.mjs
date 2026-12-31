import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import installedThemes from '../../frontend/preview/installed-themes.cjs';
import { setupThemeChoice } from '../../frontend/src/theme-choice.js';
import { SHEET_THEMES } from './theme-fixture.mjs';

const hooks = registerHooks({
  load: (url, context, next) => (url.endsWith('/styles/theme-store.css') ? { format: 'module', source: '', shortCircuit: true } : next(url, context)),
});
const { setupThemeStore } = await import('../../frontend/src/theme-store.js');
hooks.deregister();

// Kobalt is not installed. It would stand between two others: stepping has to pass over it too.
const INSTALLED = JSON.parse(installedThemes.themeAnswer('/api/themes').body).themes.filter(({ id }) => id !== 'kobalt');
const OFFERED = ['nil', ...SHEET_THEMES.filter(id => id !== 'kobalt')];
/** The line above the cards when nothing is wrong: the way to the store, whatever is installed. */
const MORE = ['Başka temaları eklenti mağazasından kurabilirsin.', true];
/** A theme whose id a plain object would answer for. */
const CONSTRUCTOR = { ...INSTALLED[0], id: 'constructor', name: { tr: 'Gece', en: 'Night' } };

/** The store in a page whose stored theme is `stored` and whose server answers the list with `answer`. */
function setup(t, { stored, shared, shown = stored, search = '', answer = () => Response.json({ themes: INSTALLED }) }) {
  const saved = ['document', 'window', 'location', 'history', 'getComputedStyle', 'fetch'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
  t.after(() => saved.forEach(([key, descriptor]) => {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor); else delete globalThis[key];
  }));
  /** An element as far as the store needs one. */
  function element() {
    const attributes = new Map(), listeners = new Map();
    const node = {
      children: [], dataset: {}, className: '', textContent: '', style: { setProperty() {} }, classList: { toggle() {} }, isConnected: true,
      append(...nodes) { node.children.push(...nodes); },
      prepend(...nodes) { node.children.unshift(...nodes); },
      replaceChildren(...nodes) {
        if (node.children.includes(document.activeElement)) document.activeElement = null;
        node.children = nodes;
      },
      remove() {}, contains: () => false, closest: () => null, getClientRects: () => [{}], focus() { document.activeElement = node; },
      setAttribute: (name, value) => { attributes.set(name, value); },
      getAttribute: name => attributes.get(name) ?? null,
      removeAttribute: name => { attributes.delete(name); },
      addEventListener: (type, listener) => { listeners.set(type, listener); },
      removeEventListener: (type, listener) => { if (listeners.get(type) === listener) listeners.delete(type); },
      emit: type => listeners.get(type)?.(), click: () => listeners.get('click')(),
      /** Every descendant with this class. */
      all(name) { return node.children.flatMap(child => (typeof child === 'string' ? [] : [...(child.className.split(' ').includes(name) ? [child] : []), ...child.all(name)])); },
    };
    return node;
  }
  const document = Object.assign(new EventTarget(), { activeElement: null });
  const location = new URL('https://example.invalid/' + search);
  const history = { replaceState: (state, title, url) => { location.href = url.href; } };
  const links = [], fetched = [];
  const topbar = element(), actions = element(), body = element(), opened = [];
  Object.assign(document, {
    documentElement: { dataset: shown ? { theme: shown } : {} }, body: element(), createElement: element,
    getElementById: id => links.find(link => link.id === id), querySelectorAll: () => links,
    head: { append(link) {
      links.push(link);
      fetched.push(link.dataset.themeSheet);
      link.remove = () => links.splice(links.indexOf(link), 1);
      queueMicrotask(() => { link.sheet = { cssRules: [{}], media: {} }; link.emit('load'); });
    } },
    querySelector: selector => (selector === '.topbar' ? topbar : null),
  });
  for (const [key, value] of Object.entries({ document, window: { addEventListener() {} }, location, history, fetch: async () => answer(),
    getComputedStyle: () => ({ visibility: 'visible', getPropertyValue: () => '' }) })) Object.defineProperty(globalThis, key, { value, configurable: true });
  const dialog = { open: false, close() { dialog.open = false; }, querySelector: selector => ({ '.dialog-actions': actions, '.appearance-body': body })[selector] };
  const modal = { open(options) { dialog.open = true; opened.push(options); options.initial.focus(); } };
  const state = { saved: { theme: stored } };
  const store = shared ? setupThemeChoice({
    dialog, modal, state, store: shared, synced: async () => {}, notice() {}, clearNotice() {},
    adopt(selection) { const changed = selection.theme !== state.saved.theme; state.saved = selection; if (changed) store.show(); },
  }) : setupThemeStore({ dialog, modal, saved: () => stored, wanted: () => stored, save: async () => 'saved', clearNotice() {} });
  return {
    store, opened, topbar, fetched, status: () => actions.all('appearance-status')[0].textContent, page: document.documentElement.dataset, focused: () => document.activeElement?.dataset.themeId,
    cards: () => body.all('theme-card'), ids: () => body.all('theme-card').map(card => card.dataset.themeId),
    marked: () => body.all('theme-card').filter(card => card.getAttribute('aria-current')).map(card => card.dataset.themeId),
    hint: () => body.all('appearance-hint')[0].textContent,
    /** The line above the cards, and whether it leads to the store. */
    note: () => { const { children, hidden } = body.all('appearance-hint')[1]; return hidden ? null : [children[0].textContent, children.at(-1).href === '#/system/plugins/themes']; },
  };
}
const later = () => new Promise(resolve => setImmediate(resolve));

test('a stored theme that is not installed: the page is Nil, the gallery names it and leads to the store', async t => {
  const { store, opened, cards, ids, marked, hint, note } = setup(t, { stored: 'kobalt', shown: null });
  await store.open({});
  assert.deepEqual([ids(), marked()], [OFFERED, ['nil']]);
  assert.match(hint(), /Nil.*“kobalt” bu sunucuda kurulu değil/);
  assert.deepEqual(note(), ['Temayı eklenti mağazasından kurabilirsin.', true]);
  assert.equal(opened[0].initial, cards()[0], 'the card of the theme on the page gets the focus');
});

test('an installed theme that is stored is marked; the line above the cards is empty', async t => {
  const { store, marked, hint, note } = setup(t, { stored: 'baski' });
  await store.open({});
  assert.deepEqual([marked(), note()], [['baski'], MORE]);
  assert.match(hint(), /^Etkin tema: Baskı\./);
});

test('an installed theme whose sheet did not load is not called missing', async t => {
  const { store, hint, note } = setup(t, { stored: 'baski', shown: null });
  await store.open({});
  assert.match(hint(), /Kayıtlı tema Baskı şu an yüklenemiyor/);
  assert.deepEqual(note(), MORE);
});

test('an id that a plain object answers for is a theme like any other', async t => {
  const missing = setup(t, { stored: 'constructor', shown: null });
  await missing.store.open({});
  assert.match(missing.hint(), /“constructor” bu sunucuda kurulu değil/);
  const there = setup(t, { stored: 'constructor', answer: () => Response.json({ themes: [CONSTRUCTOR] }) });
  await there.store.open({});
  assert.deepEqual([there.ids(), there.marked()], [['nil', 'constructor'], ['constructor']]);
  assert.match(there.hint(), /^Etkin tema: Gece\./);
});

test('without the list Nil is offered and the gallery says why; the next opening asks again', async t => {
  let up = false;
  const { store, ids, note } = setup(t, { stored: 'nil', answer: () => (up ? Response.json({ themes: [] }) : Response.json({ detail: 'x' }, { status: 503 })) });
  await store.open({});
  assert.deepEqual([ids(), note()], [['nil'], ['Kurulu temalar alınamadı. Bağlantını kontrol edip bu pencereyi yeniden aç.', true]]);
  up = true;
  await store.open({});
  assert.deepEqual([ids(), note()], [['nil'], MORE], 'nothing installed: the store has more');
});

test('a slow list: the gallery opens with Nil, and the theme on the page takes the focus over once it is there', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let arrive;
  const list = new Promise(resolve => { arrive = () => resolve(Response.json({ themes: INSTALLED })); });
  const { store, opened, ids, focused, note } = setup(t, { stored: 'pist', answer: () => list });
  const open = store.open({});
  await later();
  assert.equal(opened.length, 0);
  t.mock.timers.tick(250);
  await later();
  assert.deepEqual([opened.length, ids(), focused(), note()], [1, ['nil'], 'nil', ['Kurulu temalar alınıyor…', true]]);
  arrive();
  await open;
  assert.deepEqual([ids(), focused(), note()], [OFFERED, 'pist', MORE]);
});

test('on /?theme=nil the gallery says that the stored theme is only left out', async t => {
  const { store, marked, hint } = setup(t, { stored: 'pist', shown: 'nil', search: '?theme=nil' });
  await store.open({});
  assert.deepEqual(marked(), ['nil']);
  assert.match(hint(), /\?theme=nil.*Kayıtlı tema Pist değişmedi/);
});

test('the try bar steps over the installed themes, in both directions and round the end', async t => {
  const { store, topbar, cards, page } = setup(t, { stored: 'nil' });
  await store.open({});
  cards().find(card => card.dataset.themeId === 'alacakaranlik').click();
  await later();
  const [next, previous] = ['theme-next', 'theme-previous'].map(name => topbar.all(name)[0]);
  const walk = async button => {
    const seen = [];
    for (let i = 0; i < OFFERED.length; i++) { button.click(); await later(); seen.push(page.theme); }
    return seen;
  };
  const start = OFFERED.indexOf('alacakaranlik'), others = [...OFFERED.slice(start + 1), ...OFFERED.slice(0, start)];
  assert.deepEqual(await walk(next), [...others, 'alacakaranlik']);
  assert.deepEqual(await walk(previous), [...others.toReversed(), 'alacakaranlik']);
  topbar.all('theme-back')[0].click();
  await later();
});

test('reset writes Nil even when the page remembers Nil and the server has since changed', async t => {
  let remote = 'pist';
  const shared = { async saveTheme(mine, id) { remote = id; return { theme: remote }; } };
  const { store, status } = setup(t, { stored: 'nil', shared });
  await store.open({ currentTarget: {} });
  await later();
  await store.reset();
  assert.equal(remote, 'nil');
  assert.match(status(), /varsayılana döndü/);
  shared.saveTheme = async () => { throw Error('offline'); };
  await store.reset();
  assert.match(status(), /Tema kaydedilemedi/);
});

test('a late update of the stored sheet waits until a different trial closes', async t => {
  const shared = { sync: async () => ({ theme: 'baski' }) };
  const { store, cards, topbar, page, fetched } = setup(t, { stored: 'baski', shared });
  store.show();
  await store.open({ currentTarget: {} });
  await later();
  cards().find(card => card.dataset.themeId === 'pist').click();
  await later();
  document.dispatchEvent(new CustomEvent('healthos:themes', { detail: 'baski' }));
  await later();
  const during = page.theme;
  topbar.all('theme-back')[0].click();
  await later();
  assert.equal(during, 'pist');
  assert.equal(page.theme, 'baski');
  assert.deepEqual(fetched, ['baski', 'pist', 'baski']);
});

test('a stopped save verified on the recovery URL activates the confirmed theme without reloading', async t => {
  const reply = Promise.withResolvers();
  let signal;
  const shared = { saveTheme(mine, id, cancel, open) {
    signal = cancel;
    open(true);
    return reply.promise;
  } };
  const { store, cards, topbar, page, status } = setup(t, { stored: 'baski', shown: 'nil', shared, search: '?theme=nil&keep=1' });
  await store.open({ currentTarget: {} });
  await later();
  cards().find(card => card.dataset.themeId === 'pist').click();
  await later();
  const waiting = topbar.all('theme-apply')[0].click();
  await later();
  topbar.all('theme-back')[0].click();
  assert.equal(signal.aborted, true);
  assert.equal(page.theme, 'nil');
  reply.resolve({ theme: 'pist' });
  await waiting;
  await later();
  assert.equal(location.search, '?keep=1');
  assert.match(status(), /Pist teması yine de kaydedilmiş/);
  assert.equal(page.theme, 'pist');
});
