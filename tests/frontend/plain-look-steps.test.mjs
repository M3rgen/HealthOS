// A theme may paint a question in the colour of its ground, so the steps where the user agrees to something show
// the default look (src/plain-look.js). That list is kept by hand. A question worth protecting ends in something:
// a write to the server, or a visit the server acts on. So every script that can send one is listed here, whatever
// its words are, either as part of a protected step or with the reason why it keeps the theme. With it stand the
// scripts that use such a script, and those whose texts ask or agree. Each entry also says how many sends and how
// many controls the script has (plain-look-survey.mjs), so that a new one in a listed script needs a decision too.
//
// Not found: a question whose answer sends nothing where it is asked and says so in no word the survey knows. That
// is a callback or an event handed to a script that is listed already, a change by GET, one kept in this browser, or
// a question that takes the place of another, control for control, in a listed script.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { places, survey } from './plain-look-survey.mjs';

const SRC = new URL('../../frontend/src/', import.meta.url);

/** Shown in the default look, by step. script: [sends, controls] */
const PROTECTED = {
  approval: { 'chat-confirmations.js': [1, 2] },
  login: { 'api.js': [1, 0] },
  // The whole plugin manager, which only plugins/shell.js puts on the page.
  plugins: {
    'plugins/installed.js': [5, 13], 'plugins/read-source.js': [5, 9], 'plugins/registry.js': [6, 7], 'plugins/settings.js': [6, 10],
    'plugins/theme-calls.js': [6, 0], 'plugins/themes.js': [0, 3],
  },
};
/** Keep the theme, and why that is accepted. script: [sends, controls, reason] */
const EXCEPTIONS = {
  'appearance-store.js': [1, 0, 'stores the look; the page shows it at once and any other can be chosen'],
  'appearance.js': [0, 6, 'the look, by appearance-store.js; an uploaded picture that is removed is a copy in this browser'],
  'apple-import.js': [1, 5, "takes the user's own export into their own server; nothing leaves it"],
  'chat-connection.js': [2, 0, "carries what is typed to Umay; that it goes to OpenAI stands beside it in colours of its own"],
  'chat-messages.js': [0, 2, 'places the question of chat-confirmations.js, which is protected'],
  'chat.js': [2, 8, 'sends what the user typed, or stops the answer; see chat-connection.js'],
  'context-journal.js': [1, 11, "changes or deletes a note of the user's own journal; deleting takes a second press of the same button"],
  'display-preferences.js': [1, 0, 'stores the time zone and whether the figure moves'],
  'display-settings.js': [0, 2, 'the two controls of display-preferences.js'],
  'main.js': [0, 4, 'puts the parts of the page together; each part that sends has its own entry'],
  'measurement-flags.js': [1, 2, 'leaves a measurement out or takes it in again; the record stays'],
  'measurement-list.js': [0, 0, 'shows the button of measurement-flags.js'],
  'measurements.js': [1, 7, 'adds a measurement the user typed'],
  'metric-history-content.js': [0, 7, 'shows the choice of sleep-sessions.js'],
  'page-states.js': [2, 1, "a link to Google, whose own page asks for the consent"],
  'plan-shopping.js': [1, 3, "asks in the browser's own window, which no stylesheet reaches; clears check marks"],
  'plan.js': [1, 2, "stores check marks and the start of the user's plan"],
  'plugins/api.js': [8, 0, 'carries the calls of the manager and of plugins; asks nothing itself'],
  'plugins/host.js': [1, 0, "carries a plugin's own calls; its page keeps the theme, as THEMES.md says"],
  'plugins/shell.js': [0, 2, 'puts the manager on the page, in the default look, and chooses between plugin cards'],
  'plugins/slots.js': [0, 0, "gives a plugin its place on the page; see plugins/host.js"],
  'profile-sex-store.js': [1, 0, "stores the profile's sex, which can be changed back"],
  'profile-sex.js': [0, 1, 'the menu of profile-sex-store.js'],
  'sample-data.js': [6, 5, 'loads or removes invented sample rows, never records of the user'],
  'sleep-sessions.js': [1, 5, 'chooses which sleep counts as the main one; can be chosen again'],
  'sync-action.js': [1, 1, 'fetches new data from the sources that are already connected'],
  'system-page.js': [0, 0, 'opens the panel of apple-import.js'],
  'theme-store.js': [0, 13, 'tries, applies and resets the look; the page says what came of it'],
  'workouts.js': [1, 7, 'adds a workout the user typed'],
};
/** Scripts whose methods and addresses come from their callers, where each is counted: using them alone says nothing. */
const CARRIERS = ['api.js', 'plugins/api.js'];
/** What index.html has of its own, in its order, and what each is. */
const PAGE = [
  ['a /', 'the page itself'],
  ['button #sample-remove', 'see sample-data.js'],
  ['a /api/dashboard/export.csv?days=7', 'saves a file of the table on this device'],
  ['a /auth/google/start', "leads to Google's own page, and the consent is given there"],
  ['form /logout', 'ends the session; nothing is lost and the login page has the default look'],
  ['form #apple-import-form', 'see apple-import.js'],
  ['form #workout-form', 'see workouts.js'],
  ['dialog #measurement-dialog', 'see measurements.js'],
  ['form #measurement-form', 'see measurements.js'],
  ['form #assistant-form', 'see chat.js'],
  ['dialog #appearance-dialog', 'see appearance.js and theme-store.js'],
  ['button [data-remove]', 'an uploaded logo; see appearance.js'],
  ['button [data-remove]', 'an uploaded portrait'],
  ['button [data-remove]', 'an uploaded background'],
  ['button #appearance-reset', 'see theme-store.js'],
  ['dialog #metric-history-dialog', 'shows data; for its one choice see sleep-sessions.js'],
  ['dialog #webhook-status-dialog', 'shows a state'],
  ['dialog #devices-dialog', 'shows data'],
  ['dialog #coverage-dialog', 'shows data'],
  ['form #coverage-form', 'chooses what that dialog shows'],
];

/** The page as it is: each script by its path below src/, and index.html. Dictionaries hold words, not steps. */
function today() {
  const names = readdirSync(SRC, { recursive: true }).map(name => String(name).replaceAll('\\', '/'))
    .filter(name => name.endsWith('.js') && !name.startsWith('i18n/') && name !== 'plugins/strings.js').sort();
  return { scripts: new Map(names.map(name => [name, readFileSync(new URL(name, SRC), 'utf8')])), html: readFileSync(new URL('../index.html', SRC), 'utf8') };
}
const surveys = new Map(); // By source: the cases below change one script each.
const surveyed = (name, source) => surveys.get(name + source) ?? surveys.set(name + source, survey(name, source)).get(name + source);

/** What needs a decision. @param {{scripts: Map<string, string>, html: string}} page @returns {string[]} */
function undecided({ scripts, html }) {
  const all = new Map([...scripts].map(([name, source]) => [name, surveyed(name, source)])), problems = [];
  const listed = new Map([...Object.values(PROTECTED).flatMap(Object.entries), ...Object.entries(EXCEPTIONS)]);
  const sending = new Set([...all].filter(([name, { sends }]) => sends && !CARRIERS.includes(name)).map(([name]) => name));
  for (const [name, { sends, controls, agrees, imports }] of all) {
    const uses = [...imports].filter(path => sending.has(path)), entry = listed.get(name);
    if (!sends && !agrees && !uses.length) { if (entry) problems.push(`${name}: listed, but it sends and asks nothing any more`); continue; }
    if (!entry) problems.push(`${name}: ${[sends && `sends ${sends} time(s)`, uses.length && `uses ${uses.join(', ')}`, agrees && 'has words that ask or agree'].filter(Boolean).join('; ')}`);
    else if (entry[0] !== sends || entry[1] !== controls) problems.push(`${name}: [${sends}, ${controls}] sends and controls, [${entry[0]}, ${entry[1]}] decided`);
  }
  for (const name of listed.keys()) if (!all.has(name)) problems.push(`${name}: listed, but gone`);
  const found = places(html), known = PAGE.map(([place]) => place);
  if (found.join('\n') !== known.join('\n')) {
    const extra = [...found], gone = known.filter(place => { const at = extra.indexOf(place); if (at >= 0) extra.splice(at, 1); return at < 0; });
    problems.push(`index.html: new: ${extra.join(', ') || 'none'}; gone: ${gone.join(', ') || 'none'}`);
  }
  // The manager's parts are reached through the manager alone, so all of it is in the default look.
  const manager = ['plugins/registry.js', ...Object.keys(PROTECTED.plugins)], inside = new Set(manager);
  for (const [name, { imports }] of all) for (const path of imports) {
    if (inside.has(path) && !inside.has(name) && !(name === 'plugins/shell.js' && path === 'plugins/registry.js')) problems.push(`${name}: reaches ${path} past the manager`);
  }
  return problems;
}

test('every script that can send something, and every place that asks, is protected or says why not', () => {
  assert.deepEqual(undecided(today()), [],
    'a step where the user agrees to something: add it to STEPS in src/plain-look.js and here to PROTECTED; anything else: to EXCEPTIONS or PAGE with the reason. Then set its two numbers');
  const names = [...Object.values(PROTECTED).flatMap(Object.keys), ...Object.keys(EXCEPTIONS)];
  assert.equal(new Set(names).size, names.length, 'on one list only');
  for (const [name, [, , reason]] of Object.entries(EXCEPTIONS)) assert.ok(reason?.length > 20, `${name} has a reason`);
});

test('the protected places are on screen only during their step', () => {
  const { scripts } = today(), steps = /const STEPS = \[([^\]]*)\]/.exec(scripts.get('plain-look.js'))[1];
  assert.deepEqual([...steps.matchAll(/'([^']+)'/g)].map(([, step]) => step).sort(), Object.keys(PROTECTED).sort(), "the page's own list");
  assert.match(scripts.get('chat-confirmations.js'), /const themed = plainLook\('approval', turn\);\s+turn\.append\(section\);/, 'the look before the question');
  // The one place that hides or shows the chat, and with it a waiting question.
  const hides = /assistant-dialog['"]\)\.hidden =|\bdialog\.hidden =/;
  assert.deepEqual([...scripts].filter(([, source]) => hides.test(source)).map(([name]) => name), ['chat.js']);
  assert.match(scripts.get('chat.js'), /settleLook\(open\);[^\n]*\s+dialog\.hidden = !open;\s+settleLook\(\);/, 'the look before the panel');
  assert.match(scripts.get('api.js'), /plainLook\('login'\);\s+location\.assign\(`\/login\?/);
  const shell = scripts.get('plugins/shell.js');
  assert.ok(shell.indexOf("plainLook('plugins')") > 0 && shell.indexOf("plainLook('plugins')") < shell.indexOf('mountPluginManager(this.workspace'), 'before the manager is there');
});

// New questions, each alone in the page as it is. The first 25 are those of an independent review, which an earlier
// form of this test missed for the most part.
const POST = "request('/api/share', { method: 'POST', body: '{}' })";
const HEAD = "import { request } from './api.js';\nimport { t } from './i18n/index.js';\n";
/** A script with a question and its button. */
const asking = (question, answer, act = POST) => `${HEAD}export function askShare(box) {
  const question = document.createElement('p'), button = document.createElement('button');
  question.textContent = ${question};
  button.textContent = ${answer};
  button.addEventListener('click', () => ${act});
  box.append(question, button);
}
`;
const script = (name, source) => ({ scripts }) => { scripts.set(name, source); };
const added = (name, source) => ({ scripts }) => { scripts.set(name, scripts.get(name) + source); };
const markup = bit => page => { page.html = page.html.replace('</body>', `${bit}</body>`); };
const both = (...changes) => page => changes.forEach(change => change(page));
const dialog = id => both(markup(`<dialog id="share-dialog"><p>Tüm veriler paylaşılsın mı?</p><button id="${id}" type="button">Evet</button></dialog>`),
  script('share.js', `import { request } from './api.js';\nimport { $ } from './dom.js';\n$('${id}').addEventListener('click', () => ${POST});\n`));
const managed = label => script('plugins/share-page.js', `import { t } from './strings.js';\nconst text = (page, key) => key;\nexport const sharePage = page => page.panel.append(page.button(${label}, () => page.api.request(['share'], { method: 'POST' })));\n`);
const appended = "\nexport function askShare(box) { const b = document.createElement('button'); b.textContent = t.share.approve; b.onclick = () => request('/api/share', { method: 'DELETE' }); box.append(b); }\n";
const REVIEW = {
  't.share.approve': script('share.js', asking('t.share.question', 't.share.approve')),
  't.share.confirmShare': script('share.js', asking('t.share.question', 't.share.confirmShare')),
  't.share.allow': script('share.js', asking('t.share.question', 't.share.allow')),
  't.share.accept': script('share.js', asking('t.share.question', 't.share.accept')),
  't.share.yes': script('share.js', asking('t.share.question', 't.share.yes')),
  't.share.start': script('share.js', asking('t.share.question', 't.share.start')),
  'words written in place': script('share.js', asking("'Paylaşılsın mı?'", "'Onayla'")),
  'a text taken out of the dictionary': script('share.js', asking('t.share.question', 'approve').replace('export function', 'const { approve } = t.share;\nexport function')),
  "t.share['approve']": script('share.js', asking('t.share.question', "t.share['approve']")),
  'a dialog, share-confirm': dialog('share-confirm'), 'a dialog, share-yes': dialog('share-yes'), 'a dialog, share-allow': dialog('share-allow'), 'a dialog, share-submit': dialog('share-submit'),
  'a plain form': markup('<form action="/api/share" method="post"><p>Paylaşılsın mı?</p><button>Evet</button></form>'),
  "the manager, t(page.lang, 'share')": managed("t(page.lang, 'share')"), "the manager, t(page.lang, 'approveShare')": managed("t(page.lang, 'approveShare')"),
  "the manager, text(page, 'confirmShare')": managed("text(page, 'confirmShare')"),
  "'DELETE'": script('share.js', asking('t.share.question', 't.share.yes', "request('/api/share', { method: 'DELETE' })")),
  '"DELETE"': script('share.js', asking('t.share.question', 't.share.yes', 'request("/api/share", { method: "DELETE" })')),
  ...Object.fromEntries(['theme-store.js', 'sample-data.js', 'sources.js', 'page-states.js', 'context-journal.js'].map(name => [`in ${name}`, added(name, appended)])),
  'a second approval beside the first': added('chat-confirmations.js', "\nexport function askShare(box) { const b = document.createElement('button'); b.textContent = t.umay.approve; box.append(b); }\n"),
};
const MORE = {
  'a method in small letters, in back quotes': script('share.js', asking('question', 'go', 'fetch(`/api/share`, { method: `post` })')),
  'a method from a variable': script('share.js', asking('question', 'go', "request('/api/share', { method: verb })")),
  'sendBeacon': script('share.js', asking('question', 'go', "navigator.sendBeacon('/api/share', '{}')")),
  "the calls of a listed script, used from a new one": script('share.js', "import { createSyncedAppearanceStore } from './appearance-store.js';\nexport const share = box => { box.onclick = () => createSyncedAppearanceStore().setSelection({}); };\n"),
  "a listed script's own call, behind a button in markup": added('context-journal.js', "\nexport const ask = (box, journal) => { box.innerHTML = '<p>Paylaşılsın mı?</p><button>Evet</button>'; box.lastChild.onclick = () => journal.send('/share', {}); };\n"),
  'a link to another service': script('share.js', "export const link = box => { box.href = '/auth/fitbit/start'; };\n"),
  "the browser's own question before a local change": script('share.js', "export const drop = () => { if (window.confirm('Silinsin mi?')) localStorage.clear(); };\n"),
  'a form sent by a script': script('share.js', "export const go = form => form.requestSubmit();\n"),
};
/** What this test cannot see; the head of the file says what they have in common. */
const MISSED = {
  'an event that a listed script answers': script('share.js', "export const ask = (box, words) => { box.textContent = words.question; box.onclick = () => document.dispatchEvent(new Event('healthos:retry')); };\n"),
  'a callback from outside, without a telling word': script('share.js', "export const ask = (box, { start }) => { box.onclick = start; };\n"),
  'a change by GET': script('share.js', asking('question', 'go', "request('/api/share?all=1')")),
  'a switch kept in this browser': script('share.js', "export const on = box => { box.onclick = () => localStorage.setItem('healthos.share', '1'); };\n"),
};

test('a new question is found, however it is written', async t => {
  const notices = change => { const page = today(); change(page); return undecided(page).length > 0; };
  assert.equal(Object.keys(REVIEW).length, 25);
  for (const [name, change] of Object.entries({ ...REVIEW, ...MORE })) await t.test(name, () => assert.equal(notices(change), true));
  // Should one of these be found one day, move it up.
  for (const [name, change] of Object.entries(MISSED)) await t.test(`not found: ${name}`, () => assert.equal(notices(change), false));
});

test('a change that asks nothing needs no decision', () => {
  for (const change of [
    script('share.js', "import { request } from './api.js';\nexport const load = () => request('/api/dashboard');\n// method: 'DELETE'\n"),
    added('coverage.js', "\nexport const more = box => { const b = document.createElement('button'); b.onclick = () => box.remove(); };\n"),
    added('sources.js', "\nexport const note = 'POST office';\n"),
  ]) { const page = today(); change(page); assert.deepEqual(undecided(page), []); }
});
