// Bind published browser releases to the visible, fixed dashboard rectangles.
import { $ } from '../dom.js';
import { replaceRoute } from '../pages.js';
import { plainLook } from '../plain-look.js';
import { language, t } from '../i18n/index.js';
import { state } from '../state.js';
import { createPluginAPI } from './api.js';
import { watchPluginGeneration } from './navigation.js';
import { isManagerRoute, isPluginRoute, managerHash, operationFromHash, pluginPageFromHash, themesHash } from './routes.js';
import { mountPluginManager } from './registry.js';
import { mountPluginSlot } from './slots.js';
import '../styles/theme-store.css'; // The Themes tab shows the gallery's cards.
import './styles.css';

/** @typedef {import('./host.js').ActiveRelease} Release */
/** @typedef {import('./navigation.js').Inventory} Inventory */
/** @typedef {ReturnType<typeof mountPluginSlot>} Slot */
/** @param {Inventory} list */
function active(list) {
  const plugins = list.plugins.filter(row => row.enabled && row.state === 'active' && row.current_version);
  if (list.development) {
    const {id, version, generation, archive_sha256} = list.development;
    plugins.push({id, current_version:version, generation, enabled:true, state:'active', development_digest:archive_sha256});
  }
  return {safe_mode:list.safe_mode, plugins:list.safe_mode ? [] : plugins};
}

/** @param {Release} release @param {import('./navigation.js').InstalledState} row */
function sameRelease(release, row) {
  return release.id === row.id && release.version === row.current_version &&
    release.generation === row.generation && release.enabled && release.state === 'active' &&
    (row.development_digest === undefined || row.development_digest === release.archive_sha256);
}

/** @returns {import('./host.js').Selection} */
function selection() {
  return {locale:language, timezone:state.zone, date:state.selectedDate ?? state.data?.end_date ?? null,
    sources:state.health?.active_sources ?? []};
}

/** @param {HTMLElement} parent @param {Release[]} entries @param {string} label @param {boolean} withCore
 * @param {(release:Release|undefined)=>void} choose */
function picker(parent, entries, label, withCore, choose) {
  if (withCore || entries.length > 1) {
    const select = document.createElement('select');
    select.setAttribute('aria-label', label);
    for (const item of entries) select.add(new Option(item.id, item.id));
    if (withCore) select.add(new Option(t.overviewTabs.connection, ''));
    select.onchange = () => choose(entries.find(entry => entry.id === select.value));
    parent.prepend(select);
  }
  choose(entries[0]);
}

class PluginShell {
  api = createPluginAPI();
  workspace = $('plugin-workspace');
  /** @type {ReturnType<typeof watchPluginGeneration>|null} */ guard = null;
  /** @type {Inventory|null} */ published = null;
  /** @type {Promise<void>|null} */ pending = null;
  /** @type {ReturnType<typeof mountPluginManager>|null} */ manager = null;
  /** @type {Set<Slot>} */ mounted = new Set();
  /** @type {(() => void)[]} */ cleanup = [];
  rendered = '';
  epoch = 0;

  /** @returns {Promise<Inventory>} */
  async read() { return active(await this.api.request([])); }
  unmount() {
    ++this.epoch;
    this.manager?.dispose(); this.manager = null;
    for (const slot of this.mounted) slot.dispose();
    this.mounted.clear();
    for (const close of this.cleanup.splice(0)) close();
    this.workspace.replaceChildren();
  }
  discover() {
    this.pending ??= this.read().then(inventory => {
      this.published = inventory;
      this.guard = watchPluginGeneration({current:inventory, read:() => this.read(), dispose:() => this.unmount()});
    }).finally(() => { this.pending = null; });
    return this.pending;
  }
  announce() {
    try {
      const channel = new BroadcastChannel('healthos.plugin-generations');
      channel.postMessage('recheck'); channel.close();
    } catch { /* Other tabs still check on focus and refresh. */ }
    void this.guard?.check().catch(() => {});
  }
  /** @param {HTMLElement} container @param {Release} release @param {import('./host.js').Slot} slot */
  mount(container, release, slot) {
    const binding = mountPluginSlot(container, {release, slot, api:this.api, selection:selection(),
      current:() => this.guard?.check() ?? Promise.resolve(false)});
    this.mounted.add(binding);
    return () => { binding.dispose(); this.mounted.delete(binding); };
  }

  /** @param {Release[]} entries @param {'overview.card'|'system.panel'} slot */
  card(entries, slot) {
    if (!entries.length) return;
    const overview = slot === 'overview.card';
    const panel = document.createElement('section');
    panel.className = 'shell-plugin-card';
    const container = document.createElement('div');
    container.className = 'shell-plugin-content';
    const host = /** @type {HTMLElement} */ (document.querySelector(overview ? '.connection' : '[data-group="status"]'));
    host.prepend(panel);
    this.cleanup.push(() => { delete host.dataset.pluginCard; panel.remove(); });
    panel.append(container);
    /** @type {()=>void} */ let close = () => {};
    picker(panel, entries, overview ? t.pluginShell.card : t.pluginShell.panel, overview, release => {
      close();
      if (release) {
        if (overview) host.dataset.pluginCard = 'active';
        close = this.mount(container, release, slot);
      } else delete host.dataset.pluginCard;
    });
  }
  /** @param {string} route @param {number} ticket */
  async slots(route, ticket) {
    if (!this.guard) await this.discover();
    if (ticket !== this.epoch || !this.published) return;
    const id = pluginPageFromHash(route);
    const rows = this.published.plugins.filter(row => !id || id === row.id);
    const results = await Promise.allSettled(rows.map(async row => {
      /** @type {Release} */
      const release = await this.api.request([row.id,'assets']);
      if (!sameRelease(release, row)) throw Error();
      return {...release, development_digest:row.development_digest};
    }));
    if (ticket !== this.epoch) return;
    const releases = results.flatMap(result => result.status === 'fulfilled' ? [result.value] : []);
    if (id) {
      const found = releases.find(item => item.frontend.slots.includes('plugin.page'));
      if (found) this.mount(this.workspace, found, 'plugin.page');
      else this.workspace.textContent = t.pluginShell.unavailable;
      return;
    }
    const kind = route === 'overview' ? 'overview.card' : 'system.panel';
    this.card(releases.filter(item => item.frontend.slots.includes(kind)), kind);
  }
  show() {
    const route = state.activePage === 'system' && isPluginRoute(location.hash) ? location.hash : state.activePage;
    if (route === this.rendered) return;
    this.rendered = route; this.unmount();
    // A tab on any page can own a retired namespace or sleep through a restart.
    if (!this.guard) void this.discover().catch(() => {});
    if (isManagerRoute(route)) {
      this.cleanup.push(plainLook('plugins'));
      this.manager = mountPluginManager(this.workspace, {api:this.api, locale:language, operation:operationFromHash(route), themes:route === themesHash,
        onComplete:() => this.announce(),
        onView: view => {
          const next = view.kind === 'operation' ? managerHash + '/operations/' + view.op.id : view.kind === 'themes' ? themesHash : managerHash;
          if (next !== location.hash) replaceRoute(next);
          this.rendered = next;
        }});
    } else if (['overview','system'].includes(route) || pluginPageFromHash(route)) {
      const ticket = this.epoch;
      void this.slots(route, ticket).catch(() => {
        if (ticket === this.epoch && pluginPageFromHash(route)) this.workspace.textContent = t.pluginShell.unavailable;
      });
    }
  }
  update() {
    if (this.guard) void this.guard.check().catch(() => {});
    for (const item of this.mounted) item.update(selection());
    if (!this.guard && !this.pending && state.health?.plugin_frontends) { this.rendered = ''; this.show(); }
  }
}

export const createShell = () => new PluginShell();
