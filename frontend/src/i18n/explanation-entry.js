export const tr = {
  title: 'Bu sayı neden böyle?',
  /** @param {string} metric @param {string} day */
  trigger: (metric, day) => `${metric}, ${day} — bu sayı neden böyle?`,
  loading: 'Açıklama yükleniyor…',
};

/** @type {typeof tr} */
export const en = {
  title: 'Why this number?',
  trigger: (metric, day) => `${metric}, ${day} — why this number?`,
  loading: 'Loading explanation…',
};
