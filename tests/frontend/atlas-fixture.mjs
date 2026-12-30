// An invented stand-in for an Atlas athlete, for the figure's unit tests: the same 19 joint names
// and shell layout as the Atlas models (Athlete › hips … and Shell_<part> › <part> meshes), with made-up
// proportions and boxes for meshes. No model file, texture or measurement of a person is used.

// [name, parent, local offset in metres]
const SKELETON = [
  ['hips', null, [0, .95, 0]],
  ['spine', 'hips', [0, .12, 0]], ['chest', 'spine', [0, .18, 0]], ['neck', 'chest', [0, .2, 0]], ['head', 'neck', [0, .08, 0]],
  ...['L', 'R'].flatMap(side => {
    const s = side === 'L' ? 1 : -1;
    return [
      [`clavicle_${side}`, 'chest', [.03 * s, .17, 0]], [`upper_${side}`, `clavicle_${side}`, [.15 * s, 0, 0]],
      [`lower_${side}`, `upper_${side}`, [.02 * s, -.29, 0]], [`hand_${side}`, `lower_${side}`, [0, -.26, .01]],
      [`thigh_${side}`, 'hips', [.09 * s, -.06, 0]], [`shin_${side}`, `thigh_${side}`, [0, -.43, .01]],
      [`foot_${side}`, `shin_${side}`, [0, -.41, -.03]],
    ];
  }),
];

/**
 * @param {any} THREE the three.js module the code under test uses
 * @param {{map?: boolean, byteWeights?: boolean}} [options] map: give the materials a texture (the photo
 *   texture's stand-in); byteWeights: 8-bit normalised skin weights, as in the packaged models
 */
export function athlete(THREE, { map = true, byteWeights = false } = {}) {
  const scene = new THREE.Group();
  scene.name = 'Athlete';
  const bones = new Map();
  for (const [name, parent, offset] of SKELETON) {
    const bone = new THREE.Bone();
    bone.name = name;
    bone.position.set(...offset);
    (parent ? bones.get(parent) : scene).add(bone);
    bones.set(name, bone);
  }
  scene.updateMatrixWorld(true);
  const skeleton = () => new THREE.Skeleton([...bones.values()]);
  const index = name => [...bones.keys()].indexOf(name);
  const material = name => {
    const out = new THREE.MeshStandardMaterial({ map: map ? new THREE.Texture() : null });
    out.name = name;
    return out;
  };
  // [shell, mesh, box size, box centre, joint, material]
  const parts = [
    ['Shell_core', 'core', [.4, .6, .2], [0, 1.25, 0], 'chest', 'Porcelain'],
    ['Shell_core', 'core_1', [.4, .6, .21], [0, 1.25, 0], 'chest', 'Pearl'],
    ['Shell_neck', 'neck_1', [.1, .08, .1], [0, 1.5, 0], 'neck', 'Porcelain'],
    ['Shell_leg_L', 'leg_L', [.12, .85, .12], [.09, .45, 0], 'thigh_L', 'Porcelain'],
  ];
  const meshes = [];
  for (const [shell, name, size, centre, joint, materialName] of parts) {
    const geometry = new THREE.BoxGeometry(...size, 2, 8, 2).translate(...centre);
    const count = geometry.attributes.position.count;
    geometry.setAttribute('skinIndex', new THREE.Uint16BufferAttribute(new Array(count).fill(0).flatMap(() => [index(joint), 0, 0, 0]), 4));
    const weights = new Array(count).fill(0).flatMap(() => [1, 0, 0, 0]);
    geometry.setAttribute('skinWeight', byteWeights
      ? new THREE.Uint8BufferAttribute(weights.map(w => w * 255), 4, true)
      : new THREE.Float32BufferAttribute(weights, 4));
    const mesh = new THREE.SkinnedMesh(geometry, material(materialName));
    mesh.name = name;
    let group = scene.getObjectByName(shell);
    if (!group) { group = new THREE.Group(); group.name = shell; scene.add(group); }
    group.add(mesh);
    scene.updateMatrixWorld(true);
    mesh.bind(skeleton());
    meshes.push(mesh);
  }
  return { scene, meshes, joint: name => bones.get(name) };
}

/** Same skeleton without the arm joints, like the previous product figures: no breath. @param {any} THREE */
export function plainFigure(THREE) {
  const scene = new THREE.Group();
  const mesh = new THREE.Mesh(new THREE.BoxGeometry(.4, 1.75, .2).translate(0, .875, 0), new THREE.MeshStandardMaterial({ map: new THREE.Texture() }));
  mesh.name = 'Body';
  scene.add(mesh);
  return { scene, meshes: [mesh] };
}
