import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';

const hooks = registerHooks({
  load: (url, context, next) => url.endsWith('.css') ? { format: 'module', source: '', shortCircuit: true } : next(url, context),
});
const { themesPage } = await import('../../frontend/src/plugins/themes.js');
hooks.deregister();

class Element {
  children = [];
  style = { setProperty: (name, value) => { this.style[name] = value; } };
  constructor(tag, text = '') { this.tag = tag; this.textContent = text; }
  append(...nodes) { this.children.push(...nodes); }
  setAttribute(name, value) { this[name] = value; }
  get lastElementChild() { return this.children.at(-1); }
  replaceChildren(...nodes) { this.children = nodes; }
  get tree() { return [this, ...this.children.flatMap(node => node.tree)]; }
  querySelector(tag) { return this.tree.find(node => node.tag === tag); }
  focus() {}
}

function packageInfo(title, version, color, digest) {
  const name = { tr: title, en: title };
  return { id: 'shore', name, version, style: name, swatches: [color], changes: name, sha256: digest.repeat(64) };
}
const local = packageInfo('Lagoon', '1.0.0', '#123456', 'a');

/** @param installed the inventory's answer; null when it cannot be read */
async function store(t, offer, lang = 'en', installed = [local]) {
  const messages = [], requests = [];
  globalThis.document = Object.assign(new EventTarget(), {
    createElement: tag => new Element(tag), documentElement: { dataset: {} },
  });
  const panel = new Element('section');
  t.mock.method(globalThis, 'fetch', async (url, { method, body }) => {
    if (url === '/api/themes') return installed ? Response.json({ themes: installed }) : Response.json({ detail: 'x' }, { status: 503 });
    if (url === '/api/themes/store') return Response.json({ themes: [{
      ...offer, installed_version: local.version, update: offer.version !== local.version, problem: null,
    }] });
    requests.push([method, url, body && JSON.parse(body)]);
    return Response.json(offer);
  });
  await themesPage({
    lang, panel, signal: new AbortController().signal,
    button: (label, run) => Object.assign(new Element('button', label), { run }),
    message: words => messages.push(words),
  });
  const card = panel.querySelector('section');
  const control = label => card.tree.find(node => node.tag === 'button' && node.textContent === label);
  return { panel, card, control, requests, messages, lines: () => card.tree.map(node => node.textContent) };
}

test('same id and version with different contents identifies the installed package before removal', async t => {
  const offer = packageInfo('Sea', '1.0.0', '#ffffff', 'b');
  const { card, control, messages, lines, requests } = await store(t, offer);
  assert.equal(card.querySelector('strong').textContent, 'Lagoon');
  assert.equal(card.querySelector('span').style['--ink-0'], '#123456');
  assert.ok(lines().some(line => line.includes('Sea') && line.includes('different')));
  assert.equal(control('Remove')['aria-label'], 'Remove: Lagoon');
  control('Remove').run();
  assert.equal(control('Remove theme')['aria-label'], 'Remove theme: Lagoon');
  await control('Remove theme').run();
  assert.equal(messages.at(-1), 'Lagoon removed.');
  assert.equal(card.querySelector('strong').textContent, 'Sea');
  assert.equal(card.querySelector('span').style['--ink-0'], '#ffffff');
  await control('Install').run();
  assert.deepEqual(requests, [['DELETE', '/api/themes/shore', undefined], ['PUT', '/api/themes/shore', { sha256: offer.sha256 }]]);
  assert.equal(control('Remove')['aria-label'], 'Remove: Sea');
});

test('removing an older version immediately offers installation and the available version', async t => {
  const { control, lines } = await store(t, packageInfo('Lagoon', '1.1.0', '#111111', 'b'), 'tr');
  assert.ok(control('Güncelle'));
  control('Kaldır').run();
  await control('Temayı kaldır').run();
  assert.ok(control('Kur'));
  assert.ok(!control('Güncelle'));
  assert.ok(lines().includes('Sürüm 1.1.0'));
});

test('matching package needs no difference warning, conflicting inventory requires a refresh', async t => {
  const { lines, control } = await store(t, local);
  assert.ok(control('Remove'));
  assert.equal(lines().some(line => line.includes('different')), false);
  const stale = await store(t, local, 'tr', []);
  assert.ok(!stale.control('Kaldır'));
  assert.ok(stale.lines().some(line => line.includes('yeniden') || line.includes('Yeniden')));
});

test('an inventory that cannot be read says so and leaves every listed theme manageable', async t => {
  const { panel, control, lines, messages, requests } = await store(t, packageInfo('Lagoon', '1.1.0', '#111111', 'b'), 'en', null);
  assert.equal(panel.tree.filter(node => node.className === 'plugin-warning').length, 1, 'the failed read is named');
  assert.ok(lines().includes('Installed · 1.0.0 → 1.1.0'));
  assert.ok(!lines().some(line => line.includes('has changed')), 'nothing is known to have changed');
  assert.ok(control('Update'));
  control('Remove').run();
  await control('Remove theme').run();
  assert.deepEqual([messages.at(-1), requests], ['Lagoon removed.', [['DELETE', '/api/themes/shore', undefined]]]);
  assert.ok(control('Install'), 'removed, it can be installed again');
});
