import { setupDialog } from './accessibility.js';
import { dataTypeLabel } from './data-types.js';
import { fullDateTime } from './dates.js';
import { $, closest, setAttr, setText } from './dom.js';
import { morphChildren } from './dom-morph.js';
import { relativeTime } from './relative-time.js';
import { escape, num } from './format.js';
import { t } from './i18n/index.js';
import { lower } from './locale.js';
import { readerNotice } from './notice.js';
import './styles/device-rows.css';

/**
 * @typedef {{id: string, name: string, status: string, platform?: string | null, form_factor?: string | null,
 *   google_device_type?: string | null, manufacturer?: string | null, application?: string | null, recording_method?: string | null,
 *   last_data?: string | null, google_last_sync?: string | null, garmin_last_pull?: string | null, first_seen?: string | null,
 *   last_seen?: string | null, data_type_count: number, data_types: string[], previous_names: string[], fingerprints: string[],
 *   provider?: string, providers?: string[], reports?: Device[], channels?: string[],
 *   precedence?: {activity?: string, health?: string} | null}} Device
 * @typedef {{id: string, name: string, name_key?: string | null, kind?: string, connection?: string | null, members: string[],
 *   data_types: string[], first_seen?: string | null, last_seen?: string | null, last_data?: string | null, status: string,
 *   previous_names: string[], fingerprints: string[], precedence?: {activity?: string, health?: string} | null}} DeviceGroup
 * @typedef {{devices: Device[], groups?: DeviceGroup[], thresholds: {connected_hours: number, delayed_days: number}, google?: string,
 *   unavailable_readers?: import('./notice.js').UnavailableReader[]}} DevicesReport
 * @typedef {{id: string, name: string, status: string, labels: string[], last_data?: string | null, count: number,
 *   google_last_sync?: string | null, garmin_last_pull?: string | null, precedence?: Device['precedence']}} RowView
 * @typedef {(value: string | null | undefined, fallback?: string) => string} When
 * @typedef {(value: string | null | undefined) => string | null} Stamp
 */
const text = t.devices;
const terms = text.terms;
// Status text travels with its color: the colour alone never carries the meaning.
/** @type {Record<string, [string, string]>} */
const STATUS = { bagli: [text.status.bagli, 'good'], gecikmeli: [text.status.gecikmeli, 'warning'], kopuk: [text.status.kopuk, 'bad'] };
/** @type {Record<string, string>} */
const PLATFORMS = text.platforms;
// Precedence picks which source is shown first; it never sums or hides the others.
/** @type {Record<string, string>} */
const RANKS = text.ranks;
/** @param {string | undefined} code */
const rankOf = code => RANKS[code ?? ''] ?? RANKS.unranked;
/** @param {{precedence?: Device['precedence']}} item */
const precedenceText = item => item.precedence ? text.precedence(rankOf(item.precedence.activity), rankOf(item.precedence.health)) : null;
/** @type {Record<string, string>} */
const FORMS = text.forms;
/** @type {Record<string, string>} */
const METHODS = text.methods;
/** @type {Record<string, string>} */
const GROUP_NAMES = text.groupNames;
/** @type {Record<string, string>} */
const CONNECTIONS = text.connections;
/** @param {Record<string, string>} table @param {string | null | undefined} value */
const label = (table, value) => (value ? table[value] ?? value : null);

/** @param {Device} device */
const kind = device => [label(PLATFORMS, device.platform), label(FORMS, device.form_factor ?? device.google_device_type)].filter(Boolean).join(' · ');

/** @param {Device} device */
function appleProviders(device) {
  const providers = device.providers ?? (device.provider ? [device.provider] : []);
  if (!providers.includes('APPLE')) return [];
  return providers.map(provider => ({ APPLE: t.systemStatus.details.apple, GOOGLE: 'Google', GARMIN: 'Garmin' })[provider] ?? provider);
}

/** @param {Device} device @returns {RowView} */
function deviceView(device) {
  const providers = appleProviders(device);
  return { ...device, count: device.data_type_count, labels: (providers.length > 1 ? providers : [kind(device)]).filter(Boolean) };
}

/** The newest of some UTC instants, or null. @param {(string | null | undefined)[]} values */
const newest = values => values.reduce((best, value) => (value && (!best || Date.parse(value) > Date.parse(best)) ? value : best), /** @type {string | null} */ (null));

/** A card's title: the translated label of a platform or account card, else its device's name. @param {DeviceGroup} group */
const groupName = group => (group.name_key ? GROUP_NAMES[group.name_key] : null) ?? group.name;

/** How the card's records arrive; an Apple import and a plugin's device keep today's labels. @param {DeviceGroup} group @param {Device[]} members */
function connectionLabels(group, members) {
  if (group.connection && group.connection !== 'apple_import') return [CONNECTIONS[group.connection] ?? group.connection];
  if (members.length === 1) return deviceView(members[0]).labels;
  return group.connection ? [t.systemStatus.details.apple] : [];
}

/** @param {DeviceGroup} group @param {Device[]} members @returns {RowView} */
function groupView(group, members) {
  return {
    id: group.id, name: groupName(group), status: group.status, labels: connectionLabels(group, members), last_data: group.last_data,
    count: group.data_types.length, precedence: group.precedence,
    google_last_sync: newest(members.map(device => device.google_last_sync)), garmin_last_pull: newest(members.map(device => device.garmin_last_pull)),
  };
}

/** @param {RowView} view @param {When} when */
function deviceRow(view, when) {
  const [status, tone] = STATUS[view.status] ?? [text.unknownStatus, 'warning'];
  const google = view.google_last_sync ? `<span class="device-sync">${escape(terms.googleLastSync)}: ${when(view.google_last_sync)}</span>` : '';
  const pull = view.garmin_last_pull ? `<span class="device-sync">${escape(terms.lastPull)}: ${when(view.garmin_last_pull)}</span>` : '';
  const rank = precedenceText(view) ? `<span class="device-precedence">${escape(precedenceText(view))}</span>` : '';
  return `<li class="device-row" data-status="${escape(view.status)}" data-key="${escape(view.id)}">
    <div class="device-main"><span class="device-name">${escape(view.name)}</span>` +
      `${view.labels.map(value => `<span class="device-kind">${escape(value)}</span>`).join('')}</div>
    <div class="device-meta"><span class="dot ${escape(tone)}">${escape(status)}</span>` +
      `<span>${escape(terms.lastData)}: ${when(view.last_data, text.noDatedRecordInline)}</span>` +
      `<span class="device-count">${escape(text.typeCount(num(view.count)))}</span>${google}${pull}${rank}</div>
    <button type="button" class="button outline device-details" data-device="${escape(view.id)}" aria-haspopup="dialog" ` +
      `aria-label="${escape(text.detailsLabel(view.name))}">${escape(text.details)}</button>
  </li>`;
}

/** @param {string} term @param {string | null | undefined} value */
function detail(term, value) {
  return value ? `<div><dt>${escape(term)}</dt><dd>${value}</dd></div>` : '';
}

/** @type {Record<string, string>} */
const APPLE_TYPES = {
  HKQuantityTypeIdentifierStepCount: 'steps',
  HKQuantityTypeIdentifierHeartRate: 'heart-rate',
  HKQuantityTypeIdentifierRestingHeartRate: 'daily-resting-heart-rate',
  HKQuantityTypeIdentifierOxygenSaturation: 'oxygen-saturation',
  HKCategoryTypeIdentifierSleepAnalysis: 'sleep',
};
/** @param {string} type */
function appleTypeLabel(type) {
  if (type === 'HKQuantityTypeIdentifierHeartRateVariabilitySDNN') return `${dataTypeLabel('heart-rate-variability')} · SDNN`;
  const code = APPLE_TYPES[type] ?? type.replace(/^HK\w+?TypeIdentifier/, '').replace(/([a-z])([A-Z])/g, '$1-$2').toLowerCase();
  return dataTypeLabel(code);
}

/** A data type of either archive: Apple's HealthKit identifiers or the Google/Garmin names. @param {string} type */
const anyTypeLabel = type => (type.startsWith('HK') ? appleTypeLabel(type) : dataTypeLabel(type));

/** @param {string[]} types @param {(type: string) => string} [name] */
const typeList = (types, name = dataTypeLabel) => `<ul class="device-types">${types.map(type => `<li>${escape(name(type))}</li>`).join('')}</ul>`;

/** @param {Device} device @param {Stamp} stamp */
function appleDetailRows(device, stamp) {
  const reports = (device.reports ?? [device]).filter(report => report.provider === 'APPLE');
  return reports.flatMap(report => [
    detail(terms.appleLastImport, stamp(report.last_seen) ?? escape(text.none)),
    detail(terms.appleChannels, escape(report.channels?.map(channel => ({ export: text.appleExport, hae: 'Health Auto Export' })[channel] ?? channel).join(' · '))),
    detail(terms.appleDataTypes, typeList(report.data_types, appleTypeLabel)),
  ]);
}

/** @param {Device} device @param {string} status @param {Stamp} stamp */
function detailRows(device, status, stamp) {
  return [
    detail(terms.status, escape(status)),
    detail(terms.platform, escape(label(PLATFORMS, device.platform))),
    detail(terms.kind, escape(label(FORMS, device.form_factor ?? device.google_device_type))),
    detail(terms.manufacturer, escape(device.manufacturer)),
    detail(terms.application, escape(device.application)),
    detail(terms.recordingMethod, escape(label(METHODS, device.recording_method))),
    detail(terms.precedence, escape(precedenceText(device))),
    detail(terms.lastData, stamp(device.last_data) ?? escape(text.noDatedRecord)),
    detail(terms.googleLastSync, stamp(device.google_last_sync)),
    detail(terms.lastPull, stamp(device.garmin_last_pull)),
    detail(terms.firstSeen, stamp(device.first_seen)),
    device.provider === 'APPLE' ? '' : detail(terms.lastSeen, stamp(device.last_seen)),
    device.provider === 'APPLE' ? '' : detail(terms.dataTypes(num(device.data_type_count)), typeList(device.data_types)),
    detail(terms.providers, escape(appleProviders(device).join(' · '))),
    ...appleDetailRows(device, stamp),
    detail(terms.previousNames, device.previous_names.length ? escape(device.previous_names.join(', ')) : null),
    detail(terms.fingerprints, escape(device.fingerprints.join(', '))),
  ];
}

/** One record a card holds: its own name, data types and sightings. @param {Device} device @param {Stamp} stamp */
function memberItem(device, stamp) {
  const first = stamp(device.first_seen) ?? escape(text.none);
  const last = stamp(device.last_seen) ?? escape(text.none);
  return `<li><span class="device-member-name">${escape(device.name)}</span>` +
    `<span>${escape(terms.dataTypes(num(device.data_types.length)))}: ${escape(device.data_types.map(anyTypeLabel).join(', ') || text.none)}</span>` +
    `<span>${escape(terms.firstSeen)}: ${first}</span><span>${escape(terms.lastSeen)}: ${last}</span></li>`;
}

/** @param {Device[]} members @param {Stamp} stamp */
function memberList(members, stamp) {
  const items = members.map(device => memberItem(device, stamp)).join('');
  return `<ul class="device-members">${items}</ul>`;
}

/** The distinct values of a card's records, in order, or null. @param {Device[]} members @param {(device: Device) => string | null | undefined} pick */
const joined = (members, pick) => [...new Set(members.map(pick).filter(Boolean))].join(' · ') || null;

/** @param {DeviceGroup} group @param {Device[]} members @param {string} status @param {Stamp} stamp */
function groupDetailRows(group, members, status, stamp) {
  // A lone Apple import keeps today's details: its import time and types come in the Apple rows.
  const apple = members.length === 1 && members[0].provider === 'APPLE';
  return [
    detail(terms.status, escape(status)),
    detail(terms.connection, escape(connectionLabels(group, members).join(' · '))),
    detail(terms.platform, escape(joined(members, device => label(PLATFORMS, device.platform)))),
    detail(terms.kind, escape(joined(members, device => label(FORMS, device.form_factor ?? device.google_device_type)))),
    detail(terms.manufacturer, escape(joined(members, device => device.manufacturer))),
    detail(terms.application, escape(joined(members, device => device.application))),
    detail(terms.recordingMethod, escape(joined(members, device => label(METHODS, device.recording_method)))),
    detail(terms.providers, escape(joined(members, device => appleProviders(device).join(' · ')))),
    detail(terms.precedence, escape(precedenceText(group))),
    detail(terms.lastData, stamp(group.last_data) ?? escape(text.noDatedRecord)),
    detail(terms.googleLastSync, stamp(newest(members.map(device => device.google_last_sync)))),
    detail(terms.lastPull, stamp(newest(members.map(device => device.garmin_last_pull)))),
    detail(terms.firstSeen, stamp(group.first_seen)),
    apple ? '' : detail(terms.lastSeen, stamp(group.last_seen)),
    apple ? '' : detail(terms.dataTypes(num(group.data_types.length)), typeList(group.data_types, anyTypeLabel)),
    ...members.flatMap(device => appleDetailRows(device, stamp)),
    detail(terms.previousNames, group.previous_names.length ? escape(group.previous_names.join(', ')) : null),
    detail(terms.members(num(members.length)), memberList(members, stamp)),
    detail(terms.fingerprints, escape(group.fingerprints.join(', '))),
  ];
}

/** The cards when the service groups its records, else one row per record (an older service). @param {DevicesReport} report @param {When} when */
function devicesMarkup(report, when) {
  const views = report.groups ? report.groups.map(group => groupView(group, membersOf(report, group))) : report.devices.map(deviceView);
  return views.map(view => deviceRow(view, when)).join('');
}

/** @param {DevicesReport} report @param {string} id @param {Stamp} stamp */
function deviceDetailsMarkup(report, id, stamp) {
  const group = report.groups?.find(item => item.id === id);
  const device = group ? null : report.devices.find(item => item.id === id);
  const [status] = STATUS[(group ?? device)?.status ?? ''] ?? [text.unknownStatus];
  if (group) return groupDetailRows(group, membersOf(report, group), status, stamp).join('');
  return device ? detailRows(device, status, stamp).join('') : '';
}

/** The dialog title of a card (or of a record from an older service); null when the id is gone. @param {DevicesReport} report @param {string} id */
function detailsTitle(report, id) {
  if (report.groups) {
    const group = report.groups.find(item => item.id === id);
    return group ? groupName(group) : null;
  }
  return report.devices.find(item => item.id === id)?.name ?? null;
}

/** A card's member records, in its order; an id the list lacks is skipped. @param {DevicesReport} report @param {DeviceGroup} group */
function membersOf(report, group) {
  return group.members.flatMap(id => report.devices.filter(device => device.id === id).slice(0, 1));
}

/** @param {{status: string}[]} cards @param {DevicesReport['thresholds']} thresholds @param {string} unavailable */
function paintSummary(cards, thresholds, unavailable) {
  /** @param {string} status */
  const count = status => cards.filter(card => card.status === status).length;
  const parts = Object.entries(STATUS).map(([status, [word]]) => (count(status) ? `${count(status)} ${lower(word)}` : null)).filter(Boolean);
  const summary = cards.length ? text.summary(cards.length, parts.join(' · ')) : text.empty;
  setText($('devices-summary'), unavailable ? `${summary} · ${unavailable}` : summary);
  setText($('devices-thresholds'), text.thresholds(thresholds.connected_hours, thresholds.delayed_days));
}

/** @param {DevicesReport} report @param {When} when */
function paintList(report, when) {
  const list = $('devices-list');
  const { thresholds } = report;
  // The summary counts what the list shows: cards, or one row per record from an older service.
  const cards = report.groups ?? report.devices;
  $('devices-google-note').hidden = report.google !== 'unavailable';
  paintSummary(cards, thresholds, readerNotice(report.unavailable_readers));
  // An empty list is hidden rather than left as a zero-height focusable region.
  list.hidden = !cards.length;
  if (!cards.length) {
    setText($('devices-thresholds'), text.emptyNote);
    list.replaceChildren();
    return;
  }
  morphChildren(list, devicesMarkup(report, when));
}

function paintFailed() {
  $('devices-list').replaceChildren();
  $('devices-list').hidden = true;
  $('devices-google-note').hidden = true;
  setText($('devices-thresholds'), '');
  setText($('devices-summary'), text.failed);
  $('devices-retry').hidden = false;
}

/** @param {() => string} getZone */
function createTimeFormat(getZone) {
  /** @param {string | null | undefined} value */
  const full = value => (value ? fullDateTime(value, getZone()) : null);
  /** @type {When} */
  const when = (value, fallback = text.none) => {
    const relative = relativeTime(value);
    return relative ? `<time datetime="${escape(value)}" title="${escape(full(value))}">${escape(relative)}</time>` : escape(fallback);
  };
  /** @type {Stamp} */
  const stamp = value => (value ? `${escape(full(value))}${relativeTime(value) ? ` · ${escape(relativeTime(value))}` : ''}` : null);
  return { when, stamp };
}

/** @param {{request: (url: string) => Promise<DevicesReport>, getZone: () => string}} parts */
export function setupDevices({ request, getZone }) {
  const dialog = $('devices-dialog');
  const modal = setupDialog(dialog);
  const { when, stamp } = createTimeFormat(getZone);
  /** @type {DevicesReport | null} */
  let report = null;
  let loading = false;

  /** @param {string} id @param {HTMLElement} trigger */
  function openDetails(id, trigger) {
    const title = report && detailsTitle(report, id);
    if (!report || !title) return;
    $('devices-dialog-title').textContent = title;
    $('devices-details').innerHTML = deviceDetailsMarkup(report, id, stamp);
    modal.open({ trigger, initial: $('devices-close') });
  }

  // Only the first load, or one after a failure, says "loading": a repeat every minute stays silent.
  function showLoading() {
    setText($('devices-summary'), text.loading);
    $('devices-list').setAttribute('aria-busy', 'true');
  }

  async function refresh() {
    if (loading) return;
    loading = true;
    if (!report) showLoading();
    $('devices-retry').hidden = true;
    try {
      report = await request('/api/devices');
      paintList(report, when);
    } catch {
      report = null;
      paintFailed();
    } finally {
      loading = false;
      setAttr($('devices-list'), 'aria-busy', 'false');
    }
  }

  $('devices-list').addEventListener('click', event => {
    const button = closest(event, '[data-device]');
    if (button?.dataset.device) openDetails(button.dataset.device, button);
  });
  $('devices-close').addEventListener('click', () => dialog.close());
  $('devices-retry').addEventListener('click', refresh);
  return { refresh };
}
