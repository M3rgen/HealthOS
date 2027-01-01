// The body figure in screenshots: its panel's pixels, and where two pictures differ on its height.
const assert = require('node:assert/strict');

/** The stage as RGBA with the figure's published frame (CSS px from the stage's top). */
async function figureFrame(page) {
  const box = await page.locator('#body-model').boundingBox();
  // The value beside a lit region is not part of the picture.
  const style = '.region-tag { visibility: hidden !important }';
  const png = (await page.screenshot({ clip: box, style })).toString('base64');
  return page.evaluate(async data => {
    const image = new Image();
    image.src = `data:image/png;base64,${data}`;
    await image.decode();
    const canvas = document.createElement('canvas');
    canvas.width = image.width; canvas.height = image.height;
    const context = canvas.getContext('2d');
    context.drawImage(image, 0, 0);
    const css = getComputedStyle(document.getElementById('body-model'));
    const y = parseFloat(css.getPropertyValue('--figure-y')), h = parseFloat(css.getPropertyValue('--figure-h'));
    return { width: image.width, height: image.height, data: [...context.getImageData(0, 0, image.width, image.height).data], top: y - h / 2, h };
  }, png);
}

/** Rows (as fractions of the figure's height from its top) where pixels differ clearly, and by how much in all. */
function difference(a, b, threshold = 12) {
  let first = Infinity, last = -Infinity, count = 0, sum = 0;
  for (let i = 0; i < a.data.length; i += 4) {
    const change = Math.max(...[0, 1, 2].map(c => Math.abs(a.data[i + c] - b.data[i + c])));
    if (change <= threshold) continue;
    const y = Math.floor(i / 4 / a.width);
    first = Math.min(first, y); last = Math.max(last, y);
    count++; sum += change;
  }
  return { count, sum, from: (first - a.top) / a.h, to: (last + 1 - a.top) / a.h };
}

/** The lit region ('steps', 'sleep', 'heart'), 'day' for an inspected trend day, or null. */
const lightOf = page => page.evaluate(() => document.getElementById('body-model').dataset.figureLight ?? null);

/** The glyph bounds must fit the viewport and every clipping ancestor of the pinned value. */
async function pinnedValue(page, region, expected, label) {
  const value = page.locator(`.region-tag[data-locked][data-region="${region}"] span`);
  assert.equal(await value.innerText(), expected, label);
  assert.equal(await value.isVisible(), true, `${label}: the value is hidden`);
  const { text, clip } = await value.evaluate(el => {
    const range = document.createRange();
    range.selectNodeContents(el);
    const rects = [...range.getClientRects()].filter(rect => rect.width && rect.height);
    const clip = { left: 0, top: 0, right: innerWidth, bottom: innerHeight };
    for (let parent = el; parent; parent = parent.parentElement) {
      const style = getComputedStyle(parent), rect = parent.getBoundingClientRect();
      if (Number(style.opacity) === 0) return { text: [], clip };
      if (style.overflowX !== 'visible') {
        clip.left = Math.max(clip.left, rect.left + parent.clientLeft);
        clip.right = Math.min(clip.right, rect.left + parent.clientLeft + parent.clientWidth);
      }
      if (style.overflowY !== 'visible') {
        clip.top = Math.max(clip.top, rect.top + parent.clientTop);
        clip.bottom = Math.min(clip.bottom, rect.top + parent.clientTop + parent.clientHeight);
      }
    }
    return { text: rects.map(rect => rect.toJSON()), clip };
  });
  assert.ok(text.length && text.every(rect => rect.left >= clip.left - .5 && rect.top >= clip.top - .5 &&
    rect.right <= clip.right + .5 && rect.bottom <= clip.bottom + .5), `${label}: clipped value ${JSON.stringify({ text, clip })}`);
}

/** Install before navigation. Record the compositor's ink on an actual draw of the figure. */
function watchFigureDraws(moving) {
  localStorage.setItem('healthos.motion', String(moving));
  window.figureDraws = 0;
  window.figureInk = null;
  for (const name of ['drawArrays', 'drawElements', 'drawArraysInstanced', 'drawElementsInstanced']) {
    const draw = WebGL2RenderingContext.prototype[name];
    WebGL2RenderingContext.prototype[name] = function (...args) {
      if (this.canvas.closest?.('#body-model')) {
        window.figureDraws++;
        if (window.figureInk === null) {
          const program = this.getParameter(this.CURRENT_PROGRAM);
          const ink = program && this.getUniformLocation(program, 'screenPeak');
          const on = program && this.getUniformLocation(program, 'screenOn');
          if (ink && on) {
            window.figureInk = {
              enabled: this.getUniform(program, on) === 1,
              peak: Array.from(this.getUniform(program, ink), channel => Math.round(channel * 255)),
            };
          }
        }
      }
      return draw.apply(this, args);
    };
  }
}

const inkDrawn = page => page.evaluate(() => window.figureInk);
const TEST_PEAK = '#ed346c';
const EXPECTED_INK = { enabled: true, peak: [237, 52, 108] };

/** Change an actual CSS ink while the figure is covered, then ask it to take the new look. */
async function changeFigureInk(page) {
  const drawn = await inkDrawn(page);
  assert.ok(drawn, 'the compositor drew the original ink');
  assert.notDeepEqual(drawn, EXPECTED_INK, 'the original drawn ink differs from the synthetic one');
  const [before, after] = await page.evaluate(peak => {
    const root = document.documentElement;
    const colour = () => getComputedStyle(root).getPropertyValue('--figure-screen-peak').trim();
    const before = colour();
    root.style.setProperty('--figure-screen-ink', '#6b1636');
    root.style.setProperty('--figure-screen-peak', peak);
    window.figureInk = null; // sample the first composite draw after the change
    document.dispatchEvent(new CustomEvent('healthos:theme'));
    return [before, colour()];
  }, TEST_PEAK);
  assert.notEqual(before, after, 'the computed ink changes');
  assert.equal(after, TEST_PEAK, 'the page has the synthetic ink');
}

async function assertChangedInk(page) {
  assert.deepEqual(await inkDrawn(page), EXPECTED_INK, 'the first uncovered composite draw uses the new ink');
}

module.exports = { difference, figureFrame, lightOf, pinnedValue, watchFigureDraws, changeFigureInk, inkDrawn, assertChangedInk };
