// The figure's body-shape and pose animation: morph influences, the pose's joints, height scale,
// grounding and contact shadows, and the camera fit that follows them. Holds no renderer of its
// own; it only marks the scene dirty.
import { fitCamera } from './body-camera.js';
import { normalReliefScale } from './body-metrics.js';
import { createClock, createPoser } from './body-pose.js';
import { FOV, PEDESTAL_WIDTH } from './body-scene.js';
import { placeContacts } from './body-shape.js';

// While a shape or pose changes, the silhouette samples every 16th vertex (a frame stays cheap on a
// slow phone); at rest it takes all.
const COARSE = 16;
/** @type {readonly ('fat'|'muscle'|'scale')[]} */
const KEYS = ['fat', 'muscle', 'scale'];

/**
 * Frames the figure; keeps the pedestal's 2:1 screen ellipse: depth on the ground = width / (2 · sin(view angle)).
 * @param {HTMLElement} container @param {import('./body-types').Stage} stage @param {import('./body-model.js').Figure} parts @param {number} scale
 */
function frameFigure(container, { camera, pedestal }, parts, scale) {
  const w = container.clientWidth, h = container.clientHeight;
  if (!w || !h) return false;
  const distance = fitCamera(camera, { bands: parts.shape.bands, scale }, w, h, FOV);
  const viewAngle = Math.max(Math.atan2(camera.position.y, camera.position.z), .05);
  pedestal.scale.set(PEDESTAL_WIDTH, Math.min(PEDESTAL_WIDTH / (2 * Math.sin(viewAngle)), distance * 1.2), 1);
  return true;
}

/**
 * Morphs move the feet a few millimetres and a pose lifts one foot: the figure stands on its lowest point.
 * @param {import('./body-types').Stage} stage @param {import('./body-model.js').Figure} parts @param {boolean} coarse
 */
function ground({ normalizer, contacts }, parts, coarse) {
  if (!parts.shape.measure(coarse ? COARSE : 1)) return;
  normalizer.position.y = -parts.shape.minY;
  placeContacts(contacts, parts.shape.feet);
}

/** The eased change of shape between two {fat, muscle, scale} states, started by the next frame. */
function createShapeTween() {
  const current = { fat: 0, muscle: 0, scale: 1 }, clock = createClock();
  let from = { ...current }, to = { ...current };
  return {
    current, clock,
    /** Returns whether the shape changes. @param {typeof current} target @param {boolean} animate */
    moveTo(target, animate) {
      to = target;
      if (to.fat === current.fat && to.muscle === current.muscle && to.scale === current.scale) return false;
      from = { ...current };
      clock.start(animate);
      if (!animate) Object.assign(current, to);
      return true;
    },
    /** Advances a running change; true when it moved. @param {number} timestamp */
    advance(timestamp) {
      if (!clock.step(timestamp)) return false;
      for (const key of KEYS) current[key] = from[key] + (to[key] - from[key]) * clock.k;
      return true;
    },
  };
}

/**
 * @param {object} options
 * @param {HTMLElement} options.container
 * @param {import('./body-types').Stage} options.stage objects of body-scene.js
 * @param {import('./body-model.js').Figure} options.parts filled by prepareModel
 * @param {{dirty: boolean}} options.flags
 * @param {typeof import('./body-metrics.js').DEFAULT_NORMAL_RELIEF} options.defaultRelief
 */
export function createMorphAnimator({ container, stage, parts, flags, defaultRelief }) {
  const { figure } = stage;
  const tween = createShapeTween(), current = tween.current;
  const poser = createPoser();
  let relief = defaultRelief;

  const influences = () => ({
    fat_high: Math.max(current.fat, 0), fat_low: Math.max(-current.fat, 0),
    muscle_high: Math.max(current.muscle, 0), muscle_low: Math.max(-current.muscle, 0),
  });

  function apply() {
    const values = /** @type {Record<string, number>} */ (influences());
    for (const { mesh, indices } of parts.bindings) {
      for (const [name, index] of indices) mesh.morphTargetInfluences[index] = values[name];
    }
    const strength = normalReliefScale(values.fat_high, values.fat_low, relief);
    for (const [material, base] of parts.reliefMaterials) material.normalScale.copy(base).multiplyScalar(strength);
    poser.place(values.fat_high);
    ground(stage, parts, tween.clock.running || poser.moving);
    const girth = Math.sqrt(current.scale);
    figure.scale.set(girth, current.scale, girth);
    stage.ground.scale.setScalar(girth);
    container.dataset.morphFat = current.fat.toFixed(3);
    container.dataset.morphMuscle = current.muscle.toFixed(3);
    container.dataset.heightScale = current.scale.toFixed(3);
    container.dataset.normalScale = strength.toFixed(3);
    flags.dirty = true;
  }

  function fitView() {
    if (frameFigure(container, stage, parts, current.scale)) flags.dirty = true;
  }

  return {
    fitView,
    /** @param {typeof relief} value */
    setRelief(value) { relief = value; },
    refresh() { apply(); fitView(); },
    get pose() { return poser.pose; },
    /** Reads the joints and pose clips of a loaded model; its joints take the current pose. */
    attach: poser.attach,
    detach: poser.detach,
    /** @param {import('./pose-choice.js').Pose} pose @param {boolean} animate */
    setPose(pose, animate) {
      poser.set(pose, animate);
      container.dataset.pose = pose;
      if (!animate) { apply(); fitView(); }
    },
    /** Advances running changes of shape and pose by one animation frame. @param {number} timestamp */
    step(timestamp) {
      const posing = poser.step(timestamp);
      if (tween.advance(timestamp) || posing) { apply(); fitView(); }
    },
    /** @param {{fat: number, muscle: number, scale: number}} target @param {boolean} animate */
    moveTo(target, animate) {
      if (tween.moveTo(target, animate) && !animate) { apply(); fitView(); }
    },
  };
}
