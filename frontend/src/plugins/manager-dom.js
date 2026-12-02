import { failure, t } from './strings.js';

/** @template {keyof HTMLElementTagNameMap} K @param {K} tag @param {string} [text] */
export function el(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

/** @param {HTMLElement} parent @param {string} label @param {string | number} value */
export function fact(parent, label, value) {
  const row = el('p');
  row.className = 'plugin-fact';
  row.append(el('strong', label), el('span', String(value)));
  parent.append(row);
}

/** @param {HTMLElement} parent @param {string} title */
export function group(parent, title) {
  const section = el('section');
  section.className = 'plugin-group';
  section.append(el('h3', title));
  parent.append(section);
  return section;
}

/** @param {import('./management').Page} page @param {string} text */
export function warning(page, text) {
  const line = el('p', text);
  line.className = 'plugin-warning';
  page.panel.append(line);
}

/** @param {import('./management').Language} lang @param {string} iso */
export function timestamp(lang, iso) {
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? new Date(ms).toLocaleString(lang, { timeZone: 'UTC', timeZoneName: 'short' }) : t(lang, 'unavailable');
}

/** @param {HTMLElement} mount @param {import('./management').Options} options
 * @param {(target:import('./management').View)=>Promise<void>} open @param {AbortSignal} signal */
export function makePage(mount, options, open, signal) {
  const lang = options.locale;
  const header = el('header'), panel = el('div'), notice = el('p');
  const frame = el('section');
  frame.className = 'plugin-manager';
  header.className = 'plugin-toolbar';
  panel.className = 'plugin-scroll';
  panel.tabIndex = 0;
  panel.setAttribute('role', 'region');
  panel.setAttribute('aria-label', t(lang, 'plugins'));
  notice.className = 'plugin-notice';
  notice.setAttribute('role', 'status');
  frame.setAttribute('aria-label', t(lang, 'plugins'));
  frame.append(header, notice, panel);
  const restoreFocus = mount.contains(document.activeElement);
  mount.replaceChildren(frame);
  let busy = false;
  /** @type {import('./management').Page} */
  const page = {
    lang, panel, signal, api: {request: (parts, opts = {}) => options.api.request(parts, {...opts, signal})},
    open: target => signal.aborted ? Promise.resolve() : open(target),
    message(text) { if (!signal.aborted) notice.textContent = text; },
    onBack(action) { header.replaceChildren(page.button(t(lang, 'back'), action, false, true), el('h2', t(lang, 'plugins'))); },
    button(label, action, disabled = false, navigation = false) {
      const button = el('button', label);
      button.type = 'button';
      button.disabled = disabled;
      button.addEventListener('click', async () => {
        if ((busy && !navigation) || signal.aborted || button.disabled) return;
        busy = true;
        button.setAttribute('aria-busy', 'true');
        if (!navigation) panel.setAttribute('aria-disabled','true');
        try { await action(); }
        catch (err) { page.message(failure(lang, err)); }
        finally { busy = false; button.removeAttribute('aria-busy'); panel.removeAttribute('aria-disabled'); }
      });
      return button;
    },
  };
  if (restoreFocus) panel.focus();
  return {page, header, notice};
}
