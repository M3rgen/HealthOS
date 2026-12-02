// Drive the management leaf through its public mount and P13 HTTP envelopes.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { afterEach, test } from 'node:test';
import { mountPluginManager } from '../../frontend/src/plugins/registry.js';

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.listeners = new Map(); this.attrs = new Map(); }
  ownText = ''; value = ''; disabled = false; parent = null;
  get childElementCount() { return this.children.length; }
  get textContent() { return this.ownText + this.children.map(c => c.textContent).join(' '); }
  set textContent(text) { this.children = []; this.ownText = String(text); }
  get valueAsNumber() { return Number(this.value); }
  append(...children) { children.forEach(c => { this.children.push(c); c.parent = this; }); }
  replaceChildren(...children) { this.children = []; this.ownText = ''; this.append(...children); }
  setAttribute(name, value) { this.attrs.set(name,value); }
  removeAttribute(name) { this.attrs.delete(name); }
  contains(node) { return node === this || this.children.some(c => c.contains(node)); }
  focus() { document.activeElement = this; }
  addEventListener(type, fn) { this.listeners.set(type,fn); }
  async click() { if (!this.disabled) await this.listeners.get('click')?.(); }
  change(value) { this.value = value; this.listeners.get('input')?.(); }
  reportValidity() { return !(this.required && !this.value) && (!this.minLength || this.value.length >= this.minLength); }
  *walk() { yield this; for (const child of this.children) yield* child.walk(); }
}
class Window extends EventTarget {
  jobs = new Map(); next = 0;
  setTimeout = callback => { this.jobs.set(++this.next, callback); return this.next; };
  clearTimeout = id => this.jobs.delete(id);
  async tick() { const entries = [...this.jobs.values()]; this.jobs.clear(); await Promise.all(entries.map(callback => callback())); }
}

const originalDocument = globalThis.document, originalWindow = globalThis.window;
afterEach(() => { globalThis.document = originalDocument; globalThis.window = originalWindow; });

const manifest = JSON.parse(readFileSync(new URL('../../docs/plugins/examples/manifest-receiver.json', import.meta.url)));
const {id, version} = manifest;
const receiver = manifest.public_receivers[0], secret = receiver.secret;
const checksum = 'a'.repeat(64), endpoint = 'https://phone.example' + receiver.path;
function fixture() {
  const utc = new Date().toISOString();
  return {
    installed: [], safe: false, retained: null, offline:false, expired:false, deny:false,
    session:'valid', handles:0, configured:true, values:{}, secrets:{[secret]:true},
    status:{granted:false, handler_enabled:true, token_present:true, endpoint,
      ingress_verified:false, last_ingress_check:'2025-01-01T00:00:00Z', confirmation:'review-A',
      effective_max_body_bytes:2048,effective_requests_per_minute:3},
    catalog:{mode:'local', registry_identity:'local:synthetic-test',
      snapshot:{generation:3,digest:checksum,generated_at:utc,verified_at:utc,age_seconds:60,stale:false},
      plugins:[{id, name:{tr:'<b>Yapay</b>',en:'<b>Fixture</b>'},description:manifest.description,repository:manifest.repository,
        security_status:[],releases:[{version,sha256:checksum,tag:'v'+version}]}]},
    definition:structuredClone(manifest), op:{id:'op-A',plugin_id:id,stage:'active',status:'succeeded',error_code:null},
  };
}
function error(status, code) { return Object.assign(Error(code),{status,code}); }
function preview(s) {
  s.handles++;
  return {
    manifest:s.definition, registry_identity:'local:bound-preview', handle:'h'.repeat(40) + String(s.handles).padStart(3,'0'),
    expires_at:new Date(Date.now() + (s.expired ? -1000 : 120000)).toISOString(),
    snapshot_generation:3,snapshot_digest:checksum,tag:'v'+version,
    commit:'c'.repeat(40),archive_sha256:checksum,manifest_sha256:'b'.repeat(64),
    publisher:{repository:'example/receiver',owner_id:101,repository_id:202},
    requested_receivers:s.definition.public_receivers,
    requirements:{missing_settings:[],missing_secrets:[]},ready:s.configured,
    warnings:{revoked:false,withdrawn:!!s.withdrawn,notices:s.catalog.plugins[0].security_status},
  };
}

function wire(s, parts, method, body) {
  const path = parts.slice(1).join('/');
  if (s.session !== 'valid') throw error(401,'session_expired');
  if (parts.length === 0) return {plugins:s.installed,safe_mode:s.safe};
  if (parts[0] === 'catalog') { if (s.offline) throw error(503,'registry_unavailable'); return s.catalog; }
  if (parts[0] === 'operations') { if (s.poll) return s.poll(); return s.op; }
  assert.equal(parts[0],id);
  if (path === 'preflight') return method === 'DELETE' ? {cancelled:true} : preview(s);
  if (path.startsWith('releases/')) return {manifest:s.definition, security_notice:s.retained};
  if (path === 'settings') {
    if (method === 'PUT') s.values = body.values;
    return {generation:1,values:s.values,secrets_present:s.secrets};
  }
  if (parts[1] === 'secrets') {
    s.secrets[parts[2]] = method !== 'DELETE';
    return parts[3] === 'generate' ? {token:'synthetic-new-token'} : {present:s.secrets[parts[2]]};
  }
  if (parts[1] === 'receivers') {
    if (!parts[3]) return s.status;
    if (parts[3] === 'grant') {
      if (body.confirmation !== s.status.confirmation) throw error(409,'confirmation_unavailable');
      s.status.granted = true;
    } else s.status.granted = false;
    return s.status;
  }
  if (path === 'purge/preview') return {setting_keys:['days'],secret_keys:[secret],cache_entries:3,confirmation:'purge-A'};
  if (path === 'purge') return {purged:true};
  if (['install','update','disable','enable','remove'].includes(path)) {
    if (s.deny) throw error(409,'candidate_changed_refresh_consent');
    return s.op;
  }
  throw Error('unexpected fixture path: ' + path);
}
function installed(s, state='active', current=version) {
  s.installed = [{id,state,current_version:current,enabled:state === 'active',operation_id:null,error_code:null}];
}

async function setup(state = fixture(), locale='en', extra={}) {
  const root = new Element('main');
  globalThis.document = {activeElement:null,createElement:tag=>new Element(tag)};
  globalThis.window = new Window();
  const requests = [];
  const api = {async request(parts, options = {}) {
    assert.ok(options.signal instanceof AbortSignal);
    const method = options.method || 'GET';
    requests.push({parts,method,body:options.body,candidate:options.candidate});
    return structuredClone(await wire(state,parts,method,options.body));
  }};
  const manager = mountPluginManager(root,{api,locale,...extra});
  await manager.ready;
  const find = (tag,text) => [...root.walk()].find(el => el.tag === tag && (text === undefined || el.textContent === text));
  const button = text => { const el = find('button',text); assert.ok(el, 'button '+text+' in '+root.textContent); return el; };
  return {state,root,requests,manager,find,button,click:text=>button(text).click()};
}
test('catalog renders labels as text, preserves read-only preview and displays artifact identity', async () => {
  const {state,root,requests,click,find,button} = await setup();
  assert.deepEqual(requests.map(r=>r.method),['GET','GET']);
  assert.ok(find('h3','<b>Fixture</b>')); assert.equal(find('b'),undefined);
  assert.match(root.textContent,/local:synthetic-test/);
  await click('Review release');
  for (const text of [id,checksum,'local:bound-preview','c'.repeat(40),'example\/receiver','Archives admitted deliveries','POST \/webhooks','off by default']) {
    assert.match(root.textContent,new RegExp(text));
  }
  assert.deepEqual(requests.map(r=>r.parts),[['catalog'],[],[id,'preflight'],[id,'settings']]);
  assert.ok(!button('Install').disabled);
  await click('Back');
  assert.equal(requests.find(r=>r.method === 'DELETE').candidate,'h'.repeat(40)+'001');
  assert.equal(state.handles,1);
});

for (const action of ['install','update']) test('one guarded '+action+' posts only the exact reviewed handle and click key', async () => {
  const state=fixture();
  if (action === 'update') installed(state,'active','0.0.9');
  const ui=await setup(state);
  await ui.click('Review release');
  const button=ui.button(action === 'install'?'Install':'Update');
  await Promise.all([button.click(),button.click()]);
  const clicks=ui.requests.filter(r=>r.parts[1] === action);
  assert.equal(clicks.length,1);
  assert.deepEqual(Object.keys(clicks[0].body).sort(),['handle','idempotency_key']);
  assert.equal(clicks[0].body.handle,'h'.repeat(40)+'001');
  assert.ok(clicks[0].body.idempotency_key.length>20);
  assert.match(ui.root.textContent,/Completed/);
});

test('candidate setup sends only named settings and write-only credentials under the reviewed handle', async () => {
  const state=fixture();
  state.definition.settings_schema={properties:{days:{type:'integer','x-labels':{tr:'Gün',en:'Days'}}},required:['days']};
  state.definition.secrets[0].required_for_activation=true; state.secrets[secret]=false;
  const ui=await setup(state);
  await ui.click('Review release');
  assert.ok(ui.button('Install').disabled);
  assert.match(ui.root.textContent,/Missing fields.*days, receiver_token/s);
  const inputs=[...ui.root.walk()].filter(el=>el.tag === 'input');
  inputs.find(i=>i.type==='number').change('5');
  await ui.click('Save settings'); assert.deepEqual(state.values,{days:5});
  assert.ok(ui.button('Install').disabled);
  inputs.find(i=>i.type==='password').change('synthetic-generated-fixture-secret-1234');
  await ui.click('Set');
  assert.equal(inputs.find(i=>i.type==='password').value,'');
  assert.doesNotMatch(ui.root.textContent,/synthetic-generated-fixture-secret/);
  assert.equal(ui.button('Install').disabled,false);
  assert.ok(ui.requests.filter(r=>r.method==='PUT').every(r=>r.candidate==='h'.repeat(40)+'001'));
});

test('consent changes and expiry require an explicit review and never replay an activation', async () => {
  const state=fixture(), ui=await setup(state);
  await ui.click('Review release'); state.deny=true; await ui.click('Install');
  assert.equal(ui.find('button','Install'),undefined);
  assert.equal(state.handles,1);
  state.deny=false; state.expired=true; await ui.click('Review release again');
  assert.equal(state.handles,2);
  assert.equal(ui.requests.find(r=>r.method==='DELETE').candidate,'h'.repeat(40)+'001');
  assert.ok(ui.find('button','Review release again'));
  assert.equal(ui.requests.filter(r=>r.parts[1]==='install').length,1);
});
test('retained stale and offline catalogs stay readable while disabling release review', async () => {
  const state=fixture(), ui=await setup(state);
  state.catalog.snapshot.stale=true; await ui.manager.refresh();
  assert.ok(ui.button('Review release').disabled); assert.match(ui.root.textContent,/catalog is stale/i);
  state.catalog.snapshot.stale=false; state.offline=true; await ui.click('Refresh catalog');
  assert.ok(ui.button('Review release').disabled); assert.match(ui.root.textContent,/Catalog unavailable/);
  assert.ok(ui.find('h3','<b>Fixture</b>'));
  state.offline=false; state.catalog.mode='off'; await ui.manager.refresh();
  assert.ok(ui.button('Review release').disabled); assert.ok(ui.button('Refresh catalog').disabled);
  assert.equal(state.handles,0);
});
test('reserved schema keys cannot create or submit a settings form', async () => {
  const state=fixture();
  state.definition.settings_schema=JSON.parse('{"properties":{"constructor":{"type":"string","x-labels":{"en":"forged","tr":"forged"}}}}');
  const ui=await setup(state); await ui.click('Review release');
  assert.equal(ui.find('button','Install'),undefined);
  assert.equal(ui.find('button','Save settings'),undefined);
  assert.equal({}.forged,undefined);
  assert.ok(ui.requests.every(r=>r.method!=='PUT'));
});

for (const locale of ['en','tr']) test('receiver disclosure, changed approval, rotation and immediate revocation in '+locale,async () => {
  const tr=locale==='tr', state=fixture(); installed(state);
  const ui=await setup(state,locale);
  await ui.click(tr?'Ayrıntıları incele':'Review release');
  assert.match(ui.root.textContent,tr?/varsayılan olarak kapalı/:/off by default/);
  assert.match(ui.root.textContent, /33554432/);
  await ui.click(tr?'Geri':'Back'); await ui.click(tr?'Yüklü':'Installed');
  await ui.click(tr?'Ayarlar':'Settings');
  assert.match(ui.root.textContent,tr?/Doğrulanmadı/:/Unverified/); assert.match(ui.root.textContent,/2048/);
  assert.ok(ui.root.textContent.includes(endpoint));
  const grant=tr?'Bu hedefe veri alımına izin ver':'Allow delivery to this endpoint';
  state.status.confirmation='review-B'; state.status.endpoint='https://new.example' + receiver.path;
  await ui.click(grant); assert.equal(state.status.granted,false);
  assert.ok(ui.root.textContent.includes(state.status.endpoint));
  await ui.click(grant); assert.deepEqual(ui.requests.filter(r=>r.parts[3]==='grant').map(r=>r.body),[{confirmation:'review-A'},{confirmation:'review-B'}]);
  assert.equal(state.status.granted,true);
  await ui.click(tr?'İzni geri al':'Revoke access'); assert.equal(state.status.granted,false);
  assert.doesNotMatch(ui.root.textContent,/synthetic-new-token/);
  await ui.click(tr?'Yeni anahtar üret ve eskisini değiştir':'Generate a replacement secret');
  assert.equal(ui.find('output')?.textContent,'synthetic-new-token'); await ui.click(tr?'Gizle':'Hide');
  assert.equal(ui.find('output'),undefined);
  assert.deepEqual(ui.requests.find(r=>r.parts[3]==='generate').body,{rotate:true});
});
test('safe mode exposes core removal, retained purge and explicitly configured share',async () => {
  const state=fixture(); state.safe=true; installed(state);
  state.retained={state:'revoked',version,sha256:checksum,reason:{en:'Review required',tr:'İnceleme gerekli'},replacement_version:'0.2.0'};
  const ui=await setup(state,'en',{shareDetails:new Map([[id,{repository:manifest.repository,tag:'v'+version,version}]])});
  assert.ok(ui.button('Review release').disabled);
  await ui.click('Installed'); assert.match(ui.root.textContent,/Safe mode/); assert.match(ui.root.textContent,/Review required/);
  const share=ui.find('a','Share'); assert.equal(share.target,'_blank'); assert.equal(share.rel,'noopener noreferrer');
  assert.equal(new URL(share.href).searchParams.get('plugin_id'),id);
  await ui.click('Remove'); assert.ok(!ui.requests.some(r=>r.parts[1]==='remove'));
  await ui.click('Confirm removal'); assert.ok(ui.requests.some(r=>r.parts[1]==='remove'));
  installed(state,'removed',null);
  await ui.click('Installed'); await ui.click('Review retained data'); assert.match(ui.root.textContent,/receiver_token/);
  await ui.click('Delete settings, secrets and cache');
  assert.equal(ui.requests.find(r=>r.method==='DELETE').body.confirmation,'purge-A');
});
test('pending activation polls one read at a time; reconnect and disposal never submit another click',async () => {
  const state=fixture(); state.op={...state.op,status:'running',stage:'pending_restart'};
  const ui=await setup(state); await ui.click('Review release'); await ui.click('Install');
  let reject;
  state.poll=()=>new Promise((_, no)=>{ reject=no; });
  const first=window.tick(); await window.tick();
  assert.equal(ui.requests.filter(r=>r.parts[0]==='operations').length,1);
  reject(error(503,'unavailable')); await first;
  assert.match(ui.root.textContent,/Connection lost/); assert.equal(window.jobs.size,0);
  delete state.poll;
  await ui.click('Check again'); assert.equal(window.jobs.size,1);
  ui.manager.dispose(); assert.equal(window.jobs.size,0); assert.equal(ui.root.childElementCount,0);
  assert.equal(ui.requests.filter(r=>r.parts[1]==='install').length,1);
});

test('expired authentication clears retained metadata and issues no writes', async () => {
  const state=fixture(), ui=await setup(state);
  state.session='expired'; await ui.manager.refresh();
  assert.equal(ui.find('h3','<b>Fixture</b>'),undefined);
  assert.match(ui.root.textContent,/Session expired/);
  assert.ok(ui.requests.every(r=>r.method==='GET'));
});

test('withdrawal permits review of the already installed release for re-enable',async () => {
  const state=fixture(); state.withdrawn=true;
  state.catalog.plugins[0].security_status=[{state:'withdrawn',version,sha256:checksum,reason:{tr:'Sürüm',en:'Review'},replacement_version:'0.2.0'}];
  installed(state,'disabled');
  const ui=await setup(state);
  await ui.click('Review release'); assert.ok(!ui.button('Enable').disabled);
  assert.match(ui.root.textContent,/Suggested release.*0.2.0/s);
  await ui.click('Enable'); assert.equal(ui.requests.filter(r=>r.parts[1]==='enable').length,1);
});
