import { el, fact, group, warning } from './manager-dom.js';
import { configuration, receiverSettings } from './settings.js';
import { pluginPageHash } from './routes.js';
import { pluginShareURL } from './share.js';
import { errorText, failure, statusText, t } from './strings.js';

/** @typedef {import('./management').Page} Page */
/** @typedef {import('./management').Installed} Installed */
/** @typedef {import('./management').Operation} Operation */
/** @typedef {import('./management').Options} Options */

/** @param {Page} page @param {Options} options */
export async function installationList(page, options) {
  /** @type {import('./management').Inventory} */
  const inventory = await page.api.request([], {query:new URLSearchParams({include_share:'true'})});
  if (page.signal.aborted) return;
  await renderInstallations(page, inventory, options);
  for (const item of inventory.plugins) {
    if (page.signal.aborted) return;
    if (item.current_version) await retainedNotice(page, item, item.current_version, inventory.safe_mode);
  }
}

/** @param {Page} page @param {import('./management').Inventory} inventory @param {Options} options */
async function renderInstallations(page, inventory, options) {
  if (inventory.safe_mode) {
    page.panel.append(el('h3', t(page.lang,'repair')));
    warning(page, t(page.lang, 'repairHint'));
  }
  if (inventory.development && !inventory.safe_mode) await developmentRow(page, inventory.development);
  if (!inventory.development && !inventory.plugins.length) page.panel.append(el('p', t(page.lang, 'emptyInstalled')));
  for (const item of inventory.plugins) installedRow(page, item, inventory.safe_mode, options);
}

/** @param {Page} page @param {import('./management').Development} dev */
async function developmentRow(page, dev) {
  const area = group(page.panel, dev.id);
  fact(area, t(page.lang,'development'), dev.version);
  if (dev.share) shareLink(area, page.lang, dev.id, dev.share);
  try {
    const descriptor = await page.api.request([dev.id,'assets']);
    if (!page.signal.aborted && descriptor.version === dev.version &&
        descriptor.generation === dev.generation && descriptor.archive_sha256 === dev.archive_sha256 && descriptor.frontend.slots.includes('plugin.page')) {
      openPage(area, page.lang, dev.id);
    }
  } catch { /* A backend-only development project has no browser descriptor. */ }
}

/** @param {HTMLElement} area @param {import('./management').Language} lang
 * @param {string} id @param {import('./management').ShareDetails} details */
function shareLink(area, lang, id, details) {
  const href = pluginShareURL(id, details);
  if (!href) return;
  const anchor = el('a', t(lang,'share'));
  anchor.href = String(href); anchor.target = '_blank'; anchor.rel = 'noopener noreferrer';
  area.append(anchor);
}

/** @param {HTMLElement} area @param {import('./management').Language} lang @param {string} id */
function openPage(area, lang, id) {
  const link = el('a', id + ' · ' + t(lang,'openPage'));
  link.href = pluginPageHash(id);
  area.append(link);
}

/** @param {Installed} item @param {boolean} safe @param {string[]|undefined} slots */
function hasPage(item, safe, slots) {
  return !safe && item.state === 'active' && item.enabled && slots?.includes('plugin.page');
}

/** @param {Page} page @param {Installed} item @param {string} version @param {boolean} safe */
async function retainedNotice(page, item, version, safe) {
  const id = item.id;
  try {
    const release = await page.api.request([id,'releases',version]);
    if (page.signal.aborted) return;
    if (hasPage(item, safe, release.manifest?.frontend?.slots)) {
      openPage(page.panel,page.lang,id);
    }
    if (!release.security_notice) return;
    const notice = release.security_notice;
    const alert = group(page.panel, id + ' · ' + statusText(page.lang,notice.state));
    alert.append(el('p',notice.reason[page.lang]));
    if (notice.replacement_version) fact(alert,t(page.lang,'replacement'),notice.replacement_version);
  } catch { if (!page.signal.aborted) warning(page,id + ' · ' + t(page.lang,'unavailable')); }
}

/** @param {Page} page @param {Installed} item @param {boolean} safe @param {Options} options */
function installedRow(page, item, safe, options) {
  const {lang} = page, {id, current_version:version} = item;
  const area = group(page.panel, id);
  fact(area, t(lang,'state'), item.state === 'failed' ? t(lang,'pluginStopped') : statusText(lang,item.state));
  if (version) fact(area,t(lang,'runningVersion'),version);
  if (item.source_status) fact(area,t(lang,'sourceData'),t(lang,item.source_status === 'ok' ? 'available' : 'unavailable'));
  if (item.error_code) fact(area, t(lang,'error'), errorText(lang, item.error_code));
  if (item.operation_id) {
    const opID = item.operation_id;
    area.append(page.button(t(lang,'operation'), async () => {
      const op = await page.api.request(['operations',opID]);
      await page.open({kind:'operation',op});
    }));
  }
  if (version && item.state !== 'removed') installationActions(page, area, item, version, safe);
  recovery(page, area, item);
  appendShare(area, page, id, options);
}

/** @param {Page} page @param {HTMLElement} area @param {Installed} item @param {string} version @param {boolean} safe */
function installationActions(page, area, item, version, safe) {
  const {lang} = page, {id} = item;
  area.append(page.button(t(lang,'settings'), () => page.open({kind:'settings', id, version, safe})));
  if (item.enabled || safe) return;
  if (item.state === 'failed') area.append(el('p', t(lang,'enableAgain')));
  area.append(page.button(t(lang,'enable'), () => page.open({kind:'candidate', id,version,action:'enable',back:'installed'})));
}

/** @param {HTMLElement} area @param {Page} page @param {string} id @param {Options} options */
function appendShare(area, page, id, options) {
  const details = options.shareDetails?.get(id);
  if (details) shareLink(area, page.lang, id, details);
}

/** @param {Page} page @param {HTMLElement} area @param {Installed} item */
function recovery(page, area, item) {
  const {id} = item, {lang} = page;
  if (item.state === 'removed') {
    area.append(page.button(t(lang,'purge'), () => page.open({kind:'purge',id})));
    return;
  }
  const controls = el('div');
  controls.className = 'plugin-actions';
  const keys = {disable:crypto.randomUUID(), remove:crypto.randomUUID()};
  /** @param {'disable'|'remove'} action */
  const submit = async action => {
    const op = await page.api.request([id,action], {method:'POST',body:{idempotency_key:keys[action]}});
    await page.open({kind:'operation',op});
  };
  if (item.enabled) controls.append(page.button(t(lang,'disable'), () => submit('disable')));
  const remove = page.button(t(lang,'remove'), () => {
    controls.replaceChildren(el('p',t(lang,'retained')), page.button(t(lang,'confirmRemove'), () => submit('remove')),
      page.button(t(lang,'keep'), () => page.open({kind:'installed'})));
  });
  controls.append(remove);
  area.append(controls);
}

/** @param {Page} page @param {Extract<import('./management').View,{kind:'settings'}>} selection */
export async function installedSettings(page, selection) {
  const {id, version} = selection;
  /** @type {{manifest:import('./management').Manifest, archive_sha256:string, security_notice:import('./management').Notice|null}} */
  const release = await page.api.request([id,'releases',version]);
  if (page.signal.aborted) return;
  const manifest = release.manifest;
  if (manifest.id !== id || manifest.version !== version) throw Error();
  page.panel.append(el('h3',manifest.name[page.lang] + ' · ' + version));
  fact(page.panel, t(page.lang,'repository'), manifest.repository);
  if (release.security_notice) warning(page, statusText(page.lang,release.security_notice.state) + ' · ' + release.security_notice.reason[page.lang]);
  const receivers = el('div');
  async function load() {
    receivers.replaceChildren();
    await Promise.all((manifest.public_receivers || []).map(async receiver => {
      const row = el('div'); receivers.append(row);
      try { await receiverSettings(page,row,id,receiver); }
      catch (error) { row.replaceChildren(el('p', failure(page.lang,error))); }
    }));
  }
  await configuration(page, manifest,{changed:load});
  if (!page.signal.aborted) { page.panel.append(receivers); await load(); }
  if (!page.signal.aborted && manifest.read_source) {
    const {readSourceSettings} = await import('./read-source.js');
    await readSourceSettings(page, id, {safe:selection.safe, releaseDigest:release.archive_sha256});
  }
}

/** @param {unknown} error */
function networkFailure(error) {
  return error instanceof Error && 'code' in error && error.code === 'network_error';
}

/** @param {Page} page @param {Operation} current @param {()=>void} [onComplete] */
export async function operationView(page, current, onComplete) {
  const {lang} = page;
  const id = current.id;
  let op = current;
  let timer = 0, polling = false, hidden = false;
  window.addEventListener('pagehide', () => { hidden = true; window.clearTimeout(timer); }, {signal:page.signal});
  window.addEventListener('pageshow', () => { if (hidden) { hidden = false; void check(); } }, {signal:page.signal});
  page.signal.addEventListener('abort', () => window.clearTimeout(timer), {once:true});
  function render() {
    if (page.signal.aborted) return;
    page.panel.replaceChildren(el('h3',t(lang,'operation')));
    fact(page.panel,t(lang,'plugins'),op.plugin_id);
    fact(page.panel,t(lang,'state'),statusText(lang,op.stage));
    if (op.error_code) fact(page.panel, t(lang,'error'), errorText(lang, op.error_code));
    if (['pending','running'].includes(op.status)) {
      if (!hidden) timer = window.setTimeout(check, 1000);
    } else {
      onComplete?.();
      page.panel.append(el('p',statusText(lang,op.status)),page.button(t(lang,'installed'), () => page.open({kind:'installed'})));
    }
  }
  async function check() {
    if (hidden || page.signal.aborted || polling) return;
    polling = true;
    window.clearTimeout(timer);
    try {
      const response = await page.api.request(['operations',id]);
      if (response.id !== id || response.plugin_id !== current.plugin_id) throw Error();
      op = response; render();
    } catch (error) {
      if (!page.signal.aborted) {
        page.panel.replaceChildren(el('p',t(lang,'reconnect')),el('p',failure(lang,error)),page.button(t(lang,'retry'), check));
        if (!hidden && networkFailure(error)) {
          window.clearTimeout(timer); timer = window.setTimeout(check, 1000);
        }
      }
    } finally { polling = false; }
  }
  render();
}

/** @param {Page} page @param {string} id */
export async function purgeView(page, id) {
  const {lang} = page;
  const result = await page.api.request([id,'purge','preview'], {method:'POST'});
  if (page.signal.aborted) return;
  page.panel.append(el('h3',id));
  fact(page.panel,t(lang,'settings'),result.setting_keys.join(', ') || t(lang,'none'));
  fact(page.panel,t(lang,'secrets'),result.secret_keys.join(', ') || t(lang,'none'));
  fact(page.panel,t(lang,'cache'),result.cache_entries);
  const button = page.button(t(lang,'purgeConfirm'), async () => {
    button.disabled = true;
    await page.api.request([id,'purge'], {method:'DELETE',body:{confirmation:result.confirmation}});
    await page.open({kind:'installed'});
  });
  page.panel.append(button);
}
