const tr = {
  loading: 'Uyku oturumları yükleniyor…',
  failed: 'Uyku oturumları alınamadı.',
  empty: 'Bu dönemde uyku oturumu yok.',
  main: 'Ana uyku',
  additional: 'Ek uyku',
  noMain: 'Otomatik kurala göre bu günün ana uykusu yok.',
  chosen: 'Senin seçimin',
  makeMain: 'Ana uyku yap',
  auto: 'Otomatik seçime dön',
  actionLabel: (/** @type {string} */ action, /** @type {string} */ time, /** @type {string} */ date) =>
    `${action} (${date}, ${time})`,
  overlaps: 'Ana uykuyla örtüşüyor',
  dayTotal: (/** @type {string} */ total) => `Günün toplamı: ${total}`,
  source: (/** @type {string} */ label) => `Kaynak: ${label}`,
  other: (/** @type {string} */ label, /** @type {number | null} */ count, /** @type {string} */ total) =>
    `${label}: ${count == null ? '' : `${count} oturum, `}${total} (seçilmedi)`,
  dailyOnly: 'Bu kaynak yalnızca günün toplamını sağlıyor.',
  overLimit: 'Oturum sayısı gösterim sınırını aşıyor.',
  saved: 'Ana uyku güncellendi.',
  saveFailed: 'Ana uyku kaydedilemedi. Yeniden dene.',
  conflict: 'Bu oturum şu anda seçilemiyor.',
  rejected: 'Bu seçim şu anda kaydedilemiyor.',
  stale: 'Önceki seçim artık bir oturumla eşleşmiyor. Otomatik kural uygulanıyor.',
  reasons: {
    invalid_interval: 'Bitiş saati başlangıçtan sonra değil.',
    duplicate_key: 'Bu oturum başka bir kayıttan ayırt edilemiyor.',
    source_too_long: 'Kaynak bilgisi seçim kaydına sığmıyor.',
  },
};

/** @type {typeof tr} */
const en = {
  loading: 'Loading sleep sessions…',
  failed: 'Could not load the sleep sessions.',
  empty: 'No sleep sessions in this period.',
  main: 'Main sleep',
  additional: 'Additional sleep',
  noMain: 'The automatic rule found no main sleep for this day.',
  chosen: 'Your choice',
  makeMain: 'Make main sleep',
  auto: 'Back to automatic',
  actionLabel: (action, time, date) => `${action} (${date}, ${time})`,
  overlaps: 'Overlaps the main sleep',
  dayTotal: total => `Day total: ${total}`,
  source: label => `Source: ${label}`,
  other: (label, count, total) => `${label}: ${count == null ? '' : `${count} session(s), `}${total} (not selected)`,
  dailyOnly: 'This source only provides a daily total.',
  overLimit: 'The session count exceeds the display limit.',
  saved: 'Main sleep updated.',
  saveFailed: 'Could not save the main sleep. Try again.',
  conflict: 'This session is currently unavailable for selection.',
  rejected: 'This choice cannot be saved right now.',
  stale: 'The earlier choice no longer matches a session. The automatic rule applies.',
  reasons: {
    invalid_interval: 'The end time is at or before the start time.',
    duplicate_key: 'This session cannot be distinguished from another record.',
    source_too_long: 'The source details are too long to save this choice.',
  },
};

export let text = tr;
/** @param {string} language */
export function setSleepLanguage(language) { text = language === 'en' ? en : tr; }
export const tables = { tr, en };
