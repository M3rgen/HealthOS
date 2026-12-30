// The dashboard's composition root: builds each part, wires their callbacks and starts polling.
// Everything else lives in its own module; nothing here renders.
import './style.css';
import { focusVisible } from './accessibility.js';
import { fetchHealth, request } from './api.js';
import { setupAppearance } from './appearance.js';
import { setupBodyLoader } from './body-loader.js';
import { setupCalendar } from './calendar.js';
import { setupChat } from './chat.js';
import { paintHealth, paintHealthFailed } from './connection-panel.js';
import { createDashboardData } from './dashboard-data.js';
import { civilDate, civilParts, clockTime, fullDate, shiftDay, todayKey } from './dates.js';
import { setupDisplaySettings } from './display-settings.js';
import { closeExplanation, paintWithExplanations } from './explanation-board.js';
import { $ } from './dom.js';
import { duration, escape, num } from './format.js';
import { setupHistoryPanel } from './history-panel.js';
import { paintHistory, paintHistoryFailed, setupHistoryRows } from './history-table.js';
import { languageFallback, t } from './i18n/index.js';
import { number } from './locale.js';
import { iconMarkup, renderIcons } from './icons.js';
import { setupLanguageSelect } from './language-select.js';
import { setupMeasurementFlags } from './measurement-flags.js';
import { setupMeasurementList } from './measurement-list.js';
import { setupMeasurements } from './measurements.js';
import { setupMetricHistory } from './metric-history.js';
import { createNotice, readerNotice } from './notice.js';
import { paintCards, paintCardsFailed } from './overview-cards.js';
import { setupOverviewTabs } from './overview-tabs.js';
import { setupPages } from './pages.js';
import { setPageStatus } from './page-status.js';
import { createPolling } from './polling.js';
import { setupPluginShell } from './plugin-shell.js';
import { setupProfileSex, showFigure } from './profile-sex.js';
import { setupProfileValues } from './profile-values.js';
import { state } from './state.js';
import { setupScrollFocus } from './scroll-focus.js';
import { setupSystemGroups } from './system-groups.js';
import { setupSyncAction } from './sync-action.js';
import { settleTheme } from './theme-ids.js';

renderIcons();
setupScrollFocus();
settleTheme(); // Before any warning can stand on the page.
setupOverviewTabs(/** @type {HTMLElement} */ (document.querySelector('.overview-grid')));
setupSystemGroups();
setupLanguageSelect();

const notices = createNotice({
  box: $('notice'),
  text: $('notice-text'),
  close: $('notice-close'),
  // Built here so a retry control needs no markup of its own; it sits before the close button.
  action: Object.assign(document.createElement('button'), { type: 'button', className: 'button outline notice-action', hidden: true }),
  onClosed: () => focusVisible(document.querySelector('[data-page][aria-current="page"]')),
});
// `source` names the request that raised the notice; its next success clears an error from it.
/** @type {(message: string, error?: boolean, source?: string, detail?: string, action?: import('./notice.js').NoticeAction | null) => void} */
const notice = (message, error = false, source = 'general', detail = '', action = null) =>
  notices.show(message, { error, source, detail, action });
const clearNotice = (/** @type {string[]} */ ...sources) => notices.clear(...sources);
setupAppearance({ notice, clearNotice });

/** @param {import('./state.js').DashboardData | null} data */
function showReaderNotice(data) {
  const message = state.activePage === 'overview' && readerNotice(data?.unavailable_readers);
  if (!message) clearNotice('dashboard-readers');
  else if (!notices.source || notices.source === 'dashboard-readers') notice(message, false, 'dashboard-readers');
}

const getZone = () => state.zone;
const getToday = () => todayKey(state.zone);

const settings = setupDisplaySettings({
  onZoneChanged: async () => {
    closeExplanation();
    await refreshPage();
  },
  onMotionChanged: () => body.updateMotion(),
});
const body = setupBodyLoader($('body-model'), { getMotion: settings.animates });
const profileValues = setupProfileValues({ iconMarkup, getZone });
// This browser's copy of the profile's sex picks the figure at once; the server's answer follows.
const profileSex = setupProfileSex({ onChange: sex => showFigure(body, sex), notice, clearNotice });
setupChat(getZone);
setupMetricHistory(getZone);
setupHistoryRows();
const calendar = setupCalendar({
  getToday,
  getSelected: () => state.selectedDate,
  onSelect: date => {
    closeExplanation();
    state.selectedDate = date === getToday() ? null : date;
    dashboard.refresh();
  },
});
const historyPanel = setupHistoryPanel({
  request, getZone, getToday,
  paint(data, options) {
    paintWithExplanations(options ? 'week' : 'month', data, options ? dashboard.refresh : historyPanel.update,
      () => paintHistory(data, options));
  },
});
const measurements = setupMeasurementList({ request, notice, clearNotice });

// Until the first answer (data or failure) the overview's figures pulse, so a slow load does not
// look like an archive of dashes (styles/overview-metrics.css).
$('overview').setAttribute('aria-busy', 'true');
const firstAnswer = () => $('overview').setAttribute('aria-busy', 'false');
const plugins = setupPluginShell();
/** @type {Promise<ReturnType<typeof import('./figure-regions.js').setupFigureRegions>> | undefined} */
let regions;
/** @param {import('./state.js').DashboardData} data */
function showRegions(data) {
  regions ??= import('./figure-regions.js').then(module => module.setupFigureRegions(body));
  // Only a failed fetch is tried again: a second setup would double the regions.
  regions.then(view => view.update(data), () => { regions = undefined; });
}
/** @type {Promise<typeof import('./baseline.js')> | undefined} */
let baseline;
/** @param {import('./state.js').DashboardData} data */
function showBaseline(data) {
  baseline ??= import('./baseline.js');
  baseline.then(module => module.showBaseline(data))
    .catch(() => { baseline = undefined; });
}
const dashboard = createDashboardData({
  request,
  fetchHealth,
  query() {
    const params = new URLSearchParams({ days: '7', timezone: state.zone });
    if (state.selectedDate) params.set('end_date', state.selectedDate);
    return params;
  },
  paint: {
    data(data) {
      paintWithExplanations('cards', data, dashboard.refresh, () => paintCards(data, { profileValues, body }));
      showBaseline(data);
      showRegions(data);
      // Only today's dashboard can describe the archive; a selected week/month cannot.
      // Publish here even while the monthly table is open and paints a different response.
      if (data.end_date === getToday()) {
        setPageStatus('overview', {
          rows: data.days.length,
          hasValues: data.days.some(row =>
            [row.steps, row.sleep_seconds, row.resting_bpm, row.hrv_ms, row.spo2].some(value => value != null)),
        });
      }
      historyPanel.update(data);
      firstAnswer();
    },
    dataFailed() {
      paintCardsFailed();
      paintHistoryFailed();
      firstAnswer();
    },
    health: paintHealth,
    healthFailed: paintHealthFailed,
  },
  notice,
  clearNotice,
  onHealthFirstKnown() {
    if (state.activePage === 'system') loadSystem();
  },
  afterRefresh: () => { showReaderNotice(state.data); calendar.update(); plugins.update(); if (state.reviewing) review?.then(module => module.syncReview()); },
  retry: () => refreshPage(),
});
/** @type {Promise<ReturnType<typeof import('./system-page.js').setupSystemPage>>|undefined} */
let system;
function loadSystem() {
  if ($('system-panels').hidden) return;
  system ??= import('./system-page.js').then(module =>
    module.setupSystemPage({ request, refresh: dashboard.refresh }));
  return system.then(page => { if (state.activePage === 'system') return page.load(); })
    .catch(() => { system = undefined; pageOutdated(); });
}
const planFormat = { civilDate, civilParts, shiftDay, number };
const loadPlan = () => import('./plan.js')
  .then(module => module.loadPlan({ notice, request, getToday, format: planFormat }))
  .catch(pageOutdated);
// The Sports page, like Plan, loads with its first visit (workouts.js keeps its one controller).
const workoutOptions = {
  request, getZone, getToday, escape, num, duration,
  fullDate: (/** @type {string} */ value) => fullDate(value, state.zone),
  timeOf: (/** @type {string} */ value) => clockTime(value, state.zone),
};
const loadWorkouts = () => import('./workouts.js').then(module => module.loadWorkouts(workoutOptions)).catch(pageOutdated);
async function refreshPage() {
  await dashboard.refresh();
  if (state.activePage === 'system') await loadSystem();
  if (state.activePage === 'sports') await loadWorkouts();
  if (state.activePage === 'plan') await loadPlan();
}

const pageLoaders = { plan: loadPlan, measurements: measurements.load, system: loadSystem, sports: loadWorkouts };
setupPages({
  onChange: () => { showReaderNotice(state.data); body.updateMotion(); plugins.show(); },
  loaders: pageLoaders,
  // The system page waits for /health on a load: onHealthFirstKnown, or the check after the first refresh.
  firstLoaders: { plan: loadPlan, measurements: measurements.load, sports: loadWorkouts },
});
setupMeasurementFlags({ request, notice, reload: () => dashboard.refresh().then(measurements.load) });
setupMeasurements({
  request, notice,
  getProfile: () => state.data?.profile,
  onSaved: async () => {
    await dashboard.refresh();
    if (state.activePage === 'measurements') await measurements.load();
  },
});
/** @type {Promise<typeof import('./body-review.js')> | undefined} */
let review;
$('body-review-open').addEventListener('click', () => {
  review ??= import('./body-review.js');
  review.then(module => module.openReview({ request, body })).catch(() => { review = undefined; pageOutdated(); });
});
/** @type {Promise<ReturnType<typeof import('./context-journal.js').setupContextJournal>> | undefined} */
let journal;
$('context-open').addEventListener('click', () => {
  journal ??= import('./context-journal.js').then(m => m.setupContextJournal({ request, getZone }));
  journal.then(j => j.open()).catch(() => { journal = undefined; pageOutdated(); });
});
setupSyncAction({ request, notice, clearNotice, refresh: dashboard.refresh });
$('refresh-system').addEventListener('click', refreshPage);
// "Yeniden dene" of an empty or failed page (page-states.js): the same fetch as the notice's retry.
document.addEventListener('healthos:retry', () => {
  refreshPage();
  if (state.activePage === 'measurements') measurements.load();
});

// Polling starts before the first load: a failed first load still has its retries.
const polling = createPolling(
  async () => {
    const profile = profileSex.sync(); // In parallel: the figure's answer never delays the data.
    await settings.sync();
    await settings.applyZone();
    await refreshPage();
    await profile;
  },
  { paused: () => document.hidden || $('measurement-dialog').open },
);
polling.start();
window.addEventListener('healthos:plugin-wake', () => dashboard.refresh());
// Back on a tab that was hidden past a tick: the cards and today's date catch up at once.
document.addEventListener('visibilitychange', () => { if (!document.hidden) polling.catchUp(); });
window.addEventListener('pagehide', () => polling.stop());
// Back/forward cache: the page returns frozen as it was left, so polling restarts and the data,
// possibly hours old, is fetched again at once.
window.addEventListener('pageshow', event => {
  if (!event.persisted) return;
  polling.start();
  refreshPage();
});

// Every part of the page is wired: from here a failed request or chunk is reported on the page,
// so boot-guard.js stops watching (a failure before this point shows its full-screen message).
document.documentElement.dataset.booted = 'true';

const reloadPage = { label: t.common.reload, run: () => location.reload() };
function pageOutdated() { notice(t.common.pageOutdated, true, 'chunk', '', reloadPage); }
if (languageFallback) notice(t.common.languageUnavailable, true, 'language', '', reloadPage);
// A chunk that cannot be fetched after the start, typically a tab left open across an update.
window.addEventListener('vite:preloadError', pageOutdated);

// In production, lazy views import helpers from this same bundle. Keep its evaluation
// independent of the first network responses so those views can open while data is pending.
async function firstRefresh() {
  // Asked in parallel with the first refresh, so the first paint never waits for it. The figure's
  // animation follows this answer at once; the time zone waits for the refresh.
  const firstDisplaySync = settings.sync();
  const firstProfileSync = profileSex.sync();
  await dashboard.refresh();
  // Opened at #/system with the service down: onHealthFirstKnown never fired.
  if (state.activePage === 'system' && !state.health) loadSystem();
  await firstDisplaySync;
  await settings.applyZone();
  await firstProfileSync;
}
firstRefresh().catch(() => notice(t.overview.loadFailed, true, 'dashboard', '', reloadPage));
