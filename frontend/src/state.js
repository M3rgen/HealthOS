// The dashboard's shared state, in one place instead of module-level variables in main.js.
//   data          last /api/dashboard response painted (null until the first success)
//   dataReceivedAt milliseconds since epoch of the last successful dashboard paint
//   health        last /health response (null while the service is unreachable)
//   busy          a refresh is in flight; pendingRefresh asks for one more after it
//   zoneChoice    the chosen time zone setting ('auto' = this device); zone is its resolved name
//   motion        whether the figure animates (Sistem › Görünüm)
//   selectedDate  the calendar day shown (null = today)
//   reviewing     the 60-day change view is open on the overview (body-review.js)
//   newestRecord  what the figure of an earlier shown day is compared with, as asked by the last paint
//                 (undefined while today is shown); an open review follows it
//   activePage    the visible page: overview, measurements, system or sports
/**
 * @typedef {'SDNN' | 'RMSSD' | null} HrvDefinition
 * @typedef {{source: string, label?: string, value: number | null, hrv_definition?: HrvDefinition}} DayAlternative
 * @typedef {{date: string, partial?: boolean, status?: string, steps?: number|null, sleep_seconds?: number|null,
 * resting_bpm?: number|null, hrv_ms?: number|null, hrv_definition?: HrvDefinition, spo2?: number|null,
 * sources?: Record<string, {source: string, label?: string, alternatives?: DayAlternative[],
 *   selected?: {source: string, provider: string, evidence_digest?: string, observation_id?: string}}>}} DayRow
 * @typedef {{value: number, measured_at: string, source?: string, origin?: string}} Measurement
 * @typedef {{days: DayRow[], charts: {steps: number[], heart_rate: number[]}, profile: Record<string, Measurement | undefined>,
 *   start_date: string, end_date: string, timezone: string, selection_key?: string,
 *   unavailable_readers?: import('./notice.js').UnavailableReader[]}} DashboardData
 * @typedef {{result: string, finished_at: string, backup_created_at: string | null, reason: string | null, duration_seconds: number}} DrillAttempt
 * @typedef {{last_attempt: DrillAttempt, last_passed_at: string | null}} DrillKind
 * @typedef {{status: 'available' | 'missing' | 'unconfigured' | 'invalid' | 'unreadable' | 'in_progress',
 *   kinds: Record<string, DrillKind | undefined>}} RecoveryDrill
 * @typedef {{status: string, failed_syncs?: number, failed_notifications?: number, pending_notifications?: number,
 *   latest_health_write?: string | null, last_sync_success?: string | null, last_backup_success?: string | null, reasons?: string[], checked_at?: string | null, database?: string,
 *   scheduler?: string, data_freshness?: Record<string, string | null>, stale_streams?: string[],
 *   recovery_drill?: RecoveryDrill,
 *   active_sources?: string[], plugin_frontends?: boolean, configuration?: string, ui_login_disabled?: boolean,
 *   garmin?: {last_success_at?: string | null, last_error_at?: string | null} | null,
 *   apple?: {enabled: boolean, last_import_at: string | null, raw_records: number}}} Health
 */

export const state = {
  /** @type {DashboardData | null} */
  data: null,
  dataReceivedAt: 0,
  /** @type {Health | null} */
  health: null,
  busy: false,
  pendingRefresh: false,
  zoneChoice: 'auto',
  zone: 'UTC',
  motion: true,
  /** @type {string | null} */
  selectedDate: null,
  reviewing: false,
  /** @type {Promise<import('./atlas-shape.js').ProfileValues | undefined> | undefined} */
  newestRecord: undefined,
  activePage: 'overview',
};
