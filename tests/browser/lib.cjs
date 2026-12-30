// Shared helpers for tests/browser/*.cjs. Synthetic fixtures only; no live account records.
//
// Every check targets one frontend URL, HEALTHOS_TEST_URL (default http://127.0.0.1:5174, a
// Vite server you started yourself). `cd frontend && npm run test:browser` starts its own Vite
// server on a free port and sets it for you. Screenshots go to frontend/.test-output/ (gitignored)
// or HEALTHOS_TEST_OUTPUT. A check that cannot run here exits with SKIP_CODE after printing why.
const fs = require('node:fs');
const path = require('node:path');

const FRONTEND = path.join(__dirname, '../../frontend');

// Resolve Playwright from frontend/node_modules so a check also runs without NODE_PATH.
function requirePlaywright() {
  try { return require('playwright'); } catch {
    return require(require.resolve('playwright', { paths: [FRONTEND] }));
  }
}
const engines = requirePlaywright(), { chromium } = engines;
const { CLASSIC_SCROLLBARS } = require('../../frontend/preview/scrollbar-style.cjs');

const BASE = (process.env.HEALTHOS_TEST_URL || 'http://127.0.0.1:5174').replace(/\/$/, '');
const OUTPUT = process.env.HEALTHOS_TEST_OUTPUT || path.join(FRONTEND, '.test-output');
const SKIP_CODE = 77;

// Slow machines (CI runners have no GPU and few cores):
//   HEALTHOS_TEST_STEP_TIMEOUT_MS=60000  Playwright's per-action/wait timeout (default 30000)
// CI-like slowness on a fast machine (both optional):
//   HEALTHOS_TEST_CPU_THROTTLE=4   every page runs with Chromium CPU throttling (CDP rate 4)
//   HEALTHOS_TEST_SWIFTSHADER=1    software WebGL (ANGLE/SwiftShader), as on GPU-less CI runners
const STEP_TIMEOUT = Number(process.env.HEALTHOS_TEST_STEP_TIMEOUT_MS || 30_000);
const THROTTLE = Number(process.env.HEALTHOS_TEST_CPU_THROTTLE || 0);
const SWIFTSHADER = process.env.HEALTHOS_TEST_SWIFTSHADER === '1';
// The 3D figure loads and renders at its real size in every check, but its animation (on by
// default) keeps redrawing the WebGL scene. Without a GPU that starves the page, and input events
// and rAF-polled waits queue behind each frame. So it starts switched off, as a stored preference
// would; checks of the animation switch it on, and HEALTHOS_TEST_MODEL_MOTION=1 keeps it on.
const MODEL_MOTION = process.env.HEALTHOS_TEST_MODEL_MOTION === '1';
// HEALTHOS_TEST_THEME=kobalt runs any check under that theme, as a browser that stored it would
// open the page. Without it a check sees the default theme, Nil. The sheet comes from the runner's
// stand-in backend, whatever the check's own catch-all mock says to other addresses.
const THEME = process.env.HEALTHOS_TEST_THEME || '';
async function passThemes(page) {
  if (!THEME) return;
  const route = page.route.bind(page);
  page.route = async (url, ...rest) => {
    await route(url, ...rest);
    if (url === '**/*') await route('**/api/themes/**', own => own.continue()); // The last route is asked first.
  };
}

// WebKit reports a request that a reload or a closed page cuts off as an error of the page.
const CUT_OFF = /due to access control checks\.$/;
function withoutCutOffs(page) {
  if (ENGINE !== 'webkit') return;
  const on = page.on.bind(page);
  page.on = (type, listener) => on(type, type !== 'pageerror' ? listener : error => { if (!CUT_OFF.test(error.message)) listener(error); });
}

async function throttle(page) {
  if (THROTTLE <= 1) return;
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Emulation.setCPUThrottlingRate', { rate: THROTTLE });
}

// HEALTHOS_TEST_ENGINE=webkit (or firefox) runs a check in another engine; `npx playwright install webkit` fetches it.
// Every browser on an iPhone is WebKit. Which checks run in all three: docs/DEVELOPMENT.md.
const ENGINE = process.env.HEALTHOS_TEST_ENGINE || 'chromium';

/** Playwright's bundled Chromium (headless shell), or the chosen engine; no system browser channel. */
async function launch(options = {}) {
  const args = [CLASSIC_SCROLLBARS, ...(options.args || []), ...(SWIFTSHADER ? ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'] : [])];
  const browser = ENGINE === 'chromium' ? await chromium.launch({ headless: true, ...options, args }) : await engines[ENGINE].launch({ headless: true });
  // Apply per-page settings to every page, whether opened by browser.newPage or context.newPage.
  const newContext = browser.newContext.bind(browser);
  // Without a stored choice the interface follows the browser's language (i18n/index.js); the
  // checks are written against the Turkish page, so a context is tr-TR unless a check names one.
  browser.newContext = async ({ isMobile, ...contextOptions } = {}) => {
    if (isMobile && ENGINE !== 'firefox') contextOptions.isMobile = true; // Firefox knows no such option.
    const context = await newContext({ locale: 'tr-TR', ...contextOptions });
    context.setDefaultTimeout(STEP_TIMEOUT);
    if (!MODEL_MOTION) await context.addInitScript(() => {
      try { if (localStorage.getItem('healthos.motion') === null) localStorage.setItem('healthos.motion', 'false'); } catch { /* no storage */ }
    });
    if (THEME) await context.addInitScript(theme => {
      try { if (localStorage.getItem('healthos.appearance') === null) localStorage.setItem('healthos.appearance', JSON.stringify({ theme })); } catch { /* no storage */ }
    }, THEME);
    const newPage = context.newPage.bind(context);
    context.newPage = async () => { const page = await newPage(); withoutCutOffs(page); await throttle(page); await passThemes(page); return page; };
    return context;
  };
  browser.newPage = async (contextOptions) => {
    const context = await browser.newContext(contextOptions);
    const page = await context.newPage();
    // Like Playwright's own browser.newPage: closing the page closes its private context.
    const close = page.close.bind(page);
    page.close = async (closeOptions) => { await close(closeOptions); await context.close(); };
    return page;
  };
  return browser;
}

/** Path for a screenshot under the gitignored output directory. */
function shot(name) {
  fs.mkdirSync(OUTPUT, { recursive: true });
  return path.join(OUTPUT, name);
}

/** Polls a test-side condition (e.g. a mock's call counter) until it holds; fails after STEP_TIMEOUT. */
async function until(condition, message, timeout = STEP_TIMEOUT) {
  for (const deadline = Date.now() + timeout; !(await condition());) {
    if (Date.now() > deadline) throw new Error(`${message} (not met within ${timeout} ms)`);
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}

function skip(reason) {
  console.log(`SKIP: ${reason}`);
  process.exit(SKIP_CODE);
}

/** Runs an async check; any thrown error fails the process. */
function run(main) {
  main().catch((error) => { console.error(error); process.exit(1); });
}

/**
 * ≤900 px the overview shows one card at a time behind tabs (overview-tabs.js): clicks the tab of
 * `key` (profile, connection, steps, sleep, heart). A no-op where every card is shown.
 */
async function showCard(page, key) {
  const tab = page.locator(`#overview-tab-${key}`);
  if (await tab.isVisible()) await tab.click();
}

/**
 * Narrow or short screens show one Sistem group at a time (status, devices, sync, settings):
 * selects `key` and leaves focus on its tab. A no-op where every group is shown.
 */
async function showSystemGroup(page, key) {
  const tab = page.locator(`#system-tab-${key}`);
  if (!await tab.isVisible()) return;
  await tab.click();
  await page.waitForFunction(id => !document.querySelector(`[data-group="${id}"]`).hidden, key);
  await tab.focus();
}

module.exports = { BASE, ENGINE, OUTPUT, SKIP_CODE, STEP_TIMEOUT, CLASSIC_SCROLLBARS, chromium, launch, shot, skip, run, until, showCard, showSystemGroup };
