// The default look while the user agrees to something, or is told why the page is left. A theme may pass
// every rule of docs/plugins/THEMES.md and still paint a warning in the colour of its ground, so on these
// steps its sheet is switched off (plainTheme in theme-ids.js), as the login page does without themes. It stays
// loaded: the theme is back at once, also one that is only being tried, and `<html data-theme>` keeps saying
// which one it is. The warnings that stand on the page with a theme in force are not worth such a switch; they
// have colours of their own (styles/accessibility.css).
import { plainTheme } from './theme-ids.js';

/** The steps that show the default look. This list alone decides. */
const STEPS = ['plugins', 'approval', 'login'];

/** The open steps, each with its element if it has one. @type {Map<symbol, Element | undefined>} */
const open = new Map();

/**
 * Decides which look the page has now. A step whose element stands in something `hidden` does not count. Whoever
 * hides or shows such a thing calls this in the same task, so that the question's first frame is right: WebKit
 * can report a new size to an observer one frame late. The look comes before the question: Firefox can give what
 * is new on the page a style of the theme although its sheet was switched off in the same task, and a control
 * with a transition then fades from there. So `showing` says before it happens that the hidden thing will be shown.
 * @param {boolean} [showing]
 */
export function settleLook(showing) {
  plainTheme([...open.values()].some(node => showing || !node?.closest('[hidden]')));
}

/**
 * Shows the default look until the returned function is called; to be called before the step is on the page.
 * With `node`, the element the step will stand in, only while that is not hidden (settleLook).
 * @param {string} step @param {Element} [node] @returns {() => void}
 */
export function plainLook(step, node) {
  const key = Symbol(step);
  if (STEPS.includes(step)) open.set(key, node);
  settleLook();
  return () => { open.delete(key); settleLook(); };
}
