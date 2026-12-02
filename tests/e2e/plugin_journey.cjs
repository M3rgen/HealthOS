// The built dashboard, real cookie sessions and a managed, loopback-only Compose deployment.
const assert = require('node:assert/strict');
const { launch } = require('../browser/lib.cjs');
const { checkPluginDocument } = require('../browser/helpers/plugin-document.cjs');

const base = process.env.HEALTHOS_JOURNEY_URL;
const digest = process.env.HEALTHOS_JOURNEY_DIGEST;
const id = 'example.daily';
const api = '/api/plugins/' + id;
const modulePath = api + '/assets/' + digest + '/frontend/main.js';
const write = {'X-HealthOS-Request':'1', Origin:base};
const marker = '[data-journey-card="overview.card"]';
const button = (page, name) => page.getByRole('button', {name, exact:true});

// Docker's restart policy arms only after its serving interval. Exercise each operator
// click once on an eligible boot, including the newly started child after disable.
const policyMs = Number(process.env.HEALTHOS_JOURNEY_POLICY_MS);
let eligibleAt = Date.now() + policyMs;
async function clickOperation(page, label, action) {
  const wait = eligibleAt - Date.now();
  if (wait > 0) await new Promise(resolve => setTimeout(resolve, wait));
  const response = page.waitForResponse(r => new URL(r.url()).pathname === api + '/' + action
    && r.request().method() === 'POST');
  await button(page, label).click();
  const accepted = await response;
  if (!accepted.ok()) throw Error(action + ' HTTP ' + accepted.status() + ': ' + (await accepted.json()).detail);
}

async function login(page) {
  await page.goto(base + '/');
  await page.waitForURL('**/login**');
  await page.locator('#token').fill(process.env.HEALTHOS_JOURNEY_TOKEN);
  await page.locator('button[type=submit]').first().click();
  await page.waitForURL(url => url.pathname === '/');
}

async function manager(page) {
  await page.evaluate(() => { location.hash = '#/system'; });
  await page.getByRole('link', {name:'Plugins', exact:true}).click();
  await page.waitForURL(url => url.hash === '#/system/plugins');
  await button(page, 'Refresh catalog').waitFor();
}

async function inventory(ctx) {
  const response = await ctx.request.get(base + '/api/plugins', {timeout:3000});
  if (!response.ok()) throw Error('inventory HTTP ' + response.status());
  return (await response.json()).plugins.find(plugin => plugin.id === id);
}

// Connections can close during a real PID 1 restart. Retry only reads, never the operator click.
async function waitState(ctx, state) {
  let seen;
  for (let attempt = 0; attempt < 180; attempt++) {
    try {
      const row = await inventory(ctx);
      seen = row?.state;
      if (seen === state) { eligibleAt = Date.now() + policyMs; return row; }
      if (row?.error_code) throw new Error('Terminal plugin error: ' + row.error_code);
    } catch (error) {
      if (/^Terminal plugin error/.test(error.message)) throw error;
      seen = error.message.split('\n')[0];
    }
    await new Promise(resolve => setTimeout(resolve, 400));
  }
  throw Error('Expected ' + state + ', last read ' + seen);
}

async function configure(page, seen) {
  await manager(page);
  await button(page, 'Refresh catalog').click();
  const response = page.waitForResponse(r => new URL(r.url()).pathname === api + '/preflight'
    && r.request().method() === 'POST');
  await button(page, 'Review release').first().click();
  const candidate = await (await response).json();
  assert.equal(candidate.archive_sha256, digest);
  assert.equal(candidate.manifest.id, id);
  assert.equal(candidate.manifest.version, '0.1.0');
  await page.getByText('POST /webhooks/example-daily', {exact:true}).waitFor();
  await page.getByText('Public delivery is off by default and requires separate approval.').waitFor();
  const install = button(page, 'Install');
  assert.ok(await install.isDisabled());
  await page.getByRole('spinbutton').fill('3');
  await button(page, 'Save settings').click();
  await page.getByText('Settings saved.', {exact:true}).waitFor();
  await button(page, 'Generate secret').click();
  const receiverToken = await page.locator('output').textContent();
  assert.ok(receiverToken.length >= 32);
  await button(page, 'Hide').click();
  assert.equal(await page.locator('output').count(), 0);
  assert.equal(seen.assets.length, 0, 'preflight must never load candidate bytes');
  await clickOperation(page, 'Install', 'install');
  console.log('Submitted one configured candidate on the dashboard.');
  const row = await waitState(page.context(), 'active');
  console.log('Active release and initiating cookie survived the PID 1 restart.');
  assert.equal(row.current_version, '0.1.0');
  await page.getByText('Completed', {exact:true}).first().waitFor({timeout:45000});
  const descriptor = await page.request.get(base + api + '/assets');
  assert.equal(descriptor.status(), 200);
  const release = await descriptor.json();
  assert.equal(release.archive_sha256, candidate.archive_sha256);
  assert.equal(release.generation, row.generation);
  assert.deepEqual(seen.clicks, [candidate.handle]);
  assert.equal((await page.context().request.get(base + modulePath)).status(),200);
  assert.equal((await page.context().request.get(base + modulePath.replace('main.js','extra.js'))).status(),404);
  return receiverToken;
}

async function delivery(page, token) {
  // Connect only to the disposable published loopback port. Preserve the receiver Host,
  // exactly as the external ingress does, and send the dedicated receiver credentials.
  const loopback = new URL('/webhooks/example-daily', base);
  loopback.hostname = '127.0.0.1';
  return page.request.post(String(loopback), {
    headers:{Host:'receiver.example', Authorization:'Bearer ' + token}, data:Buffer.from('daily'),
  });
}

async function checkSettings(page, token) {
  await manager(page);
  await button(page, 'Installed').first().click();
  await button(page, 'Settings').click();
  assert.equal(await page.getByRole('spinbutton').inputValue(), '3');
  assert.equal(await page.locator('input[type=password]').inputValue(), '');
  await page.getByText('https://receiver.example/webhooks/example-daily',{exact:true}).waitFor();
  await page.getByText('Not granted',{exact:true}).waitFor();
  assert.equal((await delivery(page, token)).status(), 400);
  await button(page,'Allow delivery to this endpoint').click();
  await page.getByText('Granted',{exact:true}).waitFor();
  assert.equal((await delivery(page, process.env.HEALTHOS_JOURNEY_TOKEN)).status(), 401);
  assert.equal((await delivery(page, token)).status(), 200);
  await button(page,'Revoke access').click();
  await page.getByText('Not granted',{exact:true}).waitFor();
  assert.equal((await delivery(page, token)).status(), 400);
}

async function rejectWorker(page) {
  assert.equal((await page.request.get(base + modulePath,
    {headers:{'Service-Worker':'script'}})).status(), 403);
  const blocked = await page.evaluate(async path => {
    try {
      await navigator.serviceWorker.register(path, {type:'module'});
      return false;
    } catch { return true; }
  }, modulePath);
  assert.ok(blocked);
  assert.equal(await page.evaluate(async () => (await navigator.serviceWorker.getRegistrations()).length), 0);
}

async function retired(page) {
  await page.waitForFunction(() =>
    !Object.keys(localStorage).some(key => key.startsWith('healthos.plugin.example.daily:')));
  assert.equal(await page.locator(marker).count(), 0);
  assert.equal(await page.evaluate(() => localStorage.getItem('healthos.journey.control')), 'retained');
  assert.equal((await page.request.get(base + modulePath)).status(), 404);
}

async function repair(page, name, state) {
  await manager(page);
  await button(page, 'Installed').first().click();
  if (name === 'Remove') {
    await button(page, name).click();
    await page.getByText('Settings and archive data are retained.',{exact:true}).waitFor();
    await clickOperation(page, 'Confirm removal', 'remove');
  } else {
    await clickOperation(page, name, 'disable');
  }
  await waitState(page.context(), state);
  console.log('Managed operation reached ' + state);
}

async function journey(browser) {
  const ctx = await browser.newContext({locale:'en-US', viewport:{width:1440,height:900}});
  const main = await ctx.newPage();
  main.setDefaultTimeout(30000);
  await login(main);
  const added = await ctx.request.post(base + '/api/dashboard/measurements', {headers:write,
    data:{metric:'weight',value:'70',measured_at:new Date(Date.now()-60000).toISOString()}});
  assert.equal(added.status(),201);
  const other = await browser.newContext();
  const unrelated = await other.newPage();
  await login(unrelated);
  const loggedOut = await browser.newContext();
  await login(await loggedOut.newPage());
  const expired = (await loggedOut.cookies()).map(cookie => cookie.name + '=' + cookie.value).join('; ');
  assert.equal((await loggedOut.request.post(base + '/logout',{headers:{Origin:base},maxRedirects:0})).status(),303);
  const live = await ctx.newPage();
  const frozen = await ctx.newPage();
  const tabs = [live, frozen];
  for (const tab of tabs) {
    await tab.goto(base + '/');
    await tab.evaluate(() => { localStorage.setItem('healthos.journey.control','retained'); });
  }
  const cdp = await ctx.newCDPSession(frozen);
  const seen = {assets:[], clicks:[]};
  ctx.on('request', req => {
    const path = new URL(req.url()).pathname;
    if (path.startsWith(api + '/assets/')) seen.assets.push(path);
    if (path === api + '/install' && req.method() === 'POST') {
      seen.clicks.push(req.postDataJSON().handle);
    }
  });
  await main.bringToFront();
  await cdp.send('Page.setWebLifecycleState', {state:'frozen'});
  const receiverToken = await configure(main, seen);
  // The initiating session spans tabs on the new PID. Neither another active session nor a
  // previously logged-out cookie inherits its single-operation transfer.
  assert.equal((await other.request.get(base + '/api/plugins')).status(),401);
  assert.equal((await loggedOut.request.get(base + '/api/plugins',{headers:{Cookie:expired}})).status(),401);
  await live.bringToFront();
  await live.locator(marker).waitFor({timeout:45000});
  await cdp.send('Page.setWebLifecycleState',{state:'active'});
  await frozen.bringToFront();
  await frozen.locator(marker).waitFor({timeout:45000});
  assert.ok(await frozen.locator(marker).evaluate(node => node.getRootNode() instanceof ShadowRoot));
  await rejectWorker(frozen);
  console.log('Both dashboard tabs display the active release after wake.');
  await checkPluginDocument(main);
  await main.bringToFront();
  await checkSettings(main, receiverToken);
  console.log('Verified installed settings, receiver grant and revocation.');
  const imported = await ctx.request.post(base + api + '/imports/file',{headers:{
    ...write,'Content-Type':'application/octet-stream'},data:Buffer.from('daily')});
  assert.equal(imported.status(),200);
  const summary = await imported.json();
  assert.equal(summary.records,1);
  const status = await ctx.request.get(base + api + '/receiver-status');
  assert.equal(status.status(),200);
  assert.ok((await status.json()).imports.some(op => op.status === 'succeeded'));
  assert.ok(await main.evaluate(() =>
    Object.keys(localStorage).some(key => key.startsWith('healthos.plugin.example.daily:'))));
  const previousDocuments = await Promise.all(tabs.map(tab => tab.evaluate(() => performance.timeOrigin)));
  await cdp.send('Page.setWebLifecycleState',{state:'frozen'});
  await repair(main, 'Disable', 'disabled');
  await live.bringToFront();
  await live.waitForFunction(before => performance.timeOrigin !== before, previousDocuments[0]);
  await retired(live);
  await cdp.send('Page.setWebLifecycleState',{state:'active'});
  await frozen.bringToFront();
  await frozen.waitForFunction(before => performance.timeOrigin !== before, previousDocuments[1]);
  await retired(frozen);
  await main.bringToFront();
  await repair(main,'Remove','removed');
  await retired(main);
  assert.equal(seen.clicks.length,1);
  const retained = await ctx.request.get(base + '/api/dashboard/measurements');
  assert.ok((await retained.json()).some(row => Number(row.value)===70));
  const logout = await ctx.request.post(base + '/logout', {headers:{Origin:base}, maxRedirects:0});
  assert.equal(logout.status(), 303);
  for (const tab of [main, ...tabs]) {
    assert.equal((await tab.request.get(base + '/api/plugins')).status(), 401);
  }
  console.log('PASS one configured release, actual managed restart, two live tabs and a suspended tab, independent and logged-out sessions, disclosures, scoped assets, import, disable, removal and retained storage boundaries.');
}

(async () => {
  const browser = await launch();
  try { await journey(browser); } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
