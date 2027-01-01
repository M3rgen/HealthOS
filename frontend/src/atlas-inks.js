// The figure's colours ("inks") and its two per-theme switches. The shaders never name a colour: the
// viewer reads them when it starts and again on a `healthos:theme` event, which applyTheme
// (theme-ids.js) dispatches on document once a theme's sheet is in force or gone.
//
// A theme sets them in its own sheet (themes/<id>/theme.css at the repository root, or a downloaded
// theme's) as custom properties on :root and nowhere else. A value is one colour, #rgb or #rrggbb, or
// for the floor's width one keyword; a sheet writes it out, without var() or another function. Nil
// (Sanzo Wada 330) is the default theme and has no sheet: its values are the ones below, and each of
// them also stands in where a sheet leaves its property out or writes something else. Values are sRGB, used as they are: the figure is composited in sRGB like the
// prototype it comes from.
//   --figure-model-light     tint of the lit side of the porcelain figure
//   --figure-model-shadow    colour reflected into its dark side
//   --figure-floor           the floor ring and halo
//   --figure-contact         the contact shadow under the feet
//   --figure-streak-a … -d   the stripes: a/b on the left (warm), c/d on the right (cool); b also tints the centre
//   --figure-steps-ink, -sleep-ink, -heart-ink     the region lights: a bright ink for edges and glow,
//   --figure-steps-core, -sleep-core, -heart-core  and a deep core for light fabric and skin
// Optional, Nil has none of them:
//   --figure-streak-core     the stripes at the body's midline; without it they take the model's light ink
//   --figure-screen-ink, --figure-screen-peak  both together show the figure as one colour, like an old
//                            screen: its brightness alone runs from black over the first to the second. The
//                            region lights come after it and keep their own hue
//   --figure-floor-width     `narrow` keeps the floor ring within the panel's width, for a theme whose
//                            guides frame the figure tightly; `full`, the default, does not

export const THEME_EVENT = 'healthos:theme';

export const NIL_INKS = Object.freeze({
  modelLight: 0xf5fcf6, modelShadow: 0x285455, floor: 0x099197, contact: 0x040405,
  streakA: 0xc1c494, streakB: 0xbce4e5, streakC: 0x97acc8, streakD: 0x099197,
  stepsInk: 0x82f6ef, stepsCore: 0x087e83, sleepInk: 0xb6d2ff, sleepCore: 0x405e99, heartInk: 0xfff0a8, heartCore: 0x88701b,
});

/** @typedef {keyof typeof NIL_INKS} Ink */
/** @typedef {Record<Ink, number> & {streakCore: number, screen: [ink: number, peak: number] | null, narrowFloor: boolean}} Inks */

/** The inks of the look now on the page. @returns {Inks} */
export function readInks() {
  const style = getComputedStyle(document.documentElement);
  /** @param {string} name */
  const text = name => style.getPropertyValue(`--figure-${name.replace(/[A-Z]/g, letter => `-${letter.toLowerCase()}`)}`).trim();
  /** A colour, or null. A minified sheet shortens #ffffff to #fff. @param {string} name */
  const colour = name => {
    const value = text(name);
    return /^#([\da-f]{3}){1,2}$/i.test(value) ? parseInt(value.length > 4 ? value.slice(1) : value.slice(1).replace(/./g, '$&$&'), 16) : null;
  };
  const inks = /** @type {Record<Ink, number>} */ (Object.fromEntries(Object.entries(NIL_INKS).map(([name, nil]) => [name, colour(name) ?? nil])));
  const ink = colour('screenInk'), peak = colour('screenPeak');
  return {
    ...inks, streakCore: colour('streakCore') ?? inks.modelLight,
    screen: ink === null || peak === null ? null : [ink, peak], narrowFloor: text('floorWidth') === 'narrow',
  };
}

/**
 * Horizontal scale of the floor ring: 1, or narrowed to the visible half-width `right` (in model
 * units) for themes that frame the figure.
 * @param {Inks} inks @param {number} right
 */
export const floorScale = (inks, right) => (inks.narrowFloor ? Math.min(1, right / .53) : 1);
