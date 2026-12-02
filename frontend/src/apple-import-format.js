/** @typedef {typeof import('./i18n/apple.js').tr} Strings */
/** @typedef {{bytes_read: number, records_read: number, records_new: number}} Counts */
/** @typedef {Counts & {id: number, status: string, filename: string | null, started_at: string | null, finished_at: string | null}} ImportRow */
/** @typedef {{running: (Counts & {import_id: number}) | null, imports: ImportRow[]}} AppleStatus */

/** @param {number} status @param {Strings} text */
export function uploadFailure(status, text) {
  const messages = /** @type {Record<number, string>} */ ({
    400: text.invalid, 401: text.sessionExpired, 409: text.conflict, 413: text.tooLarge, 415: text.wrongType,
  });
  return messages[status] ?? text.failed;
}

/** @param {Counts} progress @param {Strings} text @param {(value: number, digits?: number) => string} number */
export function progressText(progress, text, number) {
  const mb = progress.bytes_read / (1024 * 1024);
  const size = mb >= 1 ? `${number(mb, 1)} MiB` : `${number(progress.bytes_read)} B`;
  return text.progress(size, number(progress.records_read), number(progress.records_new));
}

/**
 * @param {ImportRow} row @param {Strings} text @param {(value: number) => string} number
 * @param {(value: string) => string} date
 */
export function historyDetails(row, text, number, date) {
  const time = row.finished_at ?? row.started_at;
  const states = /** @type {Record<string, string>} */ (text.states);
  const status = Object.hasOwn(states, row.status) ? states[row.status] : states.unknown;
  return {
    name: row.filename ?? text.unnamed,
    time,
    dateLabel: time ? date(time) : '',
    status,
    counts: text.counts(number(row.records_read), number(row.records_new)),
  };
}
