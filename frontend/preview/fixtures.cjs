// SYNTHETIC preview fixtures. Every value here is invented; no account data.
// The clock is frozen at NOW so screenshots are deterministic.
const plugins = require('./plugin-fixtures.cjs');
const NOW = '2026-10-16T14:30:00Z';
const TODAY = NOW.slice(0, 10);

const iso = (date) => date.toISOString().slice(0, 10);
const civil = (value) => new Date(`${value}T12:00:00Z`);
const minus = (value, days) => { const d = civil(value); d.setUTCDate(d.getUTCDate() - days); return iso(d); };
// Small deterministic pseudo-random walk so charts look organic but stable.
const wave = (i, seed) => (Math.sin(i * 1.7 + seed) + Math.sin(i * 0.63 + seed * 2.1)) / 2;

const normalization = {
  status: 'unknown', last_attempt_at: null, last_success_at: null,
  last_error_at: null, last_error_code: null,
};
const garminStatus = {
  enabled: true, key_file_present: false, pull_interval_minutes: 120, lookback_days: 3,
  last_success_at: null, last_error: null, last_error_at: null, failing_kinds: [],
  raw_records: 0, responses: 0, normalization, activity_files: { downloaded: 0, pending: 0, unavailable: 0, invalid: 0 },
  kinds: { steps: { records: 0, newest_key: null, last_success_at: null,
    last_error: null, last_error_at: null, failing: false, backfill: null } },
};
const health = {
  status: 'healthy', database: 'healthy', scheduler: 'running', configuration: 'healthy',
  checked_at: '2026-10-16T14:28:00Z', last_sync_success: '2026-10-16T14:15:00Z',
  latest_health_write: '2026-10-16T14:15:00Z', last_backup_success: '2026-10-16T03:30:00Z', last_webhook_received: '2026-10-16T13:58:00Z',
  recovery_drill: { status: 'available', kinds: { backup_restore: {
    last_attempt: { result: 'passed', finished_at: '2026-10-12T05:10:00Z',
      backup_created_at: '2026-10-12T03:31:00Z', reason: null, duration_seconds: 2400 },
    last_passed_at: '2026-10-12T05:10:00Z',
  } } },
  data_freshness: { heart_rate: '2026-10-16T14:05:00Z', steps: '2026-10-16T14:10:00Z' },
  pending_notifications: 0, failed_notifications: 0, failed_syncs: 0, stale_streams: [],
  reasons: [], active_sources: ['google'], service: 'healthos', ui_login_disabled: false,
  garmin: { last_success_at: null, last_error_at: null, last_error_code: null,
    lag_seconds: null, stale_after_seconds: 21600, normalization, activity_files: { downloaded: 0, pending: 0, unavailable: 0, invalid: 0 } },
};

// Precedence (maintainer, 7 Nov 2026): Garmin first for sport activities, the Fitbit Air first for
// every other health metric. It only selects what is shown first; nothing is summed or dropped.
const PRECEDENCE = { activity: ['GARMIN', 'FITBIT', 'HEALTH_KIT'], health: ['FITBIT', 'GARMIN', 'HEALTH_KIT'] };
const SOURCE_LABELS = { FITBIT: 'Fitbit', GARMIN: 'Garmin', HEALTH_KIT: 'Apple Sağlık', MANUAL: 'Manuel' };
const METRICS = ['steps', 'sleep_seconds', 'resting_bpm', 'hrv_ms', 'spo2'];
const BOARD_SELECTION = '1234567890abcdef';
const GOOGLE_FITBIT = { source: 'FITBIT', provider: 'GOOGLE' };
const fixtureHash = value => require('node:crypto').createHash('sha256').update(JSON.stringify(value)).digest('hex');
const fixtureEvidence = (row, metric, pair) => {
  const versions = { GOOGLE: '00000000-0000-4000-8000-000000000003', GARMIN: '3', APPLE: '3' };
  const id = pair && versions[pair.provider];
  const ids = id ? [`raw.${pair.provider.toLowerCase()}.${id}.${fixtureHash([row.date, metric, row[metric], pair])}`] : [];
  return { ids, count: ids.length, digest: fixtureHash(['set', 1, ids]), complete: true, unavailable: null };
};
const selectedFor = (row, metric, pair = GOOGLE_FITBIT) => ({
  ...pair,
  evidence_digest: fixtureEvidence(row, metric, pair).digest,
  observation_id: require('node:crypto').createHash('sha256')
    .update(JSON.stringify(['observation', row.date, metric, row[metric], pair])).digest('hex'),
});
// Default: every value comes from the Fitbit alone, so no cell carries a badge.
const sourcesOf = (row) => Object.fromEntries(METRICS.map((metric) => [metric,
  row[metric] == null ? { source: null, label: null, alternatives: [] } : { source: 'FITBIT', label: 'Fitbit', alternatives: [], selected: selectedFor(row, metric) }]));
// Garmin also measured steps and sleep on this day; the Fitbit stays first, Garmin is listed under it.
const withGarmin = (row) => ({ ...row, sources: { ...row.sources,
  steps: { source: 'FITBIT', label: 'Fitbit', alternatives: [{ source: 'GARMIN', label: 'Garmin', value: row.steps - 700 }], selected: selectedFor(row, 'steps') },
  sleep_seconds: { source: 'FITBIT', label: 'Fitbit', alternatives: [{ source: 'GARMIN', label: 'Garmin', value: row.sleep_seconds + 1500 }], selected: selectedFor(row, 'sleep_seconds') } } });

// One seed per calendar date, so the dashboard, its past windows and the metric history all show
// the same value for the same day. It equals the day of the month in TODAY's month (16 Oct -> 16).
const seedOf = (date) => Number(TODAY.slice(-2)) - Math.round((civil(TODAY) - civil(date)) / 86400000);

function day(date, today = TODAY) {
  const i = seedOf(date), partial = date === today;
  const missingSpo2 = i % 5 === 3;
  const row = {
    date,
    steps: Math.round((partial ? 6240 : 9100) + wave(i, 1) * 2600),
    sleep_seconds: Math.round(26400 + wave(i, 2) * 3600),
    resting_bpm: Math.round(58 + wave(i, 3) * 4),
    hrv_definition: 'RMSSD',
    hrv_ms: 44 + Math.round(wave(i, 4) * 90) / 10,
    spo2: missingSpo2 ? null : 97 + Math.round(wave(i, 5) * 10) / 10,
    partial,
    status: partial ? 'partial' : missingSpo2 ? 'missing' : 'complete',
  };
  return { ...row, sources: sourcesOf(row) };
}

function dashboard(params) {
  const days = Math.max(1, Math.min(31, Number(params.get('days') || 7)));
  const timezone = params.get('timezone') || 'UTC';
  const now = localTime(NOW, timezone), today = now.slice(0, 10);
  const end = params.get('end_date') || today;
  const { metrics } = body(new URLSearchParams({ days: '1', end_date: end, timezone }));
  const profile = Object.fromEntries(Object.entries(metrics).flatMap(([metric, series]) => {
    const newest = series.points.at(-1) ?? series.before;
    return newest ? [[metric, { ...newest, metric }]] : [];
  }));
  const rows = Array.from({ length: days }, (_, i) => day(minus(end, i), today));
  const lastHour = end === today ? Number(now.slice(11, 13)) : 23;
  const daytime = (h) => h >= 7 && h <= 22;
  return {
    start_date: minus(end, days - 1), end_date: end, timezone, profile,
    days: rows,
    precedence: PRECEDENCE,
    selection_key: BOARD_SELECTION,
    charts: {
      steps: Array.from({ length: 24 }, (_, h) => h > lastHour ? null
        : daytime(h) ? Math.round(420 + Math.max(0, wave(h, 7)) * 900 + (h === 8 || h === 18 ? 1100 : 0)) : (h === 6 ? 60 : 0)),
      heart_rate: Array.from({ length: 24 }, (_, h) => h > lastHour ? null
        : h === 3 ? null : Math.round((daytime(h) ? 72 : 57) + wave(h, 9) * 6 + (h === 18 ? 24 : 0))),
      sources: { heart_rate: { source: 'FITBIT', label: 'Fitbit', alternatives: [] }, steps: { source: 'FITBIT', label: 'Fitbit', alternatives: [] } },
    },
  };
}
// Scenario 'kaynaklar': two finished days also carry Garmin values for steps and sleep, and the
// hourly charts name the Garmin as a second source.
function dashboardWithSources(params) {
  const data = dashboard(params);
  return { ...data,
    days: data.days.map((row, i) => (i === 1 || i === 3 ? withGarmin(row) : row)),
    charts: { ...data.charts, sources: {
      heart_rate: { source: 'FITBIT', label: 'Fitbit', alternatives: [{ source: 'GARMIN', label: 'Garmin' }] },
      steps: { source: 'FITBIT', label: 'Fitbit', alternatives: [{ source: 'GARMIN', label: 'Garmin' }] } } } };
}

function dashboardWithSdnn(params) {
  const data = dashboard(params);
  const today = localTime(NOW, data.timezone).slice(0, 10);
  const apple = { source: 'HEALTH_KIT', label: SOURCE_LABELS.HEALTH_KIT, provider: 'APPLE' };
  const hrv = (row, evidence) => ({ ...row, sources: { ...row.sources, hrv_ms: evidence } });
  return { ...data, days: data.days.map(row => {
    if (row.date === today) {
      const selected = { ...row, hrv_ms: 72.375, hrv_definition: 'SDNN' };
      return hrv(selected, {
        ...apple, alternatives: [], selected: selectedFor(selected, 'hrv_ms', { source: apple.source, provider: apple.provider }),
      });
    }
    if (row.date === minus(today, 1)) return hrv(row, {
      ...row.sources.hrv_ms, provider: 'GOOGLE', alternatives: [
        { source: 'GARMIN', label: 'Garmin', provider: 'GARMIN', value: 29.625, hrv_definition: 'RMSSD' },
        { ...apple, value: 68.875, hrv_definition: 'SDNN' },
      ],
    });
    if (row.date === minus(today, 2)) return { ...row, hrv_definition: null };
    return row;
  }) };
}

// Device records supplement the shared manual archive. The measurement list only shows manual entries.
const bodyPoint = (date, value, origin = 'manual') => ({
  measured_at: date.length === 10 ? `${date}T07:30:00Z` : date, value, origin, uncertainties: [],
  source: { manual: 'Manuel', device: 'Google', sample: 'Örnek veri' }[origin],
});
const DEVICE_RECORDS = {
  height: [],
  weight: [['2026-08-10', 78.4, 'device'], ['2026-08-20', 77.9, 'device'], ['2026-08-27', 77.6, 'device'],
    ['2026-09-12', 76.1, 'device'], ['2026-09-21', 75.2, 'device']],
  body_fat: [],
  muscle: [],
};

// Match the API's half-open UTC bounds for civil midnights. An overlap uses the earlier
// midnight, and a gap uses the offset from before the clock moved forward.
function midnight(date, timezone) {
  const wall = `${date}T00:00:00`, at = Date.parse(`${wall}Z`);
  const local = time => localTime(time, timezone).slice(0, 19);
  const candidates = [-1, 0, 1].map(day => {
    const sample = at + day * 86400000;
    return at - (Date.parse(`${local(sample)}Z`) - sample);
  }).sort((a, b) => a - b);
  return candidates.find(time => local(time) === wall) ?? candidates.find(time => local(time) > wall);
}

function bodySeries(records, start, stop) {
  const ordered = records.map(([date, value, origin]) => {
    const point = bodyPoint(date, value, origin);
    return { point, at: Date.parse(point.measured_at) };
  }).sort((a, b) => a.at - b.at);
  return {
    points: ordered.filter(row => row.at >= start && row.at < stop).map(row => row.point),
    before: ordered.findLast(row => row.at < start)?.point ?? null,
    unreadable: [], truncated: false,
  };
}
/** `records` replaces the invented records of single metrics (tests). */
function body(params, records = {}) {
  const days = Math.max(1, Math.min(366, Number(params.get('days') || 60)));
  const timezone = params.get('timezone') || 'UTC';
  const end = params.get('end_date') || localTime(NOW, timezone).slice(0, 10), start = minus(end, days - 1);
  const first = midnight(start, timezone), stop = midnight(minus(end, -1), timezone);
  // The original three-metric archive override represents a complete archive without muscle entries.
  const legacyArchive = ['height', 'weight', 'body_fat'].every(metric => Object.hasOwn(records, metric));
  const metrics = Object.entries(BODY_RECORDS).map(([metric, rows]) => {
    const fallback = legacyArchive && metric === 'muscle' ? [] : rows;
    return [metric, bodySeries(records[metric] ?? fallback, first, stop)];
  });
  return {
    timezone, start_date: start, end_date: end, point_limit: 1000, metrics: Object.fromEntries(metrics),
  };
}

function history(params) {
  const metric = params.get('metric') || 'steps';
  const page = Number(params.get('page') || 1);
  const timezone = params.get('timezone') || 'UTC';
  const today = localTime(NOW, timezone).slice(0, 10), end = minus(today, 30 * (page - 1));
  const days = Array.from({ length: 30 }, (_, i) => {
    const date = minus(end, 29 - i);
    const row = day(date, today);
    const value = metric === 'steps' ? row.steps : metric === 'sleep' ? row.sleep_seconds : row.resting_bpm;
    // A few days without a value, none of them in the dashboard's last 7 days (9 Oct, 28 Sep, 17 Sep...).
    const gap = Math.round((civil(today) - civil(date)) / 86400000) % 11 === 7;
    return { date, value: gap ? null : value, partial: row.partial };
  });
  return {
    metric, page, total_pages: 7, start_date: minus(end, 29), end_date: end,
    earliest_date: minus(today, 200), latest_date: today, timezone, days,
  };
}

function localTime(value, timezone) {
  const parts = new Intl.DateTimeFormat('sv-SE', {
    timeZone: timezone, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', timeZoneName: 'longOffset',
  }).formatToParts(new Date(value));
  const field = type => parts.find(part => part.type === type).value;
  const offset = field('timeZoneName').slice(3) || '+00:00';
  return `${field('year')}-${field('month')}-${field('day')}T${field('hour')}:${field('minute')}:${field('second')}${offset}`;
}

function sleepRow(date, timezone, hour, seconds, role, reason = null) {
  let end = `${date}T${hour}:00:00Z`;
  const wakeDate = localTime(end, timezone).slice(0, 10);
  if (wakeDate !== date) end = `${minus(date, wakeDate < date ? -1 : 1)}T${hour}:00:00Z`;
  const start = new Date(Date.parse(end) - seconds * 1000).toISOString();
  const key = `sleep.${(date.replaceAll('-', '') + hour).padStart(32, '0')}`;
  return { key, start, end, start_local: localTime(start, timezone), end_local: localTime(end, timezone),
    asleep_seconds: seconds, elapsed_seconds: seconds, role, overlaps_main: false, choosable: reason === null,
    unchoosable_reason: reason, assumptions: [], method_version: 'google/sleep/estimate/1' };
}

function sleepDay(date, timezone, choice) {
  const offset = Math.round((civil(TODAY) - civil(date)) / 86400000);
  const row = day(date), value = offset % 11 === 7 ? null : row.sleep_seconds;
  const result = { date, partial: row.partial, total_seconds: value, source: null,
    sessions_state: 'none', main_by: null, choice_stale: false, sessions: [], other_sources: [] };
  if (value === null) return result;

  const nap = offset % 3 === 0;
  const duplicate = offset === 3 || offset === 6;
  const reason = duplicate ? 'duplicate_key' : offset === 2 ? 'source_too_long' : null;
  const main = sleepRow(date, timezone, '07', value - (nap ? 5400 : 0), 'main', reason);
  const sessions = [main];
  if (duplicate) sessions.push({ ...main, role: 'additional', asleep_seconds: null, overlaps_main: true });
  if (nap) {
    const extra = sleepRow(date, timezone, '15', 5400, 'additional', offset === 6 ? reason : null);
    sessions.push(extra);
    if (offset === 6) sessions.push({ ...extra, asleep_seconds: null });
  }
  if (offset === 3) sessions.push({ ...sleepRow(date, timezone, '18', 1800, 'additional'), asleep_seconds: null });
  if (offset === 4) sessions.push({ ...sleepRow(date, timezone, '15', 0, 'additional', 'invalid_interval'), asleep_seconds: null });
  if (choice && choice !== 'auto') {
    sessions.sort((a, b) => Number(b.key === choice) - Number(a.key === choice));
    sessions.forEach((session, i) => {
      session.role = i === 0 ? 'main' : 'additional';
      session.overlaps_main = i > 0 && Date.parse(session.start) < Date.parse(sessions[0].end)
        && Date.parse(sessions[0].start) < Date.parse(session.end);
    });
  }
  return { ...result, source: { source: reason === 'source_too_long' ? 'FITBIT'.repeat(26) : 'FITBIT',
    label: 'Fitbit', provider: 'google' }, sessions_state: 'listed',
    main_by: choice && choice !== 'auto' ? 'user' : 'rule', choice_stale: duplicate && !choice, sessions };
}

function sleepSessions(params, choices = {}) {
  const days = Math.max(1, Math.min(31, Number(params.get('days') || 7)));
  const end = params.get('end_date') || TODAY;
  const timezone = params.get('timezone') || 'UTC';
  return { timezone, start_date: minus(end, days - 1), end_date: end, main_sleep_rule: 'main_sleep/1',
    main_sleep_min_seconds: 10800, days: Array.from({ length: days }, (_, i) => {
      const date = minus(end, i);
      return sleepDay(date, timezone, choices[date]);
    }) };
}

function sleepChoice({ date, timezone, key, choice }, choices) {
  const current = sleepDay(date, timezone, choices[date]);
  const session = current.sessions.find(row => row.key === key);
  if (!session) return { status: 404, body: { detail: 'Bu uyku oturumu bulunamadı.' } };
  if (!session.choosable) return { status: session.unchoosable_reason === 'source_too_long' ? 422 : 409,
    body: { detail: 'Bu uyku oturumu seçilemez.' } };
  const changed = choice === 'main' ? choices[date] !== key : current.choice_stale || current.main_by === 'user';
  if (changed) choices[date] = choice === 'main' ? key : 'auto';
  return { status: changed ? 201 : 200, body: { changed, day: sleepDay(date, timezone, choices[date]) } };
}

const measurements = [
  ['weight', 74.6, '2026-09-30T07:30:00Z'], ['body_fat', 17.8, '2026-09-30T07:30:00Z'],
  // The review has an estimated weight on September 23, between the device and manual points.
  ['weight', 75.1, '2026-09-24T07:40:00Z'], ['body_fat', 18.2, '2026-09-23T07:40:00Z'],
  ['weight', 75.4, '2026-09-16T07:20:00Z'], ['muscle', 41.2, '2026-09-16T07:20:00Z'],
  ['weight', 75.9, '2026-09-09T07:35:00Z'], ['body_fat', 18.9, '2026-09-09T07:35:00Z'],
  ['weight', 76.3, '2026-09-02T07:30:00Z'], ['weight', 76.8, '2026-08-26T07:30:00Z'],
  ['height', 178, '2026-05-29T08:00:00Z'], ['weight', 77.4, '2026-08-19T07:30:00Z'],
  ['weight', 77.9, '2026-08-12T07:30:00Z'], ['body_fat', 19.6, '2026-08-12T07:30:00Z'],
// value: the API sends the stored decimal as text (app/services/dashboard_manual.py).
].map(([metric, value, measured_at], i) => ({ id: `m${i}`, metric, value: value.toFixed(4), measured_at, source: 'Manuel', flags: [] }));
const BODY_RECORDS = Object.fromEntries(Object.entries(DEVICE_RECORDS).map(([metric, device]) => [metric, [
  ...device, ...measurements.filter(row => row.metric === metric && !row.flags.length)
    .map(row => [row.measured_at, Number(row.value)]),
]]));

const syncStatus = ['steps', 'heart-rate', 'daily-resting-heart-rate', 'sleep', 'heart-rate-variability',
  'oxygen-saturation', 'exercise', 'weight'].map((data_type, i) => ({
  data_type, status: i === 6 ? 'running' : 'completed', last_error: null,
  last_requested_from: '2026-09-24T00:00:00Z', last_requested_to: NOW,
  last_successful_sync: `2026-10-16T14:${String(15 - i).padStart(2, '0')}:00Z`,
  records_downloaded: [18422, 96211, 214, 189, 2340, 1580, 61, 37][i],
  last_run: null,
}));

const sports = ['Yürüyüş', 'Koşu', 'Bisiklet', 'Yüzme', 'Ağırlık antrenmanı', 'Yoga'];
// Every row names its source twice: `source` is the display label, `source_code` the stable code.
// `priority`/`group`/`alternatives` come from the activity precedence (Garmin first): a Fitbit
// session that overlaps a Garmin session is secondary and points at the Garmin row.
// `has_track`: only the Garmin run (w7) has a recorded track (track-fixture.cjs, GET /workouts/{id}/track).
const sourceFields = (code) => ({ source: SOURCE_LABELS[code], source_code: code,
  provider: code === 'GARMIN' ? 'GARMIN' : code === 'MANUAL' ? 'MANUAL' : 'GOOGLE', priority: 'primary', group: null, alternatives: [],
  has_track: false });
function workouts(params) {
  const month = (params.get('month') || `${TODAY.slice(0, 7)}-01`).slice(0, 7);
  const last = month === TODAY.slice(0, 7) ? Number(TODAY.slice(-2)) : 28;
  const rows = Array.from({ length: 12 }, (_, i) => {
    const date = `${month}-${String(Math.max(1, Math.round(1 + i * (last - 1) / 11))).padStart(2, '0')}`;
    const minutes = 25 + ((i * 17) % 50);
    const start = new Date(`${date}T${String(6 + (i % 3) * 3).padStart(2, '0')}:15:00Z`);
    const type = sports[i % sports.length];
    return {
      id: `w${i}`, exercise_type: type, start_time: start.toISOString(),
      end_time: new Date(start.getTime() + minutes * 60000).toISOString(), duration_seconds: minutes * 60,
      calories_kcal: 140 + ((i * 53) % 380), distance_meters: ['Yoga', 'Ağırlık antrenmanı'].includes(type) ? null : 1800 + i * 730,
      ...sourceFields(i % 4 === 1 ? 'MANUAL' : i === 7 ? 'GARMIN' : 'FITBIT'),
    };
  });
  // The watch recorded the run (w7) with its track; the Fitbit auto-detected a walk over the same minutes.
  const run = rows[7];
  Object.assign(run, { exercise_type: 'RUNNING', has_track: true });
  const overlap = { id: 'w7-fitbit', exercise_type: 'Yürüyüş', start_time: new Date(Date.parse(run.start_time) + 5 * 60000).toISOString(),
    end_time: new Date(Date.parse(run.end_time) - 3 * 60000).toISOString(), duration_seconds: run.duration_seconds - 8 * 60,
    calories_kcal: run.calories_kcal - 60, distance_meters: run.distance_meters - 400,
    ...sourceFields('FITBIT'), priority: 'secondary', group: run.id };
  run.alternatives = [{ id: overlap.id, source: overlap.source, source_code: overlap.source_code, start_time: overlap.start_time, end_time: overlap.end_time }];
  rows.splice(8, 0, overlap);
  return rows.reverse();
}

// Umay's preview answer is written from the dashboard's own last 7 days, so the bubble and the
// table beside it never disagree. Umay speaks Turkish in every interface language.
const TR_DAYS = ['Paz', 'Pzt', 'Sal', 'Çar', 'Per', 'Cum', 'Cmt'];
const TR_MONTHS = ['Oca', 'Şub', 'Mar', 'Nis', 'May', 'Haz', 'Tem', 'Ağu', 'Eyl', 'Eki', 'Kas', 'Ara'];
const trNumber = (value) => String(value).replace(/\B(?=(\d{3})+(?!\d))/g, '.');
const trSleep = (seconds) => { const minutes = Math.round(seconds / 60); return `${Math.floor(minutes / 60)} sa ${minutes % 60} dk`; };
const trDay = (date) => { const d = civil(date); return `${TR_DAYS[d.getUTCDay()]} ${d.getUTCDate()} ${TR_MONTHS[d.getUTCMonth()]}`; };
const lastWeek = dashboard(new URLSearchParams()).days;
function weekAnswer(rows) {
  const today = rows.find((row) => row.partial);
  const done = rows.filter((row) => !row.partial);
  const mean = (key) => Math.round(done.reduce((sum, row) => sum + row[key], 0) / done.length);
  const bpm = done.map((row) => row.resting_bpm);
  const bySteps = [...done].sort((a, b) => b.steps - a.steps);
  const oldest = done.at(-1).date, newest = done[0].date;
  const span = `${civil(oldest).getUTCDate()}–${trDay(newest).split(' ').slice(1).join(' ')}`;
  return `**Merhaba!** Son ${done.length} tam gün (${span}): ortalama **${trNumber(mean('steps'))}** adım ve ` +
    `**${trSleep(mean('sleep_seconds'))}** uyku; dinlenme nabzı ${Math.min(...bpm)}–${Math.max(...bpm)} bpm.\n\n` +
    '| | Gün | Adım | Uyku |\n|---|---|---:|---:|\n' +
    [['En çok', bySteps[0]], ['En az', bySteps.at(-1)]].map(([label, row]) =>
      `| ${label} | ${trDay(row.date)} | ${trNumber(row.steps)} | ${trSleep(row.sleep_seconds)} |`).join('\n') +
    (today ? `\n\nBugün şimdiye kadar **${trNumber(today.steps)}** adım.` : '');
}
const chatAnswer = weekAnswer(lastWeek);
// The turn's transfer receipt (app/services/umay/health_transfer.py describe_result): one daily
// query for the same 7 days the answer reads.
const zeroCounts = { raw_records: 0, daily_summaries: 0, profile_measurements: 0, chart_points: 0,
  derived_summaries: 0, derived_observations: 0, metadata_items: 0 };
const weekRange = { first: lastWeek.at(-1).date, last: lastWeek[0].date };
const chatTransferCall = { action: 'daily', outcome: 'sent', counts: { ...zeroCounts, daily_summaries: lastWeek.length },
  unique_source_records: null, requested: weekRange, timezone: 'UTC', source_timezones: ['UTC'], data_dates: weekRange,
  profile_dates: null, metadata_dates: null,
  fields: ['days[].date', 'days[].steps', 'days[].sleep_seconds', 'days[].resting_bpm', 'days[].hrv_ms', 'days[].spo2', 'days[].status'] };
const chatTransfer = (status) => ({ type: 'health_transfer', turn: 'preview', status, calls: [chatTransferCall],
  counts: chatTransferCall.counts, failed_sends: 0 });

// GET /api/sync/coverage: every requested day retrieved with records (app/api/sync.py).
function coverage(params) {
  const start = new Date(`${params.get('start_date')}T00:00:00Z`), end = new Date(`${params.get('end_date')}T00:00:00Z`);
  const days = [];
  for (let at = start; at <= end; at = new Date(at.getTime() + 86400000))
    days.push({ date: at.toISOString().slice(0, 10), has_value: true, retrieval: 'completed_with_records', returned_records: 12 + days.length * 3, reason: null, closed: at.toISOString().slice(0, 10) < TODAY });
  const type = params.get('data_type') || 'steps';
  return { schema_version: '1', start_date: params.get('start_date'), end_date: params.get('end_date'), timezone: params.get('timezone') || 'UTC',
    note: 'Sentetik önizleme kapsamı.',
    supported_data_types: syncStatus.map(row => row.data_type), next_offset: null,
    summary: { days_without_value: 0, unknown_days: 0, incomplete_days: 0, not_attempted_days: 0, basis: 'type_days_in_page' },
    types: [{ data_type: type, presence_basis: 'metric_value',
      exclusions: { quarantined: 0, without_raw_record: 0, source_deleted: 0, superseded: 0, invalid_shape: 0 },
      source_regimes: [{ source: 'Fitbit', origin: 'google', device: 'Fitbit Air', form_factor: 'WATCH', platform: 'FITBIT', value_days: days.length, record_count: days.reduce((n, d) => n + d.returned_records, 0) }], days }] };
}

// GET /api/webhooks/status: notifications arriving, no failures.
const webhookStatus = { checked_at: '2026-10-16T14:28:00Z', receiver: { configured: true }, last_notification_at: '2026-10-16T13:58:00Z',
  silence: { state: 'receiving', warning: false, never_received: false, since: null, threshold_seconds: 604800 },
  counters: { scope: 'persistent_diagnostic_events', since: '2026-09-24T00:00:00Z', valid: 412, invalid: 0, expired: 0, reasons: {}, units: {} },
  subscription: { status: 'unknown', renewal_status: 'unknown', last_renewed_at: null, basis: 'no_subscription_client_or_evidence' },
  last_error: null };

const identityRules = {
  checked_at: NOW, runs: 18, last_run_at: '2026-10-16T13:55:00Z',
  rules: [
    { group: ' chain', rule: 'chain-linked', scope: 'all_time', count: 1234 },
    { group: ' chain', rule: 'chain-linked-on-premise', scope: 'all_time', count: 17 },
    { group: ' chain', rule: 'chain-refuted', scope: 'all_time', count: 5 },
    { group: ' chain-open', rule: 'open-history-incomplete', scope: 'last_run', count: null },
    { group: ' chain-open', rule: 'open-overlaps-earlier', scope: 'last_run', count: 2 },
    { group: ' chain-open', rule: 'open-gap-under-5-min', scope: 'last_run', count: 0 },
    { group: ' chain-open', rule: 'open-source-in-between', scope: 'last_run', count: 3 },
    { group: ' chain-open', rule: 'open-several-predecessors', scope: 'last_run', count: 5 },
    { group: ' chain-open', rule: 'open-device-field-conflict', scope: 'last_run', count: 6 },
    { group: ' chain-open', rule: 'open-link-rejected', scope: 'last_run', count: 2 },
    { group: ' chain-open', rule: 'open-predecessor-taken', scope: 'last_run', count: 1 },
    { group: ' chain-open', rule: 'open-several-successors', scope: 'last_run', count: 0 },
    { group: ' chain-open', rule: 'open-seen-alongside', scope: 'last_run', count: 2 },
    { group: ' chain-open', rule: 'open-cycle', scope: 'last_run', count: 0 },
    { group: ' chain-open', rule: 'open-other', scope: 'last_run', count: 4 },
    { group: ' link', rule: 'display-name-change', scope: 'all_time', count: 12 },
    { group: ' link', rule: 'package-suffix-change', scope: 'all_time', count: 72 },
    { group: ' link', rule: 'source-change', scope: 'all_time', count: 0 },
    { group: ' link', rule: 'interval-shape-change', scope: 'all_time', count: 136 },
    { group: ' link', rule: 'growing-interval', scope: 'all_time', count: 16 },
    { group: ' link', rule: 'duplicate', scope: 'all_time', count: 5 },
    { group: ' link', rule: 'hollow-name', scope: 'all_time', count: 1 },
    { group: ' link', rule: 'kept-differing', scope: 'last_run', count: 3 },
    { group: ' link', rule: 'link-conflict', scope: 'last_run', count: 0 },
    { group: ' evidence', rule: 'evidence-keys', scope: 'all_time', count: 21 },
    { group: ' evidence', rule: 'review-distinct', scope: 'last_run', count: 2 },
    { group: ' owner', rule: 'decision-link', scope: 'all_time', count: 12 },
    { group: ' owner', rule: 'decision-reject', scope: 'all_time', count: 5 },
    { group: ' owner', rule: 'decision-confirm', scope: 'all_time', count: 7 },
    { group: ' owner', rule: 'decision-distinct', scope: 'all_time', count: 2 },
    { group: ' owner', rule: 'decision-not-distinct', scope: 'all_time', count: 1 },
    { group: ' deletion', rule: 'deletion-deferred', scope: 'all_time', count: 15 },
    { group: ' deletion', rule: 'deletion-deferred-open', scope: 'now', count: 3 },
    { group: ' deletion', rule: 'deletion-kept', scope: 'last_run', count: 6 },
    { group: ' deletion', rule: 'deletion-suspicious', scope: 'last_run', count: 4 },
  ],
};

// GET /api/devices: the archive's devices (app/services/devices.py). The watch was renamed by
// Google ("Google Fitbit Air" -> "Fitbit Air"): one row, the old name under previous_names.
// Each device carries its provider, source code and precedence (activity / health rank). The Garmin
// watch is the pull-only second source: `last_seen` is its last successful pull.
const devices = {
  checked_at: NOW, thresholds: { connected_hours: 48, delayed_days: 7 }, google: 'ok', garmin: 'ok', google_unmatched: [],
  precedence: PRECEDENCE,
  note: 'Son veri, kaynağın arşivdeki en yeni kaydının fiziksel zamanı; eşitleme zamanı değil.',
  devices: [
    { id: '0a1b2c3d4e5f', name: 'Fitbit Air', platform: 'FITBIT', provider: 'GOOGLE', source_code: 'FITBIT', form_factor: 'WATCH', manufacturer: null, application: null,
      recording_method: 'DERIVED', previous_names: ['Google Fitbit Air'], fingerprints: ['0a1b2c3d4e5f', '9f8e7d6c5b4a'],
      data_types: ['daily-resting-heart-rate', 'heart-rate', 'oxygen-saturation', 'sleep', 'steps'], data_type_count: 5,
      first_seen: '2025-11-02T06:10:00Z', last_seen: '2026-10-16T14:15:00Z', last_data: '2026-10-16T14:05:00Z', status: 'bagli',
      google_last_sync: '2026-10-16T14:12:00Z', google_device_type: 'WATCH', precedence: { activity: 'secondary', health: 'primary' } },
    { id: '1b2c3d4e5f60', name: 'iPhone', platform: 'HEALTH_KIT', provider: 'GOOGLE', source_code: 'HEALTH_KIT', form_factor: 'PHONE', manufacturer: 'Example Inc.',
      application: 'com.example.health', recording_method: 'PASSIVELY_MEASURED', previous_names: [], fingerprints: ['1b2c3d4e5f60'],
      data_types: ['steps'], data_type_count: 1, first_seen: '2026-03-20T08:00:00Z', last_seen: '2026-10-14T09:00:00Z',
      last_data: '2026-10-13T18:40:00Z', status: 'gecikmeli', precedence: { activity: 'secondary', health: 'secondary' } },
    { id: '2c3d4e5f6071', name: 'Aria Example', platform: 'FITBIT', provider: 'GOOGLE', source_code: 'FITBIT', form_factor: 'SCALE', manufacturer: null, application: null,
      recording_method: 'MANUALLY_ENTERED', previous_names: [], fingerprints: ['2c3d4e5f6071'], data_types: ['weight'], data_type_count: 1,
      first_seen: '2026-05-01T07:00:00Z', last_seen: '2026-09-06T07:30:00Z', last_data: '2026-09-06T07:30:00Z', status: 'kopuk',
      precedence: { activity: 'unranked', health: 'unranked' } },
    { id: 'garmin', name: 'Garmin', platform: 'GARMIN', provider: 'GARMIN', source_code: 'GARMIN', form_factor: 'WATCH', manufacturer: 'Garmin', application: null,
      recording_method: null, previous_names: [], fingerprints: [], data_types: ['activities', 'daily-summaries', 'heart-rate', 'sleep', 'steps'], data_type_count: 5,
      first_seen: '2026-09-20T06:00:00Z', last_seen: '2026-10-16T14:00:00Z', last_data: '2026-10-16T13:40:00Z', status: 'bagli',
      garmin_last_pull: '2026-10-16T14:00:00Z', activity_files: { downloaded: 2, pending: 1, unavailable: 0, invalid: 0 }, precedence: { activity: 'primary', health: 'secondary' } },
  ],
};

// `groups`: one card per physical device. app/services/dashboard_views/device_groups.py decides
// which rows join; here each card names its rows and the aggregates follow the service.
function card(id, rows, extra = {}) {
  const union = key => [...new Set(rows.flatMap(row => row[key]))].sort();
  const instants = key => rows.map(row => row[key]).filter(Boolean).sort();
  return { id, name: rows[0].name, name_key: null, kind: 'device', connection: 'google', members: rows.map(row => row.id),
    data_types: union('data_types'), first_seen: instants('first_seen')[0] ?? null, last_seen: instants('last_seen').at(-1) ?? null,
    last_data: instants('last_data').at(-1) ?? null, status: rows[0].status, previous_names: union('previous_names'),
    fingerprints: union('fingerprints'), precedence: rows[0].precedence, ...extra };
}
const [fitbitWatch, iphoneRow, scaleRow, garminWatch] = devices.devices;
const garminCard = card('ebe6fb83c03a', [garminWatch], { connection: 'garmin' });
devices.groups = [card('bac183ded213', [fitbitWatch]), garminCard, card('63f00e03eb7f', [iphoneRow]), card('f6824f8dd14d', [scaleRow])];

// The seven source records one Google account, a Garmin watch and Apple Health relayed by Google
// can leave: a record without a dataSource, two forms of one watch, one named only by its platform
// code and two Apple Health packages. Three cards: the watch, the Garmin watch and Apple Health.
const googleRecord = (id, name, types, extra = {}) => ({ id, name, platform: null, provider: 'GOOGLE', source_code: 'GOOGLE', form_factor: null,
  manufacturer: null, application: null, recording_method: null, previous_names: [], fingerprints: [id], data_types: types,
  data_type_count: types.length, first_seen: '2026-06-12T08:00:00Z', last_seen: '2026-10-16T14:10:00Z', last_data: '2026-10-16T14:00:00Z',
  status: 'bagli', precedence: { activity: 'unranked', health: 'unranked' }, ...extra });
const fitbitForm = { platform: 'FITBIT', source_code: 'FITBIT', precedence: { activity: 'secondary', health: 'primary' } };
const appleForm = { platform: 'HEALTH_KIT', source_code: 'HEALTH_KIT', manufacturer: 'Apple Inc.', precedence: { activity: 'secondary', health: 'secondary' } };
const seven = [
  googleRecord('7a0000000001', '(no dataSource)', ['body-fat', 'weight'], { last_data: '2026-10-16T13:00:00Z' }),
  googleRecord('7a0000000002', 'Fitbit Charge 7', ['distance', 'sleep'], { ...fitbitForm, form_factor: 'WATCH' }),
  googleRecord('7a0000000003', 'Fitbit Charge 7', ['exercise', 'vo2-max'],
    { ...fitbitForm, form_factor: 'WATCH', first_seen: '2026-07-01T06:00:00Z', last_data: '2026-10-16T07:00:00Z' }),
  googleRecord('7a0000000004', 'FITBIT', ['time-in-heart-rate-zone'], { ...fitbitForm, last_data: '2026-10-15T22:00:00Z' }),
  googleRecord('7a0000000005', 'com.apple.workout', ['oxygen-saturation'],
    { ...appleForm, application: 'com.apple.workout', last_seen: '2026-10-14T09:00:00Z', last_data: '2026-10-14T08:30:00Z', status: 'gecikmeli' }),
  { ...garminWatch, name: 'Venu 3' },
  googleRecord('7a0000000007', 'com.apple.mindfulsession', ['mindfulness-session'],
    { ...appleForm, application: 'com.apple.mindfulsession', last_seen: '2026-10-12T09:00:00Z', last_data: '2026-10-12T08:00:00Z', status: 'gecikmeli' }),
];
const sevenRecords = { ...devices, devices: seven, groups: [
  { ...card('5e7e00000001', [seven[1], seven[2], seven[0], seven[3]]), precedence: fitbitForm.precedence },
  { ...garminCard, name: 'Venu 3' },
  { ...card('5e7e00000002', [seven[4], seven[6]]), name_key: 'apple_health', kind: 'platform' },
] };

const appleHealth = { enabled: true, last_import_at: '2026-10-16T14:21:00Z', raw_records: 17 };
const appleDone = {
  id: 81, channel: 'export', origin: 'upload', status: 'done', filename: 'fixture-export.zip',
  started_at: '2026-10-16T14:20:00Z', finished_at: appleHealth.last_import_at, bytes_read: 4096,
  records_read: 17, records_new: 17, rows_written: 15, export_date: null, error: null, summary: { format: 'zip' },
  package: null,
};
const appleRunning = {
  import_id: 82, origin: 'upload', filename: 'fixture-retry.xml', started_at: NOW, bytes_read: 5242880,
  xml_bytes: 5242880, records_read: 2345, records_new: 1234, rows_written: 900, format: 'xml', export_date: null,
};
const appleStatus = { running: null, receiver: [], pending_payloads: 0, imports: [appleDone] };
const appleBusy = { running: appleRunning, receiver: [], pending_payloads: 0, imports: [
  { ...appleDone, id: appleRunning.import_id, filename: appleRunning.filename, started_at: NOW, finished_at: null,
    status: 'running', bytes_read: appleRunning.bytes_read, records_read: appleRunning.records_read,
    records_new: appleRunning.records_new, rows_written: appleRunning.rows_written, summary: { format: 'xml', xml_bytes: appleRunning.xml_bytes } },
  appleDone,
] };

const phone = devices.devices[1];
const applePhone = {
  id: 'fixture-apple-phone', name: phone.name, platform: 'HEALTH_KIT', source_code: 'HEALTH_KIT',
  provider: 'APPLE', providers: ['APPLE'], model: 'iPhone', form_factor: 'PHONE', manufacturer: 'Apple',
  application: null, recording_method: null, previous_names: [], fingerprints: [],
  data_types: ['HKQuantityTypeIdentifierStepCount', 'HKQuantityTypeIdentifierHeartRateVariabilitySDNN'],
  data_type_count: 2, channels: ['export', 'hae'], records: 11, first_seen: '2026-10-13T17:19:00Z',
  last_seen: appleHealth.last_import_at, last_data: '2026-10-13T19:10:00Z', status: 'gecikmeli', precedence: phone.precedence,
};
const directApplePhone = { ...applePhone, id: 'fixture-apple-direct-phone', name: 'iPhone SE', model: 'iPhone SE',
  channels: ['export'], records: 6, data_types: ['HKQuantityTypeIdentifierStepCount'], data_type_count: 1,
  last_data: '2026-10-16T11:05:00Z', status: 'bagli' };
const relayedPhone = { ...phone, providers: ['GOOGLE', 'APPLE'], reports: [{ ...phone, providers: ['GOOGLE'] }, applePhone],
  model: applePhone.model, last_seen: applePhone.last_seen, last_data: applePhone.last_data };
const appleDevices = { ...devices, apple: 'ok', devices: [devices.devices[0], devices.devices[3], directApplePhone, relayedPhone],
  groups: [devices.groups[0], garminCard, card('073bb07e6875', [directApplePhone], { connection: 'apple_import' }),
    card('63f00e03eb7f', [relayedPhone], { connection: 'apple_import' })] };
const appleOffHealth = { ...health, active_sources: ['google', 'garmin'] };

// Alternate data sets for edge-case views. 'sync-error' shows the notice
// banner; 'empty' is a fresh install: Google not set up and no records yet.
function scenario(name) {
  if (name === 'apple-off') return { health: appleOffHealth, devices: appleDevices };
  if (['apple', 'apple-busy', 'apple-conflict'].includes(name)) return {
    health: { ...appleOffHealth, active_sources: ['google', 'garmin', 'apple'], apple: appleHealth },
    devices: appleDevices, appleStatus: name === 'apple-busy' ? appleBusy : appleStatus,
  };
  if (name === 'development-plugin') return {health:{...health, plugin_frontends:true},
    pluginInventory:{...plugins.emptyInventory, development:plugins.development}};
  if (name === 'active-plugin') return {
    health: {...health, plugin_frontends:true}, devices:{...devices, devices:[...devices.devices,plugins.device], groups:[card('548285b9522a', [plugins.device], {connection:null}), ...devices.groups]},
    pluginInventory:plugins.inventory, pluginReceiver:plugins.receiver,
  };
  if (name === 'empty-plan') return { plan: { plan: null } };
  if (name === 'workout-detail') return { mapTiles: require('./synthetic-tiles.cjs').syntheticPmtiles() };
  // Two sources disagree on steps and sleep for two days: badges, toggles and the sub-row appear.
  if (name === 'kaynaklar') return { dashboard: dashboardWithSources };
  if (name === 'sdnn') return { dashboard: dashboardWithSdnn };
  if (name === 'sync-error') return {
    health: { ...health, failed_syncs: 1 },
    syncStatus: syncStatus.map((row, i) => i === 3 ? { ...row, status: 'failed', last_error: 'Google API zaman aşımı (synthetic).' } : row),
  };
  if (name === 'empty') {
    const blank = (params) => {
      const data = dashboard(params);
      return { ...data, profile: {}, charts: { steps: data.charts.steps.map(() => null), heart_rate: data.charts.heart_rate.map(() => null) },
        days: data.days.map((d) => ({ ...d, steps: null, sleep_seconds: null, resting_bpm: null, hrv_ms: null, hrv_definition: null, spo2: null, status: d.partial ? 'partial' : 'empty' })) };
    };
    return {
      plan: { plan: null },
      health: { ...health, configuration: 'degraded', last_sync_success: null, latest_health_write: null, last_webhook_received: null, data_freshness: {} },
      dashboard: blank, measurements: [], syncStatus: [], workouts: () => [],
      coverage: (params) => ({ ...coverage(params), supported_data_types: [], types: [], summary: { days_without_value: 0, unknown_days: 7, incomplete_days: 0 } }),
      devices: { ...devices, google: 'unavailable', devices: [], groups: [] },
      webhookStatus: { ...webhookStatus, receiver: { configured: false }, last_notification_at: null, silence: { state: 'unconfigured', warning: false, never_received: true, since: null, threshold_seconds: 604800 },
        counters: { ...webhookStatus.counters, since: null, valid: 0 } },
      history: (params) => ({ ...history(params), total_pages: 1, earliest_date: null, days: history(params).days.map((d) => ({ ...d, value: null })) }),
    };
  }
  // A fresh install with no source selected (HEALTHOS_SOURCES=none): the sample data is offered.
  if (name === 'none') {
    const empty = scenario('empty');
    return { ...empty, health: { ...empty.health, active_sources: [], configuration: 'healthy' } };
  }
  // The same install after `healthos demo`: every value carries the sample's own source code.
  if (name === 'sample') {
    const demo = { source: 'DEMO', label: 'Örnek veri', alternatives: [] };
    const sampled = (params) => {
      const data = dashboard(params);
      return { ...data, profile: { weight: { ...data.profile.weight, source: 'Örnek veri', origin: 'sample' } },
        days: data.days.map((row) => ({ ...row, sources: Object.fromEntries(METRICS.map((metric) => [metric, row[metric] == null ? sourcesOf(row)[metric] : { ...demo, selected: selectedFor(row, metric, { source: 'DEMO', provider: 'DEMO' }) }])) })),
        charts: { ...data.charts, sources: { heart_rate: demo, steps: demo } } };
    };
    return { health: { ...health, active_sources: [], last_sync_success: null, latest_health_write: null, data_freshness: {} },
      dashboard: sampled, syncStatus: [], devices: { ...devices, google: 'unavailable', devices: [], groups: [] },
      workouts: (params) => workouts(params).filter((row) => row.source_code !== 'MANUAL')
        .map((row) => ({ ...row, source: 'Örnek veri', source_code: 'DEMO', provider: 'DEMO', alternatives: [] })) };
  }
  return {};
}

// GET /api/settings/appearance on a server with nothing stored yet (app/api/settings.py).
const appearanceSettings = { selection: {}, updated_at: null };
// GET /api/profile of an installation where nobody has answered yet: the sex is not set.
const userProfile = { sex: null, updated_at: null };

// Synthetic upload files for the appearance views/tests (generated, no assets).
const zlib = require('node:zlib');
function crc32(buffer) {
  let crc = ~0;
  for (const byte of buffer) { crc ^= byte; for (let k = 0; k < 8; k++) crc = (crc >>> 1) ^ (0xEDB88320 & -(crc & 1)); }
  return ~crc >>> 0;
}
function syntheticPng(width, height, paint) {
  const chunk = (type, data) => {
    const body = Buffer.concat([Buffer.from(type), data]);
    const out = Buffer.alloc(12 + data.length);
    out.writeUInt32BE(data.length, 0); body.copy(out, 4); out.writeUInt32BE(crc32(body), 8 + data.length);
    return out;
  };
  const rows = Buffer.alloc((width * 3 + 1) * height);
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
    const [r, g, b] = paint(x / width, y / height);
    rows.set([r, g, b], y * (width * 3 + 1) + 1 + x * 3);
  }
  const header = Buffer.alloc(13);
  header.writeUInt32BE(width, 0); header.writeUInt32BE(height, 4); header.set([8, 2, 0, 0, 0], 8);
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', header), chunk('IDAT', zlib.deflateSync(rows)), chunk('IEND', Buffer.alloc(0))]);
}
// A teal disc on a dusk gradient: reads as a portrait-like avatar when cropped.
const uploadAvatarPng = () => syntheticPng(320, 240, (u, v) => {
  const d = Math.hypot(u - .5, (v - .45) * .75);
  return d < .2 ? [72, 216, 176] : [Math.round(40 + 60 * v), Math.round(30 + 30 * u), Math.round(70 + 80 * (1 - v))];
});
const uploadBackgroundPng = () => syntheticPng(640, 400, (u, v) => [Math.round(30 + 90 * u), Math.round(50 + 40 * v), Math.round(90 + 60 * (1 - u))]);
// Includes a script and an id marker: tests assert neither ever reaches the DOM.
const uploadLogoSvg = () => Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" id="uploaded-svg-marker"><script>window.uploadedSvgRan=true</script><circle cx="24" cy="24" r="18" fill="none" stroke="#48d88c" stroke-width="5"/><path d="M15 24h18" stroke="#48d88c" stroke-width="5" stroke-linecap="round"/></svg>');

// The single public source for plan previews is the explicitly fictional schema example.
const plan = { plan: require('../../docs/examples/plan.sample.json'), version: 1, schema_version: 1,
  imported_at: NOW, state: { start_date: '2026-10-12', checked_item_ids: [] } };

// The track of the Garmin run, and the basemap file: absent (404) unless a scenario installs the
// synthetic one (synthetic-tiles.cjs), so every other view keeps its requests unchanged.
const { workoutTrack } = require('./track-fixture.cjs');
const mapTiles = null;

function baseline(params, board = dashboard(params), indices = {}) {
  const { selection_key: expected, timezone, days: [day] } = board;
  const { date } = day;
  const rows = [
    ['hrv_ms', 'daily_rmssd', 'ms', 'civil_day_summary', 4],
    ['resting_bpm', 'daily_resting', 'bpm', 'civil_day_summary', 2],
    ['sleep_seconds', 'session_asleep_estimate', 's', 'wake_day', 900],
    ['spo2', 'daily_average', '%', 'civil_day_summary', 1],
    ['steps', 'interval_count_prorated', 'count', 'interval_allocation', 1400],
  ].map(([metric, definition, unit, time_basis, spread]) => {
    const value = day[metric];
    const missing = value === null;
    const eligible = !day.partial && !missing;
    const median = missing ? 96 : value - spread / 4;
    const reason_codes = ['missing_comparable_days'];
    if (day.partial) reason_codes.push('partial_day');
    if (missing) reason_codes.push('evaluated_value_unavailable', 'missing_observations', 'no_value');
    return {
      state: 'available', metric, source: 'synthetic-band', definition, unit, time_basis,
      method_version: 'source-daily/14',
      method_details: { measurementMethod: null, measurementLocation: null, recordingMethod: null },
      reason_codes: reason_codes.sort(), date, value, eligible,
      support_days: 52, expected_days: 56, minimum_support: 14,
      statistics: {
        count: 52, median, mad: spread, minimum: median - 2 * spread,
        maximum: median + 2 * spread, p10: median - (missing ? 2 : 1.5) * spread,
        p90: median + (missing ? 2 : 1.5) * spread,
      },
      percentile: eligible ? 60 : null, robust_z: eligible ? 0.34 : null,
    };
  });
  const key = params.get('selection_key');
  const shown = params.get('displayed_sources');
  const selection = {};
  if (key && shown) {
    const displayed = JSON.parse(shown);
    const not_comparable = {};
    for (const [metric, winner] of Object.entries(displayed)) {
      const selected = day.sources[metric]?.selected;
      const core = ['GOOGLE', 'GARMIN', 'FIT', 'APPLE', 'DEMO'].includes(winner.provider);
      if (!core) not_comparable[metric] = 'plugin_reader_not_cached';
      else if (key !== expected || selected?.source !== winner.source || selected?.provider !== winner.provider
        || !winner.evidence_digest || selected?.evidence_digest !== winner.evidence_digest
        || !winner.observation_id || selected?.observation_id !== winner.observation_id)
        not_comparable[metric] = 'displayed_selection_changed';
    }
    if (Object.keys(not_comparable).length || !Object.keys(displayed).length) {
      for (let i = rows.length - 1; i >= 0; i--) {
        const row = rows[i];
        if (!displayed[row.metric] || not_comparable[row.metric]) rows.splice(i, 1);
      }
      Object.assign(selection, { basis: 'streams', selection_key: expected, not_comparable });
    }
    rows.forEach((row, i) => {
      if (displayed[row.metric] && !not_comparable[row.metric]) indices[row.metric] = i;
    });
  }
  return {
    ...selection,
    date, timezone, state: 'ready', refusal: null, method: 'median-mad-linear-quantile-midrank/2',
    band: 'p10_p90', lookback_days: 56, required_days: 28, rows,
    provider_scope: { version: 'provider_scope/1', parts: [{
      surface: 'interpretation_daily', included: ['google'],
      excluded: ['garmin', 'fit', 'apple', 'demo', 'manual', 'plugin']
        .map(provider => ({ provider, reason: 'not_read_by_surface' })),
    }] },
  };
}

function baselineReply(params, board) {
  const indices = {};
  const json = baseline(params, board, indices);
  return { json, headers: { 'X-HealthOS-Baseline-Rows': JSON.stringify(indices) } };
}

// Each captured fixture is bound to the exact board object returned by this mock.
function explanationMock() {
  const boards = new Map(), crypto = require('node:crypto');
  const units = { steps: 'count', sleep_seconds: 's', resting_bpm: 'bpm', hrv_ms: 'ms', spo2: 'percent' };
  const definition = (metric, row) => ({
    steps: 'daily_step_total', sleep_seconds: 'estimated_asleep_duration',
    resting_bpm: 'resting_heart_rate', hrv_ms: row.hrv_definition, spo2: 'daily_average',
  })[metric];
  const headers = { 'Cache-Control': 'private, no-store' };
  const refuse = (status, detail) => ({ status, headers, json: { detail } });
  return {
    board(request, json) {
      if (request.headers()['x-healthos-explain'] !== '1') return { json };
      const ref = crypto.randomBytes(16).toString('hex');
      if (boards.size === 16) boards.delete(boards.keys().next().value);
      boards.set(ref, structuredClone(json));
      return { json, headers: { 'Cache-Control': 'private, no-store', 'X-HealthOS-Board': ref } };
    },
    detail(request, query) {
      const ref = request.headers()['x-healthos-board'];
      const metric = query.get('metric'), day = query.get('day'), timezone = query.get('timezone');
      const selection = query.get('selection_key'), offset = Number(query.get('offset') ?? '0');
      const names = new Set(['day', 'timezone', 'metric', 'selection_key', 'offset']);
      if ([...query.keys()].some(name => !names.has(name) || query.getAll(name).length !== 1) ||
          !/^[0-9a-f]{32}$/.test(ref) || !METRICS.includes(metric) ||
          !/^\d{4}-\d{2}-\d{2}$/.test(day) || !timezone || !/^[0-9a-f]{16}$/.test(selection) ||
          !Number.isInteger(offset) || offset < 0 || offset > 2147483647) {
        return refuse(422, 'Girdi geçersiz. Lütfen değerleri kontrol edin.');
      }
      const board = boards.get(ref);
      if (!board) return refuse(410, 'board_unavailable');
      const row = board.days.find(item => item.date === day);
      if (!row || timezone !== board.timezone || selection !== board.selection_key) {
        return refuse(409, 'displayed_selection_changed');
      }
      const value = row[metric], source = row.sources[metric], measured = value !== null;
      const winner = measured ? source.selected : null;
      const all = (measured ? source.alternatives : []).map(item => ({
        source: item.source, provider: item.provider ?? item.source, value: item.value,
        definition: metric === 'hrv_ms' ? item.hrv_definition ?? null : definition(metric, row),
        rule: item.source === source.source ? 'stable_tie' : 'configured',
      }));
      if (offset > 0 && offset >= all.length) return refuse(422, 'invalid_page');
      const alternatives = all.slice(offset, offset + 16);
      const pair = winner ? { source: winner.source, provider: winner.provider } : null;
      const evidence = fixtureEvidence(row, metric, pair);
      return { headers, json: {
        day, timezone, metric, selection_key: selection,
        state: measured ? 'selected' : 'empty', reason: measured ? null : 'no_selected_measurement',
        displayed: { value, source: winner?.source ?? null, provider: winner?.provider ?? null,
          origin_kind: measured ? 'core' : null, unit: units[metric],
          definition: measured ? definition(metric, row) : null,
          method_version: measured ? 'synthetic_daily/1' : null,
          observation_id: winner?.observation_id ?? null },
        rule: measured ? all[0]?.rule ?? 'single' : 'empty', google_rivals: null,
        alternatives, alternatives_total: all.length,
        next_offset: offset + alternatives.length < all.length ? offset + alternatives.length : null,
        evidence,
        history: [], history_more: false, history_coverage: {
          corrections: 'recorded', quarantine: 'partial', sleep_choices: 'inapplicable', budgets: 'unavailable',
        }, sleep: null,
      } };
    },
  };
}

const contextJournalLabels = { labels: [
  { id: '00000000-0000-4000-8000-000000000001', kind: 'medication', name: 'fixture-label-qz7', created_at: NOW },
] };
const contextJournalEntry = {
  id: '00000000-0000-4000-8000-000000000002', kind: 'medication', answer: 'value',
  event_at: NOW, window_start: null, window_end: null, score: null, label_id: contextJournalLabels.labels[0].id,
  precision: 'exact', timezone: 'UTC', utc_offset_minutes: 0, supersedes_id: null, entered_at: NOW,
};

function contextJournalPage(query, entries = [contextJournalEntry]) {
  const start = query.get('start'), end = query.get('end');
  const since = Date.parse(start), until = Date.parse(end);
  const overlaps = entry => entry.event_at
    ? Date.parse(entry.event_at) >= since && Date.parse(entry.event_at) < until
    : Date.parse(entry.window_start) < until && (!entry.window_end || Date.parse(entry.window_end) > since);
  return { start, end, entries: entries.filter(overlaps), history: [] };
}

function contextJournalMock() {
  let entries = [contextJournalEntry];
  const labels = [...contextJournalLabels.labels];
  return (request, url) => {
    const root = '/api/context-journal';
    const path = url.pathname, method = request.method();
    if (method === 'GET' && path === root + '/entries') return { json: contextJournalPage(url.searchParams, entries) };
    if (method === 'GET' && path === root + '/labels') return { json: { labels } };
    if (method !== 'POST') return undefined;
    if (path === root + '/labels') {
      const body = request.postDataJSON();
      const name = body.name.trim();
      const found = labels.find(label => label.name.toLowerCase() === name.toLowerCase());
      if (found) return { status: 200, json: found };
      const label = { ...body, name, id: require('node:crypto').randomUUID(), created_at: NOW };
      labels.push(label);
      return { status: 201, json: label };
    }
    const change = /^\/api\/context-journal\/entries\/([\da-f-]+)\/(correct|withdraw)$/.exec(path);
    if (path !== root + '/entries' && !change) return undefined;
    const original = change && entries.find(entry => entry.id === change[1]);
    if (change && !original) return { status: 404, json: { detail: { code: 'entry_not_found' } } };
    const json = { ...contextJournalEntry, event_at: null, label_id: null, precision: null,
      supersedes_id: original?.id ?? null, ...request.postDataJSON() };
    if (original) entries = entries.filter(entry => entry.id !== original.id);
    if (change?.[2] === 'withdraw') {
      json.kind = original.kind;
      json.answer = 'withdrawn';
    } else {
      entries.push(json);
    }
    return { status: 201, json };
  };
}

module.exports = { plugins, pluginInventory:plugins.emptyInventory, pluginReceiver:plugins.emptyReceiver, workoutTrack, mapTiles, plan, NOW, TODAY, health, garminStatus, dashboard, body, bodyPoint, dashboardWithSources, history, sleepSessions, sleepChoice, measurements, syncStatus, workouts, coverage, webhookStatus, identityRules, devices, sevenRecords, chatAnswer, chatTransfer, scenario, appearanceSettings, userProfile, syntheticPng, uploadAvatarPng, uploadBackgroundPng, uploadLogoSvg, appleHealth, appleDone, appleStatus, appleBusy, appleDevices, baseline, baselineReply, explanationMock, contextJournalPage, contextJournalLabels, contextJournalMock };
