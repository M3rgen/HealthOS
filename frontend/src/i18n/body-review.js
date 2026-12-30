// The 60-day change view of the profile (body-review.js); loaded with it.

export const tr = {
  title: '60 günlük değişim',
  close: 'Kapat',
  loading: 'Son 60 günün ölçümleri yükleniyor…',
  retry: 'Yeniden dene',
  empty: 'Bu güne kadar boy, kilo, yağ ya da kas ölçümü yok. Ölçüm eklediğinde değişimi burada görürsün.',
  play: 'Değişimi oynat',
  pause: 'Değişimi duraklat',
  /** Stands in the note's place and describes the play button. */
  noFigure: 'Ekran kartı 3B modeli şu an çizemiyor. Değişim, model geri gelince oynatılabilir; günleri yine de seçebilirsin.',
  first: 'İlk gün',
  today: 'Bugün',
  last: 'Son gün',
  slider: 'Gösterilen gün',
  values: 'Seçilen günün değerleri',
  kinds: { record: 'Ölçüm günü', partial: 'Kısmi ölçüm', estimate: 'Tahmini değer', carried: 'Son kayıt', none: 'Değer yok' },
  /** @type {Record<import('../profile-source.js').Origin, string>} */
  origins: { manual: 'Elle girildi', device: 'Cihaz ölçümü', sample: 'Örnek ölçüm' },
  recorded: 'O gün kaydedildi',
  carried: (/** @type {string} */ date) => `Son kayıt · ${date}`,
  estimated: 'Tahmini',
  none: 'Kayıt yok',
  /** Why a value is missing or older than it could be. */
  problems: {
    unreadable: 'Yeni kayıt okunamadı', conflict: 'Kayıtlar çelişiyor', invalid: 'Kayıttaki değer geçersiz', unread: 'Eski kayıtlar yüklenmedi',
  },
  /** Why there is no change since the first day. */
  noChange: 'İlk günde değer yok',
  firstProblems: {
    unreadable: 'İlk günün kaydı okunamadı', conflict: 'İlk günün kayıtları çelişiyor', invalid: 'İlk günün değeri geçersiz', unread: 'İlk günün kayıtları yüklenmedi',
  },
  points: 'puan',
  approx: (/** @type {string} */ value) => `≈ ${value}`,
  // Full sentences for screen readers: the sign alone is read differently by each of them.
  spoken: {
    value: (/** @type {string} */ label, /** @type {string} */ value, /** @type {string} */ source) => `${label}: ${value}. ${source}.`,
    approx: (/** @type {string} */ value) => `yaklaşık ${value}`,
    estimated: 'İki kayıt arasında tahmin',
    change: (/** @type {string} */ value) => `İlk güne göre ${value}.`,
  },
  note: (/** @type {number} */ days) =>
    `Fark ilk güne göredir. Noktalar kayıt günleridir. ≈ iki kayıt arasındaki tahmindir; aralık ${days} günden uzunsa tahmin yapılmaz, önceki kayıt taşınır. Model temsilidir.`,
};

/** @type {typeof tr} */
export const en = {
  title: '60-day change',
  close: 'Close',
  loading: 'Loading the last 60 days of measurements…',
  retry: 'Try again',
  empty: 'No height, weight, body fat or muscle measurement up to this day. Add one and its change appears here.',
  play: 'Play the change',
  pause: 'Pause the change',
  noFigure: 'The graphics card cannot draw the 3D model right now. The change can be played once the model is back; you can still choose days.',
  first: 'First day',
  today: 'Today',
  last: 'Last day',
  slider: 'Shown day',
  values: 'Values of the chosen day',
  kinds: { record: 'Measurement day', partial: 'Partly measured', estimate: 'Estimated', carried: 'Last record', none: 'No value' },
  origins: { manual: 'Entered manually', device: 'Device reading', sample: 'Sample reading' },
  recorded: 'Recorded that day',
  carried: date => `Last record · ${date}`,
  estimated: 'Estimated',
  none: 'No record',
  problems: {
    unreadable: 'Newer record unreadable', conflict: 'Records disagree', invalid: 'Recorded value is not valid', unread: 'Older records not loaded',
  },
  noChange: 'No value on the first day',
  firstProblems: {
    unreadable: 'First day’s record unreadable', conflict: 'First day’s records disagree', invalid: 'First day’s value is not valid', unread: 'First day’s records not loaded',
  },
  points: 'pts',
  approx: value => `≈ ${value}`,
  spoken: {
    value: (label, value, source) => `${label}: ${value}. ${source}.`,
    approx: value => `about ${value}`,
    estimated: 'Estimate between two records',
    change: value => `${value} since the first day.`,
  },
  note: days =>
    `Changes are since the first day. Dots mark days with a record. ≈ is an estimate between two records; when they are more than ${days} days apart nothing is estimated and the earlier record is carried. The figure is a representation.`,
};
