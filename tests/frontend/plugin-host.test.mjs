import test from 'node:test';
import assert from 'node:assert/strict';
import {setTimeout as wait} from 'node:timers/promises';
import {createPluginAPI} from '../../frontend/src/plugins/api.js';
import {createSlotHost} from '../../frontend/src/plugins/host.js';
import {mountPluginSlot} from '../../frontend/src/plugins/slots.js';
import {pluginPageFromHash, pluginPageHash, storagePrefix, watchPluginGeneration} from '../../frontend/src/plugins/navigation.js';

const id = 'fixture.owner';
const digest = 'a'.repeat(64);
const operation = '221cc0d2-8b5c-44ea-804b-b5034811090d';
const release = {
  id, version:'1.0.0', generation:3, state:'active', enabled:true, archive_sha256:digest,
  frontend:{module:'frontend/entry.js', styles:['frontend/theme.css'], slots:['system.panel']},
  strings:{tr:{hello:'Merhaba'},en:{hello:'Hello'}},
};
const selection = {locale:'en', timezone:'Europe/Brussels', source:'demo'};
const slotOptions = {slot:'system.panel', selection, release, current:async()=>true};
const turn = () => wait(0);
const file = new File(['fictional bytes'],'Gün 01.xml',{type:'text/xml'});

function pending() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve=yes; reject=no; });
  return {promise, resolve, reject};
}
function xhr() {
  return {
    upload:{}, headers:{},
    open(method,url,async) {Object.assign(this,{method,url,async});},
    setRequestHeader(key,value) {this.headers[key]=value;},
    send(body) {this.body=body;},
    abort() {this.aborted=true; this.onabort(); this.onloadend();},
    finish(status,response) {Object.assign(this,{status,response}); this.onload(); this.onloadend();},
  };
}
function storage() {
  const map = new Map();
  return {get length(){return map.size;}, key:i=>[...map.keys()][i], getItem:key=>map.get(key)??null,
    setItem:(key,value)=>map.set(key,value), removeItem:key=>map.delete(key)};
}
function json(data,status=200){return new Response(JSON.stringify(data),{status,headers:{'content-type':'application/json'}});}

test('requests use encoded local paths, authenticated JSON writes and stable session errors', async () => {
  const requests = [];
  let expired=0;
  const answers=[json({ready:true}),json({detail:'candidate_expired'},409),json({detail:'auth_required'},401)];
  const api=createPluginAPI({fetch:async (...args)=>{requests.push(args);return answers.shift();},onSessionExpired:()=>expired++});
  assert.deepEqual(await api.request([id,'releases','1.0.0+local']),{ready:true});
  assert.equal(requests[0][0],'/api/plugins/fixture.owner/releases/1.0.0%2Blocal');
  const options={method:'POST',body:{handle:'reviewed'},candidate:'draft-handle'};
  await assert.rejects(api.request([id,'update'],options),{code:'candidate_expired',status:409});
  const init=requests[1][1];
  assert.equal(init.credentials,'same-origin');
  assert.equal(init.mode,'same-origin');
  assert.equal(init.redirect,'error');
  assert.equal(init.headers.get('x-healthos-request'),'1');
  assert.equal(init.headers.get('x-healthos-candidate'),'draft-handle');
  assert.deepEqual(JSON.parse(init.body),options.body);
  for(const segment of ['..','%2e%2e','//away','a/b','\\parent','value?next','#name']) {
    await assert.rejects(api.request([id,segment]),{code:'invalid_path'});
  }
  await assert.rejects(api.request([id,'update'],options),{code:'session_expired'});
  await assert.rejects(api.request([id,'update'],options),{code:'session_expired'});
  assert.equal(requests.length,3);
  assert.equal(expired,1);
});

test('a raw upload reports transfer independently from processing; cancellation and expiry never replay writes', async () => {
  const calls=[], progress=[];
  let expired=0;
  const api=createPluginAPI({xhr:()=>{const x=xhr();calls.push(x);return x;},onSessionExpired:()=>expired++});
  const run=api.upload(id,'/imports/sample',file,{onProgress:value=>progress.push(value)});
  const x=calls[0];
  assert.equal(x.url,'/api/plugins/fixture.owner/imports/sample');
  assert.equal(x.method,'POST');
  assert.equal(x.withCredentials,true);
  assert.equal(x.body,file);
  assert.equal(x.headers['Content-Type'],'text/xml');
  assert.equal(x.headers['X-HealthOS-Export-Filename'],encodeURIComponent(file.name));
  assert.equal(x.headers['X-HealthOS-Request'],'1');
  x.upload.onprogress({loaded:2,lengthComputable:false});
  x.upload.onprogress({loaded:14,lengthComputable:true,total:14});
  assert.deepEqual(progress,[{completed:2,total:null},{completed:14,total:14}]);
  const complete={status:'complete',records:1,new:1,rows:1,skipped:0,invalid:0};
  assert.equal(await Promise.race([run.then(()=>true),turn().then(()=>false)]),false);
  x.finish(200,complete);
  assert.deepEqual(await run,complete);
  const stop=new AbortController();
  const cancel=api.upload(id,'/imports/sample',file,{signal:stop.signal});
  stop.abort();
  await assert.rejects(cancel,{name:'AbortError'});
  assert.ok(calls[1].aborted);
  const ended=api.upload(id,'/imports/sample',file);
  calls[2].finish(401,{detail:'auth_required'});
  await assert.rejects(ended,{code:'session_expired',status:401});
  await assert.rejects(api.upload(id,'/imports/sample',file),{code:'session_expired'});
  assert.equal(expired,1);
  assert.equal(calls.length,3);
});

test('a slot SDK follows current selection and cancels its own subscriptions and API calls', async () => {
  const backing=storage(), calls=[];
  const api={request:async (parts,options)=>{calls.push([parts,options]);return 1;}};
  let active=true;
  const scope=createSlotHost({...slotOptions,api,current:async()=>active,storage:backing});
  const {host}=scope;
  assert.equal(host.t('hello'),'Hello');
  assert.equal(host.t('constructor'),'constructor');
  assert.equal(host.formatDate('2026-01-01T23:30:00Z',{day:'numeric',timeZone:'UTC'}),'2');
  let selections=0;
  const unsubscribe=host.subscribe(()=>selections++);
  scope.update({...selection,locale:'tr'});
  assert.equal(host.t('hello'),'Merhaba');
  assert.equal(host.formatNumber(1.5),'1,5');
  assert.equal(selections,1);
  assert.equal(await host.api('/status?day=2',{method:'GET'}),1);
  assert.deepEqual(calls[0][0],[id,'status']);
  assert.equal(calls[0][1].query.get('day'),'2');
  await assert.rejects(host.api('//away'),{code:'invalid_path'});
  for (const path of ['/secrets/receiver_token/generate', '/receivers/daily/grant', '/disable']) {
    await assert.rejects(host.api(path, {method:'POST'}), {code:'operator_route'});
  }
  host.storage.setItem('view','month');
  assert.equal(backing.getItem(storagePrefix(id,3)+'view'),'month');
  active=false;
  await assert.rejects(host.api('/status'),{code:'activation_changed'});
  unsubscribe();scope.update(selection);
  assert.equal(selections,1);
  scope.dispose();
  assert.ok(calls[0][1].signal.aborted);
  assert.throws(()=>host.storage.getItem('view'),{name:'AbortError'});
  await assert.rejects(host.api('/status'),{name:'AbortError'});
});

test('one status poll in flight per tracked operation; disposal aborts it and ends scheduling', async () => {
  const progress=pending(), calls=[], display=[];
  const api={request:async (path,options)=>{calls.push({path,options});return progress.promise;}};
  const scope=createSlotHost({...slotOptions,api,onOperation:data=>display.push(data)});
  scope.host.operation(operation);
  scope.host.operation(operation);
  await turn();
  assert.equal(calls.length,1);
  assert.deepEqual(calls[0].path,[id,'operations',operation]);
  await wait(1020);
  assert.equal(calls.length,1);
  scope.dispose();
  assert.ok(calls[0].options.signal.aborted);
  progress.resolve({stage:'transfer'});
  await turn();
  assert.deepEqual(display,[]);
});

test('simultaneous uploads refuse a second transfer and unmount aborts the first', async () => {
  const calls=[];
  const api=createPluginAPI({xhr:()=>{const x=xhr();calls.push(x);return x;}});
  const scope=createSlotHost({...slotOptions,api});
  const first=scope.host.upload('/imports/sample',file);
  await assert.rejects(scope.host.upload('/imports/sample',file),{code:'upload_busy'});
  scope.dispose();
  await assert.rejects(first,{name:'AbortError'});
  assert.equal(calls.length,1);
  assert.ok(calls[0].aborted);
});

class Element {
  constructor(doc,tag) { Object.assign(this,{ownerDocument:doc,tag,style:{},dataset:{},attrs:{},children:[],parentElement:null}); }
  append(node) {this.children.push(node);node.parentElement=this;}
  remove() {const p=this.parentElement;if(p) p.children=p.children.filter(e=>e!==this);this.parentElement=null;}
  attachShadow() {return this.shadowRoot=new Element(this.ownerDocument,'shadow');}
  setAttribute(k,v) {this.attrs[k]=v;}
  closest() {return null;}
}
function dom() {
  const doc=new EventTarget();
  doc.hidden=false;doc.defaultView=new EventTarget();doc.createElement=tag=>new Element(doc,tag);
  return {doc,container:doc.createElement('main')};
}
test('only assigned active assets enter their own shadow tree; a reassignment cancels a late mount', async () => {
  const {container,doc}=dom();
  const chrome=doc.createElement('button');
  container.append(chrome);
  const loaded=[], cleanup=[], late=pending(), started=pending();
  const base={...slotOptions,load:async url=>{
    loaded.push(url);return {mount:async(root,host)=>{root.append(doc.createElement('article'));started.resolve(host);return late.promise;}};
  }};
  const first=mountPluginSlot(container,base);
  const host=await started.promise;
  assert.equal(loaded[0],'/api/plugins/'+id+'/assets/'+digest+'/frontend/entry.js');
  const shadow=container.children[1].shadowRoot;
  assert.equal(shadow.children[0].href,'/api/plugins/'+id+'/assets/'+digest+'/frontend/theme.css');
  const next=mountPluginSlot(container,{...base,release:{...release,enabled:false}});
  await next.ready;
  assert.equal(loaded.length,1);
  assert.equal(container.children[0],chrome);
  assert.equal(container.children[1].attrs.role,'status');
  await assert.rejects(host.api('/status'),{name:'AbortError'});
  late.resolve(()=>cleanup.push('released'));
  await first.ready;
  assert.deepEqual(cleanup,['released']);
  next.dispose();
  assert.deepEqual(container.children,[chrome]);
});

test('hidden and unassigned slots load no assets; page hide and restore remount exactly once', async()=>{
  const {container,doc}=dom();
  let count=0, unmount=0;
  const options={...slotOptions,load:async()=>{count++;return {mount:()=>()=>unmount++};}};
  const wrong=mountPluginSlot(container,{...options,slot:'overview.card'});
  await wrong.ready;
  assert.equal(count,0);wrong.dispose();
  doc.hidden=true;
  const active=mountPluginSlot(container,options);
  await active.ready;assert.equal(count,0);
  doc.hidden=false;doc.dispatchEvent(new Event('visibilitychange'));
  await turn();assert.equal(count,1);
  doc.defaultView.dispatchEvent(new Event('pagehide'));
  assert.equal(unmount,1);assert.deepEqual(container.children,[]);
  doc.defaultView.dispatchEvent(new Event('pageshow'));
  await turn();assert.equal(count,2);
  active.dispose();
  assert.equal(unmount,2);
});

test('a wake or broadcast rechecks server state before invalidating only the old plugin storage',async()=>{
  const stored=storage(), {doc}=dom(), channel=new EventTarget();
  channel.close=()=>{};channel.postMessage=m=>channel.last=m;
  const current={safe_mode:false,plugins:[{...release,current_version:release.version}]};
  let response=current,reads=0, reload=0, disposed=0;
  const old=storagePrefix(id,3)+'view';
  stored.setItem(old,'sample');stored.setItem('healthos.language','tr');
  const guard=watchPluginGeneration({current,storage:stored,read:async()=>{reads++;return response;},window:doc.defaultView,document:doc,channel,
    reload:()=>reload++,dispose:()=>disposed++});
  channel.dispatchEvent(new Event('message'));
  await turn();assert.equal(reads,1);assert.equal(reload,0);
  response={...current,plugins:[{...current.plugins[0],generation:4}]};
  doc.defaultView.dispatchEvent(new Event('pageshow'));
  await turn();
  assert.equal(reload,1);assert.equal(disposed,1);assert.equal(stored.getItem(old),null);
  assert.equal(stored.getItem('healthos.language'),'tr');assert.equal(channel.last,'recheck');
  assert.equal(await guard.check(),false);
  doc.defaultView.dispatchEvent(new Event('focus'));assert.equal(reads,2);
});

test('plugin pages use only canonical host-owned shell hashes',()=>{
  assert.equal(pluginPageFromHash(pluginPageHash(id)),id);
  for(const hash of ['#/system/plugins/..','#/system/plugins/'+id+'/settings','#/system/plugins/'+id+'?token=x','#/system/plugins/bad--ns.id']) {
    assert.equal(pluginPageFromHash(hash),null);
  }
  assert.throws(()=>pluginPageHash('../home'));
});

test('a wake during a dispatch check refreshes again before dispatch is admitted',async()=>{
  const stored=storage(), {doc}=dom(), old=storagePrefix(id,1)+'stale';
  stored.setItem(old,'retired');stored.setItem('healthos.plugin.other','keep');
  const baseline={safe_mode:false,plugins:[{...release,current_version:'1.0.0'}]};
  const first=pending();let reads=0, reloads=0;
  const read=()=>++reads===1?first.promise:Promise.resolve({safe_mode:true,plugins:[]});
  const guard=watchPluginGeneration({current:baseline,read,storage:stored,window:doc.defaultView,document:doc,channel:null,dispose:()=>{},reload:()=>reloads++});
  assert.equal(stored.getItem(old),null);assert.equal(stored.getItem('healthos.plugin.other'),'keep');
  const dispatch=guard.check();
  doc.defaultView.dispatchEvent(new Event('online'));
  first.resolve(baseline);
  assert.equal(await dispatch,false);assert.equal(reads,2);assert.equal(reloads,1);
});

test('layout requests coalesce within a paint and unmount cancels the queued callback',t=>{
  const originalFrame=globalThis.requestAnimationFrame, originalCancel=globalThis.cancelAnimationFrame;
  let pendingFrame=null, layouts=0, frames=0;
  globalThis.requestAnimationFrame=fn=>{pendingFrame=fn;return ++frames;};
  globalThis.cancelAnimationFrame=()=>{pendingFrame=null;};
  t.after(()=>{
    if(originalFrame)globalThis.requestAnimationFrame=originalFrame;else delete globalThis.requestAnimationFrame;
    if(originalCancel)globalThis.cancelAnimationFrame=originalCancel;else delete globalThis.cancelAnimationFrame;
  });
  const scope=createSlotHost({...slotOptions,api:createPluginAPI(),storage:null,onLayout:()=>layouts++});
  scope.host.requestLayout();scope.host.requestLayout();
  assert.equal(frames,1);pendingFrame();assert.equal(layouts,1);
  scope.host.requestLayout();scope.dispose();assert.equal(pendingFrame,null);
  scope.host.requestLayout();assert.equal(frames,2);
});
