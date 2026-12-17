// The baseline mark beside a card's number (drawn by baseline.css as the number's ::after) explains
// itself on request. A transparent button lies over the drawn mark; hovering, focusing or tapping
// it shows the card's own description line (the hidden #<card>-baseline that the history button
// already names as its description) in a small bubble below the mark, so the card's heading stays
// readable. Escape, a tap elsewhere, leaving or a scroll that moves the mark closes it; Escape is only kept from other
// handlers while focus is on the mark. The button and the bubble are positioned out of flow, so
// the card's layout never changes.
// Loaded with baseline.js, after the cards are painted.

/** @type {HTMLElement | undefined} */
let tip;
/** @type {HTMLButtonElement | null} */
let shownFor = null;
let pointerInside = false;
// True for the frames right after focus opened the bubble: the scroll that focus itself causes
// (bringing the mark into view) moves the bubble instead of closing it.
let focusing = false;

/** @param {HTMLButtonElement} button */
const description = button => document.getElementById(/** @type {string} */ (button.getAttribute('aria-labelledby')));

/** Below the mark when there is room, else above; kept inside the window. @param {HTMLElement} bubble @param {HTMLElement} anchor */
function place(bubble, anchor) {
  const rect = anchor.getBoundingClientRect();
  const gap = 6, edge = 8;
  const left = rect.left + rect.width / 2 - bubble.offsetWidth / 2;
  bubble.style.left = `${Math.max(edge, Math.min(left, innerWidth - bubble.offsetWidth - edge))}px`;
  const below = rect.bottom + gap;
  bubble.style.top = `${below + bubble.offsetHeight <= innerHeight - edge ? below : Math.max(edge, rect.top - gap - bubble.offsetHeight)}px`;
}

export function hideTip() {
  shownFor = null;
  pointerInside = false;
  if (tip?.matches(':popover-open')) tip.hidePopover();
}

/** @param {HTMLButtonElement} button */
function showTip(button) {
  const words = description(button)?.textContent ?? '';
  if (!words || !button.offsetParent) return hideTip();
  if (!tip) tip = createTip();
  tip.textContent = words;
  shownFor = button;
  if (!tip.matches(':popover-open')) tip.showPopover();
  place(tip, button);
}

/** Keep an open bubble in step after a repaint: new words, or closed if its mark went away. */
export function refreshTip() {
  if (shownFor) showTip(shownFor);
}

/** The pointer left the button or the bubble: close unless it moved to the other or the button keeps focus. @param {PointerEvent} event */
function leave(event) {
  if (event.pointerType === 'touch') return;
  const to = /** @type {Node | null} */ (event.relatedTarget);
  if (to && (to === shownFor || tip?.contains(to))) return;
  pointerInside = false;
  if (shownFor && document.activeElement !== shownFor) hideTip();
}

function createTip() {
  const bubble = document.createElement('div');
  bubble.className = 'baseline-tip';
  bubble.popover = 'manual';
  // A copy of the button's own accessible name, for the eye only.
  bubble.setAttribute('aria-hidden', 'true');
  bubble.addEventListener('pointerenter', () => { pointerInside = true; });
  bubble.addEventListener('pointerleave', leave);
  document.body.append(bubble);
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !shownFor) return;
    // Focus on the mark: this Escape is the bubble's. Anywhere else (a bubble opened by hover) it
    // closes the bubble and still reaches whatever else it was meant for.
    if (document.activeElement === shownFor) {
      event.preventDefault();
      event.stopPropagation();
    }
    hideTip();
  }, true);
  document.addEventListener('pointerdown', event => {
    const target = /** @type {Node} */ (event.target);
    if (shownFor && !shownFor.contains(target) && !bubble.contains(target)) hideTip();
  }, true);
  addEventListener('resize', hideTip);
  // Only a scroll that carries the mark (the card, the page) leaves the bubble behind.
  addEventListener('scroll', event => {
    const scrolled = event.target;
    if (!shownFor || !(scrolled instanceof Node) || !scrolled.contains(shownFor)) return;
    if (focusing) place(bubble, shownFor);
    else hideTip();
  }, true);
  return bubble;
}

/** The button over the drawn mark, right after the number. @param {HTMLElement} value @param {string} card */
export function markButton(value, card) {
  const next = value.nextElementSibling;
  if (next instanceof HTMLButtonElement && next.classList.contains('baseline-mark')) return next;
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'baseline-mark';
  // Named by the card's description line itself: no second wording to keep in step.
  button.setAttribute('aria-labelledby', `${card}-baseline`);
  button.addEventListener('focus', () => {
    // A mark painted while its card was hidden (a phone's overview tab) is first laid over by the
    // size observer in the next frame; focus can land sooner, so lay it now, before the bubble.
    coverMark(value, button);
    showTip(button);
    // Scroll events of this frame are dispatched before its animation frame callbacks.
    focusing = true;
    requestAnimationFrame(() => requestAnimationFrame(() => { focusing = false; }));
  });
  button.addEventListener('blur', () => { if (!pointerInside) hideTip(); });
  button.addEventListener('click', () => showTip(button));
  button.addEventListener('pointerenter', event => {
    if (event.pointerType === 'touch') return;
    pointerInside = true;
    showTip(button);
  });
  button.addEventListener('pointerleave', leave);
  value.after(button);
  return button;
}

/**
 * Lay the button over the drawn mark: from where the number's own target ends (the gap before
 * the mark included) to the end of the centred line, and as tall as the number's line. Both sides
 * are at least 24 px, or as tall as the number's own target where that is larger (44 px on touch
 * layouts, dashboard-explanation.css), where the card has the room; the height is centred on the
 * line. Nothing is measured when the mark is not drawn.
 * @param {HTMLElement} value @param {HTMLButtonElement} button
 */
export function coverMark(value, button) {
  const parent = button.offsetParent;
  if (!parent || !value.hasAttribute('data-baseline') || value.hasAttribute('data-baseline-cramped')) {
    if (shownFor === button) hideTip();
    return;
  }
  const { start, end, limit, top, height } = markBox(value, parent);
  const base = parent.getBoundingClientRect();
  // Held from the centre, as the centred number is, and never past the card's edge: a width
  // change that lands before the next measurement cannot carry the button out of the card.
  const left = parent.clientLeft, centre = base.left + left + parent.clientWidth / 2;
  button.style.left = `calc(50% + ${start - centre}px)`;
  button.style.maxWidth = `calc(50% - ${start - centre}px + ${limit - (base.left + left + parent.clientWidth)}px)`;
  button.style.top = `${top - base.top - parent.clientTop}px`;
  button.style.width = `${Math.max(0, end - start)}px`;
  button.style.height = `${height}px`;
}

/** The mark's target in window coordinates. @param {HTMLElement} value @param {Element} parent */
function markBox(value, parent) {
  const number = value.firstElementChild ?? value;
  const range = document.createRange();
  range.selectNodeContents(number);
  const text = range.getBoundingClientRect(), line = value.getBoundingClientRect();
  const target = number.getBoundingClientRect();
  const card = value.closest('.metric-card') ?? parent;
  const limit = card.getBoundingClientRect().left + card.clientLeft + card.clientWidth;
  const least = Math.max(24, Math.round(number === value ? 0 : target.height));
  const start = Math.max(text.right, number === value ? text.right : target.right);
  const height = Math.max(line.height, least);
  return { start, end: Math.min(Math.max(line.left + line.right - text.left, start + least), limit), limit,
    top: line.top - (height - line.height) / 2, height };
}
