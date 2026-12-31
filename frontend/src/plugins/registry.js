import { el, fact, group, makePage, timestamp, warning } from './manager-dom.js';
import { candidateChanges } from './candidate-changes.js';
import { installationList, installedSettings, operationView, purgeView } from './installed.js';
import { configuration, receiverTerms } from './settings.js';
import { failure, t } from './strings.js';

/** @typedef {import('./management').Page} Page */
/** @typedef {Extract<import('./management').View, {kind:'candidate'}>} Selection */
/** @typedef {{ catalog: import('./management').Catalog | null; online: boolean; installed: Map<string, import('./management').Installed>; safeMode: boolean }} Market */

/** @param {HTMLElement} root @param {import('./management').Options} options */
export function mountPluginManager(root, options) {
  /** @type {Market} */
  const cache = {catalog: null, online: false, installed: new Map(), safeMode: false};
  let controller = new AbortController();
  let disposed = false;
  /** @type {import('./management').View} */
  let location = {kind: options.themes ? 'themes' : 'market'};
  /** @param {import('./management').View} target */
  async function open(target) {
    if (disposed) return;
    controller.abort();
    controller = new AbortController();
    location = target;
    options.onView?.(target); // For the address of the page.
    const {page, header, notice} = makePage(root, options, open, controller.signal);
    page.onBack(() => page.open({kind: 'installed'}));
    page.message(t(page.lang, 'loading'));
    try {
      if (target.kind === 'market' || target.kind === 'installed' || target.kind === 'themes') tabs(page, header, target.kind);
      await contents(page, target, cache, options);
      if (notice.textContent === t(page.lang, 'loading')) page.message('');
    } catch (err) { page.message(failure(page.lang, err)); }
  }
  return {
    ready: options.operation ? options.api.request(['operations',options.operation]).then(
      op => open({kind:'operation',op}), () => open({kind:'installed'})
    ) : open(location),
    refresh: () => open(location.kind === 'candidate' ? {kind: location.back} : location),
    dispose() { disposed = true; controller.abort(); root.replaceChildren(); },
  };
}

/** @param {Page} page @param {import('./management').View} view @param {Market} cache @param {import('./management').Options} options */
async function contents(page, view, cache, options) {
  switch (view.kind) {
    case 'market': return marketplace(page, cache);
    case 'installed': return installationList(page, options);
    // Fetched when the tab is opened; its size has a line of its own (build-budget.js).
    case 'themes': return (await import('./themes.js')).themesPage(page);
    case 'settings': return installedSettings(page, view);
    case 'candidate': return candidatePage(page, view);
    case 'operation': return operationView(page, view.op, options.onComplete);
    case 'purge': return purgeView(page, view.id);
  }
}

/** @param {Page} page @param {HTMLElement} header @param {import('./management').Tab} selected */
function tabs(page, header, selected) {
  header.className += ' plugin-tabs';
  header.replaceChildren(el('h2', t(page.lang, 'plugins')));
  /** @type {HTMLElement | null} */
  let current = null;
  for (const kind of /** @type {const} */ (['market', 'installed', 'themes'])) {
    const tab = page.button(t(page.lang, kind), () => page.open({kind}), false, true);
    header.append(tab);
    if (kind !== selected) continue;
    tab.setAttribute('aria-current', 'page');
    current = tab;
  }
  current?.scrollIntoView?.({block: 'nearest', inline: 'nearest'}); // The row scrolls sideways on a phone with a large font.
}

/** @param {unknown} error */
function authenticationError(error) {
  if (!error || typeof error !== 'object') return false;
  return ('status' in error && error.status === 401) || ('code' in error && error.code === 'plugin_authentication_required');
}

/** @param {Page} page @param {Market} cache @param {PromiseSettledResult<unknown>[]} results */
function clearUnauthorized(page, cache, results) {
  const refusal = results.find(result => result.status === 'rejected' && authenticationError(result.reason));
  if (refusal?.status !== 'rejected') return false;
  cache.online = false; cache.catalog = null; cache.installed.clear();
  page.panel.replaceChildren();
  warning(page, failure(page.lang,refusal.reason));
  return true;
}

/** @param {Page} page @param {Market} cache @param {boolean} [refresh] */
async function marketplace(page, cache, refresh = false) {
  const [catalog, inventory] = await Promise.allSettled([
    refresh ? page.api.request(['catalog','refresh'], {method:'POST'}) : page.api.request(['catalog']),
    page.api.request([]),
  ]);
  if (page.signal.aborted) return;
  if (clearUnauthorized(page, cache, [catalog, inventory])) return;
  cache.online = [catalog, inventory].every(result => result.status === 'fulfilled');
  if (catalog.status === 'fulfilled') cache.catalog = catalog.value;
  if (inventory.status === 'fulfilled') {
    /** @type {import('./management').Inventory} */
    const list = inventory.value;
    cache.installed = new Map(list.plugins.map(item => [item.id, item]));
    cache.safeMode = list.safe_mode;
  }
  page.panel.replaceChildren();
  if (inventory.status === 'rejected') warning(page, failure(page.lang, inventory.reason));
  if (catalog.status === 'rejected') warning(page, t(page.lang, 'offline'));
  if (cache.safeMode) warning(page, t(page.lang, 'repairHint'));
  renderCatalog(page, cache);
}

/** @param {Page} page @param {Market} cache */
function renderCatalog(page, cache) {
  const {lang, panel} = page;
  const catalog = cache.catalog;
  const refresh = page.button(t(lang, 'refresh'), () => marketplace(page, cache, true), catalog?.mode === 'off');
  panel.append(refresh);
  if (!catalog?.snapshot) { warning(page, t(lang, catalog?.mode === 'off' ? 'off' : 'noCatalog')); return; }
  const snapshot = catalog.snapshot;
  if (catalog.registry_identity) fact(panel, t(lang, 'origin'), catalog.registry_identity);
  fact(panel, t(lang, 'generated'), timestamp(lang, snapshot.generated_at));
  fact(panel, t(lang, 'age'), Intl.NumberFormat(lang, {style:'unit', unit:'hour', unitDisplay:'long', maximumFractionDigits:1}).format(snapshot.age_seconds / 3600));
  fact(panel, t(lang, 'verified'), timestamp(lang, snapshot.verified_at));
  if (snapshot.stale) warning(page, t(lang, 'stale'));
  if (catalog.mode === 'off') warning(page, t(lang, 'off'));
  const available = canReview(cache, snapshot.stale, catalog.mode);
  catalogFilter(page, catalog.plugins, cache, available);
}

/** @param {Market} cache @param {boolean} stale @param {string} mode */
function canReview(cache, stale, mode) { return cache.online && !cache.safeMode && !stale && mode !== 'off'; }

/** @param {Page} page @param {import('./management').Entry[]} entries @param {Market} cache @param {boolean} available */
function catalogFilter(page, entries, cache, available) {
  const {lang, panel} = page;
  const search = el('input');
  search.type = 'search';
  const label = el('label', t(lang, 'search'));
  label.append(search);
  const rows = el('div');
  function filter() {
    const query = search.value.trim().toLocaleLowerCase(lang);
    rows.replaceChildren();
    for (const entry of entries) {
      if ((entry.name[lang] + ' ' + entry.id).toLocaleLowerCase(lang).includes(query)) catalogEntry(page, rows, entry, cache, available);
    }
    if (!rows.childElementCount) rows.append(el('p', t(lang, 'empty')));
  }
  search.addEventListener('input', filter);
  panel.append(label, rows);
  filter();
}

/** @param {Page} page @param {HTMLElement} parent @param {import('./management').Entry} entry @param {Market} cache @param {boolean} available */
function catalogEntry(page, parent, entry, cache, available) {
  const lang = page.lang;
  const section = group(parent, entry.name[lang]);
  section.append(el('p', entry.description[lang]));
  fact(section, t(lang, 'repository'), entry.repository);
  for (const release of entry.releases) {
    const notice = entry.security_status.find(item => item.version === release.version && item.sha256 === release.sha256);
    const selection = releaseSelection(entry.id, release.version, cache.installed.get(entry.id));
    const row = el('div');
    row.className = 'plugin-actions';
    row.append(el('span', release.version));
    if (notice) row.append(el('span', t(lang, notice.state === 'revoked' ? 'revoked' : 'withdrawn') + ' · ' + notice.reason[lang]));
    const blocked = notice && (notice.state !== 'withdrawn' || selection.action !== 'enable');
    row.append(page.button(t(lang, 'details'), () => page.open(selection), !available || !!blocked));
    section.append(row);
  }
}

/** @param {string} id @param {string} version @param {import('./management').Installed | undefined} current @returns {Selection} */
function releaseSelection(id, version, current) {
  let action = /** @type {Selection['action']} */ ('install');
  if (current?.current_version && current.state !== 'removed') action = current.current_version === version ? 'enable' : 'update';
  const active = current?.current_version === version && current?.state === 'active';
  return {kind: 'candidate', id, version, action, back: 'market', active};
}

/** @param {Page} page @param {Selection} selection */
async function candidatePage(page, selection) {
  const {id, version, back} = selection;
  page.onBack(() => page.open({kind: back}));
  /** @type {import('./management').Candidate} */
  const candidate = await page.api.request([id, 'preflight'], {method: 'POST', body: {version}});
  if (page.signal.aborted) return;
  if (candidate.manifest.id !== id || candidate.manifest.version !== version) throw Error();
  page.onBack(async () => {
    try { await page.api.request([id, 'preflight'], {method: 'DELETE', candidate: candidate.handle}); }
    finally { await page.open({kind: back}); }
  });
  warning(page, t(page.lang, 'trust'));
  if (candidate.changes) candidateChanges(page, candidate.changes);
  const identity = group(page.panel, candidate.manifest.name[page.lang]);
  identity.append(el('p', candidate.manifest.description[page.lang]));
  candidateEvidence(page, identity, candidate);
  candidatePermissions(page, candidate);
  for (const receiver of candidate.requested_receivers) receiverTerms(page, page.panel, receiver);
  if (candidate.requested_receivers.length) warning(page, t(page.lang, 'separate'));
  if (selection.active) fact(page.panel,t(page.lang,'state'),t(page.lang,'active'));
  else await candidateControls(page, selection, candidate);
}

/** @param {Page} page @param {HTMLElement} slot @param {import('./management').Candidate} data */
function candidateEvidence(page, slot, data) {
  const {lang} = page;
  fact(slot, t(lang,'id'), data.manifest.id);
  fact(slot, t(lang,'origin'), data.registry_identity || t(lang,'unavailable'));
  fact(slot, t(lang,'version'), data.manifest.version);
  fact(slot, t(lang,'publisher'), data.publisher.repository);
  fact(slot, t(lang,'ownerId'), data.publisher.owner_id);
  fact(slot, t(lang,'repoId'), data.publisher.repository_id);
  fact(slot, t(lang,'tag'), data.tag);
  fact(slot, t(lang,'commit'), data.commit);
  fact(slot, t(lang,'archive'), data.archive_sha256);
  fact(slot, t(lang,'manifest'), data.manifest_sha256);
  fact(slot, t(lang,'snapshot'), data.snapshot_digest);
}

/** @param {Page} page @param {import('./management').Candidate} data */
function candidatePermissions(page, data) {
  const {lang} = page;
  const panel = group(page.panel, t(lang,'approvals'));
  const permissions = data.manifest.permissions;
  fact(panel, t(lang,'purposes'), permissions.purposes[lang]);
  fact(panel, t(lang,'health'), t(lang, permissions.health_data === 'write' ? 'write' : permissions.health_data === 'read' ? 'read' : 'none'));
  fact(panel, t(lang,'hosts'), permissions.outbound_hosts.join(', ') || t(lang,'none'));
  fact(panel, t(lang,'secretAccess'), t(lang,permissions.secrets ? 'yes' : 'no'));
  fact(panel, t(lang,'extensions'), data.manifest.extensions.join(', ') || t(lang,'none'));
  sourcePermission(panel,lang,data);
  for (const notice of data.warnings.notices) {
    panel.append(el('p', t(lang,notice.state === 'revoked' ? 'revoked' : 'withdrawn') + ' · ' + notice.reason[lang]));
    if (notice.replacement_version) fact(panel,t(lang,'replacement'),notice.replacement_version);
  }
}

/** @param {HTMLElement} panel @param {import('./management').Language} lang
 * @param {import('./management').Candidate} data */
function sourcePermission(panel, lang, data) {
  const source = data.manifest.read_source;
  if (!source || data.changes?.read_source) return;
  fact(panel, t(lang,'readSource'), source.purpose[lang]);
  fact(panel, t(lang,'secret'), source.secret);
  panel.append(el('p', t(lang,'readSourceReview')));
}

/** @param {Page} page @param {Selection} selection @param {import('./management').Candidate} data */
async function candidateControls(page, selection, data) {
  const handle = data.handle, lang = page.lang;
  const stale = () => expiredPreview(page, selection, handle);
  const draft = candidateRequests(page, data, stale);
  const key = crypto.randomUUID();
  const confirm = page.button(t(lang, selection.action), async () => {
    if (!(Date.parse(data.expires_at) > Date.now())) { stale(); return; }
    try {
      const op = await page.api.request([selection.id, selection.action], {method:'POST', body:{handle, idempotency_key: key}});
      await page.open({kind:'operation', op});
    } catch (error) {
      if (error && typeof error === 'object' && 'status' in error && error.status === 409) { stale(); return; }
      throw error;
    }
  }, true);
  const valid = !data.warnings.revoked && (!data.warnings.withdrawn || selection.action === 'enable');
  const missing = el('div');
  page.panel.append(missing);
  await configuration(draft, data.manifest, {
    candidate: handle,
    ready: complete => { confirm.disabled = !complete || !valid; },
    missing: fields => { missing.replaceChildren(); if (fields.length) fact(missing,t(lang,'missing'),fields.join(', ')); },
  });
  if (page.signal.aborted) return;
  page.panel.append(confirm);
}

/** @param {Page} page @param {Selection} selection @param {string} handle */
function expiredPreview(page, selection, handle) {
  if (page.signal.aborted) return;
  page.panel.replaceChildren();
  page.onBack(() => page.open({kind:selection.back}));
  warning(page, t(page.lang,'changed'));
  page.panel.append(page.button(t(page.lang,'reviewAgain'), async () => {
    try { await page.api.request([selection.id,'preflight'],{method:'DELETE',candidate:handle}); }
    catch (error) {
      if (!(error && typeof error === 'object' && 'status' in error && error.status === 409)) throw error;
    }
    await page.open(selection);
  }));
}

/** @param {Page} page @param {import('./management').Candidate} data @param {()=>void} stale @returns {Page} */
function candidateRequests(page, data, stale) {
  return {...page, api: {async request(parts, options) {
    if (!(Date.parse(data.expires_at) > Date.now())) { stale(); throw Error(); }
    try { return await page.api.request(parts, options); }
    catch (error) {
      if (error && typeof error === 'object' && 'status' in error && error.status === 409) stale();
      throw error;
    }
  }}};
}
