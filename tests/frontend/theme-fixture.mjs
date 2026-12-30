// The theme sheets for the figure's unit tests: their custom properties, read as a browser would give
// them on <html>, and what the figure must make of each sheet.
import { existsSync, readFileSync, readdirSync } from 'node:fs';

const FOLDER = new URL('../../themes/', import.meta.url);
/** The project's own themes, each a folder of themes/ with its sheet. Nil is not among them. */
export const SHEET_THEMES = readdirSync(FOLDER).filter(id => existsSync(new URL(`${id}/theme.css`, FOLDER))).sort();

/** @param {string} theme @returns {string} its sheet, or nothing for Nil, which has none */
export const sheetText = theme => (theme === 'nil' ? '' : readFileSync(new URL(`${theme}/theme.css`, FOLDER), 'utf8'));

/** The custom properties of a sheet's :root block, name → value as written. @param {string} css @returns {Map<string, string>} */
export function rootTokens(css) {
  const block = /:root\s*\{([^}]*)\}/.exec(css.replace(/\/\*[\s\S]*?\*\//g, ''))?.[1] ?? '';
  return new Map([...block.matchAll(/(--[\w-]+)\s*:([^;]*)/g)].map(([, name, value]) => [name, value]));
}

/** Stands in for getComputedStyle(<html>). @param {Map<string, string>} tokens */
export const styleOf = tokens => ({ getPropertyValue: (/** @type {string} */ name) => tokens.get(name) ?? '' });

/** What every theme with a sheet sets for the figure, and what it may add. */
export const FIGURE_TOKENS = ['model-light', 'model-shadow', 'floor', 'contact', 'streak-a', 'streak-b', 'streak-c', 'streak-d',
  'steps-ink', 'steps-core', 'sleep-ink', 'sleep-core', 'heart-ink', 'heart-core'].map(name => `--figure-${name}`);
export const OPTIONAL_FIGURE_TOKENS = ['streak-core', 'screen-ink', 'screen-peak', 'floor-width'].map(name => `--figure-${name}`);

/**
 * The figure's look in every theme, written out: the values of the JavaScript tables that held them
 * until they moved into the sheets.
 */
export const FIGURE_INKS = {
  nil: {
    modelLight: 0xf5fcf6, modelShadow: 0x285455, floor: 0x099197, contact: 0x040405,
    streakA: 0xc1c494, streakB: 0xbce4e5, streakC: 0x97acc8, streakD: 0x099197,
    stepsInk: 0x82f6ef, stepsCore: 0x087e83, sleepInk: 0xb6d2ff, sleepCore: 0x405e99, heartInk: 0xfff0a8, heartCore: 0x88701b,
    streakCore: 0xf5fcf6, screen: null, narrowFloor: false,
  },
  alacakaranlik: {
    modelLight: 0xfff4e7, modelShadow: 0x743c65, floor: 0xbc899d, contact: 0x040405,
    streakA: 0xfdbf68, streakB: 0xc0a9b3, streakC: 0xeb9ebd, streakD: 0xae789b,
    stepsInk: 0xffd585, stepsCore: 0xb66012, sleepInk: 0xe2bbff, sleepCore: 0x754582, heartInk: 0xffabc7, heartCore: 0xb2285e,
    streakCore: 0xfff4e7, screen: null, narrowFloor: false,
  },
  kobalt: {
    modelLight: 0xe4faff, modelShadow: 0x043388, floor: 0x8edcfc, contact: 0x040405,
    streakA: 0xffcf7e, streakB: 0xffcf7e, streakC: 0x8fe8ff, streakD: 0xffad98,
    stepsInk: 0xffcf7e, stepsCore: 0xb66012, sleepInk: 0x8fe8ff, sleepCore: 0x13718a, heartInk: 0xffad98, heartCore: 0xa85229,
    streakCore: 0xe4faff, screen: null, narrowFloor: true,
  },
  fosfor: {
    modelLight: 0xa5ffe7, modelShadow: 0x075423, floor: 0x45e549, contact: 0x000000,
    streakA: 0x89ffde, streakB: 0x7dffd9, streakC: 0x90ffe0, streakD: 0xa9ffe9,
    stepsInk: 0xffa1a9, stepsCore: 0xb81f2d, sleepInk: 0xffa1a9, sleepCore: 0xb81f2d, heartInk: 0xffa1a9, heartCore: 0xb81f2d,
    streakCore: 0xa5ffe7, screen: [0x4eff52, 0xdffffb], narrowFloor: true,
  },
  baski: {
    modelLight: 0xffffff, modelShadow: 0x534d60, floor: 0xd96629, contact: 0x222940,
    streakA: 0xa53d18, streakB: 0x316d92, streakC: 0x2c6182, streakD: 0xd8a37b,
    stepsInk: 0xffc593, stepsCore: 0xa14d0b, sleepInk: 0xa6afee, sleepCore: 0x343b7a, heartInk: 0xffabc7, heartCore: 0xa85229,
    streakCore: 0x40456a, screen: null, narrowFloor: false,
  },
  pist: {
    modelLight: 0xf6f7f5, modelShadow: 0x514744, floor: 0xff5724, contact: 0x040405,
    streakA: 0xff6b39, streakB: 0xff6b39, streakC: 0x47d7bf, streakD: 0xf1f0e2,
    stepsInk: 0xff6b39, stepsCore: 0xae3819, sleepInk: 0x47d7bf, sleepCore: 0x006d63, heartInk: 0xf1f0e2, heartCore: 0xa85229,
    streakCore: 0xf6f7f5, screen: null, narrowFloor: true,
  },
  kehribar: {
    modelLight: 0xfff9ee, modelShadow: 0x4a4334, floor: 0xf0c478, contact: 0x040405,
    streakA: 0xf0c478, streakB: 0xa6c8e6, streakC: 0xa09aff, streakD: 0x48f8b0,
    stepsInk: 0xa6c8e6, stepsCore: 0x405e99, sleepInk: 0xa09aff, sleepCore: 0x5d67cc, heartInk: 0xff7a8a, heartCore: 0xb2285e,
    streakCore: 0xfff9ee, screen: null, narrowFloor: false,
  },
};
