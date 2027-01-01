// Where the figure stands in its panel. The orthographic camera shows the athlete's full height with
// a margin; narrow panels widen the frame so the floor ring keeps its width. The same projection is
// published to CSS (--figure-y, --figure-h, --guide-h on the stage), so theme guides can frame the
// figure, and is what later hit zones and region labels will use. No three.js here.

/**
 * Half-height of the view in model units, for a panel of `w` × `h` CSS pixels.
 * @param {number} mid camera centre height @param {number} w @param {number} h
 */
export const halfSpan = (mid, w, h) => Math.max(mid * 1.092, .39 * h / Math.max(1, w));

/**
 * The figure in panel pixels: `size` is the athlete's standing height, `sy` that height after a
 * stature change (`grow`, a fraction; 0 while the shape is neutral), `base` the floor line
 * measured from the panel's top.
 * @param {{w: number, h: number, mid: number, stature: number, grow?: number}} frame
 */
export function projection({ w, h, mid, stature, grow = 0 }) {
  const span = 2 * halfSpan(mid, w, h);
  const size = stature * h / span;
  return { w, h, size, sy: size * (1 + grow), base: h * (.5 + mid / span) };
}

/**
 * Publishes the figure's vertical centre and height, and the height a guide around it may take
 * without leaving the drawn area, as CSS pixels from the stage element's top. `inset` is the band
 * at the top the figure leaves free (the panel heading); the projection covers the rest.
 * @param {HTMLElement} stage @param {ReturnType<typeof projection>} view @param {number} [inset]
 */
export function publishFrame(stage, { h, sy, base }, inset = 0) {
  const center = base - sy / 2;
  stage.style.setProperty('--figure-y', `${inset + center}px`);
  stage.style.setProperty('--figure-h', `${sy}px`);
  stage.style.setProperty('--guide-h', `${Math.min(sy * 1.065, 2 * Math.min(center, h - center) - 2)}px`);
}

/**
 * The band at the top of the stage that the panel's heading covers (it is laid over the canvas), plus
 * a small gap; at most a fifth of the stage. The figure and the stripes are drawn below it.
 * @param {HTMLElement} stage @param {Element | null | undefined} heading
 */
export function headingInset(stage, heading) {
  if (!heading || !stage.getBoundingClientRect) return 0;
  const covered = heading.getBoundingClientRect().bottom - stage.getBoundingClientRect().top;
  return covered > 0 ? Math.min(Math.ceil(covered + 6), Math.floor(stage.clientHeight / 5)) : 0;
}
