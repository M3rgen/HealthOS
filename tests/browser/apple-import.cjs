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
      }
    }
    await checkShortPhone(browser);
    console.log('PASS 320x256: the import action fits inside the scrollable Devices group');
  } finally { await browser.close(); }
});
