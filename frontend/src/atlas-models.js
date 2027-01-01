// Which file each figure loads, and the framing each Atlas athlete was built for. No three.js here:
// the dev-server plugin (../atlas-dev-models.js) reads the same names.
//
// The files come from a manifest, public/models/figures.json: {"male": "<file>", "female": "<file>"},
// file names inside /models (served without long caching, unlike the hashed models). A figure may
// be absent: the viewer then keeps the page's silhouette and never shows the other athlete instead.
// A deployment adds or replaces a figure by adding its file and its line there, with no code change.
// The build's figure budget counts every file the manifest lists (build-budget.js).
//
// The public build still lists the previous figures until the Atlas models are packaged; during
// development `HEALTHOS_ATLAS_MODELS=<folder with male.glb and/or female.glb> npx vite` answers
// the manifest with the raw Atlas files of that folder instead (dev server only).

/** @typedef {'male' | 'female'} Figure */
/** @typedef {Partial<Record<Figure, string>>} FigureFiles model URL per figure; a missing key is an absent figure */

export const MANIFEST_URL = '/models/figures.json';
/** @type {readonly Figure[]} */
export const FIGURES = Object.freeze(['male', 'female']);
const FILE_NAME = /^[\w.-]+\.glb$/;

/**
 * Per athlete: standing height in model units (metres), the camera's centre height, and the height
 * of the jacket hem the cloth lag follows (motion.glsl).
 * @type {Readonly<Record<Figure, {stature: number, mid: number, hem: number}>>}
 */
export const FRAMING = Object.freeze({
  male: Object.freeze({ stature: 1.81, mid: .905, hem: .505 }),
  female: Object.freeze({ stature: 1.72, mid: .864, hem: .56 }),
});

/** Anything but 'female' is the male figure. @param {unknown} value @returns {Figure} */
export const cleanFigure = value => (value === 'female' ? 'female' : 'male');

/**
 * The model URLs of an unvalidated manifest: plain file names only (no paths, no other origin);
 * anything else leaves that figure absent.
 * @param {unknown} value @returns {FigureFiles}
 */
export function cleanManifest(value) {
  /** @type {FigureFiles} */
  const files = {};
  const record = value && typeof value === 'object' ? /** @type {Record<string, unknown>} */ (value) : {};
  for (const figure of FIGURES) {
    const name = Object.hasOwn(record, figure) ? record[figure] : undefined;
    if (typeof name === 'string' && FILE_NAME.test(name)) files[figure] = `/models/${name}`;
  }
  return files;
}

/** @param {typeof fetch} [load] @returns {Promise<FigureFiles>} rejects when the manifest cannot be read */
export async function fetchManifest(load = fetch) {
  const response = await load(MANIFEST_URL, { credentials: 'same-origin' });
  if (!response.ok) throw new Error(`${MANIFEST_URL}: ${response.status}`);
  return cleanManifest(await response.json());
}
