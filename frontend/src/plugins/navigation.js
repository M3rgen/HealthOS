// Only core can choose shell destinations. Hashes never carry session or candidate handles.
import { validPluginId } from './routes.js';
export {pluginPageHash, pluginPageFromHash} from './routes.js';
import { browserStorage } from '../local-store.js';

/** @typedef {{id:string, generation:number, state:string, enabled:boolean, current_version:string|null, development_digest?:string}} InstalledState */
/** @typedef {{safe_mode:boolean, plugins:InstalledState[], development?:import('./management').Development}} Inventory */

/** @param {string} id @param {number} generation @param {string} [developmentDigest] */
export function storagePrefix(id, generation, developmentDigest) {
  if (!validPluginId(id) || !Number.isSafeInteger(generation) || generation < 0) throw new TypeError('invalid_plugin_generation');
  if (developmentDigest !== undefined && !/^[0-9a-f]{64}$/.test(developmentDigest)) throw new TypeError('invalid_development_digest');
  return 'healthos.plugin.' + id + ':' + (developmentDigest ? 'dev-' + developmentDigest : generation) + ':';
}

/** @param {Storage|null} storage @param {string} prefix */
function clearPrefix(storage, prefix) {
  try {
    if (!storage) return;
    for (let index = storage.length - 1; index >= 0; index--) {
      const key = storage.key(index);
      if (key?.startsWith(prefix)) storage.removeItem(key);
    }
  } catch { /* Blocked site storage still permits loading the new generation. */ }
}

/** @param {Inventory} inventory */
function states(inventory) {
  const entries = new Map();
  for (const item of inventory.plugins) {
    const prefix = storagePrefix(item.id, item.generation, item.development_digest);
    const identity = JSON.stringify([item.state, item.enabled, item.current_version, inventory.safe_mode]);
    entries.set(prefix, identity);
  }
  return entries;
}

/** Remove retired namespaces when this is the first tab opened after an offline activation.
 * @param {Storage|null} storage @param {Map<string,string>} active */
function clearRetired(storage, active) {
  try {
    if (!storage) return;
    for (let i = storage.length - 1; i >= 0; i--) {
      const key = storage.key(i);
      const prefix = key?.match(/^healthos\.plugin\.([^:]+):(?:\d+|dev-[0-9a-f]{64}):/);
      if (key && prefix && validPluginId(prefix[1]) && !active.has(prefix[0])) storage.removeItem(key);
    }
  } catch { /* Restricted storage cannot be read by mounted modules either. */ }
}

/** @param {Map<string,string>} before @param {Map<string,string>} after @param {Storage|null} storage */
function changed(before, after, storage) {
  let differs = before.size !== after.size;
  for (const [prefix, identity] of before) {
    if (after.get(prefix) !== identity) {
      clearPrefix(storage, prefix);
      differs = true;
    }
  }
  return differs;
}

/** @typedef {{current:Inventory, read:()=>Promise<Inventory>, dispose:()=>void, reload?:()=>void,
 *   window?: Window, document?: Document, channel?:BroadcastChannel|null, storage?:Storage|null}} GenerationOptions */
/** Re-read authenticated state on every wake and dispatch. Browser broadcasts carry no authority.
 * @param {GenerationOptions} options */
export function watchPluginGeneration(options) {
  const original = states(options.current);
  const win = options.window ?? window;
  const doc = options.document ?? document;
  const channel = options.channel === undefined ? openChannel() : options.channel;
  const storage = options.storage === undefined ? browserStorage() : options.storage;
  clearRetired(storage, original);
  const listeners = new AbortController();
  /** @type {Promise<boolean>|null} */
  let pending = null;
  let stopped = false;
  let anotherWake = false;

  function dispose() {
    stopped = true;
    listeners.abort();
    channel?.close();
  }

  async function inspect() {
    const fresh = states(await options.read());
    if (stopped) return false;
    if (!changed(original, fresh, storage)) return true;
    const reload = options.reload ?? (() => win.location.reload());
    try {
      channel?.postMessage('recheck');
    } finally {
      dispose();
      try { options.dispose(); } finally { reload(); }
    }
    return false;
  }

  async function settle() {
    do {
      anotherWake = false;
      if (!await inspect()) return false;
    } while (anotherWake && !stopped);
    return !stopped;
  }

  function check() {
    if (stopped) return Promise.resolve(false);
    pending ??= settle().finally(() => { pending = null; });
    return pending;
  }

  function wake() {
    if (doc.hidden || stopped) return;
    if (pending) { anotherWake = true; return; }
    void check().catch(() => { /* Offline wakes retry on reconnect or dispatch. */ });
  }
  for (const event of ['online', 'focus', 'pageshow']) win.addEventListener(event, wake, { signal: listeners.signal });
  doc.addEventListener('visibilitychange', wake, { signal: listeners.signal });
  channel?.addEventListener('message', wake, { signal: listeners.signal });
  return { check, dispose };
}

function openChannel() {
  try { return new BroadcastChannel('healthos.plugin-generations'); }
  catch { return null; }
}
