import { num } from '../format.js';
import { language, t } from './index.js';

export const archiveRepresentations = language === 'tr'
  ? { fit_file: 'FIT dosyası bilgisi', json_descriptor: 'büyük kayıt bilgisi', json_chunk: 'kayıt parçası' }
  : { fit_file: 'FIT file descriptor', json_descriptor: 'large record descriptor', json_chunk: 'record chunk' };

/** @param {string} size */
export const chunkBytes = size => language === 'tr'
  ? `Kayıt parçaları · ${size} bayt`
  : `Record chunks · ${size} bytes`;

const labels = {
  tr: {
    filtered_json: 'filtrelenmiş kayıt',
    manual_entry: 'elle girilen kayıt',
    sample_projection: 'örnek ölçüm',
    plugin_health_fields: 'eklentinin sağlık alanları',
    plugin_metadata: 'eklenti kayıt bilgisi',
    track_summary: 'FIT iz özeti',
    track_samples: 'FIT iz örnekleri sayfası',
    track_laps: 'FIT tur sayfası',
    track_events: 'FIT duraklat/sürdür sayfası',
    trackRows: 'Gönderilen iz satırı',
    location: 'Konum (GPS rotası) gönderildi',
    locationRows: 'Konum taşıyan satır',
    sample: 'Örnek veri (kurgusal kişi)',
    sampleData: 'Kurgusal kişinin örnek ölçüm tarihleri',
    sampleMetadata: 'Kurgusal kişinin örnek kayıt bilgisi tarihleri',
    sampleZones: 'Kurgusal kişinin kaynak saat dilimleri',
    metadataTotal: 'Açıklayıcı bilgi satırı, tüm kaynaklar (aktarım toplamı)',
    ownerMetadata: 'Sizin verinizden açıklayıcı bilgi satırı',
    sampleMetadataItems: 'Kurgusal kişiden açıklayıcı bilgi satırı',
  },
  en: {
    filtered_json: 'filtered record',
    manual_entry: 'manual entry',
    sample_projection: 'sample measurement',
    plugin_health_fields: 'plugin health fields',
    plugin_metadata: 'plugin record metadata',
    track_summary: 'FIT track summary',
    track_samples: 'FIT track samples page',
    track_laps: 'FIT laps page',
    track_events: 'FIT pause/resume page',
    trackRows: 'Track rows sent',
    location: 'Location (GPS route) sent',
    locationRows: 'Rows with a location',
    sample: 'Sample data (invented person)',
    sampleData: 'Invented person’s sample measurement dates',
    sampleMetadata: 'Invented person’s sample metadata dates',
    sampleZones: 'Invented person’s source time zones',
    metadataTotal: 'Descriptive rows, all origins (handoff total)',
    ownerMetadata: 'Descriptive rows about your data',
    sampleMetadataItems: 'Descriptive rows about the invented person',
  },
};

/** Both dictionaries, for tests that check a language other than the page's. */
export const archiveReceiptLabels = labels;

function archiveLabels() {
  return labels[language];
}

/**
 * Origin subtotals of descriptive rows. The generic count is a handoff total across origins;
 * the owner's share is that total minus the invented person's. An older receipt without the
 * sample share shows no subtotal rather than a guessed one.
 * @param {number} total @param {number | undefined} sample @param {typeof labels.tr} text
 * @returns {string[]}
 */
export function metadataSubtotals(total, sample, text) {
  if (typeof sample !== 'number') return [];
  return [
    t.transfer.count(text.metadataTotal, num(total)),
    t.transfer.count(text.ownerMetadata, num(total - sample)),
    t.transfer.count(text.sampleMetadataItems, num(sample)),
  ];
}

/**
 * The invented person's lines for one call, in the given dictionary.
 * @param {import('../ui-types').TransferCall} call @param {typeof labels.tr} text
 * @param {(value: import('../ui-types').TransferRange | null | undefined) => string} range
 * @returns {string[]}
 */
export function sampleCallLines(call, text, range) {
  if (!call.by_provider?.demo) return [];
  const zones = call.sample_source_timezones ?? [];
  return [
    t.transfer.count(text.sample, num(call.by_provider.demo)),
    ...call.sample_data_dates ? [`${text.sampleData} · ${range(call.sample_data_dates)}`] : [],
    ...call.sample_metadata_dates ? [`${text.sampleMetadata} · ${range(call.sample_metadata_dates)}`] : [],
    ...zones.length ? [`${text.sampleZones} · ${zones.join(', ')}`] : [],
    ...metadataSubtotals(call.counts.metadata_items ?? 0, call.sample_metadata_items, text),
  ];
}

/** @param {Record<string, number>} values */
function archiveCountLabels(values) {
  return Object.entries(archiveLabels())
    .filter(([kind]) => values[kind] > 0)
    .map(([kind, label]) => t.transfer.count(label, num(values[kind])));
}

/** @param {HTMLElement} parent @param {string} text */
function paragraph(parent, text) {
  const element = document.createElement('p');
  element.textContent = text;
  parent.append(element);
}

/**
 * @param {HTMLElement} labels
 * @param {import('../ui-types').TransferCall} call
 * @param {(value: import('../ui-types').TransferRange | null | undefined) => string} range
 */
export function paintArchiveDetails(labels, call, range) {
  for (const label of archiveCountLabels(call.by_representation ?? {})) paragraph(labels, label);
  for (const line of trackLines(call, archiveLabels())) paragraph(labels, line);
  for (const line of sampleCallLines(call, archiveLabels(), range)) paragraph(labels, line);
}

/**
 * Track rows of a FIT track section, and a plain line whenever a coordinate was sent.
 * @param {import('../ui-types').TransferCall} call @param {typeof labels.tr} text
 * @returns {string[]}
 */
export function trackLines(call, text) {
  const rows = call.counts?.track_rows ?? 0;
  const located = call.counts?.location_rows ?? 0;
  return [
    ...rows > 0 ? [t.transfer.count(text.trackRows, num(rows))] : [],
    ...located > 0 ? [`${text.location} · ${t.transfer.count(text.locationRows, num(located))}`] : [],
  ];
}

// Owner health only: invented rows never make this notice, an owner chunk does even when the
// same call also carried sample rows (sample rows are never chunked).
/** @param {import('../ui-types').TransferCall} call */
export function archiveHealthSent(call) {
  const values = call.by_representation ?? {};
  const owner = Object.keys(call.by_provider ?? {}).some(provider => provider !== 'demo');
  return ['filtered_json', 'manual_entry', 'plugin_health_fields', 'track_summary', 'track_samples',
    'track_laps', 'track_events'].some(kind => values[kind] > 0) ||
    ((call.chunk_bytes ?? 0) > 0 && owner);
}

/**
 * Turn subtotals of descriptive rows when sample rows were sent; empty when any such call
 * predates the sample share.
 * @param {import('../ui-types').TransferReceipt} event @param {typeof labels.tr} text
 * @returns {string[]}
 */
export function turnMetadataSubtotals(event, text) {
  const sampled = event.calls.filter(call => call.by_provider?.demo);
  if (!sampled.length || sampled.some(call => typeof call.sample_metadata_items !== 'number')) return [];
  const sample = sampled.reduce((sum, call) => sum + (call.sample_metadata_items ?? 0), 0);
  return metadataSubtotals(event.counts.metadata_items ?? 0, sample, text);
}

/**
 * @param {import('../ui-types').TransferReceipt} event
 * @param {HTMLElement} notice
 * @param {HTMLElement} sampleNotice
 * @param {HTMLElement} [sampleTotals]
 */
export function paintArchiveNotice(event, notice, sampleNotice, sampleTotals) {
  const sampleCount = event.calls.reduce((sum, call) => sum + (call.by_provider?.demo ?? 0), 0);
  const healthSent = Object.keys(t.transfer.counts)
    .some(key => key !== 'metadata_items' && event.counts[key] > 0) || event.calls.some(archiveHealthSent);
  const pluginSent = event.calls.some(call => call.action === 'plugin_tool');
  const onlySample = sampleCount > 0 && event.calls.every(call => call.by_provider?.demo &&
    Object.keys(call.by_provider).every(provider => provider === 'demo'));
  if (pluginSent) {
    notice.textContent = [healthSent && t.transfer.healthSent, t.transfer.pluginSent].filter(Boolean).join(' ');
  } else if (healthSent) {
    notice.textContent = t.transfer.healthSent;
  } else {
    notice.textContent = onlySample ? '' : t.transfer.metadataOnly;
  }
  sampleNotice.textContent = sampleCount ? t.transfer.count(archiveLabels().sample, num(sampleCount)) : '';
  sampleNotice.hidden = !sampleCount;
  if (!sampleTotals) return;
  sampleTotals.textContent = turnMetadataSubtotals(event, archiveLabels()).join(' · ');
  sampleTotals.hidden = !sampleTotals.textContent;
}
