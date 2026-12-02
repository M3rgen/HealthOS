// Browser policy evidence for both the fixture dashboard and the managed installation.
const assert = require('node:assert/strict');
const http = require('node:http');
const { once } = require('node:events');

async function checkPluginDocument(source, prepare) {
  const origin = new URL(source.url()).origin;
  const page = await source.context().newPage();
  const requests = [];
  const other = http.createServer((req, res) => {
    requests.push(req.url);
    res.writeHead(200, {'Content-Type': 'text/plain'});
    res.end('synthetic link destination');
  });
  other.on('upgrade', (req, socket) => { requests.push(req.url); socket.destroy(); });
  try {
    other.listen(0, '127.0.0.1');
    await once(other, 'listening');
    const external = 'http://127.0.0.1:' + other.address().port;
    if (prepare) await prepare(page, origin);
    // Synthetic same-origin stylesheet and computed module only. External requests always
    // run against the real listener, whose ordinary-navigation control follows the checks.
    await page.route(origin + '/assets/p19-policy.css', route => route.fulfill({
      contentType:'text/css', body:`@import url("${external}/import.css");
        #p19-policy-image { background-image:url("${external}/background.png"); }`
    }));
    await page.route(origin + '/assets/p19-module.js', route => route.fulfill({
      contentType:'text/javascript', body:'export const value = 19;'
    }));
    const response = await page.goto(origin + '/', {waitUntil:'domcontentloaded'});
    assert.equal(response.status(), 200);
    assert.equal(new URL(response.url()).pathname, '/');
    assert.ok(await response.headerValue('content-security-policy'), 'dashboard CSP missing');
    await page.waitForFunction(() => document.querySelector('script[type=module][src]') &&
      performance.getEntriesByType('resource').some(e => e.name.endsWith('.woff2')));
    const positive = await page.evaluate(async () => {
      const entry = document.querySelector('script[type=module][src]').src;
      await import(entry);
      const computed = (await import(new URL('/assets/p19-module.js', location.origin).href)).value;
      const live = '/health/live';
      const fetchStatus = (await fetch(live)).status;
      const xhr = new XMLHttpRequest();
      const xhrStatus = await new Promise((done, fail) => {
        xhr.onload = () => done(xhr.status); xhr.onerror = fail; xhr.open('GET', live); xhr.send();
      });
      const socketOpened = await new Promise((done, fail) => {
        const socket = new WebSocket(new URL('/api/codex/chat', location.origin.replace(/^http/,'ws')));
        socket.onopen = () => { done(true); socket.close(); }; socket.onerror = fail;
      });
      const icon = new Image();
      icon.src = '/assets/presets/logo/current/favicon-32.png'; await icon.decode();
      const fontAsset = performance.getEntriesByType('resource').find(e => e.name.endsWith('.woff2')).name;
      const font = await new FontFace('p19-positive', 'url("' + fontAsset + '")').load();
      return {computed, fetchStatus, xhrStatus, socketOpened, image:icon.naturalWidth,
        style:[...document.styleSheets].some(s => s.href && new URL(s.href).origin === location.origin && s.cssRules.length),
        font:font.status, moduleOrigin:new URL(entry).origin};
    });
    assert.deepEqual(positive, {computed:19, fetchStatus:200, xhrStatus:200, socketOpened:true,
      image:32, style:true, font:'loaded', moduleOrigin:origin});

    // Observe each API independently: a blocked fetch cannot satisfy the XHR assertion.
    await page.evaluate(target => {
      window.p19Violations = [];
      document.addEventListener('securitypolicyviolation', event => {
        if (event.blockedURI.includes(new URL(target).host))
          window.p19Violations.push({directive:event.effectiveDirective, url:event.blockedURI});
      });
    }, external);
    const operations = [
      ['script', 'script-src-elem'], ['module','script-src-elem'],
      ['fetch','connect-src'], ['xhr','connect-src'], ['socket','connect-src'],
      ['image','img-src'], ['font','font-src'], ['css','style-src-elem'],
      ['background','img-src'], ['form','form-action']
    ];
    for (const [kind, directive] of operations) {
      await page.evaluate(({kind, target}) => {
        window.p19Violations.length = 0;
        const url = target + '/' + kind;
        switch (kind) {
          case 'script': {
            const script = document.createElement('script'); script.src = url; document.head.append(script); break;
          }
          case 'module': void import(url).catch(() => {}); break;
          case 'fetch': void fetch(url).catch(() => {}); break;
          case 'xhr': { const x = new XMLHttpRequest(); x.open('GET',url); x.send(); break; }
          case 'socket': new WebSocket(url.replace(/^http/, 'ws')); break;
          case 'image': { const img = new Image(); img.src = url; document.body.append(img); break; }
          case 'font': void new FontFace('p19-negative', 'url("' + url + '")').load().catch(() => {}); break;
          case 'css': {
            const link = document.createElement('link'); link.rel='stylesheet';
            link.href='/assets/p19-policy.css'; document.head.append(link); break;
          }
          case 'background': {
            const el=document.createElement('div'); el.id='p19-policy-image'; el.textContent='.';
            document.body.append(el); getComputedStyle(el).backgroundImage; break;
          }
          case 'form': {
            const form=document.createElement('form'); form.method='post'; form.action=url;
            document.body.append(form); form.requestSubmit(); break;
          }
        }
      }, {kind,target:external});
      await page.waitForFunction(d => window.p19Violations.some(v => v.directive === d), directive);
    }
    assert.deepEqual(requests, []);
    const navigated = page.waitForURL(external + '/link');
    await page.evaluate(url => {
      const link=document.createElement('a'); link.href=url; link.textContent='test link';
      document.body.append(link); link.click();
    }, external + '/link');
    await navigated;
    assert.ok(requests.includes('/link'));
    assert.ok(requests.every(path => path === '/link' || path === '/favicon.ico'));
  } finally {
    await page.close();
    other.closeAllConnections();
    await new Promise(resolve => other.close(resolve));
  }
}
module.exports = {checkPluginDocument};
