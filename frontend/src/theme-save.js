// The theme's own write to the shared appearance selection. Loaded with the gallery, or by a reset
// without it. The endpoint only replaces the whole selection, so the write starts from what the server
// holds and changes the theme alone.
//
// A request that was sent cannot be recalled, and the page cannot tell its own write from the same theme
// chosen on another device. So nothing is ever written back: whatever comes of a write, the server says
// what it holds, and the page takes that.

/** @typedef {import('./api-types').StoredAppearance} Stored */

/** A 4xx: the server saw the request and did not store it. A 5xx may come from a proxy that lost the answer. @param {unknown} error */
const refused = error => { const { status = 0 } = /** @type {import('./api.js').ApiError} */ (error); return status >= 400 && status < 500; };

/**
 * @param {object} write
 * @param {(signal?: AbortSignal) => Promise<Stored>} write.read
 * @param {(selection: Record<string, string | undefined>, signal?: AbortSignal) => Promise<Stored>} write.put
 * @param {(stored: Stored) => Promise<Record<string, string | undefined> | undefined>} write.rest the choices that go with the theme
 * @param {string} write.theme
 * @param {AbortSignal} write.signal stops the waiting
 * @param {(open: boolean) => void} write.onOpen whether the write may (still) reach the server unseen
 * @returns {Promise<{stored: Stored, accepted?: boolean}>} what the server holds; rejected when it cannot be asked
 */
export async function writeTheme({ read, put, rest, theme, signal, onOpen }) {
  const base = await read(signal), choices = await rest(base);
  if (signal.aborted) return { stored: base };
  onOpen(true);
  try {
    const stored = await put({ ...choices, theme }, signal);
    onOpen(false);
    return { stored, accepted: true };
  } catch (error) {
    if (!refused(error)) return { stored: await read() };
    onOpen(false);
    return { stored: base };
  }
}
