import assert from 'node:assert/strict';
import {test} from 'node:test';
import {candidateChanges} from '../../frontend/src/plugins/candidate-changes.js';
import {readSourceSettings} from '../../frontend/src/plugins/read-source.js';
import {failure} from '../../frontend/src/plugins/strings.js';
import fx from '../../frontend/preview/plugin-fixtures.cjs';

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = ''; this.listeners = new Map(); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute() {}
  addEventListener(type, action) { this.listeners.set(type, action); }
  edit(value) { this.value = value; this.listeners.get('input')(); }
  get childElementCount() { return this.children.length; }
  *elements() { yield this; for (const child of this.children) yield* child.elements(); }
  reportValidity() { return Boolean(this.value); }
}

const descriptor = {name:'intervals', purpose:{tr:'Aralıkları oku', en:'Read intervals'}, secret:'source_token'};
const original = 'https://source.example/intervals';
const changed = 'https://other.example/intervals';

for (const lang of ['en', 'tr']) {
  test('review, edit, save credential, approve and revoke in ' + lang, async () => {
    globalThis.document = {createElement: tag => new Element(tag)};
    const panel = new Element('section');
    const state = {descriptor, endpoint:original, generation:1, release_sha256:'a'.repeat(64),
      approved:false, secret_present:true, confirmation:'review-1'};
    const requests = [];
    const page = {lang, panel, signal:new AbortController().signal,
      button(label, click, disabled = false) {
        const node = new Element('button');
        Object.assign(node,{textContent:label,click,disabled});
        return node;
      },
      api:{async request(route, options = {}) {
        requests.push({route,options});
        if (!options.method) return {...state};
        const {body, method, sourceReview} = options;
        if (route[1] === 'secrets') {
          assert.equal(sourceReview,state.confirmation);
          assert.equal(method,'PUT');
          assert.equal(body.value,'fixture-value');
          state.secret_present = true;
        } else {
          assert.equal(body.generation,state.generation);
          assert.equal(body.release_sha256,state.release_sha256);
          if (method === 'PUT') Object.assign(state,{approved:false, endpoint:body.endpoint, secret_present:false});
          if (route[3] === 'grant') {
            assert.equal(body.confirmation,state.confirmation);
            assert.equal(body.endpoint,state.endpoint);
            state.approved = true;
          }
          if (route[3] === 'revoke') state.approved = false;
        }
        state.confirmation = 'review-' + ++state.generation;
        return {...state};
      }},
    };
    const byText = text => [...panel.elements()].find(el => el.textContent === text);
    const input = type => [...panel.elements()].find(el => el.type === type);
    const approve = lang === 'en' ? 'Approve reads' : 'Okuma izni ver';
    const pending = lang === 'en' ? 'Pending approval' : 'Onay bekliyor';
    const rotate = lang === 'en' ? 'Rotate secret' : 'Anahtarı değiştir';
    const revoke = lang === 'en' ? 'Revoke read approval' : 'Okuma iznini kaldır';
    const save = lang === 'en' ? 'Save URL' : 'Adresi kaydet';
    const releaseDigest = state.release_sha256;
    await readSourceSettings(page,fx.id,{safe:false,releaseDigest});
    assert.ok(byText(original) && byText(descriptor.purpose[lang]));
    assert.ok(byText(state.release_sha256));
    assert.ok(!byText(rotate).disabled && !byText(approve).disabled);
    input('url').edit(changed);
    input('password').value = 'fixture-value';
    assert.ok(byText(rotate).disabled && byText(approve).disabled);
    await byText(rotate).click();
    await byText(approve).click();
    assert.ok(requests.every(request => !request.options.method));
    input('url').edit(original);
    assert.ok(!byText(rotate).disabled && !byText(approve).disabled);
    input('url').edit(changed);
    await byText(save).click();
    assert.ok(byText(pending) && byText(changed) && byText(approve).disabled);
    input('password').value = 'fixture-value';
    await byText(lang === 'en' ? 'Set' : 'Kaydet').click();
    assert.equal(input('password').value ?? '', '');
    await byText(approve).click();
    assert.ok(byText(lang === 'en' ? 'Approved' : 'Onaylı'));
    state.confirmation = null;
    panel.replaceChildren();
    await readSourceSettings(page,fx.id,{safe:true,releaseDigest});
    assert.ok(byText(save).disabled && input('url').disabled && !byText(revoke).disabled);
    assert.ok(!input('password') && !byText(approve));
    await byText(revoke).click();
    assert.ok(byText(pending));
    state.release_sha256 = 'b'.repeat(64);
    panel.replaceChildren();
    await readSourceSettings(page,fx.id,{safe:false,releaseDigest});
    assert.ok(byText(state.release_sha256) && !input('password') && !byText(approve));
    assert.deepEqual(requests.filter(request => request.options.method).map(request => request.route.slice(1)),
      [['settings','read-source'],['secrets','source_token'],['settings','read-source','grant'],['settings','read-source','revoke']]);
  });

  test('candidate delta displays the reviewed declaration without a URL in ' + lang, () => {
    globalThis.document = {createElement: tag => new Element(tag)};
    const panel = new Element('section');
    const changes = {...fx.updatePreview.changes, read_source:{before:null,after:descriptor,changed:true}};
    candidateChanges({panel,lang},changes);
    const text = [...panel.elements()].map(el => el.textContent).join(' ');
    assert.ok(text.includes(descriptor.purpose[lang]) && text.includes(descriptor.secret));
    assert.ok(text.includes(lang === 'en' ? 'Approve the source URL separately' : 'kaynak adresini ayrıca onaylayın'));
    assert.ok(text.includes(lang === 'en' ? 'enter its bearer again' : 'anahtarı da yeniden girin'));
    assert.ok(text.includes(lang === 'en' ? 'send the data they return to OpenAI' : 'döndürdükleri verileri OpenAI’ye gönderir'));
    assert.doesNotMatch(text, /source\.example/);
  });
}

test('named catalog refusals are shown with their reason in both languages', () => {
  for (const code of ['changed_release_history','lost_entry_history','lost_security_history','catalog_rollback','future_catalog']) {
    const [tr, en] = [failure('tr', {code}), failure('en', {code})];
    assert.ok(tr.endsWith(`(${code})`) && en.endsWith(`(${code})`), code);
    assert.notEqual(tr, en);
  }
});
