// Every browser the checks and the screenshot tool start must lay a page out the same whatever scrollbar
// style macOS reports: overlay without a mouse, classic with one (frontend/preview/scrollbar-style.cjs).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { CLASSIC_SCROLLBARS, chromium, launch, run } = require('./lib.cjs');
const { LAUNCH } = require('../../frontend/preview/shoot.cjs');
const FLAG = '--disable-features=';
const WAYS = {
  'the screenshot tool': options => chromium.launch({ ...LAUNCH, ...options }),
  'the checks': options => launch(options),
  'the checks in full Chromium': options => launch({ channel: 'chromium', ...options }),
};

/** A browser's program and every --disable-features list it is started with: Playwright's, then ours. */
async function started(options) {
  const server = await chromium.launchServer({ headless: true, args: [CLASSIC_SCROLLBARS], ...options });
  const { spawnfile, spawnargs } = server.process();
  await server.close();
  return { program: spawnfile, lists: spawnargs.filter(arg => arg.startsWith(FLAG)).map(arg => arg.slice(FLAG.length).split(',')) };
}

/** The gutter of a thin, stable scroller while macOS is set to `style`, for this one browser only. */
async function gutter(open, program, folder, style) {
  // Playwright refuses an argument without a dash, so a launcher adds the preference (AppKit reads
  // `-Key value` arguments as this process's own settings; the user's are not touched).
  const launcher = path.join(folder, style);
  fs.writeFileSync(launcher, `#!/bin/sh\nexec "$HEALTHOS_TEST_CHROMIUM" "$@" -AppleShowScrollBars ${style}\n`, { mode: 0o700 });
  const browser = await open({ executablePath: launcher, env: { ...process.env, HEALTHOS_TEST_CHROMIUM: program } });
  try {
    const page = await browser.newPage();
    await page.setContent('<div style="width:100px;overflow:auto;scrollbar-width:thin;scrollbar-gutter:stable">x</div>');
    return await page.locator('div').evaluate(box => box.offsetWidth - box.clientWidth);
  } finally { await browser.close(); }
}

/** The files that start Chromium themselves, without lib.cjs's launch(). */
function launchSites() {
  return [__dirname, path.join(__dirname, 'helpers'), path.join(__dirname, '../../frontend/preview')]
    .flatMap(folder => fs.readdirSync(folder).filter(name => name.endsWith('.cjs')).map(name => path.join(folder, name)))
    .filter(file => /chromium\.launch/.test(fs.readFileSync(file, 'utf8')));
}

run(async () => {
  const sites = launchSites();
  assert.ok(sites.length >= 3, 'the search finds the known launch sites');
  assert.deepEqual(sites.filter(file => !fs.readFileSync(file, 'utf8').includes('CLASSIC_SCROLLBARS')), [], 'files that start Chromium without CLASSIC_SCROLLBARS');
  const shell = await started({}), full = await started({ channel: 'chromium' });
  // Chromium uses the last list alone.
  for (const { lists } of [shell, full]) assert.deepEqual(lists[0].filter(name => !lists.at(-1).includes(name)), [],
    'features Playwright disables and our list would turn back on');
  console.log('PASS every feature Playwright disables stays disabled');
  if (process.platform !== 'darwin') { console.log('INFO only macOS changes the scrollbar style while a browser runs'); return; }
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'healthos-scrollbars-'));
  try {
    for (const [way, open] of Object.entries(WAYS)) {
      const { program } = way.includes('full') ? full : shell;
      const withoutMouse = await gutter(open, program, folder, 'WhenScrolling'), withMouse = await gutter(open, program, folder, 'Always');
      assert.ok(withMouse > 0, `${way}: classic scrollbars take room`);
      assert.equal(withoutMouse, withMouse, `${way}: the gutter follows the scrollbar style of the system`);
    }
  } finally { fs.rmSync(folder, { recursive: true, force: true }); }
  console.log(`PASS the same gutter with overlay and with classic system scrollbars: ${Object.keys(WAYS).join(', ')}`);
});
