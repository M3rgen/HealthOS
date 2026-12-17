import { fullDateTime } from './dates.js';
import { $, setText } from './dom.js';
import { num } from './format.js';
import { en, tr } from './i18n/identity-rules.js';
import { language } from './i18n/index.js';
import './styles/identity-rules.css';

const text = language === 'en' ? en : tr;

/** @typedef {{group: string, rule: string, scope: keyof typeof tr.scopes, count: number | null}} Rule */
/** @typedef {{checked_at: string, runs: number, last_run_at: string | null, rules: Rule[]}} Report */

/** @param {Record<string, string>} labels @param {string} id */
function label(labels, id) {
  return Object.hasOwn(labels, id) ? labels[id] : id;
}

/**
 * @param {HTMLTableRowElement} row @param {string} value
 * @param {'col' | 'rowgroup' | 'row'} scope
 */
function header(row, value, scope) {
  const cell = document.createElement('th');
  cell.scope = scope;
  cell.textContent = value;
  row.append(cell);
  return cell;
}

/** @param {Rule[]} rules */
function ruleTable(rules) {
  const table = document.createElement('table');
  const titles = table.createTHead().insertRow();
  for (const title of [text.rule, text.value, text.scope]) header(titles, title, 'col');

  /** @type {Map<string, HTMLTableSectionElement>} */
  const groups = new Map();
  for (const rule of rules) {
    let body = groups.get(rule.group);
    if (!body) {
      body = table.createTBody();
      header(body.insertRow(), label(text.groups, rule.group), 'rowgroup').colSpan = 3;
      groups.set(rule.group, body);
    }
    const row = body.insertRow();
    header(row, label(text.rules, rule.rule), 'row');
    row.insertCell().textContent = rule.count === null ? text.missing : num(rule.count);
    row.insertCell().textContent = label(text.scopes, rule.scope);
  }
  return table;
}

/** @param {{request: typeof import('./api.js').request, getZone: () => string}} options */
export function setupIdentityRules({ request, getZone }) {
  const panel = $('identity-rules-panel');
  const button = $('identity-rules-count');
  const result = $('identity-rules-result');
  const status = $('identity-rules-status');
  setText($('identity-rules-title'), text.title);
  setText($('identity-rules-hint'), text.hint);
  setText(button, text.count);

  button.addEventListener('click', async () => {
    if (button.disabled) return;
    button.disabled = true;
    setText(status, text.counting);
    try {
      const report = /** @type {Report} */ (await request('/api/identity/rules'));
      const zone = getZone();
      const counted = text.counted(fullDateTime(report.checked_at, zone));
      const runs = report.last_run_at
        ? text.runs(fullDateTime(report.last_run_at, zone), num(report.runs))
        : report.runs === 0 ? text.noRun : '';
      result.replaceChildren(ruleTable(report.rules));
      result.hidden = false;
      setText(status, runs ? `${counted} · ${runs}` : counted);
    } catch {
      setText(status, text.failed);
    } finally {
      button.disabled = false;
    }
  });

  return {
    show: () => { panel.hidden = false; },
    hide: () => { panel.hidden = true; },
  };
}
