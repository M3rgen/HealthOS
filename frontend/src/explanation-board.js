// Initial boot only captures header metadata and schedules the deferred controls.
/** @typedef {import('./state.js').DashboardData} Board */
/** @typedef {'cards' | 'week' | 'month'} Surface */

/** @type {WeakMap<Board, string | null>} */
const references = new WeakMap();
/** @param {Board} board */
export const getBoardRef = board => references.get(board);

/** @param {typeof import('./api.js').request} request @param {string} url @param {number} [timeout] @returns {Promise<Board>} */
export function requestExplanationBoard(request, url, timeout) {
  return request(url, { headers: { 'X-HealthOS-Explain': '1' } }, timeout, (headers, board) => {
    if (board && typeof board === 'object') references.set(board, headers.get('X-HealthOS-Board'));
  });
}

/** @type {typeof import('./explanation-entry.js') | undefined} */
let entry;
/** @param {Surface} surface @param {Board} board @param {() => unknown} refresh @param {() => void} paint */
export function paintWithExplanations(surface, board, refresh, paint) {
  const ref = references.get(board);
  if (entry) return entry.paint(surface, board, ref, refresh, paint);
  paint();
  import('./explanation-entry.js')
    .then(module => (entry = module).paint(surface, board, ref, refresh))
    .catch(() => {});
}

export const closeExplanation = () => entry?.dismiss();
