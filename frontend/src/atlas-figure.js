// Turns a loaded glTF athlete into the Atlas figure: an unlit, photo-textured "porcelain" material
// tinted by the theme inks, the skin-weight repairs (atlas-bind.js) and the breath (atlas-rig.js).
// The model's own Pearl material (a highlight shell) is hidden, as in the prototype.
import { DoubleSide, MeshBasicMaterial } from 'three';
import { bindNeck, bindSleeves } from './atlas-bind.js';
import { createRig } from './atlas-rig.js';
import motionChunk from './atlas/motion.glsl?raw';
import tintChunk from './atlas/tint.glsl?raw';

/** @typedef {Record<string, {value: any}>} Uniforms three.js uniform slots shared by every material */

/**
 * The figure's material: the model's texture without lighting, cut at its alpha edge, recoloured in
 * the fragment shader and deformed by the shape and the cloth lag in the vertex shader.
 * @param {any} source the model's three.js material (its texture is kept, the rest released)
 * @param {Uniforms} uniforms
 */
function unlitMaterial(source, uniforms) {
  const map = source.map;
  map.anisotropy = 4;
  const material = new MeshBasicMaterial({ map, alphaTest: .14, side: DoubleSide });
  material.onBeforeCompile = (/** @type {{uniforms: Uniforms, vertexShader: string, fragmentShader: string}} */ shader) => {
    Object.assign(shader.uniforms, uniforms);
    shader.vertexShader = 'uniform vec4 shapeData; uniform vec2 fabric; uniform float stature, hemY;\n' +
      shader.vertexShader.replace('#include <skinning_vertex>', `#include <skinning_vertex>\n${motionChunk}`);
    shader.fragmentShader = 'uniform vec3 modelLight, modelShadow;\n' +
      shader.fragmentShader.replace('#include <opaque_fragment>', tintChunk);
  };
  source.dispose();
  return material;
}

/** @param {any} mesh */
const isNeck = mesh => mesh.parent?.name === 'Shell_neck' || /^neck(?:_|$)/.test(mesh.name);
/** @param {any} mesh */
const isSleeveOrTorso = mesh => /core|arm_[RL]|leg_[RL]/.test(`${mesh.parent?.name} ${mesh.name}`);

/** @param {any} mesh */
const pearl = mesh => mesh.material?.name === 'Pearl';

/**
 * GLTFLoader can deliver a scene even when decoding a texture failed. The photo's alpha
 * defines the cutout on every visible shell, so validate before changing any materials.
 * @param {any[]} meshes
 */
function requirePhotoTextures(meshes) {
  const shells = meshes.filter(mesh => !pearl(mesh));
  if (!shells.length || shells.some(mesh => !mesh.material?.map?.isTexture)) throw new Error('Atlas figure: missing photo texture');
}

/**
 * Prepares a loaded model in place and returns its rig (null for a model without the Atlas joints,
 * which then stands still) and its triangle count.
 * @param {any} root three.js Object3D, the glTF scene
 * @param {{female: boolean, uniforms: Uniforms}} parts
 */
export function prepareFigure(root, { female, uniforms }) {
  /** @type {any[]} */
  const meshes = [];
  root.traverse((/** @type {any} */ node) => { if (node.isMesh) meshes.push(node); });
  requirePhotoTextures(meshes);
  /** @type {((moving: boolean) => void)[]} */
  const sleeves = [];
  let triangles = 0;
  for (const mesh of meshes) {
    if (pearl(mesh)) { mesh.visible = false; continue; }
    if (mesh.isSkinnedMesh && isNeck(mesh)) bindNeck(mesh, female);
    else if (mesh.isSkinnedMesh && isSleeveOrTorso(mesh)) sleeves.push(bindSleeves(mesh, female));
    triangles += (mesh.geometry.index?.count ?? mesh.geometry.attributes.position.count) / 3;
    mesh.material = unlitMaterial(mesh.material, uniforms);
    mesh.frustumCulled = false;
  }
  const rig = createRig(root, { female, sleeves, fabric: uniforms.fabric.value });
  return { rig, triangles };
}
