// Only the dashboard baseline loads these strings.
export const tr = {
  metrics: { steps: 'Adım', sleep_seconds: 'Uyku', resting_bpm: 'Dinlenme nabzı', hrv_ms: 'HRV', spo2: 'SpO₂' },
  /** @param {string} low @param {string} high */
  cardBand: (low, high) => `Olağan ${low}–${high}`,
  /** @param {string} p */
  cardPercentile: p => `yüzdelik ${p}`,
  /** @param {number} have @param {number} need */
  cardInsufficient: (have, need) => `Taban için ${have}/${need} gün`,
  cardNoRecord: 'Taban için ölçüm yok',
  cardSeveral: 'Taban: birden çok seri',
  cardUnavailable: 'Taban hesaplanamadı',
  notComparable: 'Taban çizgisi panodaki değerin kaynak seçimini doğrulayamadı.',
  pluginNotCached: 'Bu değer canlı bir eklentiden geliyor. Taban çizgisi arşivdeki ölçümleri karşılaştırıyor.',
  pluginScope: 'Eklenti okuyucularına yalnızca karttaki değeri doğrulamak için başvurulur ve bu okuyucular karşılaştırmaya katılmaz.',
  /** @param {string} date */
  title: date => `Kişisel taban çizgisi · ${date}`,
  /** @param {string} low @param {string} high @param {string} median */
  band: (low, high, median) => `Olağan aralık (p10–p90): ${low}–${high} · medyan ${median}`,
  /** @param {number} have @param {number} need @param {number} window */
  insufficient: (have, need, window) =>
    `Yeterli veri yok: ${window} günlük pencerede ${have} karşılaştırılabilir gün var, en az ${need} gerekli; aralık gösterilmiyor.`,
  noRecord: 'Bu gün için taban çizgisinde kullanılabilecek ölçüm yok.',
  /** @param {number} n */
  several: n => `Google Health'te bu ölçüm için ${n} ayrı seri var ve hiçbiri panodaki değerle aynı değil; aralık gösterilmiyor.`,
  unavailable: 'Bu seri için aralık hesaplanamadı.',
  /** @param {string} value @param {string} p */
  deviation: (value, p) => `Bu günün değeri ${value}: kişisel dağılımda yüzdelik ${p}.`,
  /** @param {string} z */
  robustZ: z => `Sağlam z: ${z}.`,
  /** @param {string} shown @param {string} label @param {string} value */
  otherSource: (shown, label, value) =>
    `Panoda ${shown} (${label}) gösteriliyor. Taban çizgisinde bu gün için ${value} kullanıldı.`,
  /** @param {string} list */
  notEligible: list => `Bu gün için sapma hesaplanmadı: ${list}.`,
  reasons: {
    partial_day: 'gün henüz bitmedi',
    evaluated_value_unavailable: 'bu günün değeri yok',
    definition_or_method_break: 'ölçüm yöntemi pencere içinde değişti',
    other: 'kayıt karşılaştırmaya uygun değil',
  },
  /** @param {number} window @param {number} days @param {string} code */
  method: (window, days, code) =>
    `Yöntem: önceki ${window} günün ${days} karşılaştırılabilir günü; medyan, MAD ve doğrusal yüzdelikler (${code}). Puan ya da tanı değildir.`,
  /** @param {string} code */
  refused: code => `Taban çizgisi şu an hesaplanamadı (${code}).`,
  /** @param {string} label */
  cardSource: label => `Panodaki değerin kaynağı: ${label}`,
};

/** @type {typeof tr} */
export const en = {
  metrics: { steps: 'Steps', sleep_seconds: 'Sleep', resting_bpm: 'Resting heart rate', hrv_ms: 'HRV', spo2: 'SpO₂' },
  cardBand: (low, high) => `Usual ${low}–${high}`,
  cardPercentile: p => `percentile ${p}`,
  cardInsufficient: (have, need) => `Baseline: ${have} of ${need} days`,
  cardNoRecord: 'No measurement for the baseline',
  cardSeveral: 'Baseline: several series',
  cardUnavailable: 'Baseline unavailable',
  notComparable: 'The baseline could not verify the source selection for the displayed value.',
  pluginNotCached: 'This value comes from a live plugin. The baseline uses archived measurements for comparison.',
  pluginScope: 'Plugin readers are consulted only to verify the value on the card and are excluded from the comparison.',
  title: date => `Personal baseline · ${date}`,
  band: (low, high, median) => `Usual range (p10–p90): ${low}–${high} · median ${median}`,
  insufficient: (have, need, window) =>
    `Not enough data: ${have} comparable days in the ${window}-day window, at least ${need} needed; no range is shown.`,
  noRecord: 'No measurement is available for this day’s baseline.',
  several: n => `Google Health has ${n} separate series for this measure and none matches the dashboard value; no range is shown.`,
  unavailable: 'No range could be computed for this series.',
  deviation: (value, p) => `This day's value ${value}: percentile ${p} of your own distribution.`,
  robustZ: z => `Robust z: ${z}.`,
  otherSource: (shown, label, value) =>
    `The dashboard shows ${shown} (${label}). The baseline used ${value} for this day.`,
  notEligible: list => `No deviation for this day: ${list}.`,
  reasons: {
    partial_day: 'the day is not over',
    evaluated_value_unavailable: 'no value for this day',
    definition_or_method_break: 'the measuring method changed in the window',
    other: 'the record is not comparable',
  },
  method: (window, days, code) =>
    `Method: ${days} comparable days of the previous ${window}; median, MAD and linear percentiles (${code}). Not a score or a diagnosis.`,
  refused: code => `The baseline cannot be computed now (${code}).`,
  cardSource: label => `Source of the dashboard value: ${label}`,
};
