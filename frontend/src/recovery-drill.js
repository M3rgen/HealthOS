import { clockTime, shortDate } from './dates.js';
import { t } from './i18n/index.js';
import { state } from './state.js';

const { backup, drill } = t.systemStatus;

/** @param {string} value */
const shortMoment = value => `${shortDate(value, state.zone)} ${clockTime(value, state.zone)}`;

/** @param {import('./state.js').DrillKind} restore @param {boolean} stale */
function recordedDetail(restore, stale) {
  const { last_attempt: attempt, last_passed_at: passedAt } = restore;
  if (attempt.result === 'restored_unverified') return drill.unverified(shortMoment(attempt.finished_at));
  if (attempt.result === 'failed') {
    if (attempt.reason === 'interrupted') return passedAt ? drill.interruptedSince(shortMoment(passedAt)) : drill.interrupted;
    return passedAt ? drill.failedSince(shortMoment(passedAt)) : drill.failed;
  }
  if (attempt.result !== 'passed') return '—';
  return drill.passed(shortMoment(attempt.finished_at)) + (stale ? drill.stale : '');
}

/** @param {import('./state.js').Health} health */
export function drillDetail(health) {
  const report = health.recovery_drill;
  if (!report) return '—';
  if (report.status === 'unconfigured') return backup.notTracked;
  if (report.status === 'unreadable' || report.status === 'invalid') return drill.unreadable;
  if (report.status === 'in_progress') return drill.unfinished;

  const restore = report.kinds.backup_restore;
  if (!restore) return drill.never;
  return recordedDetail(restore, health.reasons?.includes('recovery_drill_stale') ?? false);
}
