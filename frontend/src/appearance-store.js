// Where the appearance choices are kept. Store adapter API:
//   getSelection() → {logo?, umay?, background?, theme?}   setSelection(changes)
//   getUpload(kind) → record|null   putUpload(kind, record)   deleteUpload(kind)
// createSyncedAppearanceStore (the default) keeps the preset ids on the server
// (/api/settings/appearance) so every device shows the same choice, with
// localStorage as the offline copy. Uploaded images are never sent anywhere: they
// stay in this browser's IndexedDB; a device without the upload shows the default.
import { request } from './api.js';
import { KINDS, PRESET_ID } from './appearance-presets.js';
import { migrateLegacyKeys, migrateLegacyUploads } from './legacy-names.js';
import { isThemeId } from './theme-ids.js';

const REMOTE_URL = '/api/settings/appearance';

/** @param {Record<string, unknown> | null | undefined} value @returns {Record<string, string>} */
export const cleanSelection = value => ({
  ...Object.fromEntries(KINDS.flatMap(kind => (
    typeof value?.[kind] === 'string' && PRESET_ID.test(value[kind]) ? [[kind, value[kind]]] : []))),
  // The theme is not a file preset. It is kept as it is, also when it is not installed here.
  ...(isThemeId(value?.theme) ? { theme: value.theme } : {}),
});

/** @param {string} dbName @returns {Promise<IDBDatabase | null>} */
function openDatabase(dbName) {
  return new Promise((/** @type {(db: IDBDatabase | null) => void} */ resolve) => {
    try {
      const open = indexedDB.open(dbName, 1);
      open.onupgradeneeded = () => open.result.createObjectStore('uploads');
      open.onsuccess = () => resolve(open.result);
      open.onerror = open.onblocked = () => resolve(null);
    } catch { resolve(null); }
  }).then(async db => {
    // Uploads kept under the old database name are copied in once; the old one stays.
    if (db) await migrateLegacyUploads(db);
    return db;
  });
}

// localStorage for ids, IndexedDB for blobs, memory last.
export function createLocalAppearanceStore({ key = 'healthos.appearance', dbName = 'healthos-appearance' } = {}) {
  migrateLegacyKeys();
  /** @type {Map<string, import('./ui-types').UploadRecord>} */
  const memory = new Map();
  /** @type {Promise<IDBDatabase | null> | undefined} */
  let database;
  /** The newest selection, while storage refuses to take it. @type {Record<string, string> | null} */
  let refused = null;
  /**
   * @template T
   * @param {IDBTransactionMode} mode
   * @param {(store: IDBObjectStore) => IDBRequest} action
   * @param {() => T} fallback
   * @returns {Promise<T>}
   */
  const run = async (mode, action, fallback) => {
    const db = await (database ??= openDatabase(dbName));
    if (!db) return fallback();
    return new Promise(resolve => {
      try {
        const transaction = db.transaction('uploads', mode);
        const result = action(transaction.objectStore('uploads'));
        transaction.oncomplete = () => resolve(/** @type {T} */ (result.result));
        transaction.onerror = transaction.onabort = () => resolve(fallback());
      } catch { resolve(fallback()); }
    });
  };
  return {
    /** Read at once, so a change can be put on top of it in the same step. */
    getSelection() {
      if (refused) return refused;
      try { const value = JSON.parse(localStorage.getItem(key) || '{}'); return value && typeof value === 'object' ? value : {}; }
      catch { return {}; }
    },
    /** @param {Record<string, string>} selection */
    async setSelection(selection) {
      try { localStorage.setItem(key, JSON.stringify(selection)); refused = null; } catch { refused = selection; /* Private mode or full: for this page only. */ }
    },
    /** @param {string} kind */
    async getUpload(kind) {
      return (await run('readonly', store => store.get(kind), () => memory.get(kind))) ?? memory.get(kind) ?? null;
    },
    /** @param {string} kind @param {import('./ui-types').UploadRecord} record */
    async putUpload(kind, record) {
      memory.set(kind, record);
      await run('readwrite', store => store.put(record, kind), () => undefined);
    },
    /** @param {string} kind */
    async deleteUpload(kind) {
      memory.delete(kind);
      await run('readwrite', store => store.delete(kind), () => undefined);
    },
  };
}

/** A yes/no kept across loads, or for this page only where storage refuses it: read without an argument, set with one. @param {string} key */
const pendingFlag = key => {
  let kept = false;
  return (/** @type {boolean | undefined} */ value = undefined) => {
    try {
      if (value === undefined) return kept || localStorage.getItem(key) === '1';
      if (value) localStorage.setItem(key, '1'); else localStorage.removeItem(key);
      kept = false;
    } catch { kept = value ?? kept; /* Private mode or full: nothing to resume later. */ }
    return kept;
  };
};

function createQueue() {
  /** @type {Promise<unknown>} */
  let queue = Promise.resolve();
  /** One task at a time, in the order they were asked for. @template T @param {() => Promise<T>} task @returns {Promise<T>} */
  return task => {
    const done = queue.then(task);
    queue = done.catch(() => {});
    return done;
  };
}

// Shared selection. getSelection() answers from localStorage at once (first paint);
// sync() then asks the server, whose copy wins when reachable. Offline, the local
// copy stays in use and a write that could not reach the server is marked pending,
// then sent on the next load that reaches it (last write wins). The theme is never
// such an unsent choice: only saveTheme() sends one, so here it is always the server's.
export function createSyncedAppearanceStore({ local = createLocalAppearanceStore(), url = REMOTE_URL, pendingKey = 'healthos.appearance.pending' } = {}) {
  migrateLegacyKeys();
  const pending = pendingFlag(pendingKey);
  /** @type {Record<string, string> | null} */
  let latest = null;
  const run = createQueue();
  /** @param {Record<string, string>} selection */
  const enqueue = selection => {
    latest = selection; pending(true);
    // Newest last; superseded writes are skipped.
    return run(async () => (latest === selection ? push(selection) : undefined));
  };
  /** @param {AbortSignal} [signal] @returns {Promise<import('./api-types').StoredAppearance>} */
  const read = signal => request(url, { signal });
  /** @param {Record<string, string | undefined>} selection @param {AbortSignal} [signal] @returns {Promise<import('./api-types').StoredAppearance>} */
  const put = (selection, signal) => request(url, {
    method: 'PUT', signal,
    headers: { 'Content-Type': 'application/json', 'X-HealthOS-Request': '1' },
    body: JSON.stringify(cleanSelection(selection)),
  });
  /**
   * What holds after a read: the server's selection. This browser's choices stay while they are unsent, with
   * the server's theme, and everything of its own stays when the server has no record.
   * @param {import('./api-types').StoredAppearance} stored @param {Record<string, string>} own
   */
  const settled = ({ selection, updated_at }, own) => cleanSelection(!updated_at ? own : pending() ? { ...own, theme: selection?.theme } : selection);
  /** A PUT can acknowledge only the presets still shared by all tabs. The theme is never pending.
   * @param {import('./api-types').StoredAppearance} stored @param {Record<string, string>} own */
  function acknowledge(stored, own) {
    if (KINDS.every(kind => own[kind] === stored.selection?.[kind])) pending(false);
  }
  /** The write replaces the whole selection, so it is given the server's theme: another browser may have chosen one since,
   * or removed the one still known here. @param {Record<string, string>} selection */
  const push = async selection => {
    try {
      const stored = await put(settled(await read(), selection));
      const own = cleanSelection(local.getSelection());
      if (latest === selection) acknowledge(stored, own);
    } catch { /* Offline or rejected: stays pending; the local copy still applies. */ }
  };
  return {
    ...local,
    async getSelection() { return cleanSelection(local.getSelection()); },
    // → the selection to show, or null when the server is unreachable. This browser's own
    // choices stay and are sent when the server never got them, or has nothing stored yet.
    // In the queue, so its answer is never older than a write that has ended.
    sync() {
      return run(async () => {
        const remote = await read().catch(() => null);
        if (!remote) return null;
        const own = cleanSelection(local.getSelection());
        const selection = settled(remote, own);
        await local.setSelection(selection);
        if (pending() || (!remote.updated_at && Object.keys(own).length)) enqueue(selection);
        return selection;
      });
    },
    /** Only what was chosen now: another tab may have chosen the rest since this page read it, and the offline copy has that.
     * @param {Record<string, string>} changes */
    async setSelection(changes) {
      const selection = cleanSelection({ ...local.getSelection(), ...changes });
      // Queued in the same step, so a saveTheme() right after this call really comes after it.
      await Promise.all([local.setSelection(selection), enqueue(selection)]);
    },
    /**
     * Saves a theme after the writes before it, and keeps here what the server then holds, whatever
     * came of the write (theme-save.js). Choices of this browser that the server never got stay.
     * @param {() => Record<string, string>} mine the page's selection @param {string} theme
     * @param {AbortSignal} signal stops the waiting; a write already sent may still arrive
     * @param {(open: boolean) => void} onOpen says whether the write may still reach the server unseen
     * @returns {Promise<Record<string, string>>} the selection to show; rejected when the server cannot be asked
     */
    saveTheme(mine, theme, signal, onOpen) {
      const newest = latest;
      return run(async () => {
        const { stored, accepted } = await (await import('./theme-save.js')).writeTheme({ read, put, theme, signal, onOpen,
          rest: async base => pending() ? local.getSelection() : base.updated_at ? base.selection : mine() });
        // The flag and offline copy are shared. Another tab may have edited them before or during this PUT.
        const own = pending() ? cleanSelection(local.getSelection()) : mine();
        const newer = latest !== newest; // A choice made meanwhile, whose own write still has the theme from before.
        if (accepted && !newer) acknowledge(stored, own);
        const selection = settled(stored, own);
        await local.setSelection(selection);
        if (newer) enqueue(selection);
        return selection;
      });
    },
  };
}
