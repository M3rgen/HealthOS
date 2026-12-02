// One SDK surface per visible mount. Disposing it also cancels in-flight work.
import { PluginApiError, relativeRequest } from './api.js';
import { storagePrefix } from './navigation.js';
import { browserStorage } from '../local-store.js';

/** @typedef {'overview.card'|'system.panel'|'plugin.page'} Slot */
/** @typedef {{locale:'tr'|'en',timezone:string, [key:string]:unknown}} Selection */
/** @typedef {{tr:Record<string,string>, en:Record<string,string>}} Dictionaries */
/** @typedef {{id:string, version:string, generation:number, state:string, enabled:boolean, archive_sha256:string, development_digest?:string,
 *   frontend:{module:string,styles?:string[],slots:Slot[]}, strings:Dictionaries}} ActiveRelease */
/** @typedef {{slot:Slot, release:ActiveRelease, selection:Selection, current:()=>Promise<boolean>,
 *   api:ReturnType<typeof import('./api.js').createPluginAPI>, onLayout?:()=>void,
 *   onOperation?:(progress:Record<string,unknown>)=>void, storage?:Storage|null}} HostOptions */

/** @param {Storage|null} storage @param {string} prefix @param {AbortSignal} signal */
function pluginStorage(storage, prefix, signal) {
  /** @param {string} raw */
  function key(raw) {
    signal.throwIfAborted();
    if (typeof raw !== 'string' || raw.length > 128 || !raw.length) throw new TypeError('invalid_storage_key');
    return prefix + raw;
  }
  return Object.freeze({
    /** @param {string} name */
    getItem(name) { const id = key(name); try { return storage?.getItem(id) ?? null; } catch { return null; } },
    /** @param {string} name @param {string} value */
    setItem(name, value) { const id = key(name); try { storage?.setItem(id, value); } catch { /* Restricted storage. */ } },
    /** @param {string} name */
    removeItem(name) { const id = key(name); try { storage?.removeItem(id); } catch { /* Restricted storage. */ } },
  });
}

// Consent, credentials and installation lifecycle belong to the operator panel.
const operatorRoutes = new Set([
  'preflight', 'install', 'update', 'enable', 'disable', 'remove', 'purge', 'releases',
  'receivers', 'senders', 'settings', 'secrets',
]);

/** @param {HostOptions} options @param {AbortSignal} lifetime */
function scopedTransport(options, lifetime) {
  let uploading = false;
  /** @param {AbortSignal} [external] */
  async function signalFor(external) {
    const signal = external ? AbortSignal.any([lifetime, external]) : lifetime;
    signal.throwIfAborted();
    if (!await options.current()) throw new PluginApiError('activation_changed');
    signal.throwIfAborted();
    return signal;
  }
  return {
    /** @param {string} path @param {import('./api.js').JsonRequest} [init] */
    async api(path, init = {}) {
      const { segments, query } = relativeRequest(path);
      if (operatorRoutes.has(segments[0])) throw new PluginApiError('operator_route');
      const signal = await signalFor(init.signal);
      return options.api.request([options.release.id, ...segments], { method: init.method, body: init.body, query, signal });
    },
    /** @param {string} path @param {File} file @param {import('./api.js').UploadOptions} [init] */
    async upload(path, file, init = {}) {
      if (uploading) throw new PluginApiError('upload_busy');
      uploading = true;
      try {
        const signal = await signalFor(init.signal);
        return await options.api.upload(options.release.id, path, file, { onProgress: init.onProgress, signal });
      } finally { uploading = false; }
    },
  };
}

/** @param {ReturnType<typeof scopedTransport>} transport @param {HostOptions['onOperation']} notify */
function operationTracker(transport, notify) {
  /** @type {AbortController|null} */ let active = null;
  /** @type {ReturnType<typeof setTimeout>|undefined} */ let timer;
  /** @type {string|null} */ let current = null;
  function stop() {
    clearTimeout(timer);
    active?.abort();
    active = null;
    current = null;
  }
  /** @param {string} id */
  function track(id) {
    if (!/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(id)) throw new PluginApiError('invalid_operation');
    if (current === id) return;
    stop();
    current = id;
    active = new AbortController();
    const {signal} = active;
    async function poll() {
      try {
        const data = await transport.api('/operations/' + id, {signal});
        if (signal.aborted) return;
        notify?.(data);
        if (!signal.aborted && ['transfer', 'processing'].includes(data.stage)) timer = setTimeout(poll, 1000);
        else if (!signal.aborted) stop();
      } catch {
        if (!signal.aborted) stop();
      }
    }
    void poll();
  }
  return { track, stop };
}

/** Coalesce layout notifications within a paint and cancel the last queued frame on unmount.
 * @param {HostOptions['onLayout']} callback @param {AbortSignal} lifetime */
function layoutRequest(callback, lifetime) {
  let frame = /** @type {number|null} */ (null);
  lifetime.addEventListener('abort', () => { if (frame !== null) cancelAnimationFrame(frame); }, {once:true});
  return () => {
    if (!callback || lifetime.aborted || frame !== null) return;
    frame = requestAnimationFrame(() => { frame = null; callback(); });
  };
}

/** @param {HostOptions} options */
export function createSlotHost(options) {
  const {slot, release} = options;
  const lifetime = new AbortController();
  const callbacks = /** @type {Set<(value:Selection)=>void>} */ (new Set());
  const storage = options.storage === undefined ? browserStorage() : options.storage;
  const transport = scopedTransport(options, lifetime.signal);
  const operations = operationTracker(transport, options.onOperation);
  let selection = Object.freeze({...options.selection});
  const host = Object.freeze({
    slot, ...transport,
    storage: pluginStorage(storage, storagePrefix(release.id, release.generation, release.development_digest), lifetime.signal),
    get locale() { return selection.locale; }, get timezone() { return selection.timezone; },
    /** @param {string} key */
    t(key) { return Object.hasOwn(release.strings[selection.locale], key) ? release.strings[selection.locale][key] : key; },
    /** @param {string|number|Date} value @param {Intl.DateTimeFormatOptions} [format] */
    formatDate(value, format) { return new Intl.DateTimeFormat(selection.locale, {...format, timeZone:selection.timezone}).format(new Date(value)); },
    /** @param {number} value @param {Intl.NumberFormatOptions} [format] */
    formatNumber(value, format) { return new Intl.NumberFormat(selection.locale, format).format(value); },
    /** @param {(value:Selection)=>void} fn */
    subscribe(fn) { lifetime.signal.throwIfAborted(); callbacks.add(fn); return () => { callbacks.delete(fn); }; },
    /** @param {string} id */
    operation(id) { lifetime.signal.throwIfAborted(); operations.track(id); },
    requestLayout: layoutRequest(options.onLayout, lifetime.signal),
  });
  return {
    host,
    /** @param {Selection} next */
    update(next) {
      if (lifetime.signal.aborted) return;
      selection = Object.freeze({...next});
      for (const fn of callbacks) fn(selection);
    },
    dispose() { lifetime.abort(); operations.stop(); callbacks.clear(); },
  };
}
