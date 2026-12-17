/** @typedef {import('./explanation-types').Cell} Cell */
/** @typedef {import('./explanation-types').DashboardExplanation} DashboardExplanation */

/** @type {WeakMap<import('./state.js').DashboardData, Map<string, Cell>>} */
const boardCells = new WeakMap();

/**
 * @param {import('./state.js').DashboardData} board
 * @param {Cell['ref']} ref
 * @param {string} day
 * @param {Cell['metric']} metric
 * @returns {Cell}
 */
export function bindCell(board, ref, day, metric) {
  let cells = boardCells.get(board);
  if (!cells) {
    cells = new Map();
    boardCells.set(board, cells);
  }
  const slot = `${day}/${metric}`;
  const bound = cells.get(slot);
  if (bound && bound.ref === ref) return bound;
  const row = board.days.find(item => item.date === day);
  const cell = {
    ref, day, metric, timezone: board.timezone, selection_key: board.selection_key,
    value: row?.[metric] ?? null,
  };
  cells.set(slot, cell);
  return cell;
}

/** @param {Cell} cell @param {number} offset */
export function explanationQuery(cell, offset) {
  return new URLSearchParams({
    day: cell.day, timezone: cell.timezone, metric: cell.metric,
    selection_key: cell.selection_key ?? '', offset: String(offset),
  });
}

/** @param {Cell} cell @param {DashboardExplanation | null} reply */
export function matchesCell(cell, reply) {
  return reply?.day === cell.day && reply.timezone === cell.timezone && reply.metric === cell.metric &&
    reply.selection_key === cell.selection_key && reply.displayed?.value === cell.value;
}

/** One operation per opener. Even a fetch or import that ignores cancellation can't paint a closed view.
 * @template T @param {() => Promise<T>} importer
 */
export function createExplanationIntent(importer) {
  /** @type {AbortController | undefined} */
  let active;
  /** @type {Promise<T> | undefined} */
  let loading;
  return {
    begin() {
      active?.abort();
      active = new AbortController();
      return active;
    },
    cancel() {
      active?.abort();
      active = undefined;
    },
    load() {
      return loading ??= importer().catch(error => {
        loading = undefined;
        throw error;
      });
    },
  };
}
