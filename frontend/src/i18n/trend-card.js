// Only the trend card loads these strings.
export const tr = {
  titles: { steps: 'Adım trendi', sleep: 'Uyku trendi', heart: 'Dinlenme nabzı trendi' },
  period: 'Dönem',
  /** @param {number} days */
  days: days => `${days} gün`,
  /** @param {number} days */
  daysShort: days => `${days}G`,
  compare: 'Önceki dönem',
  pin: 'Modelde göster',
  close: 'Trendi kapat',
  loading: 'Trend yükleniyor…',
  failed: 'Trend alınamadı.',
  stale: 'Güncel olmayabilir',
  incomplete: 'Bazı kaynaklar okunamadı',
  unread: 'Veri eksik olabilir',
  empty: 'Bu dönemde kayıt yok.',
  noRecord: 'Kayıt yok',
  ongoing: 'gün devam ediyor',
  /** @param {string} value */
  before: value => `önceki dönemde ${value}`,
};

/** @type {typeof tr} */
export const en = {
  titles: { steps: 'Step trend', sleep: 'Sleep trend', heart: 'Resting heart rate trend' },
  period: 'Period',
  days: days => `${days} days`,
  daysShort: days => `${days}D`,
  compare: 'Previous period',
  pin: 'Show on the model',
  close: 'Close the trend',
  loading: 'Loading the trend…',
  failed: 'The trend could not be loaded.',
  stale: 'May be out of date',
  incomplete: 'Some sources could not be read',
  unread: 'Data may be incomplete',
  empty: 'No records in this period.',
  noRecord: 'No record',
  ongoing: 'day in progress',
  before: value => `${value} in the previous period`,
};
