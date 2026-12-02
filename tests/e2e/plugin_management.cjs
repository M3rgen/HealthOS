// Playwright against the actual local P13 routes, driven by plugin_management.py.
const assert = require('node:assert/strict');
const { launch } = require('../browser/lib.cjs');
const base = process.env.HEALTHOS_P15_URL;
async function exercise(browser) {
  const page = await browser.newPage({viewport:{width:320,height:256}});
  const actions = [], resources = [], errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    const target = new URL(request.url());
    resources.push(target);
    if (target.pathname.startsWith('/api/plugins') && request.method() !== 'GET') {
      actions.push({path:target.pathname,marker:request.headers()['x-healthos-request'],method:request.method()});
    }
  });
  await page.goto(base + '/plugin-fixture');
  await page.waitForURL(/\/login/);
  await page.fill('#token',process.env.APP_UI_TOKEN);
  await page.locator('button[type=submit]').first().click();
  await page.waitForURL('**/plugin-fixture');
  assert.ok((await page.context().cookies()).some(cookie=>cookie.httpOnly && cookie.sameSite==='Strict'));
  const button = name => page.getByRole('button',{name,exact:true});
  // Two-times text at the smallest dashboard viewport. Only the inner panel may scroll.
  await page.evaluate(()=>document.documentElement.style.fontSize='200%');
  await button('Refresh catalog').click();
  await button('Review release').first().click();
  await page.getByText('POST /webhooks/example-daily',{exact:true}).waitFor();
  await page.getByText('Public delivery is off by default and requires separate approval.').waitFor();
  assert.equal(await button('Install').isDisabled(),true);
  await page.getByRole('spinbutton').fill('3');
  await button('Save settings').click();
  await page.getByText('Settings saved.',{exact:true}).waitFor();
  await button('Generate secret').click();
  const output = page.locator('output');
  await output.waitFor();
  assert.ok((await output.textContent()).length >= 32);
  await button('Hide').click(); assert.equal(await output.count(),0);
  assert.ok(await page.evaluate(()=>{
    const root=document.scrollingElement, panel=document.querySelector('.plugin-scroll');
    return root.scrollHeight<=innerHeight && root.scrollWidth<=innerWidth && panel.scrollHeight>panel.clientHeight;
  }),'tiny viewport with enlarged text must retain the whole internal scroll area');
  assert.ok(!resources.some(url=>url.pathname.includes('/assets/') && url.pathname.includes('/api/plugins/')));
  await button('Install').focus();
  await page.keyboard.press('Enter');
  await page.getByText('Waiting for restart',{exact:true}).waitFor();
  console.log('P15_RESTART'); // Parent runs P07 boot generation 2 outside HTTP.
  await page.getByText('Completed',{exact:true}).first().waitFor();
  await button('Installed').click();
  await page.getByText('Active',{exact:true}).waitFor();
  const share=page.getByRole('link',{name:'Share'});
  assert.equal(new URL(await share.getAttribute('href')).searchParams.get('plugin_id'),'example.daily');
  assert.equal(await share.getAttribute('rel'),'noopener noreferrer');
  await button('Settings').click();
  await page.getByText('https://receiver.example/webhooks/example-daily',{exact:true}).waitFor();
  await page.getByText('Not granted',{exact:true}).waitFor();
  await page.getByText('4096',{exact:true}).waitFor();
  assert.equal(await output.count(),0);
  const password = page.locator('input[type=password]');
  assert.equal(await password.inputValue(),'');
  await button('Allow delivery to this endpoint').click();
  await page.getByText('Granted',{exact:true}).waitFor();
  await button('Revoke access').click();
  await page.getByText('Not granted',{exact:true}).waitFor();
  await page.setViewportSize({width:1280,height:800});
  await button('Back').click();
  await share.waitFor();
  assert.equal(actions.filter(a=>a.path.endsWith('/install')).length,1);
  assert.ok(actions.every(action=>action.marker==='1'));
  assert.ok(resources.every(url=>url.origin===base));
  assert.deepEqual(errors,[]);
  console.log('P15 browser passed login, catalog, guarded install, next boot, grant/revoke, Share and bounded enlarged text.');
}
(async () => {
  const browser = await launch();
  try { await exercise(browser); } finally { await browser.close(); }
})().catch(error=>{ console.error(error); process.exitCode=1; });
