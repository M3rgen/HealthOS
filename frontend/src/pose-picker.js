// Genel bakış › Profil: the figure's pose. A small button in the figure's corner opens the five
// poses; a pick is kept in this browser (pose-choice.js) and handed to the body viewer, which eases
// into it (body-pose.js). The viewer loads later; until then it only remembers the pose.
import { $, $$, setAttr } from './dom.js';
import { t } from './i18n/index.js';
import { wirePopover } from './popover-menu.js';
import { cleanPose, storedPose } from './pose-choice.js';

/** @param {{setPose: (pose: import('./pose-choice.js').Pose) => void}} body the object setupBodyLoader returns */
export function setupPosePicker(body) {
  const text = t.overview.profile.pose;
  const trigger = $('figure-pose');
  const popover = $('figure-pose-menu');
  const options = $$('[data-pose]', popover);
  let current = storedPose();

  function paint() {
    setAttr(trigger, 'aria-label', text.trigger(text[current]));
    for (const option of options) setAttr(option, 'aria-pressed', String(option.dataset.pose === current));
  }
  wirePopover(popover, trigger, options);
  for (const option of options) {
    option.addEventListener('click', () => {
      current = storedPose(cleanPose(option.dataset.pose));
      paint();
      body.setPose(current);
      popover.hidePopover();
    });
  }
  paint();
  body.setPose(current);
}
