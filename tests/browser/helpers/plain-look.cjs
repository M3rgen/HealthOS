// Shared by the two checks of what a theme cannot reach: the steps in the default look (plain-look.cjs) and the
// warnings that stand on the page (standing-notices.cjs). Synthetic fixtures.
const { BASE, shot } = require('../lib.cjs');
const { pluginPage } = require('./plugin-page.cjs');
const { capture, pixels, ratio } = require('./contrast.cjs');
const { sheetOf } = require('./theme-store.cjs');
const { repaintSettled } = require('../../../frontend/preview/shoot.cjs');

const NIL = '#101918';
const PROPOSAL = { type: 'plugin_confirmation', operation_id: 'a'.repeat(43), tool: 'plg_demo__sample_save', arguments: { note: 'Örnek not', days: 3 }, destination: 'local', expires_in: 120 };
const ground = page => page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--page').trim());
const grounded = (page, wanted) => page.waitForFunction(value => getComputedStyle(document.documentElement).getPropertyValue('--page').trim() === value, wanted);

/** A page with a stored theme; `css` stands in for that theme's sheet. */
async function open(browser, [width, height], theme, css) {
  const opened = await pluginPage(browser, { width, height, en: false }), { page } = opened;
  if (theme) {
    if (css) await page.route(sheetOf(theme), route => route.fulfill({ contentType: 'text/css', body: css }));
    await page.route('**/api/settings/appearance', route => route.fulfill({ json: { selection: { theme }, updated_at: null } }));
    await page.addInitScript(id => localStorage.setItem('healthos.appearance', JSON.stringify({ theme: id })), theme);
  }
  await page.routeWebSocket(/\/api\/codex\/chat$/, ws => {
    ws.send(JSON.stringify({ type: 'ready', model: 'örnek', effort: 'medium' }));
    ws.onMessage(() => ws.send(JSON.stringify(PROPOSAL)));
  });
  await page.route('**/api/umay/plugin-confirmations', route => route.fulfill({ json: { confirmed: true } }));
  return opened;
}
async function overview(page) {
  await page.goto(BASE);
  await page.waitForFunction(() => document.querySelectorAll('#history-rows tr').length === 7 && 'appearanceSynced' in document.documentElement.dataset);
}
async function ask(page) {
  await page.locator('#assistant-open').click();
  await page.locator('#assistant-input:not([disabled])').fill('Örnek soru');
}
async function propose(page) {
  await page.locator('#assistant-send').click();
  await page.locator('.chat-confirmation button').waitFor();
}
/** In the page: every style and box of a step, and where clicks on and beside its controls land. */
function inspect(el) {
  const style = (node, part) => {
    const s = getComputedStyle(node, part);
    return [s.color, s.backgroundColor, s.fontSize, s.fontFamily, s.letterSpacing, s.textShadow, s.boxShadow, s.filter, s.opacity, s.visibility, s.content, s.position].join(' | ');
  };
  const box = node => { const b = node.getBoundingClientRect(); return { left: b.left, top: b.top, right: b.right, bottom: b.bottom, width: b.width, height: b.height }; };
  const all = [el, ...el.querySelectorAll('*')];
  const own = all.filter(node => node.matches('button, p, pre, strong, .notice-text')).filter(node => {
    const b = box(node);
    return b.width && b.height && b.top >= 0 && b.bottom <= innerHeight;
  });
  const hit = (b, part, y) => document.elementFromPoint(b.left + b.width * part, y);
  // Another part of the same step on top of this one, or a button that takes clicks above its own edge.
  const covered = own.filter(node => [.1, .5, .9].some(part => { const top = hit(box(node), part, box(node).top + box(node).height / 2); return top && el.contains(top) && !node.contains(top); }));
  const grown = own.filter(node => node.matches('button') && node.contains(hit(box(node), .5, box(node).top - 12)));
  return {
    styles: all.map(node => [node.tagName, style(node), style(node, '::before'), style(node, '::after'), ...['left', 'top', 'width', 'height'].map(side => Math.round(box(node)[side]))].join(' ')),
    covered: covered.length, grown: grown.length, controls: own.length, box: ['left', 'top', 'right', 'bottom'].map(side => Math.floor(box(el)[side])),
  };
}
/** The colour painted most: a step's ground. One fixed place will not do, a letter may stand there. */
function commonest(painted) {
  const times = new Map();
  for (const pixel of painted) times.set(pixel.join(), (times.get(pixel.join()) ?? 0) + 1);
  return [...times].reduce((most, each) => (each[1] > most[1] ? each : most))[0].split(',').map(Number);
}
/** `inset` leaves out a box's rounded corners, where the page behind it shows. */
async function look(page, selector, inset = 0) {
  await page.mouse.move(1, 1);
  await page.locator(selector).first().evaluate(el => el.scrollIntoView({ block: 'nearest' }));
  const seen = await page.locator(selector).first().evaluate(inspect);
  const { width, height } = page.viewportSize(), at = await capture(page), [left, top, right, bottom] = seen.box;
  const painted = [];
  const from = Math.max(0, left) + inset, to = Math.min(width, right) - inset;
  for (let y = Math.max(0, top) + inset; y < Math.min(height, bottom) - inset; y++) for (let x = from; x < to; x++) painted.push(at(x, y));
  const under = inset ? painted[0] : commonest(painted);
  return { ...seen, painted, contrast: painted.reduce((most, pixel) => Math.max(most, ratio(pixel, under)), 1) };
}
/** Pixels further apart than the rasteriser's own rounding. */
const differing = (a, b) => (a.length === b.length ? a.filter((pixel, i) => pixel.some((value, c) => Math.abs(value - b[i][c]) > 8)).length : Infinity);

/** Repainted first: a page that has just moved can keep a few edge pixels of an earlier frame, and stills are compared. */
async function still(page, name) {
  await page.mouse.move(1, 1);
  await page.waitForTimeout(500);
  await repaintSettled(page);
  return page.screenshot({ path: shot(`plain-${name}.png`) });
}

/** Two whole stills of one size show the same page. */
function same(one, other, { width, height }) {
  const [a, b] = [pixels(one), pixels(other)], all = Array.from({ length: width * height }, (_, i) => [i % width, Math.floor(i / width)]);
  return differing(all.map(([x, y]) => a(x, y)), all.map(([x, y]) => b(x, y))) === 0;
}

module.exports = { NIL, ground, grounded, open, overview, ask, propose, look, differing, still, same };
