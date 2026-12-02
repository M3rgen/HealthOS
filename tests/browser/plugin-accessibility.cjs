// Exercise the real dashboard shell at its declared floors, including the smallest 200% view.
const assert = require('node:assert/strict');
const {BASE, launch, run, shot} = require('./lib.cjs');
const {pluginPage, manager, action, close} = require('./helpers/plugin-page.cjs');
const {contained, scrollKey, visibleFocus} = require('./helpers/accessibility.cjs');
const {sizes} = require('./viewport-floors.json');
const fx = require('../../frontend/preview/plugin-fixtures.cjs');

function trustNotice(page, en) {
  return manager(page).getByText(en ? 'This plugin can access all health data and secrets. Declared permissions do not limit access.' :
    'Bu eklenti tüm sağlık verilerine ve sırlara erişebilir. Bildirilen izinler erişimi sınırlamaz.', {exact:true});
}

async function checkCandidateNotice(browser, width, height, en, update) {
  const {page,state,problems} = await pluginPage(browser,{width,height,en});
  if (update) state.inventory.plugins.push({
    ...fx.inventory.plugins[0], current_version:'0.9.0', desired_version:'0.9.0', state:'disabled', enabled:false,
  });
  const candidate = structuredClone(fx.preview);
  candidate.manifest.permissions = {
    health_data:'none', secrets:false, outbound_hosts:[],
    purposes:{tr:'Sağlık verisi kullanmaz.', en:'Uses no health data.'},
  };
  await page.route(BASE + '/api/plugins/' + fx.id + '/preflight', route => route.fulfill({json:candidate}));
  await page.goto(BASE + '/#/system/plugins');
  await action(page,en ? 'Review release' : 'Ayrıntıları incele').click();
  const approval = update ? (en ? 'Update' : 'Güncelle') : (en ? 'Install' : 'Kur');
  await action(page,approval).waitFor({state:'attached'});
  const permissions = manager(page).getByRole('heading',{name:en ? 'Permissions' : 'İzinler',exact:true});
  assert.equal(await manager(page).getByRole('heading',{
    name:en ? 'What changes in this update' : 'Bu güncellemede değişenler',exact:true,
  }).count(),0);
  const notice = trustNotice(page,en);
  assert.ok(await notice.evaluate((el, heading) => {
    const panel = el.closest('.plugin-scroll');
    const rect = el.getBoundingClientRect(), bounds = panel.getBoundingClientRect();
    return (el.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING) &&
      panel.scrollTop === 0 && rect.top >= bounds.top && rect.bottom <= Math.min(bounds.bottom, innerHeight);
  }, await permissions.elementHandle()), 'The full warning precedes permissions and fits in the unscrolled panel');
  await contained(page);
  if (!update) await page.screenshot({path:shot(`candidate-${width}x${height}-${en ? 'en' : 'tr'}.png`)});
  await close(page,problems);
  console.log(`PASS ${width}x${height} ${en ? 'EN' : 'TR'} ${approval}: full warning before permission rows for a candidate with no declared access`);
}

function unchangedDeclarations() {
  const empty = {added:[], removed:[]};
  const same = value => ({before:value, after:value, changed:false});
  return {
    ...fx.updatePreview.changes,
    health_data:same('read'), secrets:same(false), outbound_hosts:empty, purposes:null,
    extensions:empty, requires_packages:empty, receivers:empty,
    settings:{...empty, required_changed:{}}, migration_head:same(null), adds_migrations:false,
    compatibility:null, publisher_changed:false, publisher:null,
  };
}

async function checkUpdateChanges(browser, width, height, en, mode) {
  const {page,state,problems} = await pluginPage(browser,{width,height,en});
  const candidate = structuredClone(mode === 'changed' ? fx.updatePreview : fx.preview);
  candidate.changes ??= unchangedDeclarations();
  if (mode === 'older') {
    candidate.changes.from_version = '1.1.0';
    candidate.changes.direction = 'downgrade';
  } else if (mode === 'changed') {
    const text = en ? '<b>Sample export</b>' : '<b>Örnek dışa aktarım</b>';
    candidate.changes.purposes.after[en ? 'en' : 'tr'] = text;
  }
  const prior = candidate.changes.from_version;
  state.inventory.plugins.push({
    ...fx.inventory.plugins[0], current_version:prior, desired_version:prior, state:'disabled', enabled:false,
  });
  await page.route(BASE + '/api/plugins/' + fx.id + '/preflight', route => route.fulfill({json:candidate}));
  await page.goto(BASE + '/#/system/plugins');
  const review = action(page,en ? 'Review release' : 'Ayrıntıları incele');
  await review.focus();
  await page.keyboard.press('Enter');
  const heading = manager(page).getByRole('heading',{name:en ? 'What changes in this update' : 'Bu güncellemede değişenler',exact:true});
  const section = heading.locator('..');
  const approval = action(page,en ? 'Update' : 'Güncelle');
  await approval.waitFor({state:'attached'});
  assert.ok(await trustNotice(page,en).evaluate((notice, title) =>
    notice.nextElementSibling === title.parentElement &&
    title.parentElement.nextElementSibling.querySelector('h3')?.textContent ===
      (document.documentElement.lang === 'en' ? 'Daily movement summary' : 'Günlük hareket özeti'),
  await heading.elementHandle()), 'Comparison is between the full-access warning and release identity');
  assert.ok(await section.getByText(prior + ' → ' + fx.version,{exact:true}).isVisible());
  if (mode === 'changed') {
    await checkChangedDeclarations(page, section, en);
    await page.screenshot({path:shot(`update-${width}x${height}-${en ? 'en' : 'tr'}.png`)});
  } else {
    const empty = en ? 'The declarations are unchanged.' : 'Beyanlar değişmedi.';
    assert.equal(await section.getByText(empty,{exact:true}).count(),1);
    assert.equal(await section.getByRole('list').count(),0);
    if (mode === 'older') {
      const direction = en ? 'This candidate is older than the installed release.' : 'Bu aday kurulu sürümden daha eski.';
      assert.equal(await section.locator('.plugin-warning').textContent(),direction);
    }
  }
  await checkUpdateKeyboard(page, approval);
  assert.ok(!state.requests.some(item=>item.path.includes('/releases/')));
  await close(page,problems);
  console.log(`PASS ${width}x${height} ${en ? 'EN' : 'TR'} update review: ${mode}, ordered and reachable`);
}

async function checkChangedDeclarations(page, section, en) {
  const labels = en ? [
    'Health data access', 'Secret access', 'Outbound hosts', 'Data purpose', 'Extensions', 'Required packages',
    'Public delivery', 'Settings', 'Settings · days', 'Migration head', 'Compatibility', 'Publisher',
  ] : [
    'Sağlık verisi erişimi', 'Gizli anahtarlara erişim', 'Giden bağlantılar', 'Veri kullanım amacı', 'Eklenti özellikleri',
    'Gerekli paketler', 'Dışarıdan veri alımı', 'Ayarlar', 'Ayarlar · days', 'Son şema göçü', 'Uyumluluk', 'Yayımlayan',
  ];
  const list = section.getByRole('list');
  assert.deepEqual(await list.getByRole('listitem').locator('> strong').allTextContents(),labels);
  for (const value of [
    'summary.example','archive.example','sample_head',en ? '<b>Sample export</b>' : '<b>Örnek dışa aktarım</b>',
    en ? 'Added' : 'Eklenen',en ? 'Removed' : 'Çıkarılan',en ? 'Previous' : 'Önceki',en ? 'New' : 'Yeni',
    en ? 'Optional' : 'İsteğe bağlı',en ? 'Required' : 'Gerekli',
  ]) assert.ok(await list.getByText(value,{exact:true}).first().isVisible(),value);
  assert.equal(await list.locator('b').count(),0);
  const warnings = await list.locator('.plugin-warning').allTextContents();
  assert.deepEqual(warnings, en ? [
    'Declared health data access expands.', 'The candidate declares access to secrets.',
    'The candidate declares new outbound hosts.', 'The candidate declares new receivers or changes receiver terms.',
    'After migration, reverting the code alone is insufficient. Returning to the earlier release requires evidence of schema compatibility.',
    'Publisher or repository identity changes.',
  ] : [
    'Bildirilen sağlık verisi erişimi genişliyor.', 'Aday sırlara erişim beyan ediyor.',
    'Aday yeni dış bağlantı hedefleri beyan ediyor.', 'Aday yeni veya koşulları değişen alıcılar beyan ediyor.',
    'Göç uygulandıktan sonra yalnızca kodu geri almak yeterli değildir. Önceki sürüme dönmek için şema uyumluluğu kanıtlanmalıdır.',
    'Yayıncı veya depo kimliği değişiyor.',
  ]);
  const separate = en ? 'Public delivery is off by default and requires separate approval.' :
    'Dışarıdan veri alımı varsayılan olarak kapalıdır ve ayrıca izin gerektirir.';
  assert.equal(await manager(page).getByText(separate,{exact:true}).count(),1);
  assert.equal(await action(page,en ? 'Allow delivery to this endpoint' : 'Bu hedefe veri alımına izin ver').count(),0);
}

async function checkUpdateKeyboard(page, approval) {
  await contained(page);
  const panel = manager(page).getByRole('region');
  assert.ok(await panel.evaluate(el => el.clientWidth === el.scrollWidth && el === document.activeElement));
  await visibleFocus(page);
  await scrollKey(page,'.plugin-scroll','End');
  assert.ok(await approval.evaluate(el => {
    const r = el.getBoundingClientRect();
    return el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
  }), 'Keyboard scrolling reaches the approval button');
  await scrollKey(page,'.plugin-scroll','Home');
  await contained(page);
}

run(async () => {
  const browser = await launch();
  try {
    const viewports = [...new Set([...sizes.map(([w,h]) => w + 'x' + h), '1280x720', '320x700'])];
    for (const [i, viewport] of viewports.entries()) {
      const [width,height] = viewport.split('x').map(Number);
      const en = i % 2 === 0;
      const {page,state,problems} = await pluginPage(browser,{width,height,en,enlarged:true});
      await page.goto(BASE + '/#/system/plugins');
      const review = action(page,en ? 'Review release' : 'Ayrıntıları incele');
      await review.waitFor();
      assert.equal(await page.locator('html').evaluate(el=>getComputedStyle(el).fontSize),'32px');
      await contained(page);
      assert.equal(await page.locator('html').getAttribute('lang'),en ? 'en' : 'tr');
      await review.focus();
      await page.keyboard.press('Enter');
      await trustNotice(page,en).waitFor();
      if (width===320 && height===700) await page.screenshot({path:shot('p19-preview-phone-200.png')});
      assert.equal(await manager(page).locator('iframe,script,img,object,video').count(),0);
      const days = manager(page).getByRole('spinbutton');
      await days.fill('11');
      await action(page,en ? 'Save settings' : 'Ayarları kaydet').click();
      await manager(page).getByText(en ? 'Settings saved.' : 'Ayarlar kaydedildi.',{exact:true}).waitFor();
      // Real keyboard focus scrolls the bottom action into view. Hit testing catches clipped
      // controls hidden by an ancestor even if the document's dimensions look correct.
      const install = action(page,en ? 'Install' : 'Kur');
      await install.focus();
      const reachable = await install.evaluate(el => {
        const r = el.getBoundingClientRect();
        return el === document.activeElement && el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
      });
      assert.ok(reachable,viewport + ' final action is reachable with enlarged text');
      await contained(page);
      assert.equal(state.requests.some(item=>item.path.includes('/assets/')),false);
      await action(page,en ? 'Back' : 'Geri').click();
      await review.waitFor();
      state.offline = true;
      await action(page,en ? 'Refresh catalog' : 'Kataloğu yenile').click();
      await manager(page).getByText(en ? 'Catalog unavailable.' : 'Kataloğa ulaşılamadı.',{exact:true}).waitFor();
      assert.ok(await review.isDisabled());
      await contained(page);
      await close(page,problems);
      console.log('PASS ' + viewport + ' at 200%, ' + (en?'EN':'TR') + ': text preview, settings, offline and reachable actions');
    }
    const {page,problems} = await pluginPage(browser,{width:1440,height:900,en:false});
    await page.goto(BASE + '/#/system/plugins');
    await action(page,'Ayrıntıları incele').waitFor();
    await page.screenshot({path:shot('p19-market-desktop.png')});
    await close(page,problems);
    for (const [width,height] of [[1440,900],[390,844]]) {
      for (const en of [false,true]) {
        await checkCandidateNotice(browser,width,height,en,false);
        await checkCandidateNotice(browser,width,height,en,true);
        await checkUpdateChanges(browser,width,height,en,'changed');
        await checkUpdateChanges(browser,width,height,en,'unchanged');
        if (width === 390) await checkUpdateChanges(browser,width,height,en,'older');
      }
    }
  } finally { await browser.close(); }
});
