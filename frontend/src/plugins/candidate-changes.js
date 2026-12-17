import { el, fact, group, warning } from './manager-dom.js';
import { t } from './strings.js';

/** @typedef {import('./management').Page} Page */
/** @typedef {import('./management').ReleaseChanges} Changes */
/** @typedef {Parameters<typeof t>[1]} Label */

/** @param {Page} page @param {Changes} changes */
export function candidateChanges(page, changes) {
  const {lang} = page;
  const section = group(page.panel, t(lang,'updateChanges'));
  const notice = (/** @type {HTMLElement} */ panel, /** @type {Label} */ label) =>
    warning({...page, panel}, t(lang,label));
  fact(section, t(lang,changes.direction === 'downgrade' ? 'version' : 'upgrade'), changes.from_version + ' → ' + changes.to_version);
  if (changes.direction === 'downgrade') notice(section,'downgrade');

  const list = el('ul');
  list.className = 'plugin-changes';
  const item = (/** @type {string} */ label) => {
    const row = el('li');
    row.append(el('strong', label));
    list.append(row);
    return row;
  };
  /** @template T @param {string} label @param {{before:T, after:T, changed:boolean} | null} diff
   * @param {(value:T) => string} display @param {Label} [alert] */
  function values(label, diff, display, alert) {
    if (!diff?.changed) return;
    const row = item(label);
    fact(row, t(lang,'before'), display(diff.before));
    fact(row, t(lang,'after'), display(diff.after));
    if (alert) notice(row,alert);
  }
  /** @template T @param {Label} label @param {{added:T[], removed:T[]}} diff
   * @param {(value:T) => string} display @param {Label} [alert] */
  function items(label, diff, display, alert) {
    if (!diff.added.length && !diff.removed.length) return;
    const row = item(t(lang,label));
    if (diff.added.length) fact(row, t(lang,'added'), diff.added.map(display).join(', '));
    if (diff.removed.length) fact(row, t(lang,'removedItems'), diff.removed.map(display).join(', '));
    if (alert && diff.added.length) notice(row,alert);
  }

  const health = ['none', 'read', 'write'];
  const expands = health.indexOf(changes.health_data.after) > health.indexOf(changes.health_data.before);
  values(t(lang,'health'), changes.health_data, value => t(lang,value), expands ? 'healthExpanded' : undefined);
  values(t(lang,'secretAccess'), changes.secrets, value => t(lang,value ? 'yes' : 'no'), changes.secrets.after ? 'secretsExpanded' : undefined);
  items('hosts', changes.outbound_hosts, String, 'hostsExpanded');
  values(t(lang,'purposes'), changes.purposes, value => value[lang]);
  items('extensions', changes.extensions, String);
  items('packages', changes.requires_packages, String);
  items('receiver', changes.receivers, value => [
    value.handler, value.method + ' ' + value.path, t(lang,'secret') + ' ' + value.secret,
    value.max_body_bytes + ' ' + t(lang,'limit'), value.requests_per_minute + ' ' + t(lang,'rpm'),
  ].join(' · '), 'receiversExpanded');
  sourceChanges(list, lang, changes.read_source);
  items('settings', changes.settings, String);
  for (const [name, diff] of Object.entries(changes.settings.required_changed)) {
    values(t(lang,'settings') + ' · ' + name, diff, value => t(lang,value ? 'required' : 'optional'));
  }
  values(t(lang,'migrationHead'), changes.migration_head, value => value ?? t(lang,'none'), changes.adds_migrations ? 'migrationWarning' : undefined);
  values(t(lang,'compatibility'), changes.compatibility, value => 'HealthOS ≥ ' + value.healthos_min + ' · < ' + value.healthos_max_exclusive + ' · API ' + value.plugin_api);
  values(t(lang,'publisher'), changes.publisher, value => [
    value.repository, t(lang,'ownerId') + ' ' + value.owner_id, t(lang,'repoId') + ' ' + value.repository_id,
  ].join(' · '), changes.publisher_changed ? 'publisherChanged' : undefined);
  section.append(list.childElementCount ? list : el('p', t(lang,'sameDeclarations')));
}

/** @param {HTMLElement} list @param {import('./management').Language} lang
 * @param {import('./management').ReleaseChanges['read_source']} change */
function sourceChanges(list, lang, change) {
  if (!change) return;
  const row = el('li');
  row.append(el('strong',t(lang,'readSource')));
  const describe = /** @param {import('./management').ReadSource|null} value */ value =>
    value ? value.purpose[lang] + ' · ' + value.secret : t(lang,'none');
  if (change.changed) {
    fact(row,t(lang,'before'),describe(change.before));
    fact(row,t(lang,'after'),describe(change.after));
  } else {
    fact(row,t(lang,'purposes'),describe(change.after));
  }
  if (change.after) row.append(el('p',t(lang,'readSourceReview')));
  list.append(row);
}
