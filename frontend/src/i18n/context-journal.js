export const tr = {
  title: 'Bağlam günlüğü',
  intro: 'Kendi beyanın; ölçüm değildir.',
  kinds: {
    caffeine: 'Kafein',
    meal: 'Son öğün',
    alcohol: 'Alkol',
    medication: 'İlaç',
    restedness: 'Dinlenmişlik',
    feeling_ill: 'Hasta hissetme',
  },
  now: 'Şimdi',
  ago30: '30 dk önce',
  pick: 'Saat seç',
  absent: 'Yok',
  unknown: 'Bilmiyorum',
  ended: 'Geçti',
  save: 'Kaydet',
  cancel: 'Vazgeç',
  close: 'Kapat',
  correct: 'Düzelt',
  withdraw: 'Geri al',
  confirm: 'Onayla',
  windowLabel: 'Yok/Bilmiyorum için pencere',
  /** @param {number} hours */
  lastHours: hours => `Son ${hours} saat`,
  /** @param {number} hours */
  window: hours => `Yok/Bilmiyorum için pencere: son ${hours} saat`,
  restedLow: '1 hiç dinlenmemiş',
  restedHigh: '5 tamamen dinlenmiş',
  label: 'Etiket',
  unlabeled: 'Etiketsiz',
  labelUnavailable: 'Etiket adı alınamadı',
  newLabel: 'Yeni etiket',
  labelHint: 'Ad yeter; doz yazmana gerek yok.',
  medicationNote: 'Bu yalnız senin kaydın; HealthOS ilaç hakkında yorum, uyarı ya da doz önerisi üretmez.',
  answers: {
    /** @param {string} time */
    value: time => time,
    /** @param {string} window */
    absent: window => `${window} içinde yok`,
    /** @param {string} window */
    unknown: window => `${window} için bilinmiyor`,
    /** @param {string} start */
    open: start => `${start} tarihinden beri`,
  },
  /** @param {string} kind */
  correcting: kind => `Düzeltiliyor: ${kind}`,
  /** @param {string} zone */
  pickInZone: zone => `Yerel tarih ve saat (${zone})`,
  /** @param {string} start */
  endFrom: start => `Geçti (${start} başlangıçlı kayıt)`,
  recent: 'Son 48 saat',
  empty: 'Son 48 saatte kayıt yok. Kayıt yoksa “girilmemiş” sayılır, “yok” değil.',
  loading: 'Kayıtlar yükleniyor…',
  loadingLabels: 'Etiketler yükleniyor…',
  readFailed: 'Kayıtlar alınamadı. Yeniden denemek için günlüğü kapatıp aç.',
  readTimeout: 'Kayıtları okuma zaman aşımına uğradı. Yeniden denemek için günlüğü kapatıp aç.',
  labelsFailed: 'Etiketler alınamadı. Yeniden denemek için günlüğü kapatıp aç.',
  ambiguous: 'Bu saat iki kez geçti; hangisi?',
  gap: 'Bu saat bu saat diliminde yok.',
  saved: 'Kaydedildi.',
  withdrawn: 'Kayıt geri alındı.',
  errors: {
    422: 'Kayıt kabul edilmedi; değerleri kontrol et.',
    409: 'Bu kayıt zaten düzeltilmiş ya da geri alınmış.',
    404: 'Kayıt bulunamadı.',
    other: 'Kaydedilemedi; bağlantıyı kontrol et.',
  },
};

export const en = {
  title: 'Context journal',
  intro: 'Your own statements, not measurements.',
  kinds: {
    caffeine: 'Caffeine',
    meal: 'Last meal',
    alcohol: 'Alcohol',
    medication: 'Medication',
    restedness: 'Restedness',
    feeling_ill: 'Feeling ill',
  },
  now: 'Now',
  ago30: '30 min ago',
  pick: 'Choose time',
  absent: 'Did not happen',
  unknown: 'I don’t know',
  ended: 'Ended',
  save: 'Save',
  cancel: 'Cancel',
  close: 'Close',
  correct: 'Correct',
  withdraw: 'Withdraw',
  confirm: 'Confirm',
  windowLabel: 'Window for “Did not happen” or “I don’t know”',
  /** @param {number} hours */
  lastHours: hours => `Last ${hours} hours`,
  /** @param {number} hours */
  window: hours => `Window for ‘Did not happen’ or ‘I don’t know’: last ${hours} hours`,
  restedLow: '1 not at all rested',
  restedHigh: '5 fully rested',
  label: 'Label',
  unlabeled: 'Unlabeled',
  labelUnavailable: 'Label name unavailable',
  newLabel: 'New label',
  labelHint: 'A name is enough; no dose needed.',
  medicationNote: 'This is only your own record; HealthOS gives no comment, warning or dose about medication.',
  answers: {
    /** @param {string} time */
    value: time => time,
    /** @param {string} window */
    absent: window => `Did not happen in ${window}`,
    /** @param {string} window */
    unknown: window => `Unknown for ${window}`,
    /** @param {string} start */
    open: start => `Since ${start}`,
  },
  /** @param {string} kind */
  correcting: kind => `Correcting: ${kind}`,
  /** @param {string} zone */
  pickInZone: zone => `Local date and time (${zone})`,
  /** @param {string} start */
  endFrom: start => `Ended (started ${start})`,
  recent: 'Last 48 hours',
  empty: 'No entries in the last 48 hours. A missing entry means nothing was entered.',
  loading: 'Loading entries…',
  loadingLabels: 'Loading labels…',
  readFailed: 'Entries could not be loaded. Close and reopen the journal to retry.',
  readTimeout: 'Reading entries timed out. Close and reopen the journal to retry.',
  labelsFailed: 'Labels could not be loaded. Close and reopen the journal to retry.',
  ambiguous: 'This time occurred twice. Which one?',
  gap: 'This time does not exist in this time zone.',
  saved: 'Saved.',
  withdrawn: 'Entry withdrawn.',
  errors: {
    422: 'The entry was refused. Check the values.',
    409: 'This entry has already been corrected or withdrawn.',
    404: 'Entry not found.',
    other: 'Could not save. Check the connection.',
  },
};
