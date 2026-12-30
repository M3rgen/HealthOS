// The browser storage behind the display and language preferences: one value per key in
// localStorage. Restricted storage (private mode, blocked site data, no room left) must never
// break the dashboard: a value that could not be written is held in memory for this page, where it
// goes before the older stored one until a write succeeds.
/** @type {Map<string, string|null>} */
const held = new Map();

/** @returns {Storage|null} */
export function browserStorage() {
  try { return globalThis.localStorage ?? null; }
  catch { return null; }
}

/** @param {string} key @param {string|null} [value] @returns {string|null} the value read; null for a write */
export function stored(key, value) {
  if (value === undefined && held.has(key)) return held.get(key) ?? null;
  if (value !== undefined) held.set(key, value);
  try {
    const storage = browserStorage();
    if (!storage) return null;
    if (value === undefined) return storage.getItem(key);
    if (value === null) storage.removeItem(key);
    else storage.setItem(key, value);
    held.delete(key);
  } catch {
    /* Restricted browser storage still allows using the app. */
  }
  return null;
}
