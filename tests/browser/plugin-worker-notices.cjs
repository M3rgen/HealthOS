// Synthetic responses for a partial read and an inactive plugin after a worker failure.
const assert = require('node:assert/strict');
const { BASE, launch, run, shot, showSystemGroup } = require('./lib.cjs');
const { pluginPage, manager, action, close } = require('./helpers/plugin-page.cjs');
const { contained } = require('./helpers/accessibility.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

async function visibleWithinPage(locator) {
  await locator.waitFor();
  assert(await locator.evaluate(el => {
    const box = el.getBoundingClientRect();
    return box.top >= 0 && box.bottom <= innerHeight && box.left >= 0 && box.right <= innerWidth;
  }), 'the complete status box fits inside the viewport');
}

async function check(browser, viewport, en) {
  const { page, state, problems } = await pluginPage(browser, { ...viewport, en, active:true });
  const suffix = `${viewport.width}x${viewport.height}-${en ? 'en' : 'tr'}.png`;
  let partial = true;
  await page.route(url => url.pathname === '/api/dashboard', route => route.fulfill({ json: {
    ...fx.dashboard(new URL(route.request().url()).searchParams),
    ...(partial && {unavailable_readers:[{plugin_id:'example.reader',reason:'timeout'}]}),
  }}));
  await page.route(url => url.pathname === '/api/devices', route => route.fulfill({ json: {
    ...fx.devices,
    ...(partial && {unavailable_readers:[
      {plugin_id:'example.reader',reason:'capacity'},
      {plugin_id:'example.other',reason:'unavailable'},
    ]}),
  }}));
  await page.goto(BASE);
  const dashboard = page.locator('#notice-text').filter({hasText:'example.reader (timeout)'});
  await visibleWithinPage(dashboard);
  assert.match(await dashboard.textContent(), en ? /Built-in sources/ : /Çekirdek kaynakların/);
  assert.equal(await page.locator('#history-rows tr').count(), 7);
  await contained(page);
  await page.screenshot({path:shot(`worker-overview-${suffix}`)});

  await page.locator('[data-page="system"]').click();
  await showSystemGroup(page, 'devices');
  const devices = page.locator('#devices-summary').filter({hasText:'example.reader (capacity)'});
  await visibleWithinPage(devices);
  assert.match(await devices.textContent(), /example\.other \(unavailable\)/);
  assert.equal(await page.locator('#devices-list .device-row').count(), fx.devices.devices.length);
  assert(await dashboard.isHidden(), 'the overview notice is scoped to the overview');
  await contained(page);
  await page.screenshot({path:shot(`worker-devices-${suffix}`)});

  partial = false;
  const response = page.waitForResponse(r => new URL(r.url()).pathname === '/api/devices');
  await page.locator('[data-page="system"]').click();
  await response;
  await devices.waitFor({state:'hidden'});

  const op = { ...state.operation, stage:'failed', status:'failed', error_code:'worker_crashed' };
  state.operation = op;
  Object.assign(state.inventory.plugins[0], {
    state:'failed', enabled:false, error_code:'worker_crashed', operation_id:op.id, source_status:null,
  });
  await page.goto(BASE + '/#/system/plugins');
  await action(page,en ? 'Installed' : 'Yüklü').click();
  const panel = manager(page);
  await visibleWithinPage(panel.getByText(en ? 'Plugin stopped (failed).' : 'Eklenti durdu (failed).', {exact:true}));
  const message = en ? 'The plugin process stopped unexpectedly.' : 'Eklenti işlemi beklenmedik biçimde durdu.';
  await visibleWithinPage(panel.getByText(`${message} (worker_crashed)`, {exact:true}));
  await visibleWithinPage(panel.getByText(en ? 'You can enable the plugin again.' : 'Eklentiyi yeniden etkinleştirebilirsiniz.', {exact:true}));
  assert(await action(page,en ? 'Enable' : 'Etkinleştir').isEnabled());
  await contained(page);
  await page.screenshot({path:shot(`worker-failed-${suffix}`)});
  await action(page,en ? 'Operation status' : 'İşlem durumu').click();
  await visibleWithinPage(panel.getByText(`${message} (worker_crashed)`, {exact:true}));
  await contained(page);
  await close(page,problems);
}

run(async () => {
  const browser = await launch();
  try {
    for (const viewport of [{width:1440,height:900}, {width:390,height:844}]) {
      for (const en of [false, true]) await check(browser, viewport, en);
    }
    console.log('PASS partial reader status, core rows and plugin failure recovery in TR/EN on desktop and mobile');
  } finally {
    await browser.close();
  }
});
