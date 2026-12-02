// The shell provides one container per assigned slot; only this mount's child is disposable.
import { createPluginAPI, PluginApiError, validPluginId } from './api.js';
import { createSlotHost } from './host.js';
import { statusText } from './strings.js';

/** @typedef {import('./host.js').ActiveRelease} ActiveRelease */
/** @typedef {ReturnType<typeof createSlotHost>} SlotHost */
/** @typedef {{mount:(root:HTMLElement,host:SlotHost['host'])=> (()=>void)|Promise<()=>void>}} PluginModule */
/** @typedef {Omit<import('./host.js').HostOptions,'api'> & {api?:ReturnType<typeof createPluginAPI>,
 *   load?:(url:string)=>Promise<PluginModule>}} MountOptions */

/** @param {ActiveRelease} release @param {string} path @param {string} extension */
function assetUrl(release, path, extension) {
  const parts = path.split('/');
  if (parts[0] !== 'frontend' || !path.endsWith(extension) || /[\\\p{Cc}]/u.test(path) ||
      new TextEncoder().encode(path).length > 240 || parts.some(part => !part || part === '.' || part === '..')) {
    throw new PluginApiError('invalid_asset');
  }
  return '/api/plugins/' + release.id + '/assets/' + release.archive_sha256 + '/' + parts.map(encodeURIComponent).join('/');
}

/** @param {ActiveRelease} release @param {import('./host.js').Slot} slot */
function activeAssets(release, slot) {
  if (!validPluginId(release.id) || !/^[0-9a-f]{64}$/.test(release.archive_sha256) ||
      !Number.isSafeInteger(release.generation) || release.generation < 0) throw new PluginApiError('invalid_release');
  if (release.state !== 'active' || !release.enabled || !release.frontend.slots.includes(slot)) throw new PluginApiError('slot_unavailable');
  return {
    module: assetUrl(release, release.frontend.module, '.js'),
    styles: (release.frontend.styles ?? []).map(path => assetUrl(release, path, '.css')),
  };
}

/** @param {HTMLElement} container @param {string[]} styles @param {string} slot */
function slotView(container, styles, slot) {
  const doc = container.ownerDocument;
  const boundary = doc.createElement('div');
  boundary.dataset.pluginSlot = slot;
  Object.assign(boundary.style, {height:'100%', width:'100%', minHeight:'0', minWidth:'0', overflow:'auto', overscrollBehavior:'contain'});
  boundary.tabIndex = 0;
  const shadow = boundary.attachShadow({mode:'open'});
  for (const href of styles) {
    const link = doc.createElement('link');
    link.rel = 'stylesheet';
    link.href = href;
    shadow.append(link);
  }
  const root = doc.createElement('div');
  shadow.append(root);
  container.append(boundary);
  return { boundary, root };
}

/** Keep live transfer feedback inside this slot and remove it with the slot's document.
 * @param {HTMLElement} root @param {import('./management').Language} locale */
function operationProgress(root, locale) {
  const line = root.ownerDocument.createElement('p');
  line.setAttribute('role', 'status');
  const numbers = new Intl.NumberFormat(locale);
  return (/** @type {Record<string, unknown>} */ value) => {
    if (typeof value.stage !== 'string' || typeof value.completed !== 'number') return;
    const count = numbers.format(value.completed);
    const total = typeof value.total === 'number' ? ' / ' + numbers.format(value.total) : '';
    line.textContent = statusText(locale, value.stage) + ' · ' + count + total;
    if (!line.parentNode) root.after(line);
  };
}

/** @param {(()=>void)|null} cleanup */
function cleanPlugin(cleanup) {
  try { cleanup?.(); } catch { /* A failed plugin cleanup cannot prevent core cleanup. */ }
}

/** @param {HTMLElement} container @param {MountOptions} options @param {() => boolean} live */
async function activate(container, options, live) {
  const assets = activeAssets(options.release, options.slot);
  if (!await options.current() || !live()) return null;
  // activeAssets pins the local prefix, plugin ID, digest and encoded manifest path.
  // eslint-disable-next-line no-unsanitized/method -- only the validated active module URL is importable
  const module = options.load ? await options.load(assets.module) : await import(/* @vite-ignore */ assets.module);
  if (!live() || !await options.current() || !live()) return null;
  const view = slotView(container, assets.styles, options.slot);
  const progress = operationProgress(view.root, options.selection.locale);
  const sdk = createSlotHost({...options, api:options.api ?? createPluginAPI(),
    onOperation(value) { progress(value); options.onOperation?.(value); },
  });
  /** @type {(()=>void)|null} */ let cleanup = null;
  function close() { sdk.dispose(); cleanPlugin(cleanup); view.boundary.remove(); }
  return {
    sdk, close,
    async start() {
      const result = await module.mount(view.root, sdk.host);
      if (typeof result !== 'function') throw new PluginApiError('invalid_mount');
      if (!live()) { cleanPlugin(result); return; }
      cleanup = result;
    },
  };
}

// Reassigning a card or page replaces its existing owner even across concurrent imports.
const assignments = /** @type {WeakMap<HTMLElement, () => void>} */ (new WeakMap());

/** @param {HTMLElement} container @param {() => void} sync */
function observeVisibility(container, sync) {
  const Observer = container.ownerDocument.defaultView?.MutationObserver;
  if (!Observer) return null;
  const observer = new Observer(sync);
  for (let node = /** @type {HTMLElement|null} */ (container); node; node = node.parentElement) {
    observer.observe(node, { attributes:true, attributeFilter:['hidden','inert','class','style'] });
  }
  return observer;
}

/** @param {HTMLElement} container */
function hidden(container) {
  return container.closest('[hidden],[inert]') !== null ||
    (typeof container.checkVisibility === 'function' && !container.checkVisibility());
}

/** @param {HTMLElement} container @param {MountOptions} options */
export function mountPluginSlot(container, options) {
  assignments.get(container)?.();
  const doc = container.ownerDocument;
  const listeners = new AbortController();
  let revision = 0, visible = true, asleep = false;
  /** @type {Awaited<ReturnType<typeof activate>>} */ let mounted = null;
  /** @type {HTMLElement|null} */ let errorPanel = null;
  /** @type {Promise<void>|null} */ let task = null;
  let selection = options.selection;

  function hide() {
    revision++;
    task = null;
    mounted?.close();
    mounted = null;
    errorPanel?.remove();
    errorPanel = null;
  }
  function show() {
    if (!visible || asleep || doc.hidden || hidden(container) || listeners.signal.aborted) { hide(); return Promise.resolve(); }
    if (task) return task;
    const expected = ++revision;
    const live = () => expected === revision;
    task = (async () => {
      const next = await activate(container, {...options, selection}, live);
      if (!live()) { next?.close(); return; }
      mounted = next;
      if (next) { next.sdk.update(selection); await next.start(); }
    })().catch(() => {
      if (!live()) return;
      hide();
      errorPanel = doc.createElement('p');
      errorPanel.setAttribute('role', 'status');
      errorPanel.textContent = selection.locale === 'tr' ? 'Eklenti açılamadı.' : 'Could not open the plugin.';
      container.append(errorPanel);
    });
    return task;
  }
  const listen = {signal:listeners.signal};
  doc.addEventListener('visibilitychange', show, listen);
  doc.defaultView?.addEventListener('pagehide', () => { asleep = true; hide(); }, listen);
  doc.defaultView?.addEventListener('pageshow', () => { asleep = false; void show(); }, listen);
  const observer = observeVisibility(container, show);
  function dispose() {
    if (listeners.signal.aborted) return;
    listeners.abort(); observer?.disconnect(); hide(); assignments.delete(container);
  }
  assignments.set(container, dispose);
  return {
    ready: show(),
    /** @param {import('./host.js').Selection} next */
    update(next) { selection = next; mounted?.sdk.update(next); },
    /** @param {boolean} next */
    setVisible(next) { visible = next; return show(); },
    dispose,
  };
}
