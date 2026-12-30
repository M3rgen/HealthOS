// Read the browser's 8-bit RGB/RGBA PNG output with Node's standard library.
// Sampling the painted page includes gradients, uploaded images and alpha layers.
const assert = require('node:assert/strict');
const { inflateSync } = require('node:zlib');
const { ENGINE } = require('../lib.cjs');
function pixels(png) {
  let width, height, channels, raw; const chunks = [];
  for (let at = 8; at < png.length;) {
    const length = png.readUInt32BE(at), type = png.toString('ascii', at + 4, at + 8), data = png.subarray(at + 8, at + 8 + length);
    if (type === 'IHDR') {
      width = data.readUInt32BE(0); height = data.readUInt32BE(4);
      assert.equal(data[8], 8); assert.equal(data[12], 0);
      assert([2, 6].includes(data[9])); channels = data[9] === 2 ? 3 : 4;
    }
    if (type === 'IDAT') chunks.push(data);
    at += length + 12;
  }
  raw = inflateSync(Buffer.concat(chunks));
  const stride = width * channels, decoded = Buffer.alloc(stride * height);
  const paeth = (a, b, c) => {
    const p = a + b - c, x = Math.abs(p - a), y = Math.abs(p - b), z = Math.abs(p - c);
    return x <= y && x <= z ? a : y <= z ? b : c;
  };
  for (let y = 0; y < height; y++) {
    const source = y * (stride + 1), target = y * stride, filter = raw[source];
    assert(filter <= 4);
    for (let x = 0; x < stride; x++) {
      const left = x >= channels ? decoded[target + x - channels] : 0;
      const above = y ? decoded[target + x - stride] : 0;
      const diagonal = y && x >= channels ? decoded[target + x - stride - channels] : 0;
      const predict = [0, left, above, Math.floor((left + above) / 2), paeth(left, above, diagonal)][filter];
      decoded[target + x] = (raw[source + x + 1] + predict) & 255;
    }
  }
  return (x, y) => {
    assert(x >= 0 && x < width && y >= 0 && y < height, `pixel outside viewport: ${x},${y}`);
    const at = (Math.floor(y) * width + Math.floor(x)) * channels;
    return [...decoded.subarray(at, at + 3)];
  };
}
/** @type {WeakMap<object, Promise<any>>} */
const sessions = new WeakMap();
/** The viewport as painted now. Straight from Chromium with its quick PNG setting: the same pixels in half the time. */
async function capture(page, clip) {
  let png;
  if (ENGINE === 'chromium') {
    if (!sessions.has(page)) sessions.set(page, page.context().newCDPSession(page));
    const session = await sessions.get(page);
    const { data } = await session.send('Page.captureScreenshot', {
      format: 'png', optimizeForSpeed: true, ...(clip && { clip: { ...clip, scale: 1 } }),
    });
    png = Buffer.from(data, 'base64');
  } else {
    png = await page.screenshot({ clip });
  }
  const read = pixels(png);
  return clip ? (x, y) => read(x - clip.x, y - clip.y) : read;
}
const luminance = rgb => rgb.map(v => v / 255).map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
  .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
const ratio = (a, b) => (Math.max(luminance(a), luminance(b)) + .05) / (Math.min(luminance(a), luminance(b)) + .05);
const composite = (rgba, bg) => bg.map((v, i) => rgba[i] * rgba[3] + v * (1 - rgba[3]));

// Let pending layout work (ResizeObserver redraws, e.g. the metric history chart) finish so
// the sampled geometry and the screenshot describe the same frame.
const settle = page => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));

const HIDE_GLYPHS = '*{-webkit-text-fill-color:transparent!important;text-shadow:none!important;caret-color:transparent!important}';

async function auditText(page, label, {minimumSamples = 6, scope = page.locator('body')} = {}) {
  await page.evaluate(() => document.fonts.ready);
  await settle(page);
  const samples = await scope.evaluate(root => {
    const canvas = document.createElement('canvas'), ctx = canvas.getContext('2d');
    const color = value => { ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = value; ctx.fillRect(0, 0, 1, 1);
      const data = [...ctx.getImageData(0, 0, 1, 1).data]; return [...data.slice(0, 3), data[3] / 255]; };
    const samples = [];
    const parentOf = el => el.parentElement ?? el.getRootNode().host;
    const hitAt = (x, y) => {
      let hit = document.elementFromPoint(x, y);
      while (hit?.shadowRoot) {
        const inner = hit.shadowRoot.elementFromPoint(x, y);
        if (!inner || inner === hit) break;
        hit = inner;
      }
      return hit;
    };
    const add = (element, rects, text, value, threshold, extra = {}) => {
      if (element.closest('[hidden], [inert], :disabled, [aria-disabled="true"], .sr-only')) return;
      const style = getComputedStyle(element);
      if (style.visibility !== 'visible') return;
      const fg = color(value);
      const owner = element.closest('.metric-card') || element;
      const clip = {left: 0, top: 0, right: innerWidth, bottom: innerHeight};
      for (let ancestor = element; ancestor; ancestor = parentOf(ancestor)) {
        if (ancestor.matches('[hidden], [inert], .sr-only')) return;
        const s = getComputedStyle(ancestor), r = ancestor.getBoundingClientRect();
        fg[3] *= Number(s.opacity);
        if (/(auto|scroll|hidden|clip)/.test(s.overflowX)) {
          clip.left = Math.max(clip.left, r.left + ancestor.clientLeft);
          clip.right = Math.min(clip.right, r.left + ancestor.clientLeft + ancestor.clientWidth);
        }
        if (/(auto|scroll|hidden|clip)/.test(s.overflowY)) {
          clip.top = Math.max(clip.top, r.top + ancestor.clientTop);
          clip.bottom = Math.min(clip.bottom, r.top + ancestor.clientTop + ancestor.clientHeight);
        }
      }
      if (!fg[3]) return;
      const points = [];
      for (const rect of rects) {
        for (const part of [.25, .5, .75]) {
          const x = Math.floor(rect.left + rect.width * part), y = Math.floor(rect.top + rect.height / 2);
          if (x < clip.left || y < clip.top || x >= clip.right || y >= clip.bottom) continue;
          // Glyphs partly covered by another layer (e.g. a word half under the floating Umay
          // panel and its shadow) are occluded, not low-contrast: the column must be clear.
          const clear = [y, rect.top + rect.height / 4, rect.top + rect.height * 3 / 4].every(at => {
            const hit = hitAt(x, at);
            return hit && (owner.contains(hit) || hit.contains(element));
          });
          if (clear) points.push([x, y]);
        }
      }
      if (points.length) samples.push({text: text.trim().slice(0, 70), fg, threshold, points, ...extra});
    };
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode, el = node.parentElement;
      if (!node.textContent.trim() || el.closest('script, style, option, svg')) continue;
      const style = getComputedStyle(el), size = parseFloat(style.fontSize);
      const range = document.createRange(); range.selectNodeContents(node);
      add(el, [...range.getClientRects()], node.textContent, style.color,
        size >= 24 || (size >= 18.667 && Number(style.fontWeight) >= 700) ? 3 : 4.5);
    }
    for (const text of root.querySelectorAll('svg text'))
      add(text, [...text.getClientRects()], text.textContent, getComputedStyle(text).fill, 4.5);
    for (const input of root.querySelectorAll('input:not(.tile-input), select, textarea')) {
      const style = getComputedStyle(input), rect = input.getBoundingClientRect();
      // Native checkboxes and sliders have no text; transparent month text is represented by its overlay label.
      if (['checkbox', 'file', 'radio', 'range'].includes(input.type)) continue;
      const placeholder = input.placeholder && !input.value;
      // Chromium paints the keyboard-selected segment of a focused date/time field with the
      // system SelectedItemText on SelectedItem (authors cannot restyle it), not the field colour.
      let segment;
      if (input === input.getRootNode().activeElement && /^(date|datetime-local|month|time|week)$/.test(input.type)) {
        const probe = document.body.appendChild(document.createElement('span'));
        probe.style.cssText = 'color:SelectedItemText;background-color:SelectedItem';
        segment = {fg: color(getComputedStyle(probe).color), bg: color(getComputedStyle(probe).backgroundColor)};
        probe.remove();
      }
      add(input, [{left: rect.left + 12, top: rect.top, width: Math.min(30, rect.width - 24), height: rect.height}],
        input.id || input.name, placeholder ? getComputedStyle(input, '::placeholder').color : style.color, 4.5, {segment});
    }
    return samples;
  });
  assert(samples.length >= minimumSamples, `${label}: no visible text audited`);
  // Hide only glyph paint. currentColor backgrounds/borders, layout, images and
  // transparency retain the original CSS cascade. Use the same tree as the sampled text.
  const hide = await scope.evaluateHandle((root, css) => {
    const tree = root.getRootNode();
    const style = document.createElement('style');
    style.textContent = css;
    return (tree === document ? document.head : tree).appendChild(style);
  }, `${HIDE_GLYPHS}svg text{fill:transparent!important}`);
  let painted;
  try { painted = await capture(page); } finally {
    await hide.evaluate(el => el.remove());
    await hide.dispose();
  }
  const failures = [], ratios = [];
  for (const sample of samples) {
    const minimum = Math.min(...sample.points.map(([x, y]) => {
      const bg = painted(x, y);
      const selected = sample.segment && bg.every((v, i) => Math.abs(v - sample.segment.bg[i]) < 3);
      const fg = selected ? sample.segment.fg : sample.fg;
      return ratio(composite(fg, bg), bg);
    }));
    ratios.push(minimum);
    if (minimum < sample.threshold) failures.push(`${sample.text}: ${minimum.toFixed(2)} < ${sample.threshold}`);
  }
  assert.deepEqual(failures, [], `${label}: painted text contrast`);
  console.log(`PASS ${label}: ${samples.length} text samples, minimum ${Math.min(...ratios).toFixed(2)}:1`);
}

async function auditFocus(page, label) {
  const focus = await page.evaluate(() => {
    const active = document.activeElement;
    const el = active.matches('.tile-input') ? active.closest('.preset-tile') : active;
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    const ctx = document.createElement('canvas').getContext('2d');
    ctx.fillStyle = s.outlineColor; ctx.fillRect(0, 0, 1, 1);
    // Both pixel rows of the ring: its outer and its inner edge.
    const outer = -parseFloat(s.outlineOffset) - parseFloat(s.outlineWidth) + .5, inner = -parseFloat(s.outlineOffset) - .5;
    return {color: [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3),
      width: parseFloat(s.outlineWidth), visible: active.matches(':focus-visible'),
      points: [outer, inner].flatMap(inset => [[r.left + inset, r.top + r.height / 2], [r.right - inset, r.top + r.height / 2],
        [r.left + r.width / 2, r.top + inset], [r.left + r.width / 2, r.bottom - inset]])};
  });
  assert(focus.visible && focus.width >= 2, `${label}: keyboard focus must have a visible indicator`);
  const shown = await capture(page);
  const hide = await page.addStyleTag({content: '*{outline:none!important}'});
  let beneath;
  try { beneath = await capture(page); } finally { await hide.evaluate(el => el.remove()); }
  for (const [x, y] of focus.points) {
    assert(shown(x, y).every((v, i) => Math.abs(v - focus.color[i]) < 25), `${label}: ring clipped/covered at ${x},${y}`);
    assert(ratio(focus.color, beneath(x, y)) >= 3, `${label}: focus indicator contrast < 3:1`);
  }
}

/**
 * The focus ring of every kind of control on screen. A kind is a control's role in the page (tag, first
 * class or id family) together with its state (selected, pressed, current, expanded, checked), so a
 * filled selected tab and its plain neighbour are measured apart. Within each kind we also sample every
 * distinct set of CSS classes, so a modifier after the family cannot escape the audit. Each is focused in place and the
 * ring's colour compared with what is painted where the ring goes: 3:1 (WCAG 1.4.11). The weakest sample
 * decides, for every kind of control: three places on each of the four sides, in both of the ring's pixel
 * rows, with letters hidden.
 * Both screenshots keep the same control focused. Hiding only the outline in the second
 * screenshot keeps its focused fill, border and surroundings in the comparison.
 * Returns the names of the kinds measured, for the caller to require the ones that matter.
 */
async function auditRings(page, label) {
  try { return await measureRings(page, label); } finally { await page.evaluate(() => { delete window.auditedRings; }); }
}

/**
 * Is the ring there in every sampled place, as painted with it and without it? One pixel row must differ by
 * 3:1, and across the line the ring must be at least one and a half of its two pixels wide, measured by how far
 * each pixel moves towards its colour beside the strongest one (a shadow shades them alike). The pixel on either
 * side counts too, because a curve or a fraction of a pixel spreads the edge; a covered pixel does not change.
 */
const inFull = (page, {across, color}, shown, without) => across.every(rows => {
  let contrast = 0;
  const shares = [];
  for (const [x, y] of rows.filter(row => onScreen(page, [[[row]]]))) {
    const under = without(x, y), now = shown(x, y), ink = composite(color, under).map((v, i) => v - under[i]);
    const share = ink.reduce((sum, v, i) => sum + v * (now[i] - under[i]), 0) / (ink.reduce((sum, v) => sum + v * v, 0) || Infinity);
    contrast = Math.max(contrast, ratio(now, under));
    shares.push(Math.max(0, share));
  }
  return contrast >= 3 && shares.reduce((sum, share) => sum + share, 0) >= 1.5 * Math.max(...shares);
});
const onScreen = (page, sides) => {
  const {width, height} = page.viewportSize();
  return sides.flat(2).every(([x, y]) => x >= 0 && y >= 0 && x < width && y < height);
};
/** Capture just the ring's bounding rectangle to keep the per-control pixel checks quick. */
function ringClip(page, across) {
  const { width, height } = page.viewportSize();
  const points = across.flat();
  const xs = points.map(([x]) => x), ys = points.map(([, y]) => y);
  const x = Math.max(0, Math.floor(Math.min(...xs))), y = Math.max(0, Math.floor(Math.min(...ys)));
  return { x, y, width: Math.min(width, Math.floor(Math.max(...xs)) + 1) - x, height: Math.min(height, Math.floor(Math.max(...ys)) + 1) - y };
}

function controlsOnScreen() {
  const STATES = ['aria-selected', 'aria-pressed', 'aria-current', 'aria-expanded'];
  const PARTS = [.35, .5, .65];
  const FILLS = ['active', 'selected', 'is-today', 'outside-month', 'primary', 'outline'];
  const name = el => {
    const family = [...el.classList].find(item => !FILLS.includes(item)) || (/^[a-z-]+$/.test(el.id) && el.id) || el.parentElement.id || el.parentElement.className;
    const state = [...FILLS.filter(item => el.classList.contains(item)), ...STATES.filter(key => el.hasAttribute(key)).map(key => `${key}=${el.getAttribute(key)}`),
      ...(['checkbox', 'radio'].includes(el.type) ? [`checked=${el.checked}`] : [])];
    return `${el.tagName.toLowerCase()} ${family}${state.length ? ` [${state.join(' ')}]` : ''}`;
  };
  const controls = new Map();
  window.auditedRings = { before: document.activeElement, controls };
  for (const el of document.querySelectorAll('a[href], button, input, select, textarea, summary, [tabindex="0"]')) {
    const kind = name(el);
    const key = JSON.stringify([kind, ...[...el.classList].sort()]);
    if (controls.has(key) || el.disabled || el.closest('[hidden], [inert], .sr-only')) continue;
    const box = el.matches('.tile-input') ? el.closest('.preset-tile') : el;
    const r = box.getBoundingClientRect();
    const sides = PARTS.flatMap(part => [[r.left + 2, r.top + r.height * part], [r.right - 2, r.top + r.height * part], [r.left + r.width * part, r.top + 2], [r.left + r.width * part, r.bottom - 2]]);
    if (r.width < 6 || r.height < 6 || !sides.every(([x, y]) => {
      const hit = x >= 0 && y >= 0 && x < innerWidth && y < innerHeight && document.elementFromPoint(x, y);
      return hit && (box.contains(hit) || (hit.contains(box) && getComputedStyle(box).pointerEvents === 'none'));
    })) continue;
    controls.set(key, { el, box, kind });
  }
  return [...controls].map(([key, { kind }]) => ({ key, kind }));
}

function focusedRing(key) {
  const { el, box } = window.auditedRings.controls.get(key);
  const s = getComputedStyle(box), r = box.getBoundingClientRect();
  if (document.activeElement !== el || !el.matches(':focus-visible') || s.outlineStyle === 'none' || parseFloat(s.outlineWidth) < 2) return null;
  const ctx = document.createElement('canvas').getContext('2d');
  ctx.fillStyle = s.outlineColor;
  ctx.fillRect(0, 0, 1, 1);
  const [red, green, blue, alpha] = ctx.getImageData(0, 0, 1, 1).data;
  const outer = -parseFloat(s.outlineOffset) - parseFloat(s.outlineWidth) + .5;
  // A rounded corner bends the ring away from the edge.
  const [left, top, right, bottom] = [r.left, r.top, r.right, r.bottom].map(edge => (s.transform === 'none' ? Math.round(edge) : edge));
  const corners = ['TopLeft', 'TopRight', 'BottomRight', 'BottomLeft'].map(at => s[`border${at}Radius`])
    .map(value => Math.min(parseFloat(value) * (value.includes('%') ? Math.min(r.width, r.height) / 100 : 1), r.width / 2, r.height / 2));
  const bend = (inset, part, length, start, end) => {
    const radius = corners[part < .5 ? start : end], off = radius - length * Math.min(part, 1 - part);
    return off > 0 ? radius - Math.sqrt(Math.max(0, (radius - inset) ** 2 - off ** 2)) : inset;
  };
  const at = [(part, inset) => [left + bend(inset, part, r.height, 0, 3), r.top + r.height * part],
    (part, inset) => [right - bend(inset, part, r.height, 1, 2), r.top + r.height * part],
    (part, inset) => [r.left + r.width * part, top + bend(inset, part, r.width, 0, 1)],
    (part, inset) => [r.left + r.width * part, bottom - bend(inset, part, r.width, 3, 2)]];
  const inwards = [[1, 0], [-1, 0], [0, 1], [0, -1]], parts = [.35, .5, .65];
  const sides = at.map(side => parts.map(part => [side(part, outer), side(part, outer + 1)]));
  const across = at.flatMap((side, i) => parts.map(part => [-1, 0, 1, 2].map(step => side(part, outer).map((v, axis) => v + inwards[i][axis] * step))));
  return { color: [red, green, blue, alpha / 255], sides, across };
}

async function measureRing(page, key, hide) {
  await page.evaluate(async id => {
    const { el, box } = window.auditedRings.controls.get(id);
    el.focus({preventScroll: true});
    // A transitioning fill must have reached its focused colour before either capture.
    const transitions = box.getAnimations().filter(animation => animation instanceof CSSTransition);
    await Promise.allSettled(transitions.map(animation => animation.finished));
  }, key);
  const ring = await page.evaluate(focusedRing, key);
  if (!ring) return { error: 'no visible ring' };
  const { color, sides, across } = ring;
  if (!onScreen(page, sides)) return { error: 'the ring reaches off the screen' };
  const clip = ringClip(page, [...across, ...sides.flat()]);
  const shown = await capture(page, clip);
  await hide.evaluate(el => { el.media = 'all'; });
  let beneath;
  try { beneath = await capture(page, clip); } finally { await hide.evaluate(el => { el.media = 'not all'; }); }
  const measured = sides.flatMap((side, i) => side.flat().map(([x, y]) => {
    const under = beneath(x, y);
    return { ratio: ratio(composite(color, under), under), under, side: ['left', 'right', 'top', 'bottom'][i] };
  }));
  const { ratio: worst, under, side } = measured.reduce((weakest, sample) => (sample.ratio < weakest.ratio ? sample : weakest));
  if (worst < 3) return { error: `${worst.toFixed(2)} < 3 (${side}: ring ${color.slice(0, 3)} on ${under})` };
  if (!inFull(page, ring, shown, beneath)) return { error: 'the ring is cut off or covered' };
  return { worst };
}

async function measureRings(page, label) {
  await page.keyboard.press('Tab'); // Script focus shows the ring only after keyboard use.
  await settle(page);
  const controls = await page.evaluate(controlsOnScreen);
  const names = [...new Set(controls.map(control => control.kind))];
  assert(names.length, `${label}: no focusable control measured`);
  const glyphs = await page.addStyleTag({ content: HIDE_GLYPHS });
  const hide = await page.addStyleTag({ content: '*{outline:none!important}' });
  await hide.evaluate(el => { el.media = 'not all'; });
  const failures = [];
  let minimum = Infinity;
  try {
    for (const { key, kind } of controls) {
      const { worst, error } = await measureRing(page, key, hide);
      if (error) failures.push(`${kind}: ${error}`);
      else minimum = Math.min(minimum, worst);
    }
  } finally {
    await hide.evaluate(el => el.remove());
    await glyphs.evaluate(el => el.remove());
    await page.evaluate(() => {
      const {before} = window.auditedRings;
      if (before && before !== document.body) before.focus({preventScroll: true}); else document.activeElement.blur();
    });
  }
  assert.deepEqual(failures, [], `${label}: focus ring contrast`);
  console.log(`PASS ${label}: ${names.length} kinds of control, lowest focus ring ${minimum.toFixed(2)}:1`);
  return names;
}

async function auditBorders(page, selector) {
  const borders = await page.locator(selector).evaluateAll(elements => elements.filter(el => {
    const r = el.getBoundingClientRect();
    return r.width > 10 && r.height > 10 && r.left >= 2 && r.right < innerWidth - 2 && r.top >= 0 && r.bottom <= innerHeight;
  }).map(el => {
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    const ctx = document.createElement('canvas').getContext('2d');
    ctx.fillStyle = s.borderLeftColor; ctx.fillRect(0, 0, 1, 1);
    const color = [...ctx.getImageData(0, 0, 1, 1).data];
    return {name: el.id || el.className, width: parseFloat(s.borderLeftWidth),
      color: [...color.slice(0, 3), color[3] / 255], x: r.left, y: r.top + r.height / 2};
  }));
  assert(borders.length, `no control borders measured: ${selector}`);
  const painted = await capture(page);
  for (const border of borders) {
    const inside = painted(border.x + border.width + 2, border.y), outside = painted(border.x - 2, border.y);
    const stroke = composite(border.color, inside);
    // WCAG 1.4.11: an outlined control is identified by its stroke, which must stand out from
    // both its own field and the surroundings. A filled control is identified by its fill, so
    // there the fill (and the stroke painted at its edge) must stand out from the surroundings;
    // a stroke matching its own fill is part of that boundary, not a separate indicator.
    const outlined = Math.min(ratio(stroke, inside), ratio(stroke, outside));
    const filled = Math.min(ratio(inside, outside), ratio(stroke, outside));
    assert(border.width >= 1 && Math.max(outlined, filled) >= 3,
      `${border.name}: control boundary contrast < 3:1`);
  }
}

module.exports = { auditText, auditFocus, auditRings, auditBorders, ratio, capture, pixels };
