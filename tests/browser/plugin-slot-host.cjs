// Real browser ES module, ShadowRoot CSS and XHR against a synthetic loopback HTTP server.
// This isolated slot harness exercises failure paths. plugins.cjs checks the serving dashboard's CSP.
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const {readFile} = require('node:fs/promises');
const http = require('node:http');
const path = require('node:path');
const {launch, run} = require('./lib.cjs');

const ID = 'fixture.owner';
const DIGEST = '5'.repeat(64);
const ASSETS = '/api/plugins/' + ID + '/assets/' + DIGEST + '/frontend/';
const SOURCE = path.resolve(__dirname,'../../frontend/src');
const FILES = new Set(['api','plain-look','theme-ids','local-store','plugins/slots','plugins/api','plugins/navigation','plugins/routes','plugins/strings','plugins/host',
  'i18n/index','i18n/en','i18n/tr','i18n/server-messages','i18n/page-labels-tr','i18n/page-labels-en','i18n/platforms-tr','i18n/platforms-en'].map(s=>'/lib/'+s+'.js'));
const PAYLOAD = Buffer.from('fixture measurement\n'.repeat(65536));
const SUMMARY = {status:'complete', records:1, new:1, rows:1, skipped:0, invalid:0};
const CSP = "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; connect-src 'self'; object-src 'none'; base-uri 'none'";

const APP = `
import {mountPluginSlot} from '/lib/plugins/slots.js';
import {watchPluginGeneration} from '/lib/plugins/navigation.js';
const pane=document.querySelector('main');
const inventory=()=>fetch('/inventory').then(r=>r.json());
const current=await inventory(), plugin=current.plugins[0];
let slot=null;
const set=(key,value)=>document.body.dataset[key]=value;
function count(key){set(key,String(1+Number(document.body.dataset[key]||0)));}
window.addEventListener('plugin-cleaned',()=>count('cleans'));
function close(){slot?.dispose();slot=null;}
const guard=watchPluginGeneration({current,read:inventory,dispose:close});
async function open(){
  close();
  if(location.hash!=='#/system/plugins/fixture.owner' || !plugin.enabled) return;
  const release={...plugin, version:'1.0.0', archive_sha256:'${DIGEST}', frontend:{module:'frontend/entry.js',styles:['frontend/theme.css'],slots:['system.panel']},
    strings:{en:{title:'Synthetic summary'},tr:{title:'Örnek özet'}}};
  slot=mountPluginSlot(pane,{slot:'system.panel',release,selection:{locale:'tr',timezone:'Europe/Brussels'},current:guard.check});
  await slot.ready;
}
window.addEventListener('hashchange',open);
document.querySelector('#repair').addEventListener('click',()=>count('repairs'));
await open();set('ready','yes');`;
const MODULE = `
export function mount(root,host){
  const title=document.createElement('h2');title.textContent=host.t('title');
  const view=document.createElement('div');view.className='long';root.append(title,view);
  const input=document.createElement('input');input.type='file';input.setAttribute('aria-label','Synthetic file');
  const meter=document.createElement('output');meter.setAttribute('role','status');
  view.append(input,meter);
  input.onchange=async()=>{
    try {
      const result=await host.upload('/imports/sample',input.files[0],{onProgress:({completed,total})=>{
        meter.dataset.bytes=String(completed);meter.textContent=total===completed?'processing':'transfer';
      }});
      meter.textContent=result.status;
    } catch(error){meter.textContent=error.code;}
  };
  return ()=>{window.dispatchEvent(new Event('plugin-cleaned'));root.replaceChildren();};
}`;

function send(res, type, body, status=200) {
  res.writeHead(status,{'Content-Type':type,'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'});
  res.end(body);
}
function deferred(){let resolve;const promise=new Promise(yes=>{resolve=yes;});return {resolve,promise};}

function fixture() {
  const state={posts:[],assets:[],expired:false,enabled:true,generation:3,delay:null,loginVisits:0};
  const doc='<!doctype html><html lang="tr"><meta charset="utf-8"><link rel="stylesheet" href="/ui.css"><body>'+
    '<header><a href="#/system/plugins/fixture.owner">Open slot</a> <a href="#/system">Back</a> '+
    '<button id="repair">Repair</button></header><main></main><script type="module" src="/entry.js"></script>';
  const css='*{box-sizing:border-box}body{margin:0;display:grid;grid-template-rows:auto minmax(0,1fr);height:100dvh;font:1rem system-ui}'+
    'main{min-height:0;min-width:0}header{display:flex;gap:.3em;flex-wrap:wrap} button{color:rgb(8,8,8)}';
  async function handle(req,res) {
    const resource=new URL(req.url,'http://127.0.0.1').pathname;
    if(resource==='/'){
      res.setHeader('Set-Cookie','session=fixture; Path=/; HttpOnly; SameSite=Strict');
      res.setHeader('Content-Security-Policy',CSP);return send(res,'text/html',doc);
    }
    if(resource==='/login'){state.loginVisits++;return send(res,'text/html','<!doctype html><title>Sign in</title>');}
    if(resource==='/entry.js')return send(res,'text/javascript',APP);
    if(resource==='/ui.css')return send(res,'text/css',css);
    if(FILES.has(resource))return send(res,'text/javascript',await readFile(path.join(SOURCE,resource.slice(5))));
    if(resource==='/inventory')return send(res,'application/json',JSON.stringify({safe_mode:false,plugins:[{
      id:ID,state:state.enabled?'active':'disabled',generation:state.generation,current_version:'1.0.0',enabled:state.enabled}]}));
    if(resource.startsWith(ASSETS)){
      state.assets.push(resource);
      if(!state.enabled)return send(res,'text/plain','disabled',404);
      if(resource===ASSETS+'entry.js')return send(res,'text/javascript',MODULE);
      if(resource===ASSETS+'theme.css')return send(res,'text/css','h2,button{color:rgb(16, 81, 137)}.long{min-height:45rem}');
    }
    if(resource==='/api/plugins/'+ID+'/imports/sample' && req.method==='POST'){
      const hash=createHash('sha256'); let size=0;
      for await(const chunk of req){size+=chunk.length;hash.update(chunk);}
      state.posts.push({headers:req.headers,size,digest:hash.digest('hex')});
      if(state.expired)return send(res,'application/json',JSON.stringify({detail:'auth_required'}),401);
      if(state.delay)await state.delay.promise;
      return send(res,'application/json',JSON.stringify(SUMMARY));
    }
    return send(res,'text/plain','unavailable',404);
  }
  const server=http.createServer((req,res)=>handle(req,res).catch(()=>send(res,'text/plain','fixture failure',500)));
  return {server,state};
}

run(async()=>{
  const {server,state}=fixture();
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const base='http://127.0.0.1:'+server.address().port;
  const browser=await launch();
  try{
    const page=await browser.newPage({viewport:{width:375,height:667}});
    const cdp=await page.context().newCDPSession(page);
    await cdp.send('Page.setFontSizes',{fontSizes:{standard:32,fixed:26}});
    await page.goto(base);await page.locator('body[data-ready="yes"]').waitFor();
    assert.deepEqual(state.assets,[]);
    await page.getByRole('link',{name:'Open slot'}).click();
    const title=page.getByRole('heading',{name:'Örnek özet'});
    await title.waitFor();
    await page.waitForFunction(()=>getComputedStyle(document.querySelector('[data-plugin-slot]').shadowRoot.querySelector('h2')).color==='rgb(16, 81, 137)');
    assert.equal(await page.locator('#repair').evaluate(e=>getComputedStyle(e).color),'rgb(8, 8, 8)');
    const fits=await page.evaluate(()=>{
      const el=document.querySelector('[data-plugin-slot]'), doc=document.scrollingElement;
      return doc.scrollHeight<=innerHeight && doc.scrollWidth<=innerWidth && el.scrollHeight>el.clientHeight && getComputedStyle(document.body).fontSize==='32px';
    });
    assert.equal(fits,true);
    const input=page.getByLabel('Synthetic file');
    const file={name:'Gün 01.xml',mimeType:'text/xml',buffer:PAYLOAD};
    state.delay=deferred();await input.setInputFiles(file);
    await page.getByText('processing',{exact:true}).waitFor();
    assert.equal(await page.getByRole('status').getAttribute('data-bytes'),String(PAYLOAD.length));
    state.delay.resolve();state.delay=null;
    await page.getByText('complete',{exact:true}).waitFor();
    const upload=state.posts[0];
    assert.equal(upload.size,PAYLOAD.length);
    assert.equal(upload.digest,createHash('sha256').update(PAYLOAD).digest('hex'));
    assert.equal(upload.headers['content-type'],'text/xml');
    assert.equal(upload.headers['x-healthos-request'],'1');
    assert.equal(upload.headers['x-healthos-export-filename'],encodeURIComponent(file.name));
    assert.equal(upload.headers.origin,base);assert.ok(upload.headers.cookie.includes('session=fixture'));
    await page.getByRole('link',{name:'Back',exact:true}).click();
    await title.waitFor({state:'detached'});
    assert.equal(await page.locator('body').getAttribute('data-cleans'),'1');
    await page.locator('#repair').focus();await page.keyboard.press('Enter');
    assert.equal(await page.locator('body').getAttribute('data-repairs'),'1');
    await page.goBack();await title.waitFor();
    assert.deepEqual([...new Set(state.assets)].sort(),[ASSETS+'entry.js',ASSETS+'theme.css']);
    state.expired=true;
    await input.setInputFiles(file);
    await page.waitForURL(url=>url.pathname==='/login');
    assert.equal(new URL(page.url()).searchParams.get('next'),'/#/system/plugins/fixture.owner');
    assert.equal(state.posts.length,2);assert.equal(state.loginVisits,1);
    state.expired=false;
    await page.goto(base+'/#/system/plugins/fixture.owner');await title.waitFor();
    state.enabled=false;state.generation++;
    await Promise.all([page.waitForNavigation(),page.evaluate(()=>window.dispatchEvent(new Event('focus')))]);
    await page.locator('body[data-ready="yes"]').waitFor();
    assert.equal(await title.count(),0);
    assert.deepEqual(await page.locator('[data-plugin-slot]').count(),0);
    await page.locator('#repair').click();assert.equal(await page.locator('body').getAttribute('data-repairs'),'1');
    console.log('PASS Chromium: scoped active assets, 200% internal scroll, Back/remount, keyboard repair, real raw upload, sign-in without replay and generation reload');
  }finally{
    state.delay?.resolve();
    await browser.close();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));
  }
});
