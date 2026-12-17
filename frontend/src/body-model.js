// Turns a loaded glTF scene into the HealthOS figure: fits it to the 1.75 m contract, swaps its
// materials for the skin material and records its morph bindings and silhouette data. Runs once
// per model; the viewer in body.js only animates the result (morphs, pose, contact shadows).
import { DEFAULT_NORMAL_RELIEF, reliefParams } from './body-metrics.js';
import { makeSkinMaterial } from './body-skin.js';
import { BASE_HEIGHT_M } from './body-shape.js';

export const MORPHS = ['fat_high', 'fat_low', 'muscle_high', 'muscle_low'];

/**
 * @typedef {{skinMaterials: import('./body-types').Material[], reliefMaterials: [import('./body-types').Material, import('./body-types').Vector2][], bindings: {mesh:
 * import('./body-types').Mesh, indices: [string, number][]}[], shape: ReturnType<typeof import('./body-shape.js').createShape>}} Figure
 */

const DETAIL_DEFINES = [['SKIN_DETAIL_NORMAL', 'skinDetailNormal'], ['SKIN_DETAIL_ROUGHNESS', 'skinDetailRoughness']];

// Swaps one source material for the skin material and records it in the viewer's bookkeeping. The
// skin tone is the texture's (the earlier figure's untextured `skinToneHex` tint is gone).
/** @param {import('./body-types').Material} source @param {{skinUniforms: import('./body-types').SkinUniforms, figure: Figure}} parts */
function convertMaterial(source, { skinUniforms, figure }) {
  const material = makeSkinMaterial(source, skinUniforms);
  for (const [define, uniform] of DETAIL_DEFINES) if (skinUniforms[uniform].value) material.defines[define] = '';
  if (material.normalMap) figure.reliefMaterials.push([material, material.normalScale.clone()]);
  figure.skinMaterials.push(material);
  source.dispose(); // textures are now owned by the physical material
  return material;
}

/**
 * Sizes `normalizer` so the model meets the 1.75 m contract with its lowest point at y = 0, measured
 * from the skinned vertices in the pose the joints load in; the floor follows the pose later
 * (body-morphs.js). The model turns about its own origin, where the contract puts the centre of
 * mass (which matters for asymmetric poses).
 * @param {import('./body-types').Object3D} model @param {import('./body-types').Object3D} normalizer @param {Figure['shape']} shape
 */
function fitToContract(model, normalizer, shape) {
  shape.root = model;
  shape.measure();
  // Contract says 1.75 m; normalise anyway so any source unit still frames correctly.
  const height = shape.bands.top, unit = height > 1.4 && height < 2.1 ? 1 : BASE_HEIGHT_M / height;
  normalizer.scale.setScalar(unit);
  normalizer.position.set(0, -shape.minY * unit, 0);
  shape.frame.makeScale(unit, unit, unit);
}

/** The mesh's morph targets that the figure uses, as [name, index]. @param {import('./body-types').Mesh} node @returns {[string, number][]} */
function morphIndices(node) {
  const dict = node.morphTargetDictionary || {};
  return MORPHS.filter(name => name in dict).map(name => [name, dict[name]]);
}

/**
 * @typedef {{figure: Figure, swap: (source: import('./body-types').Material) => import('./body-types').Material, found: Set<string>}} MeshContext
 */

/** Gives one mesh the skin material and records its morph bindings and silhouette. @param {import('./body-types').Mesh} node @param {MeshContext} context */
function prepareMesh(node, { figure, swap, found }) {
  // The figure casts the floor shadow but receives none: the single key light's shadow on the
  // body itself (torso onto the arm, one leg onto the other) showed hard-edged dark patches at
  // several turn angles, and a softer, weaker shadow map still left visible bands.
  node.castShadow = true;
  node.receiveShadow = false;
  // A posed figure reaches past the bounds three.js measures once; it is always in view anyway.
  node.frustumCulled = false;
  node.material = Array.isArray(node.material) ? node.material.map(swap) : swap(node.material);
  const indices = morphIndices(node);
  indices.forEach(([name]) => found.add(name));
  if (indices.length) figure.bindings.push({ mesh: node, indices });
  figure.shape.meshes.push({ mesh: /** @type {any} */ (node) });
}

/**
 * Prepares `model` in place. `figure` receives the viewer's bookkeeping: bindings, reliefMaterials,
 * skinMaterials and shape. Returns the normal relief read from the model's metadata.
 * @param {import('./body-types').Object3D} model the loaded glTF scene
 * @param {{normalizer: import('./body-types').Object3D, skinUniforms: import('./body-types').SkinUniforms, figure: Figure}} parts
 */
export function prepareModel(model, { normalizer, skinUniforms, figure }) {
  model.updateMatrixWorld(true);
  /** @type {Set<string>} */
  const found = new Set();
  const converted = new Map();
  let relief = DEFAULT_NORMAL_RELIEF;
  /** @param {import('./body-types').Material} source */
  const swap = source => {
    if (!converted.has(source)) converted.set(source, convertMaterial(source, { skinUniforms, figure }));
    return converted.get(source);
  };
  model.traverse((/** @type {import('./body-types').ModelNode} */ node) => {
    if (node.userData?.healthos && relief === DEFAULT_NORMAL_RELIEF) relief = reliefParams(node.userData.healthos);
    if (node.isMesh) prepareMesh(node, { figure, swap, found });
  });
  fitToContract(model, normalizer, figure.shape);
  return { relief, found };
}
