// Real browser interactions against the synthetic Apple API, including a page reload mid-import.
const assert = require('node:assert/strict');
const { BASE, launch, run, until, showSystemGroup } = require('./lib.cjs');
const { mock } = require('../../frontend/preview/shoot.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');

const PANEL = '#apple-import-panel';
const STATUS = '#apple-import-status';
const ERROR = '#apple-import-error';
const PROGRESS = '#apple-import-progress';
const FILE = '#apple-import-file';
const START = '#apple-import-start';
const HISTORY = '#apple-import-history';
const XML = '<HealthData/>';
const ZIP = 'fixture ZIP request body';
const TEXT = {
  tr: {
    title: 'Apple Sağlık’tan içe aktar', choose: 'Dosya seç', done: 'İçe aktarma tamamlandı.', progress: /2\.345 kayıt incelendi · 1\.234 yeni/,
    conflict: /Başka bir içe aktarma sürüyor/, limit: /boyutu veya kayıt sayısı sınırı aşıldı/,
    invalid: /Dosya okunamadı/, network: /Bağlantı kesildi.*yeniden içe aktarabilirsin/,
    statusFailed: /İçe aktarma durumu alınamadı/, connection: /Apple SağlıkSeçili · son içe aktarma .*14:21 · 17 kayıt/,
  },
  en: {
    title: 'Import from Apple Health', choose: 'Choose file', done: 'Import complete.', progress: /2,345 records checked · 1,234 new/,
    conflict: /Another import is running/, limit: /file size or record count limit was exceeded/,
    invalid: /file could not be read/, network: /Connection lost.*import the file again/,
    statusFailed: /Could not load import status/, connection: /Apple HealthSelected · last import .*17 records/,
  },
};

async function openDevices(page) {
  if (await page.locator('#system').isHidden()) await page.locator('[data-page="system"]').click();
  await showSystemGroup(page, 'devices');
  await page.locator('#devices-list .device-row').first().waitFor();
}

async function contains(page) {
  const dims = await page.evaluate(() => {
    const root = document.scrollingElement;
    const system = document.querySelector('#system');
    const group = document.querySelector('[data-group="devices"]');
    return [
      root.scrollWidth <= innerWidth,
      root.scrollHeight <= innerHeight,
      system.scrollHeight <= system.clientHeight,
      group.scrollWidth <= group.clientWidth,
    ];
  });
  assert.deepEqual(dims, [true, true, true, true], 'only the devices group can scroll vertically');
}

async function checkOff(page, assets) {
  await page.goto(BASE);
  await openDevices(page);
  assert.equal(await page.locator(PANEL).isHidden(), true);
  assert.deepEqual(assets, [], 'deselected Apple loads no importer JS, CSS or API');
  const [group, list] = await Promise.all([
    page.locator('[data-group="devices"]').boundingBox(), page.locator('#devices-list').boundingBox(),
  ]);
  assert(list.y >= group.y && list.y + list.height <= group.y + group.height, 'the four archived devices are in view');
  await contains(page);
}

async function checkDeviceRows(page, lang) {
  const list = page.locator('#devices-list');
  const rows = list.getByRole('listitem');
  assert.deepEqual(await rows.locator('.device-name').allTextContents(), ['Fitbit Air', 'Garmin', 'iPhone SE', 'iPhone']);
  for (const row of await rows.all()) {
    assert.equal(await row.getAttribute('class'), 'device-row');
    assert.equal(await row.locator('.device-main > .device-name').count(), 1);
    assert.equal(await row.locator('.device-meta > .dot').count(), 1);
    assert.equal(await row.locator('.device-meta').count(), 1);
    const details = row.getByRole('button');
    assert.equal(await details.getAttribute('class'), 'button outline device-details');
    assert.equal(await details.getAttribute('aria-haspopup'), 'dialog');
  }
  const labels = lang === 'tr' ? ['Google', 'Apple Sağlık'] : ['Google', 'Apple Health'];
  assert.deepEqual(await rows.last().locator('.device-main > .device-kind').allTextContents(), labels);
  const panels = page.locator('[data-group="devices"] > .panel');
  assert.equal(await panels.first().getAttribute('aria-labelledby'), 'devices-title');
  assert.equal(await panels.last().getAttribute('id'), 'apple-import-panel');
  const [group, devices, importer, start] = await Promise.all([
    page.locator('[data-group="devices"]').boundingBox(), panels.first().boundingBox(),
    panels.last().boundingBox(), page.locator(START).boundingBox(),
  ]);
  assert(devices.y >= group.y && devices.y + devices.height <= importer.y && start.y + start.height <= group.y + group.height,
    'the device list and both import actions fit together at rest');
}

async function checkOn(page, lang, assets) {
  const words = TEXT[lang];
  await page.addInitScript(() => {
    const fetch = window.fetch;
    window.fetch = (url, options) => {
      if (url === '/api/apple/import') {
        const selected = document.querySelector('#apple-import-file').files[0];
        if (!(options.body instanceof File) || options.body !== selected) throw new Error('Upload must send the original File');
      }
      return fetch(url, options);
    };
  });
  const xmlFile = { name: 'fixture-örnek.xml', mimeType: 'application/xml', body: XML };
  const zipFile = { name: 'fixture-export.ZIP', mimeType: 'application/zip', body: ZIP };
  const state = { status: fx.appleStatus, reply: 400, posts: 0, gets: 0, failStatus: false, file: xmlFile };
  let finish;
  await page.route('**/api/apple/status', route => {
    state.gets++;
    if (state.failStatus) return route.fulfill({ status: 503, json: { detail: 'fixture status error' } });
    return route.fulfill({ json: state.status });
  });
  await page.route('**/api/apple/import', async route => {
    state.posts++;
    const request = route.request();
    const headers = request.headers();
    assert.equal(request.method(), 'POST');
    assert.equal(headers['x-healthos-request'], '1');
    assert.equal(headers['x-apple-export-filename'], encodeURIComponent(state.file.name));
    assert.equal(headers['content-type'], state.file.mimeType);
    assert.equal(request.postData(), state.file.body);
    if (state.reply === 'disconnect') return route.abort('connectionreset');
    if (state.reply !== 200) return route.fulfill({ status: state.reply, json: { detail: 'fixture upstream text' } });
    state.status = fx.appleBusy;
    await new Promise(resolve => { finish = resolve; });
    state.status = fx.appleStatus;
    return route.fulfill({ json: fx.appleDone });
  });
  await page.goto(BASE);
  await page.locator('#history-rows tr').first().waitFor();
  assert.deepEqual(assets, [], 'the overview does not fetch the importer even with Apple selected');
  await openDevices(page);
  const historyRow = page.locator(HISTORY).getByRole('listitem').first();
  await historyRow.waitFor();
  await checkDeviceRows(page, lang);
  assert.equal(await historyRow.getAttribute('class'), 'device-row');
  assert.equal(await historyRow.locator('.device-name').textContent(), fx.appleDone.filename);
  assert.equal(await historyRow.locator('time').getAttribute('datetime'), fx.appleDone.finished_at);
  assert.equal(await historyRow.locator('.dot').textContent(), lang === 'tr' ? 'Tamamlandı' : 'Complete');
  assert.match(await historyRow.locator('.device-meta').textContent(), lang === 'tr' ? /17 kayıt incelendi · 17 yeni/ : /17 records checked · 17 new/);
  assert.equal(await page.locator('#apple-import-title').textContent(), words.title);
  assert.match(await page.locator('#system-details').textContent(), words.connection);
  assert(assets.some(url => /apple-import[^/]*\.js$/.test(url)));
  assert(assets.some(url => /apple-import[^/]*\.css$/.test(url)));
  await contains(page);

  // Playwright arms file-chooser interception by an unawaited message when the listener is added.
  // Armed this late and immediately followed by the key press, a slow browser can open the chooser
  // before interception is on, and the event never arrives (the page still got keydown, keyup and
  // click on the focused input). Listening here leaves several round trips before the key press.
  const chooser = page.waitForEvent('filechooser');
  chooser.catch(() => {});
  await page.addStyleTag({ content: 'html { font-size: 200% !important; }' });
  assert.equal(await page.locator('html').evaluate(el => getComputedStyle(el).fontSize), '32px');
  const input = page.getByLabel(words.choose, { exact: true });
  const payload = ({ name, mimeType, body }) => ({ name, mimeType, buffer: Buffer.from(body) });
  await input.focus();
  await page.keyboard.press('Space');
  await (await chooser).setFiles(payload(xmlFile));
  assert.equal(await page.locator('#apple-import-filename').textContent(), xmlFile.name);
  await page.keyboard.press('Tab');
  assert.equal(await page.locator(START).evaluate(el => el === document.activeElement), true);
  assert.equal(await page.locator(STATUS).getAttribute('role'), 'status');
  assert.equal(await page.locator(ERROR).getAttribute('role'), 'alert');
  for (const [reply, message] of [[400, words.invalid], [409, words.conflict], [413, words.limit], ['disconnect', words.network]]) {
    state.reply = reply;
    await page.keyboard.press('Enter');
    await until(async () => message.test(await page.locator(ERROR).textContent()), `localized failure: ${reply}`);
    assert(await page.locator(START).isEnabled(), 'the same file can be retried after an error');
    assert.doesNotMatch(await page.locator(ERROR).textContent(), /fixture upstream/);
    await contains(page);
    await page.locator(START).focus();
  }

  state.reply = 200;
  state.file = zipFile;
  await input.setInputFiles(payload(zipFile));
  await page.keyboard.press('Enter');
  await until(async () => words.progress.test(await page.locator(STATUS).textContent()), 'server progress on POST');
  assert(await page.locator(FILE).isDisabled());
  assert(await page.locator(PROGRESS).isVisible());
  assert.equal(await page.locator(PROGRESS).getAttribute('value'), null);
  await contains(page);
  finish();
  await until(async () => await page.locator(STATUS).textContent() === words.done, 'completed import');
  assert.equal(await page.locator(PROGRESS).isHidden(), true);
  assert.equal(await page.locator(FILE).inputValue(), '');
  assert.equal(await page.locator(ERROR).textContent(), '');
  assert.equal(state.posts, 5);

  state.status = fx.appleBusy;
  await page.reload();
  await openDevices(page);
  await until(async () => words.progress.test(await page.locator(STATUS).textContent()), 'running import recovered on reload');
  assert(await page.locator(START).isDisabled());
  state.failStatus = true;
  await until(async () => words.statusFailed.test(await page.locator(ERROR).textContent()), 'interrupted status check announced');
  assert(await page.locator(PROGRESS).isVisible(), 'a failed GET does not cancel running progress');
  state.failStatus = false;
  const longName = `<b>${'fixture'.repeat(30)}</b>.xml`;
  state.status = { running: null, imports: [
    { ...fx.appleDone, id: fx.appleBusy.running.import_id, filename: longName }, fx.appleDone,
  ] };
  await until(async () => await page.locator(STATUS).textContent() === words.done, 'recovered import completion');
  assert.equal(await historyRow.locator('.device-name').textContent(), longName);
  assert.equal(await historyRow.locator('b').count(), 0);
  assert.equal(await page.locator(ERROR).textContent(), '');
  assert(state.gets >= 5, 'polls were served independently of the POST');
  await contains(page);
}

async function checkShortPhone(browser) {
  const page = await browser.newPage({ viewport: { width: 320, height: 256 }, hasTouch: true });
  const problems = [];
  try {
    await mock(page, BASE, problems, 'apple');
    await page.goto(BASE);
    await openDevices(page);
    // The device list comes first; the importer is a module of its own. Until it has drawn its
    // history its file input is hidden, so it takes no focus and a chosen file enables nothing.
    await page.locator(HISTORY).getByRole('listitem').first().waitFor();
    const start = page.locator(START);
    const file = page.locator(FILE);
    await file.setInputFiles({ name: 'fixture.xml', mimeType: 'application/xml', buffer: Buffer.from(XML) });
    await file.focus();
    await page.keyboard.press('Tab');
    assert.equal(await start.evaluate(el => el === document.activeElement), true);
    const group = await page.locator('[data-group="devices"]').boundingBox();
    const button = await start.boundingBox();
    assert(button.y >= group.y && button.y + button.height <= group.y + group.height,
      'the short page allows the whole import button to scroll into view');
    await contains(page);
    assert.deepEqual(problems, []);
  } finally { await page.close(); }
}

async function openAppleReport(page, readStatus) {
  await page.route('**/api/apple/status', route => route.fulfill({ json: readStatus() }));
  await page.goto(BASE);
  await openDevices(page);
}

async function checkSkippedHistory(page, lang) {
  const status = { ...fx.appleStatus, imports: [
    { ...fx.appleDone, id: 91, summary: { format: 'zip', xml_bytes: 5120, skipped: 7,
      normalize: { inserted: 20, updated: 0, unchanged: 3, skipped: 1234 } } },
    { ...fx.appleDone, id: 90, summary: { format: 'zip' } },
    { ...fx.appleDone, id: 89, summary: { format: 'xml', skipped: 0 } },
  ] };
  await openAppleReport(page, () => status);
  const rows = page.locator(HISTORY).getByRole('listitem');
  await rows.nth(2).waitFor();
  assert.equal(await rows.count(), 3);
  const [present, absent, zero] = await rows.locator('.device-meta').allTextContents();
  assert.match(present, lang === 'tr' ? /7 öğe atlandı/ : /7 elements skipped/);
  assert.match(present, lang === 'tr' ? /1\.234 kayıt ölçümlere işlenmedi \(ham arşivde saklı\)/ : /1,234 records not turned into measurements \(kept in the raw archive\)/);
  assert.doesNotMatch(absent, /atlandı|skipped|işlenmedi|not turned/);
  assert.match(zero, lang === 'tr' ? /0 öğe atlandı/ : /0 elements skipped/);
  assert.doesNotMatch(zero, /işlenmedi|not turned/);
}

async function checkRunningSkippedHistory(page, lang) {
  await openAppleReport(page, () => fx.appleBusy);
  const row = page.locator(HISTORY).getByRole('listitem').first();
  await row.waitFor();
  assert.equal(await row.locator('.dot').textContent(), lang === 'tr' ? 'Sürüyor' : 'In progress');
  assert.doesNotMatch(await row.locator('.device-meta').textContent(), /atlandı|skipped|işlenmedi|not turned/);
}

const RECEIPTS = [
  { status: 'done', finished_at: '2026-10-16T15:05:00Z', error: null,
    summary: { accepted: 48, invalid: 2, skipped: 5, normalization_skipped: 11 } },
  { status: 'failed', finished_at: '2026-10-16T14:40:00Z', error: 'format', summary: { accepted: 0, invalid: 1 } },
  { status: 'done', finished_at: '2026-10-16T14:10:00Z', error: null, summary: {} },
];

async function checkReceiverReceipts(page, lang) {
  const status = { ...fx.appleStatus, receiver: RECEIPTS, pending_payloads: 3 };
  await openAppleReport(page, () => status);
  await page.locator('#apple-receiver').waitFor();
  const isTurkish = lang === 'tr';
  assert.equal(await page.locator('#apple-receiver-title').textContent(), isTurkish ? 'Telefon alıcısı' : 'Phone receiver');
  const last = page.locator('#apple-receiver-last');
  assert.match(await last.textContent(), isTurkish ? /^Son alım:\s+\S/ : /^Last delivery:\s+\S/);
  assert.equal(await last.locator('time').getAttribute('datetime'), RECEIPTS[0].finished_at);
  const pending = page.locator('#apple-receiver-pending');
  assert(await pending.isVisible());
  assert.equal(await pending.textContent(), isTurkish ? '3 alım işlenmeyi bekliyor' : '3 deliveries waiting to be processed');

  const rows = page.locator('#apple-receiver-list').getByRole('listitem');
  assert.equal(await rows.count(), 3);
  const dates = await rows.locator('time').evaluateAll(times => times.map(time => time.getAttribute('datetime')));
  assert.deepEqual(dates, RECEIPTS.map(row => row.finished_at));
  const [received, failed, legacy] = await rows.all();
  assert.equal(await received.locator('.dot.good').textContent(), isTurkish ? 'Tamamlandı' : 'Complete');
  const receivedText = await received.textContent();
  for (const phrase of isTurkish ? ['48 kayıt alındı', '2 hatalı parça', '5 öğe atlandı', '11 kayıt ölçümlere işlenmedi']
    : ['48 records received', '2 malformed parts', '5 elements skipped', '11 records not turned into measurements']) {
    assert(receivedText.includes(phrase), phrase);
  }
  assert.equal(await failed.locator('.dot.bad').textContent(), isTurkish ? 'Başarısız' : 'Failed');
  const failedText = await failed.textContent();
  for (const phrase of isTurkish ? ['0 kayıt alındı', '1 hatalı parça', 'Gövde okunamadı']
    : ['0 records received', '1 malformed parts', 'The body could not be read']) {
    assert(failedText.includes(phrase), phrase);
  }
  assert.equal(await legacy.locator('.dot.good').textContent(), isTurkish ? 'Tamamlandı' : 'Complete');
  assert.equal(await legacy.locator('.device-meta').count(), 0);
  assert.doesNotMatch(await legacy.textContent(), /kayıt alındı|received/);
  await contains(page);

  status.pending_payloads = 1;
  await page.reload();
  await openDevices(page);
  await pending.waitFor();
  assert.equal(await pending.textContent(), isTurkish ? '1 alım işlenmeyi bekliyor' : '1 delivery waiting to be processed');
}

async function checkReceiverVisibility(page, lang) {
  let status = { ...fx.appleStatus };
  const block = page.locator('#apple-receiver');
  const firstImport = page.locator(HISTORY).getByRole('listitem').first();
  const painted = () => firstImport.isVisible();
  await openAppleReport(page, () => status);
  await until(painted, 'status with an empty receiver');
  assert(await block.isHidden());
  assert.doesNotMatch(await page.locator('body').innerText(), /Telefon alıcısı|Phone receiver/);
  await contains(page);

  status = { running: fx.appleStatus.running, imports: fx.appleStatus.imports };
  await page.reload();
  await openDevices(page);
  await until(painted, 'status without receiver fields');
  assert(await block.isHidden());
  await contains(page);

  status = { ...fx.appleStatus, pending_payloads: 2 };
  await page.reload();
  await openDevices(page);
  await until(painted, 'status with pending deliveries only');
  assert(await block.isVisible());
  const isTurkish = lang === 'tr';
  assert.equal(await page.locator('#apple-receiver-title').textContent(), isTurkish ? 'Telefon alıcısı' : 'Phone receiver');
  const pending = page.locator('#apple-receiver-pending');
  assert(await pending.isVisible());
  assert.equal(await pending.textContent(), isTurkish ? '2 alım işlenmeyi bekliyor' : '2 deliveries waiting to be processed');
  assert(await page.locator('#apple-receiver-list').isHidden());
  assert(await page.locator('#apple-receiver-last').isHidden());
}

async function checkReceiverErrorText(page, lang) {
  const status = { ...fx.appleStatus, receiver: [{ ...RECEIPTS[1], error: 'unknown', summary: {} }] };
  await openAppleReport(page, () => status);
  const meta = page.locator('#apple-receiver-list .device-meta');
  await meta.waitFor();
  assert.equal(await meta.textContent(), lang === 'tr' ? 'Alım işlenemedi' : 'The delivery could not be processed');
  assert.equal(await meta.locator('span *').count(), 0);
}

const PACKAGE = '#apple-package';
const PACKAGE_ROWS = '#apple-package-members .device-row';
const DIGEST = '0123456789abcdef'.repeat(4);
const PACKAGE_ID = 91;
const REPEAT = { import_id: 90, started_at: '2001-02-03T14:00:00Z', count: 2 };
const ZIP_PACKAGE = {
  sha256: DIGEST, byte_size: 2048, format: 'zip', member_list: 'complete',
  member_count: 250, members_listed: 250, skipped_members: { route: 248, ecg: 1, other: 0 }, previous: REPEAT,
};
const MEMBER_SIZES = { compressed_size: 128, uncompressed_size: 1536 };
const ZIP_MEMBERS = [
  { ...MEMBER_SIZES, name: 'fixture-export.xml', kind: 'main' },
  { ...MEMBER_SIZES, name: 'electrocardiograms/fixture-ecg.csv', kind: 'ecg' },
  ...Array.from({ length: 248 }, (_, index) => ({ ...MEMBER_SIZES, name: `<b>fixture-route-${index}</b>.gpx`, kind: 'route' })),
];

function packageReceipt(pkg, id = PACKAGE_ID) {
  return { ...fx.appleDone, id, package: pkg };
}

function packageButton(page, id = PACKAGE_ID) {
  return page.locator(`${HISTORY} button[data-import-id="${id}"]`);
}

async function mockPackage(page, reply) {
  await page.route('**/api/apple/imports/*/package*', route => {
    const request = route.request();
    const url = new URL(request.url());
    assert.equal(request.method(), 'GET');
    assert.equal(url.search, '?limit=200');
    return route.fulfill(reply(Number(url.pathname.split('/')[4])));
  });
}

function zipPackagePage(id, pkg, members = []) {
  return { json: { import_id: id, status: 'done', package: pkg, offset: 0, limit: 200, members: members.slice(0, 200) } };
}

async function checkPackageLine(page, lang) {
  let requests = 0;
  await mockPackage(page, id => {
    requests++;
    return zipPackagePage(id, ZIP_PACKAGE, ZIP_MEMBERS);
  });
  await openAppleReport(page, () => ({ ...fx.appleStatus, imports: [packageReceipt(ZIP_PACKAGE), packageReceipt(null, 90)] }));
  const rows = page.locator(`${HISTORY} .device-row`);
  await rows.nth(1).waitFor();
  const [present, absent] = await rows.all();
  const button = packageButton(page);
  assert.equal(await button.textContent(), lang === 'tr' ? 'İçeriği göster' : 'Show contents');
  assert.equal(await button.getAttribute('aria-controls'), 'apple-package');
  assert.equal(await present.locator('.apple-package-line > span').first().textContent(), lang === 'tr'
    ? 'SHA-256 0123456789ab… · 250 üye · Alınmadı: 248 rota, 1 EKG'
    : 'SHA-256 0123456789ab… · 250 members · Not imported: 248 routes, 1 ECGs');
  assert.match(await present.locator('.apple-package-repeat').textContent(), lang === 'tr'
    ? /Aynı dosya daha önce 2 kez yüklendi \(ilk: .*2001/ : /The same file was uploaded 2 times before \(first: .*2001/);
  assert.equal(await absent.locator('.apple-package-line').count(), 0);
  assert.equal(await page.locator(PACKAGE).isHidden(), true);
  assert.equal(requests, 0, 'member names are fetched only on demand');
  await contains(page);
}

async function checkPackageMembers(page, lang) {
  await mockPackage(page, id => {
    assert.equal(id, PACKAGE_ID);
    return zipPackagePage(id, ZIP_PACKAGE, ZIP_MEMBERS);
  });
  await openAppleReport(page, () => ({ ...fx.appleStatus, imports: [packageReceipt(ZIP_PACKAGE)] }));
  const button = packageButton(page);
  await button.click();
  const rows = page.locator(PACKAGE_ROWS);
  await rows.first().waitFor();
  const tr = lang === 'tr';
  assert.equal(await page.locator('#apple-package-title').textContent(), tr ? 'Dosya içeriği' : 'File contents');
  assert.equal(await page.locator('#apple-package-digest code').textContent(), DIGEST);
  assert.match(await page.locator('#apple-package-digest').textContent(), /· 2 KiB · ZIP$/);
  assert.equal(await rows.count(), 200);
  assert.equal(await page.locator('#apple-package-more').textContent(), tr
    ? '50 üye daha burada gösterilmiyor.' : '50 more members are not shown here.');
  assert.deepEqual((await rows.locator('.apple-member-state').allTextContents()).slice(0, 3), tr
    ? ['İçe aktarıldı', 'Alınmadı', 'Alınmadı'] : ['Imported', 'Not imported', 'Not imported']);
  assert.equal(await rows.nth(1).locator('.device-meta').textContent(), tr
    ? 'EKG · 1,5 KiB · sıkıştırılmış 128 B' : 'ECG · 1.5 KiB · 128 B compressed');
  assert.equal(await rows.nth(2).locator('bdi').textContent(), ZIP_MEMBERS[2].name);
  assert.equal(await rows.nth(2).locator('b').count(), 0);
  await contains(page);
  await button.click();
  assert.equal(await page.locator(PACKAGE).isHidden(), true);
  assert.equal(await rows.count(), 0);
}

async function checkPackageStates(page, lang) {
  const tr = lang === 'tr';
  const cases = [
    [{ ...ZIP_PACKAGE, member_list: 'capped', member_count: 10_001, members_listed: 10_000,
      skipped_members: { route: 9999, ecg: 1, other: 0 } }, tr ? /Toplam 10\.001 üyeden 10\.000/ : /10,000 of 10,001 members/],
    [{ ...ZIP_PACKAGE, member_list: 'too_large' }, tr ? /kaydedilemeyecek kadar uzun/ : /too long to record/],
    [{ ...ZIP_PACKAGE, member_list: 'unreadable' }, tr ? /ZIP üye listesi okunamadı/ : /ZIP member list could not be read/],
    [{ ...ZIP_PACKAGE, member_list: 'none', format: 'xml' }, tr ? /Tek XML dosyası/ : /A single XML file/],
  ];
  const imports = cases.map(([pkg], index) => packageReceipt(index === 0 ? pkg
    : { ...pkg, member_count: null, members_listed: 0, skipped_members: {} }, PACKAGE_ID + index));
  await mockPackage(page, id => zipPackagePage(id, imports[id - PACKAGE_ID].package, id === PACKAGE_ID ? ZIP_MEMBERS : []));
  await openAppleReport(page, () => ({ ...fx.appleStatus, imports }));
  for (const [index, [, message]] of cases.entries()) {
    await packageButton(page, PACKAGE_ID + index).click();
    const note = page.locator('#apple-package-note');
    await until(async () => await note.isVisible() && message.test(await note.textContent()), 'package state');
    assert.equal(await page.locator(PACKAGE_ROWS).count(), index === 0 ? 200 : 0);
    assert.equal(await page.locator('#apple-package-digest code').textContent(), DIGEST);
    await contains(page);
  }
}

async function checkKnownUpload(page, lang) {
  await page.route('**/api/apple/import', route => {
    assert.equal(route.request().method(), 'POST');
    return route.fulfill({ json: packageReceipt(ZIP_PACKAGE) });
  });
  await openAppleReport(page, () => fx.appleStatus);
  await page.locator(FILE).setInputFiles({ name: 'fixture.zip', mimeType: 'application/zip', buffer: Buffer.from(ZIP) });
  await page.locator(START).click();
  const message = lang === 'tr' ? /^İçe aktarma tamamlandı\. Aynı dosya daha önce yüklenmişti \(ilk: .*2001/
    : /^Import complete\. The same file was uploaded before \(first: .*2001/;
  await until(async () => message.test(await page.locator(STATUS).textContent()), 'repeat upload receipt');
  await contains(page);
}

async function checkPackageFailure(page, lang) {
  await mockPackage(page, () => ({ status: 503, json: { detail: 'fixture-sensitive-name.gpx' } }));
  await openAppleReport(page, () => ({ ...fx.appleStatus, imports: [packageReceipt(ZIP_PACKAGE)] }));
  await packageButton(page).click();
  const note = page.locator('#apple-package-note');
  await note.waitFor();
  assert.equal(await note.textContent(), lang === 'tr' ? 'Dosya içeriği alınamadı.' : 'Could not load the file contents.');
  assert.equal(await page.locator('#apple-package-digest').textContent(), '');
  assert.equal(await page.locator(PACKAGE_ROWS).count(), 0);
  await contains(page);
}

const appleStatusChecks = [
  ['apple-import: skipped counts in history', checkSkippedHistory],
  ['apple-import: skipped counts absent for a running import', checkRunningSkippedHistory],
  ['apple-import: receiver receipts', checkReceiverReceipts],
  ['apple-import: receiver hidden when nothing to show', checkReceiverVisibility],
  ['apple-import: receiver text is not interpreted as markup', checkReceiverErrorText],
  ['apple-import: package line and repeat notice', checkPackageLine],
  ['apple-import: member list marks routes and ECG as not imported', checkPackageMembers],
  ['apple-import: package states capped, too large, unreadable and XML', checkPackageStates],
  ['apple-import: upload of a known file says so', checkKnownUpload],
  ['apple-import: package load failure', checkPackageFailure],
];

run(async () => {
  const browser = await launch();
  try {
    for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
      for (const lang of ['tr', 'en']) {
        for (const selected of [false, true]) {
          const context = await browser.newContext({ viewport, hasTouch: viewport.width < 600, timezoneId: 'UTC' });
          try {
            await context.addInitScript(language => localStorage.setItem('healthos.language', language), lang);
            const page = await context.newPage();
            const assets = [], problems = [];
            page.on('pageerror', error => problems.push(error.message));
            page.on('request', request => {
              const path = new URL(request.url()).pathname;
              if (/apple-import[^/]*\.(js|css)$|\/api\/apple\//.test(path)) assets.push(path);
            });
            await mock(page, BASE, problems, selected ? 'apple' : 'apple-off');
            if (selected) await checkOn(page, lang, assets);
            else await checkOff(page, assets);
            assert.deepEqual(problems, []);
          } finally { await context.close(); }
        }
        console.log(`PASS ${viewport.width}x${viewport.height} ${lang}: Apple selection, upload and status recovery`);
        for (const [name, check] of appleStatusChecks) {
          const page = await browser.newPage({ viewport, hasTouch: viewport.width < 600, timezoneId: 'UTC' });
          const problems = [];
          try {
            await page.addInitScript(language => localStorage.setItem('healthos.language', language), lang);
            page.on('pageerror', error => problems.push(error.message));
            await mock(page, BASE, problems, 'apple');
            await check(page, lang);
            await contains(page);
            assert.deepEqual(problems, []);
          } finally { await page.close(); }
          console.log(`PASS ${viewport.width}x${viewport.height} ${lang}: ${name}`);
        }
      }
    }
    await checkShortPhone(browser);
    console.log('PASS 320x256: the import action fits inside the scrollable Devices group');
  } finally { await browser.close(); }
});
