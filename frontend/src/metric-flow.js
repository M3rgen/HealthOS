// The visual layer lasts one transition. Keep the formatted text in normal flow for
// hit testing, accessible descriptions and layout, including the personal range mark.
import NumberFlow, { canAnimate, prefersReducedMotion } from 'number-flow';
import { locale } from './locale.js';
import './styles/metric-flow.css';

// The three card formatters output whole numbers with Turkish or English grouping.
// Sleep may contain both hours and minutes. Match the minute field from the right.
/** @param {string} label */
const fields = label => Array.from(label.matchAll(/[0-9][0-9.,]*/g),
  match => ({ start: match.index, text: match[0], value: Number(match[0].replace(/[.,]/g, '')) }));

/** @param {Text} text @param {string} previous @param {string} label */
export function roll(text, previous, label) {
  if (!canAnimate || prefersReducedMotion?.matches) return;
  const before = fields(previous);
  const after = fields(label);
  for (let i = after.length - 1; i >= 0; i--) {
    const from = before.at(i - after.length);
    const to = after[i];
    if (!from || from.value === to.value) continue;
    const flow = new NumberFlow();
    flow.locales = locale;
    flow.transformTiming = { duration: 540, easing: 'cubic-bezier(.22, 1, .36, 1)' };
    flow.opacityTiming = { duration: 260, easing: 'ease-out' };
    flow.setAttribute('aria-hidden', 'true');
    flow.update(from.value);
    const wrapper = document.createElement('span');
    wrapper.className = 'metric-flow';
    const part = text.splitText(to.start);
    part.splitText(to.text.length);
    part.replaceWith(wrapper);
    const digits = document.createElement('span');
    digits.append(part);
    wrapper.append(digits, flow);
    const restore = () => wrapper.replaceWith(part);
    if (!flow.shadowRoot?.styleSheets.length) {
      restore();
      continue;
    }
    flow.addEventListener('animationsfinish', restore, { once: true });
    flow.update(to.value);
    if (!flow.computedAnimated) restore();
  }
}
