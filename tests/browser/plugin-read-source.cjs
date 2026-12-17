// Real installed settings and candidate review at desktop and mobile viewport floors.
const assert = require('node:assert/strict');
const {BASE, launch, run} = require('./lib.cjs');
const {action, close, manager} = require('./helpers/plugin-page.cjs');
const {contained} = require('./helpers/accessibility.cjs');
const {mock} = require('../../frontend/preview/shoot.cjs');
const fx = require('../../frontend/preview/plugin-fixtures.cjs');

async function readSource(browser, width, height, en) {
  const page = await browser.newPage({viewport:{width,height},locale:en ? 'en-US' : 'tr-TR'});
  const problems = [];
  page.on('pageerror', error => problems.push(error.message));
  const fixture = await mock(page, BASE, problems, 'read-source-plugin');
  await page.goto(BASE + '/#/system/plugins');
  await action(page,en ? 'Installed' : 'Yüklü').click();
  await action(page,en ? 'Settings' : 'Ayarlar').click();
  const panel = manager(page);
  const readSource = panel.getByRole('heading',{name:en ? 'Read source' : 'Okuma kaynağı',exact:true}).locator('..');
  const pending = readSource.getByText(en ? 'Pending approval' : 'Onay bekliyor',{exact:true});
  await pending.waitFor();
  assert.ok(await readSource.getByText('https://source.example/intervals',{exact:true}).count());
  assert.ok(await readSource.getByText(fx.release.archive_sha256,{exact:true}).count());
  await readSource.locator('input[type=password]').fill('fixture-only-source-credential');
  await action(page,en ? 'Set' : 'Kaydet').click();
  const rotate = action(page,en ? 'Rotate secret' : 'Anahtarı değiştir');
  const approve = action(page,en ? 'Approve reads' : 'Okuma izni ver');
  await rotate.waitFor();
  assert.ok(await rotate.isEnabled() && await approve.isEnabled());
  const writes = () => fixture.requests.filter(request => request.method !== 'GET').length;
  const previous = writes();
  await readSource.locator('input[type=url]').fill('https://other.example/intervals');
  await readSource.locator('input[type=password]').fill('fixture-only-changed-credential');
  assert.ok(await rotate.isDisabled() && await approve.isDisabled());
  await rotate.dispatchEvent('click');
  await approve.dispatchEvent('click');
  assert.equal(writes(), previous);
  await action(page,en ? 'Save URL' : 'Adresi kaydet').click();
  await readSource.getByText('https://other.example/intervals',{exact:true}).waitFor();
  await readSource.locator('input[type=password]').fill('fixture-only-source-credential');
  await action(page,en ? 'Set' : 'Kaydet').click();
  await approve.click();
  await readSource.getByText(en ? 'Approved' : 'Onaylı',{exact:true}).waitFor();
  await contained(page);
  fixture.inventory.safe_mode = true;
  await page.reload();
  await action(page,en ? 'Installed' : 'Yüklü').click();
  await action(page,en ? 'Settings' : 'Ayarlar').click();
  const revoke = action(page,en ? 'Revoke read approval' : 'Okuma iznini kaldır');
  await revoke.waitFor();
  assert.ok(await action(page,en ? 'Save URL' : 'Adresi kaydet').isDisabled());
  assert.equal(await approve.count(), 0);
  await revoke.click();
  await pending.waitFor();
  assert.ok(fixture.requests.some(request => request.path.endsWith('/settings/read-source/revoke')));
  await contained(page);
  await close(page,problems);
}

async function releaseDelta(browser, en) {
  const page = await browser.newPage({viewport:{width:1280,height:720},locale:en ? 'en-US' : 'tr-TR'});
  const problems = [];
  page.on('pageerror', error => problems.push(error.message));
  const state = await mock(page, BASE, problems);
  state.inventory.plugins.push({...fx.inventory.plugins[0],current_version:'0.9.0',desired_version:'0.9.0'});
  const manifest = structuredClone(fx.preview.manifest);
  manifest.read_source = {name:'intervals',purpose:{en:'Read intervals',tr:'Aralıkları oku'},secret:'source_token'};
  const changes = {...fx.updatePreview.changes, read_source:{before:null,after:manifest.read_source,changed:true}};
  await page.route(BASE + '/api/plugins/' + fx.id + '/preflight', route =>
    route.fulfill({json:{...fx.preview,changes,manifest}}));
  await page.goto(BASE + '/#/system/plugins');
  await action(page,en ? 'Review release' : 'Ayrıntıları incele').click();
  const section = manager(page).getByRole('heading',{name:en ? 'What changes in this update' : 'Bu güncellemede değişenler'}).locator('..');
  await section.getByText(en ? 'Read intervals · source_token' : 'Aralıkları oku · source_token',{exact:true}).waitFor();
  assert.ok(await section.getByText(en ? /Approve the source URL separately/ : /kaynak adresini ayrıca onaylayın/).count());
  assert.ok(await section.getByText(en ? /send the data they return to OpenAI/ : /döndürdükleri verileri OpenAI’ye gönderir/).isVisible());
  await contained(page);
  await close(page,problems);
}

run(async () => {
  const browser = await launch();
  try {
    for (const en of [true,false]) {
      await readSource(browser,1440,900,en);
      await readSource(browser,390,844,en);
      await releaseDelta(browser,en);
    }
    console.log('PASS approved read source settings and update review in EN and TR');
  } finally { await browser.close(); }
});
