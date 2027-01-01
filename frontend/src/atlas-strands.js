// The stripes of the upward transition: a staggered grid of instanced bars over the figure, plus
// 440 free trails that bridge the leaving and arriving athlete without sampling either silhouette.
// Fixed seeds and alternating rows give stable hairline gaps without shimmer.
import { InstancedBufferAttribute, InstancedBufferGeometry, Mesh, PlaneGeometry, ShaderMaterial } from 'three';
import coverChunk from './atlas/cover.glsl?raw';
import vertexShader from './atlas/strands-vertex.glsl?raw';
import fragmentShader from './atlas/strands-fragment.glsl?raw';

const ROWS = 90, HALF_COLUMNS = 47, TRAILS = 440;

/** Grid cells (column, row, two seeds) and trails (seed, −1, two seeds), the prototype's sequence. */
function strandCells() {
  const points = [];
  let state = 173;
  const rand = () => ((state = Math.imul(state, 1664525) + 1013904223 >>> 0) / 4294967296);
  for (let row = 0; row < ROWS; row++) for (let col = -HALF_COLUMNS; col <= HALF_COLUMNS; col++) points.push(col + .5 * (row % 2), row + .5, rand(), rand());
  for (let i = 0; i < TRAILS; i++) points.push(rand(), -1, rand(), rand());
  return new Float32Array(points);
}

/**
 * @param {Record<string, {value: any}>} uniforms shared with the compositing pass
 * @returns {any} three.js Mesh drawn over the composited figure
 */
export function createStrands(uniforms) {
  const geometry = new InstancedBufferGeometry().copy(new PlaneGeometry(1, 1));
  const cells = strandCells();
  geometry.setAttribute('cell', new InstancedBufferAttribute(cells, 4));
  geometry.instanceCount = cells.length / 4;
  const material = new ShaderMaterial({
    uniforms, transparent: true, depthTest: false, depthWrite: false,
    vertexShader: `${coverChunk}\n${vertexShader}`, fragmentShader,
  });
  const strands = new Mesh(geometry, material);
  strands.frustumCulled = false;
  strands.renderOrder = 1;
  return strands;
}
