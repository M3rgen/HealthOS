// Synthetic data. Text and controls meet WCAG AA in the default theme and in every theme of themes/, the light one included:
// 4.5:1 for text (3:1 when large), 3:1 for control borders and focus rings, measured against what is
// painted behind them (helpers/contrast.cjs); rings for every kind of control in each of its states.
// Sizes: a desktop, a phone and, for the overview and Sistem, the phone on its side.
// On each page the elements listed here must be on screen, so an audit can never pass by looking at an empty page. Also: `color-scheme` follows the
// theme, and a plugin's ShadowRoot receives the theme's tokens. The figure's own controls are part of it:
// its regions, their trend card and the 60-day change view.
const assert = require('node:assert/strict');
const fx = require('../../frontend/preview/fixtures.cjs');
const { installed } = require('../../frontend/preview/installed-themes.cjs');
const { BASE, launch, run, showCard, showSystemGroup } = require('./lib.cjs');
const { auditText, auditFocus, auditRings, auditBorders, ratio, capture } = require('./helpers/contrast.cjs');
const { auditTokens } = require('./helpers/contrast-tokens.cjs');
const { server, mockPlan } = require('./helpers/plan.cjs');
const { pluginPage } = require('./helpers/plugin-page.cjs');

const THEMES = ['nil', ...installed()];
const only = process.env.HEALTHOS_TEST_THEME;

// Every kind of control whose focus ring is measured, by the sizes that show it (names: auditRings). The views
// must measure exactly these, in every theme: a kind that is no longer measured at one size fails the check, and
// a new kind fails it until it is written here.
/** @type {[string, string[]][]} */
const RINGS = [
  ['desktop phone short', [
    'a brand', 'a button [outline]', 'button assistant-launcher [aria-expanded=false]', 'button baseline-mark', 'button button [outline]',
    'button button [primary]', 'button explanation-number', 'button header-date [aria-expanded=false]', 'button history-handle [aria-expanded=false]',
    'button icon-button', 'button measurement', 'button metric-open', 'button nav-button', 'button nav-button [active aria-current=page]',
    'button profile-height', 'button profile-muscle', 'button profile-sex [aria-expanded=false]', 'button profile-weight',
    'button region-zone [aria-expanded=false]', 'div system-group', 'div table-scroll', 'select language', 'select timezone', 'summary device-status-note',
  ]],
  ['desktop phone', [
    'a text-link', 'button assistant-icon', 'button body-review-open', 'button button [outline aria-expanded=false]', 'button button [primary aria-current=true]',
    'button calendar-control', 'button calendar-day [aria-pressed=false]', 'button calendar-day [outside-month aria-pressed=false]',
    'button calendar-day [selected is-today aria-pressed=true aria-current=date]', 'button calendar-today', 'button header-date [aria-expanded=true]',
    'button history-handle [aria-expanded=true]', 'button metric-history-pages', 'button metric-history-pages [aria-current=page]',
    'button metric-history-tabs [aria-pressed=false]', 'button metric-history-tabs [aria-pressed=true]', 'button profile-sex [aria-expanded=true]',
    'button profile-sex-options [aria-pressed=false]', 'button profile-sex-options [aria-pressed=true]', 'button region-tag',
    'button region-zone [aria-expanded=true]', 'button source-toggle [aria-expanded=false]', 'button theme-card', 'button theme-card [aria-current=true]',
    'button trend-button', 'button trend-button [aria-pressed=false]', 'button trend-button [aria-pressed=true]', 'div appearance-body',
    'div metric-history-content', 'div plan-content', 'div trend-plot', 'div workout-timeline', 'input history-month', 'input measurement-date',
    'input measurement-value', 'input model-motion [checked=false]', 'input model-motion [checked=true]', 'input plan-day', 'input plan-start',
    'input review-track', 'input tile-input', 'input tile-input [checked=false]', 'input tile-input [checked=true]', 'input workout-month',
    'select measurement-metric', 'summary workout-editor', 'textarea assistant-input',
  ]],
  ['phone short', [
    'button overview-tab [aria-selected=false]', 'button overview-tab [aria-selected=true]', 'button system-tab [aria-selected=false]',
    'button system-tab [aria-selected=true]',
  ]],
  ['desktop', [
    'a skip-link', 'button assistant-launcher [aria-expanded=true]', 'button row-action', 'button source-toggle [aria-expanded=true]',
    'button workout-detail-choice [aria-pressed=false]', 'button workout-detail-choice [aria-pressed=true]', 'div workout-charts', 'span source-badge',
  ]],
  ['phone', [
    'div plan-table', 'div workout-detail-body',
  ]],
];
/** @param {string} size */
const ringsOf = size => RINGS.filter(([sizes]) => sizes.split(' ').includes(size)).flatMap(([, kinds]) => kinds).sort();
/** Kinds of control whose ring was measured, by open page. @type {WeakMap<object, Set<string>>} */
const measured = new WeakMap();

/** The end of a size: every kind written for it was measured, and no other. */
async function close(page, theme, size) {
  const kinds = [...(measured.get(page) ?? [])].sort();
  assert.deepEqual(kinds, ringsOf(size), `${theme} ${size}: the kinds of control measured are the ones written in RINGS`);
  console.log(`PASS ${theme} ${size}: focus rings of ${kinds.length} kinds of control`);
  await page.close();
}

const store = (page, theme) => page.addInitScript(id => localStorage.setItem('healthos.appearance', JSON.stringify({ theme: id })), theme);
const go = async (page, name) => { await page.locator(`[data-page="${name}"]`).click(); await page.locator(`#${name}`).waitFor(); };

/** The listed elements are visible, then every visible text on the page is measured. */
async function audit(page, label, listed, options) {
  for (const selector of listed) assert.ok(await page.locator(selector).first().isVisible(), `${label}: ${selector} is on screen`);
  await auditText(page, label, options);
  for (const kind of await auditRings(page, label)) measured.get(page).add(kind);
}
/**
 * An even and an odd table row look different under the pointer: a theme's striping must not hide the
 * hover. The painted pixels are compared, not the styles, because two unequal colours can look the same.
 * The history's first cell stays in place when the table scrolls sideways: it is tinted too, and opaque.
 */
async function rowsShowPointer(page, label, body) {
  for (const parity of ['even', 'odd']) {
    const row = page.locator(`${body} tr:nth-child(${parity}):not(.today-row, .source-alternatives)`).first();
    await row.scrollIntoViewIfNeeded();
    const paint = async () => {
      await row.evaluate(el => Promise.all(el.getAnimations().map(animation => animation.finished)));
      return capture(page);
    };
    await page.locator('.topbar .brand').hover();
    const still = await paint();
    await row.hover();
    const hovered = await paint();
    // Near each cell's edges, clear of its text, and only where the cell itself is what is on screen.
    const points = await row.evaluate(el => [...el.cells].flatMap(cell => {
      const r = cell.getBoundingClientRect();
      return [.05, .5, .95].flatMap(part => [r.top + 4, r.bottom - 4].map(y => [Math.floor(r.left + r.width * part), Math.floor(y)]))
        .filter(([x, y]) => document.elementFromPoint(x, y) === cell);
    }));
    assert.ok(points.length, `${label}: no cell of the ${parity} row to measure`);
    const change = Math.min(...points.map(([x, y]) => ratio(still(x, y), hovered(x, y))));
    assert.ok(change >= 1.05, `${label}: the ${parity} row under the pointer, ${change.toFixed(3)}:1 < 1.05`);
    const sticky = await row.evaluate(el => { const s = getComputedStyle(el.cells[0]); return s.position === 'sticky' ? s.backgroundColor : null; });
    if (sticky) assert.match(sticky, /^rgb\(/, `${label}: the ${parity} row's date covers what scrolls under it`);
    console.log(`PASS ${label}: ${parity} row under the pointer ${change.toFixed(3)}:1`);
  }
}
async function open(browser, theme, viewport) {
  const page = await browser.newPage({ viewport, reducedMotion: 'reduce', timezoneId: 'UTC', deviceScaleFactor: 1 });
  await page.clock.setFixedTime(new Date(fx.NOW));
  await mockPlan(page, server());
  // Days with a second source (the row's toggle), and one workout with a track and no basemap.
  await page.route('**/api/dashboard?**', route => route.fulfill({ json: fx.scenario('sdnn').dashboard(new URL(route.request().url()).searchParams) }));
  await page.route(/\/api\/dashboard\/workouts\?/, route => route.fulfill({ json: fx.workouts(new URL(route.request().url()).searchParams) }));
  await page.route(/\/api\/dashboard\/workouts\/[^/]+\/track/, route => route.fulfill({ json: fx.workoutTrack('w7') }));
  await page.route('**/api/map/tiles.pmtiles', route => route.fulfill({ status: 404, body: '' }));
  await page.route('**/api/profile', route => route.fulfill({ json: { sex: 'male', updated_at: fx.NOW } }));
  await store(page, theme);
  measured.set(page, new Set());
  await page.goto(BASE);
  await page.waitForFunction(() => document.querySelectorAll('#history-rows tr:not(.source-alternatives)').length === 7 && 'appearanceSynced' in document.documentElement.dataset);
  return page;
}
const escape = async (page, id) => { await page.keyboard.press('Escape'); await page.waitForFunction(name => !document.getElementById(name).open, id); };

async function overview(page, label) {
  await audit(page, `${label} overview`, ['.brand-wordmark', '.nav-button.active', '.nav-button:not(.active)', '#header-date', '#profile-title',
    '.measurement label', '#profile-weight', '#add-measurement', '#sync-button', '#service-status', '.steps-card strong', '.sleep-card h2',
    '.heart-card .chart-axis', '#history-table th', '#history-rows td', '.history .good', '#export-button']);
  await auditTokens(page, `${label} colour tokens`);
  await auditBorders(page, '#sync-button, #add-measurement, #export-button');
  await page.keyboard.press('Tab');
  await page.locator('.topbar .brand').focus();
  await auditFocus(page, `${label} brand link`);
}
/** The figure's regions with their trend card, and the 60-day change view. */
async function figure(page, label) {
  await showCard(page, 'profile');
  await page.locator('#body-model[data-model-loaded]').waitFor();
  await page.locator('.region-zone[data-region="steps"]').waitFor();
  for (const region of ['sleep', 'heart', 'steps']) {
    await page.locator(`.region-zone[data-region="${region}"]`).focus();
    await page.keyboard.press('Enter');
    await page.locator('.trend-plot svg').waitFor();
    if (region === 'steps') await page.keyboard.press('ArrowLeft');
    await page.locator('.trend-pin').click();
    await audit(page, `${label} ${region} trend`, ['#body-review-open', '.trend-title', '.trend-plot text', '.trend-close', '.trend-pin[aria-pressed="true"]',
      '.trend-periods [aria-pressed="false"]', '.region-tag[data-locked]', ...(region === 'steps' ? ['.trend-tip'] : [])]);
  }
  await page.locator('.trend-close').click();
  await page.locator('.region-tag').click();
  await page.route('**/api/dashboard/body?*', route => route.fulfill({ status: 503, json: { detail: 'Sentetik hata' } }), { times: 1 });
  await page.locator('#body-review-open').click();
  await page.locator('#body-review[data-state="failed"]').waitFor();
  await audit(page, `${label} change view, failed`, ['#review-title', '.review-message p', '.review-message button']);
  await page.locator('.review-message button').click();
  await page.locator('#body-review[data-state="ready"]').waitFor();
  const days = page.locator('#body-review input');
  for (const [state, day] of [['carried', 60], ['estimated', 37]]) {
    await days.fill(String(day));
    await page.locator(`.review-value[data-state="${state}"]`).first().waitFor();
    await days.scrollIntoViewIfNeeded();
    await audit(page, `${label} change view, ${state}`, ['#review-title', '#body-review [data-act="close"]', '.review-play', '[data-act="first"]',
      `.review-value[data-state="${state}"] b`, '.review-kind', '.review-ticks span', '#review-note']);
  }
  // The slider without text: the chosen part, the rest and the thumb's rim, against the panel above them.
  const at = await days.evaluate(input => { const r = input.getBoundingClientRect(); return { x: r.left + 14, width: r.width - 28, y: r.top + r.height / 2, above: r.top + 2 }; });
  const pixel = await capture(page), thumb = at.x + at.width * 37 / 60;
  for (const [name, x, y] of [['chosen part', at.x + at.width * .2, at.y], ['remaining part', at.x + at.width * .93, at.y], ['thumb', thumb, at.y]]) {
    const value = ratio(pixel(x, y), pixel(x, at.above));
    assert.ok(value >= 3, `${label} change view: the slider's ${name}, ${value.toFixed(2)}:1`);
  }
  await days.press('Escape');
  await page.locator('#body-review').waitFor({ state: 'detached' });
}
async function overlays(page, label) {
  await page.locator('#history-rows .source-toggle').first().click();
  await audit(page, `${label} other sources`, ['.source-toggle[aria-expanded="true"]', '.source-alternatives td']);
  await page.locator('#history-rows .source-toggle').first().click();
  await page.locator('#header-date').click();
  await audit(page, `${label} calendar`, ['#calendar-selected', '.calendar-day.selected', '.calendar-day:disabled', '#calendar-today']);
  await auditBorders(page, '#calendar-today');
  await page.keyboard.press('Escape');
  await showCard(page, 'profile');
  await page.locator('#profile-sex').click();
  await audit(page, `${label} sex menu`, ['.profile-sex-title', '.profile-sex-options button']);
  await page.keyboard.press('Escape');
  await page.locator('#profile-weight').click();
  await audit(page, `${label} measurement form`, ['#measurement-value', '#measurement-save']);
  await auditBorders(page, '#measurement-value, #measurement-metric, #measurement-date');
  await escape(page, 'measurement-dialog');
  for (const metric of ['steps', 'sleep', 'heart']) {
    await showCard(page, metric);
    await page.locator(`.${metric}-card .metric-open`).click();
    await page.locator('#metric-history-days li').first().waitFor();
    await audit(page, `${label} ${metric} history`, ['.metric-history-tabs button[aria-pressed="true"]', '.metric-history-tabs button[aria-pressed="false"]',
      '#metric-history-days strong', '#metric-history-pages [aria-current="page"]']);
    await escape(page, 'metric-history-dialog');
  }
  await page.locator('#history-toggle').press('Enter');
  await page.locator('#history-panel.expanded').waitFor();
  await page.waitForFunction(() => document.querySelectorAll('#history-rows tr:not(.source-alternatives)').length > 7);
  await audit(page, `${label} history sheet`, ['#history-panel.expanded th', '#history-panel.expanded #history-rows td', '.history-months input']);
  await rowsShowPointer(page, `${label} history sheet`, '#history-panel.expanded #history-rows');
  await page.locator('#history-toggle').press('Enter');
}
async function pages(page, label) {
  await go(page, 'measurements');
  await page.locator('[data-flag-id="synthetic-0"]').waitFor();
  await audit(page, `${label} measurements`, ['#measurements h1', '#measurement-rows td', '#measurements th']);
  if (page.viewportSize().width > 900) await auditBorders(page, '[data-flag-id="synthetic-0"]'); // A phone scrolls sideways to it.
  await rowsShowPointer(page, `${label} measurements`, '#measurement-rows');
  await go(page, 'system');
  await page.waitForFunction(() => document.querySelectorAll('#devices-list .device-row').length > 0);
  await showSystemGroup(page, 'status');
  await audit(page, `${label} system status`, ['#coverage-open', '#coverage-summary', '#webhook-status-open']);
  await showSystemGroup(page, 'devices');
  await audit(page, `${label} devices`, ['.device-row', '.device-row .bad', '.device-row .good', '.device-row .warning']);
  await showSystemGroup(page, 'settings');
  for (const state of ['off', 'on']) {
    await page.locator('#model-motion').setChecked(state === 'on');
    await audit(page, `${label} settings, animation ${state}`, ['#model-motion', '#appearance-open']);
  }
  await page.locator('#appearance-open').click();
  await page.locator('#appearance-dialog[open] .theme-card').first().waitFor();
  await audit(page, `${label} theme gallery`, ['#appearance-dialog .theme-card', '#theme-hint']);
  await page.locator('.theme-group a').evaluate(el => { el.focus(); el.scrollIntoView({ block: 'center' }); });
  await audit(page, `${label} theme gallery, the way to the store`, ['.theme-group a']);
  // It opens at the stored theme's card. Pist's is alone in the last row of a phone, with no other card in full view.
  await page.locator('.theme-card').first().focus();
  await audit(page, `${label} theme gallery from its start`, ['#appearance-dialog .theme-card']);
  await page.locator('input[name="appearance-logo"]:checked').focus(); // The presets start below the themes.
  await audit(page, `${label} appearance dialog`, ['#appearance-dialog .preset-label', '#appearance-done']);
  const [tick, disc] = await page.evaluate(() => {
    const mark = getComputedStyle(document.querySelector('.preset-tile:has(.tile-input:checked)'), '::after');
    const stroke = /stroke='%23([0-9a-f]{6})'/i.exec(mark.backgroundImage)[1];
    return [[0, 2, 4].map(at => parseInt(stroke.slice(at, at + 2), 16)), mark.backgroundColor.match(/\d+/g).slice(0, 3).map(Number)];
  });
  assert.ok(ratio(tick, disc) >= 3, `${label}: the chosen preset's tick, ${ratio(tick, disc).toFixed(2)}:1 (${tick} on ${disc})`);
  await escape(page, 'appearance-dialog');
  await go(page, 'sports');
  await page.locator('.workout-entry').first().waitFor();
  await audit(page, `${label} sports`, ['#sports h1', '#workout-add', '.workout-entry']);
  await page.locator('[data-track-open]').first().click();
  await page.locator('.workout-chart svg').first().waitFor();
  await page.locator('.workout-detail-map[data-map="route"] .workout-map-note:not(:empty)').waitFor();
  await audit(page, `${label} workout`, ['.workout-detail-choice[aria-pressed="true"]', '.workout-detail-choice[aria-pressed="false"]']);
  // The drawn route, its legend and the basemap layer (workout-detail.cjs) mark start and end alike.
  const marks = await page.evaluate(() => {
    const swatch = document.createElement('i').style;
    const token = name => { swatch.color = getComputedStyle(document.documentElement).getPropertyValue(name).trim(); return swatch.color; };
    return [['start', '--success'], ['end', '--bad']].map(([mark, name]) => [mark, token(name), getComputedStyle(document.querySelector(`.workout-route-${mark}`)).fill,
      getComputedStyle(document.querySelector(`.workout-detail-legend [data-mark="${mark}"]`), '::before').backgroundColor]);
  });
  for (const [mark, token, route, legend] of marks) assert.deepEqual([route, legend], [token, token], `${label}: the route's ${mark} marker and its legend`);
  await go(page, 'plan');
  await page.locator('.plan-save-status').waitFor({ state: 'attached' });
  await audit(page, `${label} plan`, ['#plan h1', '#plan [data-section]']);
}
async function umay(page, label) {
  await page.locator('#assistant-open').click();
  await page.evaluate(() => window.accessibilitySocket?.ready());
  await page.waitForFunction(() => !document.querySelector('#assistant-input').disabled);
  await page.locator('#assistant-title').click(); // The focused form is ringed; this is its resting border.
  await auditBorders(page, '#assistant-form');
  await page.locator('#assistant-input').fill('Örnek soru');
  await page.keyboard.press('Enter');
  await page.locator('.chat-user').first().waitFor();
  await audit(page, `${label} Umay`, ['#assistant-title', '#assistant-status', '.chat-user .chat-content', '.chat-user .chat-sender']);
}
async function plugin(browser, theme, checkLowContrast) {
  const { page, problems } = await pluginPage(browser, { active: true, width: 1280, height: 800 });
  await store(page, theme);
  // Give the synthetic plugin a heading that uses the dashboard theme's foreground and surface.
  await page.route(/\/api\/plugins\/[^/]+\/assets\/[^/]+\/frontend\/theme\.css$/, route => route.fulfill({
    contentType: 'text/css',
    body: 'h3,button{color:var(--text);background-color:var(--surface)} button{font:inherit}',
  }));
  await page.goto(BASE);
  const card = page.locator('[data-plugin-slot="overview.card"]');
  const heading = card.getByRole('heading');
  await heading.waitFor();
  const tokens = await page.evaluate(() => {
    const names = ['--page', '--surface', '--text', '--muted', '--amber', '--line'];
    const read = element => names.map(name => getComputedStyle(element).getPropertyValue(name));
    const roots = [...document.querySelectorAll('*')].filter(element => element.shadowRoot);
    return { root: read(document.documentElement), inside: roots.map(host => read(host.shadowRoot.querySelector(':not(link, style)'))),
      color: getComputedStyle(roots[0].shadowRoot.querySelector(':not(link, style)')).color, body: getComputedStyle(document.body).color };
  });
  assert.ok(tokens.inside.length > 0, `${theme}: a plugin is mounted in a ShadowRoot`);
  for (const inside of tokens.inside) assert.deepEqual(inside, tokens.root, `${theme}: the plugin sees the theme's tokens`);
  await auditText(page, `${theme} dashboard around the plugin card`);
  await auditText(page, `${theme} plugin card`, { scope: card.locator('h3').locator('..'), minimumSamples: 2 });
  if (checkLowContrast) {
    await heading.evaluate(el => { el.style.color = '#fff'; el.style.backgroundColor = '#fff'; });
    await assert.rejects(auditText(page, `${theme} plugin heading with low contrast`, { scope: heading, minimumSamples: 1 }),
      /Daily movement summary: 1\.00 < (?:3|4\.5)/);
  }
  await page.close();
  assert.deepEqual(problems, []);
}

/** The exception for a ring inside its control's own border holds for that border only, as painted. */
async function borderedRings(browser) {
  const BAD = {
    'a border in the colour of the ring': 'border: 5px solid #0a0; outline: 2px solid #0b0',
    'only the top edge apart from the ring': 'border: 5px solid #0a0; border-top-color: #000; outline: 2px solid #0b0',
    'a border covered in the colour of the ring': 'border: 5px solid #000; outline: 2px solid #0b0',
    'a faded control': 'border: 5px solid #000; outline: 2px solid #fff; opacity: .2',
  };
  const check = async (css, covered) => {
    const page = await browser.newPage({ viewport: { width: 400, height: 300 } });
    await page.setContent(`<body style="background: #fff"><style>button { position: relative; width: 200px; height: 100px; margin: 20px; background: #fff }
      button:focus { ${css}; outline-offset: -3px } i { position: absolute; inset: -5px; background: #0b0; pointer-events: none }</style><button class="x">${covered ? '<i></i>' : ''}</button>`);
    try { return await auditRings(page, 'bordered ring'); } finally { await page.close(); }
  };
  for (const [name, css] of Object.entries(BAD)) await assert.rejects(check(css, name.includes('covered')), /focus ring contrast/, `${name} must fail`);
  assert.deepEqual(await check('border: 5px solid #000; outline: 2px solid #fff'), ['button x'], 'a sound band passes on a page of the ring\'s own colour');
  console.log('PASS a bordered ring counts as painted: mixed, covered and faded borders are refused');
}

/** The weakest part of a ring decides, for every kind of control: no better row, no spare side, no hidden part. */
async function weakestPart(browser) {
  const check = async (html, css, audit = auditRings) => {
    const page = await browser.newPage({ viewport: { width: 600, height: 300 } });
    await page.setContent(`<body style="background: #fff"><style>.x { position: relative; box-sizing: border-box; width: 200px; height: 100px; margin: 20px; border: 0; background: #fff }
      .x:focus { outline: 2px solid #000; outline-offset: -3px } ${css}</style>${html}`);
    if (audit === auditFocus) await page.keyboard.press('Tab');
    try { return await audit(page, 'weakest part'); } finally { await page.close(); }
  };
  const button = '<button class="x"></button>', slider = '<div class="x" role="slider" tabindex="0"><i></i></div>';
  const inner = '.x { border: 2px solid #000 } .x:focus { outline-color: #fff }', outer = '.x { border: 2px solid #000 }';
  const BAD = {
    'a ring whose inner row has the fill\'s colour': [button, inner],
    'a ring whose outer row has the border\'s colour': [button, outer],
    'a container with one weak side': [slider, '.x { box-shadow: inset 8px 0 #000 }'],
    'a weak part of one side': [button, '.x { background: linear-gradient(#000, #000) 60px 0 / 20px 10px no-repeat #fff }'],
    'a container whose content covers one side': [slider, 'i { position: absolute; inset: 0 0 auto; height: 20px; background: #eee }'],
    'a ring outside its control, cut off by the box around it': [`<div style="overflow: hidden; width: 200px; margin: 20px">${slider}</div>`, '.x { margin: 0 } .x:focus { outline-offset: 1px }'],
  };
  const child = '<button class="x"><i></i></button>', link = '<a class="x" href="#" style="display: block"><i></i></a>', cover = 'i { position: absolute; inset: 0; background: #eee }';
  Object.assign(BAD, {
    'a button whose own content covers its ring': [child, cover],
    'a link whose content covers one side': [link, 'i { position: absolute; inset: 0 0 auto; height: 20px; background: #eee }'],
    'a button whose content covers the ring its own border would carry': [child, `.x:focus { border: 5px solid #000; outline-color: #fff } i { position: absolute; inset: -5px; background: #000 }`],
    'a ring that reaches off the screen': [button, '.x { margin: 0; position: fixed; inset: 0 auto auto 20px } .x:focus { outline-offset: 1px }'],
  });
  for (const [name, [html, css]] of Object.entries(BAD)) await assert.rejects(check(html, css), /focus ring contrast/, `${name} must fail`);
  const twoButtons = `${button}<button class="changed x"></button>`;
  await assert.rejects(check(twoButtons, '.changed:focus { background: #000 }'), /button changed: 1\.00 < 3/,
    'a ring that blends into the focused fill fails even when the resting fill contrasts');
  await assert.rejects(check(`${button}<button class="x changed"></button>`, '.changed:focus { background: #000 }'), /button x: 1\.00 < 3/,
    'a modifier after the shared class also gets its own focused measurement');
  assert.deepEqual(await check(twoButtons, '.changed { background: #000 } .changed:focus { background: #fff }'),
    ['button x', 'button changed'], 'contrast is judged on the focused fill');
  assert.deepEqual(await check(child, 'i { position: absolute; inset: 10px; background: #000 }'), ['button x'], 'content inside the ring does not hide it');
  for (const css of [inner, outer]) await assert.rejects(check(button, css, auditFocus), /focus indicator contrast/, 'the ring of the focused control is judged by both rows too');
  assert.deepEqual(await check(slider, ''), ['div x'], 'a sound container passes');
  assert.deepEqual(await check(button, '.x:focus { outline-offset: 1px }'), ['button x'], 'a sound ring outside its control passes');
  await check(button, '', auditFocus);
  console.log('PASS the weakest part of a focus ring decides, also on a container and outside a control');
}

/** The figure is on screen: until then its regions stand elsewhere, and a ring measured meanwhile is not where it was. */
const figureShown = async page => { await showCard(page, 'profile'); await page.locator('#body-model[data-model-loaded]').waitFor(); };

async function onDesktop(browser, theme) {
  const page = await open(browser, theme, { width: 1440, height: 900 });
  await figureShown(page);
  const scheme = await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme);
  assert.equal(scheme, theme === 'baski' ? 'light' : 'dark', `${theme}: color-scheme`);
  await overview(page, theme);
  await figure(page, theme);
  await overlays(page, theme);
  await pages(page, theme);
  await umay(page, theme);
  await close(page, theme, 'desktop');
}
async function onPhone(browser, theme) {
  const page = await open(browser, theme, { width: 390, height: 844 }), label = `${theme} phone`;
  await figureShown(page);
  for (const card of ['profile', 'connection', 'steps']) {
    await showCard(page, card);
    await audit(page, `${label} ${card}`, ['.panel-tab[aria-selected="true"]', '.panel-tab[aria-selected="false"]', '#history-rows td']);
  }
  await figure(page, label);
  await overlays(page, label);
  await pages(page, label);
  await umay(page, label);
  await close(page, theme, 'phone');
}
/** A phone on its side: the bar starts at the window's edge and a page ends where its scroll area does. */
async function onShort(browser, theme) {
  const page = await open(browser, theme, { width: 844, height: 390 }), label = `${theme} short`;
  await figureShown(page);
  for (const card of ['profile', 'connection', 'steps']) {
    await showCard(page, card);
    await audit(page, `${label} ${card}`, ['.brand', '.panel-tab[aria-selected="true"]']);
  }
  await go(page, 'system');
  await page.waitForFunction(() => document.querySelectorAll('#devices-list .device-row').length > 0);
  for (const group of ['status', 'devices', 'settings']) {
    await showSystemGroup(page, group);
    await audit(page, `${label} ${group}`, [`.system-group[data-group="${group}"]`]);
  }
  await close(page, theme, 'short');
}

run(async () => {
  const browser = await launch();
  try {
    await borderedRings(browser);
    await weakestPart(browser);
    for (const theme of only ? [only] : THEMES) {
      await Promise.all([onDesktop(browser, theme), onPhone(browser, theme).then(() => onShort(browser, theme))]);
      await plugin(browser, theme, theme === (only || THEMES[0]));
    }
  } finally { await browser.close(); }
});
