// A small choice menu in a popover next to its trigger button (the profile's sex, the figure's
// pose): placed inside the window, focus on the current choice while open, back on the trigger
// once it closes. The choices are buttons with aria-pressed; the caller handles a pick.
import { setAttr } from './dom.js';

/** Above the trigger when there is room, else below; kept inside the window. @param {HTMLElement} popover @param {HTMLElement} trigger */
function place(popover, trigger) {
  const rect = trigger.getBoundingClientRect();
  const gap = 8, edge = 12;
  const left = rect.left + rect.width / 2 - popover.offsetWidth / 2;
  popover.style.left = `${Math.max(edge, Math.min(left, window.innerWidth - popover.offsetWidth - edge))}px`;
  const above = rect.top - gap - popover.offsetHeight;
  popover.style.top = `${above >= edge ? above : Math.min(rect.bottom + gap, window.innerHeight - popover.offsetHeight - edge)}px`;
}

/**
 * Opening puts focus on the current answer (Tab moves between the choices); closing (Escape,
 * a click outside, a choice) gives focus back to the trigger.
 * @param {HTMLElement} popover @param {HTMLElement} trigger @param {HTMLElement[]} options
 */
export function wirePopover(popover, trigger, options) {
  popover.addEventListener('beforetoggle', event => {
    if (/** @type {ToggleEvent} */ (event).newState === 'closed' && popover.contains(document.activeElement)) trigger.focus();
  });
  popover.addEventListener('toggle', event => {
    const open = /** @type {ToggleEvent} */ (event).newState === 'open';
    setAttr(trigger, 'aria-expanded', String(open));
    if (!open) return;
    place(popover, trigger);
    (options.find(option => option.getAttribute('aria-pressed') === 'true') ?? options[0]).focus();
  });
  window.addEventListener('resize', () => { if (popover.matches(':popover-open')) place(popover, trigger); });
}
