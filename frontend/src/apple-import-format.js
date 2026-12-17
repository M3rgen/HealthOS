/** @typedef {typeof import('./i18n/apple.js').tr} Strings */
/** @typedef {{bytes_read: number, records_read: number, records_new: number}} Counts */
/** @typedef {{import_id: number, started_at: string | null, count: number}} PreviousUpload */
/**
 * @typedef {{sha256: string, byte_size: number, format: string, member_list: string, member_count: number | null,
 *   members_listed: number, skipped_members: Record<string, number>, previous: PreviousUpload | null}} Package
 */
/** @typedef {{name: string, kind: keyof Strings['kinds'], compressed_size: number, uncompressed_size: number}} PackageMember */
/** @typedef {{import_id: number, status: string, package: Package, members: PackageMember[], offset: number, limit: number}} PackagePage */
/**
 * @typedef {Counts & {id: number, status: string, filename: string | null, started_at: string | null, finished_at: string | null,
 *   summary?: {skipped?: number, normalize?: {skipped?: number}}, package?: Package | null}} ImportRow
 */
/**
 * @typedef {{status: string, finished_at: string | null, error: string | null,
 *   summary: {accepted?: number, invalid?: number, skipped?: number, normalization_skipped?: number}}} ReceiverRow
 */
/** @typedef {{running: (Counts & {import_id: number}) | null, imports: ImportRow[], receiver?: ReceiverRow[], pending_payloads?: number}} AppleStatus */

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

/** @param {number | undefined} value */
function count(value) {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null;
}

/** @param {ImportRow['summary']} summary @param {Strings} text @param {(value: number) => string} number */
export function skippedText(summary, text, number) {
  const skipped = count(summary?.skipped);
  const notProjected = count(summary?.normalize?.skipped);
  return [
    skipped === null ? '' : text.skippedElements(number(skipped)),
    notProjected === null ? '' : text.notProjected(number(notProjected)),
  ].filter(Boolean).join(' · ');
}

/** @param {ReceiverRow} row @param {Strings} text @param {(value: number) => string} number */
export function receiverDetails(row, text, number) {
  const accepted = count(row.summary.accepted);
  const invalid = count(row.summary.invalid);
  const skipped = count(row.summary.skipped);
  const notProjected = count(row.summary.normalization_skipped);
  const counts = [
    accepted === null ? '' : text.received(number(accepted)),
    invalid ? text.malformed(number(invalid)) : '',
    skipped ? text.skippedElements(number(skipped)) : '',
    notProjected ? text.notProjected(number(notProjected)) : '',
  ];
  if (row.error !== null) counts.push(row.error === 'format' ? text.receiverFormat : text.receiverFailed);
  const done = row.status === 'done';
  return { status: done ? text.states.done : text.states.failed, tone: done ? 'good' : 'bad', counts: counts.filter(Boolean).join(' · ') };
}

/**
 * @param {ImportRow['package']} pkg @param {Strings} text @param {(value: number) => string} number
 * @param {(value: string) => string} date
 */
export function packageLine(pkg, text, number, date) {
  if (!pkg) return { line: '', repeat: '' };
  const { route, ecg, other } = pkg.skipped_members;
  const skipped = [
    route > 0 ? text.routes(number(route)) : '',
    ecg > 0 ? text.ecgs(number(ecg)) : '',
    other > 0 ? text.others(number(other)) : '',
  ].filter(Boolean).join(', ');
  const line = [
    text.digestShort(pkg.sha256.slice(0, 12)),
    pkg.member_count === null ? '' : text.members(pkg.member_count, number(pkg.member_count)),
    skipped ? text.notImported(skipped) : '',
  ].filter(Boolean).join(' · ');
  const previous = pkg.previous;
  const repeat = previous ? text.sameFile(previous.count, number(previous.count), previous.started_at ? date(previous.started_at) : '') : '';
  return { line, repeat };
}

/** @param {number} bytes @param {(value: number, digits?: number) => string} number */
export function sizeText(bytes, number) {
  if (bytes >= 1024 ** 2) return `${number(bytes / 1024 ** 2, 1)} MiB`;
  if (bytes >= 1024) return `${number(bytes / 1024, 1)} KiB`;
  return `${number(bytes)} B`;
}

/**
 * @param {PackageMember} member @param {string} status @param {Strings} text
 * @param {(value: number, digits?: number) => string} number
 */
export function memberDetails(member, status, text, number) {
  const states = /** @type {Record<string, string>} */ (text.states);
  const importState = Object.hasOwn(states, status) ? states[status] : states.unknown;
  return {
    name: member.name,
    kind: text.kinds[member.kind],
    state: member.kind === 'main' ? (status === 'done' ? text.imported : importState) : text.memberNotImported,
    sizes: `${sizeText(member.uncompressed_size, number)} · ${text.compressed(sizeText(member.compressed_size, number))}`,
  };
}
