// Only the figure's regions and their trend card load these strings.
export const tr = {
  group: 'Vücuttan trend seç',
  open: { sleep: 'Baş: uyku trendini aç', heart: 'Göğüs: dinlenme nabzı trendini aç', steps: 'Ayaklar: adım trendini aç' },
  /** @param {string} value */
  unpin: value => `${value}: modeldeki vurguyu kapat`,
};

/** @type {typeof tr} */
export const en = {
  group: 'Choose a trend on the body',
  open: { sleep: 'Head: open the sleep trend', heart: 'Chest: open the resting heart rate trend', steps: 'Feet: open the step trend' },
  unpin: value => `${value}: turn off the highlight on the model`,
};
