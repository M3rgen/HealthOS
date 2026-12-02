// Operation status is core-owned. Only the visible System view keeps polling for it.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const {BASE, launch, run, until} = require('./lib.cjs');
const {pluginPage, manager, action, close} = require('./helpers/plugin-page.cjs');
const {contained} = require('./helpers/accessibility.cjs');

run(async () => {
  const browser = await launch();
  try {
    const {page,state,problems} = await pluginPage(browser,{width:320,height:700,enlarged:true});
    const fetched = [];
    page.on('request', request => fetched.push(new URL(request.url()).pathname));
    await page.goto(BASE);
    await page.waitForLoadState('networkidle');
    assert.deepEqual(fetched.filter(path => path.startsWith('/api/plugins') ||
      /\/assets\/shell-[^/]+\.(js|css)$|\/src\/plugins\//.test(path)),[],
    'the empty dashboard loads without plugin API requests or management chunks');
    await page.goto(BASE + '/#/system');
    await page.getByRole('link',{name:'Plugins',exact:true}).click();
    await page.waitForURL(url=>url.hash==='#/system/plugins');
    await page.locator('[data-page="system"]').click();
    await manager(page).waitFor({state:'detached'});
    await page.goBack();
    await action(page,'Review release').click();
    await action(page,'Install').click();
    const pending = manager(page).getByText('Waiting for restart',{exact:true});
    await pending.waitFor();
    const pollPath = '/api/plugins/operations/' + fx.plugins.operation.id;
    const polls = () => state.requests.filter(r=>r.path===pollPath).length;
    await until(()=>polls()>=1,'initial operation poll');
    assert.equal(state.requests.filter(r=>r.path.endsWith('/install') && r.method==='POST').length,1);
    await contained(page);
    await page.locator('[data-page="overview"]').click();
    await manager(page).waitFor({state:'detached'});
    const before = polls();
    await page.waitForTimeout(1400);
    assert.equal(polls(),before,'leaving System disposes its operation timer');
    // The retained operation can be reopened from Installed after returning to the app.
    state.inventory = structuredClone(fx.plugins.inventory);
    state.inventory.plugins[0].operation_id = fx.plugins.operation.id;
    await page.goto(BASE + '/#/system/plugins');
    await action(page,'Installed').click();
    await action(page,'Operation status').click();
    await pending.waitFor();
    state.operation = {...state.operation,status:'succeeded',stage:'succeeded',finished_at:fx.NOW};
    await manager(page).getByText('Completed',{exact:true}).first().waitFor();
    await action(page,'Installed').click();
    await action(page,'Settings').click();
    await manager(page).getByRole('spinbutton').waitFor();
    await contained(page);
    await close(page,problems);
    console.log('PASS one requested install, bounded restart progress, stopped poll on departure and reopened installed settings');
  } finally { await browser.close(); }
});
