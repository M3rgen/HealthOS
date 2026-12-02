// Real imported modules mounted by the dashboard; only the backend is replaced by synthetic routes.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const {BASE, launch, run, until, showCard} = require('./lib.cjs');
const {pluginPage, close} = require('./helpers/plugin-page.cjs');
const {contained} = require('./helpers/accessibility.cjs');

const {sizes} = require('./viewport-floors.json');
const {visibleHeight, visibleHistoryRows} = require('./helpers/viewport.cjs');

async function installedFloors(browser) {
  for (const [width,height,cardMin,chartMin,historyMin,rows] of sizes) {
    const {page,problems} = await pluginPage(browser,{active:true,width,height});
    await page.goto(BASE);
    await page.locator('.connection[data-plugin-card="active"]').waitFor({state:'attached'});
    const card = page.locator('[data-plugin-slot="overview.card"]');
    await showCard(page,'connection');
    await card.getByRole('heading').waitFor();
    await contained(page);
    const cardHeight = await visibleHeight(page,'[data-plugin-slot="overview.card"]');
    assert.ok(cardHeight > 0, width + 'x' + height + ': active card reachable');
    await showCard(page,'steps');
    const label = width + 'x' + height;
    assert.ok(await visibleHeight(page,'.steps-card') >= cardMin,label + ' steps floor');
    assert.ok(await visibleHeight(page,'.steps-card .chart') >= chartMin,label + ' chart floor');
    assert.ok(await visibleHeight(page,'#history-panel') >= historyMin,label + ' history floor');
    assert.ok(await visibleHistoryRows(page) >= rows,label + ' history rows');
    await close(page,problems);
  }

}

async function developerShare(browser) {
  const {page,state,problems} = await pluginPage(browser,{development:true});
  const drafts = [];
  await page.context().route('https://github.com/**', route => {
    drafts.push(new URL(route.request().url()));
    return route.fulfill({contentType:'text/html',body:'<title>Local issue form fixture</title>'});
  });
  await page.goto(BASE + '/#/system/plugins');
  const installed = page.locator('.plugin-manager').getByRole('button',{name:'Installed',exact:true});
  await installed.click();
  const share = page.getByRole('link',{name:'Share',exact:true});
  await share.waitFor();
  assert.equal(await share.getAttribute('target'),'_blank');
  assert.deepEqual(drafts,[]);
  const [popup] = await Promise.all([page.context().waitForEvent('page'),share.click()]);
  await popup.waitForLoadState();
  assert.equal(drafts.length,1);
  const [url] = drafts;
  assert.equal(url.origin + url.pathname,'https://github.com/M3rgen/healthos-plugins/issues/new');
  assert.deepEqual(Object.fromEntries(url.searchParams),{template:'share.yml',plugin_id:fx.plugins.id,...fx.plugins.development.share});
  assert.equal(await popup.evaluate(() => window.opener === null),true);
  await popup.close();
  delete state.inventory.development.share;
  await page.reload();
  await installed.click();
  await page.locator('.plugin-manager').getByText(fx.plugins.id,{exact:true}).first().waitFor();
  assert.equal(await share.count(),0,'untagged development checkouts cannot open the issue form');
  await close(page,problems);
}

async function developmentStorage(browser) {
  const {page,state,problems} = await pluginPage(browser,{development:true});
  const dev = state.inventory.development;
  const prefix = 'healthos.plugin.' + dev.id + ':';
  const mounted = page.locator('[data-plugin-slot="plugin.page"]').getByRole('heading');
  await page.goto(BASE + '/#/system/plugins/' + dev.id);
  await mounted.waitFor();
  const read = key => page.evaluate(key => localStorage.getItem(key),key);
  const oldKey = prefix + 'dev-' + dev.archive_sha256 + ':mounted';
  assert.equal(await read(oldKey),'plugin.page');
  await page.evaluate(() => localStorage.setItem('operator-preference','keep'));

  async function wake() {
    await Promise.all([page.waitForNavigation(),page.evaluate(() => window.dispatchEvent(new Event('focus')))]);
    await mounted.waitFor();
  }
  // A source edit can keep both the version and the first 13 digits used by the JS-safe generation.
  dev.archive_sha256 = dev.archive_sha256.slice(0,-1) + 'a';
  const editedKey = prefix + 'dev-' + dev.archive_sha256 + ':mounted';
  await wake();
  assert.equal(await read(oldKey),null);
  assert.equal(await read(editedKey),'plugin.page');

  // A managed release with the same id, version and numeric generation owns a separate namespace.
  state.inventory = structuredClone(fx.plugins.inventory);
  state.inventory.plugins[0].generation = dev.generation;
  await wake();
  assert.equal(await read(editedKey),null);
  assert.equal(await read(prefix + dev.generation + ':mounted'),'plugin.page');
  assert.equal(await read('operator-preference'),'keep');
  await close(page,problems);
}

run(async () => {
  const browser = await launch();
  try {
    const {page,state,problems} = await pluginPage(browser,{active:true,width:1440,height:900});
    await page.goto(BASE);
    const card = page.locator('[data-plugin-slot="overview.card"]');
    const heading = card.getByRole('heading',{name:fx.plugins.release.manifest.name.en});
    await heading.waitFor();
    await page.waitForFunction(() => getComputedStyle(document.querySelector('[data-plugin-slot]').shadowRoot.querySelector('h3')).color==='rgb(28, 104, 128)');
    assert.notEqual(await page.locator('h1').first().evaluate(e=>getComputedStyle(e).color),'rgb(28, 104, 128)');
    const read = card.getByRole('button');
    const theme = await read.evaluate(el => {
      const sample = document.createElement('span');
      sample.style.backgroundColor = 'var(--surface)';
      sample.style.color = 'var(--text)';
      document.body.append(sample);
      const expected = [getComputedStyle(sample).backgroundColor, getComputedStyle(sample).color];
      sample.remove();
      return [expected,[getComputedStyle(el).backgroundColor,getComputedStyle(el).color]];
    });
    assert.deepEqual(theme[0],theme[1],'scoped control inherits dashboard theme tokens');
    await installedFloors(browser);
    await contained(page);

    // The history sheet remains draggable while an extension owns the connection rectangle.
    const handle = await page.locator('#history-toggle').boundingBox();
    const sheetTop = () => page.locator('#history-panel').evaluate(el=>el.getBoundingClientRect().top);
    const oldTop = await sheetTop();
    const x=handle.x+handle.width/2, y=handle.y+handle.height/2;
    await page.mouse.move(x,y); await page.mouse.down(); await page.mouse.move(x,y-112,{steps:12}); await page.mouse.up();
    await until(async()=>await sheetTop()<oldTop-50,'history follows pointer drag');
    const heldTop = await sheetTop();
    await page.waitForTimeout(300);
    assert.ok(Math.abs(heldTop-await sheetTop())<=2,'released sheet retains its height');
    await page.locator('#history-toggle').click();
    await contained(page);

    await page.locator('[data-page="system"]').click();
    await page.locator('[data-plugin-slot="system.panel"]').getByRole('heading').waitFor();
    await page.locator('#devices-list').getByText('Preview watch',{exact:true}).first().waitFor({state:'attached'});
    await card.waitFor({state:'detached'});
    await page.goto(BASE + '/#/system/plugins/' + fx.plugins.id);
    const slot = page.locator('[data-plugin-slot="plugin.page"]');
    await slot.getByRole('button',{name:'Show import progress'}).click();
    await slot.getByText('5 / 10',{exact:true}).waitFor();
    const operation = '/api/plugins/' + fx.plugins.id + '/operations/' + fx.plugins.importProgress.operation_id;
    await until(()=>state.requests.filter(r=>r.path===operation).length>=3,'namespaced operation polling');
    await contained(page);
    await page.locator('[data-page="measurements"]').click();
    await slot.waitFor({state:'detached'});
    const before = state.requests.filter(r=>r.path===operation).length;
    await page.waitForTimeout(1400);
    assert.equal(state.requests.filter(r=>r.path===operation).length,before);
    await close(page,problems);
    await developerShare(browser);
    await developmentStorage(browser);
    console.log('PASS bounded card, real scoped styles, history dragging, System slot, private page and namespaced import progress');
  } finally { await browser.close(); }
});
